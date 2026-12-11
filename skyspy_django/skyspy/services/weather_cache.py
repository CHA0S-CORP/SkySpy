"""
Weather data caching service.

Provides Redis caching for METAR data and database storage for PIREPs.
"""

import hashlib
import logging
import threading
from datetime import UTC, datetime, timedelta
from math import atan2, cos, radians, sin, sqrt

import httpx
from django.core.cache import cache
from django.db import DatabaseError, transaction
from django.db.models import Max
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from skyspy.models import CachedPirep

logger = logging.getLogger(__name__)

# Internal tracking for stats
_metar_stats = {
    "cache_hits": 0,
    "cache_misses": 0,
    "api_requests": 0,
    "api_errors": 0,
    "last_api_call": None,
}
_pirep_stats = {
    "stored": 0,
    "duplicates": 0,
    "queries": 0,
    "last_store": None,
}


def haversine_nm(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Calculate distance in nautical miles between two points."""
    R = 3440.065  # Earth radius in NM
    lat1, lon1, lat2, lon2 = map(radians, [lat1, lon1, lat2, lon2])
    dlat = lat2 - lat1
    dlon = lon2 - lon1
    a = sin(dlat / 2) ** 2 + cos(lat1) * cos(lat2) * sin(dlon / 2) ** 2
    return 2 * R * atan2(sqrt(a), sqrt(1 - a))


# =============================================================================
# METAR Redis Cache (using Django cache framework)
# =============================================================================


def _make_metar_key(station: str, hours: int = 2) -> str:
    """Create a cache key for METAR data."""
    return f"metar:{station.upper()}:{hours}"


def _make_metar_bbox_key(bbox: str, hours: int = 2) -> str:
    """Create a cache key for METAR bbox query."""
    bbox_hash = hashlib.md5(bbox.encode(), usedforsecurity=False).hexdigest()[:12]
    return f"metar:bbox:{bbox_hash}:{hours}"


def get_cached_metar(station: str, hours: int = 2) -> list | None:
    """Get cached METAR data for a station from Redis."""
    global _metar_stats

    key = _make_metar_key(station, hours)
    data = cache.get(key)

    # An empty list is a valid cached result (no METARs); only None is a miss
    if data is not None:
        logger.debug(f"Cache hit for METAR {station}")
        _metar_stats["cache_hits"] += 1
        return data
    else:
        _metar_stats["cache_misses"] += 1
        return None


def cache_metar(station: str, data: list, hours: int = 2, ttl: int = 300) -> bool:
    """Cache METAR data for a station in Redis."""
    key = _make_metar_key(station, hours)
    cache.set(key, data, ttl)
    logger.debug(f"Cached METAR {station} (TTL: {ttl}s)")
    return True


def get_cached_metars_bbox(bbox: str, hours: int = 2) -> list | None:
    """Get cached METAR data for a bounding box from Redis."""
    global _metar_stats

    key = _make_metar_bbox_key(bbox, hours)
    data = cache.get(key)

    # An empty list is a valid cached result (no METARs); only None is a miss
    if data is not None:
        logger.debug("Cache hit for METAR bbox query")
        _metar_stats["cache_hits"] += 1
        return data
    else:
        _metar_stats["cache_misses"] += 1
        return None


def cache_metars_bbox(bbox: str, data: list, hours: int = 2, ttl: int = 300) -> bool:
    """Cache METAR bbox results in Redis."""
    key = _make_metar_bbox_key(bbox, hours)
    cache.set(key, data, ttl)
    logger.debug(f"Cached METAR bbox results (TTL: {ttl}s)")
    return True


# =============================================================================
# PIREP Database Storage
# =============================================================================


def _generate_pirep_id(pirep: dict) -> str:
    """Generate a unique ID for a PIREP based on its content."""
    parts = [
        pirep.get("rawOb", ""),
        str(pirep.get("lat", "")),
        str(pirep.get("lon", "")),
        str(pirep.get("obsTime", "")),
    ]
    content = "|".join(parts)
    return hashlib.md5(content.encode(), usedforsecurity=False).hexdigest()


def _parse_pirep_time(pirep: dict) -> datetime | None:
    """Parse observation time from PIREP data."""
    obs_time = pirep.get("obsTime")
    if obs_time:
        try:
            # AWC returns Unix timestamp
            if isinstance(obs_time, (int, float)):
                return datetime.fromtimestamp(obs_time, tz=UTC)
            # Try ISO format (assume UTC when the string carries no offset)
            parsed = datetime.fromisoformat(str(obs_time).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            return parsed
        except (ValueError, TypeError):
            pass
    return None


def _pirep_first(pirep: dict, *keys):
    """First of ``keys`` carrying a real value (AWC sends "" / null for absent)."""
    for key in keys:
        value = pirep.get(key)
        if value is not None and value != "":
            return value
    return None


def _pirep_hundreds_to_ft(value) -> int | None:
    """AWC flight-level style value (hundreds of feet, e.g. 155) -> feet."""
    try:
        return int(round(float(value) * 100))
    except (TypeError, ValueError):
        return None


def _pirep_int(value) -> int | None:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return None


def _pirep_layer_ft(pirep: dict, base_key: str, top_key: str, legacy_base: str, legacy_top: str):
    """(base_ft, top_ft) of a turbulence/icing layer.

    AWC's ``tbBas1``/``tbTop1``/``icgBas1``/``icgTop1`` are in HUNDREDS of feet
    and are sometimes reported top-first ("TB MOD 155-140"), so normalize the
    order. The legacy keys (already feet) are honored when the AWC ones are absent.
    """
    base = _pirep_hundreds_to_ft(_pirep_first(pirep, base_key))
    top = _pirep_hundreds_to_ft(_pirep_first(pirep, top_key))
    if base is None and top is None:
        return _pirep_int(_pirep_first(pirep, legacy_base)), _pirep_int(_pirep_first(pirep, legacy_top))
    if base is not None and top is not None and base > top:
        base, top = top, base
    return base, top


def _pirep_sky_cover(pirep: dict) -> str | None:
    """Compact sky-cover string from AWC's ``clouds`` list (or the legacy string)."""
    clouds = pirep.get("clouds")
    if isinstance(clouds, list) and clouds:
        parts = []
        for layer in clouds:
            if not isinstance(layer, dict):
                continue
            cover = layer.get("cover") or ""
            base = layer.get("base")
            parts.append(f"{cover}{int(base) // 100:03d}" if isinstance(base, (int, float)) else str(cover))
        text = " ".join(p for p in parts if p)
        return text[:100] or None
    legacy = _pirep_first(pirep, "skyCondition")
    return str(legacy)[:100] if legacy is not None else None


def _pirep_upstream_fields(pirep: dict) -> dict:
    """Map an AWC ``/api/data/pirep?format=json`` row onto CachedPirep columns.

    The live AWC schema (verified against the API) is ``pirepType``, ``fltLvl``
    (hundreds of feet), ``tbInt1``/``tbType1``/``tbFreq1``/``tbBas1``/``tbTop1``,
    ``icgInt1``/``icgType1``/``icgBas1``/``icgTop1``, ``clouds`` and ``icaoId``.
    The ingest used to read ``turbType``/``altFt``/``turbBas``/``iceType``/… —
    keys AWC never sends — so every turbulence/icing/altitude column was NULL and
    the PIREP component of the turbulence score was always 0. The old spellings
    are still accepted as a fallback (fixtures, other feeds).

    ``turbulence_type`` holds the reported INTENSITY (NEG/LGT/MOD/SEV…), which is
    what the column's choices and ``pirep_decoder.TURBULENCE_CODES`` key on.
    """
    # Report type: AWC says "PIREP" / "AIREP" / "Urgent PIREP"; the column is the
    # 10-char UA/UUA code ("Urgent PIREP" would not even fit).
    raw_type = str(_pirep_first(pirep, "reportType", "pirepType") or "UA").strip().upper()
    report_type = "UUA" if raw_type == "UUA" or "URGENT" in raw_type else "UA"

    flight_level = _pirep_int(_pirep_first(pirep, "fltLvl", "fltlvl"))
    altitude_ft = _pirep_int(_pirep_first(pirep, "altFt"))
    if altitude_ft is None and flight_level is not None:
        altitude_ft = flight_level * 100

    turb_base, turb_top = _pirep_layer_ft(pirep, "tbBas1", "tbTop1", "turbBas", "turbTop")
    ice_base, ice_top = _pirep_layer_ft(pirep, "icgBas1", "icgTop1", "icgBas", "icgTop")

    def _text(value, length: int):
        return str(value).strip().upper()[:length] if value is not None else None

    return {
        "report_type": report_type,
        "location": _text(_pirep_first(pirep, "location", "icaoId"), 50),
        "flight_level": flight_level,
        "altitude_ft": altitude_ft,
        "turbulence_type": _text(_pirep_first(pirep, "tbInt1", "turbType"), 20),
        "turbulence_freq": _text(_pirep_first(pirep, "tbFreq1", "turbFreq"), 20),
        "turbulence_base_ft": turb_base,
        "turbulence_top_ft": turb_top,
        "icing_type": _text(_pirep_first(pirep, "icgType1", "iceType"), 20),
        "icing_intensity": _text(_pirep_first(pirep, "icgInt1", "iceInt"), 20),
        "icing_base_ft": ice_base,
        "icing_top_ft": ice_top,
        "sky_cover": _pirep_sky_cover(pirep),
    }


@transaction.atomic
def store_pirep(pirep: dict) -> int | None:
    """Store a single PIREP in the database."""
    global _pirep_stats

    pirep_id = _generate_pirep_id(pirep)

    # Check if already exists
    if CachedPirep.objects.filter(pirep_id=pirep_id).exists():
        _pirep_stats["duplicates"] += 1
        return None

    try:
        fields = _pirep_upstream_fields(pirep)
        cached_pirep = CachedPirep.objects.create(
            pirep_id=pirep_id,
            latitude=pirep.get("lat"),
            longitude=pirep.get("lon"),
            observation_time=_parse_pirep_time(pirep),
            aircraft_type=pirep.get("acType"),
            **fields,
            visibility_sm=pirep.get("visib"),
            weather=_pirep_first(pirep, "wxString"),
            temperature_c=pirep.get("temp"),
            wind_dir=pirep.get("wdir"),
            wind_speed_kt=pirep.get("wspd"),
            raw_text=pirep.get("rawOb"),
            source_data=pirep,
        )
        _pirep_stats["stored"] += 1
        _pirep_stats["last_store"] = datetime.utcnow().isoformat()
        return cached_pirep.id
    except (DatabaseError, ValueError, TypeError) as e:
        logger.error(f"Failed to store PIREP: {e}")
        return None


def store_pireps(pireps: list) -> int:
    """Store multiple PIREPs in the database."""
    if not pireps:
        return 0

    stored_count = 0
    for pirep in pireps:
        try:
            result = store_pirep(pirep)
            if result:
                stored_count += 1
        except (DatabaseError, ValueError, TypeError) as e:
            logger.warning(f"Failed to store PIREP: {e}")
            continue

    if stored_count > 0:
        logger.info(f"Stored {stored_count} new PIREPs in database")

    return stored_count


def get_cached_pireps(
    lat: float | None = None, lon: float | None = None, radius_nm: float = 100, hours: int = 6, limit: int = 100
) -> list[dict]:
    """Get PIREPs from the database cache."""
    global _pirep_stats

    _pirep_stats["queries"] += 1

    cutoff = datetime.utcnow() - timedelta(hours=hours)

    queryset = CachedPirep.objects.filter(observation_time__gte=cutoff)

    # Add bounding box filter if location specified
    if lat is not None and lon is not None:
        # A degree of longitude shrinks with cos(lat); without the correction the
        # east/west prefilter was narrower than radius_nm (124nm of a 150nm radius
        # at 34N, half of it at 60N) and dropped PIREPs the haversine would keep.
        deg_offset = radius_nm / 60.0
        lon_offset = deg_offset / max(cos(radians(lat)), 0.1)
        queryset = queryset.filter(
            latitude__range=(lat - deg_offset, lat + deg_offset),
            longitude__range=(lon - lon_offset, lon + lon_offset),
        )

    pireps = list(queryset.order_by("-observation_time")[: limit * 2])

    results = []
    for pirep in pireps:
        data = {
            "pirep_id": pirep.pirep_id,
            "reportType": pirep.report_type,
            "lat": pirep.latitude,
            "lon": pirep.longitude,
            "location": pirep.location,
            "obsTime": pirep.observation_time.isoformat() if pirep.observation_time else None,
            "fltlvl": pirep.flight_level,
            "altFt": pirep.altitude_ft,
            "acType": pirep.aircraft_type,
            "turbType": pirep.turbulence_type,
            "turbFreq": pirep.turbulence_freq,
            # Turbulence layer band — consumed by turbulence._score_pireps to taper
            # altitude weighting. Without these keys the scorer's base/top band was
            # always None (dead altitude-band logic).
            "turbulence_base_ft": pirep.turbulence_base_ft,
            "turbulence_top_ft": pirep.turbulence_top_ft,
            "iceType": pirep.icing_type,
            "iceInt": pirep.icing_intensity,
            "skyCondition": pirep.sky_cover,
            "visib": pirep.visibility_sm,
            "wxString": pirep.weather,
            "temp": pirep.temperature_c,
            "wdir": pirep.wind_dir,
            "wspd": pirep.wind_speed_kt,
            "rawOb": pirep.raw_text,
        }

        # Calculate distance if location provided
        if lat is not None and lon is not None and pirep.latitude and pirep.longitude:
            distance = haversine_nm(lat, lon, pirep.latitude, pirep.longitude)
            if distance <= radius_nm:
                data["distance_nm"] = round(distance, 1)
                results.append(data)
        else:
            results.append(data)

    # Sort by distance if applicable
    if lat is not None and lon is not None:
        results.sort(key=lambda x: x.get("distance_nm", 9999))

    return results[:limit]


def cleanup_old_pireps(retention_hours: int = 24) -> int:
    """Remove PIREPs older than retention period."""
    cutoff = datetime.utcnow() - timedelta(hours=retention_hours)

    deleted, _ = CachedPirep.objects.filter(observation_time__lt=cutoff).delete()

    if deleted > 0:
        logger.info(f"Cleaned up {deleted} old PIREPs")

    return deleted


def get_historical_pireps(
    start_time: datetime,
    end_time: datetime,
    lat: float | None = None,
    lon: float | None = None,
    radius_nm: float = 100,
    turbulence_only: bool = False,
    icing_only: bool = False,
    limit: int = 500,
) -> list[dict]:
    """Get historical PIREPs from the database within a time range."""
    global _pirep_stats

    _pirep_stats["queries"] += 1

    queryset = CachedPirep.objects.filter(observation_time__gte=start_time, observation_time__lte=end_time)

    # Add bounding box filter if location specified
    if lat is not None and lon is not None:
        deg_offset = radius_nm / 60.0
        lon_offset = deg_offset / max(cos(radians(lat)), 0.1)  # see get_cached_pireps
        queryset = queryset.filter(
            latitude__range=(lat - deg_offset, lat + deg_offset),
            longitude__range=(lon - lon_offset, lon + lon_offset),
        )

    # Filter by condition type
    if turbulence_only:
        queryset = queryset.exclude(turbulence_type__isnull=True)
    if icing_only:
        queryset = queryset.exclude(icing_type__isnull=True)

    pireps = list(queryset.order_by("-observation_time")[: limit * 2])

    results = []
    for pirep in pireps:
        data = {
            "pirep_id": pirep.pirep_id,
            "reportType": pirep.report_type,
            "lat": pirep.latitude,
            "lon": pirep.longitude,
            "location": pirep.location,
            "obsTime": pirep.observation_time.isoformat() if pirep.observation_time else None,
            "fltlvl": pirep.flight_level,
            "altFt": pirep.altitude_ft,
            "acType": pirep.aircraft_type,
            "turbType": pirep.turbulence_type,
            "turbFreq": pirep.turbulence_freq,
            # Turbulence layer band — consumed by turbulence._score_pireps to taper
            # altitude weighting. Without these keys the scorer's base/top band was
            # always None (dead altitude-band logic).
            "turbulence_base_ft": pirep.turbulence_base_ft,
            "turbulence_top_ft": pirep.turbulence_top_ft,
            "iceType": pirep.icing_type,
            "iceInt": pirep.icing_intensity,
            "skyCondition": pirep.sky_cover,
            "visib": pirep.visibility_sm,
            "wxString": pirep.weather,
            "temp": pirep.temperature_c,
            "wdir": pirep.wind_dir,
            "wspd": pirep.wind_speed_kt,
            "rawOb": pirep.raw_text,
        }

        # Calculate distance if location provided
        if lat is not None and lon is not None and pirep.latitude and pirep.longitude:
            distance = haversine_nm(lat, lon, pirep.latitude, pirep.longitude)
            if distance <= radius_nm:
                data["distance_nm"] = round(distance, 1)
                results.append(data)
        else:
            results.append(data)

    # Sort by time (most recent first)
    results.sort(key=lambda x: x.get("obsTime", ""), reverse=True)

    return results[:limit]


def get_pirep_stats() -> dict:
    """Get statistics about cached PIREPs."""
    now = datetime.utcnow()

    # Total count
    total = CachedPirep.objects.count()

    # Last 6 hours
    cutoff_6h = now - timedelta(hours=6)
    recent = CachedPirep.objects.filter(observation_time__gte=cutoff_6h).count()

    # Latest PIREP time
    latest = CachedPirep.objects.aggregate(Max("fetched_at"))["fetched_at__max"]

    # Count by type
    turb_count = (
        CachedPirep.objects.filter(observation_time__gte=cutoff_6h).exclude(turbulence_type__isnull=True).count()
    )

    ice_count = CachedPirep.objects.filter(observation_time__gte=cutoff_6h).exclude(icing_type__isnull=True).count()

    return {
        "total_pireps": total,
        "pireps_last_6h": recent,
        "turbulence_reports_6h": turb_count,
        "icing_reports_6h": ice_count,
        "last_fetch": latest.isoformat() if latest else None,
        "runtime_stats": {
            "stored": _pirep_stats["stored"],
            "duplicates": _pirep_stats["duplicates"],
            "queries": _pirep_stats["queries"],
            "last_store": _pirep_stats["last_store"],
        },
    }


def get_metar_stats() -> dict:
    """Get METAR cache statistics."""
    return {
        "cache_hits": _metar_stats["cache_hits"],
        "cache_misses": _metar_stats["cache_misses"],
        "api_requests": _metar_stats["api_requests"],
        "api_errors": _metar_stats["api_errors"],
        "last_api_call": _metar_stats["last_api_call"],
        "hit_rate": round(
            _metar_stats["cache_hits"] / max(1, _metar_stats["cache_hits"] + _metar_stats["cache_misses"]) * 100, 2
        ),
    }


# =============================================================================
# AWC Data Fetching
# =============================================================================

AWC_BASE = "https://aviationweather.gov/api/data"

# Process-scoped pooled client (was httpx.Client() per request — once per retry
# attempt — which discarded the connection pool every call). Reused across the
# viewport-driven AWC and Mesonet fetches; timeout is passed per request.
_HTTP_LOCK = threading.Lock()
_http_singleton: httpx.Client | None = None


def _http() -> httpx.Client:
    """Return the module's pooled httpx client, creating it on first use."""
    global _http_singleton
    client = _http_singleton
    if client is None or client.is_closed:
        with _HTTP_LOCK:
            if _http_singleton is None or _http_singleton.is_closed:
                _http_singleton = httpx.Client(
                    follow_redirects=True,
                    limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
                )
            client = _http_singleton
    return client


def _is_transient_http_error(exc: BaseException) -> bool:
    """Retry only failures that can plausibly succeed on a re-send.

    Network/timeout errors and 5xx are transient; a 4xx (bad params, a retired
    endpoint, 429) is a definitive answer and re-sending just burns the budget.
    """
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


# reraise=True is load-bearing: without it tenacity raises its own RetryError once
# the attempts are spent, which is NOT an httpx.HTTPError — so it sailed past
# every `except httpx.HTTPError` below and crashed callers (the turbulence scorer,
# the SIGMET/METAR/TAF fetchers) instead of degrading to an empty result.
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception(_is_transient_http_error),
    reraise=True,
)
def _http_get_awc(url: str, params: dict, timeout: float = 15.0) -> httpx.Response:
    """HTTP GET with retry logic for AWC API."""
    response = _http().get(
        url,
        params=params,
        headers={
            "User-Agent": "SkySpyAPI/2.6 (aircraft-tracker)",
            "Accept": "application/json",
        },
        timeout=timeout,
    )
    response.raise_for_status()
    return response


def _fetch_awc_data(endpoint: str, params: dict) -> dict | list:
    """Fetch data from Aviation Weather Center API with retry logic."""
    try:
        response = _http_get_awc(f"{AWC_BASE}/{endpoint}", params, timeout=15.0)
        return response.json() if response.text else []
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ConnectionError, OSError) as e:
        logger.error(f"AWC API request failed for {endpoint}: {e}")
        # Generic marker only: some callers pass this through to API clients,
        # and the exception text can carry upstream URLs / internals.
        return {"error": "awc_request_failed"}


def fetch_and_store_pireps(bbox: str = "24,-130,50,-60", hours: int = 6) -> int:
    """
    Fetch PIREPs from Aviation Weather Center and store in database.

    Args:
        bbox: Bounding box "min_lat,min_lon,max_lat,max_lon"
        hours: Hours of PIREPs to fetch (default 6)

    Returns:
        Number of new PIREPs stored
    """
    logger.info(f"Fetching PIREPs from AWC (bbox={bbox}, hours={hours})")

    data = _fetch_awc_data(
        "pirep",
        {
            "bbox": bbox,
            "format": "json",
            "hours": hours,
        },
    )

    if isinstance(data, dict) and "error" in data:
        logger.warning(f"Failed to fetch PIREPs: {data.get('error')}")
        return 0

    if not isinstance(data, list):
        logger.warning(f"Unexpected PIREP data format: {type(data)}")
        return 0

    stored = store_pireps(data)
    logger.info(f"Fetched {len(data)} PIREPs, stored {stored} new")
    return stored


def fetch_and_cache_metars(bbox: str = "24,-130,50,-60", hours: int = 2, ttl: int = 300) -> list[dict]:
    """
    Fetch METARs from Aviation Weather Center and cache them.

    Args:
        bbox: Bounding box "min_lat,min_lon,max_lat,max_lon"
        hours: Hours of METARs to fetch (default 2)
        ttl: Cache TTL in seconds

    Returns:
        List of METAR data
    """
    global _metar_stats

    # Check cache first (empty list is a valid cached result)
    cached = get_cached_metars_bbox(bbox, hours)
    if cached is not None:
        return cached

    from skyspy.services.http_client import single_flight

    def _produce() -> list[dict]:
        # Re-check under the single-flight lock: a concurrent caller may have
        # just populated the cache while we were waiting to produce.
        inner = get_cached_metars_bbox(bbox, hours)
        if inner is not None:
            return inner

        logger.info(f"Fetching METARs from AWC (bbox={bbox}, hours={hours})")

        data = _fetch_awc_data(
            "metar",
            {
                "bbox": bbox,
                "format": "json",
                "hours": hours,
            },
        )

        if isinstance(data, dict) and "error" in data:
            logger.warning(f"Failed to fetch METARs: {data.get('error')}")
            record_metar_api_request(success=False)
            return []

        record_metar_api_request(success=True)

        if not isinstance(data, list):
            logger.warning(f"Unexpected METAR data format: {type(data)}")
            return []

        # Cache the results
        cache_metars_bbox(bbox, data, hours, ttl)
        logger.info(f"Fetched and cached {len(data)} METARs")

        return data

    # Coalesce concurrent viewport-change misses for the same bbox so a burst of
    # subscribers triggers a single upstream fetch (was N parallel ~15s calls).
    return single_flight(f"metar:{bbox}:{hours}", _produce, result_ttl=min(ttl, 60))


def fetch_metar_by_station(station: str, hours: int = 2, ttl: int = 300) -> list[dict]:
    """
    Fetch METARs for a specific station.

    Args:
        station: ICAO station identifier (e.g., "KJFK")
        hours: Hours of METARs to fetch
        ttl: Cache TTL in seconds

    Returns:
        List of METAR data for the station
    """
    # Check cache first (empty list is a valid cached result)
    cached = get_cached_metar(station, hours)
    if cached is not None:
        return cached

    logger.debug(f"Fetching METARs for station {station}")

    data = _fetch_awc_data(
        "metar",
        {
            "ids": station.upper(),
            "format": "json",
            "hours": hours,
        },
    )

    if isinstance(data, dict) and "error" in data:
        logger.warning(f"Failed to fetch METARs for {station}: {data.get('error')}")
        record_metar_api_request(success=False)
        return []

    record_metar_api_request(success=True)

    if not isinstance(data, list):
        return []

    # Cache the results
    cache_metar(station, data, hours, ttl)
    return data


def fetch_and_cache_tafs(bbox: str = "24,-130,50,-60", ttl: int = 1800) -> list[dict]:
    """
    Fetch TAFs from Aviation Weather Center and cache them.

    Args:
        bbox: Bounding box "min_lat,min_lon,max_lat,max_lon"
        ttl: Cache TTL in seconds (default 30 min)

    Returns:
        List of TAF data
    """
    cache_key = f"taf:bbox:{hashlib.md5(bbox.encode(), usedforsecurity=False).hexdigest()[:12]}"

    # Check cache first (empty list is a valid cached result)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    logger.info(f"Fetching TAFs from AWC (bbox={bbox})")

    data = _fetch_awc_data(
        "taf",
        {
            "bbox": bbox,
            "format": "json",
        },
    )

    if isinstance(data, dict) and "error" in data:
        logger.warning(f"Failed to fetch TAFs: {data.get('error')}")
        return []

    if not isinstance(data, list):
        return []

    # Cache the results
    cache.set(cache_key, data, ttl)
    logger.info(f"Fetched and cached {len(data)} TAFs")

    return data


def record_metar_api_request(success: bool = True):
    """Record a METAR API request for stats tracking."""
    global _metar_stats
    _metar_stats["api_requests"] += 1
    _metar_stats["last_api_call"] = datetime.utcnow().isoformat()
    if not success:
        _metar_stats["api_errors"] += 1


# =============================================================================
# Generic Aviation Data Cache (airports, navaids, etc.)
# =============================================================================


def _make_aviation_cache_key(data_type: str, bbox: str) -> str:
    """Create a cache key for aviation data by type and bounding box."""
    bbox_hash = hashlib.md5(bbox.encode(), usedforsecurity=False).hexdigest()[:12]
    return f"aviation:{data_type}:{bbox_hash}"


def get_cached_aviation_data(data_type: str, bbox: str) -> list | None:
    """
    Get cached aviation data (airports, navaids, etc.) from Redis.

    Args:
        data_type: Type of data (airports, navaids, pireps, metars)
        bbox: Bounding box string "lat1,lon1,lat2,lon2"

    Returns:
        Cached data list or None if not in cache
    """
    key = _make_aviation_cache_key(data_type, bbox)
    data = cache.get(key)

    # An empty list is a valid cached result; only None is a miss
    if data is not None:
        logger.debug(f"Cache hit for {data_type} bbox query")
        return data

    return None


def cache_aviation_data(data_type: str, bbox: str, data: list, ttl: int = 300) -> bool:
    """
    Cache aviation data in Redis.

    Args:
        data_type: Type of data (airports, navaids, pireps, metars)
        bbox: Bounding box string "lat1,lon1,lat2,lon2"
        data: Data to cache
        ttl: Time to live in seconds (default 5 minutes)

    Returns:
        True if cached successfully
    """
    key = _make_aviation_cache_key(data_type, bbox)
    cache.set(key, data, ttl)
    logger.debug(f"Cached {data_type} data (TTL: {ttl}s, {len(data)} items)")
    return True


# =============================================================================
# NEXRAD Radar Proxy
# =============================================================================

MESONET_WMS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/wms/nexrad/n0q.cgi"
MESONET_TIMESTAMP_URL = "https://mesonet.agron.iastate.edu/json/radar_time.py"


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception(_is_transient_http_error),
    reraise=True,
)
def _fetch_nexrad_image(bbox: str, width: int = 1024, height: int = 1024) -> bytes | None:
    """Fetch NEXRAD composite reflectivity image from Iowa State Mesonet."""
    params = {
        "SERVICE": "WMS",
        "VERSION": "1.1.1",
        "REQUEST": "GetMap",
        "FORMAT": "image/png",
        "TRANSPARENT": "true",
        "LAYERS": "nexrad-n0q-900913",
        "WIDTH": str(width),
        "HEIGHT": str(height),
        "SRS": "EPSG:4326",
        "BBOX": bbox,
    }

    response = _http().get(
        MESONET_WMS_URL,
        params=params,
        headers={"User-Agent": "SkySpyAPI/2.6 (weather-proxy)"},
        timeout=30.0,
    )
    response.raise_for_status()

    if response.headers.get("content-type", "").startswith("image/"):
        return response.content
    return None


def fetch_nexrad_radar(bbox: str, width: int = 1024, height: int = 1024, ttl: int = 300) -> bytes | None:
    """
    Fetch and cache NEXRAD radar image for a bounding box.

    Args:
        bbox: "west,south,east,north" format
        width: Image width
        height: Image height
        ttl: Cache TTL in seconds (default 5 minutes)

    Returns:
        PNG image bytes or None
    """
    cache_key = f"nexrad:img:{hashlib.md5(f'{bbox}:{width}:{height}'.encode(), usedforsecurity=False).hexdigest()[:16]}"

    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        image_data = _fetch_nexrad_image(bbox, width, height)
        if image_data:
            cache.set(cache_key, image_data, ttl)
            logger.debug(f"Cached NEXRAD radar image ({len(image_data)} bytes)")
        return image_data
    except (httpx.HTTPError, ConnectionError, OSError) as e:
        logger.warning(f"Failed to fetch NEXRAD radar: {e}")
        return None


def fetch_radar_timestamp() -> str | None:
    """Fetch latest NEXRAD radar timestamp from Mesonet."""
    cache_key = "nexrad:timestamp"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        response = _http().get(
            MESONET_TIMESTAMP_URL,
            headers={"User-Agent": "SkySpyAPI/2.6 (weather-proxy)"},
            timeout=10.0,
        )
        response.raise_for_status()
        data = response.json()
        ts = data.get("utc_valid")
        if ts:
            cache.set(cache_key, ts, 120)  # Cache for 2 min
        return ts
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ConnectionError, OSError) as e:
        logger.warning(f"Failed to fetch radar timestamp: {e}")
        return None


# =============================================================================
# Winds Aloft Proxy
# =============================================================================


# Set while the AWC windtemp endpoint is failing, so callers skip it entirely.
_WINDS_UNAVAILABLE_KEY = "winds:aloft:unavailable"
_WINDS_FAILURE_BACKOFF = 300  # seconds; transient failures


def fetch_winds_aloft(lat: float, lon: float, ttl: int = 3600) -> dict | None:
    """
    Fetch winds aloft forecast data from AWC.

    Args:
        lat: Latitude
        lon: Longitude
        ttl: Cache TTL (default 1 hour)

    Returns:
        Winds aloft data dict or None
    """
    cache_key = f"winds:aloft:{round(lat, 1)}:{round(lon, 1)}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    # Endpoint-wide negative cache: the per-aircraft turbulence scorer calls this
    # once per 0.1-degree grid cell, so an upstream that is down (or has retired
    # the product and answers 4xx) must not be re-hit for every cell every run.
    if cache.get(_WINDS_UNAVAILABLE_KEY):
        return None

    try:
        # The AWC windtemp endpoint has no JSON representation - it returns raw
        # FB winds text (e.g. "FBUS31 KWNO ...") even with format=json, which
        # would fail json parsing on every poll. Fetch directly and detect that.
        response = _http_get_awc(f"{AWC_BASE}/windtemp", {"lat": lat, "lon": lon, "format": "json"}, timeout=15.0)
        text = response.text or ""
        try:
            data = response.json() if text else []
        except ValueError:
            logger.debug("AWC windtemp returned raw FB text (no JSON upstream); winds aloft unavailable")
            cache.set(cache_key, [], ttl)
            return []

        cache.set(cache_key, data, ttl)
        return data
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ConnectionError, OSError) as e:
        # A 4xx (other than 429) is a definitive "not served" — back off for the
        # full TTL; anything else is treated as a transient outage.
        permanent = (
            isinstance(e, httpx.HTTPStatusError)
            and 400 <= e.response.status_code < 500
            and e.response.status_code != 429
        )
        backoff = ttl if permanent else _WINDS_FAILURE_BACKOFF
        cache.set(_WINDS_UNAVAILABLE_KEY, True, backoff)
        logger.warning(f"Failed to fetch winds aloft (backing off {backoff}s): {e}")
        return None


# =============================================================================
# SIGMET/AIRMET Proxy
# =============================================================================


def fetch_sigmets(ttl: int = 900) -> list:
    """
    Fetch and cache active SIGMETs and AIRMETs from AWC.

    Args:
        ttl: Cache TTL (default 15 minutes)

    Returns:
        List of SIGMET/AIRMET data dicts
    """
    cache_key = "sigmets:active"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        data = _fetch_awc_data(
            "airsigmet",
            {
                "format": "json",
                "type": "sigmet,airmet",
            },
        )

        if isinstance(data, dict) and "error" in data:
            logger.warning(f"Failed to fetch SIGMETs: {data.get('error')}")
            return []

        if not isinstance(data, list):
            data = []

        cache.set(cache_key, data, ttl)
        return data
    except (httpx.HTTPError, ValueError, KeyError, TypeError, ConnectionError, OSError) as e:
        logger.warning(f"Failed to fetch SIGMETs: {e}")
        return []
