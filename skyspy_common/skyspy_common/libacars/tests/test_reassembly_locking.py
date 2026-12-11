"""
Thread-safety of ReassemblyContext.

The native la_reasm_ctx has no locking of its own, and decode_batch_async fans
messages that share one context out over a thread pool. These tests use a fake
native library, so they run without libacars installed.
"""

import threading
import time
from unittest.mock import patch

import pytest

from skyspy_common.libacars import api
from skyspy_common.libacars.c_defs import MsgDir
from skyspy_common.libacars.exceptions import LibacarsDisabledError


class FakeLib:
    """Stands in for libacars; records how the reassembly context is used."""

    def __init__(self, call_delay: float = 0.0):
        self.call_delay = call_delay
        self.events: list[str] = []
        self.in_native = 0
        self.max_in_native = 0
        self.use_after_free = 0
        self.destroyed_ptrs: set[int] = set()
        self.entered = threading.Event()
        self.release = threading.Event()
        self.release.set()
        self._guard = threading.Lock()

    def la_reasm_ctx_new(self):
        return 0xC0FFEE

    def la_reasm_ctx_destroy(self, ptr):
        with self._guard:
            if self.in_native:
                self.use_after_free += 1
            self.destroyed_ptrs.add(ptr)
            self.events.append("destroy")

    def la_acars_apps_parse_and_reassemble(self, reg, label, text, direction, ctx_ptr, rx_time):
        with self._guard:
            if ctx_ptr in self.destroyed_ptrs:
                self.use_after_free += 1
            self.in_native += 1
            self.max_in_native = max(self.max_in_native, self.in_native)
            self.events.append("reassemble:start")
        self.entered.set()
        self.release.wait(timeout=5)
        if self.call_delay:
            time.sleep(self.call_delay)
        with self._guard:
            self.in_native -= 1
            self.events.append("reassemble:end")
        return None  # NULL: nothing decoded, which decode_acars_apps reports as None

    def la_acars_decode_apps(self, label, text, direction):
        with self._guard:
            self.events.append("plain")
        return None


@pytest.fixture
def fake_lib():
    lib = FakeLib()
    with (
        patch.object(api, "get_lib", return_value=(lib, None, "ctypes")),
        patch.object(api, "LIBACARS_DISABLED", False),
    ):
        yield lib


def _decode(ctx):
    return api.decode_acars_apps(
        "H1", "#M1BPOSN33456W118240", MsgDir.AIR2GND, reg="N12345", timestamp=1700000000.25, reassembly_ctx=ctx
    )


def test_calls_sharing_a_context_are_serialised(fake_lib):
    fake_lib.call_delay = 0.01
    ctx = api.ReassemblyContext()

    threads = [threading.Thread(target=_decode, args=(ctx,)) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert fake_lib.events.count("reassemble:start") == 8
    assert fake_lib.max_in_native == 1, "native reassembly ran concurrently on one context"
    ctx.destroy()


def test_destroy_waits_for_in_flight_native_call(fake_lib):
    """An abandoned (timed-out) worker must finish before the context is freed."""
    ctx = api.ReassemblyContext()
    fake_lib.release.clear()

    worker = threading.Thread(target=_decode, args=(ctx,))
    worker.start()
    assert fake_lib.entered.wait(timeout=5), "worker never reached the native call"

    destroyer = threading.Thread(target=ctx.destroy)
    destroyer.start()
    destroyer.join(timeout=0.2)
    assert destroyer.is_alive(), "destroy() returned while a native call was still using the context"
    assert "destroy" not in fake_lib.events

    fake_lib.release.set()
    worker.join(timeout=5)
    destroyer.join(timeout=5)

    assert not destroyer.is_alive()
    assert fake_lib.events == ["reassemble:start", "reassemble:end", "destroy"]
    assert fake_lib.use_after_free == 0
    assert ctx.destroyed


def test_decode_after_destroy_does_not_touch_freed_context(fake_lib):
    ctx = api.ReassemblyContext()
    ctx.destroy()
    ctx.destroy()  # idempotent

    assert _decode(ctx) is None
    assert fake_lib.events == ["destroy", "plain"], "a destroyed context must fall back to a plain decode"
    assert fake_lib.use_after_free == 0


def test_context_manager_and_reentrant_destroy(fake_lib):
    with api.ReassemblyContext() as ctx:
        assert not ctx.destroyed
        _decode(ctx)
    assert ctx.destroyed
    assert fake_lib.events == ["reassemble:start", "reassemble:end", "destroy"]


def test_without_reg_or_timestamp_context_is_not_used(fake_lib):
    ctx = api.ReassemblyContext()
    api.decode_acars_apps("H1", "#M1BPOSN33456W118240", MsgDir.AIR2GND, reassembly_ctx=ctx)
    assert fake_lib.events == ["plain"]
    ctx.destroy()


def test_unavailable_library_behaviour_is_unchanged():
    """No native library: constructing a context still raises, and cleanup is safe."""
    with patch.object(api, "get_lib", return_value=(None, None, "unavailable")):
        with pytest.raises(LibacarsDisabledError):
            api.ReassemblyContext()

        # Decoding without the library still just returns None.
        with patch.object(api, "LIBACARS_DISABLED", False):
            assert api.decode_acars_apps("H1", "#M1BPOSN33456W118240", MsgDir.AIR2GND) is None

    # A half-constructed instance (as left behind when __init__ raises) must
    # be safe to destroy / garbage-collect.
    ctx = api.ReassemblyContext.__new__(api.ReassemblyContext)
    ctx._ptr = None
    ctx._lib = None
    ctx._destroyed = False
    ctx._lock = threading.RLock()
    ctx.destroy()
    assert not ctx.destroyed
