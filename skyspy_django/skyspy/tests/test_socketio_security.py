"""Regression tests for the Socket.IO audit fixes.

Covers the public-mode request gate, owner scoping (notification channels,
alert history, favourites), feeder-location stripping, the additive safety
event detail fields, bbox normalisation + live-position TTL for map
clustering, owner-scoped alert rooms and oversized snapshot chunking.

Handlers are driven with ``async_to_sync`` from plain pytest functions (never
APITestCase) so ORM work stays on the test's own connection/transaction.
"""

from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import AnonymousUser
from django.contrib.gis.geos import Point
from django.test import override_settings
from django.utils import timezone

from skyspy.models import (
    AircraftFavorite,
    AlertHistory,
    AlertRule,
    LiveAircraftPosition,
    NotificationChannel,
    SafetyEvent,
)
from skyspy.socketio.namespaces.main import MainNamespace
from skyspy.socketio.namespaces.mixins.aircraft import AircraftHandlerMixin

PUBLIC_ENFORCED = {"AUTH_MODE": "public", "DEV_MODE": False}


def _check(namespace, request_type, user, scopes=None):
    mock_sio = MagicMock()
    mock_sio.get_session = AsyncMock(return_value={"user": user, "api_key_scopes": scopes})
    with patch("skyspy.socketio.namespaces.main.sio", mock_sio):
        return async_to_sync(namespace._check_request_permission)("sid", request_type)


@pytest.fixture
def namespace():
    return MainNamespace("/")


@pytest.fixture
def alice(django_user_model):
    return django_user_model.objects.create_user(username="alice", password="pw")


@pytest.fixture
def bob(django_user_model):
    return django_user_model.objects.create_user(username="bob", password="pw")


@pytest.fixture
def root(django_user_model):
    return django_user_model.objects.create_superuser(username="root", password="pw")


# ---------------------------------------------------------------------------
# Public-mode request gate
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "request_type",
    [
        "system-info",
        "system-databases",
        "alert-rule-create",
        "alert-rule-delete",
        "notification-channel-create",
        "notification-channel-update",
        "notification-channel-delete",
        "notification-channel-test",
    ],
)
def test_public_mode_denies_anonymous_write_and_sensitive_requests(namespace, request_type):
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, request_type, AnonymousUser()) is False


def test_public_mode_allows_anonymous_safety_acknowledge(namespace):
    """Mirrors REST: SafetyEventViewSet opts acknowledge into anonymous writes."""
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, "safety-acknowledge", AnonymousUser()) is True


@pytest.mark.parametrize(
    "alias",
    [
        "alert_rule_create",  # underscore spelling of a listed write type
        "notification_channel_delete",
        "database-stats",  # getattr path to the system-databases handler
        "database_stats",
        "system_info",
    ],
)
def test_public_mode_gate_cannot_be_bypassed_by_handler_alias(namespace, alias):
    """on_request resolves ``_handle_<type>`` by getattr before the dispatch
    table, so unlisted spellings reach gated handlers and must be gated too."""
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, alias, AnonymousUser()) is False


@pytest.mark.parametrize("request_type", ["status", "aircraft-snapshot", "aircraft-clusters", "alert-rules", "metars"])
def test_public_mode_still_allows_anonymous_reads(namespace, request_type):
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, request_type, AnonymousUser()) is True


@pytest.mark.django_db
def test_public_mode_allows_authenticated_user_for_gated_requests(namespace, alice):
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, "system-info", alice) is True
        assert _check(namespace, "notification-channel-delete", alice) is True


@pytest.mark.django_db
def test_public_mode_gated_request_respects_api_key_scopes(namespace, alice):
    with override_settings(**PUBLIC_ENFORCED):
        assert _check(namespace, "alert-rule-create", alice, scopes=["aircraft.view"]) is False


def test_dev_mode_relaxes_public_gate(namespace):
    with override_settings(AUTH_MODE="public", DEV_MODE=True):
        assert _check(namespace, "system-info", AnonymousUser()) is True
        assert _check(namespace, "notification-channel-delete", AnonymousUser()) is True


@pytest.mark.django_db
def test_public_mode_socket_auth_identifies_token_holder(alice):
    """Public mode used to ignore tokens entirely, so a signed-in user could
    never pass the gate. A valid token is honoured; a bad one stays anonymous."""
    from rest_framework_simplejwt.tokens import AccessToken

    from skyspy.socketio.middleware.auth import authenticate_socket

    token = str(AccessToken.for_user(alice))
    with override_settings(AUTH_MODE="public"):
        user, error, _scopes = async_to_sync(authenticate_socket)({"token": token})
        assert error is None
        assert user.is_authenticated and user.pk == alice.pk

        user, error, _scopes = async_to_sync(authenticate_socket)({"token": "not-a-token"})
        assert error is None
        assert not user.is_authenticated


# ---------------------------------------------------------------------------
# Feeder location
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_status_hides_feeder_location_from_anonymous(namespace, alice):
    with override_settings(DEV_MODE=False, FEEDER_LAT=47.5, FEEDER_LON=-122.0):
        anon = async_to_sync(namespace._handle_status)({"_user": AnonymousUser()})
        # Key stays on the wire; values are withheld.
        assert anon["location"] == {"latitude": None, "longitude": None}

        authed = async_to_sync(namespace._handle_status)({"_user": alice})
        assert authed["location"] == {"latitude": 47.5, "longitude": -122.0}

        detailed = async_to_sync(namespace._handle_system_status)({"_user": AnonymousUser()})
        assert detailed["feeder"] == {"latitude": None, "longitude": None}

    with override_settings(DEV_MODE=True, FEEDER_LAT=47.5, FEEDER_LON=-122.0):
        dev = async_to_sync(namespace._handle_status)({"_user": AnonymousUser()})
        assert dev["location"] == {"latitude": 47.5, "longitude": -122.0}


# ---------------------------------------------------------------------------
# Notification channels
# ---------------------------------------------------------------------------


def _channel(name, owner=None, is_global=False, url="discord://123456/secret-token"):
    return NotificationChannel.objects.create(
        name=name, channel_type="discord", apprise_url=url, owner=owner, is_global=is_global
    )


@pytest.mark.django_db
def test_notification_channels_are_owner_scoped_and_masked(namespace, alice, bob, root):
    NotificationChannel.objects.all().delete()
    _channel("alice-private", owner=alice)
    _channel("bob-private", owner=bob)
    _channel("shared", owner=bob, is_global=True)
    _channel("ownerless")

    with override_settings(DEV_MODE=False):

        def names(user):
            return {c["name"] for c in async_to_sync(namespace._handle_notification_channels)({"_user": user})}

        assert names(alice) == {"alice-private", "shared"}
        assert names(AnonymousUser()) == {"shared", "ownerless"}
        assert names(root) == {"alice-private", "bob-private", "shared", "ownerless"}

        channels = async_to_sync(namespace._handle_notification_channels)({"_user": alice})
    for channel in channels:
        assert "secret-token" not in str(channel)
        assert "config" not in channel
        assert channel["apprise_url"].startswith("discord://")


@pytest.mark.django_db
def test_notification_channel_write_requires_owner_or_admin(namespace, alice, bob, root):
    NotificationChannel.objects.all().delete()
    shared = _channel("shared", owner=bob, is_global=True)
    private = _channel("bob-private", owner=bob)

    with override_settings(DEV_MODE=False):
        # Visible (global) but not hers: may not edit or delete.
        with pytest.raises(ValueError, match="Permission denied"):
            async_to_sync(namespace._handle_notification_channel_update)(
                {"id": shared.id, "enabled": False, "_user": alice}
            )
        with pytest.raises(ValueError, match="Permission denied"):
            async_to_sync(namespace._handle_notification_channel_delete)({"id": shared.id, "_user": alice})
        # Not visible at all: indistinguishable from missing.
        with pytest.raises(ValueError, match="Channel not found"):
            async_to_sync(namespace._handle_notification_channel_delete)({"id": private.id, "_user": alice})
        with pytest.raises(ValueError, match="Channel not found"):
            async_to_sync(namespace._handle_notification_channel_test)({"id": private.id, "_user": alice})

        shared.refresh_from_db()
        assert shared.enabled is True
        assert NotificationChannel.objects.filter(id=private.id).exists()

        # Owner and admin can.
        updated = async_to_sync(namespace._handle_notification_channel_update)(
            {"id": shared.id, "name": "renamed", "_user": bob}
        )
        assert updated["name"] == "renamed"
        result = async_to_sync(namespace._handle_notification_channel_delete)({"id": private.id, "_user": root})
        assert result["success"] is True
        assert not NotificationChannel.objects.filter(id=private.id).exists()


@pytest.mark.django_db
def test_notification_channel_create_uses_real_fields_and_sets_owner(namespace, alice):
    NotificationChannel.objects.all().delete()
    with override_settings(DEV_MODE=False):
        created = async_to_sync(namespace._handle_notification_channel_create)(
            {
                "name": "My Discord",
                "channel_type": "discord",
                "apprise_url": "discord://123456/secret-token",
                "is_global": True,  # non-admin: ignored
                "_user": alice,
            }
        )

    channel = NotificationChannel.objects.get(name="My Discord")
    assert channel.owner_id == alice.id
    assert channel.is_global is False
    assert channel.apprise_url == "discord://123456/secret-token"
    assert created["id"] == str(channel.id)
    assert "secret-token" not in created["apprise_url"]

    with pytest.raises(ValueError, match="Invalid channel"):
        async_to_sync(namespace._handle_notification_channel_create)({"name": "no url", "_user": alice})


@pytest.mark.django_db
def test_notification_channel_update_keeps_url_when_masked_value_echoed(namespace, alice):
    NotificationChannel.objects.all().delete()
    channel = _channel("mine", owner=alice)
    with override_settings(DEV_MODE=False):
        listed = async_to_sync(namespace._handle_notification_channels)({"_user": alice})[0]
        async_to_sync(namespace._handle_notification_channel_update)(
            {"id": channel.id, "apprise_url": listed["apprise_url"], "name": "mine2", "_user": alice}
        )
    channel.refresh_from_db()
    assert channel.apprise_url == "discord://123456/secret-token"
    assert channel.name == "mine2"


@pytest.mark.django_db
def test_notification_channel_test_is_blocked_by_ssrf_gate(namespace, alice):
    NotificationChannel.objects.all().delete()
    channel = _channel("internal", owner=alice, url="json://10.0.0.5/hook")

    with (
        override_settings(DEV_MODE=False),
        patch("skyspy.services.notifications.webhook_delivery_allowed", return_value=False) as mock_allowed,
        patch("apprise.Apprise") as mock_apprise,
    ):
        result = async_to_sync(namespace._handle_notification_channel_test)({"id": channel.id, "_user": alice})

    mock_allowed.assert_called_once_with("json://10.0.0.5/hook")
    mock_apprise.assert_not_called()
    assert result["success"] is False
    channel.refresh_from_db()
    assert channel.verified is False
    assert channel.last_failure is not None


@pytest.mark.django_db
def test_notification_channel_test_success_marks_verified(namespace, alice):
    NotificationChannel.objects.all().delete()
    channel = _channel("ok", owner=alice)

    with (
        override_settings(DEV_MODE=False),
        patch("skyspy.services.notifications.webhook_delivery_allowed", return_value=True),
        patch("apprise.Apprise") as mock_apprise,
    ):
        mock_apprise.return_value.notify.return_value = True
        result = async_to_sync(namespace._handle_notification_channel_test)({"id": channel.id, "_user": alice})

    assert result == {"success": True, "message": "Test notification sent", "verified": True}
    channel.refresh_from_db()
    assert channel.verified is True


@pytest.mark.django_db
def test_alert_rule_cannot_attach_another_users_private_channel(namespace, alice, bob):
    NotificationChannel.objects.all().delete()
    mine = _channel("mine", owner=alice)
    theirs = _channel("theirs", owner=bob)

    with override_settings(DEV_MODE=False):
        created = async_to_sync(namespace._handle_alert_rule_create)(
            {"name": "r1", "notification_channels": [mine.id, theirs.id], "_user": alice}
        )
    assert created["notification_channels"] == [mine.id]


# ---------------------------------------------------------------------------
# Alert history
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_alert_snapshot_is_owner_scoped(namespace, alice, bob, root):
    AlertHistory.objects.all().delete()
    private_rule = AlertRule.objects.create(name="alice-private", owner=alice, visibility="private")
    public_rule = AlertRule.objects.create(name="bob-public", owner=bob, visibility="public")
    ownerless_rule = AlertRule.objects.create(name="ownerless", visibility="private")
    for rule in (private_rule, public_rule, ownerless_rule):
        AlertHistory.objects.create(rule=rule, rule_name=rule.name, icao_hex="ABC123")

    def names(user):
        snapshot = async_to_sync(namespace._handle_alert_snapshot)({"hours": 24, "_user": user})
        assert snapshot["count"] == len(snapshot["alerts"])
        return {a["rule_name"] for a in snapshot["alerts"]}

    assert names(alice) == {"alice-private", "bob-public"}
    assert names(bob) == {"bob-public"}
    assert names(AnonymousUser()) == {"bob-public", "ownerless"}
    assert names(None) == {"bob-public", "ownerless"}
    assert names(root) == {"alice-private", "bob-public", "ownerless"}


@pytest.mark.django_db
def test_alerts_topic_snapshot_is_per_user_and_never_cached(namespace, alice):
    """The shared per-topic snapshot cache would hand one user's private alert
    history to every other subscriber."""
    mock_sio = MagicMock()
    mock_sio.emit = AsyncMock()
    mock_sio.get_session = AsyncMock(return_value={"user": alice})
    scoped = AsyncMock(return_value={"alerts": [{"rule_name": "mine"}], "count": 1})

    with (
        patch("skyspy.socketio.namespaces.main.sio", mock_sio),
        patch("skyspy.socketio.namespaces.main.snapshot_cache") as mock_cache,
        # close_old_connections would close the test's own transaction
        patch("skyspy.socketio.namespaces.main._recycle_db_connections", AsyncMock()),
        patch.object(namespace, "_get_alert_snapshot", scoped),
    ):
        async_to_sync(namespace._emit_cached_snapshot)("sid", "alerts")

    mock_cache.get_snapshot.assert_not_called()
    mock_cache.set_snapshot.assert_not_called()
    assert scoped.call_args[0][0]["_user"] is alice
    event, payload = mock_sio.emit.call_args[0][0], mock_sio.emit.call_args[0][1]
    assert event == "alert:snapshot"
    assert payload["alerts"] == [{"rule_name": "mine"}]


def test_alert_rooms_and_scoped_broadcast():
    from skyspy.socketio.utils.broadcast import (
        ALERTS_ADMIN_ROOM,
        ALERTS_PUBLIC_ROOM,
        alert_rooms_for_user,
        alert_user_room,
        broadcast_alert_triggered,
    )

    user = MagicMock(is_authenticated=True, is_superuser=False, id=7)
    admin = MagicMock(is_authenticated=True, is_superuser=True, id=1)
    assert alert_rooms_for_user(AnonymousUser()) == [ALERTS_PUBLIC_ROOM]
    assert alert_rooms_for_user(None) == [ALERTS_PUBLIC_ROOM]
    assert alert_rooms_for_user(user) == [ALERTS_PUBLIC_ROOM, alert_user_room(7)]
    assert alert_rooms_for_user(admin) == [ALERTS_PUBLIC_ROOM, ALERTS_ADMIN_ROOM]

    with patch("skyspy.socketio.utils.broadcast.sync_emit", return_value=True) as mock_emit:
        broadcast_alert_triggered({"rule_id": 1}, owner_id=7, visibility="public")
        assert [c.kwargs["room"] for c in mock_emit.call_args_list] == [ALERTS_PUBLIC_ROOM]

        mock_emit.reset_mock()
        broadcast_alert_triggered({"rule_id": 2}, owner_id=None, visibility="private")
        assert [c.kwargs["room"] for c in mock_emit.call_args_list] == [ALERTS_PUBLIC_ROOM]

        mock_emit.reset_mock()
        broadcast_alert_triggered({"rule_id": 3}, owner_id=7, visibility="private", subscriber_user_ids=[9, 7, None])
        rooms = [c.kwargs["room"] for c in mock_emit.call_args_list]
        assert ALERTS_PUBLIC_ROOM not in rooms
        assert sorted(rooms) == sorted([ALERTS_ADMIN_ROOM, alert_user_room(7), alert_user_room(9)])
        assert all(c.args[0] == "alert:triggered" for c in mock_emit.call_args_list)


@pytest.mark.django_db
def test_subscribing_to_alerts_joins_owner_scoped_rooms(namespace, alice):
    from skyspy.socketio.utils.broadcast import ALERTS_PUBLIC_ROOM, alert_user_room

    session = {"user": alice, "api_key_scopes": None, "subscribed_topics": []}
    mock_sio = MagicMock()
    mock_sio.emit = AsyncMock()
    mock_sio.get_session = AsyncMock(return_value=session)
    mock_sio.save_session = AsyncMock()
    mock_sio.enter_room = AsyncMock()
    mock_sio.leave_room = AsyncMock()

    with (
        patch("skyspy.socketio.namespaces.main.sio", mock_sio),
        patch.object(namespace, "_send_topic_snapshots", AsyncMock()),
    ):
        async_to_sync(namespace.on_subscribe)("sid", {"topics": ["alerts"]})
        entered = [c.args[1] for c in mock_sio.enter_room.call_args_list]
        assert entered == ["topic_alerts", ALERTS_PUBLIC_ROOM, alert_user_room(alice.id)]

        async_to_sync(namespace.on_unsubscribe)("sid", {"topics": ["alerts"]})
        left = [c.args[1] for c in mock_sio.leave_room.call_args_list]
        assert left == ["topic_alerts", ALERTS_PUBLIC_ROOM, alert_user_room(alice.id)]


# ---------------------------------------------------------------------------
# Favourites / safety detail
# ---------------------------------------------------------------------------


@pytest.mark.django_db
def test_favorites_stats_only_returns_own_rows(namespace, alice, bob):
    AircraftFavorite.objects.all().delete()
    AircraftFavorite.objects.create(user=alice, icao_hex="AAA111", registration="N1AL", notes="mine")
    AircraftFavorite.objects.create(user=bob, icao_hex="BBB222", registration="N2BO", notes="secret")

    with override_settings(DEV_MODE=False):
        mine = async_to_sync(namespace._handle_favorites_stats)({"_user": alice})
        anon = async_to_sync(namespace._handle_favorites_stats)({"_user": AnonymousUser()})

    assert [f["icao_hex"] for f in mine["favorites"]] == ["AAA111"]
    assert mine["count"] == 1
    assert mine["favorites"][0]["nickname"] == "N1AL"
    assert mine["favorites"][0]["notes"] == "mine"
    assert anon["favorites"] == [] and anon["count"] == 0


@pytest.mark.django_db
def test_safety_event_detail_includes_second_aircraft_and_snapshots(namespace):
    event = SafetyEvent.objects.create(
        event_type="proximity_conflict",
        severity="warning",
        icao_hex="AAA111",
        icao_hex_2="BBB222",
        callsign="UAL1",
        callsign_2="DAL2",
        message="close",
        aircraft_snapshot={"lat": 34.0, "lon": -118.0, "alt_baro": 5000},
        aircraft_snapshot_2={"lat": 34.01, "lon": -118.01, "alt_baro": 5200},
    )

    detail = async_to_sync(namespace._handle_safety_event_detail)({"id": event.id})

    # Existing keys unchanged
    assert detail["icao"] == "AAA111" and detail["icao_hex"] == "AAA111"
    assert detail["latitude"] == 34.0 and detail["longitude"] == -118.0
    # Additive keys
    assert detail["icao_2"] == "BBB222" and detail["icao_hex_2"] == "BBB222"
    assert detail["callsign_2"] == "DAL2"
    assert detail["aircraft_snapshot"] == {"lat": 34.0, "lon": -118.0, "alt_baro": 5000}
    assert detail["aircraft_snapshot_2"]["alt_baro"] == 5200

    missing = async_to_sync(namespace._handle_safety_event_detail)({"id": "not-a-number"})
    assert missing["error"] == "not_found"


# ---------------------------------------------------------------------------
# Map clustering: bbox + TTL
# ---------------------------------------------------------------------------


def test_bbox_envelopes_normalisation():
    env = AircraftHandlerMixin._bbox_envelopes
    world = [(-180.0, -90.0, 180.0, 90.0)]

    assert env({"north": 50, "south": 30, "east": -110, "west": -125}) == [(-125.0, 30.0, -110.0, 50.0)]
    # Leaflet's unwrapped view across the antimeridian -> two envelopes.
    assert env({"north": 10, "south": -10, "east": 190, "west": 170}) == [
        (170.0, -10.0, 180.0, 10.0),
        (-180.0, -10.0, -170.0, 10.0),
    ]
    # Already-wrapped west > east means the same thing, not its complement.
    assert env({"north": 10, "south": -10, "east": -170, "west": 170}) == [
        (170.0, -10.0, 180.0, 10.0),
        (-180.0, -10.0, -170.0, 10.0),
    ]
    # Panned a whole world over.
    assert env({"north": 10, "south": -10, "east": 250, "west": 235}) == [(-125.0, -10.0, -110.0, 10.0)]
    # Wider than the world, swapped/out-of-range latitudes.
    assert env({"north": -200, "south": 200, "east": 400, "west": -400}) == [(-180.0, -90.0, 180.0, 90.0)]
    assert env({"north": 10, "south": 20, "east": 5, "west": 0}) == [(0.0, 10.0, 5.0, 20.0)]
    # Garbage falls back to the whole world.
    assert env({"north": "nan", "south": 0, "east": 1, "west": 0}) == world
    assert env({"north": float("inf"), "south": 0, "east": 1, "west": 0}) == world
    assert env(None) == world
    assert env("junk") == world


@pytest.mark.django_db
def test_clusters_span_the_antimeridian():
    LiveAircraftPosition.objects.all().delete()
    LiveAircraftPosition.objects.create(icao_hex="WEST01", geom=Point(175.0, 0.0, srid=4326))
    LiveAircraftPosition.objects.create(icao_hex="EAST01", geom=Point(-175.0, 0.0, srid=4326))
    LiveAircraftPosition.objects.create(icao_hex="FAR001", geom=Point(0.0, 0.0, srid=4326))
    mixin = AircraftHandlerMixin()
    bbox = {"north": 10, "south": -10, "east": 190, "west": 170}

    raw = async_to_sync(mixin._get_aircraft_clusters)({"zoom": 12, "bbox": bbox})
    assert {a["hex"] for a in raw["aircraft"]} == {"WEST01", "EAST01"}

    clustered = async_to_sync(mixin._get_aircraft_clusters)({"zoom": 4, "bbox": bbox})
    assert clustered["clustered"] is True
    assert clustered["count"] == 2


@pytest.mark.django_db
def test_clusters_ignore_positions_older_than_ttl():
    """If the prune cannot run (worker/feed down) stale rows must still not be
    served as live traffic."""
    LiveAircraftPosition.objects.all().delete()
    LiveAircraftPosition.objects.create(icao_hex="FRESH1", geom=Point(-118.0, 34.0, srid=4326))
    stale = LiveAircraftPosition.objects.create(icao_hex="STALE1", geom=Point(-118.1, 34.1, srid=4326))
    LiveAircraftPosition.objects.filter(pk=stale.pk).update(updated_at=timezone.now() - timedelta(seconds=10_000))
    mixin = AircraftHandlerMixin()
    bbox = {"north": 35, "south": 33, "east": -117, "west": -119}

    with override_settings(LIVE_POSITION_TTL=90):
        raw = async_to_sync(mixin._get_aircraft_clusters)({"zoom": 12, "bbox": bbox})
        clustered = async_to_sync(mixin._get_aircraft_clusters)({"zoom": 4, "bbox": bbox})

    assert [a["hex"] for a in raw["aircraft"]] == ["FRESH1"]
    assert clustered["count"] == 1


@pytest.mark.django_db
def test_clusters_tolerate_invalid_zoom_and_bbox():
    LiveAircraftPosition.objects.all().delete()
    LiveAircraftPosition.objects.create(icao_hex="AAA001", geom=Point(-118.0, 34.0, srid=4326))
    mixin = AircraftHandlerMixin()

    result = async_to_sync(mixin._get_aircraft_clusters)({"zoom": "nan", "bbox": {"north": "x"}})
    assert result["clustered"] is True
    assert result["count"] == 1


# ---------------------------------------------------------------------------
# Oversized aircraft snapshot
# ---------------------------------------------------------------------------


def test_large_aircraft_snapshot_is_split_into_additive_frames(namespace):
    total = namespace.AIRCRAFT_SNAPSHOT_CHUNK * 2 + 3
    data = {
        "aircraft": [{"hex": f"{i:06X}"} for i in range(total)],
        "count": total,
        "timestamp": "2026-01-01T00:00:00Z",
    }
    mock_sio = MagicMock()
    mock_sio.emit = AsyncMock()

    with patch("skyspy.socketio.namespaces.main.sio", mock_sio):
        async_to_sync(namespace._emit_snapshot)("sid", "aircraft", "aircraft:snapshot", data)

    events = [(c.args[0], c.args[1]) for c in mock_sio.emit.call_args_list]
    assert [name for name, _ in events] == ["aircraft:snapshot", "aircraft:update", "aircraft:update"]
    snapshot = events[0][1]
    assert len(snapshot["aircraft"]) == namespace.AIRCRAFT_SNAPSHOT_CHUNK
    assert snapshot["count"] == total  # total, not the chunk size
    assert all(p["type"] == "full" and p["count"] == total for _, p in events[1:])
    sent = [ac["hex"] for _, payload in events for ac in payload["aircraft"]]
    assert sent == [ac["hex"] for ac in data["aircraft"]]
    # The caller's (cached) payload is not mutated.
    assert len(data["aircraft"]) == total


def test_small_snapshot_is_emitted_unchanged(namespace):
    data = {"aircraft": [{"hex": "ABC123"}], "count": 1, "timestamp": "t"}
    mock_sio = MagicMock()
    mock_sio.emit = AsyncMock()
    with patch("skyspy.socketio.namespaces.main.sio", mock_sio):
        async_to_sync(namespace._emit_snapshot)("sid", "aircraft", "aircraft:snapshot", data)
    mock_sio.emit.assert_called_once()
    assert mock_sio.emit.call_args[0][1] is data
