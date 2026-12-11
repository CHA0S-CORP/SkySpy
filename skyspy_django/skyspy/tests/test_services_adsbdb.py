"""
Tests for the ADSBdb integration (services/adsbdb.py).

Focus: a lookup that could not be performed must not be negative-cached as
"unknown" for the long airframe/route TTL.
"""

from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache

from skyspy.services import adsbdb


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def _fake_cache():
    """Replace the module's cache with a recorder that always misses."""
    fake = MagicMock()
    fake.get.return_value = None
    return patch.object(adsbdb, "cache", fake)


def _status(payload, status):
    return patch("skyspy.services.adsbdb.http_client.get_json_with_status", return_value=(payload, status))


class TestAircraftNegativeCache:
    def test_unanswered_lookup_is_retried_after_short_backoff(self):
        # Circuit open / rate limited / timeout: no answer from adsbdb.
        with _status(None, None), _fake_cache() as fake:
            assert adsbdb.get_aircraft_by_icao("a1b2c3") is None
        ttl = fake.set.call_args.args[2]
        assert ttl == adsbdb._UNAVAILABLE_TTL
        assert ttl < adsbdb._AIRCRAFT_TTL

    def test_definitive_unknown_is_cached_long(self):
        with _status(None, 404), _fake_cache() as fake:
            assert adsbdb.get_aircraft_by_icao("a1b2c3") is None
        assert fake.set.call_args.args[2] == adsbdb._AIRCRAFT_TTL

    def test_wrapped_unknown_response_is_cached_long(self):
        with _status({"response": "unknown aircraft"}, 200), _fake_cache() as fake:
            assert adsbdb.get_aircraft_by_icao("a1b2c3") is None
        assert fake.set.call_args.args[2] == adsbdb._AIRCRAFT_TTL

    def test_hit_is_returned(self):
        payload = {"response": {"aircraft": {"registration": "N12345", "icao_type": "B738", "type": "737-800"}}}
        with _status(payload, 200):
            info = adsbdb.get_aircraft_by_icao("a1b2c3")
        assert info["registration"] == "N12345"
        assert info["type_code"] == "B738"


class TestRouteNegativeCache:
    def test_unanswered_route_lookup_uses_short_ttl(self):
        with _status(None, None), _fake_cache() as fake:
            assert adsbdb.get_route_by_callsign("UAL123") is None
        assert fake.set.call_args.args[2] == adsbdb._UNAVAILABLE_TTL
