"""Property-based parity between status()['run_outlook'] and what the navigator actually does.

The outlook is a pure status-time mirror of navigator decisions. These tests never copy navigator logic: they read the
outlook, let the real navigator tick against a simulated game with every tap going to a spy, and compare.

  * will_start False  -> no start-class tap (BATTLE / RETRY / RESUME) is ever dispatched afterwards
  * will_start True   -> a start-class tap is dispatched within the tick window
  * will_start None   -> nothing is asserted
  * status() is a pure read: it never moves nav hold state, pending actions or the tap log
"""
from __future__ import annotations

import copy
import tempfile
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from tests.test_nav import (
    SpyFrames,
    SpyTapper,
    _make_game_stats_screen,
    _make_home_screen,
    _point_in_rect,
    _tick_now,
)
from towerpilot import adb, detectors, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.nav import run_outlook
from towerpilot.profiles import ProfileStore
from towerpilot.telemetry import Telemetry

_TICKS = 10
_CEILING_TIER = 11  # highest unlocked tier of the simulated account; tier_next stalls here like the real button
_TRUE_MIN_TICKS_LEFT = 4  # a True readout needs a few ticks to schedule and dispatch the start tap
_NOW_QUIET, _NOW_OPEN = datetime(2026, 11, 27, 23, 30), datetime(2026, 11, 27, 12, 0)

_PROP = settings(max_examples=60, deadline=None, derandomize=True)

_flow_st = st.fixed_dictionaries(
    {key: st.booleans() for key in ("auto_home", "auto_battle", "auto_retry", "auto_resume")}
)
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


def _is_start_tap(screen: str, x: int, y: int) -> bool:
    if screen == "home":
        return _point_in_rect(x, y, detectors.REF_HOME_BATTLE_BTN)  # BATTLE and RESUME share the button
    if screen == "game_stats":
        return _point_in_rect(x, y, screens.REF_STATS_DEFAULT_RETRY)
    return False


def _build(tmp: Path, monkeypatch: pytest.MonkeyPatch, sc: dict[str, Any]) -> tuple[GemCollector, SpyTapper, list[int]]:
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

    def fake_identify(_frame: Any) -> screens.Screen:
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
        elif cur == "game_stats" and _point_in_rect(x, y, screens.REF_STATS_DEFAULT_HOME):
            sim["screen"] = "home"
        elif cur == "home" and _point_in_rect(x, y, screens.REF_HOME_TIER_NEXT):
            sim["tier"] = min(_CEILING_TIER, sim["tier"] + 1)
        elif cur == "home" and _point_in_rect(x, y, screens.REF_HOME_TIER_PREV):
            sim["tier"] = max(1, sim["tier"] - 1)

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(
        detectors, "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter", "10T + 5T = 15T"),
    )
    tapper = SpyTapper(on_tap=on_tap)
    now = _NOW_QUIET if sc["now_in_quiet"] else _NOW_OPEN
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=tmp / "events.jsonl"), now_local_fn=lambda: now,
    )
    collector.running = True
    return collector, tapper, starts


def _nav_fingerprint(collector: GemCollector, tapper: SpyTapper) -> dict[str, Any]:
    nav = collector.navigator
    return {
        "hold_reason": nav.hold_reason,
        "nav_state": nav.nav_state,
        "pending_start_ids": tuple(nav.pending_start_ids),
        "flow_pending_action": collector.flow_pending_action,
        "flow_hold_reason": collector.flow_hold_reason,
        "taps": [(c["x"], c["y"], c["reason"]) for c in tapper.calls],
    }


def _outlook(collector: GemCollector) -> dict[str, Any]:
    return collector.status()["run_outlook"]


@_PROP
@given(sc=_scenario_st)
def test_outlook_will_start_matches_what_the_navigator_dispatches(sc: dict[str, Any]):
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        collector, tapper, starts = _build(Path(tmp), mp, sc)
        readouts: list[tuple[int, bool | None, dict[str, Any]]] = []
        for i in range(_TICKS):
            out = _outlook(collector)
            readouts.append((i, out["will_start"], out))
            _tick_now(collector)
            if starts:
                break

        for i, will_start, out in readouts:
            if will_start is False:
                assert not starts, f"outlook {out['code']!r} said no start from tick {i} but a start tap fired: {sc}"
            elif will_start is True and i <= _TICKS - _TRUE_MIN_TICKS_LEFT:
                assert starts, f"outlook {out['code']!r} promised a start from tick {i} but none fired: {sc}"


@_PROP
@given(sc=_scenario_st, extra_reads=st.integers(1, 4))
def test_status_is_side_effect_free_for_nav_state_and_taps(sc: dict[str, Any], extra_reads: int):
    with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as mp:
        collector, tapper, starts = _build(Path(tmp), mp, sc)
        for _ in range(_TICKS):
            before = _nav_fingerprint(collector, tapper)
            first = _outlook(collector)
            for _ in range(extra_reads):
                collector.status()
            assert _nav_fingerprint(collector, tapper) == before
            assert _outlook(collector) == first  # deterministic for equal inputs
            _tick_now(collector)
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
