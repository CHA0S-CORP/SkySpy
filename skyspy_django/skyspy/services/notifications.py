"""
Notification service using Apprise for multi-platform notifications.

Supports:
- Multiple notification platforms via Apprise
- Per-rule webhook URL overrides
- Cooldown tracking to prevent spam
- Database configuration and logging
"""

import ipaddress
import logging
import socket
import threading
import time
from urllib.parse import urlparse

import apprise
from django.conf import settings
from django.db import DatabaseError

from skyspy.models import NotificationConfig, NotificationLog

logger = logging.getLogger(__name__)

# Cooldown tracking (in-memory for performance)
_notification_cooldown: dict[str, float] = {}
_notification_cooldown_lock = threading.Lock()

# Private/internal IP ranges that should be blocked for SSRF prevention
_BLOCKED_IP_RANGES = [
    ipaddress.ip_network("127.0.0.0/8"),  # Loopback
    ipaddress.ip_network("10.0.0.0/8"),  # Private Class A
    ipaddress.ip_network("172.16.0.0/12"),  # Private Class B
    ipaddress.ip_network("192.168.0.0/16"),  # Private Class C
    ipaddress.ip_network("169.254.0.0/16"),  # Link-local
    # CGNAT / shared address space (RFC 6598) - also the Tailscale tailnet range.
    # Python's ipaddress does NOT flag this as is_private, so list it explicitly.
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),  # IPv6 loopback
    ipaddress.ip_network("fc00::/7"),  # IPv6 private
    ipaddress.ip_network("fe80::/10"),  # IPv6 link-local
]


def _allowed_private_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    """Operator-configured CIDRs/IPs exempt from the SSRF private-IP block.

    Empty (default) blocks all private targets. Parsed per call so test settings
    overrides take effect; the list is tiny so cost is negligible.
    """
    raw = getattr(settings, "NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS", "") or ""
    networks = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning(f"Ignoring invalid NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS entry: {entry!r}")
    return networks


def _is_blocked_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check whether an IP address is private/loopback/link-local/reserved.

    An operator allowlist (NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS) can exempt
    specific private ranges so webhooks can reach a trusted internal receiver.
    """
    if any(ip in net for net in _allowed_private_networks()):
        return False
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return True
    return any(ip in blocked_range for blocked_range in _BLOCKED_IP_RANGES)


# Apprise schemes whose URL carries an arbitrary HOSTNAME that Apprise will open
# a connection to. These are SSRF sinks exactly like a bare http(s) webhook
# (json:// IS an HTTP POST to the named host), so their host is validated the
# same way. Token-only schemes (discord://, slack://, tgram://, pover://, …)
# put an opaque token where the host would be and always talk to the vendor's
# fixed endpoint, so they are not listed (resolving a token would fail closed
# and break them).
_APPRISE_HOST_SCHEMES = frozenset(
    {
        "json",
        "jsons",
        "xml",
        "xmls",
        "form",
        "forms",
        "ntfy",
        "ntfys",
        "gotify",
        "gotifys",
        "hassio",
        "hassios",
        "mqtt",
        "mqtts",
        "apprise",
        "apprises",
        "bark",
        "barks",
        "rocket",
        "rockets",
        "mmost",
        "mmosts",
        "matrix",
        "matrixs",
        "ncloud",
        "nclouds",
        "nctalk",
        "nctalks",
        "signal",
        "signals",
        "kodi",
        "kodis",
        "xbmc",
        "xbmcs",
        "emby",
        "embys",
        "synology",
        "synologys",
        "enigma2",
        "enigma2s",
        "growl",
        "syslog",
        "rsyslog",
    }
)


def _apprise_url_uses_vendor_cloud(scheme: str, parsed) -> bool:
    """True for host-scheme URLs whose "host" slot is a token, not a hostname.

    - ``ntfy://topic`` (no path): Apprise treats the host slot as the topic and
      posts to the public ntfy.sh service.
    - ``matrix://token`` (no credentials, no path): t2bot.io webhook mode.
    Anything else in those schemes names a real, self-hosted server.
    """
    has_path = bool((parsed.path or "").strip("/"))
    if scheme in ("ntfy", "ntfys"):
        return not has_path and not parsed.username
    if scheme in ("matrix", "matrixs"):
        return not has_path and not parsed.username and not parsed.password
    return False


def webhook_delivery_allowed(url: str) -> bool:
    """Gate apprise delivery at the choke point (SSRF prevention).

    http/https webhook targets AND every Apprise scheme that carries an
    arbitrary hostname (json://, xml://, form://, ntfy://host, gotify://, …)
    are SSRF-validated: the host is resolved and blocked when it is
    private/internal, unless NOTIFICATION_WEBHOOK_ALLOWED_PRIVATE_CIDRS exempts
    it. Token-only apprise schemes (discord://, slack://, tgram://, …) talk to
    a fixed vendor endpoint and pass through. Fails closed on anything
    unparseable.
    """
    try:
        parsed = urlparse(url)
        scheme = (parsed.scheme or "").lower()
    except (ValueError, AttributeError, TypeError):
        return False
    if scheme in ("http", "https"):
        return _is_safe_url(url)
    if scheme in _APPRISE_HOST_SCHEMES:
        try:
            if _apprise_url_uses_vendor_cloud(scheme, parsed):
                return True
            hostname = parsed.hostname
        except ValueError:
            return False
        if not hostname:
            logger.warning(f"Blocked {scheme}:// notification URL with no hostname")
            return False
        return _is_safe_host(hostname)
    return True


def _is_safe_host(hostname: str) -> bool:
    """Validate that a hostname / literal IP is not a private/internal target.

    Literal IPs are checked directly; names are resolved and blocked if ANY
    resolved address is private/internal (fail-closed on resolution errors).
    The operator allowlist is honoured via _is_blocked_ip().
    """
    try:
        try:
            ip = ipaddress.ip_address(hostname)
        except ValueError:
            # Not a literal IP - resolve the hostname and check every resolved
            # address so names like "localhost" or "redis" can't bypass the filter.
            try:
                addr_info = socket.getaddrinfo(hostname, None)
            except (socket.gaierror, OSError) as e:
                # Fail closed: if we can't resolve it, we can't validate it
                logger.warning(f"Blocked notification URL: hostname did not resolve ({type(e).__name__})")
                return False

            for _family, _type, _proto, _canonname, sockaddr in addr_info:
                try:
                    resolved = ipaddress.ip_address(sockaddr[0])
                except ValueError:
                    logger.warning("Blocked notification URL: unparseable resolved address")
                    return False
                if _is_blocked_ip(resolved):
                    logger.warning("Blocked notification URL: hostname resolves to a private/internal address")
                    return False

            return True

        # Literal IP address - check against blocked ranges
        if _is_blocked_ip(ip):
            logger.warning("Blocked notification URL: targets a private/internal IP")
            return False

        return True
    except Exception as e:  # broad: SSRF security boundary must fail closed on any unexpected error
        logger.warning(f"Host validation error: {e}")
        return False


def _is_safe_url(url: str) -> bool:
    """
    Validate that a URL is safe to use as a webhook destination.

    Checks:
    - URL scheme is http or https
    - Host is not a private/internal IP address (SSRF prevention)
    - Hostnames are resolved via DNS and blocked if any resolved address
      is private/internal (fail-closed on resolution errors)

    Args:
        url: The URL to validate

    Returns:
        True if the URL is safe, False otherwise
    """
    try:
        parsed = urlparse(url)

        # Only allow http and https schemes
        if parsed.scheme not in ("http", "https"):
            logger.warning(f"Blocked URL with invalid scheme: {parsed.scheme}")
            return False

        # Check if hostname is present
        if not parsed.hostname:
            logger.warning("Blocked URL with no hostname")
            return False

        return _is_safe_host(parsed.hostname)

    except Exception as e:  # broad: SSRF security boundary must fail closed on any unexpected error
        logger.warning(f"URL validation error: {e}")
        return False


def pin_and_validate_url(url: str) -> tuple[str | None, dict]:
    """
    Validate a webhook URL and pin its DNS resolution (SSRF prevention).

    _is_safe_url alone is validate-then-fetch: the delivery client re-resolves
    the hostname, so TTL-0 DNS rebinding can swap in a private IP between the
    check and the connect. For plain-http URLs we therefore resolve ONCE,
    validate the literal IP, and rewrite the URL to connect to that pinned IP
    while preserving the original hostname in a Host header. HTTPS URLs keep
    their hostname: certificate verification already defeats rebinding (an
    internal service cannot present a valid cert for the attacker's domain).

    Returns:
        (request_url, extra_headers) - request_url is None if the URL is unsafe.
    """
    if not _is_safe_url(url):
        return None, {}

    parsed = urlparse(url)
    if parsed.scheme != "http" or not parsed.hostname:
        return url, {}

    # Already a literal IP - nothing to pin
    try:
        ipaddress.ip_address(parsed.hostname)
        return url, {}
    except ValueError:
        pass

    try:
        addr_info = socket.getaddrinfo(parsed.hostname, parsed.port or 80, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, OSError):
        return None, {}

    pinned = None
    for _family, _type, _proto, _canonname, sockaddr in addr_info:
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            return None, {}
        if _is_blocked_ip(resolved):
            return None, {}
        if pinned is None:
            pinned = resolved

    if pinned is None:
        return None, {}

    host_header = parsed.hostname if parsed.port is None else f"{parsed.hostname}:{parsed.port}"
    ip_literal = f"[{pinned}]" if pinned.version == 6 else str(pinned)
    netloc = ip_literal if parsed.port is None else f"{ip_literal}:{parsed.port}"
    pinned_url = parsed._replace(netloc=netloc).geturl()
    return pinned_url, {"Host": host_header}


class NotificationManager:
    """Manages notifications via Apprise."""

    def __init__(self):
        self.apprise = apprise.Apprise()
        self._setup_notifications()

    def _setup_notifications(self):
        """Set up notification URLs from settings."""
        apprise_urls = getattr(settings, "APPRISE_URLS", "")
        if apprise_urls:
            for url in apprise_urls.split(","):
                url = url.strip()
                if url:
                    self.apprise.add(url)

    def reload_from_db(self):
        """Reload URLs from database config."""
        try:
            config = NotificationConfig.get_config()
            if config and config.apprise_urls:
                self.apprise.clear()
                # NotificationConfig.apprise_urls uses ";" as the canonical delimiter
                # (see serializers/notifications.py, api/notifications.py)
                for url in config.apprise_urls.split(";"):
                    url = url.strip()
                    if url:
                        self.apprise.add(url)
        except (KeyError, AttributeError, TypeError) as e:
            logger.warning(f"Failed to reload notification config: {e}")

    def reload_urls(self, urls: str):
        """Reload notification URLs."""
        self.apprise.clear()
        for url in urls.split(","):
            url = url.strip()
            if url:
                self.apprise.add(url)

    def can_notify(self, key: str, cooldown: int = None) -> bool:
        """
        Check if notification can be sent (respects cooldown).

        Uses atomic check-and-set to prevent race conditions.
        Returns True and sets cooldown if notification can proceed.
        """
        if cooldown is None:
            cooldown = getattr(settings, "NOTIFICATION_COOLDOWN", 300)

        now = time.time()
        with _notification_cooldown_lock:
            last_sent = _notification_cooldown.get(key, 0)
            if (now - last_sent) > cooldown:
                # Atomic check-and-set: update cooldown while holding lock
                _notification_cooldown[key] = now
                return True
            return False

    def send(
        self,
        title: str,
        body: str,
        notify_type: str = "info",
        key: str | None = None,
        icao: str | None = None,
        callsign: str | None = None,
        details: dict | None = None,
        api_url: str | None = None,
    ) -> bool:
        """
        Send notification with optional per-rule API URL override.

        Args:
            title: Notification title
            body: Notification body text
            notify_type: Type (info, warning, emergency)
            key: Cooldown key
            icao: Aircraft ICAO hex
            callsign: Aircraft callsign
            details: Additional details dict
            api_url: Override webhook URL

        Returns:
            True if notification sent successfully
        """
        # Check if enabled
        try:
            config = NotificationConfig.get_config()
            if config and not config.enabled:
                return False
            cooldown = config.cooldown_seconds if config else getattr(settings, "NOTIFICATION_COOLDOWN", 300)
        except DatabaseError as e:
            logger.warning(f"Failed to check notification config: {e}")
            cooldown = getattr(settings, "NOTIFICATION_COOLDOWN", 300)

        # Use per-rule API URL if provided
        notifier = self.apprise
        if api_url:
            # Validate URL before using it (SSRF prevention)
            if not _is_safe_url(api_url):
                logger.warning(f"Blocked unsafe webhook URL: {api_url[:100]}")
                return False
            notifier = apprise.Apprise()
            notifier.add(api_url)
        elif not self.apprise.servers:
            self.reload_from_db()
            if not self.apprise.servers:
                return False

        cooldown_key = key or f"{notify_type}:{icao}:{callsign}"
        if not self.can_notify(cooldown_key, cooldown):
            return False

        try:
            apprise_type = apprise.NotifyType.INFO
            if notify_type == "warning":
                apprise_type = apprise.NotifyType.WARNING
            elif notify_type in ("emergency", "critical"):
                apprise_type = apprise.NotifyType.FAILURE

            result = notifier.notify(title=title, body=body, notify_type=apprise_type)

            if result:
                # Note: cooldown was already set atomically in can_notify()
                # Log notification
                try:
                    NotificationLog.objects.create(
                        notification_type=notify_type,
                        icao_hex=icao,
                        callsign=callsign,
                        message=f"{title}: {body}",
                        details=details or {},
                    )
                except DatabaseError as e:
                    logger.warning(f"Failed to log notification: {e}")

                logger.info(f"Notification sent: {title}")
            else:
                logger.warning(f"Notification failed: {title}")

            return result

        except Exception as e:  # broad: Apprise dispatches to many third-party platforms with unknowable failure modes
            logger.error(f"Notification error: {e}")
            return False

    @property
    def server_count(self) -> int:
        """Get number of configured notification servers."""
        return len(self.apprise.servers)

    def get_status(self) -> dict:
        """Get notification service status."""
        try:
            config = NotificationConfig.get_config()
            enabled = config.enabled if config else True
            cooldown = config.cooldown_seconds if config else getattr(settings, "NOTIFICATION_COOLDOWN", 300)
        except DatabaseError:
            enabled = True
            cooldown = 300

        with _notification_cooldown_lock:
            active_cooldowns = len(_notification_cooldown)
        return {
            "enabled": enabled,
            "server_count": self.server_count,
            "cooldown_seconds": cooldown,
            "active_cooldowns": active_cooldowns,
        }


# Global notification manager instance
notifier = NotificationManager()


def send_notification(title: str, body: str, notify_type: str = "info", **kwargs) -> bool:
    """Convenience function to send notification."""
    return notifier.send(title, body, notify_type, **kwargs)


def send_alert_notification(
    rule_name: str,
    icao: str,
    callsign: str | None,
    message: str,
    priority: str = "info",
    api_url: str | None = None,
    details: dict | None = None,
) -> bool:
    """Send notification for triggered alert rule."""
    title = f"Alert: {rule_name}"
    body = f"{icao}"
    if callsign:
        body += f" ({callsign})"
    body += f": {message}"

    return notifier.send(
        title=title,
        body=body,
        notify_type=priority,
        key=f"alert:{rule_name}:{icao}",
        icao=icao,
        callsign=callsign,
        api_url=api_url,
        details=details,
    )


def send_safety_notification(
    event_type: str,
    icao: str,
    callsign: str | None,
    message: str,
    severity: str = "warning",
    details: dict | None = None,
) -> bool:
    """Send notification for safety event."""
    title = f"Safety Event: {event_type}"
    body = f"{icao}"
    if callsign:
        body += f" ({callsign})"
    body += f": {message}"

    return notifier.send(
        title=title,
        body=body,
        notify_type=severity,
        key=f"safety:{event_type}:{icao}",
        icao=icao,
        callsign=callsign,
        details=details,
    )


def cleanup_cooldowns():
    """Clean up old cooldown entries to prevent memory growth."""
    now = time.time()
    # Keep entries for 2x the configured cooldown (minimum 10 minutes) so
    # cooldowns longer than the old fixed 600s cutoff remain enforceable
    try:
        config = NotificationConfig.get_config()
        cooldown = (config.cooldown_seconds if config else None) or getattr(settings, "NOTIFICATION_COOLDOWN", 300)
    except DatabaseError as e:
        logger.warning(f"Failed to read notification config for cooldown cleanup: {e}")
        cooldown = getattr(settings, "NOTIFICATION_COOLDOWN", 300)
    cutoff = now - max(600, cooldown * 2)
    with _notification_cooldown_lock:
        stale_keys = [k for k, v in _notification_cooldown.items() if v < cutoff]
        for k in stale_keys:
            _notification_cooldown.pop(k, None)
    if stale_keys:
        logger.debug(f"Cleaned up {len(stale_keys)} cooldown entries")
