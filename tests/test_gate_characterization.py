"""Characterization pins for every central tap gate (offline, synthetic frames, no real ADB socket).

These pass unchanged on today's code and must keep passing through every later phase. Every name is reached
through the facades (`towerpilot.collector`, `towerpilot.battle_menu`) so the module splits cannot break them.

CLAUDE.md hard rule -> named tests
- Rule 1 (ADB via socket only; taps/swipes go through Tapper -> adb.shell):
  test_tapper_*, test_menu_swipe_*, test_dispatch_tap_*_sends_nothing
- Rule 2 (never end a run, never spend):
  test_nav_edges_have_no_outgoing_edge_from_battle, test_plan_path_from_battle_has_no_path,
  test_denylist_patterns_reject_spend_and_surrender_labels, test_validate_target_refuses_battle_unknown_and_out_of_bounds,
  test_validate_target_allowlist_matrix, test_safe_tap_aborts_inside_forbidden_rects_and_never_taps,
  test_safe_tap_guild_rects_only_fenced_with_the_guild_guard
- Rule 3 (Tower on screen or hands off; battle taps vs menu taps):
  test_dispatch_tap_refuses_ability_row_and_open_side_menu_and_sends_nothing, test_check_safety_guard_*,
  test_foreground_blocker_is_none_only_when_the_game_is_first_non_decor_window,
  test_safe_tap_home_entry_without_a_validated_target_is_refused,
  test_dispatch_menu_tap_*, test_dispatch_menu_swipe_*, test_tap_cfg_*, test_tapper_*
- Rule 4 (MuMu native capture is preview-only): not a tap gate; covered by tests/test_collector.py and tests/test_adb.py
- Rule 5 (no machine state or game images in git): not a runtime gate; these tests use synthetic numpy frames only

Already covered elsewhere (not repeated here): tests/test_screens.py::test_denylist_rejects_all_forbidden_labels,
test_coordinate_safety_fences_and_nav_edge_invariants, test_plan_path_bfs_and_battle_no_exit;
tests/test_collector.py::test_collector_refuses_tap_when_foreground_blocked and ::test_collector_refuses_tap_inside_ability_row;
tests/test_adb.py::test_foreground_blocker_rules; tests/test_home_claims.py (Home-entry fences end to end).

Discrepancies between CLAUDE.md and the real gates are noted in the comments next to the pin that shows them.
"""
from __future__ import annotations

import random
import threading
from typing import Any

import numpy as np
import pytest

from tests.support.fakes import battle_frame, blank_frame, make_collector, record_adb_taps
from towerpilot import adb, battle_menu, detectors, screens
from towerpilot.collector import GemCollector
from towerpilot.input import TapRefused, Tapper

SHAPE = (2560, 1080, 3)
SAFE_PT = (500, 1000)  # outside the ability row, the side-menu column and every forbidden rect
ABILITY_PT = (220, 1555)  # centre of REF_ABILITY_ROW (10, 1495, 420, 120)
SIDE_MENU_PT = (900, 500)  # inside REF_SIDE_MENU_COLUMN (840, 0, 240, 1100)


# --- (a) screens -----------------------------------------------------------------------------------------------

def test_nav_edges_have_no_outgoing_edge_from_battle():
    assert [e for e in screens.NAV_EDGES if e.src == "battle"] == []
    assert not any(screens.is_forbidden_label(e.target_name) for e in screens.NAV_EDGES)


def test_plan_path_from_battle_has_no_path():
    # battle -> battle is the trivial empty path (src == dst); anything else is unreachable
    for dst in ("home", "cards", "modules", "game_stats", "tournament_board", "unknown"):
        assert screens.plan_path("battle", dst) is None


@pytest.mark.parametrize(
    "text",
    ["$4.99", "$ 4.99", "200 gems", "1 Gem", "BUY", "MERGE", "SHATTER", "CLAIM", "Dissonant Run", "EXIT BATTLE", "END ROUND", "SURRENDER", "QUIT"],
)
def test_denylist_patterns_reject_spend_and_surrender_labels(text: str):
    assert any(p.search(text) for p in screens.DENYLIST_PATTERNS)
    assert screens.is_forbidden_label(text) is True
    assert screens.is_forbidden_label(text.lower()) is True or text.startswith("$")


def test_denylist_patterns_do_not_flag_plain_navigation_labels():
    for text in ("BATTLE", "Preset 1", "MISSIONS 3/8", "Tap To Return To Game", ""):
        assert screens.is_forbidden_label(text) is False


def test_validate_target_refuses_battle_unknown_and_out_of_bounds():
    ok = screens.Target("battle", (300, 1700, 480, 200), "BATTLE", ("battle",))
    assert screens.validate_target("home", ok, SHAPE) is True
    assert screens.validate_target("battle", ok, SHAPE) is False
    assert screens.validate_target("unknown", ok, SHAPE) is False
    # out of bounds: past the right edge, past the bottom, negative origin, empty rect, negative inset, 2-D-less shape
    for rect in ((1000, 1700, 200, 200), (300, 2500, 480, 200), (-1, 1700, 480, 200), (300, 1700, 0, 200)):
        assert screens.validate_target("home", screens.Target("battle", rect, "BATTLE", ("battle",)), SHAPE) is False
    assert screens.validate_target("home", screens.Target("battle", ok.rect, "BATTLE", ("battle",), inset_px=-1), SHAPE) is False
    assert screens.validate_target("home", ok, (2560,)) is False


_MATRIX_SHAPE = SHAPE
_MATRIX_PROBES = [
    (300, 1700, 480, 200), (365, 1367, 51, 66), (48, 344, 149, 149), (870, 150, 200, 100),
    (378, 2420, 140, 100), (100, 200, 200, 80), (100, 380, 200, 80), (77, 1663, 447, 148),
    (200, 400, 300, 100), (200, 700, 300, 100), (20, 250, 300, 100), (200, 2400, 300, 100),
]
_MATRIX_LABELS = {
    "home_missions": "MISSIONS 3/8", "return": "Tap to return to game", "event_claim": "CLAIM",
    "daily_claim": "CLAIM", "daily_chest": "5", "missions_tab": "MISSIONS", "guild_chest": "100",
    "members_tab": "Members",
}
_MATRIX_SCREENS = (
    "battle", "unknown", "home", "modules", "cards", "game_stats", "event", "guild", "daily", "tournament_modal", "settings",
)
_MATRIX_NAMES = (
    "battle", "resume", "tier_prev", "tier_next", "tournament", "rail_event", "rail_guild", "home_missions",
    "nav_home", "nav_cards", "nav_modules", "preset_1", "home", "retry", "return", "event_claim", "daily_claim",
    "daily_chest", "missions_tab", "guild_chest", "members_tab",
    # invented names: must never validate on any screen
    "settings", "store", "buy_button", "exit_battle", "surrender", "reroll",
)
# screen -> target names that validate at SOME probe rect with a plausible label. Every other (screen, name) cell is False.
_VALIDATE_TARGET_TRUE_CELLS: dict[str, tuple[str, ...]] = {
    "battle": (),
    "unknown": (),
    "home": ("battle", "home_missions", "nav_cards", "nav_modules", "rail_event", "rail_guild", "resume", "tier_next", "tier_prev", "tournament"),
    "modules": ("nav_cards", "nav_home", "preset_1"),
    "cards": ("nav_home", "nav_modules", "preset_1"),
    "game_stats": ("home", "retry"),
    "event": ("event_claim", "missions_tab", "return"),
    "guild": ("guild_chest", "members_tab", "return"),
    "daily": ("daily_chest", "daily_claim", "return"),
    "tournament_modal": (),
    "settings": (),
}


def test_validate_target_allowlist_matrix():
    got: dict[str, tuple[str, ...]] = {}
    for scr in _MATRIX_SCREENS:
        hits = []
        for name in _MATRIX_NAMES:
            label = _MATRIX_LABELS.get(name, "Label")
            if any(
                screens.validate_target(scr, screens.Target(name, r, label, (), label_box=r), _MATRIX_SHAPE)
                for r in _MATRIX_PROBES
            ):
                hits.append(name)
        got[scr] = tuple(sorted(hits))
    assert got == {k: tuple(sorted(v)) for k, v in _VALIDATE_TARGET_TRUE_CELLS.items()}



def test_members_tab_validates_only_as_the_guild_members_tab_left_of_the_store_fence():
    def ok(rect, label="Members", screen="guild"):
        return screens.validate_target(screen, screens.Target("members_tab", rect, label, ("guild",)), SHAPE)

    assert ok((60, 275, 180, 70))  # live: the label at y 290
    assert not ok((60, 275, 280, 70))  # right edge past x 330, toward the Store tab
    assert not ok((60, 225, 180, 70))  # above the tab row
    assert not ok((60, 340, 180, 70))  # below it
    for label in ("Store", "Guardian", "Leave", "Members 5"):
        assert not ok((60, 275, 180, 70), label)
    assert not ok((60, 275, 180, 70), screen="event")


# --- (b) collector battle-tap gates ----------------------------------------------------------------------------

def test_dispatch_tap_refuses_ability_row_and_open_side_menu_and_sends_nothing(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    frame = battle_frame()

    assert collector._safe_tap_point(ABILITY_PT, frame) == (False, "in_ability_row")
    assert collector._dispatch_tap(ABILITY_PT, frame, "t", display_resolved=True) is None

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "open")
    assert collector._safe_tap_point(SIDE_MENU_PT, frame) == (False, "under_open_side_menu")
    assert collector._dispatch_tap(SIDE_MENU_PT, frame, "t", display_resolved=True) is None
    assert sent == []


def test_dispatch_tap_safe_point_goes_through_adb_shell(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    res = collector._dispatch_tap(SAFE_PT, battle_frame(), "t", display_resolved=True)
    assert res is not None and res["dispatched"] is True
    assert len(sent) == 1 and sent[0].startswith("input")


def test_dispatch_tap_side_menu_column_is_fine_when_the_menu_is_confirmed_closed(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    assert collector._safe_tap_point(SIDE_MENU_PT, battle_frame()) == (True, "ok")


def test_dispatch_tap_stop_event_sends_nothing(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    collector._stop_event.set()
    assert collector._dispatch_tap(SAFE_PT, battle_frame(), "t", display_resolved=True) is None
    assert sent == []


def test_check_safety_guard_reports_hud_obscured_without_the_hud(monkeypatch):
    # The HUD refusal stands; the foreground is still read (an app over the game also hides the HUD), so the tap path
    # watch counts it. With check_foreground=False nothing is read.
    looked: list[int] = []
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: looked.append(1) or ["com.android.chrome/Main"])
    collector, _ = make_collector()
    assert collector._check_safety_guard(blank_frame()) == (False, "hud_obscured")
    assert collector.menu_state == "obscured" and collector.battle_live is False
    assert looked == [1] and collector.foreground_blocker is not None
    assert collector._check_safety_guard(blank_frame(), check_foreground=False) == (False, "hud_obscured")
    assert looked == [1]


def test_check_safety_guard_battle_only_off_skips_every_check(monkeypatch):
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: pytest.fail("foreground checked with the guard disabled"))
    collector, _ = make_collector({"safety": {"battle_only": False}})
    assert collector._check_safety_guard(blank_frame()) == (True, "guard_disabled")
    assert collector.battle_live is True and collector.foreground_blocker is None


def test_check_safety_guard_foreground_is_checked_unless_asked_not_to(monkeypatch):
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.mumu.store/Ad", f"{adb.GAME_PKG}/Activity"])
    collector, _ = make_collector()
    assert collector._check_safety_guard(battle_frame()) == (False, "covered_by:com.mumu.store")
    assert collector.battle_live is False
    assert collector._check_safety_guard(battle_frame(), check_foreground=False) == (True, "ok")
    assert collector.battle_live is True


def test_check_foreground_unreadable_windows_fail_closed(monkeypatch):
    def boom(*a, **kw):
        raise OSError("socket down")

    monkeypatch.setattr(adb, "visible_windows", boom)
    collector, _ = make_collector()
    assert collector._check_foreground(None) == (False, "windows_unreadable:OSError")


# --- (c) menu dispatchers: pin exactly what they do and do not check today ---------------------------------------

class _CfgSpy:
    """Captures the cfg and kwargs the dispatchers hand the tapper; optionally raises."""

    def __init__(self, exc: Exception | None = None) -> None:
        self.exc = exc
        self.taps: list[dict[str, Any]] = []
        self.swipes: list[dict[str, Any]] = []

    def tap(self, serial, x, y, **kw):
        self.taps.append({"serial": serial, "x": x, "y": y, **kw})
        if self.exc:
            raise self.exc
        return {"x": x, "y": y, "dispatched": True}

    def swipe(self, serial, x1, y1, x2, y2, **kw):
        self.swipes.append({"serial": serial, "p": (x1, y1, x2, y2), **kw})
        if self.exc:
            raise self.exc
        return {"dispatched": True}


def _collector_with(spy: Any) -> GemCollector:
    collector, _ = make_collector()
    collector._tapper = spy
    return collector


def test_dispatch_menu_tap_does_no_screen_or_point_checks_of_its_own():
    # Callers (MenuNavigator, routines) own validation: an ability-row point on a blank (obscured) frame is still forwarded.
    spy = _CfgSpy()
    collector = _collector_with(spy)
    res = collector._dispatch_menu_tap(ABILITY_PT, blank_frame(), reason="menu", input_display=3)
    assert res is not None
    (call,) = spy.taps
    assert (call["x"], call["y"], call["reason"], call["input_display"]) == (*ABILITY_PT, "menu", 3)
    assert call["frame_size"] == (1080, 2560)
    assert call["serial"] == collector._cfg["adb"]["serial"]
    assert call["stop_event"] is collector._stop_event
    assert call["cfg"]["safety"]["jitter_px"] == 5  # uncapped when no jitter_px argument


def test_dispatch_menu_tap_jitter_cap_only_ever_lowers_jitter():
    spy = _CfgSpy()
    collector = _collector_with(spy)
    for requested, expected in ((2, 2), (0, 0), (99, 5), (-4, 0)):
        collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m", jitter_px=requested)
        assert spy.taps[-1]["cfg"]["safety"]["jitter_px"] == expected
    # the cap is per call: the shared tap cfg is rebuilt each time
    assert collector._tap_cfg()["safety"]["jitter_px"] == 5



def test_dispatch_menu_tap_drift_cap_only_ever_lowers_drift():
    spy = _CfgSpy()
    collector = _collector_with(spy)
    collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m")
    assert "drift_px" not in spy.taps[-1]["cfg"]["safety"]  # no argument: the Tapper's own drift
    for requested, expected in ((0, 0), (1, 1), (99, 2), (-4, 0)):
        collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m", drift_px=requested)
        assert spy.taps[-1]["cfg"]["safety"]["drift_px"] == expected
    assert "drift_px" not in collector._tap_cfg()["safety"]


def test_dispatch_menu_tap_logs_the_press_duration_and_drift_on_tap_sent(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    logged: list[dict] = []
    monkeypatch.setattr(collector, "log", lambda msg, **kw: logged.append({"msg": msg, **kw}))
    res = collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="battle_menu:claim_guild_500", drift_px=0)
    (sent,) = [e for e in logged if e.get("event") == "tap_sent"]
    assert sent["duration_ms"] == res["duration_ms"] and 65 <= sent["duration_ms"] <= 130
    assert sent["drift"] == [0, 0]

def test_dispatch_menu_tap_real_tapper_dispatches_even_inside_the_ability_row(monkeypatch):
    # Pins the real behaviour: the ability-row / side-menu fence is the BATTLE tap class only.
    sent = record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    assert collector._dispatch_menu_tap(ABILITY_PT, battle_frame(), reason="menu") is not None
    assert len(sent) == 1


def test_dispatch_menu_tap_stop_event_returns_none_without_calling_the_tapper():
    spy = _CfgSpy()
    collector = _collector_with(spy)
    collector._stop_event.set()
    assert collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m") is None
    assert spy.taps == []


def test_dispatch_menu_tap_refusal_returns_none_unless_raise_if_sent_and_the_command_went_out():
    # refusal before ADB (no __cause__): None, even with raise_if_sent
    collector = _collector_with(_CfgSpy(TapRefused("allow_taps is disabled")))
    assert collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m", raise_if_sent=True) is None
    assert collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m") is None

    # refusal after the ADB command went out (transport error as __cause__)
    try:
        try:
            raise OSError("pipe broke")
        except OSError as cause:
            raise TapRefused("ADB tap failed") from cause
    except TapRefused as sent_exc:
        collector = _collector_with(_CfgSpy(sent_exc))
    assert collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m") is None
    with pytest.raises(TapRefused):
        collector._dispatch_menu_tap(SAFE_PT, battle_frame(), reason="m", raise_if_sent=True)


def test_routine_tap_returns_none_but_records_a_refusal_that_may_have_reached_the_game():
    # A routine tap whose ADB reply was lost may still have landed: _safe_tap returns None to every routine as before,
    # and records that the tap may have been sent (the Guild chest claim then waits for its reveal)
    routine = _collector_with(_CfgSpy(TapRefused("ADB input error: x", sent=True)))._battle_menu
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="m", input_display=None) is None
    assert routine._tap_maybe_sent is True

    routine = _collector_with(_CfgSpy(TapRefused("allow_taps is disabled")))._battle_menu
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="m", input_display=None) is None
    assert routine._tap_maybe_sent is False

    # Sol round 1 S2: a transport error before the command was written (re-raised, it has a cause) was never sent
    try:
        try:
            raise ConnectionRefusedError("adb server down")
        except OSError as cause:
            raise TapRefused("ADB tap failed: adb server down", sent=False) from cause
    except TapRefused as unsent_exc:
        routine = _collector_with(_CfgSpy(unsent_exc))._battle_menu
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="m", input_display=None) is None
    assert routine._tap_maybe_sent is False

    routine = _collector_with(_CfgSpy())._battle_menu
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="m", input_display=None) is not None
    assert routine._tap_maybe_sent is True


def test_dispatch_menu_swipe_forwards_with_default_duration_and_no_point_checks():
    spy = _CfgSpy()
    collector = _collector_with(spy)
    res = collector._dispatch_menu_swipe(ABILITY_PT, (ABILITY_PT[0], ABILITY_PT[1] + 100), blank_frame(), reason="scroll")
    assert res is not None
    (call,) = spy.swipes
    assert call["p"] == (*ABILITY_PT, ABILITY_PT[0], ABILITY_PT[1] + 100)
    assert call["duration_ms"] == 550
    assert call["frame_size"] == (1080, 2560)
    assert call["cfg"]["safety"]["jitter_px"] == 5  # swipes have no jitter cap argument
    assert call["stop_event"] is collector._stop_event


def test_dispatch_menu_swipe_stop_event_and_refusal_return_none():
    spy = _CfgSpy()
    collector = _collector_with(spy)
    collector._stop_event.set()
    assert collector._dispatch_menu_swipe(SAFE_PT, SAFE_PT, battle_frame()) is None
    assert spy.swipes == []

    collector = _collector_with(_CfgSpy(TapRefused("allow_taps is disabled")))
    assert collector._dispatch_menu_swipe(SAFE_PT, SAFE_PT, battle_frame()) is None


def test_menu_swipe_real_tapper_goes_through_adb_shell_only(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    assert collector._dispatch_menu_swipe((500, 1000), (500, 1300), battle_frame(), duration_ms=400) is not None
    assert len(sent) == 1 and sent[0].startswith("input") and "swipe" in sent[0]


# --- (d) input.Tapper and the tap cfg -----------------------------------------------------------------------------

def _tap_cfg(**safety: Any) -> dict[str, Any]:
    base = {"allow_taps": True, "dry_run": False, "jitter_px": 0, "press_ms": [65, 130], "max_taps_per_sec": 1000.0}
    base.update(safety)
    return {"screen": {"width": 1080, "height": 2560}, "safety": base}


@pytest.fixture
def shell_log(monkeypatch) -> list[str]:
    sent: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: sent.append(cmd) or b"")
    return sent


def _tapper() -> Tapper:
    return Tapper(rng=random.Random(0))


def test_tapper_out_of_bounds_is_refused_before_dry_run(shell_log):
    for pt in ((-1, 10), (10, -1), (1080, 10), (10, 2560)):
        with pytest.raises(TapRefused, match="out of bounds"):
            _tapper().tap("s", *pt, cfg=_tap_cfg(dry_run=True))
    assert shell_log == []


def test_tapper_dry_run_short_circuits_even_without_permission_or_serial(shell_log):
    res = _tapper().tap("", 100, 100, cfg=_tap_cfg(dry_run=True, allow_taps=False), reason="r")
    assert res["dispatched"] is False and res["dry_run"] is True and res["reason"] == "r"
    assert shell_log == []


def test_tapper_allow_taps_false_and_missing_serial_refuse(shell_log):
    with pytest.raises(TapRefused, match="allow_taps is disabled"):
        _tapper().tap("s", 100, 100, cfg=_tap_cfg(allow_taps=False))
    with pytest.raises(TapRefused, match="No ADB serial"):
        _tapper().tap("", 100, 100, cfg=_tap_cfg())
    assert shell_log == []


def test_tapper_stop_event_cancels_before_anything_is_sent(shell_log):
    stop = threading.Event()
    stop.set()
    with pytest.raises(TapRefused, match="cancelled before rate-limit wait"):
        _tapper().tap("s", 100, 100, cfg=_tap_cfg(), stop_event=stop)
    assert shell_log == []


def test_tapper_non_empty_adb_output_is_an_error_and_transport_error_keeps_its_cause(monkeypatch):
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: b"Error: bad display\n")
    with pytest.raises(TapRefused, match="ADB input error: Error: bad display"):
        _tapper().tap("s", 100, 100, cfg=_tap_cfg())

    def boom(*a, **kw):
        raise adb.AdbError("closed")

    monkeypatch.setattr(adb, "shell", boom)
    with pytest.raises(TapRefused, match="ADB tap failed") as ei:
        _tapper().tap("s", 100, 100, cfg=_tap_cfg())
    assert isinstance(ei.value.__cause__, adb.AdbError)



def test_tapper_drift_px_zero_presses_and_lifts_on_the_same_pixel(shell_log):
    # Fable (12/9): Guild chests open on about 9% of presses; a press that moves at all may be taken as a drag
    for seed in range(40):
        res = Tapper(rng=random.Random(seed)).tap("s", 300, 700, cfg=_tap_cfg(drift_px=0))
        x1, y1, x2, y2, dur = (int(v) for v in shell_log[-1].split()[-5:])
        assert (x1, y1) == (x2, y2) == (300, 700)
        assert 65 <= dur <= 130 and res["duration_ms"] == dur and res["drift"] == [0, 0]


def test_tapper_default_drift_stays_within_two_px_and_a_larger_drift_px_cannot_raise_it(shell_log):
    moved = set()
    for seed in range(40):
        for cfg in (_tap_cfg(), _tap_cfg(drift_px=9)):
            res = Tapper(rng=random.Random(seed)).tap("s", 300, 700, cfg=cfg)
            x1, y1, x2, y2, _dur = (int(v) for v in shell_log[-1].split()[-5:])
            assert abs(x2 - x1) <= 2 and abs(y2 - y1) <= 2 and res["drift"] == [x2 - x1, y2 - y1]
            moved.add((x2 - x1, y2 - y1))
    assert len(moved) > 1  # the default still varies


def test_tapper_drift_px_none_is_the_default_and_edges_stay_on_screen(shell_log):
    res = Tapper(rng=random.Random(1)).tap("s", 300, 700, cfg=_tap_cfg(drift_px=None))
    assert max(abs(d) for d in res["drift"]) <= 2
    for pt in ((0, 0), (1079, 2559)):
        for cfg in (_tap_cfg(drift_px=0), _tap_cfg()):
            res = Tapper(rng=random.Random(3)).tap("s", *pt, cfg=cfg)
            x1, y1, x2, y2, _dur = (int(v) for v in shell_log[-1].split()[-5:])
            assert 0 <= x2 < 1080 and 0 <= y2 < 2560 and res["drift"] == [x2 - x1, y2 - y1]
            if cfg["safety"].get("drift_px") == 0:
                assert (x2, y2) == pt

def test_tapper_dispatch_uses_the_input_display_and_adb_shell(shell_log):
    res = _tapper().tap("s", 100, 200, cfg=_tap_cfg(), input_display=2)
    assert res["dispatched"] is True and res["x"] == 100 and res["y"] == 200
    assert len(shell_log) == 1 and shell_log[0].startswith("input -d 2 swipe 100 200 ")


def test_tapper_swipe_gates_mirror_tap_gates(shell_log):
    with pytest.raises(TapRefused, match="out of bounds"):
        _tapper().swipe("s", 10, 10, 2000, 10, cfg=_tap_cfg(dry_run=True))
    with pytest.raises(TapRefused, match="Invalid swipe duration"):
        _tapper().swipe("s", 10, 10, 20, 20, duration_ms=0, cfg=_tap_cfg())
    assert _tapper().swipe("", 10, 10, 20, 20, cfg=_tap_cfg(dry_run=True))["dispatched"] is False
    with pytest.raises(TapRefused, match="allow_taps is disabled"):
        _tapper().swipe("s", 10, 10, 20, 20, cfg=_tap_cfg(allow_taps=False))
    with pytest.raises(TapRefused, match="No ADB serial"):
        _tapper().swipe("", 10, 10, 20, 20, cfg=_tap_cfg())
    assert shell_log == []


def test_tap_cfg_is_exactly_the_permissive_dict_with_guards_enforced_elsewhere():
    collector, _ = make_collector()
    cfg = collector._tap_cfg()
    assert set(cfg) == {"screen", "safety"}
    assert cfg["screen"] == collector._cfg["screen"]
    assert cfg["safety"] == {
        "allow_taps": True,
        "dry_run": False,
        "jitter_px": 5,
        "press_ms": [65, 130],
        "max_taps_per_sec": 100.0,
    }
    cfg["safety"]["jitter_px"] = 0  # callers mutate a copy: the next dict is rebuilt
    assert collector._tap_cfg()["safety"]["jitter_px"] == 5


# --- (e) BattleMenuRoutine._safe_tap ----------------------------------------------------------------------------

def _routine(taps: list[dict[str, Any]], tmp_path) -> battle_menu.BattleMenuRoutine:
    from towerpilot import loadouts

    def tap(pt, frame, *, reason, input_display, jitter_px=None, drift_px=None):
        taps.append({"pt": pt, "reason": reason, "jitter_px": jitter_px, "drift_px": drift_px})
        return {"dispatched": True}

    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (battle_frame(), None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "battle_history.json"),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        step_delay_sec=0.0,
    )
    routine.active = True
    routine.task = "history"
    return routine


def _center(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return rect[0] + rect[2] // 2, rect[1] + rect[3] // 2


@pytest.mark.parametrize("rect_name", ["REF_FORBIDDEN_EXIT", "REF_FORBIDDEN_STORE"])
def test_safe_tap_aborts_inside_forbidden_rects_and_never_taps(tmp_path, rect_name):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    pt = _center(getattr(battle_menu, rect_name))
    assert routine._safe_tap(pt, battle_frame(), reason="battle_menu:probe", input_display=None) is None
    assert taps == []
    assert routine.active is False and routine.phase == "aborted"
    assert "forbidden zone" in (routine.error or "")


def test_safe_tap_obscured_hud_in_a_forbidden_rect_returns_to_game_instead_of_tapping_there(tmp_path):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    pt = _center(battle_menu.REF_FORBIDDEN_EXIT)
    assert routine._safe_tap(pt, blank_frame(), reason="battle_menu:probe", input_display=None) is None
    assert taps == []
    assert routine.phase == "return_to_game"  # bounded verified return, then the abort is finalised


def test_safe_tap_store_rect_is_exempt_only_for_the_close_toggle(tmp_path):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    pt = _center(battle_menu.REF_FORBIDDEN_STORE)
    assert routine._safe_tap(pt, battle_frame(), reason="battle_menu:close", input_display=None, allow_close_toggle=True)
    assert [t["pt"] for t in taps] == [pt]
    # the exit rect has no such exemption
    taps.clear()
    exit_pt = _center(battle_menu.REF_FORBIDDEN_EXIT)
    assert routine._safe_tap(exit_pt, battle_frame(), reason="battle_menu:close", input_display=None, allow_close_toggle=True) is None
    assert taps == []


@pytest.mark.parametrize("rect_name", ["REF_FORBIDDEN_GUILD_LEAVE", "REF_FORBIDDEN_GUILD_STORE"])
def test_safe_tap_guild_rects_only_fenced_with_the_guild_guard(tmp_path, rect_name):
    pt = _center(getattr(battle_menu, rect_name))
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    assert routine._safe_tap(pt, battle_frame(), reason="battle_menu:probe", input_display=None, guild_guard=True) is None
    assert taps == [] and routine.phase == "aborted"

    # without the guard these points are not fenced by the routine (pins the real, guard-dependent behaviour)
    routine = _routine(taps, tmp_path)
    assert routine._safe_tap(pt, battle_frame(), reason="battle_menu:probe", input_display=None) is not None
    assert [t["pt"] for t in taps] == [pt]


def test_safe_tap_battle_entry_taps_a_clear_point_untouched(tmp_path):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="battle_menu:open", input_display=None) is not None
    assert taps == [{"pt": SAFE_PT, "reason": "battle_menu:open", "jitter_px": None, "drift_px": None}]


def test_safe_tap_home_entry_without_a_validated_target_is_refused(tmp_path):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    routine.task, routine.entry = "event", "home"
    assert routine._home_tap_refusal(SAFE_PT, battle_frame(), None) == "no validated target"
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="battle_menu:open_event", input_display=None) is None
    assert taps == []
    assert routine.phase == "return_to_game"  # an ordinary refused Home tap returns to game, then aborts

    # return / home-open taps abort in place (nothing to leave, or leaving is the refused tap)
    routine = _routine(taps, tmp_path)
    routine.task, routine.entry = "event", "home"
    assert routine._safe_tap(SAFE_PT, battle_frame(), reason="battle_menu:return_event", input_display=None) is None
    assert taps == [] and routine.phase == "aborted"


def test_safe_tap_home_entry_refuses_a_point_inside_the_inset_margin(tmp_path):
    taps: list[dict[str, Any]] = []
    routine = _routine(taps, tmp_path)
    routine.task, routine.entry = "event", "home"
    target = screens.Target("rail_event", (48, 344, 149, 149), "Ends in 1d", ("home",))
    edge_pt = (target.rect[0] + 1, target.rect[1] + 1)
    assert routine._home_tap_refusal(edge_pt, battle_frame(), target) == "tap point inside the inset margin"
    assert routine._safe_tap(edge_pt, battle_frame(), reason="battle_menu:open_event", input_display=None, target=target) is None
    assert taps == []


# --- (f) adb.foreground_blocker -----------------------------------------------------------------------------------

def test_foreground_blocker_is_none_only_when_the_game_is_first_non_decor_window():
    game = f"{adb.GAME_PKG}/com.unity3d.player.UnityPlayerActivity"
    assert adb.foreground_blocker([game]) is None
    assert adb.foreground_blocker(["StatusBar", "ScreenDecorOverlay", "DockedStackDivider", game]) is None
    assert adb.foreground_blocker(["StatusBar", game, "com.mumu.store/Ad"]) is None  # windows behind the game do not matter
    assert adb.foreground_blocker(["com.mumu.store/Ad", game]) == "covered_by:com.mumu.store"
    assert adb.foreground_blocker(["StatusBar", "com.android.systemui/Shade", game]) == "covered_by:com.android.systemui"
    assert adb.foreground_blocker(["StatusBar", "ScreenDecorOverlay"]) == "game_not_on_screen"
    assert adb.foreground_blocker(["com.other/Main"]) == "game_not_on_screen"
    assert adb.foreground_blocker([]) == "no_windows"
    # a different package that merely shares a prefix is still a blocker only if it is not the game package
    assert adb.foreground_blocker([f"{adb.GAME_PKG}.other/Main"]) is None  # startswith match: pins today's prefix test
