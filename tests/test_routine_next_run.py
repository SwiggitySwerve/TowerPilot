"""An auto routine's next run is its last finish plus the interval set now (the owner, 2026-12-07)."""
from __future__ import annotations

import copy
import time

import pytest

from towerpilot.routines.engine import RoutinePhase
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


def _set_routines(col, **values) -> None:
    cfg = copy.deepcopy(col._cfg)
    cfg["routines"].update(values)
    col.reconfigure(cfg)


def test_the_next_run_counts_from_the_finish_not_the_start(monkeypatch):
    col, started = _collector(monkeypatch)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert started == [TASK]
    col._on_routine_finished(TASK, 1090.0, True)  # the routine took 90 s
    assert col._auto_routine_next_at[TASK] == pytest.approx(1090.0 + 240 * 60)
    col._start_due_auto_routine(1091.0, entry="battle")
    assert started == [TASK]


def test_a_manual_finish_also_restarts_the_wait(monkeypatch):
    """Any finish counts: an aborted auto run, a manual Run, a Claim all run."""
    col, started = _collector(monkeypatch)
    col._auto_routine_next_at[TASK] = 5000.0
    col._on_routine_finished(TASK, 2000.0, True)  # a manual Run that finished at 2000
    assert col._auto_routine_next_at[TASK] == pytest.approx(2000.0 + 240 * 60)
    assert started == []


def test_a_routine_without_an_auto_schedule_is_ignored(monkeypatch):
    col, _started = _collector(monkeypatch)
    before = dict(col._auto_routine_next_at)
    col._on_routine_finished("cards", 2000.0, True)
    assert col._auto_routine_next_at == before


def test_changing_the_interval_moves_the_next_run_from_the_last_finish(monkeypatch):
    col, _started = _collector(monkeypatch, interval_min=480)
    col._start_due_auto_routine(1000.0, entry="battle")
    col._on_routine_finished(TASK, 1060.0, True)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1060.0 + 480 * 60)
    _set_routines(col, event_interval_min=240)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1060.0 + 240 * 60)


def test_changing_the_interval_before_any_finish_counts_from_the_start(monkeypatch):
    """A run cancelled before it finished records no finish: its start stays the anchor, as before."""
    col, _started = _collector(monkeypatch, interval_min=480)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 480 * 60)
    _set_routines(col, event_interval_min=60)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 60 * 60)


def test_switching_auto_on_runs_soon_and_ignores_the_earlier_finish(monkeypatch):
    col, started = _collector(monkeypatch)
    col._on_routine_finished(TASK, 1000.0, True)
    _set_routines(col, auto_claim_event=False)
    before = time.monotonic()
    _set_routines(col, auto_claim_event=True, event_interval_min=60)  # the interval change keeps the 2 s start
    after = time.monotonic()
    due = col._auto_routine_next_at[TASK]
    assert before + 2.0 <= due <= after + 2.0
    _set_routines(col, event_interval_min=120)  # a fixed wait has no anchor to re-time from
    assert col._auto_routine_next_at[TASK] == due
    col._start_due_auto_routine(due + 0.1, entry="battle")
    assert started == [TASK]


def test_a_start_that_raises_backs_off_30_s_even_after_an_interval_change(monkeypatch):
    col, _started = _collector(monkeypatch)

    def refuse(task, **kw):
        raise RuntimeError("Battle Menu routines require a live battle on screen")

    monkeypatch.setattr(col._battle_menu, "start", refuse)
    col._start_due_auto_routine(1000.0, entry="battle")
    assert col._auto_routine_next_at[TASK] == pytest.approx(1030.0)
    _set_routines(col, event_interval_min=60)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1030.0)


def _engine_reporting_to(finished: list[tuple[str, bool]]):
    col, _ = make_collector()
    engine = col._battle_menu
    engine._on_finish = lambda task, at, ok: finished.append((task, ok))
    return engine


def test_the_engine_reports_a_finish_and_an_abort():
    finished: list[tuple[str, bool]] = []
    engine = _engine_reporting_to(finished)
    engine.task, engine.active = "daily_quests", True
    engine._finish({"claimed": 0}, "Daily Quests checked (0 claimed)")
    engine.task, engine.active = "guild_rewards", True
    engine._abort("Claim target did not clear after 3 attempts (guild_chest)", notify=False)
    assert finished == [("daily_quests", True), ("guild_rewards", False)]


def test_a_cancel_is_no_finish():
    finished: list[tuple[str, bool]] = []
    engine = _engine_reporting_to(finished)
    engine.task, engine.active, engine.phase = "event_missions", True, RoutinePhase.WORK
    engine.cancel()  # soft: drains back to the battle first, then ends without a result
    engine._finish({"claimed": 0}, "Event Missions checked (0 claimed)")
    engine.task, engine.active = "store_gift", True
    engine.cancel(hard=True)
    assert finished == []


def test_a_failed_run_is_retried_in_minutes_doubling_up_to_the_interval(monkeypatch):
    """The owner, 2026-12-07: a failure is only temporary. 10 min after a failed finish, then 20, 40, 80, 160, and never
    longer than the interval (240 min); a success goes back to the interval."""
    col, _started = _collector(monkeypatch)
    waits = []
    for at in (1000.0, 2000.0, 3000.0, 4000.0, 5000.0, 6000.0):
        col._on_routine_finished(TASK, at, False)
        waits.append((col._auto_routine_next_at[TASK] - at) / 60)
    assert waits == [10, 20, 40, 80, 160, 240]
    col._on_routine_finished(TASK, 7000.0, True)
    assert col._auto_routine_next_at[TASK] == pytest.approx(7000.0 + 240 * 60)
    col._on_routine_finished(TASK, 8000.0, False)
    assert col._auto_routine_next_at[TASK] == pytest.approx(8000.0 + 10 * 60), "a success resets the doubling"


def test_an_interval_change_keeps_a_failures_retry_wait(monkeypatch):
    col, _started = _collector(monkeypatch)
    col._on_routine_finished(TASK, 1000.0, False)
    _set_routines(col, event_interval_min=120)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 10 * 60)
    _set_routines(col, event_interval_min=5)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1000.0 + 5 * 60), "never longer than the interval"


def test_a_retry_run_cancelled_before_its_finish_keeps_the_retry_wait(monkeypatch):
    """Review of #130: a retry run's start is its anchor like any other, so a cancel (no finish) leaves the next run at
    the retry wait, the same as a later interval change would compute."""
    col, started = _collector(monkeypatch)
    col._on_routine_finished(TASK, 1000.0, False)
    col._start_due_auto_routine(1600.0, entry="battle")
    assert started == [TASK]
    assert col._auto_routine_next_at[TASK] == pytest.approx(1600.0 + 10 * 60)  # one failure in a row, not 240 min
    _set_routines(col, event_interval_min=240)
    assert col._auto_routine_next_at[TASK] == pytest.approx(1600.0 + 10 * 60)
