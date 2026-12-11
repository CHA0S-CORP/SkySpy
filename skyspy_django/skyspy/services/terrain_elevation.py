"""
Terrain elevation service using SRTM data.

Provides terrain elevation lookups for MSAW (Minimum Safe Altitude Warning).
SRTM data is 3 arc-second resolution (~90m), free from NASA.
"""

import gzip
import logging
import math
import os
import struct
from pathlib import Path

import httpx
from django.conf import settings
from django.core.cache import cache
from tenacity import retry, retry_if_exception, stop_after_attempt, wait_exponential

logger = logging.getLogger(__name__)

# SRTM tile parameters
# Tiles come in two resolutions: 3601x3601 (1 arc-second, served by the skadi
# source below) and 1201x1201 (3 arc-second). The actual sample count is
# derived from the tile file size; SRTM_SAMPLES is only a fallback default.
SRTM_SAMPLES = 1201  # 3 arc-second resolution: 1201x1201 samples per tile
SRTM_ARC_SECONDS = 3
SRTM_NODATA = -32768

# SRTM data directory
SRTM_DATA_DIR = Path(getattr(settings, "SRTM_DATA_DIR", os.path.join(settings.BASE_DIR, "data", "srtm")))

# NASA SRTM download URL (AWS S3 mirror, no auth required)
SRTM_BASE_URL = "https://elevation-tiles-prod.s3.amazonaws.com/skadi"

# Cache TTLs
ELEVATION_CACHE_TTL = 86400  # 24 hours (terrain doesn't change)
GRID_CACHE_TTL = 3600  # 1 hour for grids


def _tile_filename(lat: int, lon: int) -> str:
    """Generate SRTM tile filename for a given integer lat/lon."""
    lat_prefix = "N" if lat >= 0 else "S"
    lon_prefix = "E" if lon >= 0 else "W"
    return f"{lat_prefix}{abs(lat):02d}{lon_prefix}{abs(lon):03d}.hgt"


def _tile_path(lat: int, lon: int) -> Path:
    """Get full path to an SRTM tile file."""
    return SRTM_DATA_DIR / _tile_filename(lat, lon)


def _tile_dir_name(lat: int, lon: int) -> str:
    """Get the S3 directory name for a tile."""
    lat_prefix = "N" if lat >= 0 else "S"
    return f"{lat_prefix}{abs(lat):02d}"


def _is_transient_http_error(exc: BaseException) -> bool:
    """Retry network/timeout errors and 5xx only; a 4xx will not succeed on re-send."""
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code >= 500
    return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))


# How long a failed tile download is remembered, so an unreachable mirror is not
# re-tried (3 attempts x 60s) for every single elevation point.
_TILE_FAILURE_TTL = 300


def _tile_failure_key(lat: int, lon: int) -> str:
    return f"terrain:tile_fail:{lat}:{lon}"


# reraise=True: without it tenacity raises RetryError once attempts are spent,
# which is not an httpx.HTTPError and escaped _read_tile's handler — an SRTM
# mirror outage then 500'd the elevation endpoint instead of returning 0/unknown.
@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=2, max=30),
    retry=retry_if_exception(_is_transient_http_error),
    reraise=True,
)
def _download_tile(lat: int, lon: int) -> bool:
    """Download an SRTM tile from AWS S3 (public, no auth required)."""
    filename = _tile_filename(lat, lon)
    dir_name = _tile_dir_name(lat, lon)
    url = f"{SRTM_BASE_URL}/{dir_name}/{filename}.gz"

    tile_path = _tile_path(lat, lon)
    tile_path.parent.mkdir(parents=True, exist_ok=True)

    logger.info(f"Downloading SRTM tile: {filename} from {url}")

    with httpx.Client(timeout=60.0, follow_redirects=True) as client:
        response = client.get(url, headers={"User-Agent": "SkySpyAPI/2.6 (terrain-elevation)"})

        if response.status_code == 404:
            # Tile doesn't exist (ocean area)
            logger.info(f"SRTM tile not available (ocean?): {filename}")
            # Create an empty marker file so we don't retry
            marker = tile_path.with_suffix(".nodata")
            marker.touch()
            return False

        response.raise_for_status()

    # Decompress gzip data. Write to a temp file and rename so a concurrent
    # reader never sees a half-written tile.
    decompressed = gzip.decompress(response.content)

    tmp_path = tile_path.with_suffix(".hgt.part")
    tmp_path.write_bytes(decompressed)
    os.replace(tmp_path, tile_path)
    logger.info(f"Downloaded SRTM tile: {filename} ({len(decompressed)} bytes)")
    return True


def _ensure_tile(lat: int, lon: int) -> Path | None:
    """Path to the local SRTM tile, downloading it if needed. None if unavailable."""
    tile_path = _tile_path(lat, lon)

    # Check for nodata marker (ocean tile)
    if tile_path.with_suffix(".nodata").exists():
        return None

    if not tile_path.exists():
        if cache.get(_tile_failure_key(lat, lon)):
            return None  # a recent download attempt failed; don't hammer the mirror
        # Try to download
        try:
            if not _download_tile(lat, lon):
                return None
        except (httpx.HTTPError, OSError, EOFError, gzip.BadGzipFile) as e:
            logger.warning(f"Failed to download SRTM tile for ({lat}, {lon}): {e}")
            cache.set(_tile_failure_key(lat, lon), True, _TILE_FAILURE_TTL)
            return None

    return tile_path


def _read_tile(lat: int, lon: int) -> bytes | None:
    """Read a whole SRTM tile file into memory (~26MB for a 1 arc-second tile).

    Point lookups should use :func:`_elevation_from_tile_file`, which reads only
    the four samples it needs.
    """
    tile_path = _ensure_tile(lat, lon)
    if tile_path is None:
        return None
    try:
        return tile_path.read_bytes()
    except OSError as e:
        logger.error(f"Failed to read SRTM tile {tile_path}: {e}")
        return None


def _elevation_from_tile_file(tile_path: Path, lat: float, lon: float) -> int | None:
    """Elevation at a point reading only the two sample rows it needs from disk.

    get_elevation used to load the entire tile for every uncached point — a
    50x50 terrain grid meant up to 2500 full 26MB file reads.
    """
    try:
        size = tile_path.stat().st_size
        samples = math.isqrt(size // 2)
        if samples < 2 or samples * samples * 2 != size:
            # Unexpected layout: fall back to the whole-buffer path, which has
            # its own size heuristics.
            return _get_elevation_from_tile(tile_path.read_bytes(), lat, lon)

        row_int, col_int, frac_row, frac_col = _sample_position(samples, lat, lon)
        with open(tile_path, "rb") as fh:
            fh.seek((row_int * samples + col_int) * 2)
            top = fh.read(4)
            fh.seek(((row_int + 1) * samples + col_int) * 2)
            bottom = fh.read(4)
    except OSError as e:
        logger.error(f"Failed to read SRTM tile {tile_path}: {e}")
        return None
    if len(top) < 4 or len(bottom) < 4:
        return None
    z00, z01 = struct.unpack(">hh", top)
    z10, z11 = struct.unpack(">hh", bottom)
    return _interpolate_samples(z00, z01, z10, z11, frac_row, frac_col)


def _sample_position(samples: int, lat: float, lon: float) -> tuple[int, int, float, float]:
    """(row, col, frac_row, frac_col) of the cell containing a point in a tile."""
    frac_lat = lat - math.floor(lat)
    frac_lon = lon - math.floor(lon)
    # Row 0 is the top = highest latitude
    row = (samples - 1) * (1.0 - frac_lat)
    col = (samples - 1) * frac_lon
    row_int = max(0, min(int(row), samples - 2))
    col_int = max(0, min(int(col), samples - 2))
    return row_int, col_int, row - row_int, col - col_int


def _interpolate_samples(z00: int, z01: int, z10: int, z11: int, frac_row: float, frac_col: float) -> int:
    """Bilinear interpolation of four corner samples, tolerating SRTM nodata."""
    corners = [z00, z01, z10, z11]
    valid = [z for z in corners if z != SRTM_NODATA]
    if not valid:
        return 0  # Over water, assume sea level
    if len(valid) < 4:
        return int(sum(valid) / len(valid))
    z_top = z00 + (z01 - z00) * frac_col
    z_bot = z10 + (z11 - z10) * frac_col
    return int(round(z_top + (z_bot - z_top) * frac_row))


def _tile_sample_count(tile_data: bytes) -> int:
    """
    Derive the samples-per-axis for an SRTM tile from its file size.

    .hgt tiles are square grids of big-endian int16 values, so the axis
    length is sqrt(bytes / 2): 3601 for 1 arc-second, 1201 for 3 arc-second.
    """
    samples = math.isqrt(len(tile_data) // 2)
    if samples < 2 or samples * samples * 2 != len(tile_data):
        logger.warning(f"Unexpected SRTM tile size {len(tile_data)} bytes; assuming {SRTM_SAMPLES} samples")
        return SRTM_SAMPLES
    return samples


def _get_elevation_from_tile(tile_data: bytes, lat: float, lon: float) -> int | None:
    """Extract elevation from tile data using bilinear interpolation."""
    if tile_data is None:
        return None

    # Determine tile resolution from the data itself (1201 or 3601 samples)
    samples = _tile_sample_count(tile_data)

    row_int, col_int, frac_row, frac_col = _sample_position(samples, lat, lon)

    def read_sample(r, c):
        offset = (r * samples + c) * 2
        if offset + 2 > len(tile_data):
            return SRTM_NODATA
        return struct.unpack(">h", tile_data[offset : offset + 2])[0]

    return _interpolate_samples(
        read_sample(row_int, col_int),
        read_sample(row_int, col_int + 1),
        read_sample(row_int + 1, col_int),
        read_sample(row_int + 1, col_int + 1),
        frac_row,
        frac_col,
    )


def get_elevation(lat: float, lon: float) -> int:
    """
    Get terrain elevation in meters for a given lat/lon.

    Uses SRTM data with Redis caching.

    Args:
        lat: Latitude in decimal degrees
        lon: Longitude in decimal degrees

    Returns:
        Elevation in meters above sea level (0 for ocean/unknown)
    """
    # Round to ~90m precision (3 arc-seconds) for cache key
    lat_key = round(lat, 3)
    lon_key = round(lon, 3)
    cache_key = f"terrain:elev:{lat_key}:{lon_key}"

    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    tile_lat = int(math.floor(lat))
    tile_lon = int(math.floor(lon))

    tile_path = _ensure_tile(tile_lat, tile_lon)
    if tile_path is None:
        # Ocean tile (nodata marker) is a stable answer; a failed download is not
        # — cache that only briefly so the point heals once the mirror is back.
        known_ocean = _tile_path(tile_lat, tile_lon).with_suffix(".nodata").exists()
        cache.set(cache_key, 0, ELEVATION_CACHE_TTL if known_ocean else _TILE_FAILURE_TTL)
        return 0

    elevation = _elevation_from_tile_file(tile_path, lat, lon)
    if elevation is None:
        return 0  # unreadable tile: don't cache a bogus sea-level answer

    cache.set(cache_key, elevation, ELEVATION_CACHE_TTL)
    return elevation


def get_elevation_ft(lat: float, lon: float) -> int:
    """Get terrain elevation in feet."""
    meters = get_elevation(lat, lon)
    return int(round(meters * 3.28084))


def get_elevation_grid(north: float, south: float, east: float, west: float, resolution: int = 20) -> dict:
    """
    Get a grid of terrain elevations for a bounding box.

    Args:
        north: Northern latitude bound
        south: Southern latitude bound
        east: Eastern longitude bound
        west: Western longitude bound
        resolution: Grid points per axis (default 20x20)

    Returns:
        Dict with grid metadata and elevation data in feet
    """
    resolution = max(5, min(resolution, 50))  # Clamp 5-50

    # Build cache key
    cache_key = f"terrain:grid:{round(north, 2)}:{round(south, 2)}:{round(east, 2)}:{round(west, 2)}:{resolution}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    lat_step = (north - south) / (resolution - 1)
    lon_step = (east - west) / (resolution - 1)

    elevations = []
    for row in range(resolution):
        lat = north - row * lat_step
        row_data = []
        for col in range(resolution):
            lon = west + col * lon_step
            elev_m = get_elevation(lat, lon)
            row_data.append(int(round(elev_m * 3.28084)))  # Convert to feet
        elevations.append(row_data)

    result = {
        "bounds": {"north": north, "south": south, "east": east, "west": west},
        "resolution": resolution,
        "elevations": elevations,  # 2D array [row][col] in feet
        "unit": "ft",
    }

    cache.set(cache_key, result, GRID_CACHE_TTL)
    return result


def get_required_tiles(lat: float, lon: float, radius_nm: float = 100) -> list[tuple[int, int]]:
    """
    Calculate which SRTM tiles are needed for a given coverage area.

    Args:
        lat: Center latitude
        lon: Center longitude
        radius_nm: Coverage radius in nautical miles

    Returns:
        List of (lat, lon) integer tuples for required tiles
    """
    deg_radius = radius_nm / 60.0  # Rough conversion

    min_lat = int(math.floor(lat - deg_radius))
    max_lat = int(math.floor(lat + deg_radius))
    min_lon = int(math.floor(lon - deg_radius))
    max_lon = int(math.floor(lon + deg_radius))

    tiles = []
    for t_lat in range(min_lat, max_lat + 1):
        for t_lon in range(min_lon, max_lon + 1):
            tiles.append((t_lat, t_lon))

    return tiles


def get_tile_status() -> dict:
    """Get status of downloaded SRTM tiles."""
    if not SRTM_DATA_DIR.exists():
        return {"directory": str(SRTM_DATA_DIR), "exists": False, "tiles": 0, "nodata": 0, "size_mb": 0}

    hgt_files = list(SRTM_DATA_DIR.glob("*.hgt"))
    nodata_files = list(SRTM_DATA_DIR.glob("*.nodata"))
    total_size = sum(f.stat().st_size for f in hgt_files)

    return {
        "directory": str(SRTM_DATA_DIR),
        "exists": True,
        "tiles": len(hgt_files),
        "nodata": len(nodata_files),
        "size_mb": round(total_size / (1024 * 1024), 1),
    }
