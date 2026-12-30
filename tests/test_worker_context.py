"""Routine workers get an explicit context, own their cursors, and the engine records a result per routine (S4)."""
from __future__ import annotations

import ast
import dataclasses
import inspect
import threading
from pathlib import Path

import pytest

from towerpilot import loadouts
from towerpilot.routines import daily, engine, event, guild, history, modules, store
from towerpilot.routines.context import WorkerContext

ROUTINES = Path(__file__).resolve().parents[1] / "towerpilot" / "routines"
WORKER_MODULES = ("history", "cards", "modules", "daily", "guild", "event", "store")


def _declared() -> set[str]:
    members = set(inspect.get_annotations(WorkerContext))
    members |= {
        n
        for n, v in WorkerContext.__dict__.items()
        if not (n.startswith("__") and n.endswith("__")) and inspect.isfunction(v)
    }
    return members


def _routine(tmp_path: Path) -> engine.BattleMenuRoutine:
    return engine.BattleMenuRoutine(
        grab_verified_frame=lambda: (None, None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda *a, **kw: {},
        swipe=lambda *a, **kw: {},
        log=lambda *a, **kw: None,
        history_store=engine.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        stop_event=threading.Event(),
        step_delay_sec=0.0,
    )


def _worker_functions(tree: ast.AST):
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef) and node.args.args and node.args.args[0].arg == "rt":
            yield node


# 1
@pytest.mark.parametrize("name", WORKER_MODULES)
def test_worker_modules_touch_only_declared_context_members(name):
    tree = ast.parse((ROUTINES / f"{name}.py").read_text(encoding="utf-8"))
    declared = _declared()
    used: set[str] = set()
    funcs = list(_worker_functions(tree))
    for fn in funcs:
        for node in ast.walk(fn):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id == "rt":
                used.add(node.attr)
    assert used <= declared, sorted(used - declared)
    for fn in funcs:
        ann = fn.args.args[0].annotation
        assert isinstance(ann, ast.Name) and ann.id == "WorkerContext", fn.name


# 2
def test_context_leaves_out_raw_inputs_and_engine_internals():
    declared = _declared()
    for banned in ("_tap", "_grab", "_check_fg", "_lock", "_stop_event", "_notify", "_history_store"):
        assert banned not in declared
    for needed in ("_safe_tap", "_swipe", "_tap_point", "cursor"):
        assert needed in declared


# 3
def test_routine_has_every_declared_member(tmp_path):
    routine = _routine(tmp_path)
    missing = [n for n in sorted(_declared()) if not hasattr(routine, n)]
    assert missing == []


# 4
def test_engine_defines_no_cursor_attributes_and_cursors_are_dataclasses():
    tree = ast.parse((ROUTINES / "engine.py").read_text(encoding="utf-8"))
    names = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not [n for n in names if n.startswith(("_mod_", "_evt_", "_chest_"))]
    assert set(engine.WORKER_CURSORS) == {"history", "modules", "event_missions", "guild_rewards", "daily_quests", "store_gift"}
    assert dataclasses.is_dataclass(history.HistoryCursor)
    assert dataclasses.asdict(history.new_cursor()) == {
        "resync": False, "prev_rows": {}, "stalls": 0, "complete": False, "gap": False, "swipe_refused": False,
        "rereads": 0, "unreadable": False, "tail_misses": [], "prev_frame": None,
        "top_done": False, "top_seen": False, "top_swipes": 0, "top_stills": 0, "top_frame": None, "end_seen": False,
    }

    assert dataclasses.is_dataclass(modules.ModuleCursor)
    assert dataclasses.asdict(modules.new_cursor()) == {
        "substate": "init",
        "preset": None,
        "slots": {},
        "slot_idx": 0,
        "current_slot": None,
        "current_base": {},
        "inv_page": 0,
        "inv_top_swipes": 0,
        "inv_queue": [],
        "inv_taps": 0,
        "inv_has_lower": False,
        "inv_prev_roi": None,
        "seen_sigs": [],
        "current_tile": None,
    }
    assert dataclasses.is_dataclass(event.EventCursor)
    assert dataclasses.asdict(event.new_cursor()) == {
        "substate": "top",
        "top_swipes": 0,
        "tab_taps": 0,
        "last_sig": None,
        "prev_medals": None,
        "settle_waits": 0,
        "relic_taps": 0,
        "relic_ok_taps": 0,
        "still_read": None,
        "still_waits": 0,
    }
    assert dataclasses.is_dataclass(guild.GuildCursor)
    assert dataclasses.asdict(guild.new_cursor()) == {"tab_taps": 0, "contribution_seen": False}
    assert dataclasses.is_dataclass(daily.DailyCursor)
    assert dataclasses.asdict(daily.new_cursor()) == {
        "chest_swipes": 0, "chest_seen": set(), "chest_last_visible": None, "chest_prev": None, "chest_settle_waits": 0
    }
    assert dataclasses.is_dataclass(store.StoreCursor)
    assert dataclasses.asdict(store.new_cursor()) == {"stage": "tile", "tile_reads": 0}


# 5
def test_start_gives_the_task_a_fresh_cursor(tmp_path):
    routine = _routine(tmp_path)
    assert routine.cursor is None
    routine.start("modules", battle_live=True)
    first = routine.cursor
    assert isinstance(first, modules.ModuleCursor)
    first.substate = "tap_slot"
    first.inv_taps = 9
    first.seen_sigs.append(("epic", None))
    routine.cancel(hard=True)
    routine.start("modules", battle_live=True)
    assert routine.cursor is not first
    assert routine.cursor.substate == "init" and routine.cursor.inv_taps == 0 and routine.cursor.seen_sigs == []
    routine.cancel(hard=True)
    routine.start("event_missions", battle_live=True)
    assert isinstance(routine.cursor, event.EventCursor) and routine.cursor.substate == "top"
    routine.cancel(hard=True)
    routine.start("history", battle_live=True)
    assert isinstance(routine.cursor, history.HistoryCursor) and routine.cursor.resync is False
    routine.cancel(hard=True)
    routine.start("history", battle_live=True, resync=True)
    assert routine.cursor.resync is True
    routine.cancel(hard=True)
    routine.start("cards", battle_live=True)
    assert routine.cursor is None
    routine.cancel(hard=True)
    with pytest.raises(ValueError):
        routine.start("cards", battle_live=True, resync=True)


# 6
def test_last_results_records_finish_and_abort_but_not_cancel(tmp_path):
    routine = _routine(tmp_path)
    status_keys = set(routine.status())
    assert routine.last_results == {}

    routine.start("daily_quests", battle_live=True, trigger="auto")
    routine._claims_done = 2
    routine._complete_current_task()
    entry = routine.last_results["daily_quests"]
    assert set(entry) == {"at", "ok", "summary", "trigger", "entry", "claimed"}
    assert entry["ok"] is True and entry["claimed"] == 2
    assert entry["trigger"] == "auto" and entry["entry"] == "battle"
    assert entry["summary"] == "Daily Quests checked (2 claimed)"

    routine.start("cards", battle_live=True, trigger="manual")
    routine._complete_current_task()
    assert routine.last_results["daily_quests"] == entry
    assert routine.last_results["cards"]["claimed"] is None

    routine.start("daily_quests", battle_live=True, trigger="manual")
    routine._abort("boom")
    aborted = routine.last_results["daily_quests"]
    assert set(aborted) == set(entry)
    assert aborted["ok"] is False and aborted["summary"] == "boom" and aborted["claimed"] is None
    assert aborted["trigger"] == "manual"

    before = dict(routine.last_results)
    routine.start("guild_rewards", battle_live=True)
    routine.cancel(hard=True)
    assert routine.last_results == before
    assert "guild_rewards" not in routine.last_results

    snap = routine.last_results_snapshot()
    snap["daily_quests"]["ok"] = "mutated"
    assert routine.last_results["daily_quests"]["ok"] is False
    assert set(routine.status()) == status_keys == {
        "active", "task", "phase", "detail", "error", "last_result", "last_completed_at",
    }
