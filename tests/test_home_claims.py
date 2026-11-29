"""Event Missions and Guild Rewards opened from the Home rail (off-battle), not only the battle side menu.

Same goal, different entry: on a confirmed Home the routine taps the rail's Event / Guild "Ends in" label
(re-read on a fresh frame, chosen by rail order below the Tournament label), verifies the opened screen's
header, reuses the battle side-menu claim logic unchanged, then returns via the verified bar to Home.
"""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path

import numpy as np

from towerpilot import adb, battle_menu, detectors, loadouts, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG

from tests.test_battle_menu import _EVENT_TOP_LINES
from tests.test_collector import FakeFrames, _battle_frame

_SHAPE = (2560, 1080, 3)

# Live Home rail OCR (frame coords, y = line top), captured 2026-11-29 on the real game
_RAIL_LINES = [
    (366, 70, "Next in"),
    (398, 66, "2d 13h"),
    (606, 66, "Ends in"),
    (639, 66, "8d 13h"),
    (834, 66, "Ends in"),
    (867, 62, "35d 13h"),
    (1050, 50, "STONES"),
    (1078, 46, "REFRESHED"),
    (1165, 70, "Black"),
    (1195, 66, "Friday"),
]
_AD_GEM_SHIFT = 156


def _rail_with_ad_gem() -> list[tuple[int, int, str]]:
    """The Home Ad Gem CLAIM sits above the trophy and pushes the whole rail down ~156px."""
    return [(265, 80, "CLAIM")] + [(y + _AD_GEM_SHIFT, x, t) for y, x, t in _RAIL_LINES]


def _label_y(lines, nth_ends_in: int) -> int:
    return [y for y, _x, t in lines if t == "Ends in"][nth_ends_in]


# --- Rail target selection (pure) -----------------------------------------


def test_rail_order_picks_event_then_guild_below_the_tournament_label():
    event = screens.home_rail_target(_RAIL_LINES, "event", _SHAPE)
    guild = screens.home_rail_target(_RAIL_LINES, "guild", _SHAPE)
    assert event is not None and guild is not None
    for tgt, y in ((event, 606), (guild, 834)):
        x0, y0, w, h = tgt.rect
        assert y0 <= y <= y0 + h and x0 <= 66 <= x0 + w
        assert tgt.label.upper().startswith("ENDS IN")
        assert screens.validate_target("home", tgt, _SHAPE)
    assert event.name == "rail_event" and guild.name == "rail_guild"


def test_ad_gem_shifted_rail_still_picks_the_right_labels():
    lines = _rail_with_ad_gem()
    event = screens.home_rail_target(lines, "event", _SHAPE)
    guild = screens.home_rail_target(lines, "guild", _SHAPE)
    assert event is not None and guild is not None
    assert event.rect[1] <= _label_y(lines, 0) <= event.rect[1] + event.rect[3]
    assert guild.rect[1] <= _label_y(lines, 1) <= guild.rect[1] + guild.rect[3]
    assert screens.validate_target("home", guild, _SHAPE)


def test_an_open_tournament_reading_ends_in_is_still_skipped_by_rail_order():
    lines = [(366, 70, "Ends in 1d 2h")] + _RAIL_LINES[2:]
    event = screens.home_rail_target(lines, "event", _SHAPE)
    assert event is not None and event.rect[1] <= 606 <= event.rect[1] + event.rect[3]


def test_missing_labels_give_no_target():
    assert screens.home_rail_target(_RAIL_LINES[:4], "guild", _SHAPE) is None
    assert screens.home_rail_target([], "event", _SHAPE) is None
    # Labels outside the left rail never count
    far = [(y, x + 600, t) for y, x, t in _RAIL_LINES]
    assert screens.home_rail_target(far, "event", _SHAPE) is None


def test_rail_targets_are_fenced_to_the_left_rail():
    ok = screens.Target("rail_event", (42, 598, 140, 66), "Ends in", ("event",))
    assert screens.validate_target("home", ok, _SHAPE)
    for rect in ((700, 598, 140, 66), (42, 1600, 140, 66), (42, 100, 140, 66)):
        assert not screens.validate_target("home", screens.Target("rail_event", rect, "Ends in", ("event",)), _SHAPE)
    assert not screens.validate_target("home", screens.Target("rail_guild", (42, 598, 140, 66), "CLAIM", ("guild",)), _SHAPE)


# --- Home-entry routine (BattleMenuRoutine, fakes) -------------------------

_EVENT_PAGE = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1604, 399, "CLAIM 20 a")]
_EVENT_DONE = [
    (y, x, ("a 2015" if t == "a 1995" else t)) for y, x, t in _EVENT_TOP_LINES
] + [(1500, 987, "3/3"), (2243, 268, "New missions in 15h")]

_GUILD_PAGE = [
    (114, 33, "GUILD"),
    (290, 57, "Members"),
    (755, 113, "100"),
    (755, 306, "250"),
    (755, 625, "500"),
    (755, 947, "750"),
    (834, 727, "Total Contribution: 180"),
]
_GUILD_DONE = [line for line in _GUILD_PAGE if line[2] != "100"]


def _home_routine(tmp_path: Path, monkeypatch, *, rail_lines=None, opens: dict[str, str] | None = None):
    """A routine whose fake game is Home until a rail tap opens a screen, and Home again after a return tap.

    `opens` maps the task's rail entry to the screen the tap really opens (to fake a wrong pick).
    """
    rail = list(_RAIL_LINES if rail_lines is None else rail_lines)
    rx, ry, rw, _rh = detectors.scale_rect(screens.REF_HOME_LEFT_RAIL, _SHAPE)
    frame = np.zeros(_SHAPE, dtype=np.uint8)
    state = {"screen": "home", "event_page": 0, "guild_page": 0}
    taps: list[tuple[tuple[int, int], str]] = []
    opens = opens or {}

    def fake_lines(imgs):
        w = imgs[0].shape[1]
        scr = state["screen"]
        if w == rw:  # left rail crop
            return [[(y - ry, x - rx, t) for y, x, t in rail]] if scr == "home" else [[]]
        if w == 740:  # return bar crop
            return [[(10, 10, "Tap To Return To Game")]] if scr != "home" else [[]]
        if w == 820:  # header crop
            hdr = {"home": "BATTLE", "event": "EVENT - HOWLING WOLF", "guild": "GUILD"}[scr]
            return [[(30, 33, hdr)]]
        if scr == "event":
            return [[_EVENT_PAGE, _EVENT_DONE][min(state["event_page"], 1)]]
        if scr == "guild":
            return [[_GUILD_PAGE, _GUILD_DONE][min(state["guild_page"], 1)]]
        return [[]]

    def tap(pt, f, **kw):
        reason = kw.get("reason", "")
        taps.append((pt, reason))
        if reason.startswith("battle_menu:home_open_"):
            entry = "event" if reason.endswith("event_missions") else "guild"
            state["screen"] = opens.get(entry, entry)
        elif reason == "battle_menu:claim_event_mission":
            state["event_page"] += 1
        elif reason.startswith("battle_menu:claim_guild_"):
            state["guild_page"] += 1
        elif reason.startswith("battle_menu:return_"):
            state["screen"] = "home"
        return {"x": pt[0], "y": pt[1]}

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen("home" if state["screen"] == "home" else "unknown"))
    logs: list[dict] = []
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=lambda *a, **kw: {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    return ctrl, state, taps, logs, frame


def _run(ctrl, frame, steps: int = 40) -> None:
    now = 100.0
    for _ in range(steps):
        now += 2.0
        if not ctrl.step(frame, now):
            break


def test_home_event_opens_via_rail_label_claims_and_returns_home(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result["task"] == "event_missions"
    assert ctrl.last_result["claimed"] == 1
    reasons = [r for _pt, r in taps]
    assert reasons[0] == "battle_menu:home_open_event_missions"
    assert reasons.count("battle_menu:claim_event_mission") == 1
    assert reasons[-1] == "battle_menu:return_event_missions"
    (ox, oy), _r = taps[0]
    assert 606 - 8 + 16 <= oy <= 606 + 58 - 16 and ox <= 200, "16px inset inside the Event 'Ends in' label"
    assert state["screen"] == "home"
    started = [e for e in logs if e.get("event") == "battle_menu_started"]
    assert started and started[0]["entry"] == "home"
    assert any(e.get("event") == "event_mission_claimed" for e in logs)


def test_home_guild_opens_via_rail_label_claims_chest_and_returns_home(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, rail_lines=_rail_with_ad_gem())
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result["claimed"] == 1
    (ox, oy), reason = taps[0]
    assert reason == "battle_menu:home_open_guild_rewards"
    gy = 834 + _AD_GEM_SHIFT
    assert gy - 8 + 16 <= oy <= gy + 58 - 16, "the Ad Gem-shifted Guild label, not the Event one"
    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_guild_100" in reasons
    assert reasons[-1] == "battle_menu:return_guild_rewards"
    assert state["screen"] == "home"
    assert any(e.get("event") == "guild_reward_claimed" for e in logs)


def test_wrong_header_after_the_rail_tap_returns_and_aborts_with_no_claim(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, opens={"event": "guild"})
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False
    assert ctrl.phase == "aborted"
    assert "EVENT" in (ctrl.error or "")
    reasons = [r for _pt, r in taps]
    assert not any("claim" in r for r in reasons)
    assert reasons == ["battle_menu:home_open_event_missions", "battle_menu:return_event_missions"]
    assert state["screen"] == "home"


def test_a_rail_tap_that_opens_nothing_is_not_repeated(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, opens={"guild": "home"})
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == ["battle_menu:home_open_guild_rewards"]
    assert ctrl.active is False and ctrl.phase == "aborted"
    assert state["screen"] == "home"


def test_no_tap_unless_home_is_confirmed(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch)
    state["screen"] = "game_stats"
    ctrl.start("event_missions", battle_live=False, trigger="auto", entry="home")
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_no_tap_when_the_rail_label_is_missing(tmp_path, monkeypatch):
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, rail_lines=_RAIL_LINES[:4])
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_home_entry_is_only_for_event_and_guild():
    import pytest

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (np.zeros(_SHAPE, dtype=np.uint8), None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda *a, **k: None,
        swipe=lambda *a, **k: None,
        log=lambda *a, **k: None,
        account_store=loadouts.AccountStore(Path("__unused_a.json")),
        history_store=battle_menu.BattleHistoryStore(Path("__unused_h.json")),
    )
    for task in ("daily_quests", "history", "cards", "modules"):
        with pytest.raises(ValueError):
            ctrl.start(task, battle_live=False, entry="home")
    with pytest.raises(RuntimeError):
        ctrl.start("event_missions", battle_live=False)  # the battle entry still needs a live battle
    assert set(battle_menu.HOME_ENTRY_TASKS) == {"event_missions", "guild_rewards"}


# --- Auto routines on an idle Home (collector) -----------------------------


def _home_collector(monkeypatch, tmp_path, *, screen_name="home"):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False
    cfg["routines"]["auto_claim_event"] = True
    cfg["routines"]["auto_claim_guild"] = True
    state = {"screen": screen_name}
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: None)
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen(state["screen"]))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda *a, **kw: b"")
    collector = GemCollector(
        FakeFrames(np.zeros(_SHAPE, dtype=np.uint8)), cfg, max_taps_per_sec=100.0, event_log_path=tmp_path / "e.jsonl"
    )
    collector.running = True
    for task in collector._auto_routine_next_at:
        collector._auto_routine_next_at[task] = 0.0
    return collector, state


def test_auto_event_fires_on_an_idle_confirmed_home(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))

    collector.step_once()

    assert len(started) == 1
    task, kw = started[0]
    assert task == "guild_rewards"  # schedule order: guild before event, one start per tick
    assert kw["entry"] == "home" and kw["trigger"] == "auto" and kw["battle_live"] is False
    assert collector._auto_routine_next_at[task] >= time.monotonic() + 59 * 60, "same interval as in battle"
    assert collector.battle_menu_status()["next_auto_sec"]["event_missions"] == 0.0


def test_auto_does_not_fire_while_a_scan_is_queued(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path, screen_name="home")
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen("home", {"has_resume": True}))
    collector._scanner.request_scan(scope="cards", battle_live=True, queue_if_battle=True)  # waits: paused run
    assert collector._scanner.queued

    collector.step_once()

    assert started == []


def test_auto_does_not_fire_on_game_stats_or_unknown(monkeypatch, tmp_path):
    for name in ("game_stats", "unknown", "cards", "modules"):
        collector, _state = _home_collector(monkeypatch, tmp_path, screen_name=name)
        started: list = []
        monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
        collector.step_once()
        assert started == [], name
        assert collector._auto_routine_next_at["event_missions"] == 0.0, "an off-Home tick keeps the routine due"


def test_auto_waits_while_the_home_ad_gem_is_mid_tap(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    collector._home_ad_verify_at = 10**9

    collector.step_once()

    assert started == []


def test_daily_and_history_never_fire_from_home(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._cfg["routines"].update(auto_claim_event=False, auto_claim_guild=False, auto_claim_daily=True, auto_sync_history=True)
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))

    collector.step_once()

    assert started == []


def test_battle_auto_routines_still_use_the_side_menu(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._frames.frame = _battle_frame()
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))
    collector.battle_live = True

    collector._step_auto_routines(1000.0)

    assert len(started) == 1
    task, kw = started[0]
    assert kw.get("battle_live") is True and kw.get("entry", "battle") == "battle"
