"""
Photo caching service.

Downloads and caches aircraft photos to local filesystem or S3.

Storage backends:
- Local filesystem (default): /data/photos/
- S3/MinIO/Wasabi: s3://bucket/prefix/
"""

import logging
import re
import threading
import time
from pathlib import Path

import httpx
from django.conf import settings
from django.db import DatabaseError
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

from skyspy.models import AircraftInfo

logger = logging.getLogger(__name__)

# Pending downloads to prevent duplicates
_pending_downloads: set[str] = set()
_pending_lock = threading.Lock()

# S3 existence cache (thread-safe)
_s3_exists_cache: dict[str, tuple[bool, float]] = {}
_s3_exists_cache_lock = threading.Lock()
_S3_EXISTS_CACHE_TTL = 300  # 5 minutes

# Regex to extract Planespotters Photo ID
PLANESPOTTERS_ID_REGEX = re.compile(r"plnspttrs\.net/\d+/(\d+)_")

# Retry settings
MAX_RETRIES = 3
RETRY_DELAY = 0.5


# =============================================================================
# Retry Helpers for HTTP Requests
# =============================================================================


# Hard cap on one downloaded image. Photo URLs come from third-party APIs
# (planespotters/airport-data/hexdb/flickr/Wikimedia); nothing legitimate is near
# this, and without a cap a huge or endless response is buffered into memory and
# then written to the cache/S3.
MAX_PHOTO_BYTES = 20 * 1024 * 1024


class PhotoTooLargeError(ValueError):
    """A photo response exceeded MAX_PHOTO_BYTES (never retried)."""


def _content_length(headers) -> int | None:
    """Declared Content-Length as an int, or None when absent/garbled."""
    try:
        raw = headers.get("content-length")
        return int(raw) if raw is not None else None
    except (TypeError, ValueError):
        return None


def _is_wikimedia_url(url: str) -> bool:
    from urllib.parse import urlparse

    host = (urlparse(url).hostname or "").lower()
    return host.endswith((".wikimedia.org", ".wikipedia.org")) or host in ("wikimedia.org", "wikipedia.org")


def _is_retryable_photo_error(exc: BaseException) -> bool:
    """Retry network/timeout errors and 5xx responses, never other 4xx (401/403/404/429)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception(_is_retryable_photo_error),
    reraise=True,
)
def _http_get_with_retry(
    url: str,
    headers: dict,
    timeout: float = 15.0,
    follow_redirects: bool = True,
    max_bytes: int | None = None,
) -> httpx.Response:
    """HTTP GET with retry logic for photo downloads.

    With ``max_bytes`` the body is streamed and the download aborted with
    ``PhotoTooLargeError`` as soon as it exceeds the cap (or a declared
    Content-Length already does), so an oversized/hostile response is never
    buffered whole into memory. Not retried — a too-large file stays too large.
    """
    with httpx.Client(timeout=timeout) as client:
        if max_bytes is None:
            response = client.get(url, headers=headers, follow_redirects=follow_redirects)
            response.raise_for_status()
            return response
        with client.stream("GET", url, headers=headers, follow_redirects=follow_redirects) as response:
            response.raise_for_status()
            declared = _content_length(response.headers)
            if declared is not None and declared > max_bytes:
                raise PhotoTooLargeError(f"declared {declared} bytes > cap {max_bytes}")
            chunks, total = [], 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > max_bytes:
                    raise PhotoTooLargeError(f"body exceeded cap {max_bytes} bytes")
                chunks.append(chunk)
            # Rebuild a fully-read response (iter_bytes already decoded any
            # content-encoding, so only the content-type is carried over).
            return httpx.Response(
                response.status_code,
                headers={"content-type": response.headers.get("content-type", "")},
                content=b"".join(chunks),
                request=response.request,
            )


def get_cache_dir() -> Path:
    """Get and create cache directory."""
    cache_dir = Path(settings.PHOTO_CACHE_DIR)
    cache_dir.mkdir(parents=True, exist_ok=True)
    return cache_dir


def get_photo_path(icao_hex: str, is_thumbnail: bool = False) -> Path:
    """Get local path for cached photo."""
    cache_dir = get_cache_dir()
    suffix = "_thumb" if is_thumbnail else ""
    return cache_dir / f"{icao_hex.upper()}{suffix}.jpg"


def is_photo_cached(icao_hex: str, is_thumbnail: bool = False) -> bool:
    """True when the photo already exists in the cache (S3 object or local file)."""
    if not settings.PHOTO_CACHE_ENABLED:
        return False
    icao_hex = icao_hex.upper()
    if settings.S3_ENABLED:
        return _check_s3_photo_exists(icao_hex, is_thumbnail)
    path = get_photo_path(icao_hex, is_thumbnail)
    return path.exists() and path.stat().st_size > 0


def _get_s3_photo_key(icao_hex: str, is_thumbnail: bool = False) -> str:
    """Get S3 key for photo."""
    suffix = "_thumb" if is_thumbnail else ""
    prefix = settings.S3_PREFIX.strip("/")
    return f"{prefix}/{icao_hex.upper()}{suffix}.jpg"


def _get_s3_photo_url(icao_hex: str, is_thumbnail: bool = False) -> str:
    """Get public URL for S3 photo."""
    key = _get_s3_photo_key(icao_hex, is_thumbnail)

    if settings.S3_PUBLIC_URL:
        base = settings.S3_PUBLIC_URL.rstrip("/")
        prefix_with_slash = settings.S3_PREFIX.strip("/") + "/"
        if key.startswith(prefix_with_slash):
            key = key[len(prefix_with_slash) :]
        return f"{base}/{key}"

    if settings.S3_ENDPOINT_URL:
        endpoint = settings.S3_ENDPOINT_URL.rstrip("/")
        return f"{endpoint}/{settings.S3_BUCKET}/{key}"

    return f"https://{settings.S3_BUCKET}.s3.{settings.S3_REGION}.amazonaws.com/{key}"


def _check_redis_photo_set(icao_hex: str, is_thumbnail: bool = False) -> bool | None:
    """
    Fast-path existence check against the Redis `cached_photo_icaos` set
    (populated periodically by tasks.external_db.update_cached_photo_set).

    Returns True if the ICAO is present in the set, else None (unknown — the
    set may be stale/cold, so callers must fall back to a live HEAD).
    """
    set_key = "cached_photo_thumb_icaos" if is_thumbnail else "cached_photo_icaos"
    try:
        from django.core.cache import cache

        cached = cache.get(set_key)
    except (ConnectionError, OSError):
        return None
    if not cached:
        return None
    return True if icao_hex.upper() in cached else None


def _check_s3_photo_exists(icao_hex: str, is_thumbnail: bool = False) -> bool:
    """Check if photo exists in S3 with caching."""
    cache_key = f"{icao_hex}:{'thumb' if is_thumbnail else 'full'}"
    now = time.time()

    with _s3_exists_cache_lock:
        if cache_key in _s3_exists_cache:
            exists, cached_at = _s3_exists_cache[cache_key]
            if now - cached_at < _S3_EXISTS_CACHE_TTL:
                return exists

    # Redis fast-path: if the periodic set says the object exists, trust it and
    # skip the ~40-260ms Wasabi HEAD round-trip. A miss is inconclusive (cold/
    # stale set), so fall through to the live HEAD below.
    if _check_redis_photo_set(icao_hex, is_thumbnail):
        with _s3_exists_cache_lock:
            _s3_exists_cache[cache_key] = (True, now)
        return True

    key = _get_s3_photo_key(icao_hex, is_thumbnail)

    # Use storage module's check
    from skyspy.services.storage import _get_s3_client

    client = _get_s3_client()
    if not client:
        return False

    try:
        from botocore.exceptions import BotoCoreError, ClientError

        client.head_object(Bucket=settings.S3_BUCKET, Key=key)
        with _s3_exists_cache_lock:
            _s3_exists_cache[cache_key] = (True, now)
        return True
    except ClientError as e:
        error_code = e.response.get("Error", {}).get("Code", "")
        if error_code in ("404", "NoSuchKey"):
            with _s3_exists_cache_lock:
                _s3_exists_cache[cache_key] = (False, now)
        return False
    except (BotoCoreError, ConnectionError, OSError):
        return False


def _upload_photo_to_s3(data: bytes, icao_hex: str, is_thumbnail: bool = False) -> str | None:
    """Upload photo to S3 with retry logic."""
    key = _get_s3_photo_key(icao_hex, is_thumbnail)

    from skyspy.services.storage import _get_s3_client

    client = _get_s3_client()
    if not client:
        return None

    last_error = None
    for attempt in range(MAX_RETRIES):
        try:
            client.put_object(
                Bucket=settings.S3_BUCKET,
                Key=key,
                Body=data,
                ContentType="image/jpeg",
                CacheControl="max-age=31536000",  # 1 year cache
            )

            url = _get_s3_photo_url(icao_hex, is_thumbnail)
            logger.info(f"Uploaded photo to S3: {key}")

            # Update existence cache (thread-safe)
            cache_key = f"{icao_hex}:{'thumb' if is_thumbnail else 'full'}"
            with _s3_exists_cache_lock:
                _s3_exists_cache[cache_key] = (True, time.time())
            return url

        except Exception as e:  # broad: upload retry loop must tolerate any error (tested)
            last_error = e
            if attempt < MAX_RETRIES - 1:
                logger.warning(f"S3 upload attempt {attempt + 1} failed: {e}, retrying...")
                time.sleep(RETRY_DELAY * (attempt + 1))
            else:
                logger.error(f"S3 upload failed after {MAX_RETRIES} attempts: {last_error}")

    return None


def get_signed_photo_url(icao_hex: str, is_thumbnail: bool = False, expires_in: int = 3600) -> str | None:
    """Generate a signed URL for S3 photo access."""
    from skyspy.services.storage import _get_s3_client

    client = _get_s3_client()
    if not client:
        return None

    key = _get_s3_photo_key(icao_hex, is_thumbnail)

    try:
        url = client.generate_presigned_url(
            "get_object",
            Params={
                "Bucket": settings.S3_BUCKET,
                "Key": key,
            },
            ExpiresIn=expires_in,
        )
        return url
    except Exception as e:  # broad: signed-URL generation returns None on any error (tested)
        logger.error(f"Failed to generate signed URL for {icao_hex}: {e}")
        return None


def get_photo_bytes(icao_hex: str, is_thumbnail: bool = False) -> bytes | None:
    """Fetch cached photo bytes from S3 so they can be served through our own API.

    Lets the frontend always hit /api/v1/photos/<icao> (same-origin) instead of
    being redirected to a remote signed URL.
    """
    from skyspy.services.storage import _get_s3_client

    client = _get_s3_client()
    if not client:
        return None

    key = _get_s3_photo_key(icao_hex, is_thumbnail)
    try:
        from botocore.exceptions import BotoCoreError, ClientError

        response = client.get_object(Bucket=settings.S3_BUCKET, Key=key)
        return response["Body"].read()
    except (BotoCoreError, ClientError) as e:
        logger.warning(f"S3 photo fetch failed for {icao_hex}: {e}")
        return None


def get_photo_url(
    icao_hex: str, is_thumbnail: bool = False, signed: bool = True, verify_exists: bool = False
) -> str | None:
    """
    Get accessible URL for a cached photo.

    Args:
        icao_hex: Aircraft ICAO hex code
        is_thumbnail: Whether to get thumbnail URL
        signed: Whether to generate a signed URL for S3
        verify_exists: Whether to verify the S3 object exists

    Returns:
        Accessible URL for the photo, or None if not cached
    """
    icao_hex = icao_hex.upper()

    if settings.S3_ENABLED:
        if verify_exists and not _check_s3_photo_exists(icao_hex, is_thumbnail):
            return None

        if signed:
            return get_signed_photo_url(icao_hex, is_thumbnail)
        else:
            return _get_s3_photo_url(icao_hex, is_thumbnail)
    else:
        path = get_photo_path(icao_hex, is_thumbnail)
        if path.exists() and path.stat().st_size > 0:
            return str(path)
        return None


def _scrape_planespotters_full_size(page_url: str) -> str | None:
    """
    Scrape a Planespotters photo page to find the full-size image URL.

    Args:
        page_url: The photo page URL

    Returns:
        Full-size image URL if found, None otherwise
    """
    if not page_url or "planespotters.net/photo" not in page_url:
        return None

    try:
        logger.info(f"Scraping Planespotters page: {page_url}")

        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9",
            "Accept-Language": "en-US,en;q=0.9",
        }

        resp = _http_get_with_retry(page_url, headers, timeout=15.0)
        html = resp.text

        # Try to find original size URL (_o.jpg)
        original_match = re.search(r'https://cdn\.plnspttrs\.net/[^"\'<>\s]+_o\.jpg', html)
        if original_match:
            return original_match.group(0)

        # Fallback: large size (_l.jpg)
        large_match = re.search(r'https://cdn\.plnspttrs\.net/[^"\'<>\s]+_l\.jpg', html)
        if large_match:
            return large_match.group(0)

        logger.warning(f"No full-size URL found in page: {page_url}")

    except httpx.HTTPStatusError as e:
        logger.warning(f"HTTP {e.response.status_code} scraping {page_url}")
    except (httpx.HTTPError, ConnectionError, OSError) as e:
        logger.warning(f"Failed to scrape {page_url}: {e}")

    return None


def download_photo(
    url: str,
    icao_hex: str,
    is_thumbnail: bool = False,
    timeout: float = 15.0,
    photo_page_link: str | None = None,
    force: bool = False,
) -> str | None:
    """
    Download a photo and save to cache (local or S3).

    Args:
        url: Fallback URL if scraping fails
        icao_hex: Aircraft ICAO hex code
        is_thumbnail: Whether this is a thumbnail download
        timeout: Request timeout in seconds
        photo_page_link: Planespotters page URL to scrape for full-size
        force: If True, skip cache check and re-download

    Returns:
        Path/URL to cached file or None on failure
    """
    if not settings.PHOTO_CACHE_ENABLED:
        return None

    if not url:
        return None

    icao_hex = icao_hex.upper()
    cache_key = f"{icao_hex}:{'thumb' if is_thumbnail else 'full'}"

    # Prevent duplicate downloads
    with _pending_lock:
        if cache_key in _pending_downloads:
            return None
        _pending_downloads.add(cache_key)

    try:
        # Check if already cached
        if not force:
            if settings.S3_ENABLED:
                if _check_s3_photo_exists(icao_hex, is_thumbnail):
                    return _get_s3_photo_url(icao_hex, is_thumbnail)
            else:
                path = get_photo_path(icao_hex, is_thumbnail)
                if path.exists() and path.stat().st_size > 0:
                    return str(path)

        target_url = url

        # For full-size Planespotters photos, try to scrape the page
        if not is_thumbnail and photo_page_link:
            scraped_url = _scrape_planespotters_full_size(photo_page_link)
            if scraped_url:
                target_url = scraped_url

        logger.info(f"Downloading photo for {icao_hex}: {target_url}")

        # Build headers
        if "plnspttrs.net" in target_url or "planespotters.net" in target_url:
            headers = {
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
                "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                "Referer": "https://www.planespotters.net/",
            }
        elif _is_wikimedia_url(target_url):
            # Wikimedia's UA policy rejects generic/browser-like agents: it wants a
            # descriptive UA with contact info (same one web_search already sends).
            headers = {
                "User-Agent": getattr(settings, "WEB_SEARCH_USER_AGENT", "")
                or "skyspy/3 (+https://github.com/skyspy/skyspy)",
                "Accept": "image/*",
            }
        else:
            headers = {
                "User-Agent": "Mozilla/5.0 (compatible; ADS-B API/2.6)",
                "Accept": "image/*",
            }

        response = _http_get_with_retry(target_url, headers, timeout=timeout, max_bytes=MAX_PHOTO_BYTES)

        # Verify it's an image
        content_type = response.headers.get("content-type", "")
        if not content_type.startswith("image/"):
            logger.warning(f"Not an image ({content_type}): {target_url}")
            return None

        data = response.content
        if not isinstance(data, (bytes, bytearray)) or len(data) > MAX_PHOTO_BYTES:
            logger.warning(f"Photo for {icao_hex} rejected (missing or over {MAX_PHOTO_BYTES} bytes): {target_url}")
            return None

        # Save to S3 or local filesystem
        if settings.S3_ENABLED:
            result = _upload_photo_to_s3(data, icao_hex, is_thumbnail)
            if result:
                logger.info(f"Cached photo to S3 for {icao_hex}")
            return result
        else:
            path = get_photo_path(icao_hex, is_thumbnail)
            path.write_bytes(data)
            logger.info(f"Cached photo locally for {icao_hex}: {path}")
            return str(path)

    except PhotoTooLargeError as e:
        logger.warning(f"Photo for {icao_hex} too large, skipped: {e}")
        return None
    except httpx.TimeoutException:
        logger.warning(f"Timeout downloading photo for {icao_hex}")
        return None
    except httpx.HTTPStatusError as e:
        logger.warning(f"HTTP error downloading photo for {icao_hex}: {e.response.status_code}")
        return None
    except (httpx.HTTPError, ConnectionError, OSError) as e:
        logger.error(f"Error downloading photo for {icao_hex}: {e}")
        return None
    finally:
        with _pending_lock:
            _pending_downloads.discard(cache_key)


def cache_aircraft_photos(
    icao_hex: str,
    photo_url: str | None = None,
    thumbnail_url: str | None = None,
    photo_page_link: str | None = None,
    force: bool = False,
) -> tuple[str | None, str | None]:
    """
    Download and cache both full-size and thumbnail photos.

    Args:
        icao_hex: Aircraft ICAO hex code
        photo_url: URL to full-size photo
        thumbnail_url: URL to thumbnail photo
        photo_page_link: Optional Planespotters page URL to scrape
        force: If True, skip cache check and re-download

    Returns:
        Tuple of (photo_path_or_url, thumbnail_path_or_url)
    """
    if not settings.PHOTO_CACHE_ENABLED:
        return None, None

    icao_hex = icao_hex.upper()
    photo_path = None
    thumb_path = None

    # Download full-size photo
    if photo_url:
        result = download_photo(photo_url, icao_hex, is_thumbnail=False, photo_page_link=photo_page_link, force=force)
        if result:
            photo_path = result

    # Download thumbnail
    if thumbnail_url:
        result = download_photo(thumbnail_url, icao_hex, is_thumbnail=True)
        if result:
            thumb_path = result

    # Update database with local paths / S3 URLs
    if photo_path or thumb_path:
        update_photo_paths(icao_hex, photo_path, thumb_path)

    return photo_path, thumb_path


def update_photo_paths(icao_hex: str, photo_path: str | None = None, thumb_path: str | None = None):
    """Update database with cached photo paths (only the columns that changed)."""
    updates = {}
    if photo_path is not None:
        updates["photo_local_path"] = photo_path
    if thumb_path is not None:
        updates["photo_thumbnail_local_path"] = thumb_path
    if not updates:
        return
    try:
        AircraftInfo.objects.filter(icao_hex=icao_hex).update(**updates)
    except DatabaseError as e:
        logger.error(f"Error updating photo cache paths for {icao_hex}: {e}")


def get_cached_photo(icao_hex: str, thumbnail: bool = False) -> Path | None:
    """Get path to cached photo if it exists locally."""
    if settings.S3_ENABLED:
        return None

    path = get_photo_path(icao_hex, thumbnail)
    if path.exists() and path.stat().st_size > 0:
        return path
    return None


def get_cache_stats() -> dict:
    """Get statistics about the photo cache."""
    if settings.S3_ENABLED:
        return {
            "enabled": settings.PHOTO_CACHE_ENABLED,
            "storage": "s3",
            "bucket": settings.S3_BUCKET,
            "prefix": settings.S3_PREFIX,
            "region": settings.S3_REGION,
            "endpoint": settings.S3_ENDPOINT_URL,
            "public_url": settings.S3_PUBLIC_URL,
        }

    cache_dir = get_cache_dir()

    if not cache_dir.exists():
        return {
            "enabled": settings.PHOTO_CACHE_ENABLED,
            "storage": "local",
            "cache_dir": str(cache_dir),
            "total_photos": 0,
            "total_thumbnails": 0,
            "total_size_mb": 0,
        }

    all_jpgs = list(cache_dir.glob("*.jpg"))
    thumbnails = [f for f in all_jpgs if f.name.endswith("_thumb.jpg")]
    photos = [f for f in all_jpgs if not f.name.endswith("_thumb.jpg")]
    total_size = sum(f.stat().st_size for f in all_jpgs)

    return {
        "enabled": settings.PHOTO_CACHE_ENABLED,
        "storage": "local",
        "cache_dir": str(cache_dir),
        "total_photos": len(photos),
        "total_thumbnails": len(thumbnails),
        "total_size_mb": round(total_size / (1024 * 1024), 2),
    }
