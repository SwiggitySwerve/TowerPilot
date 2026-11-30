"""The RoutineSpec registry is data only; every derived view equals the live hand-synced tables it will replace."""
from __future__ import annotations

import importlib
import sys
import typing

import pytest
from pydantic import ValidationError

from app import _ROUTINES_KEYS
from towerpilot import battle_menu, collector as collector_mod
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.routines import registry as reg
from tests.support.fakes import make_collector


def test_task_ids_match_valid_tasks_order():
    assert reg.task_ids() == battle_menu.VALID_TASKS


def test_labels_match_task_labels():
    assert reg.labels() == battle_menu._TASK_LABELS


def test_refusal_label_matches_collector_rule():
    for spec in reg.ROUTINES:
        assert spec.refusal_label == spec.id.replace("_", " ").title()


def test_refusal_messages_use_refusal_label():
    c, _frames = make_collector()
    for spec in reg.ROUTINES:
        for reason in ("battle_only", "not_home"):
            template = collector_mod._ROUTINE_REFUSALS[reason]
            decision = c._routine_decision(spec.id, False, lambda: False)
            if decision["reason"] == reason:
                assert decision["message"] == template.format(label=spec.refusal_label)


def test_home_entry_views_match_battle_menu():
    assert reg.home_entry_map() == battle_menu._HOME_RAIL_ENTRY
    assert list(reg.home_entry_map()) == list(battle_menu._HOME_RAIL_ENTRY)
    assert reg.home_entry_tasks() == battle_menu.HOME_ENTRY_TASKS


def test_routine_paths_match_collector():
    assert reg.routine_paths() == collector_mod.ROUTINE_PATHS


def test_config_defaults_match_default_config():
    assert reg.config_defaults() == DEFAULT_CONFIG["routines"]


def test_patchable_keys_match_app():
    assert reg.patchable_keys() == _ROUTINES_KEYS


def test_auto_specs_match_collector_schedule_order_and_limits():
    c, _frames = make_collector()
    schedule = c._auto_schedule()
    assert tuple(s.id for s in reg.auto_specs()) == tuple(t for t, _e, _i in schedule)
    for spec, (_task, enabled, interval) in zip(reg.auto_specs(), schedule):
        assert enabled is spec.auto.default_enabled
        assert interval == spec.auto.default_interval_min * 60.0
        assert (spec.auto.min_interval_min, spec.auto.max_interval_min) == (5, 1440)


def test_first_delays_match_collector_offsets():
    c, _frames = make_collector()
    base = min(c._auto_routine_next_at.values()) - min(reg.first_delays().values())
    assert {t: v + base for t, v in reg.first_delays().items()} == c._auto_routine_next_at


def test_group_assignment():
    assert {s.id for s in reg.ROUTINES if s.group == "rewards"} == {"daily_quests", "guild_rewards", "event_missions"}
    assert {s.id for s in reg.ROUTINES if s.group == "data"} == {"history", "cards", "modules", "dry_run_probe"}


def test_catalog_shape_is_json_able():
    import json

    cat = reg.catalog()
    json.dumps(cat)
    assert [r["id"] for r in cat] == list(battle_menu.VALID_TASKS)
    daily = next(r for r in cat if r["id"] == "daily_quests")
    assert daily == {
        "id": "daily_quests",
        "label": "Daily Quests",
        "group": "rewards",
        "name": "Daily Quests",
        "hint": "Claim quests & weekly chests",
        "auto_key": "auto_claim_daily",
        "interval_key": "daily_interval_min",
        "has_home_path": True,
    }
    cards = next(r for r in cat if r["id"] == "cards")
    assert cards["auto_key"] is None and cards["interval_key"] is None and cards["has_home_path"] is True
    assert next(r for r in cat if r["id"] == "history")["has_home_path"] is False


def test_specs_are_immutable():
    spec = reg.by_id("history")
    with pytest.raises(ValidationError):
        spec.label = "x"
    with pytest.raises(ValidationError):
        spec.auto.first_delay_sec = 1.0
    with pytest.raises(KeyError):
        reg.by_id("nope")


def test_duplicate_id_raises():
    first = reg.ROUTINES[0]
    with pytest.raises(ValidationError):
        reg.RoutineRegistry(routines=(first, first))


def test_duplicate_config_key_raises():
    daily = reg.by_id("daily_quests")
    guild = reg.by_id("guild_rewards")
    clash = guild.model_copy(update={"auto": guild.auto.model_copy(update={"flag_key": daily.auto.flag_key})})
    with pytest.raises(ValidationError):
        reg.RoutineRegistry(routines=(daily, clash))


def test_module_registry_validates():
    reg.RoutineRegistry(routines=reg.ROUTINES)


def test_check_orders_passes_on_module_values():
    reg._check_orders(reg.ROUTINES, reg.AUTO_ORDER, reg._HOME_ENTRY_ORDER)


def test_check_orders_rejects_auto_spec_missing_from_auto_order():
    order = tuple(i for i in reg.AUTO_ORDER if i != "guild_rewards")
    with pytest.raises(ValueError, match="guild_rewards"):
        reg._check_orders(reg.ROUTINES, order, reg._HOME_ENTRY_ORDER)


def test_check_orders_rejects_home_entry_spec_missing_from_home_entry_order():
    order = tuple(i for i in reg._HOME_ENTRY_ORDER if i != "daily_quests")
    with pytest.raises(ValueError, match="daily_quests"):
        reg._check_orders(reg.ROUTINES, reg.AUTO_ORDER, order)


def test_check_orders_rejects_home_menu_without_home_entry():
    daily = reg.by_id("daily_quests").model_copy(update={"home_entry": None})
    routines = tuple(daily if r.id == "daily_quests" else r for r in reg.ROUTINES)
    order = tuple(i for i in reg._HOME_ENTRY_ORDER if i != "daily_quests")
    with pytest.raises(ValueError, match="daily_quests"):
        reg._check_orders(routines, reg.AUTO_ORDER, order)


def test_check_orders_rejects_scan_path_with_home_entry():
    scan = reg.by_id("daily_quests").model_copy(update={"home_path": "scan"})
    routines = tuple(scan if r.id == "daily_quests" else r for r in reg.ROUTINES)
    with pytest.raises(ValueError, match="daily_quests"):
        reg._check_orders(routines, reg.AUTO_ORDER, reg._HOME_ENTRY_ORDER)


def test_check_orders_rejects_duplicate_ids():
    with pytest.raises(ValueError, match="history"):
        reg._check_orders(reg.ROUTINES, reg.AUTO_ORDER + ("history",), reg._HOME_ENTRY_ORDER)


def _flatten(tp):
    yield tp
    for arg in typing.get_args(tp):
        yield from _flatten(arg)


def test_no_field_holds_rect_point_or_callable():
    import collections.abc

    scalars = {str, int, float, bool, type(None)}
    for model in (reg.RoutineSpec, reg.AutoSpec):
        for name, field in model.model_fields.items():
            for part in _flatten(field.annotation):
                origin = typing.get_origin(part) or part
                assert origin is not collections.abc.Callable, name
                if typing.get_origin(part) is tuple:  # a rect or point would be a tuple of numbers; only (str, str) is allowed
                    assert all(a is str for a in typing.get_args(part)), name
                elif typing.get_origin(part) is None and part is not reg.AutoSpec:
                    assert part in scalars or isinstance(part, str), (name, part)  # Literal members are strings


def test_registry_imports_only_stdlib_and_pydantic():
    saved = {k: v for k, v in sys.modules.items() if k == "towerpilot" or k.startswith("towerpilot.")}
    for k in saved:
        del sys.modules[k]
    try:
        importlib.import_module("towerpilot.routines.registry")
        loaded = {k for k in sys.modules if k == "towerpilot" or k.startswith("towerpilot.")}
        assert loaded <= {"towerpilot", "towerpilot.routines", "towerpilot.routines.registry"}
    finally:
        for k in [k for k in sys.modules if k == "towerpilot" or k.startswith("towerpilot.")]:
            del sys.modules[k]
        sys.modules.update(saved)


def test_routines_package_init_is_empty_of_imports():
    import ast
    import inspect

    import towerpilot.routines as pkg

    tree = ast.parse(inspect.getsource(pkg))
    assert not [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
