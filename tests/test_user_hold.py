"""The person's touches on the game hold every tap (runtime/user_hold.py, runtime/touch_watch.py)."""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from towerpilot import adb, detectors, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.profiles import ProfileStore
from towerpilot.runtime import touch_watch as tw, user_hold
from towerpilot.runtime.user_hold import USER_QUIET_SEC

from tests.support.fakes import blank_frame
from tests.test_nav import SpyFrames, SpyTapper, _make_home_screen, _point_in_rect, _tick_now

_REAL_START = tw.TouchWatch.start  # tests/conftest.py stubs it per test; captured at import, before that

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


def _hold(collector, touch, sim, *, quiet: bool = False) -> None:
    touch.last_touch_at = time.monotonic() - (USER_QUIET_SEC + 1 if quiet else 0)
    _tick_now(collector)
    collector._user_resume_check_at = 0.0


def _spy_request_routine(monkeypatch, collector) -> list[tuple]:
    asked: list[tuple] = []
    monkeypatch.setattr(
        collector, "request_routine",
        lambda task, *, trigger="manual", resync=False: asked.append((task, trigger, resync)) or {"outcome": "started", "message": "ok"},
    )
    return asked


def test_a_touch_stops_a_running_routine_with_no_tap(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("daily_quests", battle_live=True, trigger="manual")
    _hold(collector, touch, sim)
    assert not collector._battle_menu.active
    assert collector._user_routine == ("daily_quests", "manual", False, True)
    assert collector.stuck_reason is None and collector._progress_key() is None
    assert tapper.calls == []


def test_touch_at_the_refusal_limit_preserves_the_interrupted_routine(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    routine = collector._battle_menu
    routine.start("event_missions", battle_live=True)
    routine.phase, routine._unsent_taps = "work", 3
    touch.last_touch_at = time.monotonic()
    routine._safe_tap((450, 1200), blank_frame(), reason="battle_menu:claim_event_mission", input_display=None)
    _hold(collector, touch, sim)
    assert collector._user_routine == ("event_missions", "manual", False, True)
    assert not routine.last_results and not tapper.calls


def test_a_manual_battle_run_is_not_turned_into_a_home_run_after(tmp_path: Path, monkeypatch):
    """Neon (PR #136): released on Home, a manual run started in battle is not asked for again (off battle it would
    become a Home run or a Home scan)."""
    sim = {"screen": "unknown"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("cards", battle_live=True, trigger="manual")
    _hold(collector, touch, sim)
    asked = _spy_request_routine(monkeypatch, collector)
    sim["screen"] = "home"
    _hold(collector, touch, sim, quiet=True)
    assert collector._user_hold_since is None and asked == [] and not collector._scanner.queued


def test_a_manual_battle_run_is_asked_for_again_back_in_battle(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("daily_quests", battle_live=True, trigger="manual")
    _hold(collector, touch, sim)
    asked = _spy_request_routine(monkeypatch, collector)
    monkeypatch.setattr(user_hold.detectors, "side_menu_state", lambda _f: "closed")
    monkeypatch.setattr(user_hold.detectors, "menu_toggle_visible", lambda _f: True)
    _hold(collector, touch, sim, quiet=True)
    assert asked == [("daily_quests", "manual", False)]


def test_an_auto_run_is_due_again_through_its_own_guards(tmp_path: Path, monkeypatch):
    """Neon (PR #136): an auto run is not forced back through request_routine (which skips the auto guards)."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("guild_rewards", battle_live=True, trigger="auto")
    collector._auto_routine_next_at["guild_rewards"] = time.monotonic() + 3600
    _hold(collector, touch, sim)
    asked = _spy_request_routine(monkeypatch, collector)
    sim["screen"] = "home"
    before = time.monotonic()
    _hold(collector, touch, sim, quiet=True)
    assert asked == [] and collector._auto_routine_next_at["guild_rewards"] <= time.monotonic()
    assert collector._auto_routine_next_at["guild_rewards"] >= before - 1


def test_a_claim_all_run_goes_back_to_the_head_of_its_batch(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("daily_quests", battle_live=True, trigger="claim_all")
    collector._claim_queue = ["guild_rewards"]
    _hold(collector, touch, sim)
    monkeypatch.setattr(collector, "_step_claim_queue", lambda _now: None)
    sim["screen"] = "home"
    _hold(collector, touch, sim, quiet=True)
    assert collector._claim_queue == ["daily_quests", "guild_rewards"]


def test_a_queued_scan_stays_queued_and_a_running_one_keeps_its_options(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._scanner.queued, collector._scanner.scope = True, "cards"
    _hold(collector, touch, sim)
    assert collector._scanner.queued and collector._user_scan is None
    collector._scanner.queued = False
    collector._user_hold_since = None
    collector._scanner.running, collector._scanner.scope, collector._scanner.allow_paused_run = True, "modules", True
    touch.last_touch_at = time.monotonic() + 1
    _tick_now(collector)
    assert collector._user_scan == ("modules", True) and not collector._scanner.running


def test_the_dashboard_cannot_start_an_owner_while_the_person_plays(tmp_path: Path, monkeypatch):
    sim = {"screen": "home"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic()
    res = collector.request_routine("daily_quests")
    assert res["outcome"] == "refused" and res["reason"] == "user_active"
    with pytest.raises(RuntimeError, match="using the game"):
        collector.request_scan(scope="cards")
    with pytest.raises(RuntimeError, match="using the game"):
        collector.request_setup_test(action="start", max_wave=50)


def test_unstick_ends_the_hold_at_once(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _hold(collector, touch, sim)
    res = collector.unstick()
    assert "pause for your touches ended" in res["actions"]
    assert not collector._user_touch_blocks_tap()


def test_a_touch_while_the_screen_is_read_keeps_the_hold(tmp_path: Path, monkeypatch):
    """Neon (PR #136): a touch that lands during the release check's OCR is still the person's."""
    sim = {"screen": "home"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _hold(collector, touch, sim)
    touch.last_touch_at = time.monotonic() - USER_QUIET_SEC - 1
    real = screens.identify

    def identify_with_a_touch(frame):
        touch.last_touch_at = time.monotonic()
        return real(frame)

    monkeypatch.setattr(screens, "identify", identify_with_a_touch)
    collector._user_resume_check_at = 0.0
    _tick_now(collector)
    assert collector._user_hold_since is not None


def test_a_prize_claim_check_is_kept_and_read_from_the_tournament_screens(tmp_path: Path, monkeypatch):
    """Neon (PR #136): with a sent prize CLAIM unread, the hold keeps its check (presets are still forgotten) and may
    end on the Tournament board it is read from."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    nav = collector.navigator
    nav._expected_next, nav._expected_from, nav._expected_target = ("tournament_board", "home"), "tournament_prize", "claim"
    nav.verified_cards_preset, nav.ceiling_tier_reached = "Preset 2", True
    _hold(collector, touch, sim)
    assert nav.prize_claim_pending and nav.verified_cards_preset is None and not nav.ceiling_tier_reached
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("tournament_board", {}, {}))
    _hold(collector, touch, sim, quiet=True)
    assert collector._user_hold_since is None


def test_a_hold_nav_had_shows_again_after(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    nav = collector.navigator
    nav.hold_reason, nav.nav_state = "nav_verify_failed", "holding (nav failed 3x on home)"
    _hold(collector, touch, sim)
    assert nav.nav_state == "paused: you are using the game"
    sim["screen"] = "home"
    _hold(collector, touch, sim, quiet=True)
    assert nav.nav_state == "holding (nav failed 3x on home)"


def test_a_long_wait_is_notified_once(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    notes: list[str] = []
    monkeypatch.setattr(collector, "_notify", lambda msg, *_a: notes.append(msg))
    _hold(collector, touch, sim, quiet=True)
    collector._user_waiting_since -= user_hold.USER_WAIT_NOTIFY_SEC
    for _ in range(3):
        _hold(collector, touch, sim, quiet=True)
    assert len(notes) == 1 and "paused" in notes[0]


def test_game_stats_by_its_layout_ends_the_hold_when_screen_reading_is_down(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _hold(collector, touch, sim)
    monkeypatch.setattr(screens, "identify", lambda _f: (_ for _ in ()).throw(RuntimeError("OCR down")))
    monkeypatch.setattr(user_hold.detectors, "game_stats_layout", lambda _f: object())
    _hold(collector, touch, sim, quiet=True)
    assert collector._user_hold_since is None


def test_a_reader_stopped_but_still_winding_down_does_not_block_a_restart():
    """Neon (PR #136): Harvesting OFF then ON within a second: a new reader starts, and the old one records nothing."""
    entered = threading.Event()

    def stream(_serial, _command, stop):
        entered.set()
        while not stop.wait(0.05):
            pass
        time.sleep(0.3)  # still inside a recv when its stop is seen
        return
        yield  # pragma: no cover

    watch = tw.TouchWatch(lambda: "s", lambda *_a, **_kw: None,
                          shell=lambda *_a, **_kw: _GETEVENT_PL.encode(), stream=stream)
    _REAL_START(watch)
    assert entered.wait(2)
    old_thread, old_stop = watch._thread, watch._stop
    watch.stop()
    _REAL_START(watch)
    assert watch._thread is not old_thread and watch._thread.is_alive() and not watch._stop.is_set()
    watch._touched(old_stop)
    assert watch.last_touch_at is None
    watch._touched(watch._stop)
    assert watch.last_touch_at is not None
    watch.stop()
    old_thread.join(2)
    watch._thread.join(2)


def test_status_during_a_hold_matches_the_status_contract(tmp_path: Path, monkeypatch):
    """Neon (PR #136 round 2): every routine reads `user_active` while held; the status model allows it."""
    from towerpilot import __version__
    from towerpilot.schema.status import StatusModel

    sim = {"screen": "home"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    touch.last_touch_at = time.monotonic()
    payload = collector.status()
    assert {a["reason"] for a in payload["routines"]["availability"].values()} == {"user_active"}
    StatusModel.model_validate({"version": __version__, **payload})


def test_a_long_wait_shows_the_unstick_banner_and_it_clears_after(tmp_path: Path, monkeypatch):
    """Neon (PR #136 round 2): the 10-minute notice names Unstick, so the dashboard's banner (and its Unstick button)
    shows it; the banner goes with the hold."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    monkeypatch.setattr(collector, "_notify", lambda *_a: None)
    _hold(collector, touch, sim, quiet=True)
    assert collector.stuck_reason is None
    collector._user_waiting_since -= user_hold.USER_WAIT_NOTIFY_SEC
    _hold(collector, touch, sim, quiet=True)
    assert collector.stuck_reason and "your touches" in collector.stuck_reason
    _hold(collector, touch, sim, quiet=True)
    assert collector.stuck_reason and "your touches" in collector.stuck_reason  # the stuck watch keeps it
    collector.unstick()
    assert collector.stuck_reason is None


def test_claim_all_is_refused_during_a_hold_and_counts_a_stopped_member(tmp_path: Path, monkeypatch):
    """Neon (PR #136 round 2): no Claim all while the person plays; a Claim all member the hold stopped keeps the
    batch active, and is never queued twice."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._battle_menu.start("store_gift", battle_live=True, trigger="claim_all")
    _hold(collector, touch, sim)
    assert collector.claim_all_active()
    res = collector.request_claim_all()
    assert res["outcome"] == "refused" and res["reason"] == "user_active"
    collector._claim_queue = ["store_gift"]
    monkeypatch.setattr(collector, "_step_claim_queue", lambda _now: None)
    sim["screen"] = "home"
    _hold(collector, touch, sim, quiet=True)
    assert collector._claim_queue == ["store_gift"]


def test_unstick_restarts_the_wave_watch(tmp_path: Path, monkeypatch):
    """Neon (PR #136 round 2): no freeze alert from the time held when Unstick ends the hold."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _hold(collector, touch, sim)
    collector._wave_changed_at = time.monotonic() - 3600
    collector.unstick()
    assert time.monotonic() - collector._wave_changed_at < 5


@pytest.mark.parametrize("menu", ["closed", "open"])
def test_the_battle_back_ends_the_hold_with_the_side_menu_open_or_closed(tmp_path: Path, monkeypatch, menu):
    """Live 2026-12-09 01:00: back from the Event screen opened through it, the side menu stays open; the battle is back
    (routines use an open menu as found, gem taps keep out from under it), so the hold ends."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _hold(collector, touch, sim)
    monkeypatch.setattr(user_hold.detectors, "side_menu_state", lambda _f: menu)
    _hold(collector, touch, sim, quiet=True)
    assert collector._user_hold_since is None


def _game_stats_under_the_hold(collector, monkeypatch) -> dict[str, int]:
    """GAME STATS on the frame: its HOME read by OCR and its stats readable."""
    reads = {"n": 0}

    def read(_f, **_kw):
        reads["n"] += 1
        return run_rules.parse_end_stats("GAME STATS Wave 4500 Tier 12 Killed By Boss", "2.00T + 1.00T = 3.00T")

    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda _f, **_kw: object())
    monkeypatch.setattr(detectors, "read_end_stats", read)
    return reads


def test_a_run_end_under_the_hold_is_recorded_with_no_tap(tmp_path: Path, monkeypatch):
    """Council 2026-12-09: the person leaves GAME STATS (RETRY or HOME) inside the quiet time, so nav never sees it; the
    run end is read there, passively, or the next run joins this one's id (RETRY) or this one is left with no row (HOME)."""
    sim = {"screen": "unknown"}
    collector, tapper, touch = _collector(tmp_path, monkeypatch, sim)
    reads = _game_stats_under_the_hold(collector, monkeypatch)
    touch.last_touch_at = time.monotonic()
    for _ in range(3):
        _tick_now(collector)
        collector._user_stats_check_at = 0.0
    assert sum(e["event"] == "run_ended" for e in collector.telemetry.recent(200)) == 1
    assert collector.telemetry.snapshot()["iterations"][0]["wave"] == 4500
    assert reads["n"] == 1  # read once: the run is recorded, later ticks read nothing
    store = collector._profile_store
    assert store.get(store.snapshot()["active_id"])["runtime"]["runs_completed"] == 1  # credited once, to the active one
    assert tapper.calls == [] and collector._user_hold_since is not None


def test_a_run_end_read_under_the_hold_is_not_read_again_after(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _game_stats_under_the_hold(collector, monkeypatch)
    _hold(collector, touch, sim)
    assert sum(e["event"] == "run_ended" for e in collector.telemetry.recent(200)) == 1
    collector._record_run_ended(None)  # nav's own read of the same GAME STATS after the hold: already recorded
    assert sum(e["event"] == "run_ended" for e in collector.telemetry.recent(200)) == 1


def test_the_battle_under_the_hold_reads_no_run_end(tmp_path: Path, monkeypatch):
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    reads = _game_stats_under_the_hold(collector, monkeypatch)
    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda _f, **_kw: None)  # what a battle frame reads as
    for _ in range(3):
        _hold(collector, touch, sim)
        collector._user_stats_check_at = 0.0
    assert reads["n"] == 0


def _battle_under_the_hold(monkeypatch, on: bool) -> None:
    monkeypatch.setattr(user_hold.detectors, "side_menu_state", lambda _f: "closed" if on else None)
    if on:
        monkeypatch.setattr(detectors, "detect_end_stats_home", lambda _f, **_kw: None)
    else:
        monkeypatch.setattr(detectors, "detect_end_stats_home", lambda _f, **_kw: object())


def test_a_battle_read_under_the_hold_does_not_delay_the_run_end_read(tmp_path: Path, monkeypatch):
    """Neon (PR #138): a battle frame must not start the 3 s wait, or a run end the person leaves within it is lost."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _game_stats_under_the_hold(collector, monkeypatch)
    touch.last_touch_at = time.monotonic()
    _battle_under_the_hold(monkeypatch, True)
    _tick_now(collector)
    _battle_under_the_hold(monkeypatch, False)  # the run ends on the very next tick
    _tick_now(collector)
    assert sum(e["event"] == "run_ended" for e in collector.telemetry.recent(200)) == 1


def test_each_run_the_person_plays_under_one_hold_is_recorded(tmp_path: Path, monkeypatch):
    """Neon (PR #138): RETRY under the hold starts the next run; its end is a new run end, not the one already read."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _game_stats_under_the_hold(collector, monkeypatch)
    touch.last_touch_at = time.monotonic()
    for on_battle in (False, True, False):
        _battle_under_the_hold(monkeypatch, on_battle)
        _tick_now(collector)
        collector._user_stats_check_at = 0.0
    assert sum(e["event"] == "run_ended" for e in collector.telemetry.recent(200)) == 2


def test_a_battle_start_awaiting_its_settle_is_left_to_it(tmp_path: Path, monkeypatch):
    """Neon (PR #138): a BATTLE tap ADB could not confirm credits its run from its own settle after the hold (fresh
    frame, its run's profile); read here as well, the same run end would be recorded twice. Nothing nav verifies on a
    fresh frame runs during the hold (Neon, round 2: it moves nav's own state, as the wave guard and the board's origin)."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    reads = _game_stats_under_the_hold(collector, monkeypatch)
    nav_reads: list[str] = []
    for name in ("settle_pending_start", "recheck_settled_run"):
        monkeypatch.setattr(collector.navigator, name, lambda *_a, _n=name: nav_reads.append(_n))
    collector.navigator._pending_start = ("farm-default", None)
    touch.last_touch_at = time.monotonic()
    for on_battle in (False, True):
        _battle_under_the_hold(monkeypatch, on_battle)
        _tick_now(collector)
        collector._user_stats_check_at = 0.0
    assert nav_reads == [] and reads["n"] == 0
    assert not any(e["event"] == "run_ended" for e in collector.telemetry.recent(200))


def test_a_credited_run_on_the_preview_is_not_taken_for_a_new_one(tmp_path: Path, monkeypatch):
    """A settle credited the run from fresh GAME STATS: the preview's battle HUD may be that run, stale; only the battle
    tick's fresh read clears that, after the hold."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    collector._stats_logged_for_run = True
    collector.navigator.settled_run_credited = True
    touch.last_touch_at = time.monotonic()
    _battle_under_the_hold(monkeypatch, True)
    _tick_now(collector)
    assert collector._stats_logged_for_run is True and collector.navigator.settled_run_credited is True


def test_a_run_the_person_starts_under_the_hold_is_met_by_the_battle_tick(tmp_path: Path, monkeypatch):
    """Neon (PR #138, rounds 3-4): the battle tick saw neither the run end read under the hold nor the next run's start.
    The hold logs no battle itself (its copies of the tick's checks went wrong: a tournament ticket, the guard's
    state, a cancelled Setup Test); after the hold, the tick logs that run live and starts it, not exactly."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _game_stats_under_the_hold(collector, monkeypatch)
    collector._last_battle_state, collector._saw_non_battle = (True, "ok"), True  # run 1 was live, after Home
    touch.last_touch_at = time.monotonic()
    for on_battle in (False, True, True):
        _battle_under_the_hold(monkeypatch, on_battle)
        _tick_now(collector)
    events = [e["event"] for e in reversed(collector.telemetry.recent(200))]
    assert "battle_live" not in events[events.index("run_ended") + 1:]  # nothing logged by the hold
    assert collector._run_started_at is None
    _hold(collector, touch, sim, quiet=True)  # released on the battle
    _tick_now(collector)
    events = [e["event"] for e in reversed(collector.telemetry.recent(200))]
    assert events[events.index("run_ended") + 1:].count("battle_live") == 1
    assert collector._run_started_at is not None and collector._run_start_exact is False


def test_a_tournament_entry_awaiting_its_ticket_settle_is_left_to_it(tmp_path: Path, monkeypatch):
    """Neon (PR #138, round 4): a battle on the preview over a tournament ticket's wait is not a run's battle yet."""
    sim = {"screen": "unknown"}
    collector, _tapper, touch = _collector(tmp_path, monkeypatch, sim)
    _game_stats_under_the_hold(collector, monkeypatch)
    collector._stats_logged_for_run = True
    collector.navigator._tourney_ticket_profile = "tournament"  # nav's ticket tap, its battle not yet settled
    assert collector.navigator.tournament_ticket_pending
    touch.last_touch_at = time.monotonic()
    _battle_under_the_hold(monkeypatch, True)
    _tick_now(collector)
    assert collector._stats_logged_for_run is True
