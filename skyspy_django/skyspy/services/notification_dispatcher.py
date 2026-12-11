"""
Central notification dispatch coordinator.

Orchestrates the notification flow from alert/safety events through
templating, routing, and channel-specific delivery.
"""

import contextlib
import logging
from dataclasses import dataclass
from typing import Any

from django.contrib.auth.models import User
from django.db import DatabaseError

from skyspy.services.notification_router import RoutedNotification, notification_router
from skyspy.services.rich_formatters import normalize_event_family, rich_formatter
from skyspy.services.template_engine import template_engine

logger = logging.getLogger(__name__)


@dataclass
class NotificationPayload:
    """Prepared notification ready for delivery."""

    channel_id: int
    channel_type: str
    apprise_url: str
    title: str
    body: str
    priority: str
    event_type: str
    rich_payload: dict[str, Any] | None = None
    context: dict[str, Any] | None = None
    user_id: int | None = None


class NotificationDispatcher:
    """
    Coordinates notification dispatch from events to channels.

    Flow:
    1. Build context from event data
    2. Route to appropriate channels
    3. Render templates for each channel
    4. Format rich content where supported
    5. Queue for delivery (sync or async)
    """

    def dispatch_alert(
        self,
        alert_data: dict[str, Any],
        user: User | None = None,
        rule_webhook_url: str | None = None,
        use_celery: bool = True,
    ) -> list[NotificationPayload]:
        """
        Dispatch notifications for an alert event.

        Args:
            alert_data: Alert context with rule_name, aircraft, priority, etc.
            user: Optional user who owns the rule
            rule_webhook_url: Optional webhook URL from the rule
            use_celery: If True, queue via Celery; otherwise send synchronously

        Returns:
            List of prepared NotificationPayload objects
        """
        priority = alert_data.get("priority", "info")
        event_type = "alert"

        # Build template context
        context = template_engine.build_context_from_alert(alert_data)

        # Route to channels
        channels = notification_router.get_channels_for_notification(
            priority=priority,
            event_type=event_type,
            user=user,
            rule_webhook_url=rule_webhook_url,
        )

        # If no channels from new system, use fallback
        if not channels:
            channels = notification_router.get_fallback_channels()

        payloads = []
        for channel in channels:
            payload = self._prepare_payload(
                channel=channel,
                context=context,
                event_type=event_type,
                priority=priority,
            )
            payloads.append(payload)

        # Dispatch
        if use_celery:
            self._queue_payloads(payloads)
        else:
            self._send_payloads_sync(payloads)

        return payloads

    def dispatch_safety_event(self, event_data: dict[str, Any], use_celery: bool = True) -> list[NotificationPayload]:
        """
        Dispatch notifications for a safety event.

        Args:
            event_data: Safety event context
            use_celery: If True, queue via Celery

        Returns:
            List of prepared NotificationPayload objects
        """
        event_type = event_data.get("event_type", "safety")
        severity = event_data.get("severity", "warning")

        # Build template context
        context = template_engine.build_context_from_safety_event(event_data)
        # The event message ("EMERGENCY: UAL123 squawking 7700") is the one
        # thing a safety push must carry - make sure it is always reachable.
        if isinstance(context, dict) and not context.get("message"):
            context["message"] = event_data.get("message", "") or ""

        # Route to channels (safety events go to global channels)
        channels = notification_router.get_channels_for_priority(
            priority=severity,
            event_type=event_type,
        )

        # If no channels from new system, use fallback
        if not channels:
            channels = notification_router.get_fallback_channels()

        payloads = []
        for channel in channels:
            payload = self._prepare_payload(
                channel=channel,
                context=context,
                event_type=event_type,
                priority=severity,
                safety_event=True,
            )
            payloads.append(payload)

        # Dispatch
        if use_celery:
            self._queue_payloads(payloads)
        else:
            self._send_payloads_sync(payloads)

        return payloads

    @staticmethod
    def _get_safety_template(event_type: str, priority: str):
        """Template for a safety event, or None to use the built-in default.

        safety.py emits concrete types (squawk_emergency, tcas_ra,
        proximity_conflict, ...) while templates are keyed by family
        (emergency / tcas / proximity / safety), so look up by family, then by
        the generic "safety" bucket. get_template_for() falls back to
        priority-only and is_default templates, which are ALERT-rule templates
        ("... triggered rule: {rule_name}") - those are rejected here so an
        emergency push is never rendered through an alert template.
        """
        from skyspy.models.notifications import NotificationTemplate

        family = normalize_event_family(event_type)
        candidates = [et for et in dict.fromkeys((family, "safety")) if et and et != "alert"]
        for candidate in candidates:
            template = NotificationTemplate.get_template_for(candidate, priority)
            if template is not None and getattr(template, "event_type", None) == candidate:
                return template
        return None

    def _prepare_payload(
        self,
        channel: RoutedNotification,
        context: dict[str, Any],
        event_type: str,
        priority: str,
        safety_event: bool = False,
    ) -> NotificationPayload:
        """
        Prepare a notification payload for a specific channel.

        safety_event=True selects safety templates by event family and
        guarantees the rendered body carries the event message.
        """
        from skyspy.models.notifications import NotificationTemplate

        # Get template
        if safety_event:
            template = self._get_safety_template(event_type, priority)
        else:
            template = NotificationTemplate.get_template_for(event_type, priority)

        message = context.get("message") or context.get("event_message") or ""

        # Render title and body
        if template:
            title = template_engine.render(template.title_template, context)
            body = template_engine.render(template.body_template, context)
        elif safety_event:
            label = str(event_type or "safety").replace("_", " ").title()
            title = f"SkysPy Safety: {label}"
            body = message or f"Safety event: {label}"
        else:
            # Default templates
            title = f"SkysPy Alert: {context.get('rule_name', 'Notification')}"
            body = context.get("message", "A notification was triggered.")

        if safety_event:
            # Whatever template matched, a 7500/7600/7700/TCAS push must say
            # what happened: lead with the event message if the body lacks it.
            if not title:
                title = f"SkysPy Safety: {str(event_type or 'safety').replace('_', ' ').title()}"
            if message and isinstance(body, str) and message not in body:
                body = f"{message}\n{body}" if body else message
            elif not body:
                body = message

        # Prepare rich payload if channel supports it
        rich_payload = None
        if channel.supports_rich:
            rich_payload = rich_formatter.format(
                channel_type=channel.channel_type,
                event_type=event_type,
                data=context,
            )

            # Also check for template-specific rich formatting
            if template:
                if channel.channel_type == "discord" and template.discord_embed:
                    # Use template's discord embed, rendering any variables
                    rich_payload = self._render_json_template(template.discord_embed, context)
                elif channel.channel_type == "slack" and template.slack_blocks:
                    rich_payload = self._render_json_template(template.slack_blocks, context)

        return NotificationPayload(
            channel_id=channel.channel_id,
            channel_type=channel.channel_type,
            apprise_url=channel.apprise_url,
            title=title,
            body=body,
            priority=priority,
            event_type=event_type,
            rich_payload=rich_payload,
            context=context,
            user_id=channel.user_id,
        )

    def _render_json_template(self, template_json: dict, context: dict[str, Any]) -> dict:
        """
        Recursively render template variables in a JSON structure.
        """
        if isinstance(template_json, dict):
            return {k: self._render_json_template(v, context) for k, v in template_json.items()}
        elif isinstance(template_json, list):
            return [self._render_json_template(item, context) for item in template_json]
        elif isinstance(template_json, str):
            return template_engine.render(template_json, context)
        else:
            return template_json

    def _queue_payloads(self, payloads: list[NotificationPayload]):
        """Queue payloads for async delivery via Celery."""
        for payload in payloads:
            try:
                from skyspy.tasks.notifications import send_notification_task

                send_notification_task.delay(
                    channel_url=payload.apprise_url,
                    title=payload.title,
                    body=payload.body,
                    priority=payload.priority,
                    event_type=payload.event_type,
                    channel_type=payload.channel_type,
                    channel_id=payload.channel_id,
                    rich_payload=payload.rich_payload,
                    context=payload.context,
                )
            except Exception as e:  # broad: Celery/broker failure modes unknowable; falls back to sync delivery
                logger.warning(f"Failed to queue notification: {e}")
                # Fall back to sync delivery
                self._send_payload_sync(payload)

    def _send_payloads_sync(self, payloads: list[NotificationPayload]):
        """Send payloads synchronously."""
        for payload in payloads:
            self._send_payload_sync(payload)

    def _send_payload_sync(self, payload: NotificationPayload):
        """Send a single notification synchronously."""
        try:
            import apprise

            from skyspy.services.notifications import webhook_delivery_allowed

            # SSRF gate: block http(s) webhook targets that resolve to internal
            # IPs; native apprise schemes pass through.
            if not webhook_delivery_allowed(payload.apprise_url):
                logger.warning("Blocked sync notification delivery to unsafe webhook URL")
                return False

            apobj = apprise.Apprise()
            apobj.add(payload.apprise_url)

            # Map priority to apprise notification type
            notify_type = apprise.NotifyType.INFO
            if payload.priority == "warning":
                notify_type = apprise.NotifyType.WARNING
            elif payload.priority == "critical":
                notify_type = apprise.NotifyType.FAILURE

            # Send notification (apprise returns False if delivery failed)
            success = apobj.notify(
                title=payload.title,
                body=payload.body,
                notify_type=notify_type,
            )

            if success:
                self._log_notification(payload, status="sent")
            else:
                logger.warning(f"Notification delivery failed for channel {payload.channel_id}")
                self._log_notification(payload, status="failed", error="Apprise notify() returned False")

        except ImportError:
            logger.debug("Apprise not installed, skipping notification")
        except Exception as e:  # broad: third-party apprise delivery has unknowable failure modes
            logger.error(f"Failed to send notification: {e}")
            self._log_notification(payload, status="failed", error=str(e))

    def _log_notification(self, payload: NotificationPayload, status: str = "sent", error: str = None):
        """Log notification to database."""
        try:
            from skyspy.models.notifications import NotificationChannel, NotificationLog

            channel = None
            if payload.channel_id:
                with contextlib.suppress(NotificationChannel.DoesNotExist):
                    channel = NotificationChannel.objects.get(id=payload.channel_id)

            NotificationLog.objects.create(
                notification_type=payload.event_type,
                icao_hex=payload.context.get("icao") if payload.context else None,
                callsign=payload.context.get("callsign") if payload.context else None,
                message=payload.body[:500] if payload.body else None,
                details=payload.context,
                channel=channel,
                channel_url=payload.apprise_url,
                status=status,
                last_error=error,
            )
        except (DatabaseError, ConnectionError, OSError) as e:
            logger.warning(f"Failed to log notification: {e}")


# Global singleton
notification_dispatcher = NotificationDispatcher()


# Convenience functions for backwards compatibility
def dispatch_alert_notification(alert_data: dict[str, Any], **kwargs):
    """Dispatch alert notification (convenience function)."""
    return notification_dispatcher.dispatch_alert(alert_data, **kwargs)


def dispatch_safety_notification(event_data: dict[str, Any], **kwargs):
    """Dispatch safety notification (convenience function)."""
    return notification_dispatcher.dispatch_safety_event(event_data, **kwargs)
