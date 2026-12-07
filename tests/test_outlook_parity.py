"""Property-based parity between status()['run_outlook'] and what the navigator actually does.

The outlook is a pure status-time mirror of navigator decisions. These tests never copy navigator logic: they read the
outlook, let the real navigator tick against a simulated game with every tap going to a spy, and compare.

  * will_start False  -> no start-class tap (BATTLE / RETRY / RESUME) is ever dispatched afterwards
  * will_start True   -> a start-class tap is dispatched within the tick window
  * will_start None   -> nothing is asserted
  * status() is a pure read: it never moves nav hold state, pending actions or the tap log

Time: the navigator schedules every tap `flow_delay_sec` ahead (like live) and the test advances a fake monotonic
clock past that delay between ticks, so the outlook is read while the navigator has seen the screen and planned its
tap but not fired it yet. With a zero delay the start tap fires on the first tick and no True readout is reachable.
"""
from __future__ import annotations

import copy
import tempfile
import time
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pytest
from hypothesis import event, given, settings
from hypothesis import strategies as st

from tests.support.fakes import FakeFrames, SpyTapper, record_adb_taps, tick_now
# Same screen builders tests/support/fakes.py imports; its fake_identify cannot render a Home RESUME button.
from tests.test_nav import _make_game_stats_screen, _make_home_screen
from towerpilot import collector as collector_mod
from towerpilot import detectors, run_rules, screens
from towerpilot import nav as nav_mod
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.nav import run_outlook
from towerpilot.profiles import ProfileStore
from towerpilot.telemetry import Telemetry

_TICKS = 16
_TRUE_MIN_TICKS_LEFT = 8  # a True readout may still need a tier change (schedule, fire, verify) before the start tap
_CEILING_TIER = 11  # highest unlocked tier of the simulated account; tier_next stalls here like the real button
_DELAY_SEC = 1.0  # > 0.05 so the navigator schedules instead of tapping on the tick it first sees a screen
_TICK_SEC = 1.5  # fake clock advance per tick: every scheduled tap is due on the next tick
_NOW_QUIET, _NOW_OPEN = datetime(2026, 11, 27, 23, 30), datetime(2026, 11, 27, 12, 0)

_PROP = settings(max_examples=60, deadline=None, derandomize=True)

_flow_st = st.fixed_dictionaries(
    {key: st.booleans() for key in ("auto_home", "auto_battle", "auto_retry", "auto_resume")}
)
# Every fact free: mostly lands on a False readout (some toggle off or some rule holds).
_scenario_st = st.fixed_dictionaries({
    "flow": _flow_st,
    "start": st.sampled_from(["game_stats", "home", "home_resume"]),
    "finish_and_stop": st.booleans(),
    "max_runs": st.integers(0, 2),
    "runs_done": st.integers(0, 2),
    "quiet_enabled": st.booleans(),
    "now_in_quiet": st.booleans(),
    "expected_tier": st.sampled_from([0, 9, 10]),
    "detected_tier": st.sampled_from([9, 10]),
    "auto_continue": st.booleans(),
    "queued_push": st.booleans(),
    "push_enabled": st.booleans(),
    "push_blocked": st.booleans(),
})
# Biased toward states the navigator can start from (start toggles on, no rule holding), so True readouts occur.
_startable_st = st.fixed_dictionaries({
    "flow": st.fixed_dictionaries({
        "auto_home": st.just(True), "auto_battle": st.just(True),
        "auto_retry": st.booleans(), "auto_resume": st.just(True),
    }),
    "start": st.sampled_from(["game_stats", "home", "home_resume"]),
    "finish_and_stop": st.just(False),
    "max_runs": st.sampled_from([0, 2]),
    "runs_done": st.integers(0, 1),
    "quiet_enabled": st.booleans(),
    "now_in_quiet": st.just(False),
    "expected_tier": st.sampled_from([0, 9, 10]),
    "detected_tier": st.sampled_from([9, 10]),
    "auto_continue": st.booleans(),
    "queued_push": st.just(False),
    "push_enabled": st.booleans(),
    "push_blocked": st.booleans(),
})
# GAME STATS with RETRY on and the farm profile running again (Tier Push off), where a direct RETRY is reachable.
_retry_st = st.fixed_dictionaries({
    "flow": st.fixed_dictionaries({
        "auto_home": st.booleans(), "auto_battle": st.booleans(),
        "auto_retry": st.just(True), "auto_resume": st.booleans(),
    }),
    "start": st.just("game_stats"),
    "finish_and_stop": st.just(False),
    "max_runs": st.sampled_from([0, 2]),
    "runs_done": st.integers(0, 1),
    "quiet_enabled": st.booleans(),
    "now_in_quiet": st.just(False),
    "expected_tier": st.sampled_from([0, 9, 10]),
    "detected_tier": st.sampled_from([9, 10]),
    "auto_continue": st.booleans(),
    "queued_push": st.just(False),
    "push_enabled": st.just(False),
    "push_blocked": st.booleans(),
})
_parity_st = st.one_of(_scenario_st, _startable_st, _retry_st)


def _in_rect(x: int, y: int, rect: tuple[int, int, int, int]) -> bool:
    rx, ry, rw, rh = rect
    return rx <= x <= rx + rw and ry <= y <= ry + rh


def _is_start_tap(screen: str, x: int, y: int) -> bool:
    if screen == "home":
        return _in_rect(x, y, detectors.REF_HOME_BATTLE_BTN)  # BATTLE and RESUME share the button
    if screen == "game_stats":
        return _in_rect(x, y, screens.REF_STATS_DEFAULT_RETRY)
    return False


class _Clock:
    """Stand-in for the `time` module inside collector and nav only: monotonic() is frozen except where the test
    advances it; every other attribute is the real module's."""

    def __init__(self) -> None:
        self.t = time.monotonic()

    def monotonic(self) -> float:
        return self.t

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _build(
    tmp: Path, monkeypatch: pytest.MonkeyPatch, sc: dict[str, Any],
) -> tuple[GemCollector, SpyTapper, list[int], Callable[[], None]]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = dict(sc["flow"])
    cfg["run_rules"].update({
        "finish_and_stop": sc["finish_and_stop"], "max_runs": sc["max_runs"], "expected_tier": sc["expected_tier"],
        "no_start_enabled": sc["quiet_enabled"], "no_start_from": "23:00", "no_start_until": "07:00",
    })
    store = ProfileStore(tmp / "profiles.json")
    store.seed_from_config(cfg)
    farm = store.get("farm-default")
    farm["runtime"]["runs_completed"] = sc["runs_done"]
    store.upsert(farm)
    push = store.get("tier-push")
    push["enabled"] = sc["push_enabled"]
    push["window"] = {"enabled": sc["push_blocked"], "from": "01:00", "until": "02:00"}
    store.upsert(push)
    store.set_auto_continue(sc["auto_continue"])
    if sc["queued_push"]:
        store.queue_next("tier-push")

    sim: dict[str, Any] = {
        "screen": "game_stats" if sc["start"] == "game_stats" else "home",
        "resume": sc["start"] == "home_resume",
        "tier": sc["detected_tier"],
    }
    starts: list[int] = []

    def identify(_frame: Any) -> screens.Screen:
        if sim["screen"] == "game_stats":
            return _make_game_stats_screen(tier=sim["tier"])
        if sim["screen"] == "home":
            return _make_home_screen(tier=sim["tier"], has_resume=sim["resume"])
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def on_tap(rec: dict[str, Any]) -> None:
        x, y, cur = rec["x"], rec["y"], sim["screen"]
        if _is_start_tap(cur, x, y):
            starts.append(len(tapper.calls))
            sim["screen"] = "battle"
        elif cur == "game_stats" and _in_rect(x, y, screens.REF_STATS_DEFAULT_HOME):
            sim["screen"] = "home"
        elif cur == "home" and _in_rect(x, y, screens.REF_HOME_TIER_NEXT):
            sim["tier"] = min(_CEILING_TIER, sim["tier"] + 1)
        elif cur == "home" and _in_rect(x, y, screens.REF_HOME_TIER_PREV):
            sim["tier"] = max(1, sim["tier"] - 1)

    record_adb_taps(monkeypatch)
    monkeypatch.setattr(screens, "identify", identify)
    monkeypatch.setattr(
        detectors, "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter", "10T + 5T = 15T"),
    )
    clock = _Clock()
    monkeypatch.setattr(collector_mod, "time", clock)
    monkeypatch.setattr(nav_mod, "time", clock)
    tapper = SpyTapper(on_tap=on_tap)
    now = _NOW_QUIET if sc["now_in_quiet"] else _NOW_OPEN
    collector = GemCollector(
        FakeFrames(backend="mumu"), cfg, tapper=tapper, flow_delay_sec=(_DELAY_SEC, _DELAY_SEC),
        max_taps_per_sec=100.0, profile_store=store, telemetry=Telemetry(event_log_path=tmp / "events.jsonl"),
        now_local_fn=lambda: now,
    )
    collector.running = True

    def tick() -> None:
        clock.t += _TICK_SEC
        tick_now(collector)

    return collector, tapper, starts, tick


def _nav_fingerprint(collector: GemCollector, tapper: SpyTapper) -> dict[str, Any]:
    nav = collector.navigator
    return {
        "hold_reason": nav.hold_reason,
        "nav_state": nav.nav_state,
        "pending_start_ids": tuple(nav.pending_start_ids),
        "pending_action": nav.pending_action,
        "flow_pending_action": collector.flow_pending_action,
        "flow_hold_reason": collector.flow_hold_reason,
        "taps": [(c["x"], c["y"], c["reason"]) for c in tapper.calls],
    }


def _outlook(collector: GemCollector) -> dict[str, Any]:
    return collector.status()["run_outlook"]


def _check_parity(sc: dict[str, Any], checked: Counter[tuple[bool, str]]) -> None:
    """One scenario: read the outlook before every tick, then hold each readout to what the navigator did."""
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        collector, _tapper, starts, tick = _build(Path(tmp), mp, sc)
        readouts: list[tuple[int, bool | None, dict[str, Any]]] = []
        for i in range(_TICKS):
            out = _outlook(collector)
            readouts.append((i, out["will_start"], out))
            tick()
            if starts:
                break

    for i, will_start, out in readouts:
        if will_start is False:
            assert not starts, f"outlook {out['code']!r} said no start before tick {i} but a start tap fired: {sc}"
            checked[(False, out["code"])] += 1
        elif will_start is True and i <= _TICKS - _TRUE_MIN_TICKS_LEFT:
            assert starts, f"outlook {out['code']!r} promised a start before tick {i} but none fired: {sc}"
            checked[(True, out["code"])] += 1
        event(f"will_start={will_start} code={out['code']}")
    event(f"start_tap={bool(starts)}")


def test_outlook_will_start_matches_what_the_navigator_dispatches():
    checked: Counter[tuple[bool, str]] = Counter()

    @_PROP
    @given(sc=_parity_st)
    def run(sc: dict[str, Any]) -> None:
        _check_parity(sc, checked)

    run()

    # Guard against a vacuous pass: both implications must actually have been exercised, on every route the
    # outlook can promise a start by and on the False codes a toggle or a profile rule produces.
    true_codes = {code for (ws, code) in checked if ws is True}
    false_codes = {code for (ws, code) in checked if ws is False}
    assert {"home_battle", "resume", "retry"} <= true_codes, dict(checked)
    assert {"next_hold", "auto_battle_off", "auto_resume_off", "flow_off"} <= false_codes, dict(checked)
    assert sum(n for (ws, _c), n in checked.items() if ws is True) >= 20, dict(checked)


@_PROP
@given(sc=_parity_st, extra_reads=st.integers(1, 4))
def test_status_is_side_effect_free_for_nav_state_and_taps(sc: dict[str, Any], extra_reads: int):
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        collector, tapper, starts, tick = _build(Path(tmp), mp, sc)
        for _ in range(_TICKS):
            before = _nav_fingerprint(collector, tapper)
            first = _outlook(collector)
            for _ in range(extra_reads):
                collector.status()
            assert _nav_fingerprint(collector, tapper) == before
            assert _outlook(collector) == first  # deterministic for equal inputs
            tick()
            if starts:
                break


_outlook_kwargs_st = st.fixed_dictionaries({
    "running": st.booleans(),
    "flow": _flow_st,
    "screen": st.sampled_from(["battle", "game_stats", "home", "cards", "modules", "unknown"]),
    "resume_pending": st.booleans(),
    "hold_reason": st.sampled_from([None, "nav_verify_failed", "preset_missing", "no_start_window", "auto_continue_off"]),
    "pending_start": st.booleans(),
    "next_hold": st.sampled_from([None, "max_runs", "no_start_window", "finish_and_stop"]),
    "tier_hold": st.sampled_from([None, "tier_mismatch"]),
    "retry_ok": st.booleans(),
    "run_settled": st.booleans(),
    "foreground_blocker": st.sampled_from([None, "covered_by:other"]),
    "scan_queued": st.booleans(),
})


@_PROP
@given(kwargs=_outlook_kwargs_st)
def test_run_outlook_is_deterministic_and_does_not_mutate_its_inputs(kwargs: dict[str, Any]):
    snapshot = copy.deepcopy(kwargs)
    first = run_outlook(**kwargs)
    assert run_outlook(**kwargs) == first
    assert kwargs == snapshot
    assert first["will_start"] in (True, False, None)
    assert isinstance(first["text"], str) and first["text"]


def _favourable(start: str) -> dict[str, Any]:
    return {
        "flow": {"auto_home": True, "auto_battle": True, "auto_retry": True, "auto_resume": True},
        "start": start, "finish_and_stop": False, "max_runs": 0, "runs_done": 0, "quiet_enabled": False,
        "now_in_quiet": False, "expected_tier": 0, "detected_tier": 9, "auto_continue": True,
        "queued_push": False, "push_enabled": True, "push_blocked": False,
    }


@pytest.mark.parametrize("start", ["game_stats", "home", "home_resume"])
def test_favourable_scenario_reads_will_start_true_and_a_start_tap_follows(start: str, tmp_path: Path, monkeypatch):
    """Deterministic anchor for the property: one tick in (screen seen, start tap scheduled, not fired) the readout
    is True, and the navigator then really dispatches a start-class tap."""
    collector, _tapper, starts, tick = _build(tmp_path, monkeypatch, _favourable(start))
    assert _outlook(collector)["will_start"] is None  # no frame seen yet
    tick()
    out = _outlook(collector)
    assert out["will_start"] is True, out
    assert not starts
    for _ in range(_TICKS):
        tick()
        if starts:
            break
    assert starts, f"readout was True ({out['code']!r}) but no start tap fired"
