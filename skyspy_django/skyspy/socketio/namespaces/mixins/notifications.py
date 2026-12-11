"""Notification channel handlers for MainNamespace.

Ownership rules mirror the REST NotificationChannelViewSet (api/notifications.py):
a user sees their own channels plus global ones (admins see all; anonymous
sessions see global + owner-less channels), and only the owner or an admin may
edit, delete or re-point a channel. Apprise URLs embed credentials, so they are
masked on read and never echoed back.
"""

import logging

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import DatabaseError
from django.db.models import Q
from django.utils import timezone

logger = logging.getLogger(__name__)


def _is_authenticated(user) -> bool:
    return user is not None and bool(getattr(user, "is_authenticated", False))


def is_channel_admin(user) -> bool:
    """Superuser, or a role carrying alerts.manage_all (same rule as REST)."""
    if not _is_authenticated(user):
        return False
    if user.is_superuser:
        return True
    from skyspy.models.auth import SkyspyUser

    try:
        return "alerts.manage_all" in SkyspyUser.objects.get(user=user).get_all_permissions()
    except SkyspyUser.DoesNotExist:
        return False


def visible_channels_for_user(user):
    """NotificationChannel queryset the session user is allowed to see."""
    from skyspy.models import NotificationChannel

    queryset = NotificationChannel.objects.all()
    # Dev convenience, same as REST: DEV_MODE shows every channel.
    if getattr(settings, "DEV_MODE", False) is True:
        return queryset
    if _is_authenticated(user):
        if is_channel_admin(user):
            return queryset
        return queryset.filter(Q(owner=user) | Q(is_global=True)).distinct()
    return queryset.filter(Q(is_global=True) | Q(owner__isnull=True))


def can_edit_channel(user, channel) -> bool:
    """Owner or admin; an anonymous session may only touch owner-less channels."""
    if not _is_authenticated(user):
        return channel.owner_id is None
    if is_channel_admin(user):
        return True
    return channel.owner_id == user.id


def serialize_channel(channel) -> dict:
    """Wire shape for one channel. ``apprise_url`` is masked (credentials)."""
    from skyspy.serializers.notifications import mask_apprise_url

    return {
        "id": str(channel.id),
        "name": channel.name,
        "channel_type": channel.channel_type,
        "apprise_url": mask_apprise_url(channel.apprise_url),
        "description": channel.description,
        "supports_rich": channel.supports_rich,
        "is_global": channel.is_global,
        "owner": channel.owner_id,
        "enabled": channel.enabled,
        "verified": channel.verified,
        "last_success": channel.last_success.isoformat() if channel.last_success else None,
        "last_failure": channel.last_failure.isoformat() if channel.last_failure else None,
        "last_error": channel.last_error,
        "created_at": channel.created_at.isoformat() if channel.created_at else None,
        "updated_at": channel.updated_at.isoformat() if channel.updated_at else None,
    }


def _validation_message(errors) -> str:
    """Flatten DRF serializer errors into one client-facing message."""
    parts = []
    for field, messages in errors.items():
        if isinstance(messages, (list, tuple)):
            messages = "; ".join(str(m) for m in messages)
        parts.append(f"{field}: {messages}")
    return "Invalid channel: " + ", ".join(parts)


class NotificationHandlerMixin:
    """Notification channel CRUD and test delivery."""

    async def _handle_notification_channels(self, params: dict):
        """List all notification channels."""
        return await self._get_notification_channels(params)

    async def _handle_notification_channel_types(self, params: dict):
        """Get available notification channel types."""
        return await self._get_notification_channel_types()

    async def _handle_notification_channel_create(self, params: dict):
        """Create a new notification channel."""
        return await self._create_notification_channel(params)

    async def _handle_notification_channel_update(self, params: dict):
        """Update an existing notification channel."""
        channel_id = params.get("id")
        if not channel_id:
            raise ValueError("Missing channel id")
        return await self._update_notification_channel(channel_id, params)

    async def _handle_notification_channel_delete(self, params: dict):
        """Delete a notification channel."""
        channel_id = params.get("id")
        if not channel_id:
            raise ValueError("Missing channel id")
        return await self._delete_notification_channel(channel_id, params.get("_user"))

    async def _handle_notification_channel_test(self, params: dict):
        """Test a notification channel."""
        channel_id = params.get("id")
        if not channel_id:
            raise ValueError("Missing channel id")
        return await self._test_notification_channel(channel_id, params.get("_user"))

    # -----------------------------------------------------------------
    # Data access
    # -----------------------------------------------------------------

    @staticmethod
    def _get_visible_channel(channel_id, user):
        """Fetch one channel the user may see, or raise ValueError (sync)."""
        from skyspy.models import NotificationChannel

        try:
            return visible_channels_for_user(user).get(id=channel_id)
        except (NotificationChannel.DoesNotExist, ValueError, TypeError):
            # ValueError/TypeError: non-numeric id from the client
            raise ValueError("Channel not found")

    @sync_to_async
    def _get_notification_channels(self, params: dict):
        """Get the notification channels visible to the requesting user."""
        channels = visible_channels_for_user(params.get("_user")).order_by("-created_at")
        return [serialize_channel(ch) for ch in channels]

    @sync_to_async
    def _get_notification_channel_types(self):
        """Get available notification channel types."""
        from skyspy.models import NotificationChannel

        return {"types": [{"value": choice[0], "label": choice[1]} for choice in NotificationChannel.CHANNEL_TYPES]}

    @sync_to_async
    def _create_notification_channel(self, params: dict):
        """Create a notification channel owned by the requesting user."""
        from skyspy.serializers.notifications import NotificationChannelCreateSerializer

        user = params.get("_user")
        data = {k: v for k, v in params.items() if k != "_user"}
        serializer = NotificationChannelCreateSerializer(data=data)
        if not serializer.is_valid():
            raise ValueError(_validation_message(serializer.errors))

        # The serializer whitelists fields (never owner/is_global/verified);
        # ownership is set server-side from the session, as REST does.
        channel = serializer.create(dict(serializer.validated_data))
        channel.owner = user if _is_authenticated(user) else None
        # Only admins may create channels available to every user.
        channel.is_global = bool(serializer.validated_data.get("is_global")) and is_channel_admin(user)
        channel.save(update_fields=["owner", "is_global"])
        return serialize_channel(channel)

    @sync_to_async
    def _update_notification_channel(self, channel_id, params: dict):
        """Update a notification channel (owner/admin only)."""
        from skyspy.serializers.notifications import NotificationChannelUpdateSerializer

        user = params.get("_user")
        channel = self._get_visible_channel(channel_id, user)
        if not can_edit_channel(user, channel):
            raise ValueError("Permission denied")

        data = {k: v for k, v in params.items() if k not in ("_user", "id")}
        serializer = NotificationChannelUpdateSerializer(data=data, partial=True)
        if not serializer.is_valid():
            raise ValueError(_validation_message(serializer.errors))

        validated = dict(serializer.validated_data)
        channel = serializer.update(channel, validated)
        # is_global is outside the serializer whitelist; admins only.
        if "is_global" in validated and is_channel_admin(user) and channel.is_global != validated["is_global"]:
            channel.is_global = validated["is_global"]
            channel.save(update_fields=["is_global", "updated_at"])
        return serialize_channel(channel)

    @sync_to_async
    def _delete_notification_channel(self, channel_id, user=None):
        """Delete a notification channel (owner/admin only)."""
        channel = self._get_visible_channel(channel_id, user)
        if not can_edit_channel(user, channel):
            raise ValueError("Permission denied")
        channel.delete()
        return {"success": True, "id": str(channel_id)}

    async def _test_notification_channel(self, channel_id, user=None):
        """Test a notification channel by sending a test message."""
        channel = await self._get_channel_for_test(channel_id, user)
        if not channel.enabled:
            return {"success": False, "message": "Channel is disabled", "verified": channel.verified}
        success, message = await self._send_channel_test(channel)
        await self._record_channel_test(channel, success, message)
        return {
            "success": success,
            "message": message,
            "verified": channel.verified,
        }

    @sync_to_async
    def _get_channel_for_test(self, channel_id, user=None):
        """Fetch the notification channel to test (ORM access, owner-scoped)."""
        return self._get_visible_channel(channel_id, user)

    # thread_sensitive=False: the Apprise delivery is network-bound and must
    # not block Django's single shared sync thread. No ORM access here.
    @sync_to_async(thread_sensitive=False)
    def _send_channel_test(self, channel):
        """Send a test notification via Apprise (network I/O, no ORM)."""
        # SSRF gate: the same choke point every other delivery path uses, so a
        # channel URL can't be used to probe internal/private targets.
        from skyspy.services.notifications import webhook_delivery_allowed

        if not webhook_delivery_allowed(channel.apprise_url):
            return False, "Channel URL targets a blocked (private/internal) address"

        try:
            import apprise
        except ImportError:
            return False, "apprise library not installed"

        try:
            apobj = apprise.Apprise()
            apobj.add(channel.apprise_url)
            result = apobj.notify(
                title="SkySpy Test Notification",
                body="This is a test notification from SkySpy.",
                notify_type=apprise.NotifyType.INFO,
            )
        except Exception as e:  # broad: apprise notify spans dozens of backends with unknowable failure modes
            logger.warning(f"Test notification to channel {channel.id} failed: {type(e).__name__}: {e}")
            return False, "Failed to send notification"
        return bool(result), "Test notification sent" if result else "Failed to send notification"

    @sync_to_async
    def _record_channel_test(self, channel, success: bool, message: str):
        """Persist the outcome of a test send (ORM access)."""
        try:
            if success:
                channel.verified = True
                channel.last_success = timezone.now()
                channel.last_error = None
                channel.save(update_fields=["verified", "last_success", "last_error"])
            else:
                channel.last_failure = timezone.now()
                channel.last_error = message
                channel.save(update_fields=["last_failure", "last_error"])
        except DatabaseError as e:
            logger.warning(f"Could not record test result for channel {channel.id}: {e}")

    @sync_to_async
    def _mark_channel_verified(self, channel):
        """Mark a channel as verified after a successful test (ORM access)."""
        channel.verified = True
        channel.save(update_fields=["verified"])
