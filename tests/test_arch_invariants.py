"""AST tripwires for the safety architecture (CLAUDE.md hard rules 1 and 3).

Every test walks every .py under towerpilot/ recursively, so it keeps working when
code moves into subpackages. Expectations are literals: a verbatim move or a
self->rt rename may update a function-name or module-name literal, never a count
or a rect value.
"""

from __future__ import annotations

import ast
import collections
import importlib
from pathlib import Path

import pyflakes.api
import pyflakes.messages
import pytest

ROOT = Path(__file__).resolve().parent.parent
PKG = ROOT / "towerpilot"


def _rel(path: Path) -> str:
    return path.relative_to(ROOT).as_posix()


def _package_files() -> list[Path]:
    return sorted(PKG.rglob("*.py"))


def _parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def _walk_with_function(node: ast.AST, fn: str = "<module>"):
    """Yield (nearest enclosing function name, node) for every node under `node`."""
    for child in ast.iter_child_nodes(node):
        child_fn = child.name if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)) else fn
        yield fn, child
        yield from _walk_with_function(child, child_fn)


def _receiver_tail(expr: ast.expr) -> str:
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return ""


def _is_routine_code(path: Path) -> bool:
    rel = _rel(path)
    return rel == "towerpilot/battle_menu.py" or rel.startswith("towerpilot/routines/")


def _call_inventory(attrs: set[str], receivers: set[str] | None = None) -> dict[tuple[str, str], int]:
    """{(function name, attribute): count} for Call nodes `<any>.attr(...)` in the package."""
    counts: collections.Counter = collections.Counter()
    for path in _package_files():
        for fn, node in _walk_with_function(_parse(path)):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)):
                continue
            if node.func.attr not in attrs:
                continue
            if receivers is not None and _receiver_tail(node.func.value) not in receivers:
                continue
            counts[(fn, node.func.attr)] += 1
    return dict(counts)


# ---------------------------------------------------------------- (1) spawn sites


def _spawning_modules() -> set[str]:
    found: set[str] = set()
    for path in _package_files():
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import) and any(a.name.split(".")[0] == "subprocess" for a in node.names):
                found.add(_rel(path))
            elif isinstance(node, ast.ImportFrom) and (node.module or "").split(".")[0] == "subprocess":
                found.add(_rel(path))
            elif (
                isinstance(node, ast.Attribute)
                and node.attr in {"system", "startfile", "popen", "spawnl", "spawnv", "execv"}
                and isinstance(node.value, ast.Name)
                and node.value.id == "os"
            ):
                found.add(_rel(path))
    return found


def test_only_known_modules_spawn_processes():
    assert _spawning_modules() == {
        "towerpilot/adb.py",
        "towerpilot/emulators/mumu.py",  # the isolated MuMu renderer helper
        "towerpilot/ocr.py",
        "towerpilot/tray.py",  # relaunch_self: a fresh tray (sys.executable -m towerpilot.tray) for a hung collector
        "towerpilot/platforms/windows.py",  # only names subprocess creation flags
    }


def test_adb_exe_literal_only_where_adb_is_located():
    offenders = []
    for path in _package_files():
        if _rel(path) == "towerpilot/platforms/windows.py" or _rel(path).startswith("towerpilot/emulators/"):
            continue
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and "adb.exe" in node.value.lower():
                offenders.append(f"{_rel(path)}:{node.lineno}")
    assert offenders == []


# ------------------------------------------------------------------ (2) ADB input


def test_only_input_module_issues_input_shell_commands():
    issuers = set()
    for path in _package_files():
        for node in ast.walk(_parse(path)):
            # f"input{disp_flag} swipe ..." (JoinedStr, leading literal "input") or a plain "input tap ..."
            if isinstance(node, ast.JoinedStr):
                first = node.values[0] if node.values else None
                text = first.value if isinstance(first, ast.Constant) and isinstance(first.value, str) else ""
                if text.startswith("input") and len(node.values) > 1:
                    issuers.add(_rel(path))
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                if node.value.lstrip().startswith("input "):
                    issuers.add(_rel(path))
    assert issuers == {"towerpilot/input.py"}


def test_tapper_instantiated_in_exactly_one_module():
    modules: dict[str, int] = {}
    for path in _package_files():
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Call) and _receiver_tail(node.func) == "Tapper":
                modules[_rel(path)] = modules.get(_rel(path), 0) + 1
    assert modules == {"towerpilot/collector.py": 1}


def test_tapper_calls_only_inside_dispatchers():
    allowed = {"_dispatch_tap", "_dispatch_menu_tap", "_dispatch_menu_swipe"}
    offenders = []
    for path in _package_files():
        for fn, node in _walk_with_function(_parse(path)):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in {"tap", "swipe"}
                and _receiver_tail(node.func.value) == "_tapper"
                and fn not in allowed
            ):
                offenders.append(f"{_rel(path)}:{node.lineno} in {fn}")
    assert offenders == []


# ------------------------------------------------------------ (3) tap inventory


EXPECTED_TAP_INVENTORY = {
    # battle_menu / routines
    ("_safe_tap", "_tap"): 1,
    # was _step_work 2 + _step_modules_work 1 + _advance_mod_inv_page 1 + _step_event_work 2: the
    # branches now live in routines/{history,cards,modules,event}.step_work, the page advance stays named
    # history's step_work also scrolls the list to its top before reading (+1)
    ("step_work", "_swipe"): 6,
    ("_advance_mod_inv_page", "_swipe"): 1,
    ("_restore_scroll", "_swipe"): 1,  # before leaving a verified History, Daily, Event or Guild overlay
    ("_scroll_chest_row", "_swipe"): 1,  # routines/daily.py: the Weekly Challenge row toward a reached chest
    # scanner
    ("_tap_validated_target", "_tap"): 1,
    ("_swipe_inventory", "_swipe"): 1,
    ("_step_modules", "_tap"): 3,
    ("_step_module_inv_read", "_tap"): 1,
    ("_step_module_read_detail", "_tap"): 1,
    # setup_test
    ("_step_phase", "_tap"): 7,  # includes the verified NO / CANCEL decline on a refused confirm
    # app_updater.py: the Update button on the game's own Play Store page, read from Android's view tree
    ("_step_finding", "_tap"): 1,
    # collector dispatchers (Tapper) and nav's verified-tap context
    ("_dispatch_tap", "tap"): 1,
    ("_dispatch_menu_tap", "tap"): 1,
    ("_dispatch_menu_swipe", "swipe"): 1,
    ("_execute_verified_tap", "tap"): 1,
}


def test_tap_and_swipe_call_inventory():
    inventory = _call_inventory({"_tap", "_swipe"})
    inventory.update(_call_inventory({"tap", "swipe"}, receivers={"ctx", "_ctx", "_tapper"}))
    assert inventory == EXPECTED_TAP_INVENTORY
    totals = collections.Counter()
    for (_, attr), count in inventory.items():
        totals[attr] += count
    assert dict(totals) == {"_tap": 15, "_swipe": 10, "tap": 3, "swipe": 1}
    # The receiver filter above must not hide a call: tap/swipe on ANY receiver
    # (tapper.tap, self.tapper.swipe, ...) has to equal the filtered count.
    any_receiver = collections.Counter()
    for (_, attr), count in _call_inventory({"tap", "swipe"}).items():
        any_receiver[attr] += count
    assert dict(any_receiver) == {"tap": totals["tap"], "swipe": totals["swipe"]}


# ------------------------------------------------- dispatcher reference inventory

_DISPATCHERS = {"_dispatch_tap", "_dispatch_menu_tap", "_dispatch_menu_swipe"}

# Every ast.Attribute reference (called or passed as a value) on any receiver.
# A verbatim move may change a function-name key, never a count.
EXPECTED_DISPATCHER_REFERENCES = {
    ("__init__", "_dispatch_menu_swipe"): 2,
    ("__init__", "_dispatch_menu_tap"): 5,
    ("_collect_ad_gem", "_dispatch_tap"): 1,
    ("_collect_floating_gem", "_dispatch_tap"): 1,
    ("_collect_home_ad_gem", "_dispatch_menu_tap"): 1,
    ("_tick_info_popup", "_dispatch_menu_tap"): 1,  # runtime/popup_escape.py: an info popup over the battle
}
EXPECTED_DISPATCHER_TOTALS = {"_dispatch_tap": 2, "_dispatch_menu_tap": 7, "_dispatch_menu_swipe": 2}


def _dispatcher_references() -> dict[tuple[str, str], int]:
    counts: collections.Counter = collections.Counter()
    for path in _package_files() + [ROOT / "app.py"]:
        for fn, node in _walk_with_function(_parse(path)):
            if isinstance(node, ast.Attribute) and node.attr in _DISPATCHERS:
                counts[(fn, node.attr)] += 1
    return dict(counts)


def test_dispatcher_reference_inventory():
    inventory = _dispatcher_references()
    assert inventory == EXPECTED_DISPATCHER_REFERENCES
    totals = collections.Counter()
    for (_, attr), count in inventory.items():
        totals[attr] += count
    assert dict(totals) == EXPECTED_DISPATCHER_TOTALS


# ------------------------------------------------------------ adb.shell call sites


def test_adb_shell_calls_only_in_input_module():
    modules: collections.Counter = collections.Counter()
    for path in _package_files():
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "shell":
                modules[_rel(path)] += 1
    assert dict(modules) == {"towerpilot/input.py": 2}


# ------------------------------------------------------- (4) gated-tap inventory


EXPECTED_GATED_INVENTORY = {
    ("_tap_verified_return_to_game", "_tap_point"): 1,
    ("_tap_verified_return_to_game", "_safe_tap"): 1,
    ("_tap_reward_skip", "_safe_tap"): 1,
    # a sparse reveal a claim opened (geometry.reveal_dismiss), left by its own OK
    ("_tap_reveal_dismiss", "_tap_point"): 1,
    ("_tap_reveal_dismiss", "_safe_tap"): 1,
    ("_step_work", "_step_reward_screen"): 1,
    ("_step_phase", "_step_reward_screen"): 1,  # RETURN_TO_GAME: a claim's reveal that opened late is SKIPped first
    ("_step_phase", "_safe_tap"): 3,
    ("_step_phase", "_tap_verified_return_to_game"): 1,
    ("_step_open_home_target", "_tap_point"): 1,
    ("_step_open_home_target", "_safe_tap"): 1,
    # was _step_work (reward_dismiss 2, safe_tap 3, tap_point 2) + _step_modules_work (safe_tap 6)
    # + _step_event_work (tap_point 2, safe_tap 2), now all named step_work in routines/*
    ("step_work", "_safe_tap"): 11,
    ("step_work", "_tap_point"): 4,  # + the Event free relic CLAIM
    # Guild (routines/guild.py): its one chest tap, shared by the first tap and the retaps of a pending claim
    ("_tap_chest", "_tap_point"): 1,
    ("_tap_chest", "_safe_tap"): 1,
    ("_open_members_tab", "_tap_point"): 1,  # the Members tab, when Guild reopens on another tab
    ("_open_members_tab", "_safe_tap"): 1,
    # Event (routines/event.py): a relic info box over the Event screen, closed by its OK alone
    ("close_relic_dialog", "_tap_point"): 1,
    ("close_relic_dialog", "_safe_tap"): 1,
    ("_tap_home_daily_claim", "_tap_point"): 1,
    ("_tap_home_daily_claim", "_safe_tap"): 1,
    # Store Gift (routines/store.py): the gift tile, the reveal CLAIM, and the verified way back off the Store
    ("_tap_gift", "_safe_tap"): 1,
    ("tap_reveal_claim", "_safe_tap"): 1,
    ("step_leave", "_safe_tap"): 1,
}


def test_gated_tap_call_inventory():
    inventory = _call_inventory(
        {"_safe_tap", "_tap_verified_return_to_game", "_step_reward_screen", "_tap_point"}
    )
    assert inventory == EXPECTED_GATED_INVENTORY
    assert sum(inventory.values()) == 39


# A new routine adds its module's entry here.
EXPECTED_WORKER_INVENTORY = {
    "cards": {"_swipe": 1},
    "history": {"_swipe": 2},  # scroll to the top, then read down
    "daily": {"_safe_tap": 3, "_tap_point": 2, "_swipe": 1},
    "guild": {"_safe_tap": 2, "_tap_point": 2},
    "event": {"_safe_tap": 4, "_tap_point": 4, "_swipe": 2},
    "modules": {"_safe_tap": 6, "_swipe": 2},
    "store": {"_safe_tap": 3},
}


def test_routine_worker_gated_call_inventory_per_module():
    from towerpilot.routines import engine

    attrs = {
        "_tap",
        "_swipe",
        "_safe_tap",
        "_tap_point",
        "_step_reward_screen",
        "_tap_verified_return_to_game",
    }
    worker_modules = {fn.__module__.rsplit(".", 1)[-1] for fn in engine.WORKERS.values()}
    assert {fn.__module__.rpartition(".")[0] for fn in engine.WORKERS.values()} == {"towerpilot.routines"}
    assert worker_modules == set(EXPECTED_WORKER_INVENTORY)

    actual = {}
    for name in EXPECTED_WORKER_INVENTORY:
        counts = collections.Counter(
            node.func.attr
            for node in ast.walk(_parse(PKG / "routines" / f"{name}.py"))
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in attrs
        )
        actual[name] = dict(counts)
    assert actual == EXPECTED_WORKER_INVENTORY


def test_routine_code_taps_only_through_safe_tap():
    offenders = []
    seen = 0
    for path in _package_files():
        if not _is_routine_code(path):
            continue
        for fn, node in _walk_with_function(_parse(path)):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "_tap":
                seen += 1
                if fn != "_safe_tap":
                    offenders.append(f"{_rel(path)}:{node.lineno} in {fn}")
    assert offenders == []
    assert seen == 1


# ----------------------------------------------------------- (5) forbidden rects


EXPECTED_FORBIDDEN_RECTS = {
    "REF_FORBIDDEN_STORE": (850, 0, 114, 120),
    "REF_FORBIDDEN_EXIT": (850, 640, 230, 110),
    "REF_FORBIDDEN_GUILD_LEAVE": (840, 440, 240, 100),
    "REF_FORBIDDEN_GUILD_STORE": (620, 235, 330, 105),
}


def test_forbidden_rects_defined_once_with_exact_values():
    found: dict[str, list[tuple[str, object]]] = {name: [] for name in EXPECTED_FORBIDDEN_RECTS}
    for path in _package_files():
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Assign):
                targets, value = node.targets, node.value
            elif isinstance(node, ast.AnnAssign) and node.value is not None:
                targets, value = [node.target], node.value
            else:
                continue
            for target in targets:
                if isinstance(target, ast.Name) and target.id in found:
                    found[target.id].append((_rel(path), ast.literal_eval(value)))
    for name, expected in EXPECTED_FORBIDDEN_RECTS.items():
        assert len(found[name]) == 1, f"{name} must be assigned in exactly one module, got {found[name]}"
        assert tuple(found[name][0][1]) == expected, name


# ------------------------------------------------------------ (6) undefined names


class _CollectingReporter:
    def __init__(self) -> None:
        self.messages: list[object] = []
        self.errors: list[str] = []

    def unexpectedError(self, filename, msg):  # noqa: N802 - pyflakes reporter API
        self.errors.append(f"{filename}: {msg}")

    def syntaxError(self, filename, msg, lineno, offset, text):  # noqa: N802
        self.errors.append(f"{filename}:{lineno}: {msg}")

    def flake(self, message):
        self.messages.append(message)


def test_no_undefined_names_in_package():
    undefined = []
    for path in _package_files() + [ROOT / "app.py"]:
        reporter = _CollectingReporter()
        pyflakes.api.check(path.read_text(encoding="utf-8"), str(path), reporter)
        assert reporter.errors == []
        for message in reporter.messages:
            if isinstance(message, pyflakes.messages.UndefinedName):
                undefined.append(f"{_rel(path)}:{message.lineno} {message.message_args[0]}")
    assert undefined == []


# -------------------------------------------------------------- (7) import surface


_SURFACE_MODULES = {"battle_menu", "collector", "nav", "config", "scanner", "setup_test"}

EXPECTED_IMPORT_SURFACE = {
    "battle_menu": {
        "BattleHistoryStore",
        "BattleMenuRoutine",
        "HOME_ENTRY_TASKS",
        "REF_FORBIDDEN_EXIT",
        "REF_FORBIDDEN_STORE",
        "REF_OVERLAY_HEADER",
        "TAP_DRIFT_PX",
        "VALID_TASKS",
        "_CHEST_UNLOCKED_GLOW_MIN",
        "_HOME_RAIL_ENTRY",
        "_HOME_TAP_MARGIN_PX",
        "_MAX_FAILURES",
        "_TASK_ICON_RECTS",
        "_TASK_LABELS",
        "_home_tap_fit",
        "_unlocked_glow_ratio",
        "detect_daily_missions_claimables",
        "detect_event_claim_button",
        "detect_event_mission_claims",
        "detect_guild_claimables",
        "parse_battle_history_page",
    },
    "collector": {"GemCollector", "ROUTINE_PATHS", "_ROUTINE_REFUSALS"},
    "config": {
        "CONFIG_PATH",
        "DEFAULT_CONFIG",
        "ROOT",
        "VALID_MODES",
        "deep_merge",
        "load_config",
        "save_config",
        "validate_config",
    },
    "nav": {"MenuNavigator", "VerifiedTapContext", "run_outlook"},
    "scanner": {"InventoryScanner", "validate_scope"},
    "setup_test": {"MAX_ALLOWED_WAVE_CAP", "SetupTester"},
}


def _collect_import_surface() -> dict[str, set[str]]:
    surface: dict[str, set[str]] = collections.defaultdict(set)
    files = sorted((ROOT / "tests").rglob("*.py")) + _package_files() + [ROOT / "app.py"]
    for path in files:
        tree = _parse(path)
        alias: dict[str, str] = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                head = mod.split(".")
                if node.level == 0 and head[0] == "towerpilot" and len(head) == 2 and head[1] in _SURFACE_MODULES:
                    surface[head[1]].update(a.name for a in node.names)
                elif node.level == 0 and mod == "towerpilot" or (node.level == 1 and mod == ""):
                    for a in node.names:
                        if a.name in _SURFACE_MODULES:
                            alias[a.asname or a.name] = a.name
                elif node.level == 1 and mod in _SURFACE_MODULES:
                    surface[mod].update(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                for a in node.names:
                    parts = a.name.split(".")
                    if len(parts) == 2 and parts[0] == "towerpilot" and parts[1] in _SURFACE_MODULES and a.asname:
                        alias[a.asname] = parts[1]
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in alias:
                surface[alias[node.value.id]].add(node.attr)
    return dict(surface)


def test_import_surface_floor_is_still_used():
    """Every pinned name is still imported somewhere (a pinned name nobody uses is noticed).

    New names are allowed: the pin is a floor, not an exact set.
    """
    collected = _collect_import_surface()
    unused = {
        name: sorted(pinned - collected.get(name, set()))
        for name, pinned in EXPECTED_IMPORT_SURFACE.items()
        if pinned - collected.get(name, set())
    }
    assert unused == {}


@pytest.mark.parametrize("module_name", sorted(EXPECTED_IMPORT_SURFACE))
def test_import_surface_resolves(module_name):
    module = importlib.import_module(f"towerpilot.{module_name}")
    missing = sorted(n for n in EXPECTED_IMPORT_SURFACE[module_name] if not hasattr(module, n))
    assert missing == []


@pytest.mark.parametrize("module_name", sorted(_SURFACE_MODULES))
def test_every_imported_name_resolves(module_name):
    """Pinned or not, every name the repo imports from a facade module must exist on it."""
    module = importlib.import_module(f"towerpilot.{module_name}")
    names = _collect_import_surface().get(module_name, set())
    missing = sorted(n for n in names if not hasattr(module, n))
    assert missing == []


# ------------------------------------------------------ (8) schema stays test-only


def test_status_schema_imported_by_no_runtime_module():
    offenders = []
    for path in _package_files() + [ROOT / "app.py"]:
        if _rel(path).startswith("towerpilot/schema/"):
            continue
        for node in ast.walk(_parse(path)):
            if isinstance(node, ast.Import):
                if any(a.name == "towerpilot.schema.status" for a in node.names):
                    offenders.append(_rel(path))
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                names = {a.name for a in node.names}
                if mod == "towerpilot.schema.status" or (mod == "towerpilot.schema" and "status" in names):
                    offenders.append(_rel(path))
                elif node.level > 0 and (mod.endswith("schema.status") or (mod.endswith("schema") and "status" in names)):
                    offenders.append(_rel(path))
    assert offenders == []
