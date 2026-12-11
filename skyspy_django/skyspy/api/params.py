"""Shared query-parameter parsing helpers for API views.

Bare ``int()``/``float()`` casts on raw query params raise ValueError, which
DRF's default exception handler turns into HTTP 500. These helpers fall back
to the caller's default and clamp to sane bounds instead (matching the
established try/except idiom in api/stats.py).
"""

import math


def parse_int(params, name, default, *, min_value=None, max_value=None):
    """Parse an integer query param, falling back to ``default`` and clamping."""
    try:
        value = int(params.get(name, default))
    except (ValueError, TypeError, OverflowError):
        value = default
    if min_value is not None:
        value = max(value, min_value)
    if max_value is not None:
        value = min(value, max_value)
    return value


def parse_float(params, name, default, *, min_value=None, max_value=None):
    """Parse a float query param, falling back to ``default`` and clamping."""
    try:
        value = float(params.get(name, default))
    except (ValueError, TypeError, OverflowError):
        value = default
    # nan/inf parse fine but poison comparisons (min(nan, cap) is nan) and blow
    # up downstream (timedelta OverflowError, PostGIS Point/D errors).
    if value is not None and not math.isfinite(value):
        value = default
    if min_value is not None:
        value = max(value, min_value)
    if max_value is not None:
        value = min(value, max_value)
    return value


def parse_coord(value, *, lo, hi):
    """Parse one latitude/longitude value; None when missing, junk or out of range."""
    if value in (None, ""):
        return None
    try:
        number = float(value)
    except (ValueError, TypeError, OverflowError):
        return None
    if not math.isfinite(number) or not (lo <= number <= hi):
        return None
    return number


def parse_lat_lon(params, lat_name="lat", lon_name="lon"):
    """Return ``(lat, lon)`` floats, or ``(None, None)`` unless BOTH are valid."""
    lat = parse_coord(params.get(lat_name), lo=-90.0, hi=90.0)
    lon = parse_coord(params.get(lon_name), lo=-180.0, hi=180.0)
    if lat is None or lon is None:
        return None, None
    return lat, lon
