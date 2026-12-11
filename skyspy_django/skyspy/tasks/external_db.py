"""
External database synchronization tasks.

Provides Celery tasks for:
- Loading external aircraft databases (ADSBX, tar1090, FAA, OpenSky)
- Syncing databases to PostgreSQL
- Periodic database updates
"""

import logging
from datetime import datetime

import httpx
from celery import shared_task
from django.conf import settings
from django.db import DatabaseError
from kombu.exceptions import OperationalError as KombuOperationalError

from skyspy.services import http_client
from skyspy.socketio.utils import sync_emit
from skyspy.tasks.locks import singleton_task

logger = logging.getLogger(__name__)


def broadcast_airframe_error(
    icao: str, error_message: str, sources_tried: list = None, error_type: str = "lookup_failed"
):
    """Broadcast an airframe lookup error to WebSocket clients via Socket.IO."""
    try:
        sync_emit(
            "airframe:error",
            {
                "icao_hex": icao.upper() if icao else "",
                "icao": icao,  # Keep for backwards compatibility
                "error_type": error_type,
                "error_message": error_message,
                "error": error_message,  # Keep for backwards compatibility
                "source": "external_db",
                "sources_tried": sources_tried or [],
                "details": {"sources_tried": sources_tried or []},
                "timestamp": datetime.utcnow().isoformat() + "Z",
            },
            room="topic_aircraft",
        )
    except Exception as e:  # broad: error-broadcast helper must never raise into callers
        logger.warning(f"Failed to broadcast airframe error: {e}")


def _aircraft_info_defaults(icao: str, data: dict) -> dict:
    """
    Build the AircraftInfo.update_or_create defaults from a merged lookup.

    Includes field-level provenance (``field_sources``) and ownership analysis
    (owner_type / shell-company signals) derived from the owner/city/state.
    """
    from skyspy.services import law_enforcement_db, registration_analysis

    ownership = registration_analysis.analyze_ownership(
        icao_hex=icao,
        owner_name=data.get("owner"),
        registration=data.get("registration"),
        owner_city=data.get("city"),
        owner_state=data.get("state"),
        owner_address=data.get("owner_address"),
        registrant_type=data.get("faa_registrant_type"),
        fractional_owner=data.get("fractional_owner"),
    )

    # Flag law-enforcement / public-safety aircraft by owner (e.g. a police or
    # sheriff helo, or "CITY OF SAN DIEGO" on a helicopter). Marks is_interesting
    # and records the classification in ownership_flags.law_enforcement.
    le = law_enforcement_db.identify_law_enforcement(
        hex_code=icao,
        operator=data.get("operator_icao"),
        registration=data.get("registration"),
        category=data.get("category"),
        type_code=data.get("type_code"),
        owner=data.get("owner"),
        is_helicopter_hint=bool(data.get("faa_is_rotorcraft")),
    )
    is_le = le["is_law_enforcement"] or "owner" in le["identifiers"]
    flags = ownership["ownership_flags"]
    if is_le:
        flags = flags or {}
        flags["law_enforcement"] = {
            "category": le["category"],
            "description": le["description"],
            "confidence": le["confidence"],
            "identifiers": le["identifiers"],
        }

    return {
        "registration": data.get("registration"),
        "type_code": data.get("type_code"),
        "manufacturer": data.get("manufacturer"),
        "model": data.get("model"),
        # operator falls back to the registered owner, matching the other two
        # writers (external_db.sync_databases_to_postgres and aircraft_info.
        # _normalize_external_data) — otherwise the column flipped between the
        # owner name and NULL depending on which path wrote the row last.
        "operator": data.get("operator") or data.get("owner"),
        "operator_icao": data.get("operator_icao"),
        "owner": data.get("owner"),
        "year_built": data.get("year_built"),
        "serial_number": data.get("serial_number"),
        "country": data.get("country"),
        "category": data.get("category"),
        "is_military": data.get("is_military", False),
        "is_interesting": data.get("is_interesting", False) or is_le,
        "is_pia": data.get("is_pia", False),
        "is_ladd": data.get("is_ladd", False),
        "city": data.get("city"),
        "state": data.get("state"),
        "source": ",".join(data.get("sources", [])),
        "field_sources": data.get("field_sources"),
        "owner_type": ownership["owner_type"],
        "is_shell_suspected": ownership["is_shell_suspected"],
        "shell_score": ownership["shell_score"],
        "ownership_flags": flags,
        "fetch_failed": False,
    }


# Identity fields a re-resolve must not blank when the sources have nothing new
# (mirrors external_db._SYNC_KEEP_IF_NULL_FIELDS for the bulk sync).
_KEEP_IF_NULL_FIELDS = ("manufacturer", "model", "type_code", "operator")


def _keep_existing_identity(defaults: dict, existing) -> dict:
    """Carry an existing row's non-null identity fields over a None in ``defaults``."""
    if existing is None:
        return defaults
    for field in _KEEP_IF_NULL_FIELDS:
        if defaults.get(field) in (None, "") and getattr(existing, field, None) not in (None, ""):
            defaults[field] = getattr(existing, field)
    return defaults


@shared_task(bind=True, max_retries=3)
@singleton_task(timeout=3600)
def sync_external_databases(self):
    """
    Sync aircraft databases from external sources.

    Sources:
    - ADS-B Exchange database
    - tar1090 database (Mictronics)
    - FAA Registry
    - OpenSky Network database

    Runs daily at 4 AM.
    """
    logger.info("Starting external database sync")

    try:
        from skyspy.services import external_db

        # Initialize/load all databases
        external_db.init_databases(auto_download=True)

        # Sync to PostgreSQL
        external_db.sync_databases_to_postgres()

        # Get stats
        stats = external_db.get_database_stats()
        logger.info(f"External database sync complete: {stats}")

        return stats

    except Exception as e:  # broad: Celery task top-level guard, retries on any failure
        logger.error(f"Failed to sync external databases: {e}")
        raise self.retry(exc=e, countdown=300)


@shared_task(bind=True, max_retries=3)
@singleton_task(timeout=3600)
def update_stale_databases(self):
    """
    Check and update databases if older than 24 hours.

    Runs every 6 hours.
    """
    logger.info("Checking for stale databases")

    try:
        from skyspy.services import external_db

        external_db.update_databases_if_stale()

        return external_db.get_database_stats()

    except Exception as e:  # broad: Celery task top-level guard, retries on any failure
        logger.error(f"Failed to update stale databases: {e}")
        raise self.retry(exc=e, countdown=300)


@shared_task
@singleton_task(timeout=3600)
def load_opensky_database():
    """
    Load the OpenSky Network aircraft database.

    Runs on startup or when OpenSky data is needed.
    """
    if not getattr(settings, "OPENSKY_DB_ENABLED", True):
        logger.info("OpenSky database disabled in settings")
        return False

    try:
        from skyspy.services import external_db

        result = external_db.load_opensky_database(auto_download=True)

        if result:
            stats = external_db.get_database_stats()
            logger.info(f"OpenSky database loaded: {stats['opensky']}")

        return result

    except Exception as e:  # broad: Celery task top-level guard, must not crash the worker
        logger.error(f"Failed to load OpenSky database: {e}")
        return False


@shared_task(ignore_result=True)
@singleton_task(timeout=1800)
def load_cached_databases():
    """Load external aircraft DBs from cached files on disk (no download).

    Bootstraps a freshly-started worker so on-demand lookups (fetch_aircraft_info)
    immediately have owner/manufacturer/LE data, instead of waiting for the daily
    4 AM sync. ``auto_download=False`` keeps it fast and network-free; missing
    files are a no-op (the scheduled sync downloads them). Enqueued from the
    worker_ready signal — see skyspy/celery.py.
    """
    try:
        from skyspy.services import external_db

        external_db.init_databases(auto_download=False)
        stats = external_db.get_database_stats()
        logger.info(f"Loaded cached external databases on startup: {stats}")
        return stats
    except Exception as e:  # broad: Celery task top-level guard, must not crash the worker
        logger.error(f"Failed to load cached databases: {e}")
        return None


@shared_task(bind=True, max_retries=2, ignore_result=True)
def fetch_aircraft_info_batch(self, icao_list: list):
    """
    Batch fetch aircraft info for multiple ICAOs.

    This reduces Celery task overhead compared to individual tasks.
    Used by process_new_aircraft_lookups for better efficiency.
    """
    from skyspy.models import AircraftInfo
    from skyspy.services import external_db

    if not icao_list:
        return {"processed": 0}

    # Limit batch size
    icao_list = icao_list[:50]

    # Check which ICAOs we already have valid info for
    existing = set(
        AircraftInfo.objects.filter(icao_hex__in=[i.upper() for i in icao_list], fetch_failed=False).values_list(
            "icao_hex", flat=True
        )
    )

    to_lookup = [icao for icao in icao_list if icao.upper() not in existing]

    processed = 0
    skipped_unloaded = 0
    dbs_loaded = external_db.is_any_loaded()
    photo_icaos: list[str] = []
    for icao in to_lookup:
        try:
            # Use the existing fetch_aircraft_info logic inline
            icao = icao.upper().strip()
            data = external_db.lookup_all(icao)

            if data:
                AircraftInfo.objects.update_or_create(
                    icao_hex=icao,
                    defaults=_aircraft_info_defaults(icao, data),
                )
                processed += 1
                # Collect for a single batched photo dispatch after the loop
                # instead of one fetch_aircraft_photos.delay() per hex (which
                # turned this 1 batch task into up to 51 tasks).
                photo_icaos.append(icao)
            elif not dbs_loaded:
                # The in-memory databases are not loaded in this process yet
                # (worker just restarted, or the files were never downloaded), so
                # an empty lookup says nothing about the airframe. Stamping it
                # fetch_failed here hid it from enrichment until the 24h retry
                # sweep — leave it untouched so a later pass can resolve it.
                skipped_unloaded += 1
            else:
                # Mark as failed
                AircraftInfo.objects.update_or_create(
                    icao_hex=icao,
                    defaults={
                        "fetch_failed": True,
                        "source": "failed",
                    },
                )
        except (DatabaseError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OSError) as e:
            logger.debug(f"Batch lookup failed for {icao}: {e}")

    if skipped_unloaded:
        logger.info(f"Skipped {skipped_unloaded} aircraft lookups: external databases not loaded yet")

    # One batched photo dispatch (rate-limited inside batch_fetch_aircraft_photos)
    # instead of a per-hex .delay() fan-out.
    _trigger_batch_photo_fetch_if_enabled(photo_icaos)

    logger.debug(f"Batch processed {processed} aircraft info lookups")
    return {"processed": processed, "total": len(to_lookup)}


@shared_task
def fetch_aircraft_info(icao_hex: str, force: bool = False):
    """
    Fetch aircraft info from external databases.

    Tries multiple sources:
    1. In-memory databases (ADSBX, tar1090, FAA, OpenSky)
    2. HexDB API
    3. adsb.lol API

    Also triggers photo fetch if PHOTO_AUTO_DOWNLOAD is enabled.

    ``force=True`` (used by refresh_stale_aircraft_info) re-resolves a row even
    when it is already fully enriched. A forced refresh never downgrades a good
    row: if nothing resolves, the row is only touched (updated_at) and kept.
    """
    icao = icao_hex.upper().strip()
    logger.debug(f"Fetching aircraft info for {icao}")

    try:
        from skyspy.models import AircraftInfo
        from skyspy.services import aircraft_info as aircraft_info_service
        from skyspy.services import external_db

        # Skip only when the row is fully enriched: identity present AND the
        # ownership/LE analysis has run (owner_type set, or no owner to analyze).
        # A partial row (e.g. saved by the bulk/map path without analysis) falls
        # through and gets re-resolved so the LE badge fills in.
        existing = None
        try:
            existing = AircraftInfo.objects.get(icao_hex=icao)
            fully_enriched = (
                not existing.fetch_failed
                and existing.manufacturer
                and existing.model
                and (existing.owner_type or not existing.owner)
            )
            if fully_enriched and not force:
                if not existing.photo_url:
                    _trigger_photo_fetch_if_enabled(icao)
                return
        except AircraftInfo.DoesNotExist:
            pass

        # In-memory databases first (FAA now carries manufacturer/model via the
        # ACFTREF join). This path runs the full ownership/LE analysis in
        # _aircraft_info_defaults using FAA's owner/city/state + rotorcraft hint.
        data = external_db.lookup_all(icao)

        if data:
            # FAA can still lack manufacturer/model (non-US, or an ACFTREF gap).
            # Gap-fill ONLY the aircraft-type identity from the external-API path
            # (HexDB etc.) — never owner/operator, which FAA owns authoritatively.
            if not data.get("manufacturer") or not data.get("model"):
                ext = aircraft_info_service._fetch_from_external_apis(icao)
                if ext:
                    for field in ("manufacturer", "model", "type_code", "type_name"):
                        if not data.get(field) and ext.get(field):
                            data[field] = ext[field]
                    sources = list(data.get("sources") or [])
                    for src in ext.get("sources", []):
                        if src not in sources:
                            sources.append(src)
                    data["sources"] = sources

            AircraftInfo.objects.update_or_create(
                icao_hex=icao,
                defaults=_keep_existing_identity(_aircraft_info_defaults(icao, data), existing),
            )
            logger.debug(f"Got info for {icao} from in-memory databases: {data.get('sources', [])}")
            _trigger_photo_fetch_if_enabled(icao)
            return

        # No local record at all (e.g. a non-US hex with no FAA/OpenSky entry):
        # fall back to the external-API sources, still routed through
        # _aircraft_info_defaults so the ownership/LE analysis runs on it too.
        ext = aircraft_info_service._fetch_from_external_apis(icao)
        if ext:
            AircraftInfo.objects.update_or_create(
                icao_hex=icao,
                defaults=_keep_existing_identity(_aircraft_info_defaults(icao, ext), existing),
            )
            logger.debug(f"Got info for {icao} from external APIs: {ext.get('sources', [])}")
            _trigger_photo_fetch_if_enabled(icao)
            return

        # A forced refresh of a row that is already good must not be downgraded
        # to "failed" just because the sources are unreachable right now (or the
        # in-memory databases are not loaded in this process). Touch it so the
        # stale sweep moves on to other rows, and keep the data.
        if existing is not None and not existing.fetch_failed:
            from django.utils import timezone

            AircraftInfo.objects.filter(pk=existing.pk).update(updated_at=timezone.now())
            return

        # Mark as failed if all sources failed
        AircraftInfo.objects.update_or_create(
            icao_hex=icao,
            defaults={
                "fetch_failed": True,
                "source": "failed",
            },
        )

        # Broadcast the lookup failure
        broadcast_airframe_error(
            icao, "All aircraft info sources failed", sources_tried=["in-memory", "hexdb", "adsb.lol"]
        )
        logger.debug(f"All sources failed for {icao}")

    except Exception as e:  # broad: Celery task top-level guard, reports any failure to clients
        logger.error(f"Error fetching aircraft info for {icao}: {e}")
        broadcast_airframe_error(icao, str(e), sources_tried=["error"])


def _photo_fetch_enabled() -> bool:
    """Whether automatic photo enrichment is enabled."""
    return getattr(settings, "PHOTO_AUTO_DOWNLOAD", False) and getattr(settings, "PHOTO_CACHE_ENABLED", False)


def _trigger_photo_fetch_if_enabled(icao: str):
    """Trigger photo fetch if PHOTO_AUTO_DOWNLOAD is enabled."""
    if not _photo_fetch_enabled():
        return

    try:
        fetch_aircraft_photos.delay(icao)
        logger.debug(f"Queued photo fetch for {icao}")
    except (ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
        logger.debug(f"Failed to queue photo fetch for {icao}: {e}")


def _trigger_batch_photo_fetch_if_enabled(icaos: list[str]):
    """Dispatch a single batched, rate-limited photo fetch for many hexes."""
    if not icaos or not _photo_fetch_enabled():
        return

    try:
        batch_fetch_aircraft_photos.delay(icaos)
        logger.debug(f"Queued batched photo fetch for {len(icaos)} aircraft")
    except (ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
        logger.debug(f"Failed to queue batched photo fetch: {e}")


@shared_task
def fetch_route_info(callsign: str):
    """
    Fetch route information for a callsign from adsb.im.
    """
    try:
        from skyspy.services import external_db

        route = external_db.fetch_route(callsign)
        if route:
            logger.debug(f"Got route for {callsign}: {route}")
            return route
        return None

    except Exception as e:  # broad: Celery task top-level guard, returns None on any failure
        logger.error(f"Error fetching route for {callsign}: {e}")
        return None


# Refresh a stored route at most this often for an unchanged callsign.
ROUTE_REFRESH_SECONDS = 6 * 60 * 60


@shared_task(ignore_result=True)
def fetch_route_for_icao(icao_hex: str, callsign: str):
    """
    Resolve a callsign's origin/destination route and persist it on AircraftInfo.

    Route is per-flight (keyed by callsign), so we record which callsign the
    stored route belongs to and skip the network fetch while that callsign is
    unchanged and fresh. Triggered from the stream cold path where callsign is
    available (see aircraft_stream.process_new_aircraft_lookups).
    """
    try:
        from django.utils import timezone

        from skyspy.models import AircraftInfo
        from skyspy.services import external_db

        icao = (icao_hex or "").upper().strip().lstrip("~")
        cs = (callsign or "").upper().strip()
        if not icao or not cs:
            return

        info = AircraftInfo.objects.filter(icao_hex=icao).first()
        # Skip if we already have a fresh route for this exact callsign.
        if info and info.route_callsign == cs and info.route_data and info.route_fetched_at:
            age = (timezone.now() - info.route_fetched_at).total_seconds()
            if age < ROUTE_REFRESH_SECONDS:
                return

        route = external_db.fetch_route(cs)
        if not route:
            return

        AircraftInfo.objects.update_or_create(
            icao_hex=icao,
            defaults={
                "route_data": route,
                "route_callsign": cs,
                "route_fetched_at": timezone.now(),
            },
        )
        logger.debug(
            f"Stored route for {icao} ({cs}): {route.get('origin', {}).get('icao')} -> "
            f"{route.get('destination', {}).get('icao')}"
        )

    except Exception as e:  # broad: Celery task top-level guard, route enrichment is best-effort
        logger.debug(f"Error storing route for {icao_hex}/{callsign}: {e}")


@shared_task
def _planespotters_photo(icao: str, lookup_url: str) -> tuple[str | None, str | None, str | None]:
    """
    Query a single Planespotters photo endpoint (hex- or registration-keyed) and
    persist the resolved URLs onto the AircraftInfo record.

    Returns ``(photo_url, thumbnail_url, photo_page_link)`` — all ``None`` when no
    photo is found or the request fails.
    """
    from skyspy.models import AircraftInfo

    try:
        # Planespotters 403s any request whose UA lacks a contact URL/email.
        ua = getattr(settings, "PHOTO_PLANESPOTTERS_USER_AGENT", "skyspy/2.6 (+https://github.com/skyspy/skyspy)")
        response = httpx.get(lookup_url, timeout=10.0, headers={"User-Agent": ua})
        if response.status_code != 200:
            return None, None, None
        photos = response.json().get("photos")
        if not photos:
            return None, None, None
        photo = photos[0]
        # Priority: thumbnail_large (~800px, good quality) > thumbnail for display.
        large_thumb = photo.get("thumbnail_large", {})
        small_thumb = photo.get("thumbnail", {})
        photo_url = large_thumb.get("src") if isinstance(large_thumb, dict) else None
        thumbnail_url = small_thumb.get("src") if isinstance(small_thumb, dict) else None
        photo_page_link = photo.get("link")
        if photo_url:
            AircraftInfo.objects.filter(icao_hex=icao).update(
                photo_url=photo_url,
                photo_thumbnail_url=thumbnail_url,
                photo_page_link=photo_page_link,
                photo_source="planespotters.net",
                photo_photographer=photo.get("photographer"),
            )
        return photo_url, thumbnail_url, photo_page_link
    except (DatabaseError, httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as e:
        logger.debug(f"Planespotters photo check failed for {icao} ({lookup_url}): {e}")
        return None, None, None


def _airport_data_photo(icao: str, param: str, value: str) -> tuple[str | None, str | None, str | None]:
    """
    Query airport-data.com's ac_thumb.json (the community photo DB many ADS-B
    tools use) by Mode-S hex (``param='m'``) or registration (``param='r'``) and
    persist the resolved URLs onto the AircraftInfo record.

    Returns ``(photo_url, thumbnail_url, photo_page_link)`` — all ``None`` when no
    photo is found or the request fails.
    """
    from skyspy.models import AircraftInfo

    try:
        # No www. — the www subdomain serves a cert that doesn't match its host,
        # so httpx raises an SSL error and the whole fallback silently dies.
        url = f"https://airport-data.com/api/ac_thumb.json?{param}={value}&n=1"
        response = httpx.get(url, timeout=10.0, headers={"User-Agent": "skyspy/1.0"})
        if response.status_code != 200:
            return None, None, None
        payload = response.json()
        rows = payload.get("data") if isinstance(payload, dict) else None
        if not rows:
            return None, None, None
        row = rows[0]
        thumb = row.get("image")
        if not thumb:
            return None, None, None
        page_link = row.get("link")
        # The full-size image lives on a DIFFERENT host, keyed by the numeric photo
        # id from the link (…/aircraft/photo/<ID>): https://image.airport-data.com/
        # aircraft/<ID>.jpg. Stripping /thumbnails from the thumb path 404s. Fall
        # back to the thumbnail's own filename when the link is missing.
        photo_id = page_link.rstrip("/").split("/")[-1] if page_link else ""
        if not photo_id:
            photo_id = thumb.rsplit("/", 1)[-1].removesuffix(".jpg")
        full = f"https://image.airport-data.com/aircraft/{photo_id}.jpg" if photo_id else thumb
        AircraftInfo.objects.filter(icao_hex=icao).update(
            photo_url=full,
            photo_thumbnail_url=thumb,
            photo_page_link=page_link,
            photo_source="airport-data.com",
            photo_photographer=row.get("photographer"),
        )
        return full, thumb, page_link
    except (DatabaseError, httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as e:
        logger.debug(f"airport-data.com photo check failed for {icao} ({param}={value}): {e}")
        return None, None, None


def _flickr_photo(icao: str, registration: str) -> tuple[str | None, str | None, str | None]:
    """
    Last-resort GA fallback: query Flickr's keyless public photo feed by the tail
    number as a tag. Enthusiasts and owners post small-GA airframes here that the
    dedicated spotting DBs (Planespotters/airport-data/hexdb) never index.

    This is a *low-trust* source — the feed returns anything a user tagged with
    the string, so it's gated on a specific-enough registration by the caller and
    tried only after every curated source misses. ``media.m`` is a 240px thumb;
    swapping the ``_m`` size suffix for ``_b`` yields the 1024px version.

    Returns ``(photo_url, thumbnail_url, photo_page_link)`` — all ``None`` when no
    photo is found or the request fails.
    """
    from skyspy.models import AircraftInfo

    try:
        url = "https://www.flickr.com/services/feeds/photos_public.gne"
        params = {"tags": registration, "format": "json", "nojsoncallback": "1"}
        response = httpx.get(url, params=params, timeout=10.0, headers={"User-Agent": "skyspy/1.0"})
        if response.status_code != 200:
            return None, None, None
        items = (response.json() or {}).get("items") or []
        if not items:
            return None, None, None
        item = items[0]
        thumb = (item.get("media") or {}).get("m")
        if not thumb or not thumb.endswith("_m.jpg"):
            return None, None, None
        full = thumb[: -len("_m.jpg")] + "_b.jpg"
        page_link = item.get("link")
        # author looks like 'nobody@flickr.com ("Display Name")' — pull the name.
        author = item.get("author") or ""
        photographer = author.split('("', 1)[1].rstrip('")') if '("' in author else None
        AircraftInfo.objects.filter(icao_hex=icao).update(
            photo_url=full,
            photo_thumbnail_url=thumb,
            photo_page_link=page_link,
            photo_source="flickr",
            photo_photographer=photographer,
        )
        return full, thumb, page_link
    except (DatabaseError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, OSError) as e:
        logger.debug(f"Flickr photo check failed for {icao} ({registration}): {e}")
        return None, None, None


@shared_task
def fetch_aircraft_photos(
    icao_hex: str, photo_url: str = None, thumbnail_url: str = None, photo_page_link: str = None, force: bool = False
):
    """
    Background task to fetch and cache aircraft photos.

    Downloads from provided URLs or fetches new URLs if needed.
    Supports Planespotters page scraping for full-size images.
    """
    icao = icao_hex.upper().strip()
    logger.debug(f"Fetching photos for {icao}")

    try:
        from skyspy.models import AircraftInfo
        from skyspy.services.photo_cache import download_photo, get_photo_url, update_photo_paths

        # Check if we already have photos cached
        if not force:
            existing_photo = get_photo_url(icao, is_thumbnail=False, verify_exists=True)
            if existing_photo:
                logger.debug(f"Photos already cached for {icao}")
                return

        # If no URLs provided, try to get them from database or fetch from hexdb
        registration = None
        if not photo_url:
            try:
                info = AircraftInfo.objects.get(icao_hex=icao)
                photo_url = info.photo_url
                thumbnail_url = info.photo_thumbnail_url or thumbnail_url
                photo_page_link = info.photo_page_link or photo_page_link
                registration = (info.registration or "").strip() or None
            except AircraftInfo.DoesNotExist:
                pass

        # US GA airframes are the ones Planespotters lacks by hex, yet they're
        # indexed by tail on airport-data.com. If the DB has no registration
        # (FAA registry not loaded / row not enriched yet), derive the N-number
        # from the hex — it's a bijective mapping for the US block — so the reg
        # endpoints still fire instead of silently giving up.
        if not photo_url and not registration:
            from skyspy.services.nnumber import icao_to_n

            registration = icao_to_n(icao)

        # Try planespotters first (higher quality source). General-aviation
        # airframes are frequently absent from the hex index but present under
        # their registration, so fall back to the reg endpoint before hexdb.
        if not photo_url:
            lookup_urls = [f"https://api.planespotters.net/pub/photos/hex/{icao}"]
            if registration:
                lookup_urls.append(f"https://api.planespotters.net/pub/photos/reg/{registration}")
            for lookup_url in lookup_urls:
                photo_url, thumbnail_url, photo_page_link = _planespotters_photo(icao, lookup_url)
                if photo_url:
                    break

        # airport-data.com — broad community DB; try Mode-S hex then registration.
        # Covers many airframes (incl. GA) that Planespotters lacks.
        if not photo_url:
            attempts = [("m", icao)]
            if registration:
                attempts.append(("r", registration))
            for param, value in attempts:
                photo_url, thumbnail_url, photo_page_link = _airport_data_photo(icao, param, value)
                if photo_url:
                    break

        # Fallback to hexdb.io if planespotters didn't work
        if not photo_url:
            try:
                hex_photo_url = f"https://hexdb.io/hex-image?hex={icao.lower()}"
                hex_thumb_url = f"https://hexdb.io/hex-image-thumb?hex={icao.lower()}"

                # Shared HEAD adds retry + breaker; only accepts image/* responses.
                if http_client.head_ok(hex_photo_url, source="hexdb", timeout=10.0, expected_content_type="image/"):
                    photo_url = hex_photo_url
                    thumbnail_url = hex_thumb_url

                    AircraftInfo.objects.filter(icao_hex=icao).update(
                        photo_url=photo_url, photo_thumbnail_url=thumbnail_url, photo_source="hexdb.io"
                    )
            except (DatabaseError, ValueError, KeyError, TypeError, OSError) as e:
                logger.debug(f"HexDB photo check failed for {icao}: {e}")

        # Last resort for small GA the curated DBs never index: Flickr's keyless
        # public feed, keyed on the tail number. Low-trust (fuzzy tag match), so
        # only fire on a specific-enough registration — short tails like "N44"
        # would match unrelated photos.
        if not photo_url and registration and len(registration) >= 5:
            photo_url, thumbnail_url, photo_page_link = _flickr_photo(icao, registration)

        # Download photos if we have URLs
        if photo_url:
            photo_path = download_photo(
                photo_url, icao, is_thumbnail=False, photo_page_link=photo_page_link, force=force
            )
            thumb_path = None
            if thumbnail_url:
                thumb_path = download_photo(thumbnail_url, icao, is_thumbnail=True)

            if photo_path or thumb_path:
                update_photo_paths(icao, photo_path, thumb_path)
                logger.info(f"Cached photos for {icao}")
        else:
            logger.debug(f"No photo sources found for {icao}")

    except Exception as e:  # broad: Celery task top-level guard, must not crash the worker
        logger.error(f"Error fetching photos for {icao}: {e}")


@shared_task
def upgrade_aircraft_photo(icao_hex: str):
    """
    Background task to upgrade a low-res photo to higher resolution.

    Fetches fresh photo URLs from hexdb.io or planespotters
    and re-caches if a better version is available.
    """
    icao = icao_hex.upper().strip()
    logger.debug(f"Attempting photo upgrade for {icao}")

    try:
        from skyspy.models import AircraftInfo
        from skyspy.services.photo_cache import download_photo, update_photo_paths

        # Get current photo info
        try:
            info = AircraftInfo.objects.get(icao_hex=icao)
        except AircraftInfo.DoesNotExist:
            logger.debug(f"No aircraft info for {icao}, skipping upgrade")
            return

        old_photo_url = info.photo_url
        old_thumb_url = info.photo_thumbnail_url
        photo_page_link = info.photo_page_link
        photo_source = info.photo_source

        new_photo_url = None
        new_thumb_url = None

        # Try hexdb.io first (provides full-size images)
        try:
            hex_photo_url = f"https://hexdb.io/hex-image?hex={icao.lower()}"
            hex_thumb_url = f"https://hexdb.io/hex-image-thumb?hex={icao.lower()}"

            if http_client.head_ok(hex_photo_url, source="hexdb", timeout=10.0, expected_content_type="image/"):
                new_photo_url = hex_photo_url
                new_thumb_url = hex_thumb_url
                photo_page_link = None  # hexdb provides direct URLs
                logger.info(f"Found hexdb.io photo for {icao}, upgrading")
        except (ValueError, KeyError, TypeError, OSError) as e:
            logger.debug(f"HexDB photo check failed for {icao}: {e}")

        # If no hexdb photo and we have a planespotters URL without page link, get page link
        if (
            not new_photo_url
            and not photo_page_link
            and old_photo_url
            and ("plnspttrs.net" in old_photo_url or photo_source == "planespotters.net")
        ):
            try:
                ps_url = f"https://api.planespotters.net/pub/photos/hex/{icao}"
                # Planespotters 403s a UA without a contact URL/email.
                ps_ua = getattr(
                    settings, "PHOTO_PLANESPOTTERS_USER_AGENT", "skyspy/2.6 (+https://github.com/skyspy/skyspy)"
                )
                response = httpx.get(ps_url, timeout=10.0, headers={"User-Agent": ps_ua})
                if response.status_code == 200:
                    data = response.json()
                    if data.get("photos"):
                        photo = data["photos"][0]
                        photo_page_link = photo.get("link")
                        if photo_page_link:
                            info.photo_page_link = photo_page_link
                            info.save(update_fields=["photo_page_link"])
                            logger.info(f"Got page link for {icao}: {photo_page_link}")
            except (DatabaseError, httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as e:
                logger.debug(f"Planespotters API failed for {icao}: {e}")

        # Update if we found a better URL
        if new_photo_url and new_photo_url != old_photo_url:
            # Update database
            info.photo_url = new_photo_url
            info.photo_thumbnail_url = new_thumb_url
            info.photo_local_path = None
            info.photo_thumbnail_local_path = None
            info.photo_source = "hexdb.io"
            info.save(
                update_fields=[
                    "photo_url",
                    "photo_thumbnail_url",
                    "photo_local_path",
                    "photo_thumbnail_local_path",
                    "photo_source",
                ]
            )

            # Download new photos
            photo_path = download_photo(
                new_photo_url, icao, is_thumbnail=False, photo_page_link=photo_page_link, force=True
            )
            thumb_path = None
            if new_thumb_url:
                thumb_path = download_photo(new_thumb_url, icao, is_thumbnail=True, force=True)

            if photo_path or thumb_path:
                update_photo_paths(icao, photo_path, thumb_path)
                logger.info(f"Upgraded and cached photo for {icao}")

        elif photo_page_link and old_photo_url:
            # Clear old cached path and re-download with scraping
            info.photo_local_path = None
            info.save(update_fields=["photo_local_path"])

            photo_path = download_photo(
                old_photo_url, icao, is_thumbnail=False, photo_page_link=photo_page_link, force=True
            )
            thumb_path = None
            if old_thumb_url:
                thumb_path = download_photo(old_thumb_url, icao, is_thumbnail=True)

            if photo_path or thumb_path:
                update_photo_paths(icao, photo_path, thumb_path)
                logger.info(f"Upgraded photo via scraping for {icao}")

    except Exception as e:  # broad: Celery task top-level guard, must not crash the worker
        logger.error(f"Error upgrading photo for {icao}: {e}")


@shared_task
def batch_fetch_aircraft_photos(icao_list: list):
    """
    Batch fetch photos for multiple aircraft.

    Queues individual fetch_aircraft_photos tasks with rate limiting.
    """
    import time

    logger.info(f"Batch fetching photos for {len(icao_list)} aircraft")

    for icao in icao_list[:50]:  # Limit batch size
        try:
            fetch_aircraft_photos.delay(icao)
            time.sleep(0.5)  # Rate limit to avoid hammering APIs
        except (ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
            logger.error(f"Error queuing photo fetch for {icao}: {e}")


@shared_task
@singleton_task(timeout=3600)
def refresh_stale_aircraft_info(max_age_days: int = 7, batch_size: int = 100):
    """
    Refresh aircraft info records that are older than max_age_days.

    Also retries records that previously failed lookup after 24 hours.
    Runs daily to keep aircraft info cache fresh.
    """
    from datetime import timedelta

    from django.utils import timezone

    from skyspy.models import AircraftInfo

    logger.info(f"Refreshing stale aircraft info (older than {max_age_days} days)")

    try:
        cutoff = timezone.now() - timedelta(days=max_age_days)
        retry_cutoff = timezone.now() - timedelta(hours=24)

        # Get stale records (successful lookups older than max_age_days)
        # Oldest first, and materialized: an unordered slice re-selected the same
        # arbitrary rows every day.
        stale_records = list(
            AircraftInfo.objects.filter(updated_at__lt=cutoff, fetch_failed=False)
            .order_by("updated_at")
            .values_list("icao_hex", flat=True)[:batch_size]
        )

        # Get failed records ready for retry (failed more than 24 hours ago)
        retry_records = list(
            AircraftInfo.objects.filter(updated_at__lt=retry_cutoff, fetch_failed=True)
            .order_by("updated_at")
            .values_list("icao_hex", flat=True)[:batch_size]
        )

        refreshed = 0
        retried = 0

        # Queue refresh for stale records
        for icao in stale_records:
            try:
                # force=True: fetch_aircraft_info returns early for a fully
                # enriched row WITHOUT touching updated_at, so without it this
                # task queued the same rows forever and refreshed nothing.
                fetch_aircraft_info.delay(icao, force=True)
                refreshed += 1
            except (ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
                logger.warning(f"Failed to queue refresh for {icao}: {e}")

        # Queue retry for failed records
        for icao in retry_records:
            try:
                # Delete the failed record so fetch_aircraft_info will re-fetch
                AircraftInfo.objects.filter(icao_hex=icao, fetch_failed=True).delete()
                fetch_aircraft_info.delay(icao)
                retried += 1
            except (DatabaseError, ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
                logger.warning(f"Failed to queue retry for {icao}: {e}")

        logger.info(f"Queued {refreshed} stale + {retried} retry aircraft info lookups")
        return {"refreshed": refreshed, "retried": retried}

    except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
        logger.error(f"Error refreshing stale aircraft info: {e}")
        return {"error": str(e)}


@shared_task
@singleton_task(timeout=3600)
def batch_upgrade_aircraft_photos(batch_size: int = 50):
    """
    Batch upgrade photos for aircraft that might have better images available.

    Targets aircraft with:
    - Photos from planespotters but possibly better ones from hexdb
    - Photos without local cache
    - Old photos that might have better versions

    Runs daily to improve photo quality over time.
    """
    import time

    from django.db.models import Q

    from skyspy.models import AircraftInfo

    logger.info("Starting batch photo upgrade")

    try:
        # Get aircraft with photos from planespotters that might have hexdb alternatives
        candidates = (
            AircraftInfo.objects.filter(
                Q(photo_source="planespotters.net") | Q(photo_url__isnull=False, photo_local_path__isnull=True)
            )
            .exclude(photo_url__isnull=True)
            .values_list("icao_hex", flat=True)[:batch_size]
        )

        upgraded = 0
        for icao in candidates:
            try:
                upgrade_aircraft_photo.delay(icao)
                upgraded += 1
                time.sleep(0.5)  # Rate limit
            except (ConnectionError, OSError, RuntimeError, KombuOperationalError) as e:
                logger.warning(f"Failed to queue photo upgrade for {icao}: {e}")

        logger.info(f"Queued {upgraded} aircraft for photo upgrade")
        return {"queued": upgraded}

    except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
        logger.error(f"Error in batch photo upgrade: {e}")
        return {"error": str(e)}


@shared_task
@singleton_task(timeout=3600)
def cleanup_orphan_aircraft_info(days_without_sighting: int = 30):
    """
    Clean up AircraftInfo records for aircraft not seen in a long time.

    Removes records for aircraft that:
    - Haven't been sighted in days_without_sighting days
    - Have fetch_failed=True
    - Don't have cached photos

    This helps keep the database size manageable.
    Runs weekly.
    """
    from datetime import timedelta

    from django.utils import timezone

    from skyspy.models import AircraftInfo, AircraftSighting

    logger.info(f"Cleaning up orphan aircraft info (not seen in {days_without_sighting} days)")

    try:
        cutoff = timezone.now() - timedelta(days=days_without_sighting)

        # Get ICAO codes of aircraft seen recently
        recent_icaos = set(
            AircraftSighting.objects.filter(timestamp__gte=cutoff).values_list("icao_hex", flat=True).distinct()
        )

        # Delete failed lookups for aircraft not seen recently
        deleted_failed, _ = AircraftInfo.objects.filter(fetch_failed=True).exclude(icao_hex__in=recent_icaos).delete()

        # Delete old records without photos for aircraft not seen recently
        deleted_no_photo, _ = (
            AircraftInfo.objects.filter(photo_url__isnull=True, updated_at__lt=cutoff)
            .exclude(icao_hex__in=recent_icaos)
            .delete()
        )

        total_deleted = deleted_failed + deleted_no_photo
        logger.info(
            f"Cleaned up {total_deleted} orphan aircraft info records "
            f"({deleted_failed} failed, {deleted_no_photo} without photos)"
        )

        return {"deleted_failed": deleted_failed, "deleted_no_photo": deleted_no_photo, "total_deleted": total_deleted}

    except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
        logger.error(f"Error cleaning up orphan aircraft info: {e}")
        return {"error": str(e)}


@shared_task
def update_cached_photo_set():
    """
    Update Redis set of cached photo ICAOs.

    This allows the serializer to check photo existence via cache
    instead of filesystem operations, significantly improving performance
    when serializing many aircraft.

    Should be run periodically (e.g., every 5 minutes).
    """
    from pathlib import Path

    from django.core.cache import cache

    if not getattr(settings, "PHOTO_CACHE_ENABLED", False):
        return {"cached": 0, "enabled": False}

    if getattr(settings, "S3_ENABLED", False):
        # Build the Redis existence set by listing the S3 prefix once, so
        # per-view existence checks become an O(1) Redis lookup instead of a
        # live Wasabi HEAD round-trip (~40-260ms each).
        icaos: set[str] = set()
        thumbs: set[str] = set()
        try:
            from skyspy.services.storage import _get_s3_client

            client = _get_s3_client()
            if not client:
                return {"cached": 0, "s3_mode": True, "no_client": True}

            prefix = settings.S3_PREFIX.strip("/") + "/"
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=settings.S3_BUCKET, Prefix=prefix):
                for obj in page.get("Contents", []):
                    key = obj.get("Key", "")
                    if not key.endswith(".jpg") or obj.get("Size", 0) <= 0:
                        continue
                    name = key[len(prefix) :].removesuffix(".jpg").upper()
                    if name.endswith("_THUMB"):
                        thumbs.add(name.removesuffix("_THUMB"))
                    else:
                        icaos.add(name)

            cache.set("cached_photo_icaos", icaos, timeout=600)
            cache.set("cached_photo_thumb_icaos", thumbs, timeout=600)
            logger.info(f"Updated S3 cached photo set: {len(icaos)} photos, {len(thumbs)} thumbnails")
            return {"cached": len(icaos), "thumbnails": len(thumbs), "s3_mode": True}
        except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
            logger.error(f"Error updating S3 cached photo set: {e}")
            return {"error": str(e), "s3_mode": True}

    cache_dir = Path(getattr(settings, "PHOTO_CACHE_DIR", "/tmp/photo_cache"))  # nosec B108
    if not cache_dir.exists():
        cache.set("cached_photo_icaos", [], timeout=600)
        return {"cached": 0, "dir_missing": True}

    icaos = set()
    thumbs = set()

    try:
        for photo in cache_dir.glob("*.jpg"):
            name = photo.stem.upper()
            # Skip thumbnails for the main photo list
            if "_thumb" in name.lower():
                # Track thumbs separately
                thumbs.add(name.replace("_THUMB", ""))
            else:
                # Verify file is not empty
                if photo.stat().st_size > 0:
                    icaos.add(name)

        # Store both main photos and thumbnails as sets for O(1) lookup
        cache.set("cached_photo_icaos", icaos, timeout=600)
        cache.set("cached_photo_thumb_icaos", thumbs, timeout=600)

        logger.info(f"Updated cached photo set: {len(icaos)} photos, {len(thumbs)} thumbnails")
        return {"cached": len(icaos), "thumbnails": len(thumbs)}

    except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
        logger.error(f"Error updating cached photo set: {e}")
        return {"error": str(e)}


@shared_task
def get_aircraft_info_stats():
    """
    Get statistics about the aircraft info cache.

    Returns counts by source, photo status, etc.
    """
    from django.db.models import Count

    from skyspy.models import AircraftInfo

    try:
        total = AircraftInfo.objects.count()
        with_photos = AircraftInfo.objects.filter(photo_url__isnull=False).exclude(photo_url="").count()
        with_local_photos = AircraftInfo.objects.filter(photo_local_path__isnull=False).count()
        failed = AircraftInfo.objects.filter(fetch_failed=True).count()
        military = AircraftInfo.objects.filter(is_military=True).count()

        # By source
        by_source = dict(
            AircraftInfo.objects.exclude(source__isnull=True)
            .exclude(source="")
            .values("source")
            .annotate(count=Count("id"))
            .values_list("source", "count")
        )

        # By photo source
        by_photo_source = dict(
            AircraftInfo.objects.exclude(photo_source__isnull=True)
            .exclude(photo_source="")
            .values("photo_source")
            .annotate(count=Count("id"))
            .values_list("photo_source", "count")
        )

        return {
            "total": total,
            "with_photos": with_photos,
            "with_local_photos": with_local_photos,
            "failed_lookups": failed,
            "military": military,
            "by_source": by_source,
            "by_photo_source": by_photo_source,
        }

    except Exception as e:  # broad: Celery task top-level guard, returns error dict on any failure
        logger.error(f"Error getting aircraft info stats: {e}")
        return {"error": str(e)}
