"""
Aircraft streaming task for real-time ADS-B updates.

Supports two streaming modes:
1. SSE (Server-Sent Events) - connects to /v2/sse endpoint (preferred)
2. TCP - connects to readsb's --net-json-port (legacy fallback)

SSE mode is preferred as it:
- Works through HTTP proxies and load balancers
- Has built-in reconnection support
- Is compatible with ADSBexchange format

Architecture for low latency:
- Hot path: normalize -> broadcast (no database, minimal cache)
- Cold path: periodic flush to database (async, non-blocking)
"""

import json
import logging
import socket
import time
from collections import deque
from threading import Lock
from typing import Any

import requests
from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from skyspy.socketio.utils import sync_emit

logger = logging.getLogger(__name__)

# ============================================================================
# In-memory buffers (for low-latency operation)
# ============================================================================
#
# IMPORTANT DEPLOYMENT CONSTRAINT: these module-level buffers are shared
# between the producer (stream_aircraft) and the consumers
# (flush_stream_to_database / process_new_aircraft_lookups / cleanup_stale_aircraft).
# They only work when producer AND consumers run in the SAME worker process, so
# ALL of them are pinned to the `polling` queue (see celery.py task_routes) which
# a single dedicated realtime worker consumes. When the worker fleet was split
# into a gevent `realtime` (polling) worker + a threads `io` worker, these
# cold-path tasks were briefly left on the `database`/`default` queues (io
# worker) — a DIFFERENT process — so they drained EMPTY buffers and
# AircraftSighting/track persistence silently stopped. Keep them on `polling`.
# The proper long-term fix is to move these buffers to Redis so producer and
# consumers can live in different processes; until then, do NOT re-route them.

# Current aircraft state (hot path - updated on every message)
_aircraft_state: dict[str, dict] = {}  # icao -> aircraft data
_aircraft_state_lock = Lock()

# Buffer for database writes (cold path - flushed periodically). deque(maxlen)
# silently discards the OLDEST row on overflow, so a lagging flush or a feed
# burst would drop positions with no trace. _db_buffer_dropped counts those
# discards so flush_stream_to_database can surface them instead of losing data
# silently; the flush also re-queues failed batches, so overflow is the sole
# remaining loss path. Sized for ~10s of a dense feed at the 5s flush cadence.
_db_write_buffer: deque[dict] = deque(maxlen=50000)
_db_buffer_dropped = 0

# Monotonic count of stream messages received this process - synced to the
# "aircraft_messages" cache key so emit_stats_tick / the REST status endpoint
# can compute a message rate while streaming (poll_aircraft, the only other
# writer, early-returns when the stream is active).
_messages_total = 0
_db_buffer_lock = Lock()

# Track seen aircraft for info lookups (avoid redundant queries)
_seen_aircraft: set[str] = set()
_seen_aircraft_lock = Lock()

# Track new aircraft for batch lookup (thread-safe with lock)
_new_aircraft_queue: deque[str] = deque(maxlen=500)
_new_aircraft_queue_lock = Lock()

# Track (hex, callsign) pairs for route lookup, plus a per-hex "last callsign
# enqueued" map so a route is only re-fetched when the callsign changes.
_route_lookup_queue: deque[tuple[str, str]] = deque(maxlen=500)
_route_lookup_lock = Lock()
_route_callsign_seen: dict[str, str] = {}
_route_callsign_seen_lock = Lock()

# Last state snapshot for change detection (thread-safe with lock)
_previous_icaos: set[str] = set()
_previous_icaos_lock = Lock()

# Track when each aircraft was last updated (for periodic stale cleanup)
_aircraft_last_updated: dict[str, float] = {}  # icao -> timestamp
_aircraft_last_updated_lock = Lock()

# Stale aircraft threshold (seconds since last update)
STALE_AIRCRAFT_THRESHOLD = 60

# SSE read timeout (seconds). Ultrafeeder pushes updates continuously
# (typically sub-second), so if no bytes arrive for this long the connection
# has stalled (e.g., half-open TCP) and we raise to trigger a reconnect.
SSE_READ_TIMEOUT = 60

# ============================================================================
# Differential Update State Tracking (P2 optimization)
# ============================================================================

# Previous aircraft state for computing deltas (stores full aircraft data by hex)
_previous_aircraft_state: dict[str, dict] = {}
_previous_aircraft_state_lock = Lock()

# Fields that trigger updates when changed - these are the most important
# fields that clients need to track for map display and status.
# "ghost" is included so a track flipping to/from ghost (non-ICAO duplicate)
# propagates over the existing delta channel with no extra wire plumbing.
TRACKED_FIELDS = {"lat", "lon", "alt", "alt_baro", "gs", "track", "vr", "squawk", "flight", "ghost"}

# Max aircraft per broadcast frame. A dense feed's full list (raw readsb dicts,
# ~0.5-1 KB each) blows past the ~1 MB Socket.IO frame budget, which drops the
# client socket. Full updates and delta "added" lists are split into frames of
# this many aircraft; the client merges them additively, so the event shapes
# are unchanged. "updated" entries only carry changed fields, so they are far
# smaller and use a larger chunk.
BROADCAST_CHUNK_AIRCRAFT = 250
BROADCAST_CHUNK_UPDATES = 1000

# Recycle the stream greenlet's DB connection this often (seconds). The stream
# task never returns, so Celery's per-task close_old_connections never runs for
# it; without this a DB/PgBouncer restart leaves safety + alert evaluation
# failing with "connection is closed" until the worker is restarted.
DB_CONNECTION_RECYCLE_INTERVAL = 30
_last_db_recycle = 0.0

# A connection that stayed up this long (seconds) counts as healthy, so the
# reconnect error counters start over on its next failure.
STREAM_HEALTHY_SECONDS = 60

# Cache keys
CACHE_KEY_AIRCRAFT = "current_aircraft"
CACHE_KEY_TIMESTAMP = "aircraft_timestamp"
CACHE_KEY_ONLINE = "adsb_online"
CACHE_KEY_STREAM_ACTIVE = "aircraft_stream_active"
CACHE_KEY_LAST_BROADCAST = "last_aircraft_broadcast"

# ============================================================================
# Ghost (non-ICAO duplicate) detection state
# ============================================================================
#
# Non-ICAO addresses (TIS-B / ADS-R rebroadcast or anonymized targets) arrive
# with a leading "~" and frequently duplicate a real ICAO track for the same
# physical aircraft. detect_ghost_aircraft() correlates them once per cycle
# where the full aircraft list is assembled; the hot broadcast path only does
# an O(1) membership stamp. Recomputed + swapped from scratch each cycle so a
# ghost automatically un-ghosts when its ICAO parent disappears.
_ghost_hexes: set[str] = set()  # {ghost_hex}
_ghost_of: dict[str, str] = {}  # {ghost_hex: matched_icao_hex}
_ghost_lock = Lock()

# Spatial/kinematic gates for the callsign-less fallback tier. All must pass;
# the conjunction makes merging two distinct aircraft (which differ in
# track/altitude even when laterally close) extremely unlikely, while
# rebroadcast jitter of one target stays well inside them.
GHOST_MATCH_NM = 0.15  # horizontal separation (~900 ft), tighter than safety floor
GHOST_MATCH_ALT_FT = 125  # one Mode-C step (100 ft) + slack
GHOST_MATCH_TRACK_DEG = 20  # ground-track circular difference
GHOST_MATCH_GS_KT = 30  # ground-speed difference


# ============================================================================
# Task Status Functions (P2: Task Dependencies with Celery Primitives)
# ============================================================================


def get_stream_task_status() -> dict[str, Any]:
    """
    Check if stream_aircraft task is running using Celery inspect.

    Uses Celery's built-in inspection mechanism for more reliable detection
    of whether the streaming task is currently running. Falls back to cache
    check if inspect fails (e.g., broker unavailable).

    Returns:
        dict with:
            - running: bool - whether the stream task is active
            - worker: str - worker hostname if running (empty string otherwise)
            - task_id: str - task ID if running (empty string otherwise)
            - source: str - 'inspect' or 'cache' indicating how status was determined
    """
    from skyspy.celery import app

    try:
        inspect = app.control.inspect()
        active = inspect.active()

        if active is None:
            # No worker replied (inspect timeout, broker hiccup, workers busy).
            # This means status is UNKNOWN, not "not running" - fall through to
            # the cache heartbeat check rather than risking a duplicate stream.
            logger.warning("Celery inspect returned no worker replies, falling back to cache check")
        else:
            for worker, tasks in active.items():
                for task in tasks:
                    task_name = task.get("name", "")
                    # Check for both full module path and short name
                    if "stream_aircraft" in task_name:
                        return {
                            "running": True,
                            "worker": worker,
                            "task_id": task.get("id", ""),
                            "source": "inspect",
                        }

            # Workers replied and no stream task found in active tasks
            return {
                "running": False,
                "worker": "",
                "task_id": "",
                "source": "inspect",
            }

    except Exception as e:  # broad: Celery inspect/broker failure modes are unknowable; must fall back to cache
        # Fall back to cache check if Celery inspect fails
        # This can happen if the broker is temporarily unavailable
        logger.warning(f"Failed to inspect tasks via Celery, falling back to cache check: {e}")

    # Cache fallback: the stream task heartbeats CACHE_KEY_STREAM_ACTIVE
    # every 10s (30s TTL), so this flag is a reliable liveness signal.
    is_active = cache.get(CACHE_KEY_STREAM_ACTIVE, False)
    return {
        "running": bool(is_active),
        "worker": "",
        "task_id": "",
        "source": "cache",
    }


# ============================================================================
# Differential WebSocket Update Functions (P2 optimization)
# ============================================================================


def _compute_field_changes(prev: dict, curr: dict) -> dict:
    """
    Compute which tracked fields changed between prev and curr aircraft data.

    Only compares fields in TRACKED_FIELDS to minimize overhead.

    Args:
        prev: Previous aircraft state
        curr: Current aircraft state

    Returns:
        dict containing only the fields that changed (empty if no changes)
    """
    changes = {}

    for field in TRACKED_FIELDS:
        prev_val = prev.get(field)
        curr_val = curr.get(field)

        if prev_val != curr_val:
            changes[field] = curr_val

    return changes


# ============================================================================
# Ghost (non-ICAO duplicate) detection
# ============================================================================


def _track_delta_deg(a: float, b: float) -> float:
    """Smallest circular difference between two ground tracks, in degrees."""
    d = abs(a - b) % 360.0
    return d if d <= 180.0 else 360.0 - d


def _num(v) -> float | None:
    """Coerce a kinematic field to float, or None. `alt` can be the string
    "ground" (on-ground Mode-C) — treat any non-numeric as absent."""
    if isinstance(v, (int, float)):
        return float(v)
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def detect_ghost_aircraft(aircraft_list: list[dict]) -> dict[str, str]:
    """
    Identify ~-prefixed (non-ICAO: TIS-B / ADS-R / anonymized) tracks that
    duplicate a real ICAO-addressed track for the same physical aircraft.

    Matching, strongest first (first confident match wins):
      1. Callsign: ghost and an ICAO track share a non-empty callsign
         (case-insensitive). No position required - the strongest signal.
      2. Spatial/kinematic fallback (only when callsign can't match): the ghost
         has a position and an ICAO track passes ALL of GHOST_MATCH_* gates;
         the nearest such track wins (tie-break: smallest altitude delta).

    Emergency targets are never treated as ghosts - they must never be hidden.

    Pure / side-effect-free: returns {ghost_hex: matched_icao_hex}. The caller
    swaps the result into module state and stamps aircraft dicts.
    """
    from skyspy.services.safety import calculate_distance_nm

    icao_by_callsign: dict[str, dict] = {}
    icao_with_pos: list[dict] = []
    ghosts: list[dict] = []

    for ac in aircraft_list:
        hexv = ac.get("hex")
        if not hexv:
            continue
        if hexv.startswith("~"):
            # An emergency ghost must never be hidden - exclude it as a candidate.
            if not ac.get("emergency"):
                ghosts.append(ac)
            continue
        callsign = ac.get("flight")
        if callsign:
            # Last writer wins on duplicate callsigns; acceptable (rare, and
            # any ICAO parent is a valid dedup target).
            icao_by_callsign[callsign.strip().upper()] = ac
        if ac.get("lat") is not None and ac.get("lon") is not None:
            icao_with_pos.append(ac)

    result: dict[str, str] = {}
    for ghost in ghosts:
        # Tier 1: callsign match.
        callsign = ghost.get("flight")
        if callsign:
            parent = icao_by_callsign.get(callsign.strip().upper())
            if parent is not None:
                result[ghost["hex"]] = parent["hex"]
                continue

        # Tier 2: spatial/kinematic fallback (needs a ghost position).
        glat, glon = ghost.get("lat"), ghost.get("lon")
        if glat is None or glon is None:
            continue
        g_alt, g_trk, g_gs = _num(ghost.get("alt")), _num(ghost.get("track")), _num(ghost.get("gs"))
        best = None  # (distance_nm, alt_delta, icao_hex)
        for cand in icao_with_pos:
            dist = calculate_distance_nm(glat, glon, cand["lat"], cand["lon"])
            if dist > GHOST_MATCH_NM:
                continue
            c_alt = _num(cand.get("alt"))
            alt_delta = abs(g_alt - c_alt) if (g_alt is not None and c_alt is not None) else 0
            if g_alt is not None and c_alt is not None and alt_delta > GHOST_MATCH_ALT_FT:
                continue
            c_trk = _num(cand.get("track"))
            if g_trk is not None and c_trk is not None and _track_delta_deg(g_trk, c_trk) > GHOST_MATCH_TRACK_DEG:
                continue
            c_gs = _num(cand.get("gs"))
            if g_gs is not None and c_gs is not None and abs(g_gs - c_gs) > GHOST_MATCH_GS_KT:
                continue
            key = (dist, alt_delta)
            if best is None or key < best[0]:
                best = (key, cand["hex"])
        if best is not None:
            result[ghost["hex"]] = best[1]

    return result


def annotate_ghosts(aircraft_list: list[dict]) -> None:
    """
    Run ghost detection over the full aircraft list, swap the result into module
    state (used by the hot broadcast path), and stamp `ghost`/`ghost_of` onto the
    passed dicts so cache snapshots carry the flag. Broad-guarded: a detection
    failure must never break the stream/poll loop.
    """
    global _ghost_hexes, _ghost_of
    try:
        mapping = detect_ghost_aircraft(aircraft_list)
    except Exception as e:  # broad: dedup is best-effort; never break the aircraft loop
        logger.warning(f"Ghost detection failed: {e}")
        return

    # Reassign wholesale (atomic ref swap) so a reader that grabbed the old
    # objects under lock keeps iterating a stable snapshot.
    with _ghost_lock:
        _ghost_hexes = set(mapping.keys())
        _ghost_of = dict(mapping)

    for ac in aircraft_list:
        hexv = ac.get("hex")
        is_ghost = hexv in mapping
        ac["ghost"] = is_ghost
        if is_ghost:
            ac["ghost_of"] = mapping[hexv]


def compute_aircraft_delta(current: list[dict]) -> dict:
    """
    Compute delta between current and previous aircraft state.

    This function compares the current aircraft list against the previously
    stored state and returns only the changes. This significantly reduces
    bandwidth for WebSocket updates when most aircraft haven't changed.

    Thread-safe: Uses _previous_aircraft_state_lock for all state access.

    Args:
        current: List of current aircraft dicts

    Returns:
        dict with:
            - added: list of new aircraft (full data)
            - updated: list of changed aircraft (hex + only changed fields)
            - removed: list of hex codes no longer present
            - full_update: bool - True if more than 50% changed (triggers full state send)
    """
    global _previous_aircraft_state

    with _previous_aircraft_state_lock:
        # Build lookup for current aircraft
        current_by_hex = {ac["hex"]: ac for ac in current if ac.get("hex")}
        current_hexes = set(current_by_hex.keys())
        previous_hexes = set(_previous_aircraft_state.keys())

        added = []
        updated = []
        removed = list(previous_hexes - current_hexes)

        # Check for new and updated aircraft
        for hex_code, ac in current_by_hex.items():
            if hex_code not in _previous_aircraft_state:
                # New aircraft - include full data
                added.append(ac)
            else:
                # Existing aircraft - check for field changes
                prev = _previous_aircraft_state[hex_code]
                changes = _compute_field_changes(prev, ac)
                if changes:
                    # Include hex code with the changed fields
                    updated.append({"hex": hex_code, **changes})

        # If too many changes (>50%), send full update instead of delta
        # This is more efficient when there's high churn
        total_changes = len(added) + len(updated) + len(removed)
        total_current = len(current)

        # Store a COPY of the tracked fields, not the live dicts: annotate_ghosts()
        # mutates the live dicts in place, so holding the same object on both
        # sides of the next comparison would hide a ghost-flag flip forever.
        snapshot = {
            hex_code: {field: ac.get(field) for field in TRACKED_FIELDS} for hex_code, ac in current_by_hex.items()
        }

        if total_current > 0 and total_changes > total_current * 0.5:
            # Update previous state before returning
            _previous_aircraft_state = snapshot
            return {
                "full_update": True,
                "aircraft": current,
                "added": [],
                "updated": [],
                "removed": [],
            }

        # Update previous state with current data
        _previous_aircraft_state = snapshot

        return {
            "full_update": False,
            "aircraft": [],
            "added": added,
            "updated": updated,
            "removed": removed,
        }


def broadcast_aircraft_delta(delta: dict, timestamp: str):
    """
    Broadcast aircraft delta update to WebSocket clients.

    Sends either a full update or a delta update depending on the
    `full_update` flag in the delta dict.

    Full update format:
        {"type": "full", "aircraft": [...], "count": N, "timestamp": "..."}

    Delta update format:
        {"type": "delta", "added": [...], "updated": [...], "removed": [...], "timestamp": "..."}

    Args:
        delta: Dict from compute_aircraft_delta()
        timestamp: ISO timestamp string
    """
    if delta.get("full_update"):
        # Send full state when too many changes occurred. Split into frames so a
        # dense feed never exceeds the socket frame budget; the client merges
        # "full" frames additively and `count` stays the total.
        aircraft = delta["aircraft"]
        for chunk in _chunked(aircraft, BROADCAST_CHUNK_AIRCRAFT):
            sync_emit(
                "aircraft:update",
                {
                    "type": "full",
                    "aircraft": chunk,
                    "count": len(aircraft),
                    "timestamp": timestamp,
                    "stream": True,
                },
                room="topic_aircraft",
            )
    else:
        # Send delta update with only changed data. Removals ride on the first
        # frame; oversized added/updated lists continue in follow-up frames.
        added_chunks = _chunked(delta.get("added", []), BROADCAST_CHUNK_AIRCRAFT)
        updated_chunks = _chunked(delta.get("updated", []), BROADCAST_CHUNK_UPDATES)
        removed = delta.get("removed", [])
        for i in range(max(len(added_chunks), len(updated_chunks))):
            sync_emit(
                "aircraft:update",
                {
                    "type": "delta",
                    "added": added_chunks[i] if i < len(added_chunks) else [],
                    "updated": updated_chunks[i] if i < len(updated_chunks) else [],
                    "removed": removed if i == 0 else [],
                    "timestamp": timestamp,
                    "stream": True,
                },
                room="topic_aircraft",
            )


def _chunked(items: list, size: int) -> list[list]:
    """Split a list into frames of at most `size`; always at least one frame
    (possibly empty) so an empty update still emits exactly one message."""
    if len(items) <= size:
        return [items]
    return [items[i : i + size] for i in range(0, len(items), size)]


def clear_delta_state():
    """
    Clear the differential update state.

    Call this when the stream is restarted or needs to reset state.
    """
    global _previous_aircraft_state

    with _previous_aircraft_state_lock:
        _previous_aircraft_state.clear()


# ============================================================================
# Hot Path Functions (optimized for latency)
# ============================================================================


def _first_not_none(*values):
    """First argument that is not None (0 / 0.0 / "ground" are real values)."""
    for value in values:
        if value is not None:
            return value
    return None


def normalize_aircraft_fast(ac: dict, feeder_lat: float, feeder_lon: float) -> dict:
    """
    Fast aircraft normalization with minimal overhead.

    Pre-computed feeder coordinates passed in to avoid settings lookup.
    """
    lat = ac.get("lat")
    lon = ac.get("lon")

    # Distance calculation (inline for speed)
    if lat is not None and lon is not None:
        import math

        lat1_rad = math.radians(feeder_lat)
        lat2_rad = math.radians(lat)
        dlat = math.radians(lat - feeder_lat)
        dlon = math.radians(lon - feeder_lon)
        a = math.sin(dlat / 2) ** 2 + math.cos(lat1_rad) * math.cos(lat2_rad) * math.sin(dlon / 2) ** 2
        c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
        ac["distance_nm"] = round(3440.065 * c, 1)

    # Normalize fields (minimal operations)
    hex_val = ac.get("hex", "")
    ac["hex"] = hex_val.upper() if hex_val else ""

    flight = ac.get("flight")
    ac["flight"] = flight.strip() if flight else None

    # `is None` selection, not `or`: 0 is a real value (level flight has
    # baro_rate 0; a sea-level field has alt_baro 0) and must not be replaced by
    # the noisier geometric figure.
    ac["alt"] = _first_not_none(ac.get("alt_baro"), ac.get("alt_geom"))
    ac["vr"] = _first_not_none(ac.get("baro_rate"), ac.get("geom_rate"))
    ac["military"] = ((ac.get("dbFlags") or 0) & 1) == 1
    ac["emergency"] = ac.get("squawk") in ("7500", "7600", "7700")

    return ac


def broadcast_positions_fast(batch: list[dict], removed: list[str], timestamp: str):
    """
    Fast position-only broadcast for map updates.

    Minimal payload for lowest latency.

    Args:
        batch: List of aircraft with position data
        removed: List of ICAO hex codes that should be removed from map
        timestamp: ISO timestamp string
    """
    positions = [
        {
            "hex": ac.get("hex"),
            "lat": ac.get("lat"),
            "lon": ac.get("lon"),
            "alt": ac.get("alt"),
            "track": ac.get("track"),
            "gs": ac.get("gs"),
            "vr": ac.get("vr"),
        }
        for ac in batch
        if ac.get("lat") is not None and ac.get("lon") is not None
    ]

    if positions or removed:
        sync_emit(
            "positions:update",
            {"positions": positions, "removed": removed, "count": len(positions), "timestamp": timestamp},
            room="topic_aircraft",
        )


def broadcast_aircraft_update(batch: list[dict], timestamp: str):
    """
    Broadcast full aircraft update for clients needing complete data.
    """
    sync_emit(
        "aircraft:update",
        {"aircraft": batch, "count": len(batch), "timestamp": timestamp, "stream": True},
        room="topic_aircraft",
    )


def broadcast_new_aircraft(new_aircraft: list[dict], timestamp: str):
    """
    Broadcast new aircraft events.
    """
    if new_aircraft:
        sync_emit(
            "aircraft:new",
            {"aircraft": new_aircraft, "count": len(new_aircraft), "timestamp": timestamp},
            room="topic_aircraft",
        )


def broadcast_removed_aircraft(removed_icaos: list[str], timestamp: str):
    """
    Broadcast aircraft removal events.

    Args:
        removed_icaos: List of ICAO hex codes that are no longer tracked
        timestamp: ISO timestamp string
    """
    if removed_icaos:
        sync_emit(
            "aircraft:remove",
            {"icaos": removed_icaos, "count": len(removed_icaos), "timestamp": timestamp},
            room="topic_aircraft",
        )


def broadcast_heartbeat(aircraft_count: int, timestamp: str):
    """
    Broadcast periodic heartbeat with aircraft count.

    This provides frontend with regular updates even when no aircraft changes occur.

    Args:
        aircraft_count: Current number of tracked aircraft
        timestamp: ISO timestamp string
    """
    sync_emit(
        "aircraft:heartbeat",
        {
            "count": aircraft_count,
            "aircraft_count": aircraft_count,  # Alias for frontend compatibility
            "timestamp": timestamp,
        },
        room="topic_aircraft",
    )


def update_state_and_broadcast(batch: list[dict], full_snapshot: bool = True):
    """
    Hot path: Update in-memory state and broadcast to clients.

    This is the critical path - no database operations here.
    Thread-safe: Uses locks for all shared state access.

    full_snapshot: True when `batch` is the complete current aircraft set (the
    polling path). False when it is only a partial slice (the SSE path splits a
    frame into <=50-aircraft batches). Removed-aircraft detection diffs the batch
    against the previous set, which is only valid for a full snapshot — treating a
    partial batch as a snapshot marks every aircraft NOT in that slice as
    "removed" and prunes it, churning _aircraft_state toward empty (the cause of
    the "0 active aircraft" / frozen-map bug in SSE mode). For partial batches we
    skip removed-detection and let the 60s stale timer handle departures.
    """
    global _previous_icaos

    if not batch:
        return

    timestamp = timezone.now().isoformat().replace("+00:00", "Z")

    # Stamp ghost flags from the last detection pass (O(1) membership - the
    # expensive correlation runs 1/sec in sync_cache_state). Broadcast objects
    # are the source of truth for what clients receive, so tag them here rather
    # than relying on _aircraft_state dict identity (SSE batches are partial).
    with _ghost_lock:
        gh, go = _ghost_hexes, _ghost_of  # refs under lock; swapped wholesale each cycle
    for ac in batch:
        hexv = ac.get("hex")
        is_ghost = hexv in gh
        ac["ghost"] = is_ghost
        if is_ghost:
            ac["ghost_of"] = go.get(hexv)

    # Build batch lookup
    batch_by_icao = {ac["hex"]: ac for ac in batch if ac.get("hex")}
    current_icaos = set(batch_by_icao.keys())

    # Detect new and removed aircraft (thread-safe read of previous state).
    # Removed-detection is only valid for a full snapshot (see docstring).
    with _previous_icaos_lock:
        new_icaos = current_icaos - _previous_icaos
        removed_icaos = list(_previous_icaos - current_icaos) if full_snapshot else []

    # Update in-memory aircraft state and detect stale aircraft
    stale_icaos = []
    now = time.time()
    with _aircraft_state_lock:
        _aircraft_state.update(batch_by_icao)

        # Prune stale aircraft: only those we've STOPPED receiving. The source
        # "seen" field is seconds since the aircraft itself last transmitted —
        # NOT since we last received its record — so an aircraft can legitimately
        # sit in the feed with seen>60. Pruning those while they're still in the
        # current batch made them get added, removed, and re-broadcast as removed
        # every cycle (the map churned / "wasn't updating"). Aircraft in the
        # current batch are fresh by definition and must never be pruned here.
        stale_icaos = [
            icao
            for icao, ac in _aircraft_state.items()
            # `or 0`: a source may send "seen": null, and None > 60 raises.
            if icao not in current_icaos and (_num(ac.get("seen")) or 0) > 60
        ]

        # Remove both stale and removed aircraft from state
        # Bug fix: removed_icaos were being broadcast but not actually removed from state
        for icao in set(stale_icaos + removed_icaos):
            _aircraft_state.pop(icao, None)

    # Track last update time for each aircraft in this batch (for periodic cleanup)
    with _aircraft_last_updated_lock:
        for icao in current_icaos:
            _aircraft_last_updated[icao] = now
        # Clean up timestamp tracking for removed aircraft
        for icao in set(stale_icaos + removed_icaos):
            _aircraft_last_updated.pop(icao, None)

    # Combine removed aircraft: those not in current batch + stale ones
    all_removed = list(set(removed_icaos + stale_icaos))

    # Queue new aircraft for background lookup (non-blocking, thread-safe)
    if new_icaos:
        with _seen_aircraft_lock:
            truly_new = [icao for icao in new_icaos if icao not in _seen_aircraft]
            _seen_aircraft.update(truly_new)
            # Limit seen set size (atomic clear and update within lock)
            if len(_seen_aircraft) > 10000:
                # Keep the truly_new ones we just added
                _seen_aircraft.clear()
                _seen_aircraft.update(truly_new)

        # Thread-safe queue access
        with _new_aircraft_queue_lock:
            _new_aircraft_queue.extend(truly_new)

    # Queue route lookups whenever a callsign first appears or changes for a hex.
    # Cheap dedup against _route_callsign_seen keeps this to ~one fetch per flight.
    route_pairs = []
    with _route_callsign_seen_lock:
        for ac in batch:
            hx = ac.get("hex")
            cs = (ac.get("flight") or "").strip().upper()
            if not hx or not cs:
                continue
            if _route_callsign_seen.get(hx) != cs:
                _route_callsign_seen[hx] = cs
                route_pairs.append((hx, cs))
        if len(_route_callsign_seen) > 10000:
            _route_callsign_seen.clear()
    if route_pairs:
        with _route_lookup_lock:
            _route_lookup_queue.extend(route_pairs)

    # Broadcast to clients (this is the latency-critical part)
    try:
        # Filter out removed aircraft from batch before broadcasting
        # This prevents race condition where aircraft:update re-adds removed aircraft
        removed_set = set(all_removed)
        filtered_batch = [ac for ac in batch if ac.get("hex") not in removed_set]

        # 1. Removed aircraft events FIRST (ensures cleanup before updates)
        if all_removed:
            logger.info(f"Broadcasting removal of {len(all_removed)} aircraft: {all_removed[:5]}...")
            broadcast_removed_aircraft(all_removed, timestamp)

        # 2. Position updates with removed list (lightest payload, lowest latency)
        broadcast_positions_fast(filtered_batch, all_removed, timestamp)

        # 3. Differential (aircraft:delta) updates are computed once per second in
        # sync_cache_state against the FULL aircraft list — not here. Computing a
        # delta against a partial SSE slice made compute_aircraft_delta flag every
        # aircraft not in the slice as "removed" (false removals churned the client
        # map). Position movement still streams at full rate via broadcast_positions_fast.

        # 4. New aircraft events (still broadcast separately for clients
        # that need to know about new aircraft immediately)
        if new_icaos:
            new_aircraft = [batch_by_icao[icao] for icao in new_icaos if icao in batch_by_icao]
            broadcast_new_aircraft(new_aircraft, timestamp)

    except Exception as e:  # broad: hot-path broadcast (sync_emit) must never crash the stream loop
        logger.warning(f"Broadcast error: {e}")

    # Update previous state for change detection (thread-safe). A full snapshot
    # replaces the set; a partial (SSE) batch unions into it so aircraft carried
    # across batches aren't seen as "removed" on the next full snapshot.
    with _previous_icaos_lock:
        # Partial batch: union, then drop the aircraft pruned above as stale.
        # They were broadcast as removed, so they must count as NEW when they
        # reappear; they are also gone from _aircraft_last_updated, so
        # cleanup_stale_aircraft can never evict them later - leaving them here
        # leaks the set.
        partial_icaos = (_previous_icaos | current_icaos) - set(stale_icaos)
        _previous_icaos = current_icaos if full_snapshot else partial_icaos

    # Buffer for database write (non-blocking append). Count overflow discards
    # (deque drops the oldest silently at maxlen) so the flush task can warn.
    global _db_buffer_dropped
    with _db_buffer_lock:
        cap = _db_write_buffer.maxlen
        for ac in batch:
            if ac.get("lat") is not None and ac.get("lon") is not None:
                if len(_db_write_buffer) >= cap:
                    _db_buffer_dropped += 1
                # No .copy() needed: this cycle's dicts are replaced (not mutated
                # in place) by subsequent cycles, and the only post-buffer mutator
                # (annotate_ghosts) writes only ghost/ghost_of, which the flush
                # never reads. Avoids ~250-500 dict copies/sec on the hot path.
                _db_write_buffer.append(ac)


def _bump_messages_total():
    global _messages_total
    _messages_total += 1


def get_db_buffer_stats() -> tuple[int, int]:
    """Return (current_depth, capacity) of the cold-path DB write buffer.

    Exposed for queue-depth monitoring so the buffer filling toward maxlen
    (silent oldest-drop) is visible before positions are actually lost.
    """
    with _db_buffer_lock:
        return len(_db_write_buffer), (_db_write_buffer.maxlen or 0)


def sync_cache_state():
    """
    Sync in-memory state to Django cache and broadcast heartbeat.

    Called periodically (once per second), not on every update, to reduce
    cache overhead. Also runs safety monitoring and alert rule evaluation
    here since this is the one place in the stream path where the full
    aircraft list is assembled each cycle (proximity detection needs the
    full list, not per-batch deltas).
    """
    with _aircraft_state_lock:
        aircraft_list = list(_aircraft_state.values())

    timestamp = timezone.now().isoformat().replace("+00:00", "Z")

    # Correlate non-ICAO (~) duplicates against real ICAO tracks. Updates the
    # shared _ghost_hexes state (stamped O(1) in the hot path) and tags these
    # dicts so the cached snapshot carries the flag. This is the one place the
    # full list is assembled - same rationale as safety monitoring below.
    annotate_ghosts(aircraft_list)

    # Differential (aircraft:delta) update against the FULL aircraft set. Moved
    # here (1/sec) from the per-batch hot path, where computing a delta against a
    # partial SSE slice falsely flagged ~everything not in the slice as removed.
    try:
        delta = compute_aircraft_delta(aircraft_list)
        broadcast_aircraft_delta(delta, timestamp)
    except Exception as e:  # broad: delta broadcast (sync_emit) must never crash the stream loop
        logger.warning(f"Failed to broadcast aircraft delta: {e}")

    cache.set_many(
        {
            CACHE_KEY_AIRCRAFT: aircraft_list,
            CACHE_KEY_TIMESTAMP: time.time(),
            CACHE_KEY_ONLINE: True,
            CACHE_KEY_LAST_BROADCAST: timestamp,
            "aircraft_messages": _messages_total,
        },
        timeout=30,
    )

    # Run safety monitoring and alert rule evaluation against live data.
    # Lazy import to avoid circular deps; internally guarded so a
    # safety/alert failure can never kill the stream loop.
    from skyspy.tasks.aircraft import run_safety_and_alert_checks

    _recycle_db_connections()
    run_safety_and_alert_checks(aircraft_list)

    # Broadcast heartbeat with current aircraft count
    try:
        broadcast_heartbeat(len(aircraft_list), timestamp)
    except Exception as e:  # broad: heartbeat broadcast (sync_emit) must never crash the stream loop
        logger.warning(f"Failed to broadcast heartbeat: {e}")


def _recycle_db_connections(force: bool = False):
    """Drop dead/expired DB connections held by the long-running stream task.

    Throttled to once per DB_CONNECTION_RECYCLE_INTERVAL, and it issues no query
    itself (Django health-checks lazily on next use), so the 1 Hz sync stays
    cheap. Connections inside an atomic block are left alone - closing one
    mid-transaction would poison it.
    """
    global _last_db_recycle
    now = time.monotonic()
    if not force and (now - _last_db_recycle) < DB_CONNECTION_RECYCLE_INTERVAL:
        return
    _last_db_recycle = now

    from django.db import DatabaseError, connections

    for conn in connections.all(initialized_only=True):
        if conn.in_atomic_block:
            continue
        try:
            conn.close_if_unusable_or_obsolete()
        except DatabaseError as e:
            logger.debug(f"DB connection recycle failed: {e}")


# ============================================================================
# Cold Path Functions (async database operations)
# ============================================================================


def _safe_altitude(value):
    """Convert altitude value to number, handling 'ground' string."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    if isinstance(value, str):
        if value.lower() == "ground":
            return 0
        try:
            return float(value)
        except (ValueError, TypeError):
            return None
    return None


def _upsert_live_positions(to_write: list):
    """Upsert current live positions (one row per hex) + prune stale rows.

    Feeds the map's server-side clustering (LiveAircraftPosition). Deduped by hex
    (last write wins) so an in-batch duplicate can't collide on the unique key.
    Wrapped in its own savepoint + broad guard so a geom/DB failure here never
    poisons the sighting insert or the flush task.
    """
    from django.db import DatabaseError, transaction

    from skyspy.models import LiveAircraftPosition
    from skyspy.models.aviation import point_from_latlon

    live_by_hex = {}
    for ac in to_write:
        hexid = (ac.get("hex") or "").upper()[:10]
        if not hexid or _num(ac.get("lat")) is None or _num(ac.get("lon")) is None:
            continue
        live_by_hex[hexid] = ac

    try:
        if live_by_hex:
            rows = [
                LiveAircraftPosition(
                    icao_hex=hexid,
                    callsign=_clip(ac.get("flight"), 10),
                    geom=point_from_latlon(ac.get("lat"), ac.get("lon")),
                    # "ground" -> 0 is a real altitude; only fall back to the
                    # geometric figure when there is no barometric one at all.
                    altitude=_int_or_none(
                        _first_not_none(_safe_altitude(ac.get("alt_baro")), _safe_altitude(ac.get("alt_geom")))
                    ),
                    track=_num(ac.get("track")),
                    ground_speed=_num(ac.get("gs")),
                    military=bool(ac.get("military", False)),
                    emergency=bool(ac.get("emergency", False)),
                )
                for hexid, ac in live_by_hex.items()
            ]
            with transaction.atomic():
                LiveAircraftPosition.objects.bulk_create(
                    rows,
                    update_conflicts=True,
                    unique_fields=["icao_hex"],
                    update_fields=[
                        "callsign",
                        "geom",
                        "altitude",
                        "track",
                        "ground_speed",
                        "military",
                        "emergency",
                        "updated_at",
                    ],
                )

    except DatabaseError:
        logger.debug("Live position upsert skipped (DB error)", exc_info=True)

    _prune_live_positions()


def _prune_live_positions():
    """Delete live-position rows older than LIVE_POSITION_TTL.

    Separate from the upsert so it also runs when there is nothing to write -
    i.e. exactly when the feed has stopped and every row is going stale.
    """
    from datetime import timedelta

    from django.db import DatabaseError, transaction

    from skyspy.models import LiveAircraftPosition

    ttl = getattr(settings, "LIVE_POSITION_TTL", 90)
    cutoff = timezone.now() - timedelta(seconds=ttl)
    try:
        with transaction.atomic():
            LiveAircraftPosition.objects.filter(updated_at__lt=cutoff).delete()
    except DatabaseError:
        logger.debug("Live position prune skipped (DB error)", exc_info=True)


def _clip(value, max_len: int):
    """Stringify + truncate a value for a bounded CharField (None stays None)."""
    if value is None:
        return None
    return str(value)[:max_len]


def _int_or_none(value):
    """Coerce to int for an IntegerField, or None when not numeric."""
    number = _num(value)
    return int(number) if number is not None else None


@shared_task(bind=True, max_retries=1, ignore_result=True)
def flush_stream_to_database(self):
    """
    Cold path: Flush buffered aircraft data to database.

    This runs on a separate schedule, not blocking the streaming hot path.
    """
    from django.db import IntegrityError, transaction

    from skyspy.models import AircraftSighting

    global _db_buffer_dropped

    # Grab all buffered data
    with _db_buffer_lock:
        # Take a snapshot and clear buffer
        to_write = list(_db_write_buffer)
        _db_write_buffer.clear()
        dropped = _db_buffer_dropped
        _db_buffer_dropped = 0

    if dropped:
        logger.warning(
            "Dropped %d buffered aircraft positions on overflow (DB write buffer hit maxlen — "
            "flush lagging or feed burst); consider raising the deque maxlen or flush cadence",
            dropped,
        )

    if not to_write:
        # Nothing buffered - the feed is idle or down. Still prune, otherwise the
        # last known positions would sit in live_aircraft_positions forever.
        _prune_live_positions()
        return

    # Batch insert to database
    try:
        with transaction.atomic():
            sightings = []
            for ac in to_write:
                # Coerce/clip every feed-supplied value to its column: one
                # over-long or non-numeric field would otherwise fail the whole
                # bulk insert, and the requeue below would retry that same
                # poison row on every flush.
                lat, lon = _num(ac.get("lat")), _num(ac.get("lon"))
                if lat is None or lon is None:
                    continue
                sighting = AircraftSighting(
                    icao_hex=(_clip(ac.get("hex"), 10) or "").upper(),
                    callsign=_clip(ac.get("flight"), 10),
                    squawk=_clip(ac.get("squawk"), 4),
                    latitude=lat,
                    longitude=lon,
                    altitude_baro=_int_or_none(_safe_altitude(ac.get("alt_baro"))),
                    altitude_geom=_int_or_none(_safe_altitude(ac.get("alt_geom"))),
                    ground_speed=_num(ac.get("gs")),
                    track=_num(ac.get("track")),
                    vertical_rate=_int_or_none(_first_not_none(ac.get("baro_rate"), ac.get("geom_rate"))),
                    distance_nm=_num(ac.get("distance_nm")),
                    rssi=_num(ac.get("rssi")),
                    category=_clip(ac.get("category"), 4),
                    aircraft_type=_clip(ac.get("t"), 10),
                    is_military=ac.get("military", False),
                    is_emergency=ac.get("emergency", False),
                    source="stream",
                )
                sightings.append(sighting)

            if sightings:
                try:
                    # Nested atomic() creates a savepoint so a failed insert
                    # doesn't poison the outer transaction for the fallback
                    with transaction.atomic():
                        AircraftSighting.objects.bulk_create(sightings, batch_size=500)
                except IntegrityError:
                    # Fallback to ignore_conflicts on integrity errors (e.g., duplicate key)
                    AircraftSighting.objects.bulk_create(sightings, ignore_conflicts=True, batch_size=500)
                logger.debug(f"Flushed {len(sightings)} stream sightings to database")

            # Upsert current live positions (one row per hex) for map clustering.
            # Own savepoint so a geom/DB error here can't poison the sighting insert.
            _upsert_live_positions(to_write)

    except Exception as e:  # broad: flush must requeue the batch on ANY failure (no data loss)
        logger.error(f"Failed to flush stream data to database: {e}")
        # Re-queue the whole failed batch ahead of newly buffered rows so
        # nothing is silently dropped; the deque's maxlen=10000 is the sole
        # loss bound. extendleft(reversed(...)) preserves chronological order.
        with _db_buffer_lock:
            # extendleft on a full deque silently discards from the RIGHT (the
            # newest rows) - count those so the loss is reported, not hidden.
            overflow = len(_db_write_buffer) + len(to_write) - (_db_write_buffer.maxlen or 0)
            if overflow > 0:
                _db_buffer_dropped += overflow
            _db_write_buffer.extendleft(reversed(to_write))


@shared_task(bind=True, max_retries=1, ignore_result=True)
def process_new_aircraft_lookups(self):
    """
    Cold path: Process queued new aircraft for info lookups.

    Runs separately from streaming to avoid blocking.
    Thread-safe: Uses lock when accessing the queue.
    Uses batch task for better efficiency (reduces Celery overhead).
    """
    from skyspy.tasks.external_db import fetch_aircraft_info_batch

    # Grab queued aircraft (thread-safe) - batch of up to 50
    to_lookup = []
    with _new_aircraft_queue_lock:
        while _new_aircraft_queue and len(to_lookup) < 50:
            try:
                icao = _new_aircraft_queue.popleft()
                to_lookup.append(icao)
            except IndexError:
                break

    # Queue batch lookup (single task for all ICAOs). Apply the cross-path
    # in-flight gate (shared key with the polling path in tasks/aircraft.py) so
    # the two paths don't both look up the same hex on cold start.
    if to_lookup:
        gated = [icao for icao in to_lookup if cache.add(f"aircraft_lookup_inflight:{icao}", True, 30)]
        if gated:
            try:
                fetch_aircraft_info_batch.delay(gated)
                logger.debug(f"Queued batch of {len(gated)} aircraft for info lookup")
            except Exception as e:  # broad: Celery enqueue/broker failure modes are unknowable; lookups are best-effort
                logger.debug(f"Failed to queue batch lookup: {e}")

    # Drain queued (hex, callsign) route lookups — one task per changed flight.
    route_pairs = []
    with _route_lookup_lock:
        while _route_lookup_queue and len(route_pairs) < 50:
            try:
                route_pairs.append(_route_lookup_queue.popleft())
            except IndexError:
                break
    if route_pairs:
        from skyspy.tasks.external_db import fetch_route_for_icao

        for hx, cs in route_pairs:
            try:
                fetch_route_for_icao.delay(hx, cs)
            except Exception as e:  # broad: broker enqueue failure modes unknowable; route enrichment is best-effort
                logger.debug(f"Failed to queue route lookup for {hx}/{cs}: {e}")


@shared_task(bind=True, max_retries=0, ignore_result=True)
def cleanup_stale_aircraft(self):
    """
    Periodic cleanup: Remove aircraft that haven't been updated recently.

    This is a safety net that catches aircraft that slip through the normal
    batch-based removal logic. Runs every 30 seconds and removes aircraft
    that haven't been seen in STALE_AIRCRAFT_THRESHOLD seconds.

    Also broadcasts removal events to clients for any stale aircraft found.
    """
    now = time.time()
    stale_icaos = []

    # Find stale aircraft based on last update timestamp
    with _aircraft_last_updated_lock:
        stale_icaos = [
            icao
            for icao, last_updated in _aircraft_last_updated.items()
            if (now - last_updated) > STALE_AIRCRAFT_THRESHOLD
        ]

    if not stale_icaos:
        return

    # Remove stale aircraft from state
    with _aircraft_state_lock:
        for icao in stale_icaos:
            _aircraft_state.pop(icao, None)

    # Clean up timestamp tracking
    with _aircraft_last_updated_lock:
        for icao in stale_icaos:
            _aircraft_last_updated.pop(icao, None)

    # Also clean up from previous state tracking
    with _previous_icaos_lock:
        global _previous_icaos
        _previous_icaos = _previous_icaos - set(stale_icaos)

    # Broadcast removal to clients
    if stale_icaos:
        logger.info(f"Periodic cleanup: removing {len(stale_icaos)} stale aircraft: {stale_icaos[:5]}...")
        try:
            timestamp = timezone.now().isoformat().replace("+00:00", "Z")
            broadcast_removed_aircraft(stale_icaos, timestamp)
        except Exception as e:  # broad: cleanup broadcast (sync_emit) must never crash the periodic task
            logger.warning(f"Failed to broadcast stale aircraft removal: {e}")


# ============================================================================
# SSE Streaming Functions
# ============================================================================


def parse_sse_event(lines: list[str]) -> dict | None:
    """
    Parse an SSE event from accumulated lines.

    SSE format:
        event: aircraft
        data: {"aircraft": [...]}

    Returns the parsed JSON data or None if invalid.
    """
    data_lines = []

    for line in lines:
        if line.startswith("event:"):
            line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].strip())
        elif line.startswith("id:"):
            pass  # Ignore event ID for now
        elif line.startswith("retry:"):
            pass  # Ignore retry hints

    if data_lines:
        try:
            data_str = "\n".join(data_lines)
            return json.loads(data_str)
        except json.JSONDecodeError:
            return None
    return None


def stream_sse(url: str, feeder_lat: float, feeder_lon: float, batch_ms: int):
    """
    Stream aircraft data via SSE (Server-Sent Events).

    Connects to an SSE endpoint and processes aircraft updates.
    This is the preferred streaming method as it works through
    HTTP proxies and has built-in reconnection semantics.
    """
    batch_interval = batch_ms / 1000.0

    logger.info(f"Connecting to SSE stream: {url}")

    response = None
    try:
        # Use requests with stream=True for SSE
        response = requests.get(
            url,
            stream=True,
            headers={
                "Accept": "text/event-stream",
                "Cache-Control": "no-cache",
            },
            # 10s connect timeout; read timeout detects stalled/half-open
            # connections so iter_lines() can't block forever
            timeout=(10, SSE_READ_TIMEOUT),
        )
        response.raise_for_status()

        logger.info(f"SSE connection established: {url}")
        cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

        batch = []
        last_broadcast = time.time()
        last_cache_sync = time.time()
        last_heartbeat = time.time()
        last_stats_log = time.time()
        cache_sync_interval = 1.0
        stats_log_interval = 30.0

        messages_received = 0
        batches_sent = 0
        sse_lines = []

        # Iterate over SSE stream line by line
        for line in response.iter_lines(decode_unicode=True):
            if line is None:
                continue

            line = line.strip() if line else ""

            # Empty line marks end of SSE event
            if not line:
                if sse_lines:
                    event_data = parse_sse_event(sse_lines)
                    if event_data:
                        # Handle aircraft array in SSE data. Check for a bare
                        # top-level list FIRST (a list has no .get), and treat
                        # "aircraft": null as empty.
                        if isinstance(event_data, list):
                            aircraft_list = event_data
                        elif isinstance(event_data, dict):
                            aircraft_list = event_data.get("aircraft") or []
                        else:
                            aircraft_list = []
                        if not isinstance(aircraft_list, list):
                            aircraft_list = []

                        for ac in aircraft_list:
                            if isinstance(ac, dict) and ac.get("hex"):
                                normalized = normalize_aircraft_fast(ac, feeder_lat, feeder_lon)
                                batch.append(normalized)
                                messages_received += 1
                                _bump_messages_total()

                    sse_lines = []
            else:
                sse_lines.append(line)

            now = time.time()

            # Broadcast when batch interval reached or batch is large enough.
            # SSE frames are split into <=50-aircraft batches, so each is a
            # partial slice, not a full snapshot (full_snapshot=False).
            if (now - last_broadcast) >= batch_interval or len(batch) >= 50:
                if batch:
                    update_state_and_broadcast(batch, full_snapshot=False)
                    batches_sent += 1
                    batch = []
                last_broadcast = now

            # Periodic cache sync
            if now - last_cache_sync >= cache_sync_interval:
                sync_cache_state()
                last_cache_sync = now

            # Heartbeat for stream active flag
            if now - last_heartbeat >= 10:
                cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)
                last_heartbeat = now

            # Periodic stats logging
            if now - last_stats_log >= stats_log_interval:
                with _aircraft_state_lock:
                    active_aircraft = len(_aircraft_state)
                logger.info(
                    f"SSE stream stats: {messages_received} messages, {batches_sent} batches, "
                    f"{active_aircraft} active aircraft"
                )
                last_stats_log = now

        logger.info(f"SSE stream ended after {messages_received} messages, {batches_sent} batches")

    except requests.exceptions.Timeout:
        logger.warning(f"SSE connection timed out: {url}")
        raise
    except requests.exceptions.ConnectionError as e:
        logger.warning(f"SSE connection error: {e}")
        raise
    except Exception as e:  # broad: log-and-reraise so stream_aircraft's reconnect handler decides recovery
        logger.exception(f"SSE stream error: {e}")
        raise
    finally:
        # Release the pooled connection on every exit path; a streamed response
        # that is never closed leaks its socket on each reconnect.
        if response is not None:
            response.close()


def stream_tcp(host: str, port: int, feeder_lat: float, feeder_lon: float, batch_ms: int):
    """
    Stream aircraft data via raw TCP (NDJSON format).

    This is the legacy method that connects to readsb's --net-json-port.
    Used as fallback when SSE is not available.
    """
    batch_interval = batch_ms / 1000.0

    logger.info(f"Connecting to TCP stream: {host}:{port}")

    # Create TCP socket with optimizations
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
    sock.settimeout(30.0)
    sock.connect((host, port))

    logger.info(f"TCP connection established: {host}:{port}")
    cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

    sock_file = sock.makefile("r", encoding="utf-8", errors="replace", buffering=8192)

    batch = []
    last_broadcast = time.time()
    last_cache_sync = time.time()
    last_heartbeat = time.time()
    last_stats_log = time.time()
    cache_sync_interval = 1.0
    stats_log_interval = 30.0

    messages_received = 0
    batches_sent = 0

    try:
        for line in sock_file:
            line = line.strip()
            if not line:
                continue

            try:
                aircraft = json.loads(line)
                aircraft = normalize_aircraft_fast(aircraft, feeder_lat, feeder_lon)
                batch.append(aircraft)
                messages_received += 1
                _bump_messages_total()
            except json.JSONDecodeError:
                continue

            now = time.time()

            # Broadcast when batch interval reached or batch is large enough.
            # TCP streams aircraft one-per-line into <=50 batches — partial, not
            # a full snapshot (full_snapshot=False).
            if (now - last_broadcast) >= batch_interval or len(batch) >= 50:
                update_state_and_broadcast(batch, full_snapshot=False)
                batches_sent += 1
                batch = []
                last_broadcast = now

            # Periodic cache sync
            if now - last_cache_sync >= cache_sync_interval:
                sync_cache_state()
                last_cache_sync = now

            # Heartbeat
            if now - last_heartbeat >= 10:
                cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)
                last_heartbeat = now

            # Stats logging
            if now - last_stats_log >= stats_log_interval:
                with _aircraft_state_lock:
                    active_aircraft = len(_aircraft_state)
                logger.info(
                    f"TCP stream stats: {messages_received} messages, {batches_sent} batches, "
                    f"{active_aircraft} active aircraft"
                )
                last_stats_log = now

    finally:
        logger.info(f"TCP stream ended after {messages_received} messages, {batches_sent} batches")
        sock_file.close()
        sock.close()


# ============================================================================
# ADSBexchange API Streaming (Polling)
# ============================================================================


def stream_adsbx(feeder_lat: float, feeder_lon: float, poll_interval: float, radius_nm: int):
    """
    Stream aircraft data from ADSBexchange API via polling.

    ADSBexchange provides unfiltered global aircraft data including
    LADD (privacy) and military aircraft that other services block.

    Args:
        feeder_lat: Center latitude for area search
        feeder_lon: Center longitude for area search
        poll_interval: Seconds between API polls
        radius_nm: Search radius in nautical miles
    """
    from skyspy.services.adsbx_live import (
        _is_enabled,
        _make_request,
        _parse_aircraft,
    )

    if not _is_enabled():
        logger.error("ADSBexchange API not enabled or API key not configured")
        raise ValueError("ADSBexchange API not enabled")

    logger.info(
        f"Starting ADSBexchange stream (lat={feeder_lat}, lon={feeder_lon}, "
        f"radius={radius_nm}nm, interval={poll_interval}s)"
    )

    cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

    last_cache_sync = time.time()
    last_stats_log = time.time()
    cache_sync_interval = 1.0
    stats_log_interval = 30.0

    polls_completed = 0
    total_aircraft = 0

    while True:
        try:
            poll_start = time.time()

            # Fetch aircraft from ADSBexchange API
            endpoint = f"v2/lat/{feeder_lat}/lon/{feeder_lon}/dist/{radius_nm}/"
            result = _make_request(endpoint)

            if result:
                aircraft_list = result.get("ac", [])
                batch = []

                for ac in aircraft_list:
                    parsed = _parse_aircraft(ac)
                    if parsed and parsed.get("latitude") is not None:
                        # Convert ADSBX format to standard stream format
                        normalized = {
                            "hex": parsed.get("icao_hex", "").upper(),
                            "flight": parsed.get("callsign"),
                            "r": parsed.get("registration"),
                            "t": parsed.get("aircraft_type"),
                            "lat": parsed.get("latitude"),
                            "lon": parsed.get("longitude"),
                            "alt_baro": parsed.get("altitude_baro_ft"),
                            "alt_geom": parsed.get("altitude_geo_ft"),
                            "gs": parsed.get("ground_speed_kt"),
                            "track": parsed.get("track"),
                            "baro_rate": parsed.get("vertical_rate_fpm"),
                            "squawk": parsed.get("squawk"),
                            "emergency": parsed.get("emergency"),
                            "category": parsed.get("category"),
                            # _parse_aircraft always sets the key, so a missing
                            # upstream value arrives as None - not the default.
                            "seen": parsed.get("seen") or 0,
                            "rssi": parsed.get("rssi"),
                            "source": "adsbexchange",
                        }
                        # Normalize with distance calculation
                        normalized = normalize_aircraft_fast(normalized, feeder_lat, feeder_lon)
                        # Add ADSBX-specific flags
                        normalized["military"] = parsed.get("is_military", False)
                        normalized["is_ladd"] = parsed.get("is_ladd", False)
                        normalized["is_pia"] = parsed.get("is_pia", False)
                        batch.append(normalized)

                if batch:
                    update_state_and_broadcast(batch)
                    total_aircraft += len(batch)

                polls_completed += 1

            now = time.time()

            # Periodic cache sync
            if now - last_cache_sync >= cache_sync_interval:
                sync_cache_state()
                last_cache_sync = now

            # Heartbeat
            cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

            # Stats logging
            if now - last_stats_log >= stats_log_interval:
                with _aircraft_state_lock:
                    active_aircraft = len(_aircraft_state)
                logger.info(
                    f"ADSBX stream stats: {polls_completed} polls, {total_aircraft} aircraft processed, "
                    f"{active_aircraft} active aircraft"
                )
                last_stats_log = now

            # Sleep for remaining interval
            elapsed = time.time() - poll_start
            sleep_time = max(0.1, poll_interval - elapsed)
            time.sleep(sleep_time)

        except Exception as e:  # broad: log-and-reraise so stream_aircraft's reconnect handler decides recovery
            logger.error(f"ADSBexchange poll error: {e}")
            raise


# Keyless community sources. All return the readsb {"ac": [...]} schema, so a
# record from any of them maps straight through normalize_aircraft_fast. URL
# templates take {lat}/{lon}/{radius}.
_FREE_SOURCE_TEMPLATES = {
    "adsb.lol": "https://api.adsb.lol/v2/point/{lat}/{lon}/{radius}",
    "adsb.fi": "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{radius}",
    "airplanes.live": "https://api.airplanes.live/v2/point/{lat}/{lon}/{radius}",
}


def _resolve_free_sources() -> list[tuple[str, str]]:
    """Parse AIRCRAFT_STREAM_FREE_SOURCES into an ordered [(name, template), ...] list.

    Accepts known source names (adsb.lol/adsb.fi/airplanes.live) or a full URL
    template containing {lat}/{lon}/{radius}. Falls back to adsb.lol.
    """
    raw = getattr(settings, "AIRCRAFT_STREAM_FREE_SOURCES", "") or ""
    sources: list[tuple[str, str]] = []
    for name in (s.strip() for s in raw.split(",")):
        if not name:
            continue
        if name in _FREE_SOURCE_TEMPLATES:
            sources.append((name, _FREE_SOURCE_TEMPLATES[name]))
        elif "{lat}" in name and "{lon}" in name and "{radius}" in name:
            sources.append((name, name))
        else:
            logger.warning(f"Unknown free ADS-B source '{name}', skipping")
    return sources or [("adsb.lol", _FREE_SOURCE_TEMPLATES["adsb.lol"])]


def stream_adsblol(feeder_lat: float, feeder_lon: float, poll_interval: float, radius_nm: int):
    """
    Stream aircraft from keyless community APIs (adsb.lol/adsb.fi/airplanes.live),
    round-robining across the configured sources.

    All sources are keyless and return the same readsb schema, so records map
    straight through the standard normalize/broadcast path. Rotating spreads the
    per-IP rate limit across sources; a 429 from one source skips immediately to
    the next rather than stalling. Politeness guideline is <=1 req/s per source;
    keep poll_interval >= 2s. Radius is capped by the APIs at 250nm.

    Args:
        feeder_lat: Center latitude for area search
        feeder_lon: Center longitude for area search
        poll_interval: Seconds between polls (each source is hit every
            poll_interval * len(sources) seconds)
        radius_nm: Search radius in nautical miles (max 250)
    """
    radius_nm = min(int(radius_nm), 250)
    sources = _resolve_free_sources()

    logger.info(
        f"Starting community round-robin stream over {[n for n, _ in sources]} "
        f"(lat={feeder_lat}, lon={feeder_lon}, radius={radius_nm}nm, interval={poll_interval}s)"
    )

    cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

    last_cache_sync = time.time()
    last_stats_log = time.time()
    cache_sync_interval = 1.0
    stats_log_interval = 30.0

    polls_completed = 0
    total_aircraft = 0
    idx = 0
    consecutive_errors = 0
    max_consecutive_errors = max(6, len(sources) * 2)

    while True:
        poll_start = time.time()
        name, template = sources[idx % len(sources)]
        idx += 1
        url = template.format(lat=feeder_lat, lon=feeder_lon, radius=radius_nm)

        try:
            resp = requests.get(url, timeout=15, headers={"Accept": "application/json"})
            if resp.status_code == 429:
                # Rate limited on this source: rotate to the next one immediately.
                logger.warning(f"{name} rate limit (429), rotating to next source")
                consecutive_errors += 1
                if consecutive_errors >= max_consecutive_errors:
                    raise RuntimeError("all community sources rate-limited")
                time.sleep(min(poll_interval, 1.0))
                continue
            resp.raise_for_status()
            aircraft_list = resp.json().get("ac", []) or []
            consecutive_errors = 0

            batch = []
            for ac in aircraft_list:
                hex_code = ac.get("hex") or ac.get("icao")
                if not hex_code or ac.get("lat") is None or ac.get("lon") is None:
                    continue
                normalized = {
                    "hex": hex_code.upper(),
                    "flight": (ac.get("flight") or "").strip() or None,
                    "r": ac.get("r"),
                    "t": ac.get("t"),
                    "lat": ac.get("lat"),
                    "lon": ac.get("lon"),
                    "alt_baro": ac.get("alt_baro"),
                    "alt_geom": ac.get("alt_geom"),
                    "gs": ac.get("gs"),
                    "track": ac.get("track"),
                    "baro_rate": ac.get("baro_rate"),
                    "squawk": ac.get("squawk"),
                    "emergency": ac.get("emergency"),
                    "category": ac.get("category"),
                    "seen": ac.get("seen") or 0,
                    "rssi": ac.get("rssi"),
                    "source": name,
                }
                normalized = normalize_aircraft_fast(normalized, feeder_lat, feeder_lon)
                normalized["military"] = bool(ac.get("mil", False))
                batch.append(normalized)

            if batch:
                # NOT a full snapshot: each poll comes from a different network
                # with different coverage. Diffing one source's list against the
                # previous source's would mark every aircraft the new source
                # lacks as "removed" and re-add it on the next poll (map flap,
                # and safety/alert evaluation losing it every other cycle).
                # Departures are handled by the stale timers instead.
                update_state_and_broadcast(batch, full_snapshot=len(sources) == 1)
                total_aircraft += len(batch)

            polls_completed += 1

            now = time.time()

            if now - last_cache_sync >= cache_sync_interval:
                sync_cache_state()
                last_cache_sync = now

            cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

            if now - last_stats_log >= stats_log_interval:
                with _aircraft_state_lock:
                    active_aircraft = len(_aircraft_state)
                logger.info(
                    f"community stream stats: {polls_completed} polls, {total_aircraft} aircraft processed, "
                    f"{active_aircraft} active aircraft"
                )
                last_stats_log = now

            elapsed = time.time() - poll_start
            sleep_time = max(0.1, poll_interval - elapsed)
            time.sleep(sleep_time)

        except requests.RequestException as e:
            # Transient network/HTTP error on one source: rotate, don't kill the stream.
            logger.warning(f"{name} poll error: {e}, rotating to next source")
            consecutive_errors += 1
            if consecutive_errors >= max_consecutive_errors:
                logger.error("community stream: all sources failing, reraising for reconnect")
                raise
            time.sleep(min(poll_interval, 1.0))


# ============================================================================
# Main Streaming Task
# ============================================================================


# acks_late=False (overriding the global task_acks_late=True): this task runs
# an infinite loop and never completes, so with late acks the broker would
# redeliver it after the visibility timeout (~1h) and spawn a duplicate stream.
# Acking on receipt means it never gets redelivered; the start_aircraft_stream
# beat task restarts it if it dies.
@shared_task(bind=True, max_retries=0, ignore_result=True, acks_late=False)
def stream_aircraft(self):
    """
    Main aircraft streaming task.

    Supports multiple modes:
    1. SSE mode (preferred) - connects to HTTP SSE endpoint (local Ultrafeeder)
    2. TCP mode (legacy) - connects to raw TCP NDJSON port
    3. ADSBX mode - polls ADSBexchange API for global unfiltered data

    Mode is determined by AIRCRAFT_STREAM_MODE setting:
    - 'sse': Use SSE endpoint (e.g., http://ultrafeeder/v2/sse)
    - 'tcp': Use raw TCP (e.g., ultrafeeder:30047)
    - 'adsbx': Use ADSBexchange API (requires ADSBX_RAPIDAPI_KEY)
    - 'adsblol': Use adsb.lol community API (keyless, radius max 250nm)
    - 'auto': Try SSE first, fall back to TCP
    """
    if not settings.AIRCRAFT_STREAM_ENABLED:
        logger.info("Aircraft streaming disabled, task exiting")
        return

    host = settings.AIRCRAFT_STREAM_HOST
    port = settings.AIRCRAFT_STREAM_PORT
    reconnect_delay = settings.AIRCRAFT_STREAM_RECONNECT_DELAY
    batch_ms = settings.AIRCRAFT_STREAM_BATCH_MS
    stream_mode = getattr(settings, "AIRCRAFT_STREAM_MODE", "sse")

    # SSE URL configuration
    sse_port = getattr(settings, "AIRCRAFT_STREAM_SSE_PORT", 80)
    sse_path = getattr(settings, "AIRCRAFT_STREAM_SSE_PATH", "/v2/sse")
    sse_url = f"http://{host}:{sse_port}{sse_path}"

    # ADSBX configuration
    adsbx_interval = getattr(settings, "AIRCRAFT_STREAM_ADSBX_INTERVAL", 2.0)
    adsbx_radius = getattr(settings, "AIRCRAFT_STREAM_ADSBX_RADIUS", 250)

    # adsb.lol configuration
    adsblol_interval = getattr(settings, "AIRCRAFT_STREAM_ADSBLOL_INTERVAL", 2.0)
    adsblol_radius = getattr(settings, "AIRCRAFT_STREAM_ADSBLOL_RADIUS", 250)

    # Pre-fetch settings to avoid repeated lookups
    feeder_lat = settings.FEEDER_LAT
    feeder_lon = settings.FEEDER_LON

    logger.info(f"Starting aircraft stream (mode={stream_mode}, feeder={feeder_lat},{feeder_lon})")

    # Clear differential update state to ensure clean start
    # This prevents stale data from previous runs affecting delta calculations
    clear_delta_state()

    consecutive_errors = 0  # unexpected (generic) failures - bounded by max_consecutive_errors
    connect_failures = 0  # connection-level failures - only grows the backoff
    max_consecutive_errors = 10
    use_sse = stream_mode in ("sse", "auto")
    use_adsbx = stream_mode == "adsbx"
    use_adsblol = stream_mode == "adsblol"

    def switch_auto_transport():
        """In auto mode, alternate SSE <-> TCP after any connection failure.

        The caller always falls through to the backoff sleep afterwards:
        switching and retrying immediately spins hot when both ports refuse.
        """
        nonlocal use_sse
        if stream_mode == "auto":
            use_sse = not use_sse
            logger.info(f"Switching to {'SSE' if use_sse else 'TCP'} mode")

    while True:
        attempt_started = time.monotonic()
        try:
            try:
                if use_adsblol:
                    logger.info(
                        f"Starting adsb.lol API stream (radius={adsblol_radius}nm, interval={adsblol_interval}s)..."
                    )
                    stream_adsblol(feeder_lat, feeder_lon, adsblol_interval, adsblol_radius)
                elif use_adsbx:
                    logger.info(
                        f"Starting ADSBexchange API stream (radius={adsbx_radius}nm, interval={adsbx_interval}s)..."
                    )
                    stream_adsbx(feeder_lat, feeder_lon, adsbx_interval, adsbx_radius)
                elif use_sse:
                    logger.info(f"Attempting SSE connection to {sse_url}...")
                    stream_sse(sse_url, feeder_lat, feeder_lon, batch_ms)
                else:
                    logger.info(f"Attempting TCP connection to {host}:{port}...")
                    stream_tcp(host, port, feeder_lat, feeder_lon, batch_ms)
            finally:
                # The polling streams never return and SSE/TCP only return on a
                # clean close, so "consecutive" would otherwise mean "lifetime":
                # ten unrelated blips weeks apart would stop the stream. A run
                # that stayed up long enough was healthy - start counting afresh.
                if time.monotonic() - attempt_started >= STREAM_HEALTHY_SECONDS:
                    consecutive_errors = 0
                    connect_failures = 0

            consecutive_errors = 0
            connect_failures = 0

        except requests.exceptions.ConnectionError:
            logger.warning(f"SSE connection failed: {sse_url}")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            connect_failures += 1
            switch_auto_transport()

        except TimeoutError:
            logger.warning("Aircraft stream connection timed out")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            connect_failures += 1
            switch_auto_transport()

        except ConnectionRefusedError:
            logger.warning("Aircraft stream connection refused")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            connect_failures += 1
            switch_auto_transport()

        except OSError as e:
            logger.warning(f"Aircraft stream connection error: {e}")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            connect_failures += 1
            switch_auto_transport()

        except ValueError as e:
            # ADSBX not enabled or API key missing
            logger.error(f"Stream configuration error: {e}")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            if use_adsbx:
                logger.error("ADSBexchange mode requires ADSBX_LIVE_ENABLED=True and ADSBX_RAPIDAPI_KEY")
                break

        except Exception as e:  # broad: task-level reconnect loop must survive any stream failure
            logger.exception(f"Unexpected error in aircraft stream: {e}")
            cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=60)
            consecutive_errors += 1

            if consecutive_errors >= max_consecutive_errors:
                logger.error(f"Too many consecutive errors ({consecutive_errors}), stopping stream")
                break

        # Exponential backoff on reconnect. The first connection failure waits
        # the base delay; repeated ones (and generic errors) double it, capped.
        backoff_steps = max(consecutive_errors, connect_failures - 1, 0)
        backoff = min(reconnect_delay * (2 ** min(backoff_steps, 5)), 60)
        logger.info(f"Reconnecting to aircraft stream in {backoff}s...")
        time.sleep(backoff)
        # The DB may have been restarted while we were disconnected.
        _recycle_db_connections(force=True)

    cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=300)
    logger.info("Aircraft stream task exited")


@shared_task(bind=True, max_retries=3)
def start_aircraft_stream(self):
    """
    Starter task that launches the streaming task if enabled.

    Called by Celery beat to ensure the stream is running.

    Uses Celery's inspect mechanism (P2 improvement) for more reliable
    detection of whether the stream is already running, with cache flag
    as fallback.
    """
    logger.info(
        f"start_aircraft_stream called - enabled={settings.AIRCRAFT_STREAM_ENABLED}, "
        f"host={settings.AIRCRAFT_STREAM_HOST}:{settings.AIRCRAFT_STREAM_PORT}"
    )

    if not settings.AIRCRAFT_STREAM_ENABLED:
        logger.info("Aircraft streaming disabled in settings")
        return {
            "status": "disabled",
            "message": "Aircraft streaming disabled in settings",
        }

    # Use Celery inspect for reliable task status detection (P2 improvement)
    status = get_stream_task_status()

    if status.get("running"):
        worker = status.get("worker", "unknown")
        task_id = status.get("task_id", "unknown")
        source = status.get("source", "unknown")
        logger.debug(f"Aircraft stream already running on worker '{worker}' (task_id={task_id}, detected via {source})")
        return {
            "status": "already_running",
            "worker": worker,
            "task_id": task_id,
            "detection_source": source,
        }

    logger.info("Starting aircraft stream task")
    result = stream_aircraft.delay()

    return {
        "status": "started",
        "task_id": result.id,
    }


# ============================================================================
# Legacy compatibility
# ============================================================================


def normalize_aircraft(ac: dict) -> dict:
    """
    Legacy normalize function for compatibility.

    Use normalize_aircraft_fast() in hot path.
    """
    return normalize_aircraft_fast(ac, settings.FEEDER_LAT, settings.FEEDER_LON)


def update_cache_and_broadcast(batch: list):
    """
    Legacy function for compatibility.

    Use update_state_and_broadcast() in hot path.
    """
    update_state_and_broadcast(batch)


def queue_new_aircraft_for_lookup(aircraft_list: list):
    """
    Legacy function - now uses async queue (thread-safe).
    """
    icaos_to_add = [
        ac.get("hex", "").upper()
        for ac in aircraft_list
        if ac.get("hex", "").upper() and not ac.get("hex", "").upper().startswith("~")
    ]
    if icaos_to_add:
        with _new_aircraft_queue_lock:
            _new_aircraft_queue.extend(icaos_to_add)
