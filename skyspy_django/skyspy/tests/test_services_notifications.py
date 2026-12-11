"""
Tests for the NotificationManager and notification services.

Tests URL validation, cooldown tracking, notification sending,
and the various convenience functions.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase, override_settings

from skyspy.models import NotificationConfig, NotificationLog
from skyspy.services.notifications import (
    NotificationManager,
    _is_safe_url,
    _notification_cooldown,
    _notification_cooldown_lock,
    cleanup_cooldowns,
    send_alert_notification,
    send_notification,
    send_safety_notification,
)


def _public_addrinfo(*args, **kwargs):
    """Fake getaddrinfo result resolving to a public IP."""
    import socket as socket_module

    return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]


def _private_addrinfo(*args, **kwargs):
    """Fake getaddrinfo result resolving to a private IP."""
    import socket as socket_module

    return [(socket_module.AF_INET, socket_module.SOCK_STREAM, 6, "", ("10.0.0.5", 0))]


class UrlSafetyValidationTests(TestCase):
    """Tests for URL safety validation (SSRF prevention)."""

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_public_addrinfo)
    def test_valid_https_url(self, mock_resolve):
        """Test that valid HTTPS URLs pass validation."""
        assert _is_safe_url("https://hooks.slack.com/services/xxx") is True

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_public_addrinfo)
    def test_valid_http_url(self, mock_resolve):
        """Test that valid HTTP URLs pass validation."""
        assert _is_safe_url("http://example.com/webhook") is True

    def test_invalid_scheme_ftp(self):
        """Test that FTP URLs are blocked."""
        assert _is_safe_url("ftp://example.com/file") is False

    def test_invalid_scheme_file(self):
        """Test that file:// URLs are blocked."""
        assert _is_safe_url("file:///etc/passwd") is False

    def test_invalid_scheme_javascript(self):
        """Test that javascript: URLs are blocked."""
        assert _is_safe_url("javascript:alert(1)") is False

    def test_private_ip_loopback(self):
        """Test that loopback addresses are blocked."""
        assert _is_safe_url("http://127.0.0.1/webhook") is False
        assert _is_safe_url("http://127.0.0.100/webhook") is False

    def test_private_ip_class_a(self):
        """Test that Class A private addresses are blocked."""
        assert _is_safe_url("http://10.0.0.1/webhook") is False
        assert _is_safe_url("http://10.255.255.255/webhook") is False

    def test_private_ip_class_b(self):
        """Test that Class B private addresses are blocked."""
        assert _is_safe_url("http://172.16.0.1/webhook") is False
        assert _is_safe_url("http://172.31.255.255/webhook") is False

    def test_private_ip_class_c(self):
        """Test that Class C private addresses are blocked."""
        assert _is_safe_url("http://192.168.0.1/webhook") is False
        assert _is_safe_url("http://192.168.1.100/webhook") is False

    def test_link_local_address(self):
        """Test that link-local addresses are blocked."""
        assert _is_safe_url("http://169.254.0.1/webhook") is False

    def test_private_ip_blocked_without_allowlist(self):
        """A private IP stays blocked when the allowlist is empty (default)."""
        assert _is_safe_url("http://10.42.252.10:5678/webhook/abc") is False

    @override_settings(NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS="10.42.0.0/16")
    def test_allowlisted_private_cidr_permitted(self):
        """Private IPs inside an allowlisted CIDR pass (self-hosted n8n on LAN)."""
        assert _is_safe_url("http://10.42.252.10:5678/webhook/abc") is True

    @override_settings(NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS="10.42.252.10")
    def test_allowlisted_single_ip_permitted(self):
        """A bare IP in the allowlist is treated as a /32 and permitted."""
        assert _is_safe_url("http://10.42.252.10/webhook") is True
        # A different private IP not on the list stays blocked.
        assert _is_safe_url("http://10.42.252.11/webhook") is False

    def test_ipv6_loopback(self):
        """Test that IPv6 loopback is blocked."""
        assert _is_safe_url("http://[::1]/webhook") is False

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_public_addrinfo)
    def test_public_hostname_allowed(self, mock_resolve):
        """Test that public hostnames are allowed."""
        assert _is_safe_url("https://discord.com/api/webhooks/xxx") is True
        assert _is_safe_url("https://api.pushover.net/1/messages.json") is True

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_private_addrinfo)
    def test_hostname_resolving_to_private_ip_blocked(self, mock_resolve):
        """Test that hostnames resolving to private IPs are blocked (SSRF)."""
        assert _is_safe_url("http://internal-service/webhook") is False
        assert _is_safe_url("http://redis:6379/") is False

    def test_localhost_hostname_blocked(self):
        """Test that localhost is blocked even as a hostname (resolves to loopback)."""
        assert _is_safe_url("http://localhost:8000/webhook") is False

    @patch("skyspy.services.notifications.socket.getaddrinfo")
    def test_unresolvable_hostname_blocked(self, mock_resolve):
        """Test that unresolvable hostnames fail closed."""
        import socket as socket_module

        mock_resolve.side_effect = socket_module.gaierror("Name or service not known")
        assert _is_safe_url("http://does-not-exist.invalid/webhook") is False

    def test_url_without_hostname(self):
        """Test that URLs without hostnames are blocked."""
        assert _is_safe_url("http:///webhook") is False

    def test_malformed_url(self):
        """Test that malformed URLs are handled gracefully."""
        assert _is_safe_url("not-a-url") is False
        assert _is_safe_url("") is False


class NotificationManagerSetupTests(TestCase):
    """Tests for NotificationManager initialization."""

    @patch("apprise.Apprise")
    def test_init_creates_apprise_instance(self, mock_apprise_class):
        """Test that initialization creates an Apprise instance."""
        manager = NotificationManager()
        mock_apprise_class.assert_called_once()
        assert manager.apprise is not None

    @patch("apprise.Apprise")
    @override_settings(APPRISE_URLS="tgram://token/chat,slack://token")
    def test_setup_loads_urls_from_settings(self, mock_apprise_class):
        """Test that APPRISE_URLS are loaded from settings."""
        mock_instance = MagicMock()
        mock_apprise_class.return_value = mock_instance

        NotificationManager()

        # Should add each URL from settings
        assert mock_instance.add.call_count == 2

    @patch("apprise.Apprise")
    def test_reload_urls_clears_and_adds(self, mock_apprise_class):
        """Test that reload_urls clears existing and adds new URLs."""
        mock_instance = MagicMock()
        mock_apprise_class.return_value = mock_instance

        manager = NotificationManager()
        manager.reload_urls("discord://webhook1,slack://webhook2")

        mock_instance.clear.assert_called()
        assert mock_instance.add.call_count >= 2


class NotificationManagerCooldownTests(TestCase):
    """Tests for notification cooldown tracking."""

    def setUp(self):
        """Set up test fixtures."""
        # Clear cooldowns before each test
        with _notification_cooldown_lock:
            _notification_cooldown.clear()

    def tearDown(self):
        """Clean up after tests."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()

    @patch("apprise.Apprise")
    def test_can_notify_first_time_returns_true(self, mock_apprise_class):
        """Test that first notification for a key passes."""
        manager = NotificationManager()
        assert manager.can_notify("test_key") is True

    @patch("apprise.Apprise")
    def test_can_notify_within_cooldown_returns_false(self, mock_apprise_class):
        """Test that second notification within cooldown is blocked."""
        manager = NotificationManager()

        # First notification passes
        assert manager.can_notify("test_key", cooldown=300) is True

        # Second notification immediately after is blocked
        assert manager.can_notify("test_key", cooldown=300) is False

    @patch("apprise.Apprise")
    def test_can_notify_different_keys_independent(self, mock_apprise_class):
        """Test that different keys have independent cooldowns."""
        manager = NotificationManager()

        assert manager.can_notify("key1", cooldown=300) is True
        assert manager.can_notify("key2", cooldown=300) is True

        # key1 should still be blocked
        assert manager.can_notify("key1", cooldown=300) is False

    @patch("apprise.Apprise")
    def test_can_notify_after_cooldown_expires(self, mock_apprise_class):
        """Test that notification passes after cooldown expires by simulating old timestamp."""
        import time as time_module

        manager = NotificationManager()

        # Set an old timestamp directly in the cooldown dict
        with _notification_cooldown_lock:
            _notification_cooldown["test_key_expire"] = time_module.time() - 100

        # Should pass because cooldown (60s) has expired
        assert manager.can_notify("test_key_expire", cooldown=60) is True


class NotificationManagerSendTests(TestCase):
    """Tests for sending notifications."""

    def setUp(self):
        """Set up test fixtures."""
        # Clear cooldowns
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        # Create notification config
        NotificationConfig.objects.all().delete()
        NotificationLog.objects.all().delete()

    def tearDown(self):
        """Clean up after tests."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        NotificationConfig.objects.all().delete()
        NotificationLog.objects.all().delete()

    @patch("apprise.Apprise")
    def test_send_disabled_config_returns_false(self, mock_apprise_class):
        """Test that notifications are not sent when disabled."""
        config = NotificationConfig.get_config()
        config.enabled = False
        config.save()

        manager = NotificationManager()
        result = manager.send("Test", "Test body")

        assert result is False

    @patch("apprise.Apprise")
    @patch("apprise.NotifyType")
    def test_send_success_logs_notification(self, mock_notify_type, mock_apprise_class):
        """Test that successful send creates a log entry."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "tgram://token/chat"
        config.save()

        mock_instance = MagicMock()
        mock_instance.notify.return_value = True
        mock_instance.servers = [MagicMock()]
        mock_apprise_class.return_value = mock_instance
        mock_notify_type.INFO = "info"

        manager = NotificationManager()
        manager.apprise = mock_instance  # Override the apprise instance

        result = manager.send(
            "Test Alert",
            "Test body",
            notify_type="info",
            icao="ABC123",
            callsign="UAL456",
        )

        assert result is True
        assert NotificationLog.objects.count() == 1

        log = NotificationLog.objects.first()
        assert log.notification_type == "info"
        assert log.icao_hex == "ABC123"
        assert log.callsign == "UAL456"

    @patch("apprise.Apprise")
    @patch("apprise.NotifyType")
    def test_send_with_api_url_uses_custom_notifier(self, mock_notify_type, mock_apprise_class):
        """Test that custom API URL creates separate Apprise instance."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.save()

        mock_instance = MagicMock()
        mock_instance.notify.return_value = True
        mock_instance.servers = [MagicMock()]
        mock_apprise_class.return_value = mock_instance
        mock_notify_type.INFO = "info"

        manager = NotificationManager()

        manager.send(
            "Test Alert",
            "Test body",
            api_url="https://example.com/webhook",
        )

        # A new Apprise instance should be created for custom URL
        assert mock_apprise_class.call_count >= 2  # One for init, one for custom URL

    @patch("apprise.Apprise")
    def test_send_with_unsafe_api_url_blocked(self, mock_apprise_class):
        """Test that unsafe API URLs are blocked."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.save()

        mock_instance = MagicMock()
        mock_apprise_class.return_value = mock_instance

        manager = NotificationManager()

        result = manager.send(
            "Test Alert",
            "Test body",
            api_url="http://127.0.0.1/internal",
        )

        assert result is False

    @patch("apprise.Apprise")
    @patch("apprise.NotifyType")
    def test_send_warning_uses_warning_type(self, mock_notify_type, mock_apprise_class):
        """Test that warning priority uses WARNING notify type."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "tgram://token/chat"
        config.save()

        mock_instance = MagicMock()
        mock_instance.notify.return_value = True
        mock_instance.servers = [MagicMock()]
        mock_apprise_class.return_value = mock_instance
        mock_notify_type.INFO = "info"
        mock_notify_type.WARNING = "warning"

        manager = NotificationManager()
        manager.apprise = mock_instance

        manager.send("Test", "Body", notify_type="warning")

        mock_instance.notify.assert_called_once()
        call_kwargs = mock_instance.notify.call_args[1]
        assert call_kwargs["notify_type"] == "warning"

    @patch("apprise.Apprise")
    @patch("apprise.NotifyType")
    def test_send_critical_uses_failure_type(self, mock_notify_type, mock_apprise_class):
        """Test that critical priority uses FAILURE notify type."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.apprise_urls = "tgram://token/chat"
        config.save()

        mock_instance = MagicMock()
        mock_instance.notify.return_value = True
        mock_instance.servers = [MagicMock()]
        mock_apprise_class.return_value = mock_instance
        mock_notify_type.INFO = "info"
        mock_notify_type.FAILURE = "failure"

        manager = NotificationManager()
        manager.apprise = mock_instance

        manager.send("Test", "Body", notify_type="critical")

        mock_instance.notify.assert_called_once()
        call_kwargs = mock_instance.notify.call_args[1]
        assert call_kwargs["notify_type"] == "failure"


class NotificationManagerStatusTests(TestCase):
    """Tests for notification status retrieval."""

    def setUp(self):
        """Set up test fixtures."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        NotificationConfig.objects.all().delete()

    def tearDown(self):
        """Clean up."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        NotificationConfig.objects.all().delete()

    @patch("apprise.Apprise")
    def test_get_status_returns_correct_info(self, mock_apprise_class):
        """Test that get_status returns expected fields."""
        config = NotificationConfig.get_config()
        config.enabled = True
        config.cooldown_seconds = 120
        config.save()

        mock_instance = MagicMock()
        mock_instance.servers = [MagicMock(), MagicMock()]
        mock_apprise_class.return_value = mock_instance

        manager = NotificationManager()
        manager.apprise = mock_instance

        status = manager.get_status()

        assert status["enabled"] is True
        assert status["server_count"] == 2
        assert status["cooldown_seconds"] == 120
        assert "active_cooldowns" in status

    @patch("apprise.Apprise")
    def test_server_count_property(self, mock_apprise_class):
        """Test that server_count returns correct number."""
        mock_instance = MagicMock()
        mock_instance.servers = [MagicMock(), MagicMock(), MagicMock()]
        mock_apprise_class.return_value = mock_instance

        manager = NotificationManager()
        manager.apprise = mock_instance

        assert manager.server_count == 3


class ConvenienceFunctionsTests(TestCase):
    """Tests for convenience functions."""

    def setUp(self):
        """Set up test fixtures."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        NotificationConfig.objects.all().delete()
        NotificationLog.objects.all().delete()

    def tearDown(self):
        """Clean up."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()
        NotificationConfig.objects.all().delete()
        NotificationLog.objects.all().delete()

    @patch("skyspy.services.notifications.notifier")
    def test_send_notification_calls_manager(self, mock_notifier):
        """Test that send_notification calls the global notifier."""
        mock_notifier.send.return_value = True

        result = send_notification("Test", "Body", notify_type="info")

        mock_notifier.send.assert_called_once_with("Test", "Body", "info")
        assert result is True

    @patch("skyspy.services.notifications.notifier")
    def test_send_alert_notification_formats_correctly(self, mock_notifier):
        """Test that send_alert_notification formats title and body."""
        mock_notifier.send.return_value = True

        send_alert_notification(
            rule_name="Test Rule",
            icao="ABC123",
            callsign="UAL456",
            message="Aircraft spotted",
            priority="warning",
        )

        mock_notifier.send.assert_called_once()
        call_kwargs = mock_notifier.send.call_args[1]
        assert call_kwargs["title"] == "Alert: Test Rule"
        assert "ABC123" in call_kwargs["body"]
        assert "UAL456" in call_kwargs["body"]
        assert "Aircraft spotted" in call_kwargs["body"]
        assert call_kwargs["notify_type"] == "warning"
        assert call_kwargs["key"] == "alert:Test Rule:ABC123"

    @patch("skyspy.services.notifications.notifier")
    def test_send_alert_notification_without_callsign(self, mock_notifier):
        """Test alert notification without callsign."""
        mock_notifier.send.return_value = True

        send_alert_notification(
            rule_name="Test Rule",
            icao="ABC123",
            callsign=None,
            message="Aircraft spotted",
        )

        call_kwargs = mock_notifier.send.call_args[1]
        assert "ABC123" in call_kwargs["body"]
        assert "()" not in call_kwargs["body"]  # No empty callsign parens

    @patch("skyspy.services.notifications.notifier")
    def test_send_safety_notification_formats_correctly(self, mock_notifier):
        """Test that send_safety_notification formats title and body."""
        mock_notifier.send.return_value = True

        send_safety_notification(
            event_type="tcas_ra",
            icao="ABC123",
            callsign="UAL456",
            message="TCAS Resolution Advisory",
            severity="critical",
        )

        mock_notifier.send.assert_called_once()
        call_kwargs = mock_notifier.send.call_args[1]
        assert call_kwargs["title"] == "Safety Event: tcas_ra"
        assert "ABC123" in call_kwargs["body"]
        assert "UAL456" in call_kwargs["body"]
        assert call_kwargs["notify_type"] == "critical"
        assert call_kwargs["key"] == "safety:tcas_ra:ABC123"


class CleanupCooldownsTests(TestCase):
    """Tests for cooldown cleanup functionality."""

    def setUp(self):
        """Set up test fixtures."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()

    def tearDown(self):
        """Clean up."""
        with _notification_cooldown_lock:
            _notification_cooldown.clear()

    def test_cleanup_removes_old_entries(self):
        """Test that cleanup removes entries older than 10 minutes."""
        import time as time_module

        now = time_module.time()

        # Add some cooldown entries
        with _notification_cooldown_lock:
            _notification_cooldown["old_key1"] = now - 700  # Very old (>600s)
            _notification_cooldown["old_key2"] = now - 650  # Old (>600s)
            _notification_cooldown["recent_key"] = now - 100  # Recent (<600s)

        cleanup_cooldowns()

        with _notification_cooldown_lock:
            assert "old_key1" not in _notification_cooldown
            assert "old_key2" not in _notification_cooldown
            assert "recent_key" in _notification_cooldown

    def test_cleanup_handles_empty_cooldowns(self):
        """Test that cleanup handles empty cooldown dict gracefully."""
        cleanup_cooldowns()  # Should not raise


@pytest.mark.django_db
class NotificationManagerIntegrationTests:
    """Integration tests for NotificationManager with database."""

    def test_reload_from_db_loads_config(self):
        """Test that reload_from_db reads configuration from database."""
        config = NotificationConfig.get_config()
        # NotificationConfig.apprise_urls uses ";" as the canonical delimiter
        config.apprise_urls = "discord://webhook/token;slack://token"
        config.save()

        with patch("apprise.Apprise") as mock_apprise_class:
            mock_instance = MagicMock()
            mock_apprise_class.return_value = mock_instance

            manager = NotificationManager()
            manager.reload_from_db()

            # Should have cleared and added the two URLs
            mock_instance.clear.assert_called()
            assert mock_instance.add.call_count >= 2


# =============================================================================
# Audit regression tests (pytest-style)
# =============================================================================


class TestAppriseSchemeSsrfGate:
    """webhook_delivery_allowed must validate every host-carrying Apprise scheme."""

    @pytest.mark.parametrize(
        "url",
        [
            "json://10.0.0.5/hook",
            "jsons://192.168.1.10:8443/hook",
            "json://169.254.169.254/latest/meta-data",
            "json://127.0.0.1:6379/",
            "xml://10.0.0.5/hook",
            "form://user:pass@10.0.0.5/hook",
            "ntfy://10.0.0.5/topic",
            "ntfys://user:pass@192.168.0.2/topic",
            "gotify://10.0.0.5/token",
            "hassio://10.0.0.5/accesstoken",
            "mqtt://10.0.0.5/topic",
            "json://[::1]/hook",
        ],
    )
    def test_internal_host_blocked_for_host_schemes(self, url):
        from skyspy.services.notifications import webhook_delivery_allowed

        assert webhook_delivery_allowed(url) is False

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_private_addrinfo)
    def test_hostname_resolving_to_private_ip_blocked(self, mock_resolve):
        from skyspy.services.notifications import webhook_delivery_allowed

        assert webhook_delivery_allowed("json://redis:6379/") is False
        assert webhook_delivery_allowed("gotify://internal-service/token") is False

    @patch("skyspy.services.notifications.socket.getaddrinfo", side_effect=_public_addrinfo)
    def test_public_host_allowed_for_host_schemes(self, mock_resolve):
        from skyspy.services.notifications import webhook_delivery_allowed

        assert webhook_delivery_allowed("jsons://n8n.example.com/webhook/abc") is True
        assert webhook_delivery_allowed("ntfys://ntfy.example.com/mytopic") is True

    def test_unresolvable_host_fails_closed(self):
        import socket as socket_module

        from skyspy.services.notifications import webhook_delivery_allowed

        with patch(
            "skyspy.services.notifications.socket.getaddrinfo", side_effect=socket_module.gaierror("no such host")
        ):
            assert webhook_delivery_allowed("json://does-not-exist.invalid/hook") is False

    def test_missing_host_fails_closed(self):
        from skyspy.services.notifications import webhook_delivery_allowed

        assert webhook_delivery_allowed("json:///hook") is False

    @override_settings(NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS="10.42.0.0/16")
    def test_allowlist_is_honoured_on_the_apprise_path(self):
        from skyspy.services.notifications import webhook_delivery_allowed

        assert webhook_delivery_allowed("json://10.42.252.10:5678/webhook/abc") is True
        assert webhook_delivery_allowed("json://10.43.0.1/webhook/abc") is False

    def test_token_only_schemes_pass_without_dns(self):
        """discord://, slack://, tgram:// carry tokens, not hosts - never resolved."""
        from skyspy.services.notifications import webhook_delivery_allowed

        with patch("skyspy.services.notifications.socket.getaddrinfo") as mock_resolve:
            assert webhook_delivery_allowed("discord://webhook_id/webhook_token") is True
            assert webhook_delivery_allowed("slack://tokenA/tokenB/tokenC") is True
            assert webhook_delivery_allowed("tgram://bottoken/chatid") is True
            # ntfy cloud mode: the "host" slot is the topic on ntfy.sh.
            assert webhook_delivery_allowed("ntfy://mytopic") is True
            mock_resolve.assert_not_called()

    def test_cgnat_range_blocked(self):
        """100.64.0.0/10 (CGNAT / Tailscale) is not is_private in Python - block explicitly."""
        from skyspy.services.notifications import webhook_delivery_allowed

        assert _is_safe_url("http://100.64.0.1/webhook") is False
        assert _is_safe_url("http://100.100.100.100/webhook") is False
        assert webhook_delivery_allowed("json://100.127.255.254/hook") is False
        # Just outside the /10 stays public.
        assert _is_safe_url("http://100.128.0.1/webhook") is True

    @override_settings(NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS="100.64.0.0/10")
    def test_cgnat_range_can_be_allowlisted(self):
        assert _is_safe_url("http://100.64.0.1/webhook") is True


@pytest.mark.django_db
class TestVerifyChannelSsrfGate:
    """The channel test-send must go through the same SSRF gate as real sends."""

    def test_verify_blocks_internal_channel_url(self):
        from skyspy.models.notifications import NotificationChannel
        from skyspy.tasks.notifications import verify_notification_channel

        channel = NotificationChannel.objects.create(
            name="Internal", channel_type="webhook", apprise_url="json://10.0.0.5/hook"
        )

        with patch("skyspy.tasks.notifications.apprise.Apprise") as mock_apprise:
            result = verify_notification_channel(channel.id)

        assert result["success"] is False
        mock_apprise.assert_not_called()
        channel.refresh_from_db()
        assert channel.verified is False
        assert "SSRF" in (channel.last_error or "")

    def test_verify_still_sends_for_safe_channel(self):
        from skyspy.models.notifications import NotificationChannel
        from skyspy.tasks.notifications import verify_notification_channel

        channel = NotificationChannel.objects.create(
            name="Discord", channel_type="discord", apprise_url="discord://webhook_id/webhook_token"
        )

        with patch("skyspy.tasks.notifications.apprise.Apprise") as mock_apprise:
            mock_apprise.return_value.notify.return_value = True
            result = verify_notification_channel(channel.id)

        assert result["success"] is True
        mock_apprise.return_value.add.assert_called_once_with("discord://webhook_id/webhook_token")


class TestSafetyPushCarriesEventMessage:
    """A 7500/7600/7700/TCAS push must say what happened.

    safety.py emits concrete event types (squawk_emergency, tcas_ra, ...) and a
    context without rule_name; the lookup used to fall through to ALERT-rule
    templates ("... triggered rule: {rule_name}") or the generic
    "A notification was triggered." default.
    """

    @staticmethod
    def _channel():
        from skyspy.services.notification_router import RoutedNotification

        return RoutedNotification(
            channel_id=1,
            channel_name="ntfy",
            channel_type="ntfy",
            apprise_url="ntfy://mytopic",
            supports_rich=False,
        )

    @staticmethod
    def _squawk_event(code="7700", kind="emergency", label="EMERGENCY", severity="critical"):
        # Shape produced by SafetyMonitor._check_emergency_squawk
        return {
            "event_type": f"squawk_{kind}",
            "severity": severity,
            "icao": "A1B2C3",
            "icao_hex": "A1B2C3",
            "callsign": "UAL123",
            "squawk": code,
            "message": f"{label}: UAL123 squawking {code}",
            "details": {"squawk": code, "altitude": 35000, "lat": 47.5, "lon": -122.3},
            "aircraft_snapshot": {"hex": "A1B2C3", "flight": "UAL123", "alt_baro": 35000, "squawk": code},
        }

    @staticmethod
    def _template(event_type, title, body, priority=None):
        from types import SimpleNamespace

        return SimpleNamespace(
            event_type=event_type,
            priority=priority,
            title_template=title,
            body_template=body,
            discord_embed=None,
            slack_blocks=None,
        )

    def _prepare(self, event, get_template_for):
        from skyspy.services.notification_dispatcher import NotificationDispatcher
        from skyspy.services.template_engine import template_engine

        context = template_engine.build_context_from_safety_event(event)
        with patch("skyspy.models.notifications.NotificationTemplate.get_template_for", side_effect=get_template_for):
            return NotificationDispatcher()._prepare_payload(
                channel=self._channel(),
                context=context,
                event_type=event["event_type"],
                priority=event["severity"],
                safety_event=True,
            )

    @pytest.mark.parametrize(
        "code,kind,label,severity",
        [
            ("7700", "emergency", "EMERGENCY", "critical"),
            ("7500", "hijack", "HIJACK", "critical"),
            ("7600", "radio_failure", "RADIO FAILURE", "warning"),
        ],
    )
    def test_default_push_carries_squawk_message(self, code, kind, label, severity):
        event = self._squawk_event(code, kind, label, severity)

        payload = self._prepare(event, lambda *_a, **_k: None)

        assert event["message"] in payload.body
        assert code in payload.body
        assert "A notification was triggered" not in payload.body
        assert payload.title and payload.title != "SkysPy Alert: Notification"

    def test_tcas_push_carries_message(self):
        event = {
            "event_type": "tcas_ra",
            "severity": "critical",
            "icao_hex": "A1B2C3",
            "callsign": "UAL123",
            "message": "TCAS RA suspected: UAL123 VS reversed from +2500 to -2000 fpm",
            "details": {"previous_vs": 2500, "current_vs": -2000, "altitude": 20000},
        }

        payload = self._prepare(event, lambda *_a, **_k: None)

        assert "TCAS RA suspected" in payload.body

    def test_alert_templates_are_never_used_for_safety_events(self):
        """Mirrors the seeded DB: only alert-oriented default/priority templates match."""
        alert_default = self._template(
            None, "Alert: {rule_name}", "{callsign} ({icao}) at {altitude}ft triggered rule: {rule_name}"
        )
        event = self._squawk_event()

        payload = self._prepare(event, lambda *_a, **_k: alert_default)

        assert "triggered rule" not in payload.body
        assert event["message"] in payload.body

    def test_seeded_emergency_template_matches_by_family_and_renders(self):
        """`squawk_emergency` must find the template keyed `emergency` (as seeded)."""
        emergency = self._template(
            "emergency",
            "EMERGENCY: {callsign}",
            "EMERGENCY SQUAWK {squawk}\nAircraft: {callsign} ({icao})\nAltitude: {altitude}ft, Position: {lat}, {lon}",
            priority="critical",
        )
        looked_up = []

        def get_template_for(event_type, priority):
            looked_up.append(event_type)
            return emergency if event_type == "emergency" else None

        event = self._squawk_event()
        payload = self._prepare(event, get_template_for)

        assert looked_up[0] == "emergency"
        assert payload.title == "EMERGENCY: UAL123"
        assert "EMERGENCY SQUAWK 7700" in payload.body
        assert "Aircraft: UAL123 (A1B2C3)" in payload.body
        assert "Altitude: 35000ft, Position: 47.5, -122.3" in payload.body
        # ...and the event message is still carried even though the template omits it.
        assert event["message"] in payload.body

    def test_generic_safety_template_used_when_no_family_template(self):
        safety = self._template("safety", "Safety: {event_type}", "{severity} safety event: {event_message}")

        def get_template_for(event_type, priority):
            return safety if event_type == "safety" else None

        event = self._squawk_event("7600", "radio_failure", "RADIO FAILURE", "warning")
        payload = self._prepare(event, get_template_for)

        assert payload.title == "Safety: squawk_radio_failure"
        assert payload.body == "warning safety event: RADIO FAILURE: UAL123 squawking 7600"

    def test_alert_payloads_are_unchanged(self):
        """The alert path keeps its template lookup and default text."""
        from skyspy.services.notification_dispatcher import NotificationDispatcher

        with patch("skyspy.models.notifications.NotificationTemplate.get_template_for", return_value=None):
            payload = NotificationDispatcher()._prepare_payload(
                channel=self._channel(),
                context={"rule_name": "My Rule", "message": "Alert 'My Rule' triggered for UAL123"},
                event_type="alert",
                priority="info",
            )

        assert payload.title == "SkysPy Alert: My Rule"
        assert payload.body == "Alert 'My Rule' triggered for UAL123"

    def test_safety_context_reads_snapshot_and_details(self):
        from skyspy.services.template_engine import template_engine

        context = template_engine.build_context_from_safety_event(self._squawk_event())

        assert context["message"] == context["event_message"] == "EMERGENCY: UAL123 squawking 7700"
        assert context["squawk"] == "7700"
        assert context["altitude"] == 35000
        assert context["lat"] == 47.5 and context["lon"] == -122.3
        assert context["icao"] == "A1B2C3"
