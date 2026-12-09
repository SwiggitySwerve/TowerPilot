"""The person's touches on the game hold every tap (runtime/user_hold.py, runtime/touch_watch.py)."""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from towerpilot import adb, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.profiles import ProfileStore
from towerpilot.runtime import touch_watch as tw
from towerpilot.runtime.user_hold import USER_QUIET_SEC

from tests.test_nav import SpyFrames, SpyTapper, _make_home_screen, _point_in_rect, _tick_now

# Real `getevent -pl` shape from the MuMu emulator (2026-12-08), trimmed
_GETEVENT_PL = """add device 1: /dev/input/event7
  name:     "Xiaomi Joystick"
add device 2: /dev/input/event6
  name:     "Xiaomi Mouse"
  events:
    REL (0002): REL_X                 REL_Y                 REL_WHEEL
add device 4: /dev/input/event4
  name:     "Xiaomi Touchscreen"
  events:
    ABS (0003): ABS_MT_SLOT           : value 0, min 0, max 9, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_X     : value 0, min 0, max 1080, fuzz 0, flat 0, resolution 0
                ABS_MT_POSITION_Y     : value 0, min 0, max 2560, fuzz 0, flat 0, resolution 0
add device 5: /dev/input/event0
  name:     "Power Button"
"""


def test_touch_devices_are_the_ones_with_multi_touch_positions():
    assert tw.touch_devices(_GETEVENT_PL) == frozenset({"/dev/input/event4"})
    assert tw.touch_devices("add device 1: /dev/input/event0\n  name: \"Power Button\"\n") == frozenset()


def test_only_touchscreen_lines_count():
    devs = frozenset({"/dev/input/event4"})
    assert tw.touch_event_device("/dev/input/event4: EV_ABS       ABS_MT_TRACKING_ID   00000001", devs)
    assert tw.touch_event_device("/dev/input/event4: EV_SYN       SYN_REPORT           00000000", devs)
    assert not tw.touch_event_device("/dev/input/event6: EV_REL       REL_X                00000003", devs)
    assert not tw.touch_event_device("add device 4: /dev/input/event4", devs)
    assert not tw.touch_event_device("", devs)


def test_touch_watch_stamps_touchscreen_events_and_ignores_the_rest():
    stop_after = threading.Event()
    clock = iter([10.0, 11.0, 12.0])
    logs: list[str] = []

    def stream(_serial, command, stop):
        assert command == "getevent -l"
        yield "/dev/input/event6: EV_REL       REL_X                00000003"
        yield "/dev/input/event4: EV_ABS       ABS_MT_TRACKING_ID   00000001"
        yield "/dev/input/event4: EV_ABS       ABS_MT_POSITION_X    000003e8"
        stop.set()
        stop_after.set()

    watch = tw.TouchWatch(
        lambda: "serial", lambda msg, **_kw: logs.append(msg),
        shell=lambda _s, cmd, timeout=0: _GETEVENT_PL.encode() if cmd == "getevent -pl" else b"",
        stream=stream, clock=lambda: next(clock),
    )
    watch._run(watch._stop)
    assert stop_after.is_set()
    assert watch.last_touch_at == 11.0  # two touchscreen events; the mouse line is not a touch
    assert any("Watching your touches" in m for m in logs)


def test_touch_watch_without_a_touchscreen_logs_once_and_retries(monkeypatch):
    logs: list[str] = []
    calls = {"n": 0}

    def shell(_s, _cmd, timeout=0):
        calls["n"] += 1
        if calls["n"] >= 3:
            watch._stop.set()
        return b"add device 1: /dev/input/event0\n"

    watch = tw.TouchWatch(lambda: "serial", lambda msg, **_kw: logs.append(msg), shell=shell,
                          stream=lambda *_a: iter(()))
    monkeypatch.setattr(tw, "_RETRY_SEC", (0.0, 0.0))
    watch._run(watch._stop)
    assert watch.last_touch_at is None
    assert sum("no touchscreen input device found" in m for m in logs) == 1


class _FakeSock:
    def __init__(self, chunks: list[Any]) -> None:
        self._chunks = list(chunks)
        self.sent: list[bytes] = []

    def __enter__(self):
        return self

    def __exit__(self, *_a):
        return False

    def settimeout(self, _t):
        pass

    def sendall(self, data: bytes) -> None:
        self.sent.append(data)

    def recv(self, n: int) -> bytes:
        item = self._chunks.pop(0) if self._chunks else b""
        if isinstance(item, BaseException):
            raise item
        return item[:n] if len(item) > n else item


def test_stream_lines_yields_lines_as_they_arrive_across_chunks_and_quiet_spells(monkeypatch):
    sock = _FakeSock([b"OKAY", b"OKAY", b"line one\r\nli", TimeoutError(), b"ne two\n", b"partial", b""])
    monkeypatch.setattr(adb.socket, "create_connection", lambda *_a, **_kw: sock)
    out = list(adb.stream_lines("serial", "getevent -l", threading.Event()))
    assert out == ["line one", "line two"]
    assert sock.sent[1].endswith(b"exec:getevent -l")


def test_stream_lines_stops_on_the_stop_event(monkeypatch):
    stop = threading.Event()
    sock = _FakeSock([b"OKAY", b"OKAY", b"a\n", b"b\n", b"c\n"])
    monkeypatch.setattr(adb.socket, "create_connection", lambda *_a, **_kw: sock)
    got = []
    for line in adb.stream_lines("serial", "getevent -l", stop):
        got.append(line)
        stop.set()
    assert got == ["a"]


class _FakeTouch:
    def __init__(self) -> None:
        self.last_touch_at: float | None = None

    def start(self) -> None:
        pass

    def stop(self) -> None:
        pass


def _update_popup() -> screens.Screen:
    close = screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "X", ("home",))
    return screens.Screen("update_available", {"title": "UPDATE AVAILABLE"}, {"close": close})


def _collector(tmp_path: Path, monkeypatch, sim: dict[str, Any]):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)

    def identify(_f):
        if sim["screen"] == "update":
            return _update_popup()
        if sim["screen"] == "home":
            return _make_home_screen()
        return screens.Screen("unknown", {}, {})

    monkeypatch.setattr(screens, "identify", identify)
    monkeypatch.setattr(screens, "update_available_layout", lambda _f: sim["screen"] == "update")
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])

    def on_tap(rec):
        assert sim["screen"] == "update" and _point_in_rect(rec["x"], rec["y"], screens.REF_UPDATE_AVAILABLE_X), rec
        sim["screen"] = "home"

    touch = _FakeTouch()
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store,
        touch_watch=touch,
    )
    collector.running = True
    return collector, tapper, touch


def test_a_touch_holds_nav_until_30s_quiet_then_it_carries_on(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic()
    for _ in range(5):
        _tick_now(collector)
    assert tapper.calls == []
    assert collector.navigator.nav_state == "paused: you are using the game"
    touch.last_touch_at = time.monotonic() - USER_QUIET_SEC - 1  # 30 s since the last touch
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert collector._user_hold_since is None


def test_after_the_quiet_time_it_waits_for_a_screen_to_carry_on_from(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}  # the person left a menu open
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic() - USER_QUIET_SEC - 1
    for _ in range(4):
        _tick_now(collector)
        collector._user_resume_check_at = 0.0
    assert collector._user_hold_since is not None
    assert collector.navigator.nav_state == "paused: waiting for the battle or Home"
    sim["screen"] = "update"
    for _ in range(4):
        _tick_now(collector)
        collector._user_resume_check_at = 0.0
    assert collector._user_hold_since is None
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]


def test_every_new_touch_restarts_the_hold(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic() - USER_QUIET_SEC - 1
    for _ in range(3):
        _tick_now(collector)
    assert len(tapper.calls) == 1 and sim["screen"] == "home"
    sim["screen"] = "update"
    touch.last_touch_at = time.monotonic()  # a later touch: a new hold
    for _ in range(3):
        _tick_now(collector)
    assert len(tapper.calls) == 1 and collector._user_hold_since is not None


def test_a_touch_from_before_harvesting_started_is_not_waited_out(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic()
    collector._reset_user_hold()  # what start() does
    for _ in range(3):
        _tick_now(collector)
    assert len(tapper.calls) == 1


@pytest.mark.parametrize("dispatch", ["menu_tap", "battle_tap", "swipe"])
def test_every_dispatcher_refuses_while_the_person_touches(tmp_path: Path, monkeypatch, dispatch):
    """A tick that began before the touch still sends nothing after it."""
    sim = {"screen": "update"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic()
    frame = collector._frames.frame
    if dispatch == "menu_tap":
        res = collector._dispatch_menu_tap((500, 500), frame, reason="test")
    elif dispatch == "battle_tap":
        res = collector._dispatch_tap((500, 500), frame, "test", display_resolved=True)
    else:
        res = collector._dispatch_menu_swipe((500, 900), (500, 500), frame, reason="test")
    assert res is None
    assert tapper.calls == [] and getattr(tapper, "swipes", []) == []


def test_a_touch_stops_a_running_routine_with_no_tap_and_asks_for_it_again(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("daily_quests", battle_live=True, trigger="manual")
    touch.last_touch_at = time.monotonic()
    _tick_now(collector)
    assert not collector._battle_menu.active
    assert collector._user_interrupted == ("routine", "daily_quests", "manual", False)
    assert collector.stuck_reason is None and collector._progress_key() is None
    asked: list[tuple] = []
    monkeypatch.setattr(
        collector, "request_routine",
        lambda task, *, trigger="manual", resync=False: asked.append((task, trigger, resync)) or {"outcome": "started", "message": "ok"},
    )
    touch.last_touch_at = time.monotonic() - USER_QUIET_SEC - 1
    sim["screen"] = "home"
    _tick_now(collector)
    assert asked == [("daily_quests", "manual", False)]
    assert tapper.calls == []
