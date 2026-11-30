"""Who may act on the screen today: step_once order and the five admission paths, pinned over the full fact product.

Characterization only: nothing here judges the current behaviour, it records it so the owner protocol can be
introduced with zero drift. The expected tables live in tests/owner_admission_expected.py (data only, frozen
after P1) and were generated once from the unmodified code by this loop (the generator only wrote the literals):

    for bits in itertools.product((False, True), repeat=len(FACTS)):
        outcome = drive(path, dict(zip(FACTS, bits)), monkeypatch)   # real GemCollector, adb patched
        # step paths: a refusal is relabelled by the first matching PRECEDENCE clause (see below);
        # then one letter is assigned per distinct outcome (LEGEND) and the 1024 letters written as TABLES[path].

Admission has no single decision point, so each path is driven through the real GemCollector. For the two
auto-routine steps the refusal label cannot be observed (a short-circuit `or`), so the table pins the label by the
clause order recorded in PRECEDENCE and the test checks it against the facts of the row; admit-versus-refuse is
always observed from the real code (BattleMenuRoutine.start is a spy, so no routine runs and nothing is tapped).
"""
from __future__ import annotations

import itertools
import time

import pytest

from tests import owner_admission_expected as expected
from tests.support.fakes import battle_frame, blank_frame, make_collector, record_adb_taps
from towerpilot import screens
from towerpilot.collector import GemCollector

FACTS = (
    "running",
    "setup_active",
    "routine_active",
    "scan_running",
    "scan_queued",
    "nav_owns_screen",
    "home_ad_pending",
    "battle_live",
    "tournament",
    "ad_pending",
)
PATHS = (
    "routine_decision",
    "routine_decision_home",
    "step_home_auto_routines",
    "step_auto_routines",
    "request_scan",
    "request_setup_test",
)
_AUTO_ON = {"routines": {"auto_claim_event": True}}


def _apply(col: GemCollector, f: dict[str, bool]) -> None:
    col.running = f["running"]
    col._setup_tester.active = f["setup_active"]
    col._battle_menu.active = f["routine_active"]
    col._scanner.running = f["scan_running"]
    col._scanner.queued = f["scan_queued"]
    col._nav.pending_action = object() if f["nav_owns_screen"] else None
    col._home_ad_due_at = 1.0 if f["home_ad_pending"] else None
    col.battle_live = f["battle_live"]
    col._battle_is_tournament = f["tournament"]
    col.ad_pending_due_at = 1.0 if f["ad_pending"] else None
    col.current_wave = 10
    col._last_battle_state = (True, "ok")  # so _effective_battle_live follows col.battle_live while running


def _attempt(fn) -> str:
    try:
        fn()
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return "admit"


def drive(path: str, facts: dict[str, bool], monkeypatch) -> str:
    """Run one path on a fresh real collector; returns "admit" or the refusal (exact text where the code gives one)."""
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home" if path.startswith("step_home") else "unknown"))
    col, _frames = make_collector(_AUTO_ON, frame=battle_frame() if path == "request_setup_test" else blank_frame())
    _apply(col, facts)
    started: list[str] = []
    col._battle_menu.start = lambda task, **kw: started.append(task)
    if path == "routine_decision":
        return col._routine_decision("history", True)["reason"] or "admit"
    if path == "routine_decision_home":
        return col._routine_decision("event_missions", False, lambda: True)["reason"] or "admit"
    if path == "step_home_auto_routines":
        col._step_home_auto_routines(blank_frame(), time.monotonic() + 1e6)
        return "admit" if started else "refused"
    if path == "step_auto_routines":
        col._step_auto_routines(time.monotonic() + 1e6)
        return "admit" if started else "refused"
    if path == "request_scan":
        refusal = _attempt(col.request_scan)
        if refusal != "admit":
            return refusal
        return "admit:running" if col._scanner.running else "admit:queued"
    if path == "request_setup_test":
        return _attempt(col.request_setup_test)
    raise AssertionError(path)


def _expected_row(path: str, facts: dict[str, bool]) -> str:
    table = expected.TABLES[path]
    index = int("".join("1" if facts[f] else "0" for f in FACTS), 2)
    return expected.LEGEND[path][table[index]]


def _bits_rows():
    for bits in itertools.product((False, True), repeat=len(FACTS)):
        yield dict(zip(FACTS, bits))


# --- Part B: admission over the full boolean product -------------------------------------------------------


def test_expected_module_is_complete_and_well_formed():
    assert expected.FACTS == FACTS
    assert set(expected.TABLES) == set(PATHS) == set(expected.LEGEND)
    for path in PATHS:
        assert len(expected.TABLES[path]) == 2 ** len(FACTS), path
        assert set(expected.TABLES[path]) <= set(expected.LEGEND[path]), path


@pytest.mark.parametrize("path", PATHS)
def test_admission_matches_the_literal_table_over_the_full_fact_product(path, monkeypatch):
    sent = record_adb_taps(monkeypatch)
    observed_reason = path in ("routine_decision", "routine_decision_home", "request_scan", "request_setup_test")
    wrong: list[str] = []
    for facts in _bits_rows():
        want = _expected_row(path, facts)
        got = drive(path, facts, monkeypatch)
        if not observed_reason and got == "refused" and want != "admit":
            got = want  # admit-vs-refuse was observed; the label itself is pinned by the clause-order test below
        if got != want:
            wrong.append(f"{''.join('1' if facts[f] else '0' for f in FACTS)}: got {got!r}, expected {want!r}")
    assert not wrong, f"{path}: {len(wrong)} rows differ, first: {wrong[:3]}"
    assert sent == []


@pytest.mark.parametrize("path", ("step_home_auto_routines", "step_auto_routines"))
def test_step_path_refusal_labels_follow_the_recorded_clause_order(path):
    for facts in _bits_rows():
        want = _expected_row(path, facts)
        first = next((label for f, v, label in expected.PRECEDENCE[path] if facts[f] == v), "admit")
        assert want == first, (path, facts)


def test_a_home_ad_verify_timer_blocks_the_home_auto_step_like_the_due_timer(monkeypatch):
    record_adb_taps(monkeypatch)
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
    col, _ = make_collector(_AUTO_ON, frame=blank_frame())
    col.running = True
    started: list[str] = []
    col._battle_menu.start = lambda task, **kw: started.append(task)
    col._home_ad_verify_at = 1.0
    col._step_home_auto_routines(blank_frame(), time.monotonic() + 1e6)
    assert started == []
    col._home_ad_verify_at = None
    col._step_home_auto_routines(blank_frame(), time.monotonic() + 1e6)
    assert started == ["event_missions"]


def test_a_home_ad_verify_timer_refuses_a_manual_home_routine_like_the_due_timer(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    assert col._routine_decision("event_missions", False, lambda: True)["reason"] is None
    col._home_ad_verify_at = 1.0
    assert col._routine_decision("event_missions", False, lambda: True)["reason"] == "home_ad_pending"
    col._home_ad_verify_at = None
    col._home_ad_due_at = 1.0
    assert col._routine_decision("event_missions", False, lambda: True)["reason"] == "home_ad_pending"


def test_battle_menu_start_checks_only_its_own_active_flag(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=battle_frame())
    col._setup_tester.active = True
    col._scanner.running = True
    started = col._battle_menu.start("history", battle_live=True)
    assert started["active"] is True
    with pytest.raises(RuntimeError, match="already running"):
        col._battle_menu.start("cards", battle_live=True)


# --- Part A: step_once order -------------------------------------------------------------------------------


class _Spies:
    """Replaces every controller step on the instance with a recorder; `ret` sets what a given spy returns."""

    def __init__(self, col: GemCollector, monkeypatch, ret: dict[str, object] | None = None) -> None:
        self.calls: list[tuple[str, dict]] = []
        self.ret = ret or {}
        targets = {
            "setup.step": (col._setup_tester, "step"),
            "routine.step": (col._battle_menu, "step"),
            "scan.step": (col._scanner, "step"),
            "scan.try_start": (col._scanner, "try_start_from_frame"),
            "scan.abort_for_battle": (col._scanner, "abort_for_battle"),
            "nav.step": (col._nav, "step"),
            "nav.verify_on": (col._nav, "verify_on"),
            "nav.settle_pending_start": (col._nav, "settle_pending_start"),
            "nav.on_enter_battle": (col._nav, "on_enter_battle"),
            "nav.recheck_settled_run": (col._nav, "recheck_settled_run"),
            "col.home_ad_gem": (col, "_step_home_ad_gem"),
            "col.home_auto": (col, "_step_home_auto_routines"),
            "col.settle_home_ad": (col, "_settle_home_ad_gem_for_battle"),
            "col.ad_gems": (col, "_step_ad_gems"),
            "col.floating_gems": (col, "_step_floating_gems"),
            "col.auto": (col, "_step_auto_routines"),
            "col.wave_watch": (col, "_step_wave_watch"),
            "col.hud_meta": (col, "_step_hud_meta"),
            "col.reset_live_coins": (col, "_reset_live_coins"),
        }
        for name, (obj, attr) in targets.items():
            monkeypatch.setattr(obj, attr, self._make(name))

    def _make(self, name: str):
        def spy(*args, **kwargs):
            self.calls.append((name, kwargs))
            value = self.ret.get(name, False)
            return value() if callable(value) else value

        return spy

    @property
    def names(self) -> list[str]:
        return [n for n, _ in self.calls]


def _stepper(monkeypatch, frame, ret=None):
    record_adb_taps(monkeypatch)
    col, _frames = make_collector(frame=frame)
    col.running = True
    return col, _Spies(col, monkeypatch, ret)


def test_active_setup_test_steps_first_and_when_it_owns_the_tick_nothing_else_steps(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"setup.step": True})
    col._setup_tester.active = True
    col._battle_menu.active = True
    col._scanner.running = True
    col.step_once()
    assert spies.names == ["setup.step"]


def test_active_routine_steps_next_and_consumes_the_tick(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"routine.step": True})
    col._battle_menu.active = True
    col._scanner.running = True
    col.step_once()
    assert spies.names == ["routine.step"]


def test_a_setup_test_that_does_not_own_the_tick_lets_the_routine_step_after_it(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"routine.step": True})
    col._setup_tester.active = True
    col._battle_menu.active = True
    col.step_once()
    assert spies.names == ["setup.step", "routine.step"]


def test_a_routine_that_does_not_own_the_tick_falls_through_to_the_rest_of_the_step(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"nav.step": True})
    col._battle_menu.active = True
    col.step_once()
    assert spies.names == ["routine.step", "nav.step"]


def test_off_battle_a_running_scanner_steps_and_returns_before_the_navigator(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame())
    col._scanner.running = True
    col.step_once()
    assert spies.names == ["scan.step"]


def test_a_queued_scanner_that_promotes_verifies_the_navigator_then_steps(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"scan.try_start": True})
    col._scanner.queued = True
    col.step_once()
    assert spies.names == ["scan.try_start", "nav.verify_on", "scan.step"]


def test_the_navigator_steps_with_force_home_equal_to_scanner_queued(monkeypatch):
    for queued in (False, True):
        col, spies = _stepper(monkeypatch, blank_frame(), {"nav.step": True})
        col._scanner.queued = queued
        col.step_once()
        nav_calls = [kw for n, kw in spies.calls if n == "nav.step"]
        assert len(nav_calls) == 1 and nav_calls[0]["force_home"] is queued
        assert "scan.step" not in spies.names


def test_off_battle_with_nothing_acting_falls_to_home_ad_gem_then_home_auto_routines(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame())
    col.step_once()
    assert spies.names == ["nav.step", "col.home_ad_gem", "col.home_auto"]


def test_in_battle_a_running_scanner_is_aborted_the_navigator_never_steps_and_harvest_precedes_auto_routines(monkeypatch):
    col, spies = _stepper(monkeypatch, battle_frame())
    col._scanner.running = True
    col.step_once()
    names = spies.names
    assert names[0] == "scan.abort_for_battle"
    assert "nav.step" not in names and "scan.step" not in names
    tail = [n for n in names if n in ("col.settle_home_ad", "col.ad_gems", "col.floating_gems", "col.auto")]
    assert tail == ["col.settle_home_ad", "col.ad_gems", "col.floating_gems", "col.auto"]
    assert names[-1] == "col.auto"


def test_when_a_setup_test_finishes_run_start_wave_and_live_coin_state_are_reset(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"setup.step": lambda: setattr(col._setup_tester, "active", False) or True})
    col._setup_tester.active = True
    col._run_started_at = 123.0
    col._run_start_exact = True
    col.current_wave = 12
    col.step_once()
    assert col._run_started_at is None and col._run_start_exact is False and col.current_wave is None
    assert "col.reset_live_coins" in spies.names


def test_a_setup_test_that_is_still_active_keeps_run_state(monkeypatch):
    col, spies = _stepper(monkeypatch, blank_frame(), {"setup.step": True})
    col._setup_tester.active = True
    col._run_started_at = 123.0
    col.current_wave = 12
    col.step_once()
    assert col._run_started_at == 123.0 and col.current_wave == 12
    assert "col.reset_live_coins" not in spies.names
