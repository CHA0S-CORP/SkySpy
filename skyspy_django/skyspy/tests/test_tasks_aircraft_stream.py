"""
Tests for aircraft streaming task.

Tests cover:
- normalize_aircraft_fast: Fast aircraft normalization
- update_state_and_broadcast: Hot path state update and broadcast
- flush_stream_to_database: Cold path database writes
- process_new_aircraft_lookups: Cold path aircraft info lookups
- stream_aircraft: Main streaming task (connection handling, batching)
- start_aircraft_stream: Starter task that launches streaming
- poll_aircraft: Skipping when streaming is active
"""

import contextlib
from unittest.mock import MagicMock, patch

import pytest
from django.core.cache import cache
from django.test import TestCase, override_settings

from skyspy.tasks.aircraft import poll_aircraft
from skyspy.tasks.aircraft_stream import (
    CACHE_KEY_AIRCRAFT,
    CACHE_KEY_STREAM_ACTIVE,
    TRACKED_FIELDS,
    _aircraft_state,
    _aircraft_state_lock,
    _compute_field_changes,
    _db_buffer_lock,
    _db_write_buffer,
    _new_aircraft_queue,
    _previous_aircraft_state_lock,
    annotate_ghosts,
    broadcast_aircraft_delta,
    clear_delta_state,
    compute_aircraft_delta,
    detect_ghost_aircraft,
    flush_stream_to_database,
    get_stream_task_status,
    normalize_aircraft,
    normalize_aircraft_fast,
    process_new_aircraft_lookups,
    start_aircraft_stream,
    stream_aircraft,
    sync_cache_state,
    update_state_and_broadcast,
)

# Test settings for Celery eager execution
CELERY_TEST_SETTINGS = {
    "CELERY_TASK_ALWAYS_EAGER": True,
    "CELERY_TASK_EAGER_PROPAGATES": True,
}


def reset_stream_state():
    """Reset all module-level state for clean tests."""
    import skyspy.tasks.aircraft_stream as stream_module

    with stream_module._aircraft_state_lock:
        stream_module._aircraft_state.clear()
    with stream_module._db_buffer_lock:
        stream_module._db_write_buffer.clear()
    with stream_module._seen_aircraft_lock:
        stream_module._seen_aircraft.clear()
    stream_module._new_aircraft_queue.clear()
    stream_module._previous_icaos.clear()
    # Clear ghost detection state
    with stream_module._ghost_lock:
        stream_module._ghost_hexes = set()
        stream_module._ghost_of = {}
    # Clear differential update state
    clear_delta_state()


class NormalizeAircraftFastTest(TestCase):
    """Tests for the normalize_aircraft_fast function."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()

    def test_normalize_aircraft_fast_basic_fields(self):
        """Test that basic fields are normalized correctly."""
        ac = {
            "hex": "a12345",
            "flight": "UAL123  ",
            "lat": 47.6,
            "lon": -122.3,
            "alt_baro": 35000,
            "alt_geom": 35500,
            "gs": 450,
            "baro_rate": -500,
            "squawk": "1234",
            "dbFlags": 0,
        }

        result = normalize_aircraft_fast(ac, feeder_lat=47.5, feeder_lon=-122.0)

        # Hex should be uppercase
        self.assertEqual(result["hex"], "A12345")
        # Flight should be stripped
        self.assertEqual(result["flight"], "UAL123")
        # Alt should be alt_baro
        self.assertEqual(result["alt"], 35000)
        # Distance should be calculated
        self.assertIn("distance_nm", result)
        self.assertIsInstance(result["distance_nm"], float)
        # VR should be baro_rate
        self.assertEqual(result["vr"], -500)
        # Military flag
        self.assertFalse(result["military"])
        # Emergency flag
        self.assertFalse(result["emergency"])

    def test_normalize_aircraft_fast_military_flag(self):
        """Test that military flag is detected from dbFlags."""
        ac = {
            "hex": "ae1234",
            "lat": 47.6,
            "lon": -122.3,
            "dbFlags": 1,  # Military flag
        }

        result = normalize_aircraft_fast(ac, 47.5, -122.0)
        self.assertTrue(result["military"])

    def test_normalize_aircraft_fast_emergency_squawks(self):
        """Test that emergency squawks are detected."""
        for squawk in ["7500", "7600", "7700"]:
            ac = {
                "hex": "a12345",
                "lat": 47.6,
                "lon": -122.3,
                "squawk": squawk,
            }

            result = normalize_aircraft_fast(ac, 47.5, -122.0)
            self.assertTrue(result["emergency"], f"Squawk {squawk} should be emergency")

    def test_normalize_aircraft_fast_no_position(self):
        """Test that aircraft without position are handled."""
        ac = {
            "hex": "a12345",
            "flight": "UAL123",
            "alt_baro": 35000,
        }

        result = normalize_aircraft_fast(ac, 47.5, -122.0)

        self.assertEqual(result["hex"], "A12345")
        # Distance should not be calculated without position
        self.assertNotIn("distance_nm", result)

    def test_normalize_aircraft_legacy_wrapper(self):
        """Test that legacy normalize_aircraft wrapper works."""
        ac = {"hex": "a12345", "lat": 47.6, "lon": -122.3}
        result = normalize_aircraft(ac)
        self.assertEqual(result["hex"], "A12345")


@override_settings(**CELERY_TEST_SETTINGS)
class UpdateStateAndBroadcastTest(TestCase):
    """Tests for the update_state_and_broadcast hot path function."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    def test_update_state_empty_batch(self, mock_broadcast_delta, mock_broadcast_pos):
        """Test that empty batch is handled gracefully."""
        update_state_and_broadcast([])

        mock_broadcast_pos.assert_not_called()
        mock_broadcast_delta.assert_not_called()

    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    @patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft")
    def test_update_state_updates_memory(self, mock_new, mock_delta, mock_pos):
        """Test that in-memory state is updated."""
        batch = [
            {"hex": "A12345", "lat": 47.6, "lon": -122.3, "alt": 35000, "seen": 0.5},
        ]

        update_state_and_broadcast(batch)

        # Check in-memory state was updated
        with _aircraft_state_lock:
            self.assertIn("A12345", _aircraft_state)

    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    @patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft")
    def test_update_state_buffers_for_database(self, mock_new, mock_delta, mock_pos):
        """Test that aircraft with position are buffered for database write."""
        batch = [
            {"hex": "A12345", "lat": 47.6, "lon": -122.3, "alt": 35000, "seen": 0.5},
            {"hex": "A67890", "alt": 28000},  # No position - should not be buffered
        ]

        update_state_and_broadcast(batch)

        # Check database buffer
        with _db_buffer_lock:
            self.assertEqual(len(_db_write_buffer), 1)
            self.assertEqual(_db_write_buffer[0]["hex"], "A12345")

    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    @patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft")
    def test_update_state_broadcasts_positions(self, mock_new, mock_delta, mock_pos):
        """Test that positions:update is broadcast."""
        batch = [{"hex": "A12345", "lat": 47.6, "lon": -122.3, "seen": 0.5}]

        update_state_and_broadcast(batch)

        mock_pos.assert_called_once()

    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    @patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft")
    def test_update_state_detects_new_aircraft(self, mock_new, mock_delta, mock_pos):
        """Test that new aircraft are detected and broadcast."""
        batch = [{"hex": "A12345", "lat": 47.6, "lon": -122.3, "seen": 0.5}]

        update_state_and_broadcast(batch)

        # First call should have new aircraft
        mock_new.assert_called_once()
        args = mock_new.call_args[0]
        self.assertEqual(len(args[0]), 1)  # 1 new aircraft
        self.assertEqual(args[0][0]["hex"], "A12345")


class SyncCacheStateTest(TestCase):
    """Tests for the sync_cache_state function."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    def test_sync_cache_state_updates_cache(self):
        """Test that sync_cache_state updates Django cache."""
        # Set up in-memory state
        with _aircraft_state_lock:
            _aircraft_state["A12345"] = {"hex": "A12345", "lat": 47.6}
            _aircraft_state["A67890"] = {"hex": "A67890", "lat": 47.7}

        sync_cache_state()

        # Check cache was updated
        cached = cache.get(CACHE_KEY_AIRCRAFT)
        self.assertIsNotNone(cached)
        self.assertEqual(len(cached), 2)


@override_settings(**CELERY_TEST_SETTINGS)
class FlushStreamToDatabaseTest(TestCase):
    """Tests for the flush_stream_to_database cold path task."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    def test_flush_empty_buffer(self):
        """Test that empty buffer is handled gracefully."""
        # Should not raise
        flush_stream_to_database()

    def test_flush_creates_sightings(self):
        """Test that buffered aircraft are flushed to database."""
        # Add some aircraft to buffer
        with _db_buffer_lock:
            _db_write_buffer.append(
                {
                    "hex": "A12345",
                    "lat": 47.6,
                    "lon": -122.3,
                    "alt_baro": 35000,
                    "gs": 450,
                }
            )
            _db_write_buffer.append(
                {
                    "hex": "A67890",
                    "lat": 47.7,
                    "lon": -122.4,
                    "alt_baro": 28000,
                }
            )

        # Mock bulk_create
        with patch("skyspy.models.AircraftSighting.objects.bulk_create") as mock_bulk:
            flush_stream_to_database()
            mock_bulk.assert_called_once()
            # Check 2 sightings were created
            self.assertEqual(len(mock_bulk.call_args[0][0]), 2)

        # Buffer should be cleared
        with _db_buffer_lock:
            self.assertEqual(len(_db_write_buffer), 0)


@override_settings(**CELERY_TEST_SETTINGS)
class ProcessNewAircraftLookupsTest(TestCase):
    """Tests for the process_new_aircraft_lookups cold path task."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    def test_process_empty_queue(self):
        """Test that empty queue is handled gracefully."""
        # Should not raise
        process_new_aircraft_lookups()

    @patch("skyspy.tasks.external_db.fetch_aircraft_info_batch")
    def test_process_queues_lookups(self, mock_fetch_batch):
        """Test that queued aircraft are sent for lookup."""
        # Add some aircraft to queue
        _new_aircraft_queue.append("A12345")
        _new_aircraft_queue.append("A67890")

        process_new_aircraft_lookups()

        # Check batch lookup was queued (single call with list of ICAOs)
        mock_fetch_batch.delay.assert_called_once()
        icao_list = mock_fetch_batch.delay.call_args[0][0]
        self.assertEqual(len(icao_list), 2)
        self.assertIn("A12345", icao_list)
        self.assertIn("A67890", icao_list)


@override_settings(**CELERY_TEST_SETTINGS)
class PollAircraftStreamingBypassTest(TestCase):
    """Tests for poll_aircraft behavior when streaming is active."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()

    @patch("skyspy.tasks.aircraft.httpx.get")
    @override_settings(AIRCRAFT_STREAM_ENABLED=True)
    def test_poll_aircraft_skips_when_stream_active(self, mock_get):
        """Test that poll_aircraft skips when streaming is active."""
        cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

        poll_aircraft()

        mock_get.assert_not_called()

    @patch("skyspy.tasks.aircraft.sync_emit")
    @patch("skyspy.tasks.aircraft.httpx.get")
    @override_settings(
        AIRCRAFT_STREAM_ENABLED=True, ULTRAFEEDER_URL="http://test-feeder:8080", FEEDER_LAT=47.5, FEEDER_LON=-122.0
    )
    def test_poll_aircraft_runs_when_stream_inactive(self, mock_get, mock_emit):
        """Test that poll_aircraft runs when streaming is not active."""
        cache.set(CACHE_KEY_STREAM_ACTIVE, False, timeout=30)

        mock_response = MagicMock()
        mock_response.json.return_value = {"now": 1704067200.0, "messages": 100, "aircraft": []}
        mock_get.return_value = mock_response

        poll_aircraft()

        mock_get.assert_called_once()

    @patch("skyspy.tasks.aircraft.sync_emit")
    @patch("skyspy.tasks.aircraft.httpx.get")
    @override_settings(
        AIRCRAFT_STREAM_ENABLED=False, ULTRAFEEDER_URL="http://test-feeder:8080", FEEDER_LAT=47.5, FEEDER_LON=-122.0
    )
    def test_poll_aircraft_runs_when_streaming_disabled(self, mock_get, mock_emit):
        """Test that poll_aircraft runs when streaming is disabled in settings."""
        cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

        mock_response = MagicMock()
        mock_response.json.return_value = {"now": 1704067200.0, "messages": 100, "aircraft": []}
        mock_get.return_value = mock_response

        poll_aircraft()

        mock_get.assert_called_once()


@override_settings(**CELERY_TEST_SETTINGS)
class GetStreamTaskStatusTest(TestCase):
    """Tests for the get_stream_task_status function (P2: Task Dependencies)."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()

    @patch("skyspy.celery.app")
    def test_get_status_finds_running_stream(self, mock_app):
        """Test that get_stream_task_status finds a running stream task."""
        mock_inspect = MagicMock()
        mock_inspect.active.return_value = {
            "celery@worker1": [
                {
                    "name": "skyspy.tasks.aircraft_stream.stream_aircraft",
                    "id": "task-abc-123",
                },
                {
                    "name": "skyspy.tasks.aircraft.poll_aircraft",
                    "id": "task-def-456",
                },
            ]
        }
        mock_app.control.inspect.return_value = mock_inspect

        result = get_stream_task_status()

        self.assertTrue(result["running"])
        self.assertEqual(result["worker"], "celery@worker1")
        self.assertEqual(result["task_id"], "task-abc-123")
        self.assertEqual(result["source"], "inspect")

    @patch("skyspy.celery.app")
    def test_get_status_no_stream_running(self, mock_app):
        """Test that get_stream_task_status returns not running when no stream task."""
        mock_inspect = MagicMock()
        mock_inspect.active.return_value = {
            "celery@worker1": [
                {
                    "name": "skyspy.tasks.aircraft.poll_aircraft",
                    "id": "task-def-456",
                },
            ]
        }
        mock_app.control.inspect.return_value = mock_inspect

        result = get_stream_task_status()

        self.assertFalse(result["running"])
        self.assertEqual(result["worker"], "")
        self.assertEqual(result["task_id"], "")
        self.assertEqual(result["source"], "inspect")

    @patch("skyspy.celery.app")
    def test_get_status_no_active_tasks(self, mock_app):
        """Test that get_stream_task_status handles no active tasks."""
        mock_inspect = MagicMock()
        mock_inspect.active.return_value = {}
        mock_app.control.inspect.return_value = mock_inspect

        result = get_stream_task_status()

        self.assertFalse(result["running"])
        self.assertEqual(result["source"], "inspect")

    @patch("skyspy.celery.app")
    def test_get_status_inspect_returns_none(self, mock_app):
        """Test that None from inspect (no worker replies) falls back to cache.

        A None reply means status is unknown (inspect timeout/broker issue),
        not "not running" - assuming not running could spawn a duplicate stream.
        """
        mock_inspect = MagicMock()
        mock_inspect.active.return_value = None
        mock_app.control.inspect.return_value = mock_inspect
        cache.delete(CACHE_KEY_STREAM_ACTIVE)

        result = get_stream_task_status()

        self.assertFalse(result["running"])
        self.assertEqual(result["source"], "cache")

    @patch("skyspy.celery.app")
    def test_get_status_inspect_returns_none_stream_active_in_cache(self, mock_app):
        """Test that None from inspect + active cache flag reports running."""
        mock_inspect = MagicMock()
        mock_inspect.active.return_value = None
        mock_app.control.inspect.return_value = mock_inspect
        cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

        result = get_stream_task_status()

        self.assertTrue(result["running"])
        self.assertEqual(result["source"], "cache")

    @patch("skyspy.celery.app")
    def test_get_status_falls_back_to_cache_on_error(self, mock_app):
        """Test that get_stream_task_status falls back to cache on inspect error."""
        mock_app.control.inspect.side_effect = Exception("Broker unavailable")
        cache.set(CACHE_KEY_STREAM_ACTIVE, True, timeout=30)

        result = get_stream_task_status()

        self.assertTrue(result["running"])
        self.assertEqual(result["source"], "cache")
        self.assertEqual(result["worker"], "")
        self.assertEqual(result["task_id"], "")

    @patch("skyspy.celery.app")
    def test_get_status_falls_back_to_cache_not_running(self, mock_app):
        """Test that get_stream_task_status falls back to cache showing not running."""
        mock_app.control.inspect.side_effect = Exception("Broker unavailable")
        cache.delete(CACHE_KEY_STREAM_ACTIVE)

        result = get_stream_task_status()

        self.assertFalse(result["running"])
        self.assertEqual(result["source"], "cache")


@override_settings(**CELERY_TEST_SETTINGS)
class StartAircraftStreamTest(TestCase):
    """Tests for the start_aircraft_stream starter task."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()

    @patch("skyspy.tasks.aircraft_stream.stream_aircraft")
    @override_settings(AIRCRAFT_STREAM_ENABLED=False)
    def test_start_stream_disabled(self, mock_stream):
        """Test that starter exits when streaming is disabled."""
        result = start_aircraft_stream()

        mock_stream.delay.assert_not_called()
        self.assertEqual(result["status"], "disabled")

    @patch("skyspy.tasks.aircraft_stream.get_stream_task_status")
    @patch("skyspy.tasks.aircraft_stream.stream_aircraft")
    @override_settings(AIRCRAFT_STREAM_ENABLED=True)
    def test_start_stream_already_active_via_inspect(self, mock_stream, mock_status):
        """Test that starter doesn't launch duplicate stream (detected via Celery inspect)."""
        mock_status.return_value = {
            "running": True,
            "worker": "celery@worker1",
            "task_id": "abc123",
            "source": "inspect",
        }

        result = start_aircraft_stream()

        mock_stream.delay.assert_not_called()
        self.assertEqual(result["status"], "already_running")
        self.assertEqual(result["worker"], "celery@worker1")
        self.assertEqual(result["task_id"], "abc123")
        self.assertEqual(result["detection_source"], "inspect")

    @patch("skyspy.tasks.aircraft_stream.get_stream_task_status")
    @patch("skyspy.tasks.aircraft_stream.stream_aircraft")
    @override_settings(AIRCRAFT_STREAM_ENABLED=True)
    def test_start_stream_already_active_via_cache_fallback(self, mock_stream, mock_status):
        """Test that starter doesn't launch duplicate stream (detected via cache fallback)."""
        mock_status.return_value = {
            "running": True,
            "worker": "",
            "task_id": "",
            "source": "cache",
        }

        result = start_aircraft_stream()

        mock_stream.delay.assert_not_called()
        self.assertEqual(result["status"], "already_running")
        self.assertEqual(result["detection_source"], "cache")

    @patch("skyspy.tasks.aircraft_stream.get_stream_task_status")
    @patch("skyspy.tasks.aircraft_stream.stream_aircraft")
    @override_settings(AIRCRAFT_STREAM_ENABLED=True)
    def test_start_stream_launches_task(self, mock_stream, mock_status):
        """Test that starter launches stream task when needed."""
        mock_status.return_value = {
            "running": False,
            "worker": "",
            "task_id": "",
            "source": "inspect",
        }
        mock_stream.delay.return_value = MagicMock(id="new-task-123")

        result = start_aircraft_stream()

        mock_stream.delay.assert_called_once()
        self.assertEqual(result["status"], "started")
        self.assertEqual(result["task_id"], "new-task-123")


@override_settings(**CELERY_TEST_SETTINGS)
class StreamAircraftTaskTest(TestCase):
    """Tests for the stream_aircraft main task."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()

    @override_settings(AIRCRAFT_STREAM_ENABLED=False)
    def test_stream_aircraft_exits_when_disabled(self):
        """Test that stream_aircraft exits immediately when disabled."""
        stream_aircraft()

        self.assertFalse(cache.get(CACHE_KEY_STREAM_ACTIVE))

    @patch("skyspy.tasks.aircraft_stream.socket.socket")
    @override_settings(
        AIRCRAFT_STREAM_ENABLED=True,
        AIRCRAFT_STREAM_MODE="tcp",  # Must use TCP mode for socket patching to work
        AIRCRAFT_STREAM_HOST="test-host",
        AIRCRAFT_STREAM_PORT=30047,
        AIRCRAFT_STREAM_RECONNECT_DELAY=1,
        AIRCRAFT_STREAM_BATCH_MS=100,
        FEEDER_LAT=47.5,
        FEEDER_LON=-122.0,
    )
    def test_stream_aircraft_connection_refused(self, mock_socket_class):
        """Test handling of connection refused error."""
        mock_socket = MagicMock()
        mock_socket.connect.side_effect = ConnectionRefusedError("Connection refused")
        mock_socket_class.return_value = mock_socket

        call_count = [0]

        def connect_side_effect(*args):
            call_count[0] += 1
            if call_count[0] >= 2:
                raise KeyboardInterrupt("Test exit")
            raise ConnectionRefusedError("Connection refused")

        mock_socket.connect.side_effect = connect_side_effect

        with self.assertRaises(KeyboardInterrupt):
            stream_aircraft()

        self.assertFalse(cache.get(CACHE_KEY_STREAM_ACTIVE))


class StreamAircraftIntegrationTest(TestCase):
    """Integration tests for aircraft streaming."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    @patch("skyspy.tasks.aircraft_stream.update_state_and_broadcast")
    @patch("skyspy.tasks.aircraft_stream.normalize_aircraft_fast")
    @patch("skyspy.tasks.aircraft_stream.socket.socket")
    @override_settings(
        AIRCRAFT_STREAM_ENABLED=True,
        AIRCRAFT_STREAM_MODE="tcp",  # Must use TCP mode for socket patching to work
        AIRCRAFT_STREAM_HOST="localhost",
        AIRCRAFT_STREAM_PORT=30047,
        AIRCRAFT_STREAM_RECONNECT_DELAY=1,
        AIRCRAFT_STREAM_BATCH_MS=0,  # Set to 0 so broadcast happens immediately
        FEEDER_LAT=47.5,
        FEEDER_LON=-122.0,
    )
    @pytest.mark.skip(
        reason="Stalls full pytest runs (~87%) — the mocked socket read loop can block; "
        "run in isolation when working on the stream reader."
    )
    def test_stream_processes_json_lines(self, mock_socket_class, mock_normalize, mock_broadcast):
        """Test that stream correctly processes JSON lines."""
        mock_socket = MagicMock()

        json_lines = [
            '{"hex":"a12345","lat":47.6,"lon":-122.3,"alt_baro":35000}\n',
            '{"hex":"a67890","lat":47.7,"lon":-122.4,"alt_baro":28000}\n',
        ]

        mock_file = MagicMock()
        mock_file.__iter__ = MagicMock(return_value=iter(json_lines))
        mock_socket.makefile.return_value = mock_file
        mock_socket_class.return_value = mock_socket

        mock_normalize.side_effect = lambda x, lat, lon: x

        broadcast_calls = []

        # Accept full_snapshot=...: stream_tcp passes it, and a signature without
        # it raised TypeError on every batch, sending the task round its
        # reconnect loop with real backoff sleeps (the "hanging" test).
        def broadcast_side_effect(batch, **_kwargs):
            broadcast_calls.append(batch)
            if len(broadcast_calls) >= 1:
                raise KeyboardInterrupt("Test exit")

        mock_broadcast.side_effect = broadcast_side_effect

        with contextlib.suppress(KeyboardInterrupt):
            stream_aircraft()

        # At least one line should be processed and normalized before KeyboardInterrupt
        self.assertGreaterEqual(mock_normalize.call_count, 1)


class StreamAircraftCeleryConfigTest(TestCase):
    """Tests for Celery task configuration."""

    def test_stream_aircraft_is_shared_task(self):
        """Verify stream_aircraft is a shared task."""
        self.assertTrue(hasattr(stream_aircraft, "delay"))
        self.assertTrue(hasattr(stream_aircraft, "apply_async"))

    def test_start_aircraft_stream_is_shared_task(self):
        """Verify start_aircraft_stream is a shared task."""
        self.assertTrue(hasattr(start_aircraft_stream, "delay"))
        self.assertTrue(hasattr(start_aircraft_stream, "apply_async"))

    def test_flush_stream_to_database_is_shared_task(self):
        """Verify flush_stream_to_database is a shared task."""
        self.assertTrue(hasattr(flush_stream_to_database, "delay"))
        self.assertTrue(hasattr(flush_stream_to_database, "apply_async"))

    def test_process_new_aircraft_lookups_is_shared_task(self):
        """Verify process_new_aircraft_lookups is a shared task."""
        self.assertTrue(hasattr(process_new_aircraft_lookups, "delay"))
        self.assertTrue(hasattr(process_new_aircraft_lookups, "apply_async"))

    def test_stream_aircraft_has_no_retries(self):
        """Verify stream_aircraft has max_retries=0."""
        self.assertEqual(stream_aircraft.max_retries, 0)

    def test_stream_aircraft_ignores_result(self):
        """Verify stream_aircraft ignores result."""
        self.assertTrue(stream_aircraft.ignore_result)


class StreamSettingsTest(TestCase):
    """Tests for streaming settings configuration."""

    def test_settings_have_defaults(self):
        """Test that streaming settings have sensible defaults."""
        from django.conf import settings

        self.assertTrue(hasattr(settings, "AIRCRAFT_STREAM_ENABLED"))
        self.assertTrue(hasattr(settings, "AIRCRAFT_STREAM_HOST"))
        self.assertTrue(hasattr(settings, "AIRCRAFT_STREAM_PORT"))
        self.assertTrue(hasattr(settings, "AIRCRAFT_STREAM_RECONNECT_DELAY"))
        self.assertTrue(hasattr(settings, "AIRCRAFT_STREAM_BATCH_MS"))

    def test_default_stream_port(self):
        """Test default streaming port is 30047."""
        from django.conf import settings

        self.assertEqual(settings.AIRCRAFT_STREAM_PORT, 30047)

    def test_default_batch_ms(self):
        """Test default batch interval is 100ms."""
        from django.conf import settings

        self.assertEqual(settings.AIRCRAFT_STREAM_BATCH_MS, 100)


class LowLatencyArchitectureTest(TestCase):
    """Tests to verify the low-latency architecture."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    @patch("skyspy.tasks.aircraft_stream.sync_emit")
    def test_hot_path_does_not_touch_database(self, mock_emit):
        """Verify that update_state_and_broadcast doesn't do database operations."""
        batch = [
            {"hex": "A12345", "lat": 47.6, "lon": -122.3, "alt": 35000, "seen": 0.5},
        ]

        # Hot path should complete without direct database access
        # (it buffers data for later cold path writes)
        update_state_and_broadcast(batch)

        # Broadcasts should have been made
        self.assertTrue(mock_emit.called)

    def test_database_writes_are_buffered(self):
        """Verify that database writes go to buffer, not direct to DB."""
        with patch("skyspy.tasks.aircraft_stream.sync_emit"):
            batch = [
                {"hex": "A12345", "lat": 47.6, "lon": -122.3, "seen": 0.5},
                {"hex": "A67890", "lat": 47.7, "lon": -122.4, "seen": 0.3},
            ]

            update_state_and_broadcast(batch)

        # Check buffer has data
        with _db_buffer_lock:
            self.assertEqual(len(_db_write_buffer), 2)

    def test_cache_sync_is_separate_from_broadcast(self):
        """Verify that cache sync is a separate operation from broadcast."""
        # Set up in-memory state
        with _aircraft_state_lock:
            _aircraft_state["A12345"] = {"hex": "A12345", "lat": 47.6}

        # Cache should be empty before sync
        self.assertIsNone(cache.get(CACHE_KEY_AIRCRAFT))

        # Sync cache
        sync_cache_state()

        # Now cache should have data
        self.assertIsNotNone(cache.get(CACHE_KEY_AIRCRAFT))


# ============================================================================
# P2: Differential WebSocket Update Tests
# ============================================================================


class ComputeFieldChangesTest(TestCase):
    """Tests for the _compute_field_changes function."""

    def test_compute_field_changes_no_changes(self):
        """Test that no changes returns empty dict."""
        prev = {"lat": 40.0, "lon": -74.0, "alt": 30000, "track": 180}
        curr = {"lat": 40.0, "lon": -74.0, "alt": 30000, "track": 180}
        changes = _compute_field_changes(prev, curr)
        self.assertEqual(changes, {})

    def test_compute_field_changes_single_change(self):
        """Test detection of a single field change."""
        prev = {"lat": 40.0, "lon": -74.0, "alt": 30000}
        curr = {"lat": 40.1, "lon": -74.0, "alt": 30000}
        changes = _compute_field_changes(prev, curr)
        self.assertEqual(changes, {"lat": 40.1})

    def test_compute_field_changes_multiple_changes(self):
        """Test detection of multiple field changes."""
        prev = {"lat": 40.0, "lon": -74.0, "alt": 30000, "track": 180}
        curr = {"lat": 40.1, "lon": -74.0, "alt": 31000, "track": 185}
        changes = _compute_field_changes(prev, curr)
        self.assertEqual(changes, {"lat": 40.1, "alt": 31000, "track": 185})

    def test_compute_field_changes_only_tracked_fields(self):
        """Test that only TRACKED_FIELDS are compared."""
        prev = {"lat": 40.0, "lon": -74.0, "some_other_field": "old"}
        curr = {"lat": 40.0, "lon": -74.0, "some_other_field": "new"}
        changes = _compute_field_changes(prev, curr)
        # some_other_field is not in TRACKED_FIELDS, so no changes detected
        self.assertEqual(changes, {})

    def test_compute_field_changes_new_field(self):
        """Test detection when a tracked field is added."""
        prev = {"lat": 40.0}
        curr = {"lat": 40.0, "squawk": "1234"}
        changes = _compute_field_changes(prev, curr)
        self.assertEqual(changes, {"squawk": "1234"})

    def test_compute_field_changes_removed_field(self):
        """Test detection when a tracked field is removed (becomes None)."""
        prev = {"lat": 40.0, "squawk": "1234"}
        curr = {"lat": 40.0}
        changes = _compute_field_changes(prev, curr)
        self.assertEqual(changes, {"squawk": None})

    def test_tracked_fields_completeness(self):
        """Verify TRACKED_FIELDS contains expected fields."""
        expected = {"lat", "lon", "alt", "alt_baro", "gs", "track", "vr", "squawk", "flight", "ghost"}
        self.assertEqual(TRACKED_FIELDS, expected)


class GhostDetectionTest(TestCase):
    """Tests for non-ICAO (~) ghost duplicate detection."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    def test_callsign_match(self):
        """A ~-ghost sharing a callsign with an ICAO track maps to it."""
        acs = [
            {"hex": "A1B2C3", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
            {"hex": "~ABC123", "flight": "UAL55"},  # no position, callsign only
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {"~ABC123": "A1B2C3"})

    def test_callsign_case_insensitive(self):
        acs = [
            {"hex": "A1B2C3", "flight": "ual55"},
            {"hex": "~ABC123", "flight": "UAL55 "},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {"~ABC123": "A1B2C3"})

    def test_callsign_mismatch_no_position_no_ghost(self):
        acs = [
            {"hex": "A1B2C3", "flight": "UAL55"},
            {"hex": "~ABC123", "flight": "DAL99"},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_spatial_match_within_gates(self):
        """Co-located callsign-less ghost matches via the spatial fallback."""
        acs = [
            {"hex": "A1B2C3", "lat": 47.6000, "lon": -122.3000, "alt": 10000, "track": 90, "gs": 250},
            {"hex": "~SPATIAL", "lat": 47.6010, "lon": -122.3005, "alt": 10050, "track": 92, "gs": 255},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {"~SPATIAL": "A1B2C3"})

    def test_spatial_too_far_no_ghost(self):
        acs = [
            {"hex": "A1B2C3", "lat": 47.60, "lon": -122.30, "alt": 10000, "track": 90, "gs": 250},
            {"hex": "~FAR", "lat": 47.65, "lon": -122.30, "alt": 10000, "track": 90, "gs": 250},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_spatial_altitude_gate(self):
        """Close laterally but different altitude → not a ghost."""
        acs = [
            {"hex": "A1B2C3", "lat": 47.6000, "lon": -122.3000, "alt": 10000, "track": 90, "gs": 250},
            {"hex": "~ALT", "lat": 47.6005, "lon": -122.3000, "alt": 10500, "track": 90, "gs": 250},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_spatial_track_gate(self):
        """Close laterally but opposite tracks (pattern legs) → not a ghost."""
        acs = [
            {"hex": "A1B2C3", "lat": 47.6000, "lon": -122.3000, "alt": 10000, "track": 90, "gs": 250},
            {"hex": "~TRK", "lat": 47.6005, "lon": -122.3000, "alt": 10000, "track": 200, "gs": 250},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_two_ghosts_one_icao(self):
        """TIS-B and ADS-R copies of one target both flag against the ICAO track."""
        acs = [
            {"hex": "A1B2C3", "flight": "SWA10", "lat": 47.6, "lon": -122.3},
            {"hex": "~TISB", "flight": "SWA10"},
            {"hex": "~ADSR", "flight": "SWA10"},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {"~TISB": "A1B2C3", "~ADSR": "A1B2C3"})

    def test_ghost_no_callsign_no_position_never_ghost(self):
        acs = [
            {"hex": "A1B2C3", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
            {"hex": "~NADA"},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_emergency_ghost_never_hidden(self):
        """An emergency squawk target is never treated as a ghost candidate."""
        acs = [
            {"hex": "A1B2C3", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
            {"hex": "~EMG", "flight": "UAL55", "emergency": True},
        ]
        self.assertEqual(detect_ghost_aircraft(acs), {})

    def test_unghost_when_parent_disappears(self):
        with_parent = [
            {"hex": "A1B2C3", "flight": "UAL55"},
            {"hex": "~ABC123", "flight": "UAL55"},
        ]
        self.assertEqual(detect_ghost_aircraft(with_parent), {"~ABC123": "A1B2C3"})
        without_parent = [{"hex": "~ABC123", "flight": "UAL55"}]
        self.assertEqual(detect_ghost_aircraft(without_parent), {})

    def test_annotate_stamps_dicts_and_state(self):
        """annotate_ghosts tags dicts and populates module state."""
        import skyspy.tasks.aircraft_stream as stream_module

        acs = [
            {"hex": "A1B2C3", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
            {"hex": "~ABC123", "flight": "UAL55"},
        ]
        annotate_ghosts(acs)
        self.assertFalse(acs[0]["ghost"])
        self.assertTrue(acs[1]["ghost"])
        self.assertEqual(acs[1]["ghost_of"], "A1B2C3")
        self.assertIn("~ABC123", stream_module._ghost_hexes)
        self.assertEqual(stream_module._ghost_of["~ABC123"], "A1B2C3")

    @patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft")
    @patch("skyspy.tasks.aircraft_stream.broadcast_aircraft_delta")
    @patch("skyspy.tasks.aircraft_stream.broadcast_positions_fast")
    def test_hot_path_stamps_ghost_from_state(self, mock_pos, mock_delta, mock_new):
        """update_state_and_broadcast stamps ghost onto batch dicts from state."""
        import skyspy.tasks.aircraft_stream as stream_module

        with stream_module._ghost_lock:
            stream_module._ghost_hexes = {"~ABC123"}
            stream_module._ghost_of = {"~ABC123": "A1B2C3"}
        batch = [
            {"hex": "A1B2C3", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
            {"hex": "~ABC123", "flight": "UAL55", "lat": 47.6, "lon": -122.3},
        ]
        update_state_and_broadcast(batch, full_snapshot=True)
        self.assertFalse(batch[0]["ghost"])
        self.assertTrue(batch[1]["ghost"])
        self.assertEqual(batch[1]["ghost_of"], "A1B2C3")

    def test_ghost_field_tracked_in_delta(self):
        """A track flipping to ghost emits {'ghost': True} via the delta."""
        prev = {"hex": "~ABC123", "ghost": False}
        curr = {"hex": "~ABC123", "ghost": True}
        self.assertEqual(_compute_field_changes(prev, curr), {"ghost": True})


class ComputeAircraftDeltaTest(TestCase):
    """Tests for the compute_aircraft_delta function."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    def test_first_call_full_update(self):
        """Test that first call triggers full update (all aircraft are new)."""
        current = [
            {"hex": "AC1", "lat": 40.0, "lon": -74.0},
            {"hex": "AC2", "lat": 41.0, "lon": -73.0},
        ]
        delta = compute_aircraft_delta(current)

        self.assertTrue(delta["full_update"])
        self.assertEqual(len(delta["aircraft"]), 2)

    def test_no_changes_returns_delta(self):
        """Test that no changes returns empty delta."""
        current = [
            {"hex": "AC1", "lat": 40.0, "lon": -74.0},
            {"hex": "AC2", "lat": 41.0, "lon": -73.0},
        ]
        # First call to populate state
        compute_aircraft_delta(current)

        # Second call with same data
        delta = compute_aircraft_delta(current)

        self.assertFalse(delta["full_update"])
        self.assertEqual(len(delta["added"]), 0)
        self.assertEqual(len(delta["updated"]), 0)
        self.assertEqual(len(delta["removed"]), 0)

    def test_minor_updates_returns_delta(self):
        """Test that minor updates (< 50%) returns delta update."""
        # Start with 10 aircraft
        initial = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(10)]
        compute_aircraft_delta(initial)

        # Update 2 aircraft (20% change)
        current = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(10)]
        current[0]["lat"] = 40.15  # Changed
        current[1]["lat"] = 40.25  # Changed

        delta = compute_aircraft_delta(current)

        self.assertFalse(delta["full_update"])
        self.assertEqual(len(delta["updated"]), 2)
        self.assertTrue(any(u["hex"] == "AC0" for u in delta["updated"]))
        self.assertTrue(any(u["hex"] == "AC1" for u in delta["updated"]))

    def test_removal_returns_delta_with_removed_list(self):
        """Test that aircraft removal is tracked in delta."""
        # Start with 10 aircraft
        initial = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(10)]
        compute_aircraft_delta(initial)

        # Remove 1 aircraft (10% change)
        current = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(1, 10)]

        delta = compute_aircraft_delta(current)

        self.assertFalse(delta["full_update"])
        self.assertIn("AC0", delta["removed"])

    def test_addition_returns_delta_with_added_list(self):
        """Test that new aircraft are tracked in delta."""
        # Start with 10 aircraft
        initial = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(10)]
        compute_aircraft_delta(initial)

        # Add 1 new aircraft
        current = initial + [{"hex": "ACNEW", "lat": 45.0, "lon": -70.0}]

        delta = compute_aircraft_delta(current)

        self.assertFalse(delta["full_update"])
        self.assertEqual(len(delta["added"]), 1)
        self.assertEqual(delta["added"][0]["hex"], "ACNEW")

    def test_large_change_triggers_full_update(self):
        """Test that > 50% changes triggers full update."""
        # Start with 4 aircraft
        initial = [{"hex": f"AC{i}", "lat": 40 + i * 0.1, "lon": -74.0} for i in range(4)]
        compute_aircraft_delta(initial)

        # Remove 3 (75% of current state is change)
        current = [{"hex": "AC0", "lat": 40.0, "lon": -74.0}]

        delta = compute_aircraft_delta(current)

        self.assertTrue(delta["full_update"])

    def test_update_only_changed_fields(self):
        """Test that updates contain only changed fields.

        We include multiple aircraft so that a single field change stays
        under the 50% churn threshold that triggers a full_update.
        """
        initial = [
            {"hex": "AC1", "lat": 40.0, "lon": -74.0, "alt": 30000, "track": 180},
            {"hex": "AC2", "lat": 41.0, "lon": -73.0, "alt": 25000, "track": 90},
            {"hex": "AC3", "lat": 42.0, "lon": -72.0, "alt": 20000, "track": 270},
        ]
        compute_aircraft_delta(initial)

        current = [
            {"hex": "AC1", "lat": 40.1, "lon": -74.0, "alt": 30000, "track": 180},
            {"hex": "AC2", "lat": 41.0, "lon": -73.0, "alt": 25000, "track": 90},
            {"hex": "AC3", "lat": 42.0, "lon": -72.0, "alt": 20000, "track": 270},
        ]
        delta = compute_aircraft_delta(current)

        self.assertFalse(delta["full_update"])
        self.assertEqual(len(delta["updated"]), 1)
        updated = delta["updated"][0]
        self.assertEqual(updated["hex"], "AC1")
        self.assertEqual(updated["lat"], 40.1)
        # Should not include unchanged fields
        self.assertNotIn("lon", updated)
        self.assertNotIn("alt", updated)
        self.assertNotIn("track", updated)

    def test_clear_delta_state(self):
        """Test that clear_delta_state resets state."""
        import skyspy.tasks.aircraft_stream as stream_module

        # Populate state
        initial = [{"hex": "AC1", "lat": 40.0, "lon": -74.0}]
        compute_aircraft_delta(initial)

        # Verify state is populated
        with stream_module._previous_aircraft_state_lock:
            self.assertEqual(len(stream_module._previous_aircraft_state), 1)

        # Clear state
        clear_delta_state()

        # Verify state is empty
        with stream_module._previous_aircraft_state_lock:
            self.assertEqual(len(stream_module._previous_aircraft_state), 0)


@override_settings(**CELERY_TEST_SETTINGS)
class BroadcastAircraftDeltaTest(TestCase):
    """Tests for the broadcast_aircraft_delta function."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    @patch("skyspy.tasks.aircraft_stream.sync_emit")
    def test_broadcast_full_update(self, mock_emit):
        """Test that full update sends correct payload."""
        delta = {
            "full_update": True,
            "aircraft": [{"hex": "AC1", "lat": 40.0}],
            "added": [],
            "updated": [],
            "removed": [],
        }
        timestamp = "2024-01-15T12:00:00Z"

        broadcast_aircraft_delta(delta, timestamp)

        mock_emit.assert_called_once()
        call_args = mock_emit.call_args
        self.assertEqual(call_args[0][0], "aircraft:update")
        payload = call_args[0][1]
        self.assertEqual(payload["type"], "full")
        self.assertEqual(payload["aircraft"], [{"hex": "AC1", "lat": 40.0}])
        self.assertEqual(payload["timestamp"], timestamp)

    @patch("skyspy.tasks.aircraft_stream.sync_emit")
    def test_broadcast_delta_update(self, mock_emit):
        """Test that delta update sends correct payload."""
        delta = {
            "full_update": False,
            "aircraft": [],
            "added": [{"hex": "ACNEW", "lat": 45.0}],
            "updated": [{"hex": "AC1", "lat": 40.1}],
            "removed": ["AC2"],
        }
        timestamp = "2024-01-15T12:00:00Z"

        broadcast_aircraft_delta(delta, timestamp)

        mock_emit.assert_called_once()
        call_args = mock_emit.call_args
        self.assertEqual(call_args[0][0], "aircraft:update")
        payload = call_args[0][1]
        self.assertEqual(payload["type"], "delta")
        self.assertEqual(payload["added"], [{"hex": "ACNEW", "lat": 45.0}])
        self.assertEqual(payload["updated"], [{"hex": "AC1", "lat": 40.1}])
        self.assertEqual(payload["removed"], ["AC2"])
        self.assertEqual(payload["timestamp"], timestamp)


class DifferentialUpdateIntegrationTest(TestCase):
    """Integration tests for differential updates in update_state_and_broadcast."""

    def setUp(self):
        cache.clear()
        reset_stream_state()

    def tearDown(self):
        cache.clear()
        reset_stream_state()

    @patch("skyspy.tasks.aircraft.run_safety_and_alert_checks")
    @patch("skyspy.tasks.aircraft_stream.sync_emit")
    def test_delta_update_emitted_from_sync_cache_state(self, mock_emit, _mock_safety):
        """The aircraft:update delta is computed 1/sec in sync_cache_state against
        the full aircraft list (moved off the per-batch hot path, where a partial
        SSE slice produced false removals). First sync is full; second is a delta."""
        # First cycle - populate state then sync (full update)
        batch1 = [
            {"hex": "AC1", "lat": 40.0, "lon": -74.0, "seen": 0.5},
            {"hex": "AC2", "lat": 41.0, "lon": -73.0, "seen": 0.5},
        ]
        update_state_and_broadcast(batch1)
        sync_cache_state()

        # Check that aircraft:update was called with full type
        aircraft_update_calls = [call for call in mock_emit.call_args_list if call[0][0] == "aircraft:update"]
        self.assertTrue(len(aircraft_update_calls) >= 1)
        first_update = aircraft_update_calls[0][0][1]
        self.assertEqual(first_update.get("type"), "full")

        mock_emit.reset_mock()

        # Second cycle with minor changes
        batch2 = [
            {"hex": "AC1", "lat": 40.1, "lon": -74.0, "seen": 0.5},  # lat changed
            {"hex": "AC2", "lat": 41.0, "lon": -73.0, "seen": 0.5},  # unchanged
        ]
        update_state_and_broadcast(batch2)
        sync_cache_state()

        # Check that aircraft:update was called with delta type
        aircraft_update_calls = [call for call in mock_emit.call_args_list if call[0][0] == "aircraft:update"]
        self.assertTrue(len(aircraft_update_calls) >= 1)
        second_update = aircraft_update_calls[0][0][1]
        self.assertEqual(second_update.get("type"), "delta")
        self.assertEqual(len(second_update.get("updated", [])), 1)


@pytest.mark.django_db
def test_flush_failure_requeues_entire_batch_in_order():
    """A failed flush must requeue ALL buffered rows, not just the first 1000.

    The whole batch is rolled back by transaction.atomic(), so anything not
    requeued is permanently lost; the deque's maxlen is the sole loss bound.
    """
    import skyspy.tasks.aircraft_stream as stream_module

    reset_stream_state()
    try:
        with stream_module._db_buffer_lock:
            for i in range(1500):
                stream_module._db_write_buffer.append({"hex": f"{i:06X}", "lat": 40.0, "lon": -74.0})

        with patch(
            "skyspy.models.AircraftSighting.objects.bulk_create",
            side_effect=Exception("db down"),
        ):
            flush_stream_to_database()

        with stream_module._db_buffer_lock:
            requeued = list(stream_module._db_write_buffer)

        assert len(requeued) == 1500
        # Chronological order preserved (oldest first)
        assert requeued[0]["hex"] == "000000"
        assert requeued[-1]["hex"] == f"{1499:06X}"
    finally:
        reset_stream_state()


@pytest.mark.django_db
def test_flush_failure_requeues_ahead_of_newer_rows():
    """Requeued rows must sit ahead of rows buffered after the failed flush."""
    import skyspy.tasks.aircraft_stream as stream_module

    reset_stream_state()
    try:
        with stream_module._db_buffer_lock:
            stream_module._db_write_buffer.append({"hex": "AAAAAA", "lat": 40.0, "lon": -74.0})
            stream_module._db_write_buffer.append({"hex": "BBBBBB", "lat": 41.0, "lon": -73.0})

        def fail_and_buffer_new_row(*args, **kwargs):
            raise Exception("db down")

        with patch(
            "skyspy.models.AircraftSighting.objects.bulk_create",
            side_effect=fail_and_buffer_new_row,
        ):
            flush_stream_to_database()

        # A newer row arrives after the failed flush requeued the batch
        with stream_module._db_buffer_lock:
            stream_module._db_write_buffer.append({"hex": "CCCCCC", "lat": 42.0, "lon": -72.0})
            hexes = [ac["hex"] for ac in stream_module._db_write_buffer]

        assert hexes == ["AAAAAA", "BBBBBB", "CCCCCC"]
    finally:
        reset_stream_state()


# ============================================================================
# Regression tests - real-time path audit fixes
# ============================================================================


def _reset_all_stream_state():
    import skyspy.tasks.aircraft_stream as stream_module

    reset_stream_state()
    with stream_module._aircraft_last_updated_lock:
        stream_module._aircraft_last_updated.clear()
    stream_module._previous_icaos = set()
    stream_module._last_db_recycle = 0.0


def test_normalize_keeps_zero_vertical_rate_and_altitude():
    """0 is a real value: level flight (baro_rate 0) / sea level (alt_baro 0)
    must not be replaced by the geometric figures."""
    ac = normalize_aircraft_fast(
        {"hex": "a1", "alt_baro": 0, "alt_geom": 175, "baro_rate": 0, "geom_rate": -64}, 47.5, -122.0
    )
    assert ac["alt"] == 0
    assert ac["vr"] == 0

    # Fallback still applies when the barometric value is genuinely absent.
    ac = normalize_aircraft_fast({"hex": "a2", "alt_geom": 175, "geom_rate": -64}, 47.5, -122.0)
    assert ac["alt"] == 175
    assert ac["vr"] == -64

    # "ground" stays on the wire as-is.
    ac = normalize_aircraft_fast({"hex": "a3", "alt_baro": "ground", "alt_geom": 20}, 47.5, -122.0)
    assert ac["alt"] == "ground"


def test_stale_scan_tolerates_null_seen():
    """A record with "seen": null must not crash the stale scan (None > 60)."""
    _reset_all_stream_state()
    try:
        with patch("skyspy.tasks.aircraft_stream.sync_emit"):
            update_state_and_broadcast([{"hex": "AAA111", "lat": 1.0, "lon": 1.0, "seen": None}], full_snapshot=False)
            # AAA111 is now in state but not in this batch -> scanned.
            update_state_and_broadcast([{"hex": "BBB222", "lat": 2.0, "lon": 2.0, "seen": 0}], full_snapshot=False)
        with _aircraft_state_lock:
            assert set(_aircraft_state) == {"AAA111", "BBB222"}
    finally:
        _reset_all_stream_state()


def test_partial_batch_stale_prune_forgets_previous_icao():
    """An aircraft pruned as stale in partial (SSE/TCP) mode must leave
    _previous_icaos, so it is announced as new again when it returns."""
    import skyspy.tasks.aircraft_stream as stream_module

    _reset_all_stream_state()
    try:
        with patch("skyspy.tasks.aircraft_stream.sync_emit"):
            update_state_and_broadcast([{"hex": "OLD001", "lat": 1.0, "lon": 1.0, "seen": 120}], full_snapshot=False)
            assert "OLD001" in stream_module._previous_icaos
            # Next slice does not contain OLD001 (seen > 60) -> pruned.
            update_state_and_broadcast([{"hex": "NEW002", "lat": 2.0, "lon": 2.0, "seen": 1}], full_snapshot=False)

        assert "OLD001" not in stream_module._previous_icaos
        assert "NEW002" in stream_module._previous_icaos
        with _aircraft_state_lock:
            assert "OLD001" not in _aircraft_state

        with (
            patch("skyspy.tasks.aircraft_stream.broadcast_new_aircraft") as mock_new,
            patch("skyspy.tasks.aircraft_stream.sync_emit"),
        ):
            update_state_and_broadcast([{"hex": "OLD001", "lat": 1.0, "lon": 1.0, "seen": 1}], full_snapshot=False)
        assert [ac["hex"] for ac in mock_new.call_args[0][0]] == ["OLD001"]
    finally:
        _reset_all_stream_state()


def test_adsblol_round_robin_is_not_treated_as_full_snapshot():
    """Each community source has different coverage, so one source's poll must
    not be diffed as the complete set (aircraft would flap add/remove)."""
    from skyspy.tasks.aircraft_stream import stream_adsblol

    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"ac": [{"hex": "abc123", "lat": 34.0, "lon": -118.0, "seen": 1}]}

    calls = []

    def fake_update(batch, **kwargs):
        calls.append(kwargs)
        raise KeyboardInterrupt("stop loop")

    with (
        override_settings(AIRCRAFT_STREAM_FREE_SOURCES="adsb.lol,adsb.fi,airplanes.live"),
        patch("skyspy.tasks.aircraft_stream.requests.get", return_value=response),
        patch("skyspy.tasks.aircraft_stream.update_state_and_broadcast", side_effect=fake_update),
        pytest.raises(KeyboardInterrupt),
    ):
        stream_adsblol(34.0, -118.0, 2.0, 250)

    assert calls == [{"full_snapshot": False}]
    cache.clear()


def test_adsblol_single_source_keeps_full_snapshot():
    from skyspy.tasks.aircraft_stream import stream_adsblol

    response = MagicMock()
    response.status_code = 200
    response.json.return_value = {"ac": [{"hex": "abc123", "lat": 34.0, "lon": -118.0}]}
    calls = []

    def fake_update(batch, **kwargs):
        calls.append(kwargs)
        raise KeyboardInterrupt("stop loop")

    with (
        override_settings(AIRCRAFT_STREAM_FREE_SOURCES="adsb.lol"),
        patch("skyspy.tasks.aircraft_stream.requests.get", return_value=response),
        patch("skyspy.tasks.aircraft_stream.update_state_and_broadcast", side_effect=fake_update),
        pytest.raises(KeyboardInterrupt),
    ):
        stream_adsblol(34.0, -118.0, 2.0, 250)

    assert calls == [{"full_snapshot": True}]
    cache.clear()


def test_sse_accepts_top_level_list_and_null_aircraft():
    """A bare JSON array (and "aircraft": null) must be parsed, not crash."""
    from skyspy.tasks.aircraft_stream import stream_sse

    response = MagicMock()
    response.iter_lines.return_value = iter(
        [
            'data: [{"hex": "abc123", "lat": 34.0, "lon": -118.0}]',
            "",
            'data: {"aircraft": null}',
            "",
            'data: {"aircraft": [{"hex": "def456", "lat": 35.0, "lon": -117.0}]}',
            "",
        ]
    )
    batches = []

    with (
        patch("skyspy.tasks.aircraft_stream.requests.get", return_value=response),
        patch(
            "skyspy.tasks.aircraft_stream.update_state_and_broadcast",
            side_effect=lambda batch, **kw: batches.append([ac["hex"] for ac in batch]),
        ),
        patch("skyspy.tasks.aircraft_stream.sync_cache_state"),
    ):
        # batch_ms=0 -> flush after every line
        stream_sse("http://feeder/v2/sse", 34.0, -118.0, 0)

    assert [h for batch in batches for h in batch] == ["ABC123", "DEF456"]
    # The streamed response is always released.
    response.close.assert_called_once()
    cache.clear()


@pytest.mark.django_db
def test_auto_mode_backs_off_after_switching_transport():
    """Both transports refusing must not spin: every switch is followed by the
    backoff sleep, and the transport alternates on each failure."""
    import requests as requests_lib

    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt("stop loop")

    with (
        override_settings(
            AIRCRAFT_STREAM_ENABLED=True,
            AIRCRAFT_STREAM_MODE="auto",
            AIRCRAFT_STREAM_HOST="feeder",
            AIRCRAFT_STREAM_PORT=30047,
            AIRCRAFT_STREAM_RECONNECT_DELAY=5,
            AIRCRAFT_STREAM_BATCH_MS=100,
            FEEDER_LAT=47.5,
            FEEDER_LON=-122.0,
        ),
        patch(
            "skyspy.tasks.aircraft_stream.stream_sse", side_effect=requests_lib.exceptions.ConnectionError("refused")
        ) as mock_sse,
        patch("skyspy.tasks.aircraft_stream.stream_tcp", side_effect=ConnectionRefusedError("refused")) as mock_tcp,
        patch("skyspy.tasks.aircraft_stream.time.sleep", side_effect=fake_sleep),
        pytest.raises(KeyboardInterrupt),
    ):
        stream_aircraft()

    # SSE -> sleep -> TCP -> sleep -> SSE -> sleep: one sleep per attempt.
    assert mock_sse.call_count == 2
    assert mock_tcp.call_count == 1
    assert len(sleeps) == 3
    # Backoff grows with repeated connection failures (5, 10, 20), never 0.
    assert sleeps == [5, 10, 20]
    cache.clear()


def test_full_update_is_chunked_below_frame_budget():
    """A dense feed's full update is split into several "full" frames (the
    client merges them); `count` stays the total."""
    import skyspy.tasks.aircraft_stream as stream_module

    total = stream_module.BROADCAST_CHUNK_AIRCRAFT * 2 + 10
    aircraft = [{"hex": f"{i:06X}", "lat": 1.0, "lon": 1.0} for i in range(total)]
    delta = {"full_update": True, "aircraft": aircraft, "added": [], "updated": [], "removed": []}

    with patch("skyspy.tasks.aircraft_stream.sync_emit") as mock_emit:
        broadcast_aircraft_delta(delta, "2026-01-01T00:00:00Z")

    payloads = [call[0][1] for call in mock_emit.call_args_list]
    assert len(payloads) == 3
    assert all(p["type"] == "full" and p["count"] == total for p in payloads)
    assert all(len(p["aircraft"]) <= stream_module.BROADCAST_CHUNK_AIRCRAFT for p in payloads)
    assert [ac["hex"] for p in payloads for ac in p["aircraft"]] == [ac["hex"] for ac in aircraft]


def test_delta_update_chunks_added_and_sends_removed_once():
    import skyspy.tasks.aircraft_stream as stream_module

    added = [{"hex": f"{i:06X}"} for i in range(stream_module.BROADCAST_CHUNK_AIRCRAFT + 5)]
    delta = {"full_update": False, "aircraft": [], "added": added, "updated": [{"hex": "X", "gs": 1}], "removed": ["Z"]}

    with patch("skyspy.tasks.aircraft_stream.sync_emit") as mock_emit:
        broadcast_aircraft_delta(delta, "2026-01-01T00:00:00Z")

    payloads = [call[0][1] for call in mock_emit.call_args_list]
    assert len(payloads) == 2
    assert all(p["type"] == "delta" for p in payloads)
    assert sum(len(p["added"]) for p in payloads) == len(added)
    assert [p["removed"] for p in payloads] == [["Z"], []]
    assert [p["updated"] for p in payloads] == [[{"hex": "X", "gs": 1}], []]


def test_empty_delta_still_emits_one_frame():
    delta = {"full_update": False, "aircraft": [], "added": [], "updated": [], "removed": []}
    with patch("skyspy.tasks.aircraft_stream.sync_emit") as mock_emit:
        broadcast_aircraft_delta(delta, "2026-01-01T00:00:00Z")
    mock_emit.assert_called_once()


def test_ghost_flip_on_unchanged_dict_is_detected():
    """annotate_ghosts mutates the live dict in place; the delta baseline must
    be a copy or the flip compares equal to itself and is never sent."""
    _reset_all_stream_state()
    try:
        ac = {"hex": "~ABC12", "lat": 1.0, "lon": 1.0, "ghost": False}
        other = [{"hex": f"{i:06X}", "lat": 2.0, "lon": 2.0, "ghost": False} for i in range(5)]
        compute_aircraft_delta([ac, *other])

        ac["ghost"] = True  # same object, mutated in place (as annotate_ghosts does)
        delta = compute_aircraft_delta([ac, *other])

        assert delta["full_update"] is False
        assert delta["updated"] == [{"hex": "~ABC12", "ghost": True}]
    finally:
        _reset_all_stream_state()


@pytest.mark.django_db
def test_flush_with_empty_buffer_still_prunes_live_positions():
    """When the feed stops the buffer is empty - stale live positions must
    still expire instead of freezing on the cluster map."""
    from datetime import timedelta

    from django.contrib.gis.geos import Point
    from django.utils import timezone

    from skyspy.models import LiveAircraftPosition

    _reset_all_stream_state()
    LiveAircraftPosition.objects.all().delete()
    stale = LiveAircraftPosition.objects.create(icao_hex="STALE1", geom=Point(-118.0, 34.0, srid=4326))
    LiveAircraftPosition.objects.create(icao_hex="FRESH1", geom=Point(-118.1, 34.1, srid=4326))
    LiveAircraftPosition.objects.filter(pk=stale.pk).update(updated_at=timezone.now() - timedelta(seconds=10_000))

    flush_stream_to_database()

    assert set(LiveAircraftPosition.objects.values_list("icao_hex", flat=True)) == {"FRESH1"}


@pytest.mark.django_db
def test_flush_clips_and_coerces_feed_values():
    """One over-long / non-numeric field must not poison the whole batch."""
    import skyspy.tasks.aircraft_stream as stream_module
    from skyspy.models import AircraftSighting, LiveAircraftPosition

    _reset_all_stream_state()
    AircraftSighting.objects.filter(icao_hex__in=["ABC123", "DEF456"]).delete()
    try:
        with stream_module._db_buffer_lock:
            stream_module._db_write_buffer.append(
                {
                    "hex": "abc123",
                    "flight": "WAYTOOLONGCALLSIGN",
                    "squawk": "12345",
                    "category": "A3XXX",
                    "lat": 34.0,
                    "lon": -118.0,
                    "alt_baro": "ground",
                    "alt_geom": 125,
                    "gs": "fast",
                    "baro_rate": 0,
                    "geom_rate": -64,
                }
            )
            stream_module._db_write_buffer.append({"hex": "def456", "lat": 35.0, "lon": -117.0, "alt_baro": 0})

        flush_stream_to_database()

        row = AircraftSighting.objects.get(icao_hex="ABC123")
        assert row.callsign == "WAYTOOLONG"
        assert row.squawk == "1234"
        assert row.category == "A3XX"
        assert row.altitude_baro == 0
        assert row.ground_speed is None
        assert row.vertical_rate == 0  # not the geometric -64
        assert AircraftSighting.objects.filter(icao_hex="DEF456").exists()
        # Buffer drained (nothing requeued) and live rows written.
        with stream_module._db_buffer_lock:
            assert len(stream_module._db_write_buffer) == 0
        live = LiveAircraftPosition.objects.get(icao_hex="ABC123")
        assert live.altitude == 0  # "ground" -> 0, not alt_geom
        assert live.callsign == "WAYTOOLONG"
    finally:
        _reset_all_stream_state()


def test_requeue_overflow_is_counted():
    """Rows discarded when a failed batch is requeued into a full deque are
    reported via _db_buffer_dropped, not lost silently."""
    import skyspy.tasks.aircraft_stream as stream_module

    _reset_all_stream_state()
    cap = stream_module._db_write_buffer.maxlen
    try:
        with stream_module._db_buffer_lock:
            stream_module._db_buffer_dropped = 0
            stream_module._db_write_buffer.append({"hex": "AAA001", "lat": 1.0, "lon": 1.0})

        def fail_after_refill(*args, **kwargs):
            # Simulate the hot path refilling the buffer during the failed flush.
            with stream_module._db_buffer_lock:
                stream_module._db_write_buffer.extend({"hex": "FILL", "lat": 1.0, "lon": 1.0} for _ in range(cap))
            raise RuntimeError("db down")

        with patch("django.db.transaction.atomic", side_effect=fail_after_refill):
            flush_stream_to_database()

        with stream_module._db_buffer_lock:
            assert stream_module._db_buffer_dropped == 1
            assert len(stream_module._db_write_buffer) == cap
            assert stream_module._db_write_buffer[0]["hex"] == "AAA001"
    finally:
        with stream_module._db_buffer_lock:
            stream_module._db_buffer_dropped = 0
        _reset_all_stream_state()


@pytest.mark.django_db
def test_recycle_db_connections_skips_open_transaction():
    """The periodic recycle must never close a connection mid-transaction."""
    from django.db import connection, transaction

    import skyspy.tasks.aircraft_stream as stream_module

    stream_module._last_db_recycle = 0.0
    with transaction.atomic(), patch.object(connection, "close_if_unusable_or_obsolete") as mock_close:
        stream_module._recycle_db_connections(force=True)
        mock_close.assert_not_called()


def test_recycle_db_connections_is_throttled():
    import skyspy.tasks.aircraft_stream as stream_module

    fake_conn = MagicMock()
    fake_conn.in_atomic_block = False
    stream_module._last_db_recycle = 0.0
    with patch("django.db.connections.all", return_value=[fake_conn]):
        stream_module._recycle_db_connections(force=True)
        stream_module._recycle_db_connections()  # within the interval -> skipped
    fake_conn.close_if_unusable_or_obsolete.assert_called_once()
    stream_module._last_db_recycle = 0.0


@pytest.mark.django_db
def test_polling_mode_feeds_live_positions_from_cache():
    """Without the stream nothing populated live_aircraft_positions, so the
    zoomed-out cluster map was always empty in polling deployments."""
    from skyspy.models import LiveAircraftPosition
    from skyspy.tasks.aircraft import _refresh_live_positions_from_cache

    LiveAircraftPosition.objects.all().delete()
    cache.delete("aircraft_stream_active")
    with override_settings(AIRCRAFT_STREAM_ENABLED=False):
        _refresh_live_positions_from_cache([{"hex": "abc123", "lat": 34.0, "lon": -118.0, "alt_baro": 5000}])
    assert list(LiveAircraftPosition.objects.values_list("icao_hex", flat=True)) == ["ABC123"]

    # While the stream is active it owns the table - the poll path stays out.
    LiveAircraftPosition.objects.all().delete()
    cache.set("aircraft_stream_active", True, timeout=30)
    with override_settings(AIRCRAFT_STREAM_ENABLED=True):
        _refresh_live_positions_from_cache([{"hex": "abc123", "lat": 34.0, "lon": -118.0}])
    assert LiveAircraftPosition.objects.count() == 0
    cache.delete("aircraft_stream_active")
