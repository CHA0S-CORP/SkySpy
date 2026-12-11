"""Alert rule handlers for MainNamespace."""

import logging
from datetime import timedelta

from asgiref.sync import sync_to_async
from django.utils import timezone

from skyspy.socketio.namespaces.mixins import parse_int_param

logger = logging.getLogger(__name__)


class AlertHandlerMixin:
    """Alert rule CRUD and alert history snapshot."""

    async def _handle_alert_rules(self, params: dict):
        """List all alert rules."""
        return await self._get_alert_rules(params)

    async def _handle_alert_rule_create(self, params: dict):
        """Create a new alert rule."""
        return await self._create_alert_rule(params)

    async def _handle_alert_rule_update(self, params: dict):
        """Update an existing alert rule."""
        rule_id = params.get("id")
        if not rule_id:
            raise ValueError("Missing rule id")
        return await self._update_alert_rule(rule_id, params)

    async def _handle_alert_rule_delete(self, params: dict):
        """Delete an alert rule."""
        rule_id = params.get("id")
        if not rule_id:
            raise ValueError("Missing rule id")
        return await self._delete_alert_rule(rule_id, params.get("_user"))

    async def _handle_alert_rule_toggle(self, params: dict):
        """Toggle an alert rule's enabled status."""
        rule_id = params.get("id")
        if not rule_id:
            raise ValueError("Missing rule id")
        enabled = params.get("enabled")
        return await self._toggle_alert_rule(rule_id, enabled, params.get("_user"))

    async def _handle_alert_snapshot(self, params: dict):
        """Get alerts snapshot."""
        return await self._get_alert_snapshot(params)

    # -----------------------------------------------------------------
    # Data access
    # -----------------------------------------------------------------

    @staticmethod
    def _scope_rules_for_user(user):
        """Restrict an AlertRule queryset to what ``user`` may see.

        Mirrors the REST AlertRuleViewSet.get_queryset ownership/visibility
        rules: anonymous -> public only; owner sees their own + shared + public;
        superusers see everything. Without this, the socket handler leaked every
        user's private rules.
        """
        from django.db.models import Q

        from skyspy.models import AlertRule

        qs = AlertRule.objects.all()
        if user is None or not getattr(user, "is_authenticated", False):
            # Anonymous/public mode: rules created here have owner=None. Show
            # public rules AND owner-less rules so public-mode-created rules are
            # visible (otherwise a default-private, owner-less rule is invisible
            # to everyone but a superuser). Mirrors the REST viewset.
            return qs.filter(Q(visibility="public") | Q(owner__isnull=True))
        if user.is_superuser:
            return qs
        return qs.filter(Q(owner=user) | Q(visibility="public") | Q(visibility="shared")).distinct()

    @staticmethod
    def _visible_channel_ids(channel_ids, user) -> list:
        """Keep only channel ids the user may attach (their own or global).

        Without this a rule could be wired to another user's private channel
        just by guessing its id.
        """
        from skyspy.socketio.namespaces.mixins.notifications import visible_channels_for_user

        if not isinstance(channel_ids, (list, tuple)):
            return []
        try:
            return list(visible_channels_for_user(user).filter(id__in=channel_ids).values_list("id", flat=True))
        except (ValueError, TypeError):
            # non-numeric ids from the client
            return []

    @staticmethod
    def _scope_history_for_user(queryset, user):
        """Restrict an AlertHistory queryset to what ``user`` may see.

        Mirrors the REST AlertHistoryViewSet.get_queryset ownership rules:
        superusers see everything; a signed-in user sees alerts addressed to
        them, from their own rules, from rules they subscribe to, and from
        public rules; anonymous sessions see public-rule and owner-less-rule
        alerts only.
        """
        from django.db.models import Q

        from skyspy.models import AlertSubscription

        if user is None or not getattr(user, "is_authenticated", False):
            return queryset.filter(Q(rule__visibility="public") | Q(rule__owner__isnull=True))
        if user.is_superuser:
            return queryset
        subscribed_rule_ids = AlertSubscription.objects.filter(user=user).values_list("rule_id", flat=True)
        return queryset.filter(
            Q(user=user) | Q(rule__owner=user) | Q(rule_id__in=subscribed_rule_ids) | Q(rule__visibility="public")
        )

    @sync_to_async
    def _get_alert_rules(self, params: dict):
        """Get alert rules visible to the requesting user."""
        rules = self._scope_rules_for_user(params.get("_user")).order_by("-created_at")
        return {
            "rules": [
                {
                    "id": str(rule.id),
                    "name": rule.name,
                    "description": rule.description,
                    "enabled": rule.enabled,
                    "priority": rule.priority,
                    "conditions": rule.conditions,
                    "cooldown_minutes": rule.cooldown_minutes,
                    "created_at": rule.created_at.isoformat() if rule.created_at else None,
                    "updated_at": rule.updated_at.isoformat() if rule.updated_at else None,
                }
                for rule in rules
            ]
        }

    @sync_to_async
    def _create_alert_rule(self, params: dict):
        """Create a new alert rule owned by the requesting user."""
        from skyspy.models import AlertRule

        user = params.get("_user")
        owner = user if (user is not None and getattr(user, "is_authenticated", False)) else None
        create_kwargs = {
            "name": params.get("name", "New Rule"),
            "description": params.get("description", ""),
            "enabled": params.get("enabled", True),
            "priority": params.get("priority", "info"),
            "conditions": params.get("conditions", {}),
            "cooldown_minutes": params.get("cooldown_minutes", 5),
            "use_global_notifications": params.get("use_global_notifications", True),
            "owner": owner,
        }
        if params.get("api_url") is not None:
            create_kwargs["api_url"] = params["api_url"]
        if params.get("visibility") in {"private", "shared", "public"}:
            create_kwargs["visibility"] = params["visibility"]
        rule = AlertRule.objects.create(**create_kwargs)
        channel_ids = params.get("notification_channels")
        if channel_ids:
            rule.notification_channels.set(self._visible_channel_ids(channel_ids, user))
        return {
            "id": str(rule.id),
            "name": rule.name,
            "description": rule.description,
            "enabled": rule.enabled,
            "priority": rule.priority,
            "conditions": rule.conditions,
            "cooldown_minutes": rule.cooldown_minutes,
            "use_global_notifications": rule.use_global_notifications,
            "notification_channels": list(rule.notification_channels.values_list("id", flat=True)),
            "created_at": rule.created_at.isoformat() if rule.created_at else None,
        }

    @sync_to_async
    def _update_alert_rule(self, rule_id, params: dict):
        """Update an alert rule."""
        from skyspy.models import AlertRule

        try:
            rule = AlertRule.objects.get(id=rule_id)
        except AlertRule.DoesNotExist:
            raise ValueError("Rule not found")

        if not rule.can_be_edited_by(params.get("_user")):
            raise ValueError("Permission denied")

        update_fields = []
        if "name" in params:
            rule.name = params["name"]
            update_fields.append("name")
        if "description" in params:
            rule.description = params["description"]
            update_fields.append("description")
        if "enabled" in params:
            rule.enabled = params["enabled"]
            update_fields.append("enabled")
        if "priority" in params:
            rule.priority = params["priority"]
            update_fields.append("priority")
        if "conditions" in params:
            rule.conditions = params["conditions"]
            update_fields.append("conditions")
            # The builder expresses the whole rule as condition groups. A legacy
            # simple condition left on the row would still be ANDed with them
            # (services/alerts.py::_check_rule), so the edited rule could never
            # match what the editor shows. Drop it once real groups are saved.
            conditions = params["conditions"]
            has_groups = isinstance(conditions, dict) and any(
                isinstance(g, dict) and g.get("conditions") for g in conditions.get("groups") or []
            )
            if has_groups and (rule.rule_type or rule.value):
                rule.rule_type = None
                rule.value = None
                update_fields.extend(["rule_type", "value"])
        if "cooldown_minutes" in params:
            rule.cooldown_minutes = params["cooldown_minutes"]
            update_fields.append("cooldown_minutes")
        if "use_global_notifications" in params:
            rule.use_global_notifications = params["use_global_notifications"]
            update_fields.append("use_global_notifications")
        if "api_url" in params:
            rule.api_url = params["api_url"]
            update_fields.append("api_url")
        if params.get("visibility") in {"private", "shared", "public"}:
            rule.visibility = params["visibility"]
            update_fields.append("visibility")

        if update_fields:
            update_fields.append("updated_at")
            rule.save(update_fields=update_fields)

        if "notification_channels" in params:
            rule.notification_channels.set(
                self._visible_channel_ids(params["notification_channels"] or [], params.get("_user"))
            )

        return {
            "id": str(rule.id),
            "name": rule.name,
            "description": rule.description,
            "enabled": rule.enabled,
            "priority": rule.priority,
            "conditions": rule.conditions,
            "cooldown_minutes": rule.cooldown_minutes,
            "use_global_notifications": rule.use_global_notifications,
            "notification_channels": list(rule.notification_channels.values_list("id", flat=True)),
            "updated_at": rule.updated_at.isoformat() if rule.updated_at else None,
        }

    @sync_to_async
    def _delete_alert_rule(self, rule_id, user=None):
        """Delete an alert rule (owner/superuser only; system rules protected)."""
        from skyspy.models import AlertRule

        try:
            rule = AlertRule.objects.get(id=rule_id)
        except AlertRule.DoesNotExist:
            raise ValueError("Rule not found")

        if not rule.can_be_deleted_by(user):
            raise ValueError("Permission denied")

        rule.delete()
        return {"success": True, "id": str(rule_id)}

    @sync_to_async
    def _toggle_alert_rule(self, rule_id, enabled=None, user=None):
        """Toggle an alert rule's enabled status (owner/superuser only)."""
        from skyspy.models import AlertRule

        try:
            rule = AlertRule.objects.get(id=rule_id)
            if not rule.can_be_edited_by(user):
                raise ValueError("Permission denied")
            if enabled is not None:
                rule.enabled = enabled
            else:
                rule.enabled = not rule.enabled
            rule.save(update_fields=["enabled", "updated_at"])
            return {
                "success": True,
                "id": str(rule.id),
                "enabled": rule.enabled,
            }
        except AlertRule.DoesNotExist:
            raise ValueError("Rule not found")

    @sync_to_async
    def _get_alert_snapshot(self, params: dict):
        """Get recent alert history visible to the requesting user."""
        from skyspy.models import AlertHistory

        hours = parse_int_param(params.get("hours"), 24, min_val=1, max_val=168)
        limit = parse_int_param(params.get("limit"), 50, min_val=1, max_val=200)

        cutoff = timezone.now() - timedelta(hours=hours)

        alerts = []
        history = self._scope_history_for_user(
            AlertHistory.objects.filter(triggered_at__gte=cutoff), params.get("_user")
        )
        for alert in history.order_by("-triggered_at")[:limit]:
            alerts.append(
                {
                    "id": str(alert.id),
                    "rule_name": alert.rule_name,
                    "icao_hex": alert.icao_hex,
                    "callsign": alert.callsign,
                    "priority": alert.priority,
                    "triggered_at": alert.triggered_at.isoformat() if alert.triggered_at else None,
                    "message": alert.message,
                    "data": alert.aircraft_data,
                }
            )

        return {"alerts": alerts, "count": len(alerts)}
