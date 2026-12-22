"""Unit tests for minimal GemCollector (OCR/vision vs timer, toggles, and battle safety guard)."""
from __future__ import annotations

import copy
import math
import random
import time

import cv2
import numpy as np
import pytest

from tests.support.fakes import SpyTapper, record_adb_taps
from towerpilot import adb, detectors
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.input import Tapper

# time.monotonic() on Windows ticks every ~15.6 ms, so `due` and the read after it often see the same value; the
# upper bound is then exact and float addition can land a hair above it (238.859 + 30.0 - 238.859 > 30.0).
_CLOCK_EPS = 1e-9


def _battle_frame() -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    return frame


class FakeFrames:
    def __init__(self, frame: np.ndarray) -> None:
        self.frame = frame
        self.last_frame = frame
        self.active_backend = "adb"
        self.last_error = None
        self.last_frame_size = (frame.shape[1], frame.shape[0])
        self.input_display = None

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), "adb"

    def grab_adb(self):
        return self.frame.copy()

    def close(self) -> None:
        pass


def test_loop_wakes_for_routine_deadlines_without_busy_polling(monkeypatch):
    col = GemCollector(FakeFrames(_battle_frame()), copy.deepcopy(DEFAULT_CONFIG))
    routine = col._battle_menu
    clock = [100.0]
    waits = []
    routine.start("history", battle_live=True)
    routine._next_step_at = 100.8

    def wait(delay):
        waits.append(round(delay, 3))
        clock[0] += delay
        if len(waits) == 4:
            col._stop_event.set()

    def step():
        if len(waits) == 2:  # a slow step overran its deadline
            clock[0] += 0.7
        if len(waits) == 3:
            routine.cancel(hard=True)

    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(col._stop_event, "wait", wait)
    monkeypatch.setattr(col, "step_once", step)
    monkeypatch.setattr(col, "_finish_stop", lambda thread: None)
    col._run_loop()
    assert waits == [0.5, 0.3, 0.05, 0.5]


def test_collector_skips_when_hud_obscured(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"

    blank = np.zeros((2560, 1080, 3), dtype=np.uint8)
    frames = FakeFrames(blank)
    taps = []
    monkeypatch.setattr(adb, "shell", lambda *a, **kw: taps.append(a) or b"")

    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    collector.ad_next_timer_at = 0.0
    collector.fg_next_timer_at = 0.0
    collector.step_once()

    assert collector.battle_live is False
    assert taps == []
    assert collector.ad_count == 0
    assert collector.fg_count == 0


def test_collector_timer_attempts_both_without_inflating_confirmed_counts(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    assert "allow_taps" not in cfg["safety"]

    frames = FakeFrames(_battle_frame())
    shell_calls: list[str] = []
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: shell_calls.append(cmd) or b"")

    collector = GemCollector(
        frames,
        cfg,
        tapper=Tapper(),
        fg_taps_per_burst=2,
        max_taps_per_sec=100.0,
        event_log_path=log_file,
    )
    collector.ad_next_timer_at = time.monotonic() - 1.0
    collector.fg_next_timer_at = time.monotonic() - 1.0
    collector.step_once()

    assert collector.battle_live is True
    assert collector.ad_count == 0
    assert collector.fg_count == 0
    assert collector.ad_status == "timer tapped"
    assert collector.fg_status == "timer tapped"
    assert len(shell_calls) == 3  # 1 ad gem + 2 orbit burst taps
    assert all(cmd.startswith("input swipe ") for cmd in shell_calls)
    events = [json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert "ad_gem_attempted" in events
    assert "floating_gem_attempted" in events
    assert "ad_gem_collected" not in events
    assert "floating_gem_collected" not in events


def test_collector_ocr_triggers_ad_gem_and_does_not_fire_timer(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    hit = detectors.AdGemHit(rect=(40, 620, 180, 100), center=(130, 670), text="CLAIM 6")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, ad_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0)
    collector.ad_next_timer_at = 0.0
    collector.step_once()

    assert collector.ad_count == 1
    assert collector.fg_count == 0
    assert len(tapped) == 1


def test_an_ad_gem_box_running_into_the_ability_row_is_collected_on_the_first_try(monkeypatch):
    # Live 2026-12-11: its box (18,1385,252,156) ends ~70 px inside the ability-row guard (y >= 1470), so a point
    # picked anywhere in it was refused about 45% of the time and tried again ~10 s later (17:11: four in a row)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False
    hit = detectors.AdGemHit(rect=(18, 1385, 252, 156), center=(144, 1463), text="CLAIM")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")
    for _ in range(30):
        collector = GemCollector(FakeFrames(_battle_frame()), cfg, ad_delay_sec=(0.0, 0.0), max_taps_per_sec=1000.0)
        collector.step_once()
        assert collector.ad_count == 1
    ys = [int(cmd.split()[3]) for cmd in tapped]  # input swipe x y ex ey dur
    assert len(ys) == 30 and all(1385 <= y < 1470 for y in ys)


def test_the_part_of_a_box_clear_of_the_ability_row_is_never_refused():
    shape = (2560, 1080, 3)
    for rect in ((18, 1385, 252, 156), (18, 2060, 252, 156), (300, 1600, 200, 200)):
        x, y, w, h = detectors.clear_of_ability_row(rect, shape)
        assert not any(detectors.in_ability_row((px, py), shape) for px in range(x, x + w) for py in range(y, y + h))
    assert detectors.clear_of_ability_row((18, 800, 252, 156), shape) == (18, 800, 252, 156)  # nowhere near
    assert detectors.clear_of_ability_row((18, 1480, 252, 100), shape) is None  # wholly inside: the gate refuses
    assert detectors.clear_of_ability_row((18, 800, 0, 156), shape) is None  # degenerate (Neon N2, PR #155)


@pytest.mark.parametrize("top", [1446, 1447, 1448, 1449, 1450, 1449 + detectors.REF_ABILITY_ROW_CLOSED_SHIFT])
@pytest.mark.parametrize("high", [False, True])
def test_ad_gem_narrow_strip_fits_the_entire_press_on_first_try(monkeypatch, top, high):
    # Exercise both endpoints of sampling, tap jitter and drift. The preview can show the previous layout.
    class EdgeRandom(random.Random):
        def randint(self, a, b):
            assert a <= b
            return b if high else a

    sent = record_adb_taps(monkeypatch)
    hit = detectors.AdGemHit((18, top, 253, 156), (144, top + 78), "CLAIM")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: hit)
    rng = EdgeRandom()
    frame = _battle_frame()
    collector = GemCollector(FakeFrames(frame), copy.deepcopy(DEFAULT_CONFIG), tapper=Tapper(rng), rng=rng)
    aim = detectors.sample_ad_gem_point(hit.rect, frame.shape, rng=rng)
    assert aim is not None and 30 <= aim[0] <= 258 and top + 12 <= aim[1] <= top + 143
    assert collector._collect_ad_gem(trigger="ocr", rect=(18, 1385, 252, 156))
    assert collector.ad_count == 1
    (cmd,) = sent
    x, y, ex, ey = map(int, cmd.split()[2:6])
    for point in ((x, y), (ex, ey)):
        assert 18 <= point[0] < 271 and top <= point[1] < top + 156
        assert not detectors.in_ability_row(point, frame.shape)


@pytest.mark.parametrize("top", [1451, 1468])
def test_a_sliver_clear_of_the_ability_row_is_not_aimed_at(monkeypatch, top):
    # A 19px strip or less cannot fit both the button inset and the full travel of the press.
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False
    hit = detectors.AdGemHit(rect=(18, top, 252, 156), center=(144, top + 78), text="CLAIM")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: hit)
    tapped = record_adb_taps(monkeypatch)
    collector = GemCollector(FakeFrames(_battle_frame()), cfg, ad_delay_sec=(0.0, 0.0))
    collector.step_once()
    assert collector.ad_status == "skipped (in_ability_row)"
    assert collector.ad_count == 0 and collector.ad_pending_due_at is None
    assert tapped == []


def test_collector_ocr_triggers_floating_gem_vision(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["ad_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    fg_hit = detectors.FloatingGemHit(rect=(350, 650, 60, 60), center=(380, 680), score=0.92)
    monkeypatch.setattr(detectors, "detect_floating_gem", lambda frame: fg_hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    collector.step_once()

    assert collector.ad_count == 0
    assert collector.fg_count == 0  # tapped, not yet seen gone
    assert len(tapped) == 1


def _floating_gem_harness(monkeypatch, *, tries_to_hit: int, fresh_reads=lambda _n: True, center=(380, 680)):
    """A gem that leaves the field on the `tries_to_hit`-th tap (0: never). `fresh_reads(n)`: whether the n-th read of a
    fresh tap frame sees it. Returns the collector, its taps, the logged events and a tick that skips the short waits."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["ad_gems"]["enabled"] = False
    hit = detectors.FloatingGemHit(rect=(350, 650, 60, 60), center=center, score=0.92)
    frames = FakeFrames(_battle_frame())
    tapped: list[str] = []
    state = {"fresh": 0, "just_grabbed": False}
    grab = frames.grab_adb

    def grab_adb():
        state["just_grabbed"] = True
        return grab()

    frames.grab_adb = grab_adb

    def detect(_frame):
        fresh, state["just_grabbed"] = state["just_grabbed"], False
        if tries_to_hit and len(tapped) >= tries_to_hit:
            return None
        if fresh:
            state["fresh"] += 1
            return hit if fresh_reads(state["fresh"]) else None
        return hit

    monkeypatch.setattr(detectors, "detect_floating_gem", detect)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")
    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    events: list[str] = []
    log = collector.log
    monkeypatch.setattr(collector, "log", lambda msg, **kw: (events.append(kw.get("event")), log(msg, **kw)))

    def tick(n: int = 1, *, after: float = 3.0):
        for _ in range(n):
            collector.fg_last_scan -= after
            collector.fg_cooldown_until -= after
            collector.step_once()

    return collector, tapped, events, tick


def test_a_missed_floating_gem_is_tapped_again_with_no_cooldown_and_counted_once(monkeypatch):
    """Live 2026-12-21 15:51-15:53: one gem missed twice was logged as three pickups, 45 s apart."""
    collector, tapped, events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=3)
    tick(3)
    assert len(tapped) == 3 and collector.fg_count == 0
    assert events.count("floating_gem_missed") == 2
    tick(6)
    assert len(tapped) == 3 and collector.fg_count == 1
    assert events.count("floating_gem_collected") == 1
    assert collector.fg_status.startswith("cooldown")


def _gem_tap(monkeypatch, *, center: tuple[int, int], frame_age: float) -> tuple[int, int]:
    """Where the collector taps a gem that a fresh frame `frame_age` seconds old shows at `center`."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["ad_gems"]["enabled"] = False
    cfg["safety"]["jitter_px"] = 0
    frames = FakeFrames(_battle_frame())
    hit = detectors.FloatingGemHit(rect=(center[0] - 35, center[1] - 35, 70, 70), center=center, score=0.9)
    monkeypatch.setattr(detectors, "detect_floating_gem", lambda _frame: hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    spy = SpyTapper()
    collector = GemCollector(frames, cfg, tapper=spy, max_taps_per_sec=100.0)
    frames.adb_frame_taken_at = time.monotonic() - frame_age
    collector.step_once()
    assert len(spy.calls) == 1
    return spy.calls[0]["x"], spy.calls[0]["y"]


@pytest.mark.parametrize("center_y", [800.4, 1139.9])  # upgrade panel open, closed
@pytest.mark.parametrize("frame_age", [0.3, 1.0, 2.5, 3.6])
def test_a_floating_gem_is_tapped_where_it_will_be_not_where_the_frame_showed_it(monkeypatch, frame_age, center_y):
    """Live 2026-12-22 06:48-07:01: 48 taps landed behind one gem while a loaded machine was slow to deliver frames."""
    orbit = (539.5, center_y, 168.7)

    def at(deg: float) -> tuple[float, float]:
        return orbit[0] + orbit[2] * math.cos(math.radians(deg)), orbit[1] + orbit[2] * math.sin(math.radians(deg))

    shown = at(323.26)  # as recorded at 08:28:18
    x, y = _gem_tap(monkeypatch, center=(round(shown[0]), round(shown[1])), frame_age=frame_age)
    now_at = at(323.26 + 30.1 * frame_age)
    assert math.hypot(x - now_at[0], y - now_at[1]) < 20  # the gem is 70 px wide


def test_a_floating_gem_off_the_known_orbit_is_tapped_where_it_was_seen(monkeypatch):
    assert _gem_tap(monkeypatch, center=(380, 680), frame_age=2.5) == (380, 680)


def test_a_floating_gem_where_the_two_orbits_touch_is_read_again_before_a_tap(monkeypatch):
    """There the gem moves left on one circle and right on the other, and one frame cannot tell which it is on."""
    collector, tapped, _events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=1, center=(556, 968))
    tick(2)
    assert tapped == []
    tick()
    assert len(tapped) == 1  # still not clear: tapped where it was seen


def test_one_blind_read_is_not_a_pickup(monkeypatch):
    collector, tapped, _events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=2)
    real, blind = detectors.detect_floating_gem, {"left": 2}
    tick()

    def flicker(frame):
        if blind["left"]:
            blind["left"] -= 1
            return None
        return real(frame)

    monkeypatch.setattr(detectors, "detect_floating_gem", flicker)
    tick(2)
    assert collector.fg_count == 0 and len(tapped) == 1
    tick()
    assert len(tapped) == 2  # still there: tapped again


def test_a_gem_the_fresh_frame_misses_is_read_again_before_any_guess(monkeypatch):
    collector, tapped, _events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=1, fresh_reads=lambda n: n >= 3)
    tick(2)
    assert tapped == []
    tick()
    assert len(tapped) == 1  # aimed at the gem, not a three-tap guess along its orbit


def test_a_gem_that_never_leaves_is_given_up_on_and_never_counted(monkeypatch):
    collector, tapped, events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=0)
    tick(8)
    assert len(tapped) == 5 and collector.fg_count == 0 and "floating_gem_collected" not in events
    assert collector.fg_status.startswith("cooldown")


def test_a_tap_whose_result_was_never_seen_is_an_attempt(monkeypatch):
    collector, tapped, events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=1)
    tick()
    collector._fg_tapped_at -= 30.0  # a routine took the screen meanwhile
    tick(6)
    assert len(tapped) == 1 and collector.fg_count == 0
    assert events.count("floating_gem_attempted") == 1


def test_a_touch_right_after_the_tap_makes_it_an_attempt(monkeypatch):
    """The person may take the gem themselves, or end the run, while the hold keeps the bot from looking."""
    collector, _tapped, events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=1)
    tick()
    collector._touch_watch.last_touch_at = time.monotonic()
    tick()
    assert events.count("floating_gem_attempted") == 1
    collector._touch_watch.last_touch_at = None  # the hold is over
    collector._user_hold_since = None
    tick(6)
    assert collector.fg_count == 0 and "floating_gem_collected" not in events


def test_a_gem_still_there_after_an_interruption_is_tapped_again_without_the_cooldown(monkeypatch):
    collector, tapped, _events, tick = _floating_gem_harness(monkeypatch, tries_to_hit=2)
    tick()
    collector._fg_tapped_at -= 30.0
    tick(2)
    assert len(tapped) == 2


def test_collector_respects_individual_enabled_toggles(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    tapped: list[str] = []
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    collector.ad_next_timer_at = 0.0
    collector.fg_next_timer_at = 0.0
    collector.step_once()

    assert tapped == []
    assert collector.ad_status == "off"
    assert collector.fg_status == "off"


def test_collector_refuses_tap_when_foreground_blocked(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    cfg["floating_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.mumu.store/Ad", f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    collector.ad_next_timer_at = 0.0
    collector.step_once()

    assert tapped == []
    assert collector.ad_count == 0
    assert collector.foreground_blocker == "covered_by:com.mumu.store"


def test_collector_refuses_tap_inside_ability_row(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    # Ability row sits around y=1495..1615 in 1080x2560
    bad_hit = detectors.AdGemHit(rect=(60, 1510, 140, 80), center=(130, 1550), text="CLAIM 5")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: bad_hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, ad_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0)
    collector.step_once()

    assert tapped == []
    assert collector.ad_count == 0


def test_collector_status_matches_minimal_contract():
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = FakeFrames(_battle_frame())
    collector = GemCollector(frames, cfg)

    st = collector.status()
    assert set(st.keys()) == {
        "running",
        "mode",
        "ad_gems",
        "floating_gems",
        "run_flow",
        "run_rules",
        "profile",
        "telemetry",
        "stream",
        "battle",
        "scan",
        "setup_test",
        "routines",
        "battle_menu",
        "run_outlook",
        "recent",
        "no_progress",
        "stuck_cancelling",
    }
    assert set(st["profile"].keys()) == {
        "active_id",
        "active_name",
        "active_kind",
        "queued_id",
        "queued_name",
        "auto_continue",
        "auto_tournament",
        "next_id",
        "next_name",
        "next_source",
        "next_wait",
        "next_hold",
        "done",
        "screen",
        "nav_state",
        "verified_cards",
        "verified_modules",
    }
    assert set(st["telemetry"].keys()) == {
        "session_id",
        "iteration_id",
        "all_time_gems",
        "all_time_runs",
    }
    assert st["running"] is False
    assert st["mode"] == "ocr"
    assert st["ad_gems"] == {
        "enabled": True,
        "timer_interval_sec": 900.0,
        "status": "stopped",
        "next_timer_sec": None,
        "count": 0,
    }
    assert st["floating_gems"] == {
        "enabled": True,
        "timer_interval_sec": 300.0,
        "status": "stopped",
        "next_timer_sec": None,
        "count": 0,
    }
    assert st["stream"] == {"backend": "adb", "frame_size": [1080, 2560], "error": None}
    assert st["battle"] == {
        "live": True,
        "menu_state": "closed",
        "blocker": None,
        "wave": None,
        "tier": None,
        "elapsed_sec": None,
        "frozen": False,
        "coins_raw": None,
        "live_coins_per_hour": None,
        "live_coins_per_hour_fmt": None,
    }
    assert isinstance(st["recent"], list)

    # Stale foreground_blocker clears once passive idle check sees a healthy battle HUD
    collector.foreground_blocker = "covered_by:com.mumu.store"
    st_after = collector.status()
    assert st_after["battle"]["blocker"] is None
    assert collector.foreground_blocker is None


def test_collector_persists_structured_trigger_events_to_jsonl(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"

    frames = FakeFrames(_battle_frame())
    ad_hit = detectors.AdGemHit(rect=(40, 620, 180, 100), center=(130, 670), text="CLAIM 6")
    fg_hit = detectors.FloatingGemHit(rect=(350, 650, 60, 60), center=(380, 680), score=0.91)
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: ad_hit)
    monkeypatch.setattr(detectors, "detect_floating_gem", lambda frame: fg_hit)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: b"")

    collector = GemCollector(
        frames,
        cfg,
        ad_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        event_log_path=log_file,
    )
    collector.step_once()

    # Transition to obscured HUD and verify battle_waiting is logged once
    frames.frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    collector.step_once()
    collector.step_once()

    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    events = [row["event"] for row in lines]
    assert events == [
        "battle_live",
        "ad_gem_spotted",
        "tap_sent",
        "ad_gem_collected",
        "floating_gem_spotted",
        "tap_sent",
        "battle_waiting",
        "floating_gem_attempted",  # the battle was gone before the gem was seen gone
    ]
    ad_collected = next(row for row in lines if row["event"] == "ad_gem_collected")
    assert ad_collected["trigger"] == "ocr"
    assert ad_collected["count"] == 1
    assert "iso" in ad_collected and "ts" in ad_collected


def test_collector_auto_home_and_auto_battle_flow(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_home"] = True
    cfg["run_flow"]["auto_battle"] = True

    from towerpilot import screens

    obscured = np.zeros((2560, 1080, 3), dtype=np.uint8)
    frames = FakeFrames(obscured)
    stats_scr = screens.Screen(
        "game_stats", {"has_retry": False}, {"home": screens.Target("home", (549, 1663, 449, 148), "HOME", ("home",))}
    )
    home_scr = screens.Screen(
        "home", {"tier": None}, {"battle": screens.Target("battle", (300, 1970, 510, 160), "BATTLE", ("battle",))}
    )

    state = {"screen": "stats"}
    monkeypatch.setattr(
        screens,
        "identify",
        lambda frame: stats_scr if state["screen"] == "stats" else (home_scr if state["screen"] == "home" else screens.Screen("unknown", {}, {})),
    )
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(
        frames,
        cfg,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        event_log_path=log_file,
    )
    # 1) On GAME STATS -> taps HOME
    collector.step_once()
    assert len(tapped) == 1
    assert collector.runs_restarted == 0

    # 2) Transitions to Home after cooldown -> taps BATTLE
    state["screen"] = "home"
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert len(tapped) == 2
    assert collector.runs_restarted == 1

    events = [json.loads(line)["event"] for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert "end_stats_detected" in events
    assert "end_stats_home_tapped" in events
    assert "home_battle_detected" in events
    assert "home_battle_tapped" in events


def _home_start_harness(tmp_path, monkeypatch):
    """Home with BATTLE showing and Auto Re-Battle on, under the live 30 s Home start wait."""
    from towerpilot import screens

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_home"] = True
    cfg["run_flow"]["auto_battle"] = True
    frames = FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8))
    stats_scr = screens.Screen(
        "game_stats", {"has_retry": False}, {"home": screens.Target("home", (549, 1663, 449, 148), "HOME", ("home",))}
    )
    home_scr = screens.Screen(
        "home", {"tier": None}, {"battle": screens.Target("battle", (300, 1970, 510, 160), "BATTLE", ("battle",))}
    )
    state = {"screen": "home"}
    monkeypatch.setattr(
        screens,
        "identify",
        lambda frame: stats_scr if state["screen"] == "stats" else (home_scr if state["screen"] == "home" else screens.Screen("unknown", {}, {})),
    )
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")
    collector = GemCollector(
        frames, cfg, flow_delay_sec=(2.0, 4.0), home_start_delay_sec=30.0, max_taps_per_sec=100.0,
        event_log_path=tmp_path / "events.jsonl",
    )
    return collector, cfg, state, tapped


def _rescan(collector) -> None:
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0


def test_a_battle_start_waits_30_seconds_on_home_then_taps(tmp_path, monkeypatch):
    """The owner, 2026-12-06: start the next battle about 30 s after Home is seen."""
    collector, _cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    key, _target, due = collector._nav.pending_action
    assert key == "home_battle" and tapped == []
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS
    _rescan(collector)
    collector.step_once()  # Home still up, the wait still running: no tap yet
    assert tapped == [] and collector._nav.nav_state.startswith("tapping BATTLE in")
    collector._nav.pending_action = (key, _target, time.monotonic() - 0.1)  # the 30 s are up
    collector.step_once()
    assert len(tapped) == 1 and collector.runs_restarted == 1


def test_leaving_home_during_the_wait_cancels_the_battle_start(tmp_path, monkeypatch):
    collector, _cfg, state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    key, target, _due = collector._nav.pending_action
    state["screen"] = "stats"  # another screen took over while the start waited
    _rescan(collector)
    collector.step_once()
    assert collector._nav.pending_action is None
    events = (tmp_path / "events.jsonl").read_text(encoding="utf-8")
    assert "home_start_cancelled" in events
    assert not any("2050" in cmd for cmd in tapped)  # never the BATTLE point


def test_an_overlay_read_as_unknown_cancels_and_home_starts_the_wait_over(tmp_path, monkeypatch):
    """Sol S1 (#117 round 1): Daily Missions opened from Home reads as `unknown` on the preview. It cancels the start,
    and back on Home the 30 s start over instead of tapping BATTLE at the old deadline."""
    collector, _cfg, state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 29.0  # nearly 30 s on Home
    state["screen"] = "overlay"  # nothing identified: an overlay over Home
    _rescan(collector)
    collector.step_once()
    assert collector._nav.pending_action is None
    state["screen"] = "home"
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS and tapped == []


def test_the_wait_counts_from_nav_s_own_tap_onto_home(tmp_path, monkeypatch):
    """Sol S2 (#117 round 1): after a run, nav taps HOME and waits out its 15 s cooldown before it reads Home. The
    30 s count from the HOME tap, so BATTLE comes about 30 s after Home, not 45 s."""
    collector, _cfg, state, tapped = _home_start_harness(tmp_path, monkeypatch)
    state["screen"] = "stats"
    collector.step_once()
    key, target, _due = collector._nav.pending_action
    assert key == "end_stats_home"
    collector._nav.pending_action = (key, target, time.monotonic() - 0.1)  # its usual 2-4 s went by
    collector.step_once()
    assert len(tapped) == 1  # End Stats -> HOME
    collector._nav._home_reached_at -= 15.0  # the post-tap cooldown went by
    state["screen"] = "home"
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 10.0 <= due - time.monotonic() <= 15.0 + _CLOCK_EPS


def test_a_gap_in_watching_drops_the_wait_and_starts_it_over(tmp_path, monkeypatch):
    """Sol S3 (#117 round 1): a scan or routine owned the screen and nav was not stepped. Its old deadline goes, and
    the next Home read starts a fresh 30 s."""
    collector, _cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 29.0
    collector._nav._last_step_at -= 20.0  # nav not stepped for 20 s
    key, target, _due = collector._nav.pending_action
    collector._nav.pending_action = (key, target, time.monotonic() - 0.1)  # and the old deadline has passed
    _rescan(collector)
    collector.step_once()
    assert tapped == []
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS


def test_an_overlay_read_after_nav_s_home_tap_restarts_the_wait(tmp_path, monkeypatch):
    """Sol S1 (#117 round 2): an overlay over Home read between nav's HOME tap and the countdown (outside the wait)
    also resets the clock, so BATTLE still comes a full 30 s after Home is back."""
    collector, _cfg, state, tapped = _home_start_harness(tmp_path, monkeypatch)
    state["screen"] = "stats"
    collector.step_once()
    key, target, _due = collector._nav.pending_action
    collector._nav.pending_action = (key, target, time.monotonic() - 0.1)
    collector.step_once()
    assert len(tapped) == 1  # End Stats -> HOME
    collector._nav._home_reached_at -= 15.0
    state["screen"] = "overlay"
    _rescan(collector)
    collector.step_once()
    state["screen"] = "home"
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS


def test_harvesting_off_and_on_restarts_the_wait(tmp_path, monkeypatch):
    """Sol S3 (#117 round 2): a short Harvesting stop is not watched either: the wait starts over."""
    collector, _cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 29.0
    collector.running, collector._thread = True, None  # a loop that already exited: stop() finishes it here
    collector.stop()
    assert collector._nav.pending_action is None and collector._nav._home_reached_at is None
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS and tapped == []


def test_a_routine_taking_the_screen_drops_the_wait(tmp_path, monkeypatch):
    """Sol S3 (#117 round 2): a routine owned the screen for a tick, however short: the wait starts over."""
    collector, _cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 29.0
    monkeypatch.setattr(collector, "_tick_routine", lambda frame, now: True)
    collector.step_once()
    assert collector._nav.pending_action is None and collector._nav._home_reached_at is None
    monkeypatch.setattr(collector, "_tick_routine", lambda frame, now: False)
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS and tapped == []


def test_a_profile_switch_on_home_keeps_the_home_clock(tmp_path, monkeypatch):
    """Sol S2 (#117 round 3): nav picking the next (queued) profile on Home resets its verification, not the time Home
    has been up: BATTLE still comes 30 s after Home, not 45 s."""
    collector, _cfg, _state, _tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 15.0
    collector._nav.reset_verification(clear_presets=True, clear_tier=True)  # what a new next profile does
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 10.0 <= due - time.monotonic() <= 15.0 + _CLOCK_EPS


def _set_flow(collector, **flow) -> None:
    """A dashboard Run Flow change: a new config, as the app passes it (never the collector's own dict mutated)."""
    new = copy.deepcopy(collector._cfg)
    new["run_flow"].update(flow)
    collector.reconfigure(new)


def test_switching_auto_battle_on_while_on_home_starts_the_30_seconds_then(tmp_path, monkeypatch):
    collector, _cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    _set_flow(collector, auto_battle=False)
    collector.step_once()  # Auto Re-Battle off: Home is watched, nothing scheduled
    assert collector._nav.pending_action is None
    collector._nav._home_reached_at -= 300.0  # five minutes on Home
    _set_flow(collector, auto_battle=True)
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS and tapped == []


def test_another_run_flow_switch_keeps_the_wait(tmp_path, monkeypatch):
    """Sol S5 (#117 round 4): only Auto Re-Battle restarts the wait; Direct Retry switched on meanwhile does not."""
    collector, _cfg, _state, _tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    collector._nav._home_reached_at -= 25.0
    _set_flow(collector, auto_retry=True)  # drops the pending start (Run Flow changed); Home has been up 25 s
    _rescan(collector)
    collector.step_once()
    _key, _target, due = collector._nav.pending_action
    assert 2.0 <= due - time.monotonic() <= 5.0 + _CLOCK_EPS  # the usual flow delay is the floor


def test_the_live_home_start_delay_is_30_seconds(monkeypatch):
    """Sol S4 (#117 round 1): the tests above pass their own delay; this pins the production default."""
    monkeypatch.undo()  # conftest zeroes it for tests that are not about the wait
    collector = GemCollector(FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8)), copy.deepcopy(DEFAULT_CONFIG))
    assert collector._nav._ctx.home_start_delay_sec == 30.0


def test_turning_auto_battle_off_during_the_wait_cancels_the_battle_start(tmp_path, monkeypatch):
    collector, cfg, _state, tapped = _home_start_harness(tmp_path, monkeypatch)
    collector.step_once()
    assert collector._nav.pending_action is not None
    cfg["run_flow"]["auto_battle"] = False
    collector._nav.pending_action = (*collector._nav.pending_action[:2], time.monotonic() - 0.1)  # even once due
    collector.step_once()
    assert collector._nav.pending_action is None and tapped == []


def test_floating_gem_burst_rechecks_each_tap_and_aborts_when_covered(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    cfg["ad_gems"]["enabled"] = False

    frames = FakeFrames(_battle_frame())
    tapped: list[str] = []
    # First tap sees game unobstructed; second tap sees an overlay covering the game
    windows_seq = iter([
        [f"{adb.GAME_PKG}/Activity"],
        ["com.mumu.store/Promo", f"{adb.GAME_PKG}/Activity"],
    ])
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: next(windows_seq))
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, fg_taps_per_burst=3, max_taps_per_sec=100.0)
    collector.fg_next_timer_at = 0.0
    collector.step_once()

    assert len(tapped) == 1


def test_collector_stop_cancels_in_flight_tap_dispatch(monkeypatch):
    import threading

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    cfg["floating_gems"]["enabled"] = False

    entered_capture = threading.Event()
    release_capture = threading.Event()
    frame = _battle_frame()

    class BlockingFrames(FakeFrames):
        def grab_adb(self):
            entered_capture.set()
            release_capture.wait(timeout=2.0)
            return self.frame.copy()

    frames = BlockingFrames(frame)
    tapped: list[str] = []
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, max_taps_per_sec=100.0)
    collector.start()
    collector.ad_next_timer_at = 0.0
    assert entered_capture.wait(timeout=2.0)

    stopper = threading.Thread(target=collector.stop)
    stopper.start()
    # Wait briefly for stop() to signal _stop_event before releasing grab_adb()
    deadline = time.monotonic() + 1.0
    while not collector._stop_event.is_set() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert collector._stop_event.is_set()
    release_capture.set()
    stopper.join(timeout=2.0)

    assert tapped == []


def test_run_flow_still_runs_when_battle_only_is_false_and_does_not_fall_through(monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["safety"]["battle_only"] = False
    cfg["mode"] = "timer"
    cfg["ad_gems"]["enabled"] = True
    cfg["floating_gems"]["enabled"] = False
    cfg["run_flow"]["auto_home"] = True

    from towerpilot import screens

    frames = FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8))
    stats_scr = screens.Screen(
        "game_stats", {"has_retry": False}, {"home": screens.Target("home", (549, 1663, 449, 148), "HOME", ("home",))}
    )
    monkeypatch.setattr(screens, "identify", lambda frame: stats_scr)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(frames, cfg, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0)
    collector.ad_next_timer_at = 0.0
    collector.step_once()
    # Only the HOME tap fires; gem collection does NOT fall through on the stale End Stats frame
    assert len(tapped) == 1
    assert collector.flow_status == "tapped HOME"


def test_failed_ocr_attempt_backs_off_and_capture_errors_dedup(tmp_path, monkeypatch):
    import json

    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False

    class FailingGrabFrames(FakeFrames):
        def __init__(self, frame):
            super().__init__(frame)
            self.adb_calls = 0

        def grab_adb(self):
            self.adb_calls += 1
            raise RuntimeError("adb offline")

    frames = FailingGrabFrames(_battle_frame())
    hit = detectors.AdGemHit(rect=(40, 620, 180, 100), center=(130, 670), text="CLAIM 6")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: hit)

    collector = GemCollector(frames, cfg, ad_delay_sec=(0.0, 0.0), event_log_path=log_file)
    collector.step_once()
    collector.step_once()
    collector.step_once()
    # Pending state cleared and 5s backoff prevented hammering grab_adb on subsequent passes
    assert frames.adb_calls == 1
    assert collector.ad_pending_due_at is None
    assert collector.ad_cooldown_until > time.monotonic()

    # Repeated identical capture errors log only once
    class BrokenPreview(FakeFrames):
        def latest_or_grab(self, max_age_sec: float = 1.2):
            raise RuntimeError("stream disconnected")

    c2 = GemCollector(BrokenPreview(_battle_frame()), cfg, event_log_path=log_file)
    c2.step_once()
    c2.step_once()
    c2.step_once()
    rows = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    cap_errs = [r for r in rows if r["event"] == "capture_error"]
    assert len(cap_errs) == 1


def test_status_blanks_last_run_wave_on_a_known_off_battle_screen(tmp_path):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    collector = GemCollector(FakeFrames(_battle_frame()), cfg, event_log_path=tmp_path / "events.jsonl")
    collector.current_wave = 8996

    for screen, shown in (
        ("home", None), ("cards", None), ("modules", None), ("game_stats", 8996), ("battle", 8996), ("unknown", 8996),
    ):
        collector.navigator.current_screen = screen
        assert collector.status()["battle"]["wave"] == shown, screen
    assert collector.current_wave == 8996  # the run ledger fallback and Setup Test still read the real wave


def test_gem_status_says_off_battle_only_on_a_known_off_battle_screen(tmp_path):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "timer"
    blank = np.zeros((2560, 1080, 3), dtype=np.uint8)  # no battle HUD: the guard reads hud_obscured
    collector = GemCollector(FakeFrames(blank), cfg, event_log_path=tmp_path / "events.jsonl")

    collector.navigator.current_screen = "home"
    collector.step_once()
    assert collector.fg_status == "waiting (off_battle)"
    assert collector.ad_status == "waiting (off_battle)"

    collector.navigator.current_screen = "unknown"
    collector.step_once()
    assert collector.fg_status == "waiting (hud_obscured)"
    assert collector.ad_status == "waiting (hud_obscured)"

