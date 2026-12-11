"""
Alert rule caching with pre-compiled optimization hints.

Provides a two-level cache (local memory + Redis) for alert rules
with automatic invalidation via Django signals.
"""

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass, field
from datetime import datetime
from threading import Lock
from typing import Any

from django.conf import settings
from django.db import DatabaseError
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from django.utils import timezone

logger = logging.getLogger(__name__)

# Redis client error base for narrowing cache-op exception handlers. Guarded so
# the module still imports if the redis library is unavailable.
try:
    from redis.exceptions import RedisError
except ImportError:  # pragma: no cover - redis is a core dependency
    RedisError = ()

# Exception types raised by Redis operations (connection loss, timeouts, protocol
# errors) and by from_url() on a missing/malformed REDIS_URL (ValueError — e.g.
# when REDIS_URL is empty, as in tests), which the connection bootstrap must
# treat as "Redis unavailable" and fall back to in-memory.
REDIS_ERRORS = (ConnectionError, OSError, TimeoutError, ValueError, RedisError)

# Maximum allowed regex pattern length to prevent ReDoS attacks
MAX_REGEX_PATTERN_LENGTH = 500


@dataclass
class CompiledRule:
    """
    Pre-compiled rule with optimization hints for fast evaluation.

    Contains pre-computed metadata that helps filter aircraft
    before full condition evaluation.
    """

    # Core rule data
    id: int
    name: str
    rule_type: str | None
    operator: str
    value: str | None
    conditions: dict | None
    priority: str
    cooldown_seconds: int
    api_url: str | None
    owner_id: int | None
    visibility: str
    is_system: bool

    # Scheduling
    starts_at: datetime | None
    expires_at: datetime | None

    # Suppression windows (list of {"day","start","end"} dicts). Carried through
    # the cache so the alert service can evaluate them without a DB fetch.
    suppression_windows: list | None = None

    # Pre-computed optimization hints
    requires_military: bool = False
    requires_position: bool = False
    requires_altitude: bool = False
    requires_speed: bool = False
    target_icao: str | None = None  # For exact ICAO match rules
    target_callsign_prefix: str | None = None  # For callsign prefix rules
    target_squawk: str | None = None  # For exact squawk match

    # Compiled regex patterns (if rule uses regex)
    compiled_regex: Any | None = field(default=None, repr=False)

    def is_scheduled_active(self, now: datetime | None = None) -> bool:
        """Check if rule is active based on schedule."""
        if now is None:
            now = timezone.now()

        if self.starts_at and self.starts_at > now:
            return False
        return not (self.expires_at and self.expires_at < now)

    def can_match(self, aircraft: dict) -> bool:
        """
        Quick pre-filter to determine if this rule could possibly match.

        This is a fast check that filters out obvious non-matches before
        running the full condition evaluation.
        """
        # Military filter - check both 'military' key and 'dbFlags' bit 0
        if self.requires_military:
            is_military = aircraft.get("military")
            if not is_military:
                # Fall back to dbFlags (bit 0 = military)
                db_flags = aircraft.get("dbFlags", 0)
                is_military = bool(db_flags & 1) if isinstance(db_flags, int) else False
            if not is_military:
                return False

        # Position filter (for distance rules) - 0.0 nm (directly overhead) is valid
        if self.requires_position and aircraft.get("distance_nm") is None:
            return False

        # Altitude filter - check both 'alt' and 'alt_baro'
        if self.requires_altitude and aircraft.get("alt") is None and aircraft.get("alt_baro") is None:
            return False

        # Speed filter
        if self.requires_speed and aircraft.get("gs") is None:
            return False

        # Exact ICAO match (fastest path)
        if self.target_icao:
            icao = aircraft.get("hex", "").upper()
            if icao != self.target_icao:
                return False

        # Exact squawk match
        if self.target_squawk:
            squawk = aircraft.get("squawk", "")
            if squawk != self.target_squawk:
                return False

        # Callsign prefix match
        if self.target_callsign_prefix:
            callsign = (aircraft.get("flight") or "").upper()
            if not callsign.startswith(self.target_callsign_prefix):
                return False

        return True

    @classmethod
    def from_db_rule(cls, rule) -> "CompiledRule":
        """Create a CompiledRule from a database AlertRule instance."""
        # Determine optimization hints using mutable dict
        flags = {
            "military": False,
            "position": False,
            "altitude": False,
            "speed": False,
        }
        target_icao = None
        target_callsign_prefix = None
        target_squawk = None
        compiled_regex = None

        # Analyze simple rule type
        if rule.rule_type:
            if rule.rule_type == "military":
                flags["military"] = True
            elif rule.rule_type == "distance":
                flags["position"] = True
            elif rule.rule_type == "altitude":
                flags["altitude"] = True
            elif rule.rule_type == "speed":
                # NOTE: vertical_rate deliberately sets no hint - requires_speed
                # checks `gs`, and an aircraft can report a vertical rate
                # without a ground speed (the evaluator handles a missing vr).
                flags["speed"] = True
            elif rule.rule_type == "icao" and rule.operator == "eq":
                target_icao = (rule.value or "").upper()
            elif rule.rule_type == "squawk" and rule.operator == "eq":
                target_squawk = rule.value
            elif rule.rule_type == "callsign" and rule.operator == "startswith":
                target_callsign_prefix = (rule.value or "").upper()

        # Compile regex if needed
        if rule.operator == "regex" and rule.value:
            try:
                compiled_regex = re.compile(rule.value, re.IGNORECASE)
            except re.error as e:
                logger.warning(f"Invalid regex in rule {rule.id} ('{rule.name}'): pattern '{rule.value[:50]}' - {e}")

        # Analyze complex conditions
        if rule.conditions:
            cls._analyze_conditions(rule.conditions, flags)

        # Get visibility with fallback for old rules
        visibility = getattr(rule, "visibility", "private")
        is_system = getattr(rule, "is_system", False)

        return cls(
            id=rule.id,
            name=rule.name,
            rule_type=rule.rule_type,
            operator=rule.operator,
            value=rule.value,
            conditions=rule.conditions,
            priority=rule.priority,
            cooldown_seconds=rule.cooldown_minutes * 60,
            api_url=rule.api_url,
            owner_id=rule.owner_id,
            visibility=visibility,
            is_system=is_system,
            starts_at=rule.starts_at,
            expires_at=rule.expires_at,
            suppression_windows=getattr(rule, "suppression_windows", None),
            requires_military=flags["military"],
            requires_position=flags["position"],
            requires_altitude=flags["altitude"],
            requires_speed=flags["speed"],
            target_icao=target_icao,
            target_callsign_prefix=target_callsign_prefix,
            target_squawk=target_squawk,
            compiled_regex=compiled_regex,
        )

    # Condition types that imply a hard pre-filter requirement.
    _HINT_FOR_TYPE = {
        "military": "military",
        "distance": "position",
        "altitude": "altitude",
        "speed": "speed",
    }

    @classmethod
    def _analyze_conditions(cls, conditions: dict, flags: dict[str, bool]) -> None:
        """Analyze complex conditions for optimization hints.

        A hint is a HARD pre-filter (aircraft lacking the field are skipped
        before evaluation), so it may only be set when the rule cannot match
        without it: required by every branch of an OR, by any branch of an AND.
        Setting it from a single OR branch (the old behaviour) silently dropped
        e.g. the squawk-7700 branch of "military OR squawk=7700" for every
        civilian aircraft.
        """
        if not isinstance(conditions, dict):
            return
        groups = conditions.get("groups") or []
        group_sets: list[set[str]] = []
        for group in groups:
            if not isinstance(group, dict):
                continue
            cond_sets = []
            for cond in group.get("conditions") or []:
                hint = cls._HINT_FOR_TYPE.get(cond.get("type")) if isinstance(cond, dict) else None
                cond_sets.append({hint} if hint else set())
            if not cond_sets:
                continue
            if str(group.get("logic", "AND")).upper() == "AND":
                group_sets.append(set().union(*cond_sets))
            else:
                group_sets.append(set.intersection(*cond_sets))

        if not group_sets:
            return
        if str(conditions.get("logic", "AND")).upper() == "AND":
            required = set().union(*group_sets)
        else:
            required = set.intersection(*group_sets)
        for hint in required:
            flags[hint] = True


class AlertRuleCache:
    """
    Two-level cache for alert rules (local memory + Redis).

    Features:
    - Local in-memory cache for fastest access
    - Redis cache for cross-worker consistency
    - Automatic invalidation via Django signals
    - Version-based cache coherency
    - Segmented indexes for O(1) rule lookup by ICAO, squawk, and callsign prefix
    """

    # Prefixed with "skyspy:" to namespace keys in the shared Redis instance
    REDIS_KEY = "skyspy:alert:rules:cache"
    VERSION_KEY = "skyspy:alert:rules:version"
    DEFAULT_TTL = 300  # 5 minutes

    def __init__(self):
        self._local_rules: list[CompiledRule] = []
        self._local_version: str = ""
        self._local_refreshed_at: float = 0.0
        self._lock = Lock()
        self._redis = None
        self._redis_retry_at = 0.0
        self._initialized = False
        # True once a refresh has populated the cache - distinct from "has
        # rules", so a deployment with ZERO enabled rules doesn't re-query the
        # DB/Redis for every aircraft on every cycle.
        self._loaded = False

        # Segmented indexes for O(1) rule lookup
        self._rules_by_icao: dict[str, list[CompiledRule]] = {}
        self._rules_by_squawk: dict[str, list[CompiledRule]] = {}
        self._rules_by_callsign_prefix: dict[str, list[CompiledRule]] = {}
        self._general_rules: list[CompiledRule] = []

    @property
    def redis(self):
        """Lazy-load Redis connection."""
        # A failed bootstrap (self._redis is False) is retried after
        # REDIS_RETRY_SEC - one slow Redis at worker boot must not pin this
        # process to the in-memory fallback for its whole lifetime.
        if self._redis is None or (self._redis is False and time.time() >= self._redis_retry_at):
            try:
                import redis

                redis_url = getattr(settings, "REDIS_URL", "redis://redis:6379/0")
                client = redis.from_url(redis_url, decode_responses=True)
                client.ping()
                self._redis = client
            except (ImportError, *REDIS_ERRORS) as e:
                if self._redis is None:
                    logger.warning(f"Redis not available for rule cache: {e}")
                self._redis = False
                self._redis_retry_at = time.time() + self.REDIS_RETRY_SEC
        return self._redis if self._redis else None

    # Sentinel value indicating no version is set (cannot match legitimate versions)
    _NO_VERSION_SENTINEL = "__NO_VERSION__"

    # Without Redis there is no cross-process version to compare, so refresh
    # on a short local TTL instead - rule changes in other processes (or via
    # signals whose on_commit hasn't fired) still land within this window.
    NO_REDIS_TTL = 30.0

    # Even WITH Redis, re-read the DB at least this often. Version bumps only
    # happen on explicit invalidation; a rule changed by a path that misses it
    # (queryset.update, shell, a refresh racing a commit) would otherwise stay
    # stale until the next unrelated edit or a worker restart.
    MAX_AGE = 60.0

    # How long to wait before re-trying a failed Redis bootstrap.
    REDIS_RETRY_SEC = 60.0

    def _needs_refresh(self, current_version: str) -> bool:
        if self._local_version != current_version or not self._loaded:
            return True
        age = time.time() - self._local_refreshed_at
        if current_version == self._NO_VERSION_SENTINEL:
            return age > self.NO_REDIS_TTL
        return age > self.MAX_AGE

    def _is_expired(self) -> bool:
        """True when the loaded cache is past MAX_AGE and must be re-read from the DB."""
        return self._loaded and (time.time() - self._local_refreshed_at > self.MAX_AGE)

    def _get_current_version(self) -> str:
        """Get current cache version from Redis or return sentinel value."""
        if self.redis:
            try:
                version = self.redis.get(self.VERSION_KEY)
                if version:
                    return version
            except REDIS_ERRORS as e:
                logger.debug(f"Could not get cache version from Redis: {e}")
        return self._NO_VERSION_SENTINEL

    def _generate_version(self) -> str:
        """Generate a new cache version string with strong uniqueness."""
        import uuid

        return hashlib.md5(
            f"{datetime.utcnow().isoformat()}:{uuid.uuid4().hex}".encode(),
            usedforsecurity=False,  # nosec B324 - MD5 used for cache versioning, not security
        ).hexdigest()[:16]

    def get_active_rules(self, user_id: int | None = None) -> list[CompiledRule]:
        """
        Get all active (enabled) rules from cache.

        Args:
            user_id: Optional user ID to filter by visibility

        Returns:
            List of CompiledRule instances
        """
        with self._lock:
            # Check if local cache is valid
            current_version = self._get_current_version()

            if self._needs_refresh(current_version):
                # Refresh from database (bypassing the shared Redis copy when
                # the refresh is age-driven and the version is unchanged)
                self._refresh_cache(force_db=self._local_version == current_version and self._is_expired())

            rules = self._local_rules

        # Filter by visibility if user_id provided
        if user_id is not None:
            rules = [r for r in rules if r.visibility == "public" or r.visibility == "shared" or r.owner_id == user_id]

        return rules

    def _refresh_cache(self, force_db: bool = False) -> None:
        """Refresh the cache from database.

        force_db skips the shared Redis copy (used for the MAX_AGE refresh,
        where that copy is exactly the possibly-stale data being re-validated).
        """
        from skyspy.models import AlertRule

        try:
            # Try to get from Redis first
            if self.redis and not force_db:
                cached_data = self.redis.get(self.REDIS_KEY)
                if cached_data:
                    try:
                        rules_data = json.loads(cached_data)
                        self._local_rules = [self._deserialize_rule(r) for r in rules_data]
                        self._local_version = self._get_current_version()
                        self._local_refreshed_at = time.time()
                        self._loaded = True
                        logger.debug(f"Loaded {len(self._local_rules)} rules from Redis cache")
                        # Build segmented indexes for O(1) lookup
                        self._build_segmented_indexes()
                        return
                    except (json.JSONDecodeError, KeyError) as e:
                        logger.warning(f"Invalid Redis cache data: {e}")

            # Fetch from database
            db_rules = AlertRule.objects.filter(enabled=True).select_related("owner")
            self._local_rules = [CompiledRule.from_db_rule(r) for r in db_rules]

            # Store in Redis
            if self.redis:
                try:
                    rules_data = [self._serialize_rule(r) for r in self._local_rules]
                    self.redis.setex(self.REDIS_KEY, self.DEFAULT_TTL, json.dumps(rules_data))
                    new_version = self._generate_version()
                    self.redis.set(self.VERSION_KEY, new_version)
                    self._local_version = new_version
                except (*REDIS_ERRORS, TypeError, ValueError) as e:
                    logger.warning(f"Failed to store rules in Redis: {e}")
                    # Match the sentinel _get_current_version returns when
                    # Redis is unavailable, or every lookup re-refreshes
                    self._local_version = self._NO_VERSION_SENTINEL
            else:
                # No Redis: _get_current_version always returns the sentinel,
                # so the local version must match it - a random version here
                # forced a full DB reload + regex recompile per aircraft.
                self._local_version = self._NO_VERSION_SENTINEL

            self._local_refreshed_at = time.time()
            self._loaded = True
            logger.debug(f"Refreshed rule cache with {len(self._local_rules)} rules")

            # Build segmented indexes for O(1) lookup
            self._build_segmented_indexes()

        except (DatabaseError, *REDIS_ERRORS, ValueError, KeyError, TypeError, AttributeError) as e:
            logger.error(f"Failed to refresh rule cache: {e}")
            # Keep existing cache on error
            if not self._local_rules:
                self._local_rules = []
            if self._loaded:
                # Back off the age-driven refresh so a DB outage doesn't turn
                # into one failed query per aircraft; the stale-but-loaded
                # rules keep serving until the next MAX_AGE attempt.
                self._local_refreshed_at = time.time()

    def _serialize_rule(self, rule: CompiledRule) -> dict:
        """Serialize a CompiledRule for Redis storage."""
        return {
            "id": rule.id,
            "name": rule.name,
            "rule_type": rule.rule_type,
            "operator": rule.operator,
            "value": rule.value,
            "conditions": rule.conditions,
            "priority": rule.priority,
            "cooldown_seconds": rule.cooldown_seconds,
            "api_url": rule.api_url,
            "owner_id": rule.owner_id,
            "visibility": rule.visibility,
            "is_system": rule.is_system,
            "starts_at": rule.starts_at.isoformat() if rule.starts_at else None,
            "expires_at": rule.expires_at.isoformat() if rule.expires_at else None,
            "suppression_windows": rule.suppression_windows,
            "requires_military": rule.requires_military,
            "requires_position": rule.requires_position,
            "requires_altitude": rule.requires_altitude,
            "requires_speed": rule.requires_speed,
            "target_icao": rule.target_icao,
            "target_callsign_prefix": rule.target_callsign_prefix,
            "target_squawk": rule.target_squawk,
        }

    def _deserialize_rule(self, data: dict) -> CompiledRule:
        """Deserialize a CompiledRule from Redis storage."""
        starts_at = None
        expires_at = None

        if data.get("starts_at"):
            starts_at = datetime.fromisoformat(data["starts_at"])
            if timezone.is_naive(starts_at):
                starts_at = timezone.make_aware(starts_at)

        if data.get("expires_at"):
            expires_at = datetime.fromisoformat(data["expires_at"])
            if timezone.is_naive(expires_at):
                expires_at = timezone.make_aware(expires_at)

        # Recompile regex if needed, with length validation to prevent ReDoS
        compiled_regex = None
        if data.get("operator") == "regex" and data.get("value"):
            pattern_value = data["value"]
            if len(pattern_value) > MAX_REGEX_PATTERN_LENGTH:
                logger.warning(
                    f"Regex pattern too long in rule {data.get('id')}: "
                    f"{len(pattern_value)} chars (max {MAX_REGEX_PATTERN_LENGTH}), skipping compilation"
                )
            else:
                try:
                    compiled_regex = re.compile(pattern_value, re.IGNORECASE)
                except re.error as e:
                    logger.warning(f"Invalid regex pattern in rule {data.get('id')}: {pattern_value} - {e}")

        return CompiledRule(
            id=data["id"],
            name=data["name"],
            rule_type=data.get("rule_type"),
            operator=data["operator"],
            value=data.get("value"),
            conditions=data.get("conditions"),
            priority=data["priority"],
            cooldown_seconds=data["cooldown_seconds"],
            api_url=data.get("api_url"),
            owner_id=data.get("owner_id"),
            visibility=data.get("visibility", "private"),
            is_system=data.get("is_system", False),
            starts_at=starts_at,
            expires_at=expires_at,
            suppression_windows=data.get("suppression_windows"),
            requires_military=data.get("requires_military", False),
            requires_position=data.get("requires_position", False),
            requires_altitude=data.get("requires_altitude", False),
            requires_speed=data.get("requires_speed", False),
            target_icao=data.get("target_icao"),
            target_callsign_prefix=data.get("target_callsign_prefix"),
            target_squawk=data.get("target_squawk"),
            compiled_regex=compiled_regex,
        )

    def _build_segmented_indexes(self) -> None:
        """
        Build segmented indexes for O(1) rule lookup.

        Categorizes rules by their target (ICAO, squawk, callsign prefix)
        to enable efficient lookup when checking aircraft.
        """
        from collections import defaultdict

        by_icao: dict[str, list[CompiledRule]] = defaultdict(list)
        by_squawk: dict[str, list[CompiledRule]] = defaultdict(list)
        by_callsign_prefix: dict[str, list[CompiledRule]] = defaultdict(list)
        general: list[CompiledRule] = []

        for rule in self._local_rules:
            # Check if rule targets a specific ICAO
            if rule.target_icao:
                by_icao[rule.target_icao.upper()].append(rule)
            # Check if rule targets a specific squawk
            elif rule.target_squawk:
                by_squawk[rule.target_squawk].append(rule)
            # Check if rule targets a callsign prefix
            elif rule.target_callsign_prefix:
                by_callsign_prefix[rule.target_callsign_prefix.upper()].append(rule)
            # General rules apply to all aircraft
            else:
                general.append(rule)

        self._rules_by_icao = dict(by_icao)
        self._rules_by_squawk = dict(by_squawk)
        self._rules_by_callsign_prefix = dict(by_callsign_prefix)
        self._general_rules = general

        logger.debug(
            f"Built segmented indexes: {len(self._rules_by_icao)} ICAO rules, "
            f"{len(self._rules_by_squawk)} squawk rules, "
            f"{len(self._rules_by_callsign_prefix)} callsign prefix rules, "
            f"{len(self._general_rules)} general rules"
        )

    def get_rules_for_aircraft(self, aircraft: dict) -> list[CompiledRule]:
        """
        Get rules that could potentially match this aircraft.

        Uses segmented indexes for O(1) lookup of targeted rules,
        reducing the number of rules to evaluate per aircraft.

        Args:
            aircraft: Aircraft data dictionary with hex, squawk, flight fields

        Returns:
            List of CompiledRule instances that could match this aircraft
        """
        icao = (aircraft.get("hex") or "").upper()
        squawk = aircraft.get("squawk") or ""
        callsign = (aircraft.get("flight") or "").upper().strip()

        with self._lock:
            # Ensure cache is valid before accessing indexes
            current_version = self._get_current_version()
            if self._needs_refresh(current_version):
                self._refresh_cache(force_db=self._local_version == current_version and self._is_expired())

            rules: list[CompiledRule] = []

            # O(1) lookup for ICAO-targeted rules
            if icao and icao in self._rules_by_icao:
                rules.extend(self._rules_by_icao[icao])

            # O(1) lookup for squawk-targeted rules
            if squawk and squawk in self._rules_by_squawk:
                rules.extend(self._rules_by_squawk[squawk])

            # Prefix matching for callsign (iterate over prefix rules)
            if callsign:
                for prefix, prefix_rules in self._rules_by_callsign_prefix.items():
                    if callsign.startswith(prefix):
                        rules.extend(prefix_rules)

            # Always include general rules (they apply to all aircraft)
            rules.extend(self._general_rules)

            return rules

    def invalidate(self) -> None:
        """
        Invalidate the cache, forcing a refresh on next access.

        Called via Django signal when rules are created/updated/deleted.
        """
        with self._lock:
            self._local_version = ""
            self._local_refreshed_at = 0.0
            self._local_rules = []
            self._loaded = False
            # Clear segmented indexes
            self._rules_by_icao = {}
            self._rules_by_squawk = {}
            self._rules_by_callsign_prefix = {}
            self._general_rules = []

        if self.redis:
            try:
                self.redis.delete(self.REDIS_KEY)
                new_version = self._generate_version()
                self.redis.set(self.VERSION_KEY, new_version)
            except REDIS_ERRORS as e:
                logger.warning(f"Failed to invalidate Redis cache: {e}")

        logger.debug("Alert rule cache invalidated")

    def get_rule_by_id(self, rule_id: int) -> CompiledRule | None:
        """Get a specific rule by ID from cache."""
        rules = self.get_active_rules()
        for rule in rules:
            if rule.id == rule_id:
                return rule
        return None

    def get_status(self) -> dict:
        """Get cache status information."""
        return {
            "cached_rules": len(self._local_rules),
            "cache_version": self._local_version,
            "redis_available": bool(self.redis),
            "segmented_indexes": {
                "icao_rules": len(self._rules_by_icao),
                "squawk_rules": len(self._rules_by_squawk),
                "callsign_prefix_rules": len(self._rules_by_callsign_prefix),
                "general_rules": len(self._general_rules),
            },
        }


# Global singleton instance
rule_cache = AlertRuleCache()


def _connect_signals():
    """Connect Django signals for cache invalidation."""
    from django.db import transaction

    from skyspy.models import AlertRule

    # post_save/post_delete fire before the surrounding transaction commits, so
    # invalidate on commit - otherwise a concurrent refresh can re-read the old
    # rows and pin stale rules under a fresh cache version.

    # weak=False: these receivers are closures local to this function; with the
    # default weak reference they are garbage-collected as soon as it returns
    # and the signal silently never fires. dispatch_uid keeps a repeat call
    # (setup_signals is idempotent) from double-registering.
    @receiver(post_save, sender=AlertRule, weak=False, dispatch_uid="skyspy_alert_rule_cache_save")
    def invalidate_on_save(sender, instance, **kwargs):
        """Invalidate cache when a rule is saved (after the transaction commits)."""
        transaction.on_commit(rule_cache.invalidate)
        logger.debug(f"Rule cache invalidation scheduled after save of rule {instance.id}")

    @receiver(post_delete, sender=AlertRule, weak=False, dispatch_uid="skyspy_alert_rule_cache_delete")
    def invalidate_on_delete(sender, instance, **kwargs):
        """Invalidate cache when a rule is deleted (after the transaction commits)."""
        transaction.on_commit(rule_cache.invalidate)
        logger.debug(f"Rule cache invalidation scheduled after delete of rule {instance.id}")


# Connect signals when module loads
# Note: This needs to happen after Django is ready, typically in apps.py
def setup_signals():
    """Call this from apps.py ready() method."""
    _connect_signals()
