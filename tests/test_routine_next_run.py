"""An auto routine's next run is its last finish plus the interval set now (the owner, 2026-12-07)."""
from __future__ import annotations

import copy

import pytest

from tests.support.fakes import make_collector

TASK = "event_missions"


def _collector(monkeypatch, interval_min: int = 240):
    col, _ = make_collector()
    col._cfg["routines"]["auto_claim_event"] = True
    col._cfg["routines"]["event_interval_min"] = interval_min
    started: list[str] = []
    monkeypatch.setattr(col._battle_menu, "start", lambda task, **kw: started.append(task))
    for task in col._auto_routine_next_at:  # only the routine under test is due
        col._auto_routine_next_at[task] = float("inf")
    col._auto_routine_next_at[TASK] = 0.0
    return col, started


def _set_interval(col, minutes: int) -> None:
    cfg = copy.deepcopy(col._cfg)
    cfg["routines"]["event_interval_min"] = minutes
    col.reconfigure(cfg)


def test_the_next_run_counts_from_the_finish_not_the_start(monkeypatch):
    col, started = _collector(monkeypatch)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert started == [TASK]
    col._battle_menu.last_finished_mono[TASK] = 1090.0  # the routine took 90 s
    col._start_due_auto_routine(1091.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1090.0 + 240 * 60)
    assert started == [TASK]


def test_a_failed_or_manual_finish_also_restarts_the_wait(monkeypatch):
    """Any finish the engine records counts: an aborted auto run, a manual Run, a Claim all run."""
    col, started = _collector(monkeypatch)
    col._auto_routine_next_at[TASK] = 5000.0
    col._battle_menu.last_finished_mono[TASK] = 2000.0  # e.g. a manual Run that finished at 2000
    col._start_due_auto_routine(2001.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(2000.0 + 240 * 60)
    assert started == []


def test_changing_the_interval_moves_the_next_run_from_the_last_finish(monkeypatch):
    col, _started = _collector(monkeypatch, interval_min=480)
    col._start_due_auto_routine(1000.0, entry="battle")
    col._battle_menu.last_finished_mono[TASK] = 1060.0
    col._start_due_auto_routine(1061.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1060.0 + 480 * 60)
    _set_interval(col, 240)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1060.0 + 240 * 60)


def test_changing_the_interval_before_any_finish_counts_from_the_start(monkeypatch):
    """A run cancelled before it finished records no finish: its start is the anchor, as before."""
    col, _started = _collector(monkeypatch, interval_min=480)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 480 * 60)
    _set_interval(col, 60)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 60 * 60)


def test_switching_auto_on_still_runs_soon_after_an_earlier_finish(monkeypatch):
    col, started = _collector(monkeypatch)
    col._battle_menu.last_finished_mono[TASK] = 10.0  # finished long ago, before auto was switched on again
    cfg = copy.deepcopy(col._cfg)
    cfg["routines"]["auto_claim_event"] = False
    col.reconfigure(cfg)
    cfg = copy.deepcopy(cfg)
    cfg["routines"]["auto_claim_event"] = True
    col.reconfigure(cfg)
    due = col._auto_routine_next_at[TASK]
    col._start_due_auto_routine(due + 0.1, entry="battle")
    assert started == [TASK]


def test_a_start_that_raises_backs_off_30_s_even_after_an_interval_change(monkeypatch):
    col, _started = _collector(monkeypatch)

    def refuse(task, **kw):
        raise RuntimeError("Battle Menu routines require a live battle on screen")

    monkeypatch.setattr(col._battle_menu, "start", refuse)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1030.0)
    _set_interval(col, 60)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1030.0)


def test_the_engine_records_when_a_routine_finished_or_aborted():
    col, _ = make_collector()
    engine = col._battle_menu
    engine.task, engine.active = "daily_quests", True
    engine._finish({"claimed": 0}, "Daily Quests checked (0 claimed)")
    assert engine.last_finished_mono["daily_quests"] > 0
    engine.task, engine.active = "guild_rewards", True
    engine._abort("Claim target did not clear after 3 attempts (guild_chest)", notify=False)
    assert engine.last_finished_mono["guild_rewards"] >= engine.last_finished_mono["daily_quests"]
