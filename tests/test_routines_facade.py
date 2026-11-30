"""The battle_menu facade re-exports; it never holds copies.

Every name the repo imports from towerpilot.battle_menu must BE the object in its defining
routines module, so a test that reads or patches through the facade cannot become vacuous.
"""

from __future__ import annotations

import ast
import importlib

import pytest

from tests.test_arch_invariants import EXPECTED_IMPORT_SURFACE
from towerpilot import battle_menu
from towerpilot.routines import constants, daily, engine, event, geometry, guild, history, modules, vision

_DEFINERS = (constants, engine, modules, daily, event, guild, history, vision, geometry)


def _definer(name: str):
    for mod in _DEFINERS:
        if name in vars(mod):
            return mod
    return None


@pytest.mark.parametrize("name", sorted(EXPECTED_IMPORT_SURFACE["battle_menu"]))
def test_facade_name_is_the_defining_object(name):
    if name == "TAP_DRIFT_PX":
        from towerpilot import input as input_mod

        assert battle_menu.TAP_DRIFT_PX is input_mod.TAP_DRIFT_PX
        return
    mod = _definer(name)
    assert mod is not None, f"{name} is defined in no routines module"
    assert getattr(battle_menu, name) is getattr(mod, name)


def test_key_identities():
    assert battle_menu._MAX_FAILURES is constants._MAX_FAILURES
    assert battle_menu.BattleMenuRoutine is engine.BattleMenuRoutine
    assert battle_menu.BattleHistoryStore is history.BattleHistoryStore
    assert battle_menu.REF_FORBIDDEN_EXIT is geometry.REF_FORBIDDEN_EXIT


def test_workers_keys_match_registry_and_import_graph():
    from towerpilot.routines import registry

    assert set(engine.WORKERS) == set(registry.task_ids())
    for mod_name in ("history", "cards", "daily", "guild", "event", "modules"):
        src = importlib.import_module(f"towerpilot.routines.{mod_name}")
        text = open(src.__file__, encoding="utf-8").read()
        imported: set[str] = set()
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Import):
                imported |= {a.name for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                base = node.module or ""
                imported.add(base)
                imported |= {f"{base}.{a.name}" for a in node.names}
        for banned in ("towerpilot.routines.engine", "towerpilot.battle_menu", "towerpilot.collector", "towerpilot.input", "towerpilot.adb"):
            assert banned not in imported, f"{mod_name} imports {banned}"
        assert "._tap(" not in text


def test_owner_protocol_members():
    assert engine.BattleMenuRoutine.name == "routine"
    assert "owns_screen" in vars(engine.BattleMenuRoutine)
