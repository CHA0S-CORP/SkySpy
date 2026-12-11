"""Regression tests for the REST/auth bug-audit fixes.

Test settings run AUTH_MODE=public with DEV_MODE=False — i.e. a public deploy.
Covers:

- FeatureBasedPermission no longer lets ANONYMOUS callers use non-SAFE methods in
  public mode unless the view opts in (allow_anonymous_write /
  anonymous_write_actions).
- Task results + global notification config need auth / system.manage.
- API-key rotation, user edit and role assignment escalation guards.
- Scoped API keys are honoured by the role-style permission classes.
- Notification test actions go through the SSRF gate.
- Owner scoping (cannonball alerts, alert aggregates, alert toggle).
- Input validation that used to 500 (params, chat, assistant, watch list).
"""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.contrib.auth.models import AnonymousUser, User
from django.test import RequestFactory, override_settings
from django.utils import timezone

from skyspy.api.params import parse_float, parse_int, parse_lat_lon
from skyspy.auth.permissions import (
    FeatureBasedPermission,
    HasSystemManagePermission,
    IsSuperAdmin,
    RequireAuthenticated,
    RequirePermissions,
)
from skyspy.models import AlertAggregate, AlertRule, NotificationChannel
from skyspy.models.auth import ALL_PERMISSIONS, DEFAULT_ROLES, APIKey, Role, SkyspyUser, UserRole

DENIED = (401, 403)


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
def _role(name, perms, priority=10):
    role, _ = Role.objects.get_or_create(
        name=name,
        defaults={"display_name": name.title(), "permissions": list(perms), "priority": priority},
    )
    return role


def _user(username, *roles, superuser=False):
    if superuser:
        user = User.objects.create_superuser(username, f"{username}@test.local", "pw")
    else:
        user = User.objects.create_user(username=username, password="pw", email=f"{username}@test.local")
    SkyspyUser.objects.get_or_create(user=user, defaults={"display_name": username})
    for role in roles:
        UserRole.objects.create(user=user, role=role)
    return user


@pytest.fixture
def admin_role(db):
    return _role("admin", DEFAULT_ROLES["admin"]["permissions"], priority=40)


@pytest.fixture
def superadmin_role(db):
    return _role("superadmin", ALL_PERMISSIONS, priority=100)


@pytest.fixture
def admin_user(db, admin_role):
    return _user("gate_admin", admin_role)


@pytest.fixture
def plain_user(db):
    return _user("gate_plain")


@pytest.fixture
def superuser(db):
    return _user("gate_root", superuser=True)


def _fake_request(user, scopes=None, method="GET"):
    return SimpleNamespace(user=user, api_key_scopes=scopes, method=method)


# --------------------------------------------------------------------------- #
# Central fix: anonymous writes in public mode
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestPublicModeAnonymousWrites:
    @pytest.mark.parametrize(
        "method,url",
        [
            ("post", "/api/v1/tasks/purge/"),
            ("post", "/api/v1/tasks/some-task-id/revoke/"),
            ("delete", "/api/v1/antenna/cleanup/"),
            ("post", "/api/v1/notams/refresh/"),
            ("post", "/api/v1/airframes/ABC123/refresh/"),
            ("post", "/api/v1/cannonball/known-aircraft/"),
            ("patch", "/api/v1/notifications/config/"),
            ("post", "/api/v1/notifications/test/"),
        ],
    )
    def test_anonymous_write_denied(self, api_client, method, url):
        response = getattr(api_client, method)(url, {}, format="json")
        assert response.status_code in DENIED, f"{method.upper()} {url} -> {response.status_code}"

    def test_anonymous_cannot_read_task_results(self, api_client):
        assert api_client.get("/api/v1/tasks/").status_code in DENIED
        assert api_client.get("/api/v1/tasks/active/").status_code in DENIED

    def test_anonymous_reads_stay_public(self, api_client):
        assert api_client.get("/api/v1/watchlist/").status_code == 200
        assert api_client.get("/api/v1/notifications/config/").status_code == 200
        assert api_client.get("/api/v1/cannonball/known-aircraft/").status_code == 200

    def test_watchlist_anonymous_write_is_deliberate(self, api_client):
        response = api_client.post("/api/v1/watchlist/", {"hex": "abc123"}, format="json")
        assert response.status_code == 201
        assert response.json()["hex"] == "ABC123"

    def test_authenticated_write_allowed_in_public_mode(self, api_client, plain_user):
        api_client.force_authenticate(user=plain_user)
        with patch("skyspy.tasks.notams.refresh_notams.delay"):
            assert api_client.post("/api/v1/notams/refresh/").status_code == 200

    @override_settings(DEV_MODE=True)
    def test_dev_mode_keeps_bypass(self, api_client):
        with patch("skyspy.tasks.notams.refresh_notams.delay"):
            assert api_client.post("/api/v1/notams/refresh/").status_code == 200

    def test_permission_unit_opt_in(self):
        perm = FeatureBasedPermission()
        anon = _fake_request(AnonymousUser(), method="POST")

        closed = SimpleNamespace(http_method_names=["get", "post"], post=lambda: None, action="create")
        assert perm.has_permission(anon, closed) is False

        opted = SimpleNamespace(
            http_method_names=["get", "post"], post=lambda: None, action="create", allow_anonymous_write=True
        )
        assert perm.has_permission(anon, opted) is True

        per_action = SimpleNamespace(
            http_method_names=["get", "post"],
            post=lambda: None,
            action="acknowledge",
            anonymous_write_actions={"acknowledge"},
        )
        assert perm.has_permission(anon, per_action) is True
        per_action.action = "destroy"
        assert perm.has_permission(anon, per_action) is False

        # Reads are untouched.
        assert perm.has_permission(_fake_request(AnonymousUser(), method="GET"), closed) is True


# --------------------------------------------------------------------------- #
# Task results / global notification config need system.manage
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestSystemManageGates:
    def test_plain_user_cannot_purge_or_revoke(self, api_client, plain_user):
        api_client.force_authenticate(user=plain_user)
        assert api_client.post("/api/v1/tasks/purge/", {}, format="json").status_code == 403
        assert api_client.post("/api/v1/tasks/abc/revoke/", {}, format="json").status_code == 403

    def test_plain_user_can_read_tasks(self, api_client, plain_user):
        api_client.force_authenticate(user=plain_user)
        assert api_client.get("/api/v1/tasks/").status_code == 200

    def test_superuser_can_purge(self, api_client, superuser):
        api_client.force_authenticate(user=superuser)
        assert api_client.post("/api/v1/tasks/purge/", {"days": 30}, format="json").status_code == 200

    def test_plain_user_cannot_change_or_fire_global_config(self, api_client, plain_user):
        api_client.force_authenticate(user=plain_user)
        response = api_client.patch("/api/v1/notifications/config/", {"enabled": False}, format="json")
        assert response.status_code == 403
        assert api_client.post("/api/v1/notifications/test/", {}, format="json").status_code == 403

    def test_admin_can_change_global_config(self, api_client, admin_user):
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch("/api/v1/notifications/config/", {"cooldown_seconds": 120}, format="json")
        assert response.status_code == 200

    def test_plain_user_cannot_cleanup_antenna(self, api_client, plain_user):
        api_client.force_authenticate(user=plain_user)
        assert api_client.delete("/api/v1/antenna/cleanup/").status_code == 403


# --------------------------------------------------------------------------- #
# Scoped API keys vs role-style permission classes
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestScopedApiKeys:
    def test_system_manage_requires_scope(self, superuser):
        perm = HasSystemManagePermission()
        assert perm.has_permission(_fake_request(superuser, scopes=["aircraft.view"]), None) is False
        assert perm.has_permission(_fake_request(superuser, scopes=["system.manage"]), None) is True
        # Unscoped key / session: all of the owner's permissions.
        assert perm.has_permission(_fake_request(superuser, scopes=[]), None) is True
        assert perm.has_permission(_fake_request(superuser, scopes=None), None) is True

    def test_superadmin_requires_scope(self, superuser):
        perm = IsSuperAdmin()
        assert perm.has_permission(_fake_request(superuser, scopes=["aircraft.view"]), None) is False
        assert perm.has_permission(_fake_request(superuser, scopes=None), None) is True

    def test_require_authenticated_uses_declared_scope(self, superuser):
        perm = RequireAuthenticated()
        view = SimpleNamespace(required_api_key_scope="system.view_metrics")
        assert perm.has_permission(_fake_request(superuser, scopes=["aircraft.view"]), view) is False
        assert perm.has_permission(_fake_request(superuser, scopes=["system.view_metrics"]), view) is True
        # A scoped key on a view declaring no scope is denied, not treated as unscoped.
        assert perm.has_permission(_fake_request(superuser, scopes=["aircraft.view"]), SimpleNamespace()) is False
        assert perm.has_permission(_fake_request(superuser, scopes=None), SimpleNamespace()) is True

    def test_require_permissions_rbac_outside_public_mode(self, plain_user, admin_user):
        perm = RequirePermissions.with_perms("system.manage")()
        # Public mode: authentication only.
        assert perm.has_permission(_fake_request(plain_user), None) is True
        assert perm.has_permission(_fake_request(AnonymousUser()), None) is False
        with override_settings(AUTH_MODE="hybrid"):
            assert perm.has_permission(_fake_request(plain_user), None) is False
            assert perm.has_permission(_fake_request(admin_user), None) is True


# --------------------------------------------------------------------------- #
# API-key / user / role escalation
# --------------------------------------------------------------------------- #
def _key(user, name="k"):
    raw, key_hash, prefix = APIKey.generate_key()
    return APIKey.objects.create(user=user, name=name, key_hash=key_hash, key_prefix=prefix, scopes=[])


@pytest.mark.django_db
class TestAdminEscalation:
    def test_admin_cannot_regenerate_superuser_key(self, api_client, admin_user, superuser):
        key = _key(superuser)
        old_hash = key.key_hash
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(f"/api/v1/admin/api-keys/{key.id}/regenerate/")
        assert response.status_code == 403
        key.refresh_from_db()
        assert key.key_hash == old_hash

    def test_admin_cannot_rescope_others_key(self, api_client, admin_user, plain_user):
        key = _key(plain_user)
        api_client.force_authenticate(user=admin_user)
        response = api_client.patch(f"/api/v1/admin/api-keys/{key.id}/", {"name": "pwned"}, format="json")
        assert response.status_code == 403
        key.refresh_from_db()
        assert key.is_active is True and key.name == "k"

    def test_admin_can_revoke_key_of_account_it_does_not_outrank(self, api_client, admin_user, plain_user):
        """Revoking yields no credential, so a user manager may cut off a lesser account's key."""
        key = _key(plain_user)
        api_client.force_authenticate(user=admin_user)
        assert api_client.delete(f"/api/v1/admin/api-keys/{key.id}/").status_code == 204
        key.refresh_from_db()
        assert key.is_active is False

    def test_admin_cannot_revoke_superuser_key(self, api_client, admin_user, superuser):
        key = _key(superuser)
        api_client.force_authenticate(user=admin_user)
        assert api_client.delete(f"/api/v1/admin/api-keys/{key.id}/").status_code == 403
        key.refresh_from_db()
        assert key.is_active is True

    def test_plain_user_cannot_revoke_others_key(self, api_client, plain_user, admin_user):
        key = _key(admin_user)
        api_client.force_authenticate(user=plain_user)
        assert api_client.delete(f"/api/v1/admin/api-keys/{key.id}/").status_code == 403
        key.refresh_from_db()
        assert key.is_active is True

    def test_owner_can_regenerate_own_key(self, api_client, admin_user):
        key = _key(admin_user)
        old_hash = key.key_hash
        api_client.force_authenticate(user=admin_user)
        response = api_client.post(f"/api/v1/admin/api-keys/{key.id}/regenerate/")
        assert response.status_code == 200
        key.refresh_from_db()
        assert key.key_hash != old_hash

    def test_admin_cannot_reset_superuser_password(self, api_client, admin_user, superuser):
        api_client.force_authenticate(user=admin_user)
        profile = superuser.skyspy_profile
        response = api_client.patch(
            f"/api/v1/admin/users/{profile.user_id}/", {"password": "Hijacked-Pass-123!"}, format="json"
        )
        assert response.status_code == 403
        superuser.refresh_from_db()
        assert superuser.check_password("pw")

    def test_admin_can_edit_lesser_user(self, api_client, admin_user, plain_user):
        api_client.force_authenticate(user=admin_user)
        profile = plain_user.skyspy_profile
        response = api_client.patch(f"/api/v1/admin/users/{profile.user_id}/", {"first_name": "Renamed"}, format="json")
        assert response.status_code == 200
        plain_user.refresh_from_db()
        assert plain_user.first_name == "Renamed"

    def test_assign_role_enforces_subset_rule(self, api_client, admin_user, plain_user):
        # A role carrying a permission the admin lacks (users.delete).
        powerful = _role("gate_powerful", ["users.delete", "roles.create"])
        api_client.force_authenticate(user=admin_user)
        profile = plain_user.skyspy_profile
        response = api_client.post(
            f"/api/v1/admin/users/{profile.user_id}/assign_role/", {"role_id": powerful.id}, format="json"
        )
        assert response.status_code == 403
        assert not UserRole.objects.filter(user=plain_user, role=powerful).exists()

    def test_update_roles_does_not_strip_out_of_reach_roles(self, api_client, admin_user, plain_user):
        powerful = _role("gate_powerful2", ["users.delete"])
        UserRole.objects.create(user=plain_user, role=powerful)
        api_client.force_authenticate(user=admin_user)
        # plain_user now outranks the admin (holds users.delete) -> edit refused outright.
        profile = plain_user.skyspy_profile
        response = api_client.patch(f"/api/v1/admin/users/{profile.user_id}/", {"roles": []}, format="json")
        assert response.status_code == 403
        assert UserRole.objects.filter(user=plain_user, role=powerful).exists()


# --------------------------------------------------------------------------- #
# OIDC: roles follow the IdP (revocation)
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestOidcRoleSync:
    def test_system_assigned_roles_are_revoked_manual_kept(self, plain_user, admin_user):
        from skyspy.auth.backends import OIDCAuthenticationBackend
        from skyspy.models.auth import OIDCClaimMapping

        mapped = _role("gate_mapped", ["aircraft.view"])
        manual = _role("gate_manual", ["alerts.view"])
        _role("viewer", ["aircraft.view"])
        OIDCClaimMapping.objects.create(
            name="ops", claim_name="groups", match_type="exact", claim_value="ops", role=mapped
        )
        UserRole.objects.create(user=plain_user, role=manual, assigned_by=admin_user)

        backend = OIDCAuthenticationBackend()
        backend._assign_roles_from_claims(plain_user, {"groups": ["ops"]})
        assert UserRole.objects.filter(user=plain_user, role=mapped).exists()

        # Removed from the IdP group: the mapped role goes, the hand-assigned one stays.
        backend._assign_roles_from_claims(plain_user, {"groups": []})
        assert not UserRole.objects.filter(user=plain_user, role=mapped).exists()
        assert UserRole.objects.filter(user=plain_user, role=manual).exists()


# --------------------------------------------------------------------------- #
# SSRF gate on notification test actions
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestNotificationTestSsrfGate:
    def test_channel_test_blocked_url_never_reaches_apprise(self, api_client, plain_user):
        channel = NotificationChannel.objects.create(
            name="internal", channel_type="webhook", apprise_url="json://169.254.169.254/latest", owner=plain_user
        )
        api_client.force_authenticate(user=plain_user)
        with (
            patch("skyspy.services.notifications.webhook_delivery_allowed", return_value=False) as gate,
            patch("apprise.Apprise") as apprise_cls,
        ):
            response = api_client.post(f"/api/v1/notifications/channels/{channel.id}/test/", {}, format="json")
        assert response.status_code == 400
        gate.assert_called_once()
        apprise_cls.assert_not_called()

    def test_channel_test_requires_edit_rights(self, api_client, plain_user, admin_role):
        owner = _user("gate_channel_owner")
        channel = NotificationChannel.objects.create(
            name="mine", channel_type="webhook", apprise_url="json://example.com/hook", owner=owner, is_global=True
        )
        api_client.force_authenticate(user=plain_user)
        with patch("apprise.Apprise") as apprise_cls:
            response = api_client.post(f"/api/v1/notifications/channels/{channel.id}/test/", {}, format="json")
        assert response.status_code == 403
        apprise_cls.assert_not_called()


# --------------------------------------------------------------------------- #
# Owner scoping
# --------------------------------------------------------------------------- #
@pytest.mark.django_db
class TestOwnerScoping:
    def test_anonymous_sees_only_ownerless_cannonball_alerts(self, api_client, plain_user):
        from skyspy.models import CannonballAlert, CannonballSession

        session = CannonballSession.objects.create(icao_hex="ABC123")
        CannonballAlert.objects.create(
            session=session, alert_type="overhead", title="private", message="m", user=plain_user
        )
        CannonballAlert.objects.create(session=session, alert_type="overhead", title="shared", message="m")

        data = api_client.get("/api/v1/cannonball/alerts/").json()
        assert data["count"] == 1

        # Anonymous can no longer acknowledge anything.
        assert api_client.post("/api/v1/cannonball/alerts/acknowledge-all/").status_code in DENIED
        assert CannonballAlert.objects.filter(acknowledged=True).count() == 0

    def test_alert_aggregates_hide_private_rules(self, api_client, plain_user):
        owner = _user("gate_rule_owner")
        private = AlertRule.objects.create(name="private", owner=owner, visibility="private")
        public = AlertRule.objects.create(name="public", owner=owner, visibility="public")
        now = timezone.now()
        for rule in (private, public):
            AlertAggregate.objects.create(
                rule=rule, window_start=now - timedelta(minutes=5), window_end=now, trigger_count=1
            )

        api_client.force_authenticate(user=plain_user)
        response = api_client.get("/api/v1/alerts/history/aggregated/")
        assert response.status_code == 200
        body = response.json()
        rows = body if isinstance(body, list) else body.get("aggregates", body.get("results", []))
        assert len(rows) == 1

    def test_toggle_requires_edit_rights(self, api_client, plain_user):
        owner = _user("gate_toggle_owner")
        rule = AlertRule.objects.create(name="theirs", owner=owner, visibility="public", enabled=True)
        api_client.force_authenticate(user=plain_user)
        assert api_client.post(f"/api/v1/alerts/rules/{rule.id}/toggle/").status_code == 403
        rule.refresh_from_db()
        assert rule.enabled is True

    def test_bulk_actions_do_not_500_for_anonymous(self, api_client):
        owned = AlertRule.objects.create(name="owned", owner=_user("gate_bulk_owner"), enabled=True)
        response = api_client.post(
            "/api/v1/alerts/rules/bulk_toggle/", {"rule_ids": [owned.id], "enabled": False}, format="json"
        )
        assert response.status_code < 500
        owned.refresh_from_db()
        assert owned.enabled is True

        response = api_client.post("/api/v1/alerts/rules/bulk_delete/", {"rule_ids": [owned.id]}, format="json")
        assert response.status_code < 500
        assert AlertRule.objects.filter(id=owned.id).exists()

    def test_cannot_attach_foreign_private_channel(self, api_client, plain_user):
        victim = _user("gate_channel_victim")
        channel = NotificationChannel.objects.create(
            name="victim", channel_type="webhook", apprise_url="json://example.com/h", owner=victim, is_global=False
        )
        api_client.force_authenticate(user=plain_user)
        response = api_client.post(
            "/api/v1/alerts/rules/",
            {"name": "leak", "type": "icao", "value": "ABC123", "notification_channel_ids": [channel.id]},
            format="json",
        )
        assert response.status_code == 400
        assert not AlertRule.objects.filter(name="leak").exists()


# --------------------------------------------------------------------------- #
# Input validation that used to 500
# --------------------------------------------------------------------------- #
class TestParamHelpers:
    def test_parse_int_survives_overflow_and_junk(self):
        assert parse_int({"n": "1e400"}, "n", 7) == 7
        assert parse_int({"n": "abc"}, "n", 7) == 7
        assert parse_int({"n": "99999999999999999999"}, "n", 7, max_value=100) == 100
        assert parse_int({"n": "-5"}, "n", 7, min_value=1) == 1

    def test_parse_float_rejects_non_finite(self):
        assert parse_float({"x": "nan"}, "x", 2.5) == 2.5
        assert parse_float({"x": "inf"}, "x", 2.5) == 2.5
        assert parse_float({"x": "3.5"}, "x", 2.5, max_value=3.0) == 3.0

    def test_parse_lat_lon_needs_both_and_in_range(self):
        assert parse_lat_lon({"lat": "34.1", "lon": "-118.2"}) == (34.1, -118.2)
        assert parse_lat_lon({"lat": "", "lon": "5"}) == (None, None)
        assert parse_lat_lon({"lat": "nan", "lon": "5"}) == (None, None)
        assert parse_lat_lon({"lat": "91", "lon": "5"}) == (None, None)


@pytest.mark.django_db
class TestInputValidation:
    @pytest.mark.parametrize(
        "url",
        [
            "/api/v1/alerts/history/?hours=99999999999999999999",
            "/api/v1/acars/?hours=99999999999999999999",
            "/api/v1/cannonball/alerts/?hours=99999999999999999999",
            "/api/v1/cannonball/sessions/?hours=99999999999999999999",
            "/api/v1/sightings/?hours=1e400",
            "/api/v1/acars/?limit=-1",
        ],
    )
    def test_huge_params_do_not_500(self, api_client, url):
        assert api_client.get(url).status_code < 500

    def test_watchlist_rejects_bad_hex_and_long_fields(self, api_client):
        assert api_client.post("/api/v1/watchlist/", {"hex": "not-a-hex!"}, format="json").status_code == 400
        assert api_client.post("/api/v1/watchlist/", {"hex": ["a"]}, format="json").status_code == 400
        too_long = {"hex": "ABC123", "registration": "X" * 21}
        assert api_client.post("/api/v1/watchlist/", too_long, format="json").status_code == 400
        # Widened columns: 7-char non-ICAO hex, 20-char registration, 10-char type.
        ok = {"hex": "~abc123", "registration": "N" * 20, "type_code": "T" * 10}
        response = api_client.post("/api/v1/watchlist/", ok, format="json")
        assert response.status_code == 201
        assert response.json()["hex"] == "~ABC123"

    def test_watchlist_import_skips_bad_rows(self, api_client):
        payload = {"watchList": [{"hex": "abc123", "type": "B738"}, "junk", {"hex": ""}, {"hex": "bad hex!"}]}
        response = api_client.post("/api/v1/watchlist/import/", payload, format="json")
        assert response.status_code == 200
        body = response.json()
        assert body["added"] == 1 and body["skipped"] == 3

    def test_acars_detail_not_limited_to_24h(self, api_client):
        from skyspy.tests.factories import AcarsMessageFactory

        old = AcarsMessageFactory(timestamp=timezone.now() - timedelta(days=3))
        assert api_client.get(f"/api/v1/acars/{old.id}/").status_code == 200
        # The list keeps its default 24h window.
        listed = api_client.get("/api/v1/acars/").json()
        rows = listed.get("messages", listed.get("results", []))
        assert all(row["id"] != old.id for row in rows)


@pytest.mark.django_db
class TestAssistantAndChatValidation:
    @pytest.fixture
    def ai_user(self, settings):
        settings.ASSISTANT_ENABLED = True
        return _user("gate_ai", superuser=True)

    def test_ask_with_non_dict_body_is_not_500(self, api_client, ai_user):
        api_client.force_authenticate(user=ai_user)
        with patch("skyspy.api.assistant.agent.ask", return_value={"status": "empty_query"}) as ask:
            response = api_client.post("/api/v1/assistant/ask/", ["not", "a", "dict"], format="json")
            assert response.status_code == 200
            assert ask.call_args.args[0] == ""
            response = api_client.post("/api/v1/assistant/ask/", {"query": {"nested": 1}}, format="json")
            assert response.status_code == 200
            assert ask.call_args.args[0] == ""

    def test_chat_messages_validated(self, api_client, ai_user):
        api_client.force_authenticate(user=ai_user)
        sid = api_client.post("/api/v1/assistant/sessions/", {}, format="json").data["id"]
        url = f"/api/v1/assistant/sessions/{sid}/messages/"

        def post(messages):
            return api_client.post(url, {"messages": messages}, format="json")

        assert post([{"role": "system", "text": "x"}]).status_code == 400
        assert post([{"role": "user", "text": {"a": 1}}]).status_code == 400
        assert post([{"role": "user", "text": "x" * 100_001}]).status_code == 400
        assert post([{"role": "user", "text": "x"}] * 51).status_code == 400
        assert post(["junk"]).status_code == 400
        assert post([{"role": "user", "text": "ok"}, {"role": "assistant", "text": "fine"}]).status_code == 201


# --------------------------------------------------------------------------- #
# Throttles
# --------------------------------------------------------------------------- #
class TestThrottleRates:
    def test_auth_and_upload_rates_come_from_settings(self, settings):
        from skyspy.api.throttles import AuthRateThrottle, LLMRateThrottle, UploadRateThrottle

        settings.REST_FRAMEWORK = {
            **settings.REST_FRAMEWORK,
            "DEFAULT_THROTTLE_RATES": {"auth": "7/minute", "upload": "3/minute", "llm": "9/minute"},
        }
        assert AuthRateThrottle().get_rate() == "7/minute"
        assert UploadRateThrottle().get_rate() == "3/minute"
        assert LLMRateThrottle().get_rate() == "9/minute"

    def test_unconfigured_scopes_disable_the_throttle(self):
        from skyspy.api.throttles import AuthRateThrottle, LLMRateThrottle

        # Test settings: auth=None, llm absent.
        assert AuthRateThrottle().get_rate() is None
        assert LLMRateThrottle().get_rate() is None

    def test_spoofed_forwarded_for_does_not_change_ident(self, settings):
        from rest_framework.throttling import AnonRateThrottle

        assert settings.REST_FRAMEWORK.get("NUM_PROXIES") == 1

        # Test settings configure no throttle rates, so give this one its own.
        class _Throttle(AnonRateThrottle):
            rate = "1/minute"

        throttle = _Throttle()

        def ident(xff):
            request = RequestFactory().get("/", HTTP_X_FORWARDED_FOR=xff, REMOTE_ADDR="10.0.0.1")
            with patch("rest_framework.throttling.api_settings") as api_settings:
                api_settings.NUM_PROXIES = 1
                return throttle.get_ident(request)

        # The client controls everything left of the proxy-appended address.
        assert ident("1.1.1.1, 203.0.113.9") == ident("2.2.2.2, 203.0.113.9") == "203.0.113.9"
