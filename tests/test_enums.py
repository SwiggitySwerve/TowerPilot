"""towerpilot.enums values must match the literals the code uses today (values are API)."""

from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

from towerpilot import collector, nav, owners, screens
from towerpilot.enums import (
    NAV_STATE_CONFIRMING_BATTLE,
    NAV_STATE_IN_BATTLE,
    NAV_STATE_OFF,
    NAV_STATE_STOPPED,
    HoldReason,
    RoutineContext,
    RoutineEntry,
    RoutinePhase,
    RoutineRefusal,
    RoutineVia,
    ScanPhase,
    ScreenName,
    SetupPhase,
)

_PKG = Path(__file__).resolve().parent.parent / "towerpilot"
_SCANNED = ("screens", "nav", "collector", "battle_menu", "scanner", "setup_test", "run_rules")
# profiles.py is where pick_active / next_goal create hold reasons the navigator stores.
_HOLD_SCANNED = (*_SCANNED, "profiles")

_SCREEN_LEFT_NAMES = {"screen_name", "screen", "current_screen", "expected_screen", "dst_screen"}
_SCREEN_OBJ_NAMES = {"screen", "scr"}


def _tree(mod: str) -> ast.Module:
    return ast.parse((_PKG / f"{mod}.py").read_text(encoding="utf8"))


def _files(mod: str) -> list[Path]:
    """Every file that holds the code of logical module `mod` (facade plus its split package)."""
    if mod == "collector":
        return [_PKG / "collector.py", *sorted((_PKG / "runtime").glob("*.py"))]
    if mod == "battle_menu":
        return [_PKG / "battle_menu.py", *sorted((_PKG / "routines").glob("*.py"))]
    return [_PKG / f"{mod}.py"]


def _trees(mod: str) -> list[ast.Module]:
    return [ast.parse(p.read_text(encoding="utf8")) for p in _files(mod)]


def _source(mod: str) -> str:
    return "\n".join(p.read_text(encoding="utf8") for p in _files(mod))


def _strs(node: ast.AST) -> set[str]:
    """String literals in a constant / tuple / list / set / conditional expression."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return {node.value}
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return set().union(*(_strs(e) for e in node.elts)) if node.elts else set()
    if isinstance(node, ast.IfExp):
        return _strs(node.body) | _strs(node.orelse)
    return set()


def _attr(node: ast.AST) -> str | None:
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _assigned(tree: ast.Module, names: set[str]) -> set[str]:
    """Literals assigned to a target named in `names`, including tuple-unpacking assignments."""
    out: set[str] = set()
    for n in ast.walk(tree):
        if not isinstance(n, ast.Assign):
            continue
        for tg in n.targets:
            if isinstance(tg, ast.Tuple) and isinstance(n.value, ast.Tuple) and len(tg.elts) == len(n.value.elts):
                for t, v in zip(tg.elts, n.value.elts):
                    if _attr(t) in names:
                        out |= _strs(v)
            elif _attr(tg) in names:
                out |= _strs(n.value)
    return out


def _compared(tree: ast.Module, left_ok) -> set[str]:
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Compare) and left_ok(n.left):
            for c in n.comparators:
                out |= _strs(c)
    return out


def _phase_literals(mod: str) -> set[str]:
    out: set[str] = set()
    for tree in _trees(mod):
        out |= _assigned(tree, {"phase"}) | _compared(tree, lambda left: _attr(left) == "phase")
    return out


def _hold_literals() -> set[str]:
    out: set[str] = set()
    for mod in _HOLD_SCANNED:
        for tree in _trees(mod):
            out |= _assigned(tree, {"hold_reason", "_last_hold_reason"})
            out |= _compared(tree, lambda left: _attr(left) in ("hold_reason", "_last_hold_reason"))
            for n in ast.walk(tree):
                # self._set_hold("reason", ...)
                if isinstance(n, ast.Call) and _attr(n.func) == "_set_hold" and n.args:
                    out |= _strs(n.args[0])
                # {"action": "hold", "reason": "x"}
                if isinstance(n, ast.Dict) and mod != "collector":  # collector's "reason" keys are routine outcomes
                    for k, v in zip(n.keys, n.values):
                        if isinstance(k, ast.Constant) and k.value == "reason":
                            out |= _strs(v)
                # return "hold", "x"
                if isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple) and len(n.value.elts) == 2:
                    first, second = n.value.elts
                    if isinstance(first, ast.Constant) and first.value == "hold":
                        out |= _strs(second)
                # return (profile, "reason", source, wait) from profiles._choose
                if mod == "profiles" and isinstance(n, ast.Return) and isinstance(n.value, ast.Tuple) and len(n.value.elts) == 4:
                    out |= _strs(n.value.elts[1])
    return out


def _screen_literals() -> set[str]:
    out: set[str] = set()
    for mod in _SCANNED:
        for tree in _trees(mod):

            def left_ok(left: ast.AST) -> bool:
                if isinstance(left, ast.Name):
                    return left.id in _SCREEN_LEFT_NAMES
                if isinstance(left, ast.Attribute):
                    if left.attr == "current_screen":
                        return True
                    return left.attr == "name" and isinstance(left.value, ast.Name) and left.value.id in _SCREEN_OBJ_NAMES
                return False

            out |= _compared(tree, left_ok)
            for n in ast.walk(tree):
                if isinstance(n, ast.Call):
                    fn = _attr(n.func)
                    if fn == "Screen" and n.args:
                        out |= _strs(n.args[0])
                    if fn == "NavEdge":
                        for a in n.args[:2]:
                            out |= _strs(a)
    out |= set(screens.RAIL_OVERLAY_HEADERS)
    return out


def _values(enum_cls) -> set[str]:
    return {m.value for m in enum_cls}


def test_screen_names_cover_code_literals():
    missing = _screen_literals() - _values(ScreenName)
    assert not missing, f"screen names used in code but missing from ScreenName: {sorted(missing)}"


def test_screen_name_known_values():
    for name in ("home", "game_stats", "cards", "modules", "battle", "unknown", "tournament_modal", "event", "guild", "daily"):
        assert ScreenName(name) == name


def test_rail_overlay_names_are_screen_names():
    assert set(screens.RAIL_OVERLAY_HEADERS) <= _values(ScreenName)


def test_hold_reasons_cover_code_literals():
    missing = _hold_literals() - _values(HoldReason)
    assert not missing, f"hold reasons used in code but missing from HoldReason: {sorted(missing)}"


def test_hold_reason_frozensets_equal_existing():
    assert HoldReason.POLICY == collector._LEGACY_POLICY_HOLDS
    assert HoldReason.HARD == nav._HARD_NAV_HOLDS
    assert HoldReason.POLICY <= _values(HoldReason)
    assert HoldReason.HARD <= _values(HoldReason)
    assert "auto_continue_off" in HoldReason.POLICY
    # the frozensets are class attributes, not members
    assert "POLICY" not in HoldReason.__members__ and "HARD" not in HoldReason.__members__


def test_routine_phase_covers_battle_menu():
    assert _phase_literals("battle_menu") <= _values(RoutinePhase)


def test_scan_phase_covers_scanner():
    assert _phase_literals("scanner") <= _values(ScanPhase)


def test_setup_phase_covers_setup_test_and_comment():
    assert _phase_literals("setup_test") <= _values(SetupPhase)
    src = (_PKG / "setup_test.py").read_text(encoding="utf8")
    comment = next(line for line in src.splitlines() if "self.phase: str" in line).split("#", 1)[1]
    assert {p.strip() for p in comment.split("|")} == _values(SetupPhase)


def test_routine_refusal_equals_collector_table():
    assert _values(RoutineRefusal) == set(collector._ROUTINE_REFUSALS) | {"waiting_for_home"}
    src = _source("collector")
    assert '"reason": "waiting_for_home"' in src
    # every `reason = "x"` assignment in request_routine's admission is a member
    assigned = set().union(*(_assigned(tree, {"reason"}) for tree in _trees("collector")))
    assert {"battle_only", "not_home"} <= assigned
    assert assigned <= _values(RoutineRefusal)
    # the owner refusals come straight from the admission table
    owner_reasons = {r for req in ("manual_routine", "manual_routine_home") for _f, _v, r in owners.ADMISSION_CHECKS[req]}
    assert owner_reasons <= _values(RoutineRefusal)


def test_routine_path_enums_cover_collector_tables():
    contexts = {ctx for paths in collector.ROUTINE_PATHS.values() for ctx in paths}
    vias = {via for paths in collector.ROUTINE_PATHS.values() for via in paths.values()}
    assert contexts <= {"battle", "home"}  # ROUTINE_PATHS keys are the entry names
    assert vias == _values(RoutineVia)
    assert _values(RoutineContext) == {"battle", "off_battle"}
    assert _values(RoutineEntry) == {"battle", "home"} == contexts


def test_nav_state_constants_match_code():
    nav_src = (_PKG / "nav.py").read_text(encoding="utf8")
    col_src = _source("collector")
    assert f'"{NAV_STATE_CONFIRMING_BATTLE}"' in nav_src
    assert f'"{NAV_STATE_CONFIRMING_BATTLE}"' in col_src
    assert (NAV_STATE_OFF, NAV_STATE_STOPPED, NAV_STATE_IN_BATTLE) == ("off", "stopped", "in battle")
    assert f'("{NAV_STATE_OFF}", "{NAV_STATE_STOPPED}", "{NAV_STATE_IN_BATTLE}")' in nav_src


def test_scan_groups_cover_split_packages():
    collector_files = _files("collector")
    battle_menu_files = _files("battle_menu")
    assert _PKG / "collector.py" in collector_files
    assert _PKG / "battle_menu.py" in battle_menu_files
    assert set((_PKG / "runtime").glob("*.py")) <= set(collector_files)
    assert set((_PKG / "routines").glob("*.py")) <= set(battle_menu_files)


@pytest.mark.parametrize(
    "enum_cls",
    [ScreenName, HoldReason, RoutinePhase, ScanPhase, SetupPhase, RoutineRefusal, RoutineContext, RoutineVia, RoutineEntry],
)
def test_members_behave_as_plain_strings(enum_cls):
    for m in enum_cls:
        assert m == m.value
        assert f"{m}" == m.value
        assert str(m) == m.value
        assert json.dumps({"k": m}) == json.dumps({"k": m.value})
        assert hash(m) == hash(m.value)


def test_values_are_unique_within_each_enum():
    for enum_cls in (ScreenName, HoldReason, RoutinePhase, ScanPhase, SetupPhase, RoutineRefusal):
        vals = [m.value for m in enum_cls]
        assert len(vals) == len(set(vals))


def test_enums_module_imports_nothing_from_towerpilot():
    tree = _tree("enums")
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom):
            assert not (n.module or "").startswith("towerpilot")
        if isinstance(n, ast.Import):
            assert not any(a.name.startswith("towerpilot") for a in n.names)
