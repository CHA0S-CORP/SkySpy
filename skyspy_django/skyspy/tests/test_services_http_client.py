"""
Tests for the shared HTTP client (services/http_client.py).

Covers retry-on-transient, no-retry-on-4xx, distributed rate limiting,
circuit breaker, and single-flight coalescing. httpx is patched at the
module boundary; time.sleep is neutralized so tenacity backoff is instant.
"""

from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.core.cache import cache

from skyspy.services import http_client


def _response(status_code=200, json_data=None, headers=None):
    resp = MagicMock(spec=httpx.Response)
    resp.status_code = status_code
    resp.headers = headers or {}
    resp.json.return_value = json_data if json_data is not None else {}

    def raise_for_status():
        if status_code >= 400:
            raise httpx.HTTPStatusError("err", request=MagicMock(), response=resp)

    resp.raise_for_status.side_effect = raise_for_status
    return resp


def _patch_client(side_effect):
    """Patch the process-shared pooled client so .request() yields from side_effect.

    The client is now a long-lived singleton (http_client._get_client) rather than
    a per-request `with httpx.Client() as client`, so we patch that accessor.
    """
    client = MagicMock()
    client.request.side_effect = side_effect
    return patch.object(http_client, "_get_client", return_value=client), client


@pytest.fixture(autouse=True)
def _no_sleep():
    with patch("time.sleep"):
        yield


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


class TestRetry:
    def test_retries_5xx_then_succeeds(self):
        seq = [_response(503), _response(200, {"ok": True})]
        cm_patch, client = _patch_client(seq)
        with cm_patch:
            result = http_client.get_json("https://x/y", retries=3)
        assert result == {"ok": True}
        assert client.request.call_count == 2

    def test_no_retry_on_404(self):
        cm_patch, client = _patch_client([_response(404)])
        with cm_patch:
            result = http_client.get_json("https://x/y", retries=3)
        assert result is None
        assert client.request.call_count == 1

    def test_gives_up_after_retries(self):
        cm_patch, client = _patch_client(lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectTimeout("t")))
        with cm_patch:
            result = http_client.get_json("https://x/y", retries=3)
        assert result is None
        assert client.request.call_count == 3


class TestRateLimit:
    def test_window_blocks_over_limit(self):
        cm_patch, client = _patch_client(lambda *a, **k: _response(200, {"n": 1}))
        with cm_patch:
            r1 = http_client.get_json("https://x/y", source="src", rate=(2, 60))
            r2 = http_client.get_json("https://x/y", source="src", rate=(2, 60))
            r3 = http_client.get_json("https://x/y", source="src", rate=(2, 60))
        assert r1 == {"n": 1}
        assert r2 == {"n": 1}
        assert r3 is None  # third call blocked by the window
        assert client.request.call_count == 2


class TestCircuitBreaker:
    def test_opens_after_threshold(self):
        cm_patch, client = _patch_client(lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
        with cm_patch:
            for _ in range(http_client._CB_FAIL_THRESHOLD):
                http_client.get_json("https://x/y", source="flaky", retries=1)
            calls_before = client.request.call_count
            # Breaker is now open: next call must fast-fail without hitting httpx.
            result = http_client.get_json("https://x/y", source="flaky", retries=1)
        assert result is None
        assert http_client._circuit_open("flaky") is True
        assert client.request.call_count == calls_before

    def test_success_resets_failures(self):
        http_client._record_failure("s1")
        http_client._record_failure("s1")
        http_client._record_success("s1")
        assert cache.get(f"{http_client._CB_FAIL_PREFIX}s1") is None


class TestSingleFlight:
    def test_producer_runs_once_and_caches(self):
        calls = {"n": 0}

        def produce():
            calls["n"] += 1
            return {"v": calls["n"]}

        first = http_client.single_flight("key1", produce, result_ttl=30)
        assert first == {"v": 1}
        assert calls["n"] == 1

    def test_falls_through_when_cache_down(self):
        with patch.object(http_client.cache, "add", side_effect=ConnectionError):
            result = http_client.single_flight("key2", lambda: "direct")
        assert result == "direct"


class TestNeverRaises:
    """The convenience wrappers must return None — not raise — once retries are spent.

    Regression: a persistent 5xx used to surface as an exception that was not an
    httpx.HTTPError, so it escaped every wrapper's handler and crashed callers
    that rely on the documented "never raises" contract.
    """

    def test_get_json_persistent_5xx_returns_none(self):
        cm_patch, client = _patch_client(lambda *a, **k: _response(503))
        with cm_patch:
            assert http_client.get_json("https://x/y", source="neverraise", retries=3) is None
        assert client.request.call_count == 3

    def test_get_text_persistent_5xx_returns_none(self):
        cm_patch, _client = _patch_client(lambda *a, **k: _response(502))
        with cm_patch:
            assert http_client.get_text("https://x/y", retries=2) is None

    def test_post_json_persistent_5xx_returns_none(self):
        cm_patch, _client = _patch_client(lambda *a, **k: _response(500))
        with cm_patch:
            assert http_client.post_json("https://x/y", json_body={"a": 1}, retries=2) is None

    def test_head_ok_persistent_5xx_returns_false(self):
        cm_patch, _client = _patch_client(lambda *a, **k: _response(504))
        with cm_patch:
            assert not http_client.head_ok("https://x/y")

    def test_get_json_with_status_distinguishes_answer_from_failure(self):
        cm_patch, _client = _patch_client([_response(200, {"ok": True})])
        with cm_patch:
            assert http_client.get_json_with_status("https://x/ok") == ({"ok": True}, 200)

        cm_patch, _client = _patch_client([_response(404)])
        with cm_patch:
            assert http_client.get_json_with_status("https://x/missing") == (None, 404)

        # No usable answer: exhausted 5xx, 429, and network errors all report None.
        cm_patch, _client = _patch_client(lambda *a, **k: _response(503))
        with cm_patch:
            assert http_client.get_json_with_status("https://x/down", retries=2) == (None, None)

        cm_patch, _client = _patch_client(lambda *a, **k: _response(429))
        with cm_patch:
            assert http_client.get_json_with_status("https://x/limited", retries=2) == (None, None)

        cm_patch, _client = _patch_client(lambda *a, **k: (_ for _ in ()).throw(httpx.ConnectError("down")))
        with cm_patch:
            assert http_client.get_json_with_status("https://x/net", retries=2) == (None, None)

    def test_get_json_with_status_circuit_open_reports_no_answer(self):
        cache.set("http:cb:open:statussrc", True, 60)
        cm_patch, client = _patch_client([_response(200, {"ok": True})])
        with cm_patch:
            assert http_client.get_json_with_status("https://x/y", source="statussrc") == (None, None)
        assert client.request.call_count == 0


class TestRetryAfter:
    """A 429 is waited out at most once; it is never also retried by the backoff loop."""

    def test_429_with_retry_after_resends_exactly_once(self):
        cm_patch, client = _patch_client(lambda *a, **k: _response(429, headers={"Retry-After": "2"}))
        with cm_patch, patch.object(http_client.time, "sleep") as sleep:
            result = http_client.get_json("https://x/y", retries=3)
        assert result is None
        # one original send + one re-send after Retry-After; no tenacity retries on top
        assert client.request.call_count == 2
        sleep.assert_called_once_with(2.0)

    def test_429_then_success_after_retry_after(self):
        seq = [_response(429, headers={"Retry-After": "1"}), _response(200, {"ok": True})]
        cm_patch, client = _patch_client(seq)
        with cm_patch:
            result = http_client.get_json("https://x/y", retries=3)
        assert result == {"ok": True}
        assert client.request.call_count == 2

    def test_429_without_retry_after_is_not_retried(self):
        cm_patch, client = _patch_client(lambda *a, **k: _response(429))
        with cm_patch, patch.object(http_client.time, "sleep") as sleep:
            result = http_client.get_json("https://x/y", retries=3)
        assert result is None
        assert client.request.call_count == 1
        sleep.assert_not_called()

    def test_retry_after_sleep_is_capped(self):
        cm_patch, _client = _patch_client(lambda *a, **k: _response(429, headers={"Retry-After": "3600"}))
        with cm_patch, patch.object(http_client.time, "sleep") as sleep:
            http_client.get_json("https://x/y", retries=3)
        sleep.assert_called_once_with(http_client._RETRY_AFTER_MAX_SECONDS)

    def test_404_does_not_trip_breaker(self):
        cm_patch, _client = _patch_client(lambda *a, **k: _response(404))
        with cm_patch:
            for _ in range(20):
                http_client.get_json("https://x/y", source="fourohfour", retries=1)
        assert not http_client._circuit_open("fourohfour")
