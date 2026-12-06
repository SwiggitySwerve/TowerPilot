"""A collector tick that blocks (ADB socket, OCR subprocess) is visible without the collector lock, Harvest OFF takes
effect at once, and Harvest ON never starts a second loop beside the blocked one."""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from app import create_app
from towerpilot import collector as collector_mod
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG


class BlockingFrames:
    """Frames whose grab on the collector thread blocks while `gate` is clear, as a wedged ADB socket would."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.entered = threading.Event()
        self.active_backend = "adb"
        self.last_error = None
        self.last_frame_size = (1080, 2560)
        self.input_display = None
        self._frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
        self.last_frame = self._frame

    def latest_or_grab(self, max_age_sec: float = 1.2):
        if threading.current_thread().name == "gem-collector":
            self.entered.set()
            self.gate.wait(timeout=10.0)
        return self._frame.copy(), "adb"

    read_frame = latest_or_grab

    def grab_adb(self):
        return self._frame.copy()

    def close(self) -> None:
        self.gate.set()


    def block_next_tick(self) -> None:
        self.entered.clear()
        self.gate.clear()


def _harvest_on_then_block(client, frames: BlockingFrames) -> None:
    """Harvest ON answers with /api/status, which waits for the tick: start with the gate open, then block a tick."""
    frames.gate.set()
    client.post("/api/harvest", json={"running": True})
    frames.block_next_tick()
    assert frames.entered.wait(2.0)


def _until(pred, timeout: float = 3.0) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return pred()


@pytest.fixture
def fast_watch(monkeypatch):
    monkeypatch.setattr(collector_mod, "TICK_HUNG_SEC", 0.2)
    monkeypatch.setattr(collector_mod, "_STOP_JOIN_SEC", 0.1)


def _collector(tmp_path: Path, frames: BlockingFrames) -> GemCollector:
    return GemCollector(frames, copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "events.jsonl")


def test_heartbeat_names_a_hung_tick_while_it_holds_the_lock(tmp_path, fast_watch):
    frames = BlockingFrames()
    col = _collector(tmp_path, frames)
    try:
        assert col.heartbeat()["stuck"] is None  # not running
        col.start()
        assert frames.entered.wait(2.0)
        assert _until(lambda: col.heartbeat()["stuck"] is not None)
        beat = col.heartbeat()
        assert beat["stuck"].startswith("collector tick stuck for")
        assert beat["thread_alive"] is True and beat["tick_busy_sec"] >= 0.2
        assert col._lock.acquire(blocking=False) is False  # read without the lock the tick holds

        col.request_stop()
        assert col.heartbeat()["stuck"] is not None  # a pending stop does not hide a tick that is still blocked
        frames.gate.set()
        assert _until(lambda: col.heartbeat()["stuck"] is None)
    finally:
        frames.gate.set()
        col.stop()


def test_heartbeat_names_a_dead_loop(tmp_path):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    col.running = True  # Harvesting on, but no thread ever ran
    assert col.heartbeat()["stuck"] == "collector thread is not running"


def test_harvest_off_returns_while_a_tick_is_blocked_and_the_loop_finishes_it(tmp_path, fast_watch):
    frames = BlockingFrames()
    col = _collector(tmp_path, frames)
    try:
        col.start()
        assert frames.entered.wait(2.0)
        old = col._thread
        began = time.monotonic()
        assert col.stop() is True
        assert time.monotonic() - began < 1.0  # did not wait for the blocked tick
        assert old is not None and old.is_alive()
        # Still marked running until the loop finishes the stop, so Harvesting ON cannot clear the stop event and
        # start a second loop beside the blocked one
        assert col.running is True
        began = time.monotonic()
        assert col.start() is False
        assert time.monotonic() - began < 1.0  # nor did Harvesting ON

        frames.gate.set()
        assert _until(lambda: not col.running)
        old.join(timeout=3.0)
        assert not old.is_alive()
        assert col._thread is None
        assert col.start() is True
    finally:
        frames.gate.set()
        col.stop()


def test_stop_cleans_up_inline_when_the_loop_exits_in_time(tmp_path):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    col.start()
    assert frames.entered.wait(2.0)
    assert col.stop() is True
    assert col.running is False and col._thread is None
    assert col.stop() is False


def test_health_answers_and_harvest_off_registers_while_a_tick_is_blocked(tmp_path, fast_watch):
    frames = BlockingFrames()
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=frames)
    client = app.test_client()
    col = app.extensions["towerpilot"]["collector"]
    try:
        _harvest_on_then_block(client, frames)
        assert _until(lambda: client.get("/api/health").get_json()["stuck"] is not None)

        off = threading.Thread(target=lambda: client.post("/api/harvest", json={"running": False}), daemon=True)
        off.start()
        # The request waits on the blocked tick's lock, but the stop is already in force
        assert _until(lambda: col._stop_event.is_set(), timeout=1.0)
        assert off.is_alive()
        frames.gate.set()
        off.join(timeout=5.0)
        assert not off.is_alive()
        assert client.get("/api/health").get_json()["running"] is False
    finally:
        frames.gate.set()
        app.extensions["towerpilot"]["shutdown"]()


def test_an_old_stop_never_cleans_up_a_loop_a_later_start_began(tmp_path):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    try:
        col.start()
        old = col._thread
        assert col.stop() is True
        assert col.start() is True
        assert col._finish_stop(old) is False  # a late cleanup for the old loop
        assert col.running is True and col._thread is not old and col._thread.is_alive()
    finally:
        col.stop()


def test_quit_does_not_wait_on_a_blocked_tick(tmp_path, fast_watch):
    """Tray quit: detaching the notifier and the app shutdown both return while a tick holds the collector lock."""
    frames = BlockingFrames()
    closed: list[bool] = []
    frames.close = lambda: closed.append(True)
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=frames)
    col = app.extensions["towerpilot"]["collector"]
    client = app.test_client()
    try:
        _harvest_on_then_block(client, frames)
        began = time.monotonic()
        col.set_notifier(None)
        app.extensions["towerpilot"]["shutdown"]()
        assert time.monotonic() - began < 1.5
        assert closed == []  # the blocked tick still holds the capture
    finally:
        frames.gate.set()
        _until(lambda: not col.running)


def test_an_invalid_harvest_off_request_changes_nothing(tmp_path):
    frames = BlockingFrames()
    frames.gate.set()
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=frames)
    client = app.test_client()
    col = app.extensions["towerpilot"]["collector"]
    try:
        client.post("/api/harvest", json={"running": True})
        res = client.post("/api/harvest", json={"running": False, "ad_gems": {"timer_interval_sec": -5}})
        assert res.status_code == 400
        assert not col._stop_event.is_set()
        assert col.running is True and col._thread is not None and col._thread.is_alive()
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_a_late_stop_cleanup_does_not_wait_on_a_later_loops_tick(tmp_path, fast_watch):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    try:
        col.start()
        old = col._thread
        assert col.stop() is True
        col.start()
        frames.block_next_tick()
        assert frames.entered.wait(2.0)  # the new loop's tick holds the lock
        began = time.monotonic()
        assert col._finish_stop(old) is False
        assert time.monotonic() - began < 0.5
    finally:
        frames.gate.set()
        col.stop()


def test_ocr_close_does_not_wait_on_a_write_blocked_in_the_worker_pipe():
    """Closing stdin waits for a write blocked on the pipe; terminating the worker first lets that write fail."""
    from towerpilot.ocr import WarmOCR

    terminated = threading.Event()

    class Stdin:
        def close(self) -> None:
            if not terminated.wait(timeout=3.0):
                raise AssertionError("stdin closed before the worker was terminated")

    class Proc:
        stdin = Stdin()

        def terminate(self) -> None:
            terminated.set()

        def wait(self, timeout=None) -> int:
            return 0

    warm = WarmOCR()
    warm._proc = Proc()
    began = time.monotonic()
    warm.close()
    assert time.monotonic() - began < 0.5


def test_a_stop_during_start_waits_for_the_published_loop_and_stops_it(tmp_path, fast_watch):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    results: list = []
    stopper: list[threading.Thread] = []
    real_reset = col._reset_timers

    def reset_timers(now):  # runs inside start(), before the loop thread exists
        t = threading.Thread(target=lambda: results.append(col.stop()), daemon=True)
        t.start()
        t.join(0.2)
        results.append("stop waiting" if t.is_alive() else "stop ran mid-start")
        stopper.append(t)
        real_reset(now)

    col._reset_timers = reset_timers
    assert col.start() is True
    stopper[0].join(3.0)
    assert results == ["stop waiting", True]  # no join of an unstarted thread, no False for a live run
    assert _until(lambda: not col.running)


def test_fallback_cleanup_for_a_dead_loop_never_waits_on_the_lock(tmp_path):
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    dead = threading.Thread(target=lambda: None)
    dead.start()
    dead.join()
    col.running, col._thread = True, dead  # a loop that died without its own cleanup
    held = threading.Event()
    release = threading.Event()

    def hold_lock():
        with col._lock:
            held.set()
            release.wait(5.0)

    threading.Thread(target=hold_lock, daemon=True).start()
    assert held.wait(2.0)
    try:
        began = time.monotonic()
        col.stop()
        assert time.monotonic() - began < 1.5
    finally:
        release.set()


def test_a_harvest_on_waiting_on_the_lock_never_blocks_a_stop(tmp_path, fast_watch):
    """A start queued behind a held collector lock (a blocked tick, a slow request) must not hold up stop or quit."""
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with col._lock:
            held.set()
            release.wait(5.0)

    threading.Thread(target=hold_lock, daemon=True).start()
    assert held.wait(2.0)
    starter = threading.Thread(target=col.start, daemon=True)
    starter.start()
    starter.join(0.2)
    assert starter.is_alive()  # waiting for the lock
    try:
        began = time.monotonic()
        col.stop()
        assert time.monotonic() - began < 1.0
    finally:
        release.set()
        starter.join(3.0)
        col.stop()


def test_a_harvest_on_waiting_out_the_shutdown_starts_nothing(tmp_path, fast_watch):
    frames = BlockingFrames()
    frames.gate.set()
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=frames)
    col = app.extensions["towerpilot"]["collector"]
    held, release = threading.Event(), threading.Event()

    def hold_lock():
        with col._lock:
            held.set()
            release.wait(5.0)

    threading.Thread(target=hold_lock, daemon=True).start()
    assert held.wait(2.0)
    results: list[bool] = []
    starter = threading.Thread(target=lambda: results.append(col.start()), daemon=True)
    starter.start()
    starter.join(0.2)
    assert starter.is_alive()  # queued behind the lock
    app.extensions["towerpilot"]["shutdown"]()
    release.set()
    starter.join(3.0)
    assert results == [False]
    assert col.running is False and col._thread is None


def test_a_restarted_loop_reports_no_tick_until_its_own_first_tick_returns(tmp_path, fast_watch):
    """Harvesting off and on: the old loop's last tick must not read as the new loop ticking (the startup check uses it)."""
    frames = BlockingFrames()
    frames.gate.set()
    col = _collector(tmp_path, frames)
    try:
        col.start()
        assert _until(lambda: col.heartbeat()["last_tick_sec_ago"] is not None)
        assert col.stop() is True
        assert _until(lambda: not col.running)
        frames.block_next_tick()
        col.start()
        assert frames.entered.wait(2.0)  # the new loop's first tick is blocked
        assert col.heartbeat()["last_tick_sec_ago"] is None
    finally:
        frames.gate.set()
        col.stop()
