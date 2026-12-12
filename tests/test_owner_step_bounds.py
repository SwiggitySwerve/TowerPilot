"""Every screen owner (Battle Menu routine, Setup Test, inventory scan) ends on its own when it stops making progress:
a side menu that never opens, or a step that raises on every tick, aborts instead of owning the screen forever."""
from __future__ import annotations

import random
import threading
from pathlib import Path

import numpy as np

from towerpilot import battle_menu, detectors, loadouts, screens
from towerpilot.enums import SetupPhase
from towerpilot.scanner import InventoryScanner
from towerpilot.setup_test import SetupTester

_FRAME = np.zeros((2560, 1080, 3), dtype=np.uint8)


def _routine(tmp_path: Path, taps: list[str], notices: list[str]) -> battle_menu.BattleMenuRoutine:
    def tap(pt, frame, *, reason="", input_display=None, **_kw):
        taps.append(reason)
        return {"x": pt[0], "y": pt[1]}

    return battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (_FRAME, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "battle_history.json"),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        notify=notices.append,
        step_delay_sec=0.0,
        lines_fn=lambda imgs: [[]],
    )


def _drive(owner_step, is_active, ticks: int = 60) -> int:
    now = 100.0
    for n in range(ticks):
        if not is_active():
            return n
        owner_step(now)
        now += 2.0
    return ticks


def test_routine_aborts_when_the_side_menu_never_opens(tmp_path, monkeypatch):
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed")
    taps: list[str] = []
    notices: list[str] = []
    routine = _routine(tmp_path, taps, notices)
    routine.start("history", battle_live=True)

    _drive(lambda now: routine.step(_FRAME, now), lambda: routine.active)

    assert routine.active is False
    assert routine.phase == "aborted"
    assert "side menu did not open after 4 toggle attempts" in (routine.error or "")
    assert taps == ["battle_menu:open"] * 4
    assert len(notices) == 1


def test_routine_aborts_when_its_step_keeps_raising(tmp_path, monkeypatch):
    def boom(_f):
        raise TimeoutError("OCR timed out")

    monkeypatch.setattr(detectors, "side_menu_state", boom)
    taps: list[str] = []
    notices: list[str] = []
    routine = _routine(tmp_path, taps, notices)
    routine.start("history", battle_live=True)

    steps = _drive(lambda now: routine.step(_FRAME, now), lambda: routine.active)

    assert routine.active is False
    assert steps == 4
    assert "step kept failing: OCR timed out" in (routine.error or "")
    assert taps == []
    assert len(notices) == 1


def test_return_closes_the_verified_menu_immediately_then_checks_a_fresh_hud(tmp_path, monkeypatch):
    taps: list[str] = []
    routine = _routine(tmp_path, taps, [])
    routine.start("daily_quests", battle_live=True)
    routine.phase = "return_to_game"
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if taps else "open")
    grabs = []
    routine._grab = lambda: (grabs.append("fresh") or _FRAME, None)
    assert routine.step(_FRAME, 100.0)
    assert taps == ["battle_menu:close"] and grabs == ["fresh"]
    assert routine.active and routine.last_result is None
    assert not routine.step(_FRAME, 101.0)
    assert grabs == ["fresh", "fresh"] and routine.phase == "done"


def test_a_flickering_menu_cannot_reset_close_attempts(tmp_path, monkeypatch):
    taps: list[str] = []
    routine = _routine(tmp_path, taps, [])
    routine.start("daily_quests", battle_live=True)
    routine.phase = "return_to_game"
    # The X is there on every return check, then obscured again on the next capture.
    state = {"menu": "open"}
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: state["menu"])
    for tick in range(20):
        state["menu"] = "open" if tick % 2 == 0 else "obscured"
        if not routine.step(_FRAME, 100.0 + tick * 2):
            break
    assert routine.phase == "aborted" and len(taps) == 4
    assert set(taps) == {"battle_menu:close"}
    assert "could not close" in routine.error


def test_routine_step_error_counts_reset_by_progress(tmp_path, monkeypatch):
    """A step that raises once and then succeeds keeps the routine going."""
    calls = {"n": 0}

    def flaky(_f):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("OCR timed out")
        return "open"

    monkeypatch.setattr(detectors, "side_menu_state", flaky)
    routine = _routine(tmp_path, [], [])
    routine.start("history", battle_live=True)
    assert routine.step(_FRAME, 100.0) is True
    assert routine.active is True
    routine.step(_FRAME, 102.0)
    assert routine.phase == "open_target"


def _setup_tester(taps: list[str], notices: list[str]) -> SetupTester:
    def tap(pt, frame, *, reason="", input_display=None, **_kw):
        taps.append(reason)
        return {"x": pt[0], "y": pt[1]}

    return SetupTester(
        grab_verified_frame=lambda: (_FRAME, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        log=lambda *a, **kw: None,
        notify=notices.append,
        step_cooldown_sec=0.0,
    )


def _battle_hud(monkeypatch) -> None:
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: True)
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: {"readable": True, "tier": 5, "tournament": False})
    monkeypatch.setattr(detectors, "read_wave_strict", lambda f: 10)


def test_setup_test_aborts_when_the_side_menu_never_opens(monkeypatch):
    _battle_hud(monkeypatch)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed")
    taps: list[str] = []
    notices: list[str] = []
    tester = _setup_tester(taps, notices)
    tester.start_surrender(battle_live=True, current_wave=10, max_wave=50)

    _drive(lambda now: tester.step(_FRAME, now, known_wave=10), lambda: tester.active)

    assert tester.active is False
    assert "side menu did not open after 4 toggle attempts" in (tester.error or "")
    assert taps == ["setup_test:open_side_menu"] * 4
    assert len(notices) == 1


def test_setup_test_aborts_when_its_step_keeps_raising(monkeypatch):
    _battle_hud(monkeypatch)

    def boom(_f):
        raise TimeoutError("OCR timed out")

    monkeypatch.setattr(detectors, "side_menu_state", boom)
    taps: list[str] = []
    notices: list[str] = []
    tester = _setup_tester(taps, notices)
    tester.start_surrender(battle_live=True, current_wave=10, max_wave=50)

    steps = _drive(lambda now: tester.step(_FRAME, now, known_wave=10), lambda: tester.active)

    assert tester.active is False
    assert steps == 4
    assert "step kept failing: OCR timed out" in (tester.error or "")
    assert taps == []


def test_scan_aborts_when_its_step_keeps_raising(tmp_path, monkeypatch):
    """Reads the scan guards itself (identify, parse) already count as failures; anything else that raises must too."""

    def boom(_f):
        raise TimeoutError("OCR timed out")

    monkeypatch.setattr(detectors, "menu_toggle_visible", boom)

    taps: list[str] = []
    notices: list[tuple] = []
    scanner = InventoryScanner(
        grab_verified_frame=lambda: (_FRAME, None),
        check_foreground=lambda disp: (True, "ok"),
        tap=lambda pt, frame, *, reason="", input_display=None: taps.append(reason) or {"dispatched": True},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        notify=lambda msg, title="Tower Pilot": notices.append((msg, title)),
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        rng=random.Random(3),
        step_delay_sec=(0.0, 0.0),
        identify_fn=lambda f: None,
    )
    scanner.request_scan(scope="cards", battle_live=False)
    assert scanner.running is True

    steps = _drive(lambda now: scanner.step(_FRAME, now), lambda: scanner.running)

    assert scanner.running is False
    assert steps == 3
    assert "step error: OCR timed out" in (scanner.error or "")
    assert taps == []
    assert len(notices) == 1


def test_routine_counts_toggle_attempts_the_dispatcher_refuses(tmp_path, monkeypatch):
    """A dispatcher that returns None (refused, or sent with no reply) is charged too."""
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed")
    attempts: list[str] = []
    routine = _routine(tmp_path, [], [])
    routine._tap = lambda pt, frame, *, reason="", **_kw: attempts.append(reason)  # always None
    routine.start("history", battle_live=True)

    _drive(lambda now: routine.step(_FRAME, now), lambda: routine.active)

    assert routine.active is False
    assert "side menu did not open after 4 toggle attempts" in (routine.error or "")
    assert attempts == ["battle_menu:open"] * 4


def _stats_screen() -> screens.Screen:
    home = screens.Target("home", (400, 2200, 280, 120), "HOME", ("home",))
    return screens.Screen("game_stats", {}, {"home": home})


def test_setup_test_ends_when_game_stats_never_clears_before_battle(monkeypatch):
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: False)
    monkeypatch.setattr(screens, "identify", lambda f: _stats_screen())
    taps: list[str] = []
    tester = _setup_tester(taps, [])
    tester.start_iteration(battle_live=False, current_wave=None, max_wave=50)

    _drive(lambda now: tester.step(_FRAME, now), lambda: tester.active)

    assert tester.active is False
    assert "GAME STATS still showing after 4 HOME taps" in (tester.error or "")
    assert taps == ["setup_test:clear_stats"] * 4


def test_setup_test_ends_when_game_stats_never_clears_after_surrender(monkeypatch):
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: False)
    monkeypatch.setattr(screens, "identify", lambda f: _stats_screen())
    taps: list[str] = []
    tester = _setup_tester(taps, [])
    tester.start_surrender(battle_live=True, current_wave=10, max_wave=50)
    tester.phase = SetupPhase.TAP_HOME  # the surrender was confirmed; GAME STATS is up

    _drive(lambda now: tester.step(_FRAME, now), lambda: tester.active)

    assert tester.active is False
    assert "GAME STATS still showing after 4 HOME taps" in (tester.error or "")
    assert taps == ["setup_test:stats_home"] * 4


def test_scan_ends_when_the_equipped_modules_read_keeps_failing(tmp_path):
    """The active preset already selected is not progress: the parse failures add up to an abort."""
    modules = screens.Screen("modules", {"active_preset": "Preset 1", "presets": ["Preset 1"]}, {})

    def parse(_f):
        raise ValueError("no slots read")

    scanner = InventoryScanner(
        grab_verified_frame=lambda: (_FRAME, None),
        check_foreground=lambda disp: (True, "ok"),
        tap=lambda *a, **kw: {"dispatched": True},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        notify=lambda *a, **kw: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        rng=random.Random(5),
        step_delay_sec=(0.0, 0.0),
        identify_fn=lambda f: modules,
        parse_modules_fn=parse,
    )
    scanner.request_scan(scope="modules", battle_live=False)

    _drive(lambda now: scanner.step(_FRAME, now), lambda: scanner.running)

    assert scanner.running is False
    assert "Modules equipped parse failed: no slots read" in (scanner.error or "")


def test_setup_test_gives_each_game_stats_screen_its_own_home_budget(monkeypatch):
    """Three HOME taps to clear GAME STATS before the battle leave the post-surrender GAME STATS a full budget."""
    seen = {"screen": "game_stats", "stats_taps": 0}

    def identify(_f):
        if seen["screen"] == "home":
            return screens.Screen("home", {}, {"battle": screens.Target("battle", (400, 1800, 280, 120), "BATTLE", ("battle",))})
        return _stats_screen()

    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: False)
    monkeypatch.setattr(screens, "identify", identify)
    monkeypatch.setattr(screens, "validate_target", lambda *a, **kw: True)
    taps: list[str] = []
    tester = _setup_tester(taps, [])

    def tap(pt, frame, *, reason="", input_display=None, **_kw):
        taps.append(reason)
        if reason == "setup_test:clear_stats":
            seen["stats_taps"] += 1
            if seen["stats_taps"] == 3:
                seen["screen"] = "home"
        return {"x": pt[0], "y": pt[1]}

    tester._tap = tap
    tester.start_iteration(battle_live=False, current_wave=None, max_wave=50)
    _drive(lambda t: tester.step(_FRAME, t), lambda: tester.active and tester.phase != SetupPhase.WAIT_BATTLE)
    assert tester.phase == SetupPhase.WAIT_BATTLE
    assert taps == ["setup_test:clear_stats"] * 3 + ["setup_test:enter_battle"]

    # The battle is verified (its HUD and a readable wave), then surrendered; GAME STATS is up again
    _battle_hud(monkeypatch)
    tester._next_step_at = 0.0
    tester.step(_FRAME, 50.0, known_wave=10)  # before _drive's clock starts
    assert tester.phase == SetupPhase.OPEN_MENU
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: False)
    seen["screen"] = "game_stats"
    tester.phase = SetupPhase.TAP_HOME
    _drive(lambda t: tester.step(_FRAME, t), lambda: tester.active)
    assert taps[4:] == ["setup_test:stats_home"] * 4


def test_setup_test_budget_resets_on_the_verified_battle_even_if_the_battle_tap_reply_is_lost(monkeypatch):
    """BATTLE reached the game but its dispatch returned None: the verified battle still resets the HOME budget."""
    tester = _setup_tester([], [])
    tester.start_iteration(battle_live=False, current_wave=None, max_wave=50)
    tester._stats_home_taps = 3  # three HOME taps cleared the GAME STATS before the battle
    tester.phase = SetupPhase.WAIT_BATTLE  # the BATTLE tap's reply was lost; the battle came up anyway
    _battle_hud(monkeypatch)
    tester.step(_FRAME, 100.0, known_wave=10)
    assert tester.phase == SetupPhase.OPEN_MENU
    assert tester._stats_home_taps == 0


def test_scan_failures_reset_once_the_equipped_read_succeeds(tmp_path):
    """Two failed equipped reads then a good one: a later single refused slot tap must not end the scan."""
    modules = screens.Screen("modules", {"active_preset": "Preset 1", "presets": ["Preset 1"]}, {})
    reads = {"n": 0}

    def parse(_f):
        reads["n"] += 1
        if reads["n"] <= 2:
            raise ValueError("no slots read")
        return {"slots": {}}

    scanner = InventoryScanner(
        grab_verified_frame=lambda: (_FRAME, None),
        check_foreground=lambda disp: (True, "ok"),
        tap=lambda *a, **kw: None,  # refused
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        notify=lambda *a, **kw: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        rng=random.Random(5),
        step_delay_sec=(0.0, 0.0),
        identify_fn=lambda f: modules,
        parse_modules_fn=parse,
    )
    scanner.request_scan(scope="modules", battle_live=False)
    _drive(lambda t: scanner.step(_FRAME, t), lambda: scanner.running and reads["n"] < 3)
    assert reads["n"] == 3
    # Only the refused slot tap after the good read counts (before the fix: 2 + 1 = the abort limit)
    assert scanner.running is True and scanner._failures == 1
