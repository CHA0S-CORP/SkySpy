"""
Django AppConfig for SkysPy.

Exists to wire start-up hooks that need the app registry to be ready.
"""

import logging

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class SkyspyConfig(AppConfig):
    """App configuration for the `skyspy` app (label unchanged: "skyspy")."""

    name = "skyspy"

    def ready(self):
        # Alert-rule cache invalidation on AlertRule post_save/post_delete
        # (fires on commit). Without this, edits made outside the REST API -
        # most visibly the Django admin - never reached the evaluator's cache.
        try:
            from skyspy.services.alert_rule_cache import setup_signals

            setup_signals()
        except ImportError as e:
            logger.warning(f"Alert rule cache signals not connected: {e}")
