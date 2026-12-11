"""
Notification configuration and channel API views.
"""

import logging

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.permissions import SAFE_METHODS
from rest_framework.response import Response

from skyspy.auth.authentication import APIKeyAuthentication, OptionalJWTAuthentication
from skyspy.auth.permissions import FeatureBasedPermission, HasSystemManagePermission
from skyspy.models import NotificationChannel, NotificationConfig, NotificationLog, SkyspyUser
from skyspy.serializers.notifications import (
    NotificationChannelCreateSerializer,
    NotificationChannelSerializer,
    NotificationChannelUpdateSerializer,
    NotificationConfigSerializer,
    NotificationConfigUpdateSerializer,
    NotificationLogSerializer,
    NotificationTestRequestSerializer,
    NotificationTestSerializer,
)

logger = logging.getLogger(__name__)


def _is_admin_user(user) -> bool:
    """Check if user is an admin (superuser or has admin/superadmin role)."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    # Check for admin role via SkyspyUser profile
    try:
        skyspy_user = SkyspyUser.objects.get(user=user)
        permissions = skyspy_user.get_all_permissions()
        # Admin users have alerts.manage_all permission
        return "alerts.manage_all" in permissions
    except SkyspyUser.DoesNotExist:
        return False


def _delivery_blocked(url: str) -> bool:
    """True when ``url`` must not be handed to Apprise (SSRF gate).

    Lazy import: services.notifications pulls in apprise + DNS helpers.
    """
    from skyspy.services.notifications import webhook_delivery_allowed

    return not webhook_delivery_allowed(url)


# Channel type information with URL templates and required fields
CHANNEL_TYPES = [
    {
        "type": "discord",
        "name": "Discord",
        "schema": "discord://",
        "description": "Send notifications to a Discord channel via webhook",
        "supports_rich": True,
        "url_template": "discord://{webhook_id}/{webhook_token}",
        "required_fields": ["webhook_id", "webhook_token"],
    },
    {
        "type": "slack",
        "name": "Slack",
        "schema": "slack://",
        "description": "Send notifications to a Slack channel",
        "supports_rich": True,
        "url_template": "slack://{token_a}/{token_b}/{token_c}",
        "required_fields": ["token_a", "token_b", "token_c"],
    },
    {
        "type": "telegram",
        "name": "Telegram",
        "schema": "tgram://",
        "description": "Send notifications via Telegram bot",
        "supports_rich": False,
        "url_template": "tgram://{bot_token}/{chat_id}",
        "required_fields": ["bot_token", "chat_id"],
    },
    {
        "type": "pushover",
        "name": "Pushover",
        "schema": "pover://",
        "description": "Send push notifications via Pushover",
        "supports_rich": False,
        "url_template": "pover://{user_key}/{api_token}",
        "required_fields": ["user_key", "api_token"],
    },
    {
        "type": "email",
        "name": "Email",
        "schema": "mailto://",
        "description": "Send notifications via email",
        "supports_rich": False,
        "url_template": "mailto://{user}:{password}@{smtp_host}?to={recipient}",
        "required_fields": ["user", "password", "smtp_host", "recipient"],
    },
    {
        "type": "ntfy",
        "name": "ntfy",
        "schema": "ntfy://",
        "description": "Send notifications via ntfy.sh or self-hosted ntfy",
        "supports_rich": False,
        "url_template": "ntfy://{topic}",
        "required_fields": ["topic"],
    },
    {
        "type": "gotify",
        "name": "Gotify",
        "schema": "gotify://",
        "description": "Send notifications via Gotify server",
        "supports_rich": False,
        "url_template": "gotify://{host}/{token}",
        "required_fields": ["host", "token"],
    },
    {
        "type": "home_assistant",
        "name": "Home Assistant",
        "schema": "hassio://",
        "description": "Send notifications to Home Assistant",
        "supports_rich": False,
        "url_template": "hassio://{host}/{access_token}",
        "required_fields": ["host", "access_token"],
    },
    {
        "type": "webhook",
        "name": "Generic Webhook",
        "schema": "json://",
        "description": "Send JSON payload to any webhook URL",
        "supports_rich": False,
        "url_template": "json://{webhook_url}",
        "required_fields": ["webhook_url"],
    },
    {
        "type": "twilio",
        "name": "Twilio SMS",
        "schema": "twilio://",
        "description": "Send SMS via Twilio",
        "supports_rich": False,
        "url_template": "twilio://{account_sid}:{auth_token}@{from_phone}/{to_phone}",
        "required_fields": ["account_sid", "auth_token", "from_phone", "to_phone"],
    },
    {
        "type": "custom",
        "name": "Custom Apprise URL",
        "schema": "",
        "description": "Use any Apprise-compatible URL",
        "supports_rich": False,
        "url_template": "{apprise_url}",
        "required_fields": ["apprise_url"],
    },
]


class NotificationChannelViewSet(viewsets.ModelViewSet):
    """
    ViewSet for managing notification channels.

    Notification channels are reusable notification targets (Apprise URLs)
    that can be attached to multiple alert rules.
    """

    queryset = NotificationChannel.objects.all()
    authentication_classes = [OptionalJWTAuthentication, APIKeyAuthentication]
    permission_classes = [FeatureBasedPermission]
    # Deliberately anonymous-writable in AUTH_MODE=public: a public station has a
    # shared set of owner-less channels (see get_queryset/_can_edit). Per-object
    # checks below still stop an anonymous caller touching owned/global channels,
    # and every delivery goes through the SSRF gate.
    allow_anonymous_write = True
    filter_backends = [DjangoFilterBackend]
    filterset_fields = ["channel_type", "enabled", "is_global", "verified"]

    def get_serializer_class(self):
        if self.action == "create":
            return NotificationChannelCreateSerializer
        elif self.action in ["update", "partial_update"]:
            return NotificationChannelUpdateSerializer
        elif self.action == "list":
            return NotificationChannelSerializer
        return NotificationChannelSerializer

    def get_queryset(self):
        """Filter channels by ownership and global status."""
        from django.db.models import Count

        queryset = super().get_queryset().select_related("owner").annotate(_alert_rule_count=Count("alert_rules"))
        user = self.request.user

        # Dev convenience: in DEV_MODE show every channel to anonymous local sessions
        # (production keeps the ownership scoping below).
        if getattr(settings, "DEV_MODE", False):
            return queryset

        if user.is_authenticated:
            if _is_admin_user(user):
                return queryset
            # Users see: their own channels + global channels
            return queryset.filter(Q(owner=user) | Q(is_global=True)).distinct()
        else:
            # Anonymous users (public mode) see global channels AND owner-less
            # channels (the only kind public-mode create produces — owner=None,
            # is_global=False). Without owner__isnull a channel created in public
            # mode would be invisible, same as the alert-rule visibility bug.
            return queryset.filter(Q(is_global=True) | Q(owner__isnull=True))

    @extend_schema(summary="List notification channels", responses={200: NotificationChannelSerializer(many=True)})
    def list(self, request, *args, **kwargs):
        """List all notification channels (filtered by ownership)."""
        queryset = self.filter_queryset(self.get_queryset())
        serializer = self.get_serializer(queryset, many=True)
        return Response({"channels": serializer.data, "count": queryset.count()})

    @extend_schema(
        summary="Create notification channel",
        request=NotificationChannelCreateSerializer,
        responses={201: NotificationChannelSerializer},
    )
    def create(self, request, *args, **kwargs):
        """Create a new notification channel."""
        serializer = NotificationChannelCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Set owner if user is authenticated
        channel_data = serializer.validated_data
        if request.user.is_authenticated:
            channel_data["owner"] = request.user

        # Non-admins cannot create global channels
        if not _is_admin_user(request.user):
            channel_data["is_global"] = False

        channel = NotificationChannel.objects.create(**channel_data)

        return Response(NotificationChannelSerializer(channel).data, status=status.HTTP_201_CREATED)

    @extend_schema(
        summary="Update notification channel",
        request=NotificationChannelUpdateSerializer,
        responses={200: NotificationChannelSerializer},
    )
    def update(self, request, *args, **kwargs):
        """Update a notification channel."""
        channel = self.get_object()

        # Check permission
        if not self._can_edit(request.user, channel):
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        serializer = NotificationChannelUpdateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)

        # Non-admins cannot make channels global
        if not _is_admin_user(request.user) and serializer.validated_data.get("is_global"):
            serializer.validated_data["is_global"] = False

        serializer.update(channel, serializer.validated_data)

        return Response(NotificationChannelSerializer(channel).data)

    @extend_schema(summary="Delete notification channel", responses={204: None})
    def destroy(self, request, *args, **kwargs):
        """Delete a notification channel."""
        channel = self.get_object()

        # Check permission
        if not self._can_delete(request.user, channel):
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        channel.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    def _can_edit(self, user, channel) -> bool:
        """Check if user can edit this channel."""
        if not user or not user.is_authenticated:
            # Public mode: allow editing owner-less channels (the shared set).
            return channel.owner_id is None
        if _is_admin_user(user):
            return True
        return channel.owner_id == user.id

    def _can_delete(self, user, channel) -> bool:
        """Check if user can delete this channel."""
        return self._can_edit(user, channel)

    @extend_schema(
        summary="Test notification channel",
        request=NotificationTestRequestSerializer,
        responses={200: NotificationTestSerializer},
    )
    @action(detail=True, methods=["post"])
    def test(self, request, pk=None):
        """Send a test notification to this channel."""
        channel = self.get_object()

        # Sending through a channel is a write on it: only someone who could
        # edit the channel may fire arbitrary text at its recipients.
        # (DEV_MODE keeps the documented local-dev relaxation.)
        if not getattr(settings, "DEV_MODE", False) and not self._can_edit(request.user, channel):
            return Response({"error": "Permission denied"}, status=status.HTTP_403_FORBIDDEN)

        if not channel.enabled:
            return Response({"success": False, "message": "Channel is disabled", "servers_notified": 0})

        # SSRF gate: never hand an internal/private target to Apprise.
        if _delivery_blocked(channel.apprise_url):
            return Response(
                {"success": False, "message": "Channel URL targets a blocked address", "servers_notified": 0},
                status=status.HTTP_400_BAD_REQUEST,
            )

        title = str(request.data.get("title") or "SkysPy Test Notification")[:200]
        message = str(request.data.get("message") or "This is a test notification from SkysPy.")[:2000]

        try:
            import apprise

            apobj = apprise.Apprise()
            apobj.add(channel.apprise_url)

            result = apobj.notify(title=title, body=message, notify_type=apprise.NotifyType.INFO)

            # Update channel status
            if result:
                channel.verified = True
                channel.last_success = timezone.now()
                channel.last_error = None
            else:
                channel.last_failure = timezone.now()
                channel.last_error = "Notification failed"
            channel.save()

            # Log the notification
            NotificationLog.objects.create(
                notification_type="test",
                message=f"Test notification to {channel.name}",
                channel=channel,
                channel_url=channel.apprise_url,
                status="sent" if result else "failed",
                details={"success": result, "channel_id": channel.id},
            )

            return Response(
                {
                    "success": result,
                    "message": "Test notification sent" if result else "Failed to send notification",
                    "servers_notified": 1 if result else 0,
                }
            )

        except ImportError:
            return Response(
                {"success": False, "message": "apprise library not installed", "servers_notified": 0},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:  # broad: apprise notify spans dozens of backends with unknowable failure modes
            logger.error(f"Failed to send test notification to {channel.name}: {e}")
            channel.last_failure = timezone.now()
            channel.last_error = str(e)
            channel.save()

            # Don't echo the raw exception: it can carry response bodies / internal
            # addresses from the target (an SSRF read-back channel).
            return Response(
                {"success": False, "message": "Failed to send notification", "servers_notified": 0},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @extend_schema(summary="Get user's own channels", responses={200: NotificationChannelSerializer(many=True)})
    @action(detail=False, methods=["get"], url_path="my-channels")
    def my_channels(self, request):
        """Get channels owned by the current user."""
        if not request.user.is_authenticated:
            return Response({"channels": [], "count": 0})

        queryset = NotificationChannel.objects.filter(owner=request.user)
        serializer = NotificationChannelSerializer(queryset, many=True)
        return Response({"channels": serializer.data, "count": queryset.count()})

    @extend_schema(
        summary="List available channel types", description="Get information about supported notification channel types"
    )
    @action(detail=False, methods=["get"])
    def types(self, request):
        """List available notification channel types with configuration info."""
        return Response({"types": CHANNEL_TYPES, "count": len(CHANNEL_TYPES)})


class NotificationViewSet(viewsets.ViewSet):
    """ViewSet for global notification configuration."""

    authentication_classes = [OptionalJWTAuthentication, APIKeyAuthentication]
    permission_classes = [FeatureBasedPermission]

    def get_permissions(self):
        """The global config is station-wide: changing or firing it is admin-only.

        ``config`` serves GET (masked read, feature-gated) and PATCH on one
        action, so key on the method. ``test`` sends through every global URL.
        Enforced in every AUTH_MODE (HasSystemManagePermission has no public or
        dev bypass).
        """
        action_name = getattr(self, "action", None)
        if action_name == "test" or (
            action_name in ("config", "update_config") and self.request.method not in SAFE_METHODS
        ):
            return [HasSystemManagePermission()]
        return super().get_permissions()

    @extend_schema(summary="Get notification config", responses={200: NotificationConfigSerializer})
    @action(detail=False, methods=["get"])
    def config(self, request):
        """Get notification configuration."""
        config = NotificationConfig.get_config()
        return Response(NotificationConfigSerializer(config).data)

    @extend_schema(
        summary="Update notification config",
        request=NotificationConfigUpdateSerializer,
        responses={200: NotificationConfigSerializer},
    )
    @config.mapping.patch
    def update_config(self, request):
        """Update notification configuration."""
        config = NotificationConfig.get_config()
        serializer = NotificationConfigUpdateSerializer(config, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        return Response(NotificationConfigSerializer(config).data)

    @extend_schema(
        summary="Send test notification (global config)",
        request=NotificationTestRequestSerializer,
        responses={200: NotificationTestSerializer},
    )
    @action(detail=False, methods=["post"])
    def test(self, request):
        """Send a test notification using global config."""
        config = NotificationConfig.get_config()

        if not config.apprise_urls:
            return Response({"success": False, "message": "No notification URLs configured", "servers_notified": 0})

        if not config.enabled:
            return Response({"success": False, "message": "Notifications are disabled", "servers_notified": 0})

        title = str(request.data.get("title") or "SkysPy Test Notification")[:200]
        message = str(request.data.get("message") or "This is a test notification from SkysPy.")[:2000]

        urls = [u.strip() for u in config.apprise_urls.split(";") if u.strip()]
        # SSRF gate: refuse the whole test if any configured target is blocked.
        if any(_delivery_blocked(u) for u in urls):
            return Response(
                {"success": False, "message": "A configured URL targets a blocked address", "servers_notified": 0},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            import apprise

            apobj = apprise.Apprise()

            for url in urls:
                apobj.add(url)

            result = apobj.notify(title=title, body=message, notify_type=apprise.NotifyType.INFO)

            # Log the notification
            NotificationLog.objects.create(
                notification_type="test",
                message="Test notification sent (global config)",
                status="sent" if result else "failed",
                details={"success": result, "global": True},
            )

            return Response(
                {
                    "success": result,
                    "message": "Test notification sent" if result else "Failed to send notification",
                    "servers_notified": len(apobj) if result else 0,
                }
            )

        except ImportError:
            return Response(
                {"success": False, "message": "apprise library not installed", "servers_notified": 0},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        except Exception as e:  # broad: apprise notify spans dozens of backends with unknowable failure modes
            logger.error(f"Failed to send test notification: {e}")
            return Response(
                {"success": False, "message": "Failed to send notification", "servers_notified": 0},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

    @extend_schema(
        summary="List available notification services",
        description="Get list of supported notification services (legacy endpoint)",
    )
    @action(detail=False, methods=["get"])
    def services(self, request):
        """List available notification services."""
        services = [{"name": ct["name"], "schema": ct["schema"]} for ct in CHANNEL_TYPES]
        return Response({"services": services})

    @extend_schema(
        summary="Get notification history",
        parameters=[
            OpenApiParameter(name="limit", type=int, description="Maximum entries to return"),
            OpenApiParameter(name="channel_id", type=int, description="Filter by channel ID"),
            OpenApiParameter(name="status", type=str, description="Filter by status"),
        ],
        responses={200: NotificationLogSerializer(many=True)},
    )
    @action(detail=False, methods=["get"])
    def history(self, request):
        """Get notification history."""
        try:
            limit = int(request.query_params.get("limit", 50))
        except (ValueError, TypeError):
            limit = 50
        limit = max(1, min(limit, 500))
        channel_id = request.query_params.get("channel_id")
        status_filter = request.query_params.get("status")

        queryset = NotificationLog.objects.order_by("-timestamp")

        if channel_id:
            try:
                queryset = queryset.filter(channel_id=int(channel_id))
            except (ValueError, TypeError):
                return Response({"error": "Invalid channel_id"}, status=status.HTTP_400_BAD_REQUEST)
        if status_filter:
            queryset = queryset.filter(status=status_filter)

        logs = queryset[:limit]
        return Response({"history": NotificationLogSerializer(logs, many=True).data, "count": logs.count()})

    @extend_schema(summary="Get notification statistics", responses={200: dict})
    @action(detail=False, methods=["get"])
    def stats(self, request):
        """Get notification statistics."""
        from datetime import timedelta

        from django.db.models import Count

        # Stats from last 24 hours
        cutoff = timezone.now() - timedelta(hours=24)

        stats = NotificationLog.objects.filter(timestamp__gte=cutoff).aggregate(
            total=Count("id"),
            sent=Count("id", filter=Q(status="sent")),
            failed=Count("id", filter=Q(status="failed")),
            pending=Count("id", filter=Q(status="pending")),
        )

        # By type
        by_type = list(
            NotificationLog.objects.filter(timestamp__gte=cutoff)
            .values("notification_type")
            .annotate(count=Count("id"))
            .order_by("-count")
        )

        # By channel
        by_channel = list(
            NotificationLog.objects.filter(timestamp__gte=cutoff, channel__isnull=False)
            .values("channel__name", "channel_id")
            .annotate(count=Count("id"))
            .order_by("-count")[:10]
        )

        return Response(
            {
                "period_hours": 24,
                "totals": stats,
                "by_type": by_type,
                "by_channel": by_channel,
            }
        )
