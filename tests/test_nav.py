"""Offline unit tests for MenuNavigator, GemCollector profile/telemetry wiring, and /api/profiles + /api/metrics."""
from __future__ import annotations

import copy
import json
import os
import re
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from app import create_app
from towerpilot import adb, detectors, nav, reference_frames, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.input import TapRefused
from towerpilot.profiles import ProfileStore
from towerpilot.telemetry import Telemetry

_SHAPE = (2560, 1080, 3)


def _blank_frame() -> np.ndarray:
    return np.zeros(_SHAPE, dtype=np.uint8)


class SpyFrames:
    def __init__(self, frame: np.ndarray | None = None) -> None:
        self.frame = frame if frame is not None else _blank_frame()
        self.last_frame = self.frame
        self.active_backend = "mumu"
        self.last_error = None
        self.last_frame_size = (self.frame.shape[1], self.frame.shape[0])
        self.input_display = None
        self.adb_grabs = 0

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), "mumu"

    def grab_adb(self):
        self.adb_grabs += 1
        return self.frame.copy()

    def close(self) -> None:
        pass


def _make_game_stats_screen(tier: int = 9) -> screens.Screen:
    return screens.Screen(
        "game_stats",
        {"has_retry": True, "tier": tier},
        {
            "home": screens.Target("home", screens.REF_STATS_DEFAULT_HOME, "HOME", ("home",)),
            "retry": screens.Target("retry", screens.REF_STATS_DEFAULT_RETRY, "RETRY", ("battle",)),
        },
    )


def _make_home_screen(
    tier: int = 9,
    *,
    highest_wave: int = 9020,
    tournament_open: bool = False,
    has_resume: bool = False,
) -> screens.Screen:
    btn_key = "resume" if has_resume else "battle"
    btn_label = "RESUME" if has_resume else "BATTLE"
    targets: dict[str, screens.Target] = {
        btn_key: screens.Target(btn_key, detectors.REF_HOME_BATTLE_BTN, btn_label, ("battle",)),
        "tier_prev": screens.Target("tier_prev", screens.REF_HOME_TIER_PREV, "<", ("home",)),
        "tier_next": screens.Target("tier_next", screens.REF_HOME_TIER_NEXT, ">", ("home",)),
        "nav_cards": screens.Target("nav_cards", screens.REF_NAV_CARDS, "CARDS", ("cards",)),
        "nav_modules": screens.Target("nav_modules", screens.REF_NAV_MODULES, "MODULES", ("modules",)),
    }
    if tournament_open:
        targets["tournament"] = screens.Target(
            "tournament", screens.REF_HOME_DEFAULT_TROPHY, "TOURNAMENT", ("tournament_board",)
        )
    return screens.Screen(
        "home",
        {
            "tier": tier,
            "highest_wave": highest_wave,
            "has_resume": has_resume,
            "tournament_open": tournament_open,
            "tournament_timer": "Ends in 12h" if tournament_open else "Next in 1d",
        },
        targets,
    )


def _make_tournament_board() -> screens.Screen:
    return screens.Screen("tournament_board", {"tournament_id": "BOARDTOURNAMENT1"}, {
        "return": screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",)),
        "battle": screens.Target("battle", screens.REF_TOURNEY_BOARD_BATTLE, "BATTLE", ("battle",)),
    })


def _make_cards_screen(active_preset: str = "Preset 1") -> screens.Screen:
    targets: dict[str, screens.Target] = {
        f"preset_{idx}": screens.Target(f"preset_{idx}", rect, f"Preset {idx}", ("cards",))
        for idx, rect in enumerate(screens.REF_CARDS_DEFAULT_PILLS, start=1)
    }
    targets["nav_home"] = screens.Target("nav_home", screens.REF_NAV_HOME, "HOME", ("home",))
    targets["nav_modules"] = screens.Target("nav_modules", screens.REF_NAV_MODULES, "MODULES", ("modules",))
    return screens.Screen(
        "cards",
        {"active_preset": active_preset, "presets": [f"Preset {i}" for i in range(1, 6)]},
        targets,
    )


def _make_modules_screen(active_preset: str = "Preset 1") -> screens.Screen:
    targets: dict[str, screens.Target] = {
        f"preset_{idx}": screens.Target(f"preset_{idx}", rect, f"Preset {idx}", ("modules",))
        for idx, rect in enumerate(screens.REF_MODULES_DEFAULT_PILLS, start=1)
    }
    targets["nav_home"] = screens.Target("nav_home", screens.REF_NAV_HOME, "HOME", ("home",))
    targets["nav_cards"] = screens.Target("nav_cards", screens.REF_NAV_CARDS, "CARDS", ("cards",))
    return screens.Screen(
        "modules",
        {"active_preset": active_preset, "presets": ["Preset 1", "Preset 2"]},
        targets,
    )


def _point_in_rect(x: int, y: int, rect: tuple[int, int, int, int]) -> bool:
    rx, ry, rw, rh = rect
    return rx <= x <= rx + rw and ry <= y <= ry + rh


class SpyTapper:
    """Records every tap call and drives simulated screen transitions."""

    def __init__(self, on_tap=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._on_tap = on_tap

    def tap(self, serial, x, y, *, cfg, input_display=None, reason="", frame_size=None, stop_event=None):
        rec = {"serial": serial, "x": int(x), "y": int(y), "reason": reason, "input_display": input_display}
        self.calls.append(rec)
        if self._on_tap is not None:
            self._on_tap(rec)
        return rec


def _tick_now(collector: GemCollector) -> None:
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()


def test_end_to_end_multistep_navigation_cards_modules_tier_battle(tmp_path: Path, monkeypatch):
    """game_stats -> home -> cards (Preset 3) -> modules (Preset 2) -> home (T9 -> T11) -> battle."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": True, "auto_resume": True}

    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert(
        {
            "id": "farm-t11",
            "name": "T11 Farm",
            "kind": "farm",
            "enabled": True,
            "priority": 25,
            "tier": {"mode": "fixed", "value": 11},
            "presets": {"cards": "Preset 3", "modules": "Preset 2"},
            "max_runs": 0,
        }
    )

    log_path = tmp_path / "events.jsonl"
    telemetry = Telemetry(event_log_path=log_path)
    frames = SpyFrames()

    sim = {"screen": "game_stats", "cards_preset": "Preset 1", "modules_preset": "Preset 1", "tier": 9}

    def fake_identify(_frame: np.ndarray) -> screens.Screen:
        if sim["screen"] == "game_stats":
            return _make_game_stats_screen(tier=sim["tier"])
        if sim["screen"] == "home":
            return _make_home_screen(tier=sim["tier"], highest_wave=9020)
        if sim["screen"] == "cards":
            return _make_cards_screen(active_preset=sim["cards_preset"])
        if sim["screen"] == "modules":
            return _make_modules_screen(active_preset=sim["modules_preset"])
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    fg_checks = 0

    def fake_visible_windows(*_a, **_kw):
        nonlocal fg_checks
        fg_checks += 1
        return [f"{adb.GAME_PKG}/Activity"]

    val_calls: list[tuple[str, str]] = []
    orig_validate = screens.validate_target

    def spy_validate(screen_name: str, target: screens.Target, frame_shape=_SHAPE) -> bool:
        val_calls.append((screen_name, target.name))
        return orig_validate(screen_name, target, frame_shape)

    def on_tap(rec: dict[str, Any]) -> None:
        x, y = rec["x"], rec["y"]
        cur = sim["screen"]
        if cur == "game_stats" and _point_in_rect(x, y, screens.REF_STATS_DEFAULT_HOME):
            sim["screen"] = "home"
        elif cur == "home" and _point_in_rect(x, y, screens.REF_NAV_CARDS):
            sim["screen"] = "cards"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_CARDS_DEFAULT_PILLS[2]):
            sim["cards_preset"] = "Preset 3"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_NAV_MODULES):
            sim["screen"] = "modules"
        elif cur == "modules" and _point_in_rect(x, y, screens.REF_MODULES_DEFAULT_PILLS[1]):
            sim["modules_preset"] = "Preset 2"
        elif cur == "modules" and _point_in_rect(x, y, screens.REF_NAV_HOME):
            sim["screen"] = "home"
        elif cur == "home" and _point_in_rect(x, y, screens.REF_HOME_TIER_NEXT):
            sim["tier"] += 1
        elif cur == "home" and _point_in_rect(x, y, detectors.REF_HOME_BATTLE_BTN):
            sim["screen"] = "battle"
        else:
            raise AssertionError(f"Unexpected tap at ({x},{y}) on {cur} ({rec['reason']})")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(screens, "validate_target", spy_validate)
    monkeypatch.setattr(adb, "visible_windows", fake_visible_windows)
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter", "10T + 5T = 15T"),
    )

    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        frames,
        cfg,
        tapper=tapper,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        profile_store=store,
        telemetry=telemetry,
    )

    # 9 steps:
    # 1: game_stats -> home
    # 2: home -> cards
    # 3: cards -> Preset 3
    # 4: cards -> modules
    # 5: modules -> Preset 2
    # 6: modules -> home
    # 7: home -> tier_next (9 -> 10)
    # 8: home -> tier_next (10 -> 11)
    # 9: home -> battle
    for _ in range(9):
        _tick_now(collector)

    assert sim == {"screen": "battle", "cards_preset": "Preset 3", "modules_preset": "Preset 2", "tier": 11}
    assert len(tapper.calls) == 9
    # Every single tap went through fresh ADB grab + foreground check + validate_target!
    assert frames.adb_grabs == 9
    assert fg_checks == 9
    assert len(val_calls) >= 9
    assert collector.runs_restarted == 1
    assert collector.navigator.verified_cards_preset == "Preset 3"
    assert collector.navigator.verified_modules_preset == "Preset 2"
    assert collector.navigator.step_failures == 0
    assert collector.navigator.hold_reason is None

    # Structured nav_step events recorded in JSONL
    rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    nav_steps = [r for r in rows if r["event"] == "nav_step"]
    assert [r["target"] for r in nav_steps] == [
        "home",
        "nav_cards",
        "preset_3",
        "nav_modules",
        "preset_2",
        "nav_home",
        "tier_next",
        "tier_next",
        "battle",
    ]
    assert store.get("farm-t11")["runtime"]["baseline_highest_wave"] == 9020


def test_tier_push_highest_unlocked_ceiling_detection_and_battle(tmp_path: Path, monkeypatch):
    """Steps tier_next until 2 non-advancing taps confirm ceiling, records baseline_highest_wave, taps battle."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}

    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    push = store.get("tier-push")
    push["enabled"] = True
    store.upsert(push)

    frames = SpyFrames()
    sim = {"tier": 14, "max_unlocked": 15, "highest_waves": {14: 320, 15: 75}, "screen": "home"}

    def fake_identify(_frame: np.ndarray) -> screens.Screen:
        if sim["screen"] == "home":
            return _make_home_screen(tier=sim["tier"], highest_wave=sim["highest_waves"][sim["tier"]])
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def on_tap(rec: dict[str, Any]) -> None:
        if _point_in_rect(rec["x"], rec["y"], screens.REF_HOME_TIER_NEXT):
            sim["tier"] = min(sim["max_unlocked"], sim["tier"] + 1)
        elif _point_in_rect(rec["x"], rec["y"], detectors.REF_HOME_BATTLE_BTN):
            sim["screen"] = "battle"
        else:
            raise AssertionError(f"Unexpected tap: {rec}")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])

    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        frames,
        cfg,
        tapper=tapper,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )

    # Tick 1: T14 -> taps tier_next (becomes T15)
    _tick_now(collector)
    assert sim["tier"] == 15
    assert collector.navigator.ceiling_tier_reached is False

    # Tick 2: T15 -> taps tier_next (stays T15, stall_count will become 1 on next tick)
    _tick_now(collector)
    assert sim["tier"] == 15
    assert collector.navigator.ceiling_tier_reached is False

    # Tick 3: sees stall_count=1 -> taps tier_next again (stays T15, stall_count will become 2)
    _tick_now(collector)
    assert collector.navigator.tier_stall_count == 1
    assert collector.navigator.ceiling_tier_reached is False

    # Tick 4: sees stall_count=2 -> ceiling_tier_reached=True -> immediately taps battle!
    _tick_now(collector)
    assert collector.navigator.ceiling_tier_reached is True
    assert sim["screen"] == "battle"
    assert collector.runs_restarted == 1
    assert store.get("tier-push")["runtime"]["baseline_highest_wave"] == 75
    assert len(tapper.calls) == 4


def test_tournament_switches_presets_then_enters_via_the_trophy_and_ticket(tmp_path: Path, monkeypatch):
    """A scheduled Tournament profile equips presets, then starts only after a verified ticket tap."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}

    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    tourney = store.get("tournament")
    tourney["enabled"] = True
    tourney["presets"] = {"cards": "Preset 4", "modules": "Preset 2"}
    store.upsert(tourney)

    frames = SpyFrames()
    sim = {"screen": "home", "cards_preset": "Preset 1", "modules_preset": "Preset 1"}

    def fake_identify(_frame: np.ndarray) -> screens.Screen:
        if sim["screen"] == "home":
            return _make_home_screen(tier=9, tournament_open=True)
        if sim["screen"] == "cards":
            return _make_cards_screen(active_preset=sim["cards_preset"])
        if sim["screen"] == "modules":
            return _make_modules_screen(active_preset=sim["modules_preset"])
        if sim["screen"] == "tournament_board":
            return _make_tournament_board()
        if sim["screen"] == "battle":
            return screens.Screen("battle")
        return screens.Screen("unknown", {}, {})

    def on_tap(rec: dict[str, Any]) -> None:
        x, y = rec["x"], rec["y"]
        cur = sim["screen"]
        if cur == "home" and _point_in_rect(x, y, screens.REF_NAV_CARDS):
            sim["screen"] = "cards"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_CARDS_DEFAULT_PILLS[3]):
            sim["cards_preset"] = "Preset 4"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_NAV_MODULES):
            sim["screen"] = "modules"
        elif cur == "modules" and _point_in_rect(x, y, screens.REF_MODULES_DEFAULT_PILLS[1]):
            sim["modules_preset"] = "Preset 2"
        elif cur == "modules" and _point_in_rect(x, y, screens.REF_NAV_HOME):
            sim["screen"] = "home"
        elif cur == "home" and _point_in_rect(x, y, screens.REF_HOME_DEFAULT_TROPHY):
            sim["screen"] = "tournament_board"
        elif cur == "tournament_board" and _point_in_rect(x, y, _make_tournament_board().targets["battle"].rect):
            assert store.snapshot()["active_id"] == "tournament"
            sim["screen"] = "battle"
        else:
            raise AssertionError(f"Unexpected tap {rec} on {cur}")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])

    toasts: list[tuple[str, str]] = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        frames,
        cfg,
        tapper=tapper,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)),
        profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )

    # 1: home -> cards, 2: cards -> Preset 4, 3: cards -> modules, 4: modules -> Preset 2, 5: modules -> home
    for _ in range(5):
        _tick_now(collector)
    assert sim == {"screen": "home", "cards_preset": "Preset 4", "modules_preset": "Preset 2"}
    assert len(tapper.calls) == 5

    # Home -> trophy -> verified board -> ticket -> verified battle.
    _tick_now(collector)
    _tick_now(collector)
    assert collector.runs_restarted == 0
    _tick_now(collector)
    assert len(tapper.calls) == 7 and sim["screen"] == "battle"
    assert collector.runs_restarted == 1
    assert collector.flow_hold_reason is None and not toasts


def _assert_entered_then_left(tapper) -> None:
    """nav opened the board, sent no BATTLE and left it by Return; afterwards no tournament tap (farming may go on)."""
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons[:2] == ["run_flow:tournament_open", "run_flow:tournament_board_return"], reasons
    assert not [r for r in reasons[2:] if r.startswith("run_flow:tournament")], reasons


@pytest.fixture
def tournament_entry(tmp_path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.set_auto_tournament(True)
    store.release_tournament_entry()  # the switch's hold on an already-open tournament, released by a closed Home
    store.activate("tournament")
    frames = SpyFrames()
    frames.frame[0, 0, 0] = 1
    board = _make_tournament_board()
    offer = screens.Screen("unknown", {"tournament_offer": True})
    sim = {"screen": "home", "fresh_board": board, "after_ticket": offer}
    captures = []

    def identify(frame):
        if sim["screen"] == "home":
            return _make_home_screen(tournament_open=True)
        if sim["screen"] == "tournament_board":
            return sim["fresh_board"] if frame[0, 0, 0] == 1 else board
        return sim["after_ticket"]

    def on_tap(rec):
        if _point_in_rect(rec["x"], rec["y"], screens.REF_HOME_DEFAULT_TROPHY):
            sim["screen"] = "tournament_board"
        elif _point_in_rect(rec["x"], rec["y"], board.targets["battle"].rect):
            sim["screen"] = "result"
            frames.frame[100:150, 100:150] = 255
        elif sim["screen"] == "tournament_board" and _point_in_rect(rec["x"], rec["y"], screens.REF_BATTLE_RETURN_BAR):
            sim["screen"] = "home"

    def capture(frame, kind, **_kwargs):
        path = tmp_path / f"{kind}.png"
        captures.append(frame.copy())
        path.write_bytes(frame.tobytes())
        return path

    monkeypatch.setattr(screens, "identify", identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr("towerpilot.reference_frames.save_reference_frame", capture)
    toasts = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        frames, cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, _t: toasts.append(m), profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )
    collector.running = True
    return collector, tapper, store, sim, frames, captures, toasts


@pytest.mark.parametrize("offer", [False, True])
def test_tournament_ticket_popup_holds_captures_and_notifies_once(tournament_entry, tmp_path, offer):
    collector, tapper, _store, sim, frames, captures, toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("unknown", {"tournament_offer": True} if offer else {})
    for _ in range(5):
        _tick_now(collector)
    assert len(tapper.calls) == 2
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert collector.runs_restarted == 0
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert (tmp_path / "tournament.png").read_bytes() == frames.frame.tobytes()
    assert len(toasts) == 1 and "saved a reference frame" in toasts[0]
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(e["event"] == "tournament_ticket_hold" for e in events) == 1
    # The user dismisses the popup back to the board, then Home. No second ticket on this open tournament.
    for screen in ("tournament_board", "home", "tournament_board"):
        sim["screen"] = screen
        _tick_now(collector)
    assert len(tapper.calls) == 2 and len(toasts) == 1


def test_a_verified_entry_keeps_the_one_ticket_limit_and_farming_resumes(tournament_entry):
    """A Tournament profile always wants entry: after the run, the same open tournament is not entered again, and the
    next profile runs instead of Home waiting until the tournament closes."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(4):
        _tick_now(collector)
    assert collector.runs_restarted == 1 and len(tapper.calls) == 2
    assert store.snapshot()["tournament_entry"] is not None  # saved before the tap: a restart keeps the limit
    for _ in range(3):
        sim["screen"] = "home"
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls[2:]]
    assert reasons and all(r == "run_flow:home_battle" for r in reasons)


def test_a_closed_tournament_lifts_the_limit_even_when_run_flow_starts_nothing(tournament_entry, monkeypatch):
    """The closure check runs on the tick's Home read, before any profile or run choice (Sol S1, round 3)."""
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(4):
        _tick_now(collector)
    assert collector._nav._tourney_ticket_tried
    collector._cfg["run_flow"]["auto_battle"] = False  # nothing would be started from Home
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    sim["screen"] = "home"
    monkeypatch.setattr(screens, "identify", lambda frame: closed)
    _tick_now(collector)
    assert not collector._nav._tourney_ticket_tried
    assert _store.snapshot()["tournament_entry"] is None  # saved at once (Sol S4): a restart keeps the release
    assert len(tapper.calls) == 2


def test_auto_tournament_enters_an_open_tournament_after_a_farming_run(tournament_entry):
    """The Auto Tournament switch: Farming is active, the tournament is open at Home, so the trophy is tapped."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    store.set_auto_tournament(True)  # already on in the fixture: no new hold
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]


def test_an_entry_saved_before_a_restart_still_blocks_that_tournament(tournament_entry):
    """The tray restarted after entering: the same open tournament is not entered again, the next profile runs."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    store.set_auto_tournament(True)
    assert store.reserve_tournament_entry(None, None) is True
    for _ in range(3):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons and all(r == "run_flow:home_battle" for r in reasons)


def test_a_closed_tournament_lifts_the_limit_with_run_flow_off(tournament_entry, monkeypatch):
    """Run Flow switched off in the closed window still sees the closure (Sol S1, round 4)."""
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(4):
        _tick_now(collector)
    assert collector._nav._tourney_ticket_tried
    for key in collector._cfg["run_flow"]:
        collector._cfg["run_flow"][key] = False
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    sim["screen"] = "home"
    monkeypatch.setattr(screens, "identify", lambda frame: closed)
    _tick_now(collector)
    assert not collector._nav._tourney_ticket_tried
    assert len(tapper.calls) == 2


@pytest.mark.parametrize("read", ["trophy_result", "battle_tap_frame"])
def test_a_blocked_entry_holds_in_its_own_tick_and_nothing_else_acts(tournament_entry, monkeypatch, read):
    """The hold saves and notifies in the tick that refused the entry; Home harvest never runs in the gap, and a
    later battle is not credited as a tournament entry when no ticket was sent (Sol S6, round 4)."""
    collector, tapper, _store, sim, _frames, captures, toasts = tournament_entry
    harvest = []
    monkeypatch.setattr(collector, "_step_home_ad_gem", lambda *a, **kw: harvest.append(a))
    _tick_now(collector)  # the trophy
    harvest.clear()
    board, home = _make_tournament_board(), _make_home_screen(tournament_open=True)
    reads = {"n": 0}
    real = screens.identify

    def bounce_home(frame):
        if sim["screen"] == "tournament_board" and frame[0, 0, 0] == 1:
            reads["n"] += 1
            return board if (read == "battle_tap_frame" and reads["n"] == 1) else home
        return real(frame)

    monkeypatch.setattr(screens, "identify", bounce_home)
    _tick_now(collector)  # the read that refuses the entry
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and len(toasts) == 1 and harvest == []
    for _ in range(2):
        _tick_now(collector)
    assert harvest == [] and len(tapper.calls) == 1
    sim["screen"], sim["after_ticket"] = "result", screens.Screen("battle")
    _tick_now(collector)
    assert collector.runs_restarted == 0 and not collector._battle_is_tournament
    assert not collector._nav.tournament_ticket_pending


@pytest.mark.parametrize("read", ["trophy_result", "battle_tap_frame"])
def test_an_unreadable_entry_read_holds_and_says_no_frame(tournament_entry, monkeypatch, read):
    """A capture that fails on either verification read holds too, consumes the tick and says no frame was saved
    (Sol S6, round 5)."""
    collector, tapper, _store, sim, frames, captures, toasts = tournament_entry
    harvest = []
    monkeypatch.setattr(collector, "_step_home_ad_gem", lambda *a, **kw: harvest.append(a))
    _tick_now(collector)  # the trophy
    harvest.clear()
    grabs = {"n": 0}
    real_grab = frames.grab_adb

    def fail_grab():
        grabs["n"] += 1
        if read == "trophy_result" or grabs["n"] >= 2:  # the post-trophy read, or BATTLE's tap-frame read
            raise RuntimeError("adb socket closed")
        return real_grab()

    monkeypatch.setattr(frames, "grab_adb", fail_grab)
    _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == ["run_flow:tournament_open"]
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert captures == [] and len(toasts) == 1 and "reference frame unavailable" in toasts[0]
    assert harvest == []


@pytest.mark.parametrize("read", ["trophy_result", "battle_tap_frame"])
def test_an_ocr_error_on_an_entry_read_still_saves_its_frame(tournament_entry, monkeypatch, read):
    """Capture and foreground passed, only the read failed: that exact frame is saved (Sol S6, round 6)."""
    collector, tapper, _store, sim, frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy
    board = _make_tournament_board()
    reads = {"n": 0}
    real = screens.identify

    def ocr_fails(frame):
        if sim["screen"] == "tournament_board" and frame[0, 0, 0] == 1:
            reads["n"] += 1
            if read == "trophy_result" or reads["n"] >= 2:
                raise TimeoutError("OCR timed out")
            return board
        return real(frame)

    monkeypatch.setattr(screens, "identify", ocr_fails)
    _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == ["run_flow:tournament_open"]
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert len(toasts) == 1 and "saved a reference frame" in toasts[0]


def test_harvest_off_during_an_entry_read_sends_no_popup_notice(tournament_entry, monkeypatch):
    """Stopping while the post-trophy read fails is a stop, not a popup (Sol S7, round 6)."""
    collector, tapper, _store, _sim, frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy

    def stop_then_fail():
        collector._stop_event.set()
        raise RuntimeError("adb socket closed")

    monkeypatch.setattr(frames, "grab_adb", stop_then_fail)
    _tick_now(collector)
    assert collector.flow_hold_reason is None and toasts == [] and captures == []
    assert not collector._nav.tournament_ticket_pending and len(tapper.calls) == 1


def test_a_rejected_battle_read_saves_that_read_not_a_later_one(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, frames, captures, _toasts = tournament_entry
    _tick_now(collector)  # the trophy
    board = _make_tournament_board()
    changed = screens.Screen("unknown", {"tournament_offer": True})
    reads = {"n": 0}
    real = screens.identify

    def verify_then_change(frame):
        if sim["screen"] == "tournament_board" and frame[0, 0, 0] == 1:
            reads["n"] += 1
            return board if reads["n"] == 1 else changed
        return real(frame)

    monkeypatch.setattr(screens, "identify", verify_then_change)
    _tick_now(collector)
    assert reads["n"] == 2  # the board read and BATTLE's tap-frame read; the hold reads nothing again
    assert len(captures) == 1 and len(tapper.calls) == 1


@pytest.mark.parametrize("read", ["trophy_result", "battle_tap_frame"])
def test_home_during_entry_holds_instead_of_tapping_the_trophy_again(tournament_entry, monkeypatch, read):
    """Home on the read after the trophy, or on BATTLE's tap frame, holds and saves that frame (Sol S6, round 3)."""
    collector, tapper, _store, sim, _frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy
    board, home = _make_tournament_board(), _make_home_screen(tournament_open=True)
    reads = {"n": 0}
    real = screens.identify

    def bounce_home(frame):
        if sim["screen"] == "tournament_board" and frame[0, 0, 0] == 1:
            reads["n"] += 1
            return board if (read == "battle_tap_frame" and reads["n"] == 1) else home
        return real(frame)

    monkeypatch.setattr(screens, "identify", bounce_home)
    for _ in range(4):
        _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == ["run_flow:tournament_open"]
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and len(toasts) == 1


def test_releasing_a_held_offer_does_not_notify_or_save_it_again(tournament_entry):
    collector, tapper, _store, _sim, _frames, captures, toasts = tournament_entry
    for _ in range(5):
        _tick_now(collector)
    assert len(captures) == 1 and len(toasts) == 1
    collector.unstick()
    for _ in range(3):  # the same offer dialog, now read by the ordinary board detection (Sol S4)
        _tick_now(collector)
    assert len(captures) == 1 and len(toasts) == 1 and len(tapper.calls) == 2


@pytest.mark.parametrize("tap_frame", ["offer", "unread_button"])
def test_a_board_that_changes_on_the_battle_tap_frame_holds_with_no_tap(tournament_entry, monkeypatch, tap_frame):
    """The board verified, then the BATTLE tap frame shows something else: hold, save, notify; never loop (Sol S6)."""
    collector, tapper, _store, sim, _frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy
    board = _make_tournament_board()
    changed = (screens.Screen("unknown", {"tournament_offer": True}) if tap_frame == "offer"
               else screens.Screen(board.name, {}, {"return": board.targets["return"]}))
    reads = {"n": 0}
    real = screens.identify

    def verify_then_change(frame):
        if sim["screen"] == "tournament_board" and frame[0, 0, 0] == 1:
            reads["n"] += 1
            return board if reads["n"] == 1 else changed
        return real(frame)

    monkeypatch.setattr(screens, "identify", verify_then_change)
    for _ in range(4):
        _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == ["run_flow:tournament_open"]
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and len(toasts) == 1
    sim["screen"] = "home"
    for _ in range(3):
        _tick_now(collector)
    assert len(tapper.calls) == 1  # held: no trophy loop


def test_the_ticket_hold_saves_its_frame_even_right_after_another_capture(tournament_entry):
    collector, tapper, _store, _sim, frames, captures, toasts = tournament_entry
    collector._nav._last_capture_at = float("inf")  # any rate limit would refuse every save
    for _ in range(5):
        _tick_now(collector)
    assert len(tapper.calls) == 2 and collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert "saved a reference frame" in toasts[0]


@pytest.mark.parametrize("release", ["unstick", "harvest_off"])
def test_a_person_can_release_the_ticket_hold(tournament_entry, release, monkeypatch):
    """A dismissed popup holds until the tournament closes; Unstick or Harvesting OFF hands nav back at once."""
    collector, tapper, _store, sim, frames, _captures, _toasts = tournament_entry
    for _ in range(5):
        _tick_now(collector)
    assert collector._nav.tournament_ticket_pending and collector.flow_hold_reason == "tournament_ticket_popup"
    if release == "unstick":
        assert collector.unstick()["outcome"] == "done"
    else:
        collector.stop()
    assert not collector._nav.tournament_ticket_pending and not collector._nav.owns_screen()
    assert collector.flow_hold_reason is None
    assert len(tapper.calls) == 2  # releasing taps nothing
    collector.running = True  # Harvesting back ON (no loop thread here: ticks run by hand, so clear what start() clears)
    collector._stop_event.clear()
    # Home again with the same tournament still open: no second trophy or ticket tap (Sol S1); the next profile may run
    for screen in ("home", "home", "tournament_board", "home"):
        sim["screen"] = screen
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls if "tournament" in c["reason"]] == [
        "run_flow:tournament_open", "run_flow:tournament_battle"]
    # Only a fresh ADB Home showing the tournament closed lifts the limit; the stream preview alone does not (Sol S1)
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    open_home = _make_home_screen(tournament_open=True)
    sim["screen"] = "home"
    monkeypatch.setattr(frames, "latest_or_grab", lambda **_kw: (_blank_frame(), "mumu"))
    monkeypatch.setattr(screens, "identify", lambda frame: closed if frame[0, 0, 0] == 0 else open_home)
    _tick_now(collector)
    assert collector._nav._tourney_ticket_tried
    monkeypatch.setattr(screens, "identify", lambda frame: closed)
    _tick_now(collector)
    assert not collector._nav._tourney_ticket_tried
    # (a closed tournament hands Home to the ordinary Run Flow; no further tournament tap was sent)
    assert [c["reason"] for c in tapper.calls if "tournament" in c["reason"]] == [
        "run_flow:tournament_open", "run_flow:tournament_battle"]


@pytest.mark.parametrize("changed_to", ["offer", "unread_button", "switched_off", "end_stats"])
def test_tournament_ticket_rechecks_trophy_result_and_tap_frame(tournament_entry, changed_to):
    collector, tapper, store, sim, frames, _captures, _toasts = tournament_entry
    _tick_now(collector)
    assert len(tapper.calls) == 1 and sim["screen"] == "tournament_board"
    if changed_to == "switched_off":
        store.set_auto_tournament(False)  # Auto Tournament off between the trophy and BATTLE (Sol S3)
    elif changed_to == "offer":
        sim["fresh_board"] = screens.Screen("unknown", {"tournament_offer": True})
    elif changed_to == "end_stats":
        sim["fresh_board"] = screens.Screen("tournament_stats")
    else:
        board = _make_tournament_board()
        sim["fresh_board"] = screens.Screen(board.name, dict(board.facts), {"return": board.targets["return"]})
    # Keep the preview board readable, even when the verified read loses its button or sees a dialog.
    frames.latest_or_grab = lambda **_kw: (_blank_frame(), "mumu")
    for _ in range(3):
        _tick_now(collector)
    # A readable board nav opened with no BATTLE sent (switched off, or no BATTLE read): nav backs out through Return
    if changed_to in ("switched_off", "unread_button"):
        _assert_entered_then_left(tapper)
    else:
        assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]


@pytest.mark.parametrize("auto_home", [True, False])
def test_a_refused_board_is_left_by_return_whatever_end_stats_home_says(tournament_entry, auto_home):
    """Sol S8 (round 5): nav's own board with no BATTLE sent is closed even with End Stats -> Home off."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"]["auto_home"] = auto_home
    assert store.reserve_tournament_entry("SAMETOURNAMENT", None) is True
    sim["fresh_board"].facts.update({"tournament_id": "SAMETOURNAMENT"})
    collector._nav._tourney_entered_stored = False  # as if its deadline had passed: the trophy is rechecked
    collector._nav._sync_tourney_store = lambda _store: None
    for _ in range(3):
        _tick_now(collector)
    _assert_entered_then_left(tapper)


def test_a_refused_board_is_left_in_the_same_tick_and_a_later_board_is_the_persons(tournament_entry):
    """Audit / Sol S12, S14: BATTLE refused on nav's own board (Finish & Stop) is followed by Return in that tick; a
    leaderboard the person opens later, whatever nav read in between, gets no nav tap."""
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # the verified trophy tap
    collector._cfg["run_rules"]["finish_and_stop"] = True
    _tick_now(collector)  # the slot hold refuses BATTLE on nav's own board, and nav leaves it
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    sim["screen"] = "home"
    for _ in range(5):
        _tick_now(collector)
    sim["screen"] = "tournament_board"  # later, the person opens the leaderboard
    collector._cfg["run_rules"]["finish_and_stop"] = False
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]


@pytest.mark.parametrize("variant", ["auto_battle_off", "scan_queued"])
def test_its_own_board_without_battle_sent_is_left_by_return(tournament_entry, variant):
    """Audit: after nav's trophy tap, BATTLE is skipped (Run Flow BATTLE off, or a queued scan forcing Home): nav opened
    that board, so it leaves by Return rather than staying on it."""
    collector, tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)
    if variant == "auto_battle_off":
        collector._cfg["run_flow"]["auto_battle"] = False
    else:
        collector._scanner.queued = True
    for _ in range(5):
        _tick_now(collector)
    _assert_entered_then_left(tapper)


def test_a_misread_id_of_the_entered_tournament_sends_no_second_ticket(tournament_entry):
    """Audit: past the stored deadline, a one-character misread of the entered tournament's ID is the same tournament."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", time.time() - 1.0) is True
    sim["fresh_board"].facts.update({"tournament_id": "FEEHFIEUCHVTSFD0", "join_left_sec": 30})
    for _ in range(3):
        _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]
    entry = store.snapshot()["tournament_entry"]  # held again until the next recheck
    assert entry["id"] == "FEEHFIEUCHVTSFDR" and entry["until"] > time.time() + 5 * 3600


@pytest.mark.parametrize("read_id", ["FEEHFIEU", "FEEHFIEUCHVTSFDR7", "FEEHFIEUCHVTSFDX"])
def test_a_split_or_partial_id_of_the_entered_tournament_sends_no_second_ticket(tournament_entry, read_id):
    """Sol S13: past the stored deadline, an ID OCR cut short, ran on or misread is not another tournament."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", time.time() - 1.0) is True
    sim["fresh_board"].facts.update({"tournament_id": read_id, "join_left_sec": 30})
    for _ in range(3):
        _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]


def test_two_misreads_of_one_tournament_id_send_no_second_ticket(tournament_entry):
    """Sol S2 (round 12): two OCR reads of FEEHFIEUCHVTSFDR, each two characters off and four apart from each other,
    are still one tournament: no BATTLE on the recheck."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("FEEHF1EUCHVTSF0R", time.time() - 1.0) is True
    sim["fresh_board"].facts.update({"tournament_id": "FEEHFIEUGHVT5FDR", "join_left_sec": 3600})
    for _ in range(3):
        _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]


def test_battle_needs_the_board_verified_after_the_trophy_on_its_tap_frame(tournament_entry, monkeypatch):
    """Sol S1 (round 12): the board verified after the trophy shows A; BATTLE's tap frame shows B: no BATTLE."""
    collector, tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # trophy
    first, other = _make_tournament_board(), _make_tournament_board()
    first.facts["tournament_id"], other.facts["tournament_id"] = "FEEHFIEUCHVTSFDR", "QWERTYUIOPASDFGH"
    reads = iter([first])
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]


@pytest.mark.parametrize("first_id", [None, "FEEHFIEU"])
def test_battle_needs_a_complete_id_read_on_both_frames(tournament_entry, monkeypatch, first_id):
    """Sol S1 (round 13): the board verified after the trophy has no complete ID; BATTLE's tap frame reads one: no
    BATTLE (and no reservation)."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # trophy
    first, other = _make_tournament_board(), _make_tournament_board()
    first.facts["tournament_id"], other.facts["tournament_id"] = first_id, "QWERTYUIOPASDFGH"
    reads = iter([first])
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]
    assert store.snapshot()["tournament_entry"] is None


def test_an_unsaved_person_entry_blocks_the_tournament_until_it_is_saved(tournament_entry, monkeypatch):
    """Sol S24 (round 13): saving the ID-less entry for a battle the person started fails: no tournament BATTLE until
    the save goes through on a later tick."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("OLDTOURNAMENTAAA", time.time() - 1.0) is True
    nav_ = collector._nav
    nav_._tourney_ticket_profile, nav_._tourney_ticket_held, nav_._tourney_ticket_tried = "tournament", True, False
    real_record = store.record_tournament_entry
    monkeypatch.setattr(store, "record_tournament_entry", lambda _id: (_ for _ in ()).throw(OSError("disk busy")))
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("battle"))
    _tick_now(collector)  # the person's battle: the save fails
    assert nav_._person_entry_unsaved and not nav_.tournament_enterable
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tournament_open=True))
    sim["screen"] = "home"
    for _ in range(3):
        _tick_now(collector)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]
    monkeypatch.setattr(store, "record_tournament_entry", real_record)
    _tick_now(collector)  # the retry saves it
    assert not nav_._person_entry_unsaved and store.snapshot()["tournament_entry"]["id"] is None


@pytest.mark.parametrize("battle_shown", [True, False])
def test_a_board_read_long_after_the_trophy_tap_is_not_claimed(tournament_entry, monkeypatch, battle_shown):
    """Spend audit: capture fails right after nav's trophy tap; a board read minutes later may be the person's: no
    BATTLE, no Return, one notice."""
    collector, tapper, _store, sim, frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # nav's trophy tap
    collector._nav._tourney_trophy_at -= 600  # ten minutes of failed captures since
    if not battle_shown:
        board = sim["fresh_board"]
        sim["fresh_board"] = screens.Screen(board.name, dict(board.facts), {"return": board.targets["return"]})
    for _ in range(3):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert not [r for r in reasons if r in ("run_flow:tournament_battle", "run_flow:tournament_board_return")]
    assert len(toasts) == 1 and "could not check the Tournament board in time" in toasts[0]


def test_a_newer_entry_cancels_an_older_pending_release(tournament_entry):
    """Sol S25 (round 14): a closed Home's release failed and is still pending when nav reserves the next tournament;
    the late release must not erase that reservation."""
    collector, _tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    nav_ = collector._nav
    nav_._tourney_release_pending = True  # an older closed Home, release not saved yet
    board = _make_tournament_board()
    board.facts["tournament_id"] = "QWERTYUIOPASDFGH"
    assert nav_._reserve_tournament_entry(store, board) is True
    nav_._sync_tourney_store(store)
    assert store.snapshot()["tournament_entry"]["id"] == "QWERTYUIOPASDFGH"


def test_harvesting_off_on_ends_an_ok_tap_s_return_authorization(tournament_entry):
    """Sol S28 (round 14): nav tapped TOURNAMENT STATS OK, then Harvesting OFF/ON: a board seen next is of unknown
    origin, so no Return."""
    collector, _tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._tourney_ok_tapped = True
    collector._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True, clear_home=True)
    assert collector._nav._tourney_ok_tapped is False


def test_a_restart_during_a_held_entry_sends_no_ticket(tournament_entry, tmp_path, monkeypatch):
    """Spend audit / Sol S24 (round 14): nav's entry is held (BATTLE's tap frame showed an offer), the person may enter
    from it, and Tower Pilot restarts before it sees the battle: the saved entry still blocks BATTLE afterwards."""
    collector, tapper, store, sim, frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("OLDTOURNAMENTAAA", time.time() - 1.0) is True  # an expired older record
    sim["fresh_board"] = screens.Screen("unknown", {"tournament_offer": True})
    _tick_now(collector)  # trophy
    _tick_now(collector)  # the board read is an offer dialog: entry held
    assert collector._nav.tournament_ticket_pending
    entry = store.snapshot()["tournament_entry"]
    assert entry["id"] is None and entry["until"] > time.time() + 5 * 3600
    # restart: a fresh collector on the same store; the board now offers BATTLE again
    sim["fresh_board"], sim["screen"] = _make_tournament_board(), "home"
    restarted = GemCollector(
        frames, collector._cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events2.jsonl"),
    )
    restarted.running = True
    for _ in range(4):
        _tick_now(restarted)
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]


def test_a_capture_that_stalls_past_the_window_sends_no_battle(tournament_entry, monkeypatch):
    """Sol S29 (round 15): the board read starts in time, but BATTLE's tap frame comes back after the window: no
    BATTLE (and the Return is refused too), one notice."""
    collector, tapper, _store, _sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    nav_ = collector._nav
    board = _make_tournament_board()
    calls = {"n": 0}

    def identify(_frame):
        calls["n"] += 1
        if calls["n"] == 2:  # BATTLE's tap frame: the capture stalled for ten minutes
            nav_._tourney_trophy_at -= 600
        return board

    monkeypatch.setattr(screens, "identify", identify)
    _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert not [r for r in reasons if r in ("run_flow:tournament_battle", "run_flow:tournament_board_return")]
    assert len(toasts) == 1


def test_run_flow_off_ends_the_after_run_return_proofs(tournament_entry):
    """Sol S30 (round 15): nav tapped TOURNAMENT STATS OK, then Run Flow is turned off: nothing is watched, so a board
    seen after it is back on is of unknown origin."""
    collector, _tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._tourney_ok_tapped, collector._nav._home_since_battle = True, False
    for key in ("auto_home", "auto_battle", "auto_retry", "auto_resume"):
        collector._cfg["run_flow"][key] = False
    _tick_now(collector)
    assert collector._nav._tourney_ok_tapped is False and collector._nav._home_since_battle is None


def test_another_tournaments_board_without_battle_does_not_pin_the_old_entry(tournament_entry):
    """Sol S16: a board with another tournament's complete ID and no BATTLE read is left by Return, and the old entry
    is not pinned: the new tournament is rechecked at the next run end."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", time.time() - 1.0) is True
    sim["fresh_board"] = screens.Screen("tournament_board", {"tournament_id": "QWERTYUIOPASDFGH"}, {
        "return": screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",)),
    })
    for _ in range(2):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert store.snapshot()["tournament_entry"]["until"] is not None
    assert not collector._nav.tournament_entered


def test_a_board_with_nothing_to_enter_is_not_reopened_until_a_battle(tournament_entry):
    """Audit (blocker) / Sol S16: a board nav opened offers no BATTLE and the store has no entry for it (the person
    entered by hand, or the join line was not read): one trophy and Return, then farming, not a trophy/Return loop."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    sim["fresh_board"] = screens.Screen("tournament_board", {"tournament_id": "QWERTYUIOPASDFGH"}, {
        "return": screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",)),
    })
    for _ in range(12):
        _tick_now(collector)
    _assert_entered_then_left(tapper)
    assert "run_flow:home_battle" in [c["reason"] for c in tapper.calls]
    assert store.snapshot()["tournament_entry"] is None


def test_the_same_tick_return_needs_the_same_tournament_on_its_tap_frame(tournament_entry, monkeypatch):
    """Sol S19: the Return tap's fresh frame shows another tournament's board: no tap, one notice."""
    collector, tapper, _store, sim, frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    collector._cfg["run_rules"]["finish_and_stop"] = True  # BATTLE will be refused
    nav_board, other = sim["fresh_board"], _make_tournament_board()
    nav_board.facts.update({"tournament_id": "FEEHFIEUCHVTSFDR"})
    other.facts.update({"tournament_id": "QWERTYUIOPASDFGH"})
    reads = iter([nav_board, nav_board])  # the board tick's read and BATTLE's tap frame; then the Return's frame
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]
    assert toasts == ["Tower Pilot opened the Tournament board and could not leave it. Tap Return To Game."]


@pytest.mark.parametrize("tap_frame_id", ["QWERTYUIOPASDFGH", None])
def test_the_return_is_bound_to_the_board_verified_after_the_trophy(tournament_entry, monkeypatch, tap_frame_id):
    """Sol S19 (round 10): nav verified tournament A after its trophy; BATTLE's tap frame and the Return's frame show
    B (or no ID read): no Return on it, one notice."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    collector._cfg["run_rules"]["finish_and_stop"] = True  # BATTLE will be refused
    first, other = _make_tournament_board(), _make_tournament_board()
    first.facts["tournament_id"] = "FEEHFIEUCHVTSFDR"
    other.facts["tournament_id"] = tap_frame_id
    reads = iter([first])  # the board tick's fresh read; every later frame shows the other board
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]
    assert toasts == ["Tower Pilot opened the Tournament board and could not leave it. Tap Return To Game."]


def test_an_unidentified_read_does_not_use_up_the_check_after_nav_s_own_return(tournament_entry, monkeypatch):
    """Sol S20 (round 10): the first read after nav's own Return is unidentified; the board is still up later: one
    notice."""
    collector, tapper, _store, sim, frames, _captures, toasts = tournament_entry
    tapper._on_tap = lambda rec: sim.update(screen="tournament_board") if rec["reason"] == "run_flow:tournament_open" else None
    _tick_now(collector)
    collector._cfg["run_rules"]["finish_and_stop"] = True
    _tick_now(collector)  # BATTLE refused, Return sent; the game ignores it
    board = sim["fresh_board"]
    reads = iter([screens.Screen("unknown")])
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, board))
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert toasts == ["Tower Pilot opened the Tournament board and could not leave it. Tap Return To Game."]


def test_a_closed_home_ends_the_wait_after_leaving_its_board_with_no_entry_saved(tournament_entry, monkeypatch):
    """Sol S16 (round 10): with no entry saved and nothing to farm, a closed Home is still verified fresh, which ends
    the wait, so the next tournament is entered."""
    collector, _tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._tourney_recheck_after_run = True
    assert store.snapshot()["tournament_entry"] is None
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    monkeypatch.setattr(screens, "identify", lambda _f: closed)
    _tick_now(collector)
    assert collector._nav._tourney_recheck_after_run is False


@pytest.mark.parametrize("landed", [True, False])
def test_an_unconfirmed_trophy_tap_claims_no_board(tournament_entry, monkeypatch, landed):
    """Sol S22 (round 11) / audit: the trophy's ADB send is unconfirmed. Whether the board opened from it or the
    person opens it afterwards, it is not nav's: no BATTLE, no Return, one notice."""
    collector, tapper, store, sim, _frames, _captures, toasts = tournament_entry
    original_tap = tapper.tap

    def dispatch(*args, **kwargs):
        if kwargs.get("reason") == "run_flow:tournament_open":
            if landed:
                original_tap(*args, **kwargs)  # the board opens
            raise TapRefused("Trophy tap delivered without confirmation", sent=True)
        return original_tap(*args, **kwargs)

    monkeypatch.setattr(tapper, "tap", dispatch)
    _tick_now(collector)
    sim["screen"] = "tournament_board"  # opened by that tap, or by the person
    for _ in range(4):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert not [r for r in reasons if r in ("run_flow:tournament_battle", "run_flow:tournament_board_return")]
    assert store.snapshot()["tournament_entry"] is None
    assert len(toasts) == 1 and "may not have gone through" in toasts[0]


def test_a_battle_the_person_starts_during_a_held_entry_blocks_every_board(tournament_entry, monkeypatch):
    """Audits (ticket): an expired record of the previous tournament, nav's entry held after it verified a board, and
    the person starts a battle (in that tournament or, after a rollover, a later one): an ID-less record replaces the
    old one, so no recheck of any board sends a second ticket until a closed Home."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("OLDTOURNAMENTAAA", time.time() - 1.0) is True
    nav_ = collector._nav
    nav_._tourney_entry_board_id = "QWERTYUIOPASDFGH"  # verified after the trophy, then BATTLE's tap frame held
    nav_._tourney_ticket_profile, nav_._tourney_ticket_held, nav_._tourney_ticket_tried = "tournament", True, False
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("battle"))
    _tick_now(collector)
    entry = store.snapshot()["tournament_entry"]
    assert entry["id"] is None and entry["until"] > time.time() + 5 * 3600
    for board_id in ("QWERTYUIOPASDFGH", "ZXCVBNMLKJHGFDSA"):
        assert store.reserve_tournament_entry(board_id, time.time() + 3600) is False
    assert "run_flow:tournament_battle" not in [c["reason"] for c in tapper.calls]


def test_a_return_that_leaves_the_board_up_is_notified_once(tournament_entry, monkeypatch):
    """Sol S20: the own-board Return went out but the board is still there: one notice, no second Return."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    tapper._on_tap = lambda rec: sim.update(screen="tournament_board") if rec["reason"] == "run_flow:tournament_open" else None
    _tick_now(collector)
    collector._cfg["run_rules"]["finish_and_stop"] = True
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert toasts == ["Tower Pilot opened the Tournament board and could not leave it. Tap Return To Game."]


def test_a_pinned_entry_still_sends_run_ends_home_so_its_closure_is_seen(tournament_entry, monkeypatch):
    """Audit (blocker): with Auto Retry on, an entry only a closed Home releases does not turn every run end into
    RETRY; the run end goes Home, where the closed tournament releases it."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"]["auto_retry"] = True
    store.activate("farm-default")
    assert store.reserve_tournament_entry("OLDTOURNAMENTAAA", None) is True  # pinned: held until a closed Home
    collector._nav._sync_tourney_store(store)
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    state = {"screen": "game_stats"}
    monkeypatch.setattr(screens, "identify", lambda _f: _make_game_stats_screen() if state["screen"] == "game_stats"
                        else closed if state["screen"] == "home" else screens.Screen(state["screen"]))
    tapper._on_tap = lambda rec: state.update(screen={"run_flow:end_stats_home": "home"}.get(rec["reason"], "battle"))
    collector._nav._home_since_battle = False
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls][0] == "run_flow:end_stats_home"
    assert store.snapshot()["tournament_entry"] is None


def test_with_battle_off_auto_tournament_keeps_direct_retry(tournament_entry, monkeypatch):
    """Sol S17: End Stats -> Home and Direct Retry on, BATTLE off: Home could not start the next run, so the run end
    keeps RETRY instead of stopping farming at Home."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"].update({"auto_retry": True, "auto_battle": False})
    store.activate("farm-default")
    monkeypatch.setattr(screens, "identify", lambda _f: _make_game_stats_screen())
    collector._nav._home_since_battle = False
    collector._nav._last_tournament_open = True  # an earlier Home showed it open (Sol S17, round 10)
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_retry"]


def test_auto_retry_is_held_back_only_when_the_tournament_can_run_and_home_is_reachable(tournament_entry):
    """Sol S17, S18: a capped tournament profile or End Stats -> Home off keeps Direct Retry; turning Auto Tournament
    on during a RETRY countdown cancels the RETRY at the tap."""
    collector, _tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    nav_, rules = collector._nav, collector._cfg["run_rules"]
    store.activate("farm-default")
    nav_._run_end_home_route = True
    assert nav_.tournament_check_due(store.snapshot())
    nav_._run_end_home_route = False  # End Stats -> Home off: RETRY is the only way on
    assert not nav_.tournament_check_due(store.snapshot())
    nav_._run_end_home_route = True
    tourney = store.get("tournament")
    store.upsert({**tourney, "max_runs": 1})
    store.record_run_ended("tournament", {"wave": 10})
    assert not nav_.tournament_check_due(store.snapshot())  # it cannot run again: no reason to go Home
    store.set_auto_tournament(False)
    assert nav_._slot_still_starts("end_stats_retry", rules, store)
    store.set_auto_tournament(True)  # turned on during the RETRY countdown
    assert not nav_._slot_still_starts("end_stats_retry", rules, store)


def test_an_unsent_ticket_tap_puts_back_the_entry_its_reservation_replaced(tournament_entry, monkeypatch):
    """Audit: a reservation for another tournament replaced the stored entry, then BATTLE was refused unsent: the
    earlier tournament's record comes back, so it still gets no second ticket."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", time.time() - 1.0) is True
    sim["fresh_board"].facts.update({"tournament_id": "QWERTYUIOPASDFGH", "join_left_sec": 3600})
    original_tap = tapper.tap

    def refuse_battle(*args, **kwargs):
        if kwargs.get("reason") == "run_flow:tournament_battle":
            raise TapRefused("allow_taps is disabled")
        return original_tap(*args, **kwargs)

    monkeypatch.setattr(tapper, "tap", refuse_battle)
    _tick_now(collector)
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"]["id"] == "FEEHFIEUCHVTSFDR"
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", None) is False


def test_a_reopened_entered_tournament_with_no_battle_is_left_not_held(tournament_entry):
    """Audit: past the stored deadline nav reopens the trophy; the board offers no BATTLE. No ticket-popup hold: the
    entry holds until a closed Home, and nav leaves by Return."""
    collector, tapper, store, sim, _frames, _captures, toasts = tournament_entry
    store.activate("farm-default")
    assert store.reserve_tournament_entry("SAMETOURNAMENT", time.time() - 1.0) is True
    sim["fresh_board"] = screens.Screen("tournament_board", {"tournament_id": "SAMETOURNAMENT"}, {
        "return": screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",)),
    })
    for _ in range(4):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons[:2] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert collector.flow_hold_reason != "tournament_ticket_popup" and not toasts
    entry = store.snapshot()["tournament_entry"]  # held again until the next recheck
    assert entry["id"] == "SAMETOURNAMENT" and entry["until"] > time.time() + 5 * 3600
    assert collector._nav.tournament_entered


def test_auto_retry_goes_home_while_a_tournament_may_have_opened(tournament_entry, monkeypatch):
    """Audit: with Auto Retry on, a tournament that opened during a farm run is only seen on Home: the run end goes
    Home, not straight to RETRY."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"]["auto_retry"] = True
    store.activate("farm-default")
    state = {"screen": "home", "open": False}

    def identify(_frame):
        if state["screen"] == "home":
            return _make_home_screen(tournament_open=state["open"])
        if state["screen"] == "game_stats":
            return _make_game_stats_screen()
        return screens.Screen(state["screen"])

    def on_tap(rec):
        state["screen"] = {"run_flow:home_battle": "battle", "run_flow:end_stats_retry": "battle",
                           "run_flow:end_stats_home": "home"}.get(rec["reason"], state["screen"])

    monkeypatch.setattr(screens, "identify", identify)
    tapper._on_tap = on_tap
    _tick_now(collector)  # Home, tournament closed: the farm run starts
    _tick_now(collector)
    state["open"], state["screen"] = True, "game_stats"  # it opened during the run
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls][-1] == "run_flow:end_stats_home"


def test_tournament_ticket_is_sent_in_the_tick_that_verified_the_board(tournament_entry):
    """No countdown between the board read and BATTLE: nothing can change the screen in between (Sol S2)."""
    collector, tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # send the trophy
    collector.navigator._ctx.delay_sec = (1.0, 1.0)
    _tick_now(collector)  # verify the board and send BATTLE, re-read on its own tap frame
    assert collector.navigator.pending_action is None
    assert [tap["reason"] for tap in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_battle"]


def test_the_entry_is_saved_before_the_ticket_tap(tournament_entry):
    """Sol S1: the store holds the entry before BATTLE is sent, so a restart right after the tap cannot send another."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    seen = []
    original_tap = tapper.tap

    def tap(*args, **kwargs):
        seen.append((kwargs.get("reason"), store.snapshot()["tournament_entry"] is not None))
        return original_tap(*args, **kwargs)

    tapper.tap = tap
    _tick_now(collector)
    _tick_now(collector)
    assert seen == [("run_flow:tournament_open", False), ("run_flow:tournament_battle", True)]


def test_the_entry_keeps_the_boards_tournament_id_and_join_deadline(tournament_entry, monkeypatch):
    """Sol S4: the reservation expires with that tournament's join deadline, so a missed closed window never blocks the
    next tournament; a different tournament id is a new tournament."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    for board in (sim["fresh_board"],):
        board.facts.update({"tournament_id": "FEEHFIEUCHVTSFDR", "join_left_sec": 3600})
    _tick_now(collector)
    _tick_now(collector)
    entry = store.snapshot()["tournament_entry"]
    assert entry["id"] == "FEEHFIEUCHVTSFDR" and 3500 < entry["until"] - time.time() <= 3600
    assert store.reserve_tournament_entry("FEEHFIEUCHVTSFDR", None) is False
    assert store.reserve_tournament_entry("NEXTTOURNAMENT12", None) is True


def test_a_board_opened_for_an_already_entered_tournament_is_left_by_return(tournament_entry):
    """Sol S8 (round 4): BATTLE refused (same tournament id) on a board nav opened: nav taps Return, never BATTLE."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry("SAMETOURNAMENT12", time.time() - 1.0) is True  # deadline misread short
    sim["fresh_board"].facts.update({"tournament_id": "SAMETOURNAMENT12", "join_left_sec": 3600})
    for _ in range(3):
        _tick_now(collector)
    _assert_entered_then_left(tapper)
    assert store.snapshot()["tournament_entry"]["until"] > time.time() + 5 * 3600  # held until the next recheck


def test_an_expired_entry_still_clears_on_a_closed_home(tournament_entry, monkeypatch):
    """Sol S4 (round 4): a record past its deadline (id unread) is still released by a verified closed Home."""
    collector, _tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry(None, time.time() - 1.0) is True
    collector._cfg["run_flow"]["auto_battle"] = False
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    monkeypatch.setattr(screens, "identify", lambda frame: closed)
    _tick_now(collector)
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"] is None


def test_an_expired_entry_reopens_the_trophy_even_after_this_session_sent_a_ticket(tournament_entry):
    """Sol S4: scheduling follows the stored entry alone. Past its join deadline (the closed window was missed), the
    next tournament's trophy is tapped; the board's id decides at BATTLE."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    assert store.reserve_tournament_entry("OLDTOURNAMENT1", time.time() - 1.0) is True
    collector._nav._tourney_ticket_tried = True  # this session's last ticket
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]


def test_a_stale_closed_preview_never_sends_farming_battle_over_an_open_tournament(tournament_entry, monkeypatch):
    """Sol S7: the BATTLE tap frame shows the tournament open: the slot is re-picked from it, no farming BATTLE."""
    collector, tapper, store, _sim, frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    open_home = _make_home_screen(tournament_open=True)
    monkeypatch.setattr(frames, "latest_or_grab", lambda **_kw: (_blank_frame(), "mumu"))
    monkeypatch.setattr(screens, "identify", lambda frame: open_home if frame[0, 0, 0] == 1 else closed)
    for _ in range(3):
        _tick_now(collector)
    assert "run_flow:home_battle" not in [c["reason"] for c in tapper.calls]


def test_no_ticket_tap_when_the_entry_cannot_be_saved(tournament_entry, monkeypatch):
    """Sol S1 / S2: an unsaved (or unreadable) entry limit never reads as "not entered": no BATTLE tap."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry

    def unreadable(*_a):
        raise OSError("profile store unreadable")

    monkeypatch.setattr(store, "reserve_tournament_entry", unreadable)
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls if c["reason"] == "run_flow:tournament_battle"] == []


def test_an_unsent_ticket_tap_releases_the_entry(tournament_entry, monkeypatch):
    """A BATTLE tap the tapper refused before sending: the tournament may still be entered."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    original_tap = tapper.tap

    def refuse_battle(*args, **kwargs):
        if kwargs.get("reason") == "run_flow:tournament_battle":
            raise TapRefused("allow_taps is disabled")
        return original_tap(*args, **kwargs)

    monkeypatch.setattr(tapper, "tap", refuse_battle)
    _tick_now(collector)
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"] is None


def test_dry_run_trophy_cannot_authorize_a_ticket(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    original_tap = tapper.tap
    monkeypatch.setattr(tapper, "tap", lambda _serial, x, y, **_kw: {"x": x, "y": y, "dry_run": True, "dispatched": False})
    _tick_now(collector)
    assert not tapper.calls
    sim["screen"] = "tournament_board"  # the user opened it
    monkeypatch.setattr(tapper, "tap", original_tap)
    _tick_now(collector)
    assert not tapper.calls


def test_unconfirmed_tournament_ticket_dispatch_holds_without_resending(tournament_entry, monkeypatch):
    collector, tapper, _store, _sim, _frames, captures, toasts = tournament_entry
    original_tap = tapper.tap

    def dispatch(*args, **kwargs):
        result = original_tap(*args, **kwargs)
        if result["reason"] == "run_flow:tournament_battle":
            raise TapRefused("Ticket tap delivered without confirmation", sent=True)
        return result

    monkeypatch.setattr(tapper, "tap", dispatch)
    for _ in range(5):
        _tick_now(collector)
    assert len(tapper.calls) == 2
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == len(toasts) == 1


def test_tournament_ticket_waits_for_the_verified_hud_even_on_a_battle_preview(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, frames, _captures, _toasts = tournament_entry
    for _ in range(2):
        _tick_now(collector)
    monkeypatch.setattr(detectors, "side_menu_state", lambda *_a, **_kw: "closed")
    monkeypatch.setattr(frames, "latest_or_grab", lambda **_kw: (_blank_frame(), "mumu"))
    monkeypatch.setattr(detectors, "read_wave_reading", lambda _f: (None, False))
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda _f: {})
    _tick_now(collector)
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(tapper.calls) == 2 and collector.runs_restarted == 0
    offer = sim["after_ticket"]
    adb_identify = screens.identify

    def preview_battle_adb_offer(frame):  # the preview (blank) reads battle; the ADB grab (marked) still the popup
        return screens.Screen("battle") if frame[0, 0, 0] == 0 else offer

    monkeypatch.setattr(screens, "identify", preview_battle_adb_offer)
    _tick_now(collector)
    assert len(tapper.calls) == 2 and collector.runs_restarted == 0
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen("battle") if frame[0, 0, 0] == 1 else adb_identify(frame))
    _tick_now(collector)
    assert len(tapper.calls) == 2 and collector.runs_restarted == 1
    assert collector.flow_hold_reason is None


@pytest.mark.parametrize("after_run", [False, True])
def test_tournament_board_needs_navs_own_trophy_tap(tournament_entry, after_run):
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    sim["screen"] = "tournament_board"
    if after_run:
        collector.navigator.on_enter_battle(flow_enabled=True)
    _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == (["run_flow:tournament_board_return"] if after_run else [])


def test_a_tournament_offer_is_captured_even_without_an_entry_or_open_home(tournament_entry):
    collector, tapper, store, sim, frames, captures, toasts = tournament_entry
    store.activate("farm-default")
    sim["screen"] = "result"
    for _ in range(2):
        _tick_now(collector)
    assert not tapper.calls
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert len(toasts) == 1 and "Tournament leaderboard" in toasts[0]


def test_abort_and_hold_after_three_unexpected_transitions(tmp_path: Path, monkeypatch):
    """After 3 failed screen transition verifications, navigator aborts, holds, notifies once, and stops tapping."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}

    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    prof = store.get("farm-default")
    prof["presets"]["cards"] = "Preset 3"
    store.upsert(prof)

    frames = SpyFrames()
    # Always stuck on home even after tapping nav_cards -> expected ("cards",) but got "home"
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])

    toasts: list[tuple[str, str]] = []
    tapper = SpyTapper()
    collector = GemCollector(
        frames,
        cfg,
        tapper=tapper,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)),
        profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )

    # Tick 1: tap nav_cards (attempt 1)
    _tick_now(collector)
    assert len(tapper.calls) == 1
    # Tick 2: verify fail #1 -> retry tap nav_cards (attempt 2)
    _tick_now(collector)
    assert collector.navigator.step_failures == 1
    assert len(tapper.calls) == 2
    # Tick 3: verify fail #2 -> retry tap nav_cards (attempt 3)
    _tick_now(collector)
    assert collector.navigator.step_failures == 2
    assert len(tapper.calls) == 3
    # Tick 4: verify fail #3 -> ABORT & HOLD, no more taps!
    _tick_now(collector)
    assert collector.navigator.step_failures == 3
    assert collector.flow_hold_reason == "nav_verify_failed"
    assert len(tapper.calls) == 3
    assert len(toasts) == 1

    # Tick 5: remains held with zero additional taps
    _tick_now(collector)
    assert len(tapper.calls) == 3
    assert len(toasts) == 1


def test_never_taps_unknown_or_forbidden_target_or_blocked_foreground(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    frames = SpyFrames()
    tapper = SpyTapper()

    # 1) Unknown screen -> never taps
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    collector = GemCollector(frames, cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), profile_store=store)
    _tick_now(collector)
    assert tapper.calls == []

    # 2) Forged target with forbidden label ("BUY $9.99") -> validate_target blocks tap
    bad_home = screens.Screen(
        "home",
        {"tier": 9, "highest_wave": 100, "has_resume": False, "tournament_open": False},
        {"battle": screens.Target("battle", detectors.REF_HOME_BATTLE_BTN, "BUY $9.99", ("battle",))},
    )
    monkeypatch.setattr(screens, "identify", lambda _f: bad_home)
    _tick_now(collector)
    assert tapper.calls == []

    # 3) Foreground covered -> never taps
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.mumu.store/Ad", f"{adb.GAME_PKG}/Activity"])
    _tick_now(collector)
    assert tapper.calls == []


def test_app_profiles_crud_activate_and_metrics_endpoints(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    frames = SpyFrames()
    app = create_app(config_path=cfg_path, frame_source=frames)
    client = app.test_client()
    ext = app.extensions["towerpilot"]

    try:
        # GET /api/profiles returns seeded starter profiles
        r_list = client.get("/api/profiles")
        assert r_list.status_code == 200
        snap = r_list.get_json()
        assert snap["schema_version"] == 1
        assert snap["active_id"] == "farm-default"
        assert {p["id"] for p in snap["profiles"]} == {"farm-default", "tier-push", "tournament"}

        # POST /api/profiles upserts a custom profile
        r_create = client.post(
            "/api/profiles",
            json={
                "id": "night-t10",
                "name": "Night T10",
                "kind": "farm",
                "enabled": True,
                "priority": 15,
                "tier": {"mode": "fixed", "value": 10},
                "presets": {"cards": "Preset 2", "modules": "Preset 1"},
                "max_runs": 3,
            },
        )
        assert r_create.status_code == 200
        created = r_create.get_json()
        assert created["profile"]["id"] == "night-t10"
        assert len(created["store"]["profiles"]) == 4

        # Invalid profile returns 400
        assert client.post("/api/profiles", json={"id": "BAD ID!", "name": "x"}).status_code == 400

        # POST /api/profiles/<id>/activate: "now" is accepted but only queues, like "next"
        r_now = client.post("/api/profiles/night-t10/activate", json={"mode": "now"})
        assert r_now.status_code == 200
        body_now = r_now.get_json()
        assert body_now["store"]["active_id"] == "farm-default"
        assert body_now["store"]["queued_id"] == "night-t10"
        assert body_now["status"]["profile"]["queued_name"] == "Night T10"

        r_queue = client.post("/api/profiles/tier-push/activate", json={"mode": "next"})
        assert r_queue.status_code == 200
        assert r_queue.get_json()["store"]["active_id"] == "farm-default"
        assert r_queue.get_json()["store"]["queued_id"] == "tier-push"

        # mode="cancel" clears queued_id
        r_cancel = client.post("/api/profiles/tier-push/activate", json={"mode": "cancel"})
        assert r_cancel.status_code == 200
        assert r_cancel.get_json()["store"]["queued_id"] is None

        # Invalid mode -> 400, missing profile -> 404
        assert client.post("/api/profiles/tier-push/activate", json={"mode": "bogus"}).status_code == 400
        assert client.post("/api/profiles/missing/activate", json={"mode": "next"}).status_code == 404

        # POST /api/profiles/<id>/reset resets runtime counters
        ext["profile_store"].record_run_ended("night-t10", {"wave": 5000})
        assert ext["profile_store"].get("night-t10")["runtime"]["runs_completed"] == 1
        r_reset = client.post("/api/profiles/night-t10/reset")
        assert r_reset.status_code == 200
        assert r_reset.get_json()["profile"]["runtime"]["runs_completed"] == 0
        assert client.post("/api/profiles/missing/reset").status_code == 404

        # DELETE /api/profiles/<id> deletes profile (and 404 on missing)
        r_del = client.delete("/api/profiles/night-t10")
        assert r_del.status_code == 200
        assert all(p["id"] != "night-t10" for p in r_del.get_json()["store"]["profiles"])
        assert client.delete("/api/profiles/night-t10").status_code == 404

        # The active profile (here also the last one) is never deleted -> 409
        assert client.delete("/api/profiles/tier-push").status_code == 200
        assert client.delete("/api/profiles/tournament").status_code == 200
        assert client.delete("/api/profiles/farm-default").status_code == 409

        # Loopback guard rejects foreign Origin on /api/profiles
        assert (
            client.post(
                "/api/profiles",
                json={"id": "evil", "name": "Evil"},
                headers={"Origin": "http://evil.example"},
            ).status_code
            == 403
        )

        # GET /api/metrics in JSON, Prometheus, and OTLP formats
        ext["telemetry"].log("Ad Gem collected", event="ad_gem_collected", count=1)
        r_json = client.get("/api/metrics")
        assert r_json.status_code == 200
        m_json = r_json.get_json()
        assert m_json["schema_version"] == 1
        assert m_json["all_time"]["ad_gems"] == 1

        r_prom = client.get("/api/metrics?format=prometheus")
        assert r_prom.status_code == 200
        assert r_prom.headers["Content-Type"] == "text/plain; version=0.0.4; charset=utf-8"
        assert "towerpilot_gems_collected_total" in r_prom.get_data(as_text=True)

        r_otlp = client.get("/api/metrics?format=otlp")
        assert r_otlp.status_code == 200
        otlp = r_otlp.get_json()
        assert "resourceMetrics" in otlp
        names = {m["name"] for m in otlp["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]}
        assert "towerpilot.gems.collected" in names
    finally:
        ext["shutdown"]()


def test_profile_hold_labels_reset_run_count_and_profile_attribution(tmp_path: Path, monkeypatch):
    """Profile max_runs/quiet_window hold labels, reset_runs_restarted, and active_prof name attribution."""
    from datetime import datetime

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    cfg["run_rules"]["profile_name"] = "Legacy Stale Name"
    cfg["run_rules"]["max_runs"] = 0
    cfg["run_rules"]["no_start_from"] = "23:00"
    cfg["run_rules"]["no_start_until"] = "07:00"

    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    farm = store.get("farm-default")
    farm["max_runs"] = 1
    farm["quiet_window"] = {"enabled": True, "from": "21:30", "until": "05:30"}
    farm["runtime"]["runs_completed"] = 1
    farm["runtime"]["baseline_highest_wave"] = 8500
    store.upsert(farm)

    frames = SpyFrames()
    tapper = SpyTapper()
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])

    now_box = {"dt": datetime(2026, 11, 26, 12, 0)}
    collector = GemCollector(
        frames,
        cfg,
        tapper=tapper,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        now_local_fn=lambda: now_box["dt"],
        profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )

    # 1) Profile max_runs hold formats profile's 1/1 (not legacy 0/0)
    _tick_now(collector)
    assert collector.flow_hold_reason == "max_runs"
    assert collector.flow_status == "holding (max runs 1/1)"
    assert tapper.calls == []

    # 2) reset_runs_restarted clears profile runtime.runs_completed (preserving baseline_highest_wave) so hold unblocks
    collector.reset_runs_restarted()
    assert store.get("farm-default")["runtime"]["runs_completed"] == 0
    assert store.get("farm-default")["runtime"]["baseline_highest_wave"] == 8500

    # 3) Profile quiet_window hold formats profile's 21:30-05:30 (not legacy 23:00-07:00)
    now_box["dt"] = datetime(2026, 11, 26, 22, 0)
    _tick_now(collector)
    assert collector.flow_hold_reason == "no_start_window"
    assert collector.flow_status == "holding (quiet 21:30-05:30)"
    assert tapper.calls == []

    # 4) Outside quiet window -> resumes and starts battle!
    now_box["dt"] = datetime(2026, 11, 26, 12, 0)
    _tick_now(collector)
    assert collector.flow_hold_reason is None
    assert len(tapper.calls) == 1

    # 5) _record_run_ended attributes run to active profile ("Tier Push"), NOT stale config profile_name
    store.activate("tier-push")
    collector._stats_logged_for_run = False
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 4500 Tier 12 Killed By Boss", "2.00T + 1.00T = 3.00T"),
    )
    rec = collector._record_run_ended(_blank_frame())
    assert rec is not None
    assert rec["profile_id"] == "tier-push"
    assert rec["profile_name"] == "Tier Push"
    assert rec["profile"] == "Tier Push"
    assert "tier-push" in collector.telemetry.snapshot()["by_profile"]
    assert collector.telemetry.snapshot()["by_profile"]["tier-push"]["profile_name"] == "Tier Push"


def test_fable_safety_and_contract_regressions(tmp_path: Path, monkeypatch):
    """Covers Fable #1 (resume guard), #3 (sticky queued_id), #4 (fresh tier check), #5 (safety hold preservation), #6 (nav_tier_ceiling + nav_taps), and ceiling reset."""
    # --- Fable #1: has_resume=True with auto_resume=False must NEVER tap tier arrows or nav tabs ---
    cfg1 = copy.deepcopy(DEFAULT_CONFIG)
    cfg1["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store1 = ProfileStore(tmp_path / "p1.json")
    store1.seed_from_config(cfg1)
    farm1 = store1.get("farm-default")
    farm1["presets"]["cards"] = "Preset 3"
    farm1["tier"] = {"mode": "fixed", "value": 11}
    store1.upsert(farm1)

    tapper1 = SpyTapper()
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9, has_resume=True))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    c1 = GemCollector(SpyFrames(), cfg1, tapper=tapper1, flow_delay_sec=(0.0, 0.0), profile_store=store1)
    _tick_now(c1)
    assert tapper1.calls == []
    assert c1.flow_status == "watching (resume pending)"

    # --- Fable #3: Queued disabled profile sticks across multi-step nav and clears ONLY after BATTLE ---
    cfg3 = copy.deepcopy(DEFAULT_CONFIG)
    cfg3["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store3 = ProfileStore(tmp_path / "p3.json")
    store3.seed_from_config(cfg3)
    push3 = store3.get("tier-push")
    push3["enabled"] = False
    push3["presets"]["cards"] = "Preset 3"
    push3["tier"] = {"mode": "fixed", "value": 11}
    store3.upsert(push3)
    store3.queue_next("tier-push")
    assert store3.snapshot()["queued_id"] == "tier-push"

    sim3 = {"screen": "home", "cards": "Preset 1", "tier": 11}

    def id3(_f):
        if sim3["screen"] == "home":
            return _make_home_screen(tier=sim3["tier"])
        if sim3["screen"] == "cards":
            return _make_cards_screen(active_preset=sim3["cards"])
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def tap3(rec):
        x, y = rec["x"], rec["y"]
        if sim3["screen"] == "home" and _point_in_rect(x, y, screens.REF_NAV_CARDS):
            sim3["screen"] = "cards"
        elif sim3["screen"] == "cards" and _point_in_rect(x, y, screens.REF_CARDS_DEFAULT_PILLS[2]):
            sim3["cards"] = "Preset 3"
        elif sim3["screen"] == "cards" and _point_in_rect(x, y, screens.REF_NAV_HOME):
            sim3["screen"] = "home"
        elif sim3["screen"] == "home" and _point_in_rect(x, y, detectors.REF_HOME_BATTLE_BTN):
            sim3["screen"] = "battle"

    monkeypatch.setattr(screens, "identify", id3)
    tapper3 = SpyTapper(on_tap=tap3)
    c3 = GemCollector(SpyFrames(), cfg3, tapper=tapper3, flow_delay_sec=(0.0, 0.0), profile_store=store3)
    # 1: home -> cards, 2: cards -> Preset 3, 3: cards -> home: queued_id MUST stay "tier-push"
    for _ in range(3):
        _tick_now(c3)
        assert store3.snapshot()["queued_id"] == "tier-push"
    # 4: home -> battle: clears queued_id ONLY after successful BATTLE tap
    _tick_now(c3)
    assert sim3["screen"] == "battle"
    assert store3.snapshot()["queued_id"] is None

    # --- Fable #4: _before_battle checks profiles.tier_matches on fresh ADB frame (wrong or unreadable tier -> hold) ---
    store4 = ProfileStore(tmp_path / "p4.json")
    store4.seed_from_config(cfg3)
    farm4 = store4.get("farm-default")
    farm4["tier"] = {"mode": "fixed", "value": 11}
    store4.upsert(farm4)

    for bad_tier in (9, None):
        calls = {"n": 0}

        def id4(_f, bt=bad_tier):
            calls["n"] += 1
            # Preview scan sees T11, fresh ADB verify right before BATTLE sees wrong/unreadable tier!
            return _make_home_screen(tier=11 if calls["n"] == 1 else bt)

        monkeypatch.setattr(screens, "identify", id4)
        tapper4 = SpyTapper()
        c4 = GemCollector(SpyFrames(), cfg3, tapper=tapper4, flow_delay_sec=(0.0, 0.0), profile_store=store4)
        _tick_now(c4)
        assert tapper4.calls == []
        assert c4.flow_hold_reason == "tier_mismatch"
        expected_tok = f"T{bad_tier}" if bad_tier is not None else "T?"
        assert f"{expected_tok} != T11" in c4.flow_status

    # --- Fable #5: reconfigure() toggling unrelated setting MUST NOT clear hard safety aborts ---
    c5 = GemCollector(SpyFrames(), cfg3, tapper=SpyTapper(), flow_delay_sec=(0.0, 0.0), profile_store=store4)
    c5.running = True
    c5.navigator.hold_reason = "nav_verify_failed"
    c5.navigator._last_hold_reason = "nav_verify_failed"
    c5.navigator.nav_state = "holding (nav failed 3x on home)"
    c5.navigator.step_failures = 3

    cfg5_toggle = copy.deepcopy(cfg3)
    cfg5_toggle["floating_gems"]["enabled"] = False
    c5.reconfigure(cfg5_toggle)
    assert c5.flow_hold_reason == "nav_verify_failed"
    assert c5.flow_status == "holding (nav failed 3x on home)"
    assert c5.navigator.step_failures == 3

    # Legacy policy hold (finish_and_stop) DOES still clear when unarmed
    c5.navigator.hold_reason = "finish_and_stop"
    c5.navigator._last_hold_reason = "finish_and_stop"
    c5.navigator.nav_state = "holding (finish & stop)"
    c5.reconfigure(cfg5_toggle)
    assert c5.flow_hold_reason is None
    assert c5.flow_status == "watching"

    # --- Fable #6 + Ceiling reset: nav_tier_ceiling event, exact nav_taps, and ceiling reset on battle live ---
    store6 = ProfileStore(tmp_path / "p6.json")
    store6.seed_from_config(cfg3)
    push6 = store6.get("tier-push")
    push6["enabled"] = True
    push6["max_runs"] = 2
    store6.upsert(push6)
    log6 = tmp_path / "events6.jsonl"
    tel6 = Telemetry(event_log_path=log6)

    sim6 = {"tier": 15, "max_unlocked": 15, "screen": "home"}

    def id6(_f):
        if sim6["screen"] == "home":
            return _make_home_screen(tier=sim6["tier"], highest_wave=100)
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def tap6(rec):
        if _point_in_rect(rec["x"], rec["y"], screens.REF_HOME_TIER_NEXT):
            sim6["tier"] = min(sim6["max_unlocked"], sim6["tier"] + 1)
        elif _point_in_rect(rec["x"], rec["y"], detectors.REF_HOME_BATTLE_BTN):
            sim6["screen"] = "battle"

    monkeypatch.setattr(screens, "identify", id6)
    tapper6 = SpyTapper(on_tap=tap6)
    c6 = GemCollector(SpyFrames(), cfg3, tapper=tapper6, flow_delay_sec=(0.0, 0.0), profile_store=store6, telemetry=tel6)

    # 3 ticks: 2 stalled tier_next taps + 1 battle tap = 3 physical taps
    for _ in range(3):
        _tick_now(c6)
    assert sim6["screen"] == "battle"
    assert len(tapper6.calls) == 3
    rows6 = [json.loads(line) for line in log6.read_text(encoding="utf-8").splitlines()]
    assert any(r["event"] == "nav_tier_ceiling" for r in rows6)
    assert tel6.snapshot()["all_time"]["nav_taps"] == 3

    # Enter live battle -> resets ceiling_tier_reached & tier_stall_count
    c6.navigator.on_enter_battle(flow_enabled=True)
    assert c6.navigator.ceiling_tier_reached is False
    assert c6.navigator.tier_stall_count == 0

    # After run 1 unlocks T16, returning to Home probes tier_next and advances to T16!
    sim6["screen"] = "home"
    sim6["max_unlocked"] = 16
    _tick_now(c6)
    assert sim6["tier"] == 16


_OUTLOOK_FLOW_ON = {"auto_home": True, "auto_battle": True, "auto_retry": True, "auto_resume": True}
_OUTLOOK_BASE: dict[str, Any] = {
    "running": True, "flow": _OUTLOOK_FLOW_ON, "screen": "home", "resume_pending": False,
    "hold_reason": None, "pending_start": False, "next_hold": None,
    "tier_hold": None, "retry_ok": False, "run_settled": True, "foreground_blocker": None, "scan_queued": False,
}
_NO_HOME = {**_OUTLOOK_FLOW_ON, "auto_home": False}


def _outlook_row(overrides: dict[str, Any]) -> tuple[Any, str, str]:
    from towerpilot.nav import run_outlook

    out = run_outlook(**{**_OUTLOOK_BASE, **overrides})
    assert isinstance(out["text"], str) and out["text"], out
    return out["will_start"], out["route"], out["code"]


def test_run_outlook_table_one_row_per_code():
    rows = [
        ({"running": False}, False, "none", "harvest_off"),
        ({"flow": {}}, False, "none", "flow_off"),
        ({"pending_start": True}, None, "home_battle", "confirming_start"),
        ({"foreground_blocker": "covered_by:com.mumu.store"}, None, "unknown", "foreground_blocked"),
        ({"resume_pending": True}, True, "resume", "resume"),
        ({"resume_pending": True, "flow": {**_OUTLOOK_FLOW_ON, "auto_resume": False}}, False, "none", "auto_resume_off"),
        ({"hold_reason": "nav_verify_failed"}, False, "none", "nav_hold"),
        ({"scan_queued": True}, None, "unknown", "scan_queued"),
        ({"screen": "game_stats", "retry_ok": True}, True, "retry_likely", "retry"),
        ({"screen": "battle"}, None, "unknown", "run_in_progress"),
        ({"screen": "game_stats", "flow": _NO_HOME}, False, "none", "auto_home_off"),
        ({"screen": "game_stats", "flow": _NO_HOME, "tier_hold": "tier_mismatch"}, False, "none", "tier_hold"),
        ({"next_hold": "max_runs"}, False, "none", "next_hold"),
        ({"flow": {**_OUTLOOK_FLOW_ON, "auto_battle": False}}, False, "none", "auto_battle_off"),
        ({"hold_reason": "preset_missing"}, None, "unknown", "holding"),
        ({}, True, "home_battle", "home_battle"),
        ({"screen": "unknown"}, None, "unknown", "screen_unknown"),
    ]
    for overrides, will_start, route, code in rows:
        assert _outlook_row(overrides) == (will_start, route, code), overrides
    assert len({code for *_, code in rows}) == len(rows)


def test_run_outlook_never_says_false_from_facts_nav_has_not_judged_yet():
    # Live battle: holds, tier and RETRY are judged at GAME STATS after the run is credited (a `then` profile may
    # queue, a quiet window may end, the tier may be read there). Only toggles decide False mid-run.
    assert _outlook_row({"screen": "battle", "flow": _NO_HOME, "tier_hold": "tier_mismatch"})[0] is None
    assert _outlook_row({"screen": "battle", "next_hold": "auto_continue_off"})[0] is None
    assert _outlook_row({"screen": "battle", "flow": {**_OUTLOOK_FLOW_ON, "auto_battle": False}})[0] is None  # RETRY on
    no_retry_home = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    assert _outlook_row({"screen": "battle", "flow": no_retry_home})[2] == "auto_battle_off"
    stays = {"auto_home": False, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    assert _outlook_row({"screen": "battle", "flow": stays, "next_hold": "no_start_window"})[2] == "auto_home_off"
    # GAME STATS before the run is credited or its tier read: nav judges again on the next scan.
    unsettled = {"screen": "game_stats", "run_settled": False}
    assert _outlook_row({**unsettled, "flow": _NO_HOME, "tier_hold": "tier_mismatch"})[0] is None
    assert _outlook_row({**unsettled, "flow": _NO_HOME, "next_hold": "auto_continue_off"})[0] is None
    assert _outlook_row({**unsettled, "flow": stays, "next_hold": "auto_continue_off"})[2] == "auto_home_off"
    # A policy hold nav stored last scan is re-derived on the next one: the current preview answers instead.
    assert _outlook_row({"hold_reason": "no_start_window"})[0] is None
    assert _outlook_row({"hold_reason": "no_start_window", "next_hold": "no_start_window"})[2] == "next_hold"


def _outlook_collector(
    tmp_path: Path, monkeypatch, flow: dict[str, bool], sim: dict[str, Any]
) -> tuple[GemCollector, SpyTapper]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = flow
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)

    def fake_identify(_frame: np.ndarray) -> screens.Screen:
        if sim["screen"] == "game_stats":
            return _make_game_stats_screen()
        if sim["screen"] == "home":
            return _make_home_screen(has_resume=bool(sim.get("resume")))
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def on_tap(rec: dict[str, Any]) -> None:
        if sim["screen"] == "game_stats" and _point_in_rect(rec["x"], rec["y"], screens.REF_STATS_DEFAULT_HOME):
            sim["screen"] = "home"
        else:
            raise AssertionError(f"Unexpected tap at ({rec['x']},{rec['y']}) on {sim['screen']} ({rec['reason']})")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(
        detectors, "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter", "10T + 5T = 15T"),
    )
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )
    collector.running = True
    return collector, tapper


def _outlook_key(collector: GemCollector) -> tuple[Any, str, str]:
    out = collector.status()["run_outlook"]
    return out["will_start"], out["route"], out["code"]


def test_auto_battle_off_with_auto_home_on_never_taps_battle_and_outlook_says_why(tmp_path: Path, monkeypatch):
    """The reported case: End Stats -> Home on, Auto Re-Battle off. The pill said Active; no battle ever starts."""
    sim: dict[str, Any] = {"screen": "battle"}
    collector, tapper = _outlook_collector(
        tmp_path, monkeypatch, {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}, sim,
    )

    _tick_now(collector)
    assert collector.navigator.current_screen == "battle"
    assert _outlook_key(collector) == (False, "none", "auto_battle_off")

    sim["screen"] = "game_stats"
    _tick_now(collector)
    assert sim["screen"] == "home"
    for _ in range(3):
        _tick_now(collector)

    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home"]
    assert collector.navigator.hold_reason is None  # never written as a nav hold
    assert _outlook_key(collector) == (False, "none", "auto_battle_off")


def test_outlook_reads_resume_from_the_stored_home_fact(tmp_path: Path, monkeypatch):
    sim: dict[str, Any] = {"screen": "home", "resume": True}
    collector, tapper = _outlook_collector(
        tmp_path, monkeypatch, {"auto_home": True, "auto_battle": False, "auto_retry": True, "auto_resume": False}, sim,
    )

    _tick_now(collector)
    assert tapper.calls == []
    assert collector.navigator.resume_pending is True
    assert _outlook_key(collector) == (False, "none", "auto_resume_off")

    sim["resume"] = False
    _tick_now(collector)
    assert collector.navigator.resume_pending is False


@pytest.fixture
def tournament_capture_dir(tmp_path: Path, monkeypatch):
    root = tmp_path / "logs" / "captures"
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", root)
    return root / "tournament"


@pytest.mark.skipif(os.name != "nt", reason="the handle-verified reference writer is Windows-only")
def test_unidentified_frames_saved_while_tournament_queued(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """With the Tournament profile queued, an unidentified screen is saved once as a reference and never tapped."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    capture_dir = tournament_capture_dir
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    frames = SpyFrames()
    tapper = SpyTapper()
    collector = GemCollector(frames, cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), profile_store=store)

    _tick_now(collector)  # farm profile only: nothing saved
    assert not capture_dir.exists()

    store.queue_next("tournament")
    _tick_now(collector)
    assert len(list(capture_dir.glob("*.png"))) == 1
    collector.navigator._last_capture_at = float("-inf")
    _tick_now(collector)  # the same screen again: a repeat, not saved
    assert len(list(capture_dir.glob("*.png"))) == 1

    # Only the newest frames are kept
    monkeypatch.setattr(nav, "_CAPTURE_KEEP", 1)
    (capture_dir / "20000101_000000_unidentified.png").write_bytes(b"old")
    frames.frame = np.full_like(frames.frame, 200)
    collector.navigator._last_capture_at = float("-inf")
    _tick_now(collector)
    kept = list(capture_dir.glob("*.png"))
    assert len(kept) == 1 and not kept[0].name.startswith("2000")
    assert np.array_equal(cv2.imdecode(np.frombuffer(kept[0].read_bytes(), dtype=np.uint8), cv2.IMREAD_COLOR), frames.frame)
    assert tapper.calls == []


@pytest.mark.parametrize("auto_home", [True, False])
def test_tournament_stats_ok_then_the_leaderboard_return_bar_reach_home(tmp_path: Path, monkeypatch, auto_home):
    """A finished tournament: TOURNAMENT STATS' OK opens the leaderboard, whose return bar goes Home (End Stats -> Home)."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": auto_home, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    sim = {"screen": "tournament_stats"}
    ok = screens.Target("ok", screens.REF_TOURNEY_STATS_OK, "OK", ("home", "tournament_board"))
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))

    def fake_identify(_frame):
        if sim["screen"] == "tournament_stats":
            return screens.Screen("tournament_stats", {}, {"ok": ok})
        if sim["screen"] == "tournament_board":
            return screens.Screen("tournament_board", {}, {"return": bar})
        return _make_home_screen()

    def on_tap(rec):
        if sim["screen"] == "tournament_stats" and _point_in_rect(rec["x"], rec["y"], screens.REF_TOURNEY_STATS_OK):
            sim["screen"] = "tournament_board"
        elif sim["screen"] == "tournament_board" and _point_in_rect(rec["x"], rec["y"], screens.REF_BATTLE_RETURN_BAR):
            sim["screen"] = "home"
        else:
            raise AssertionError(f"Unexpected tap {rec}")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store)
    collector.running = True
    for _ in range(4):
        _tick_now(collector)
    expected = ["run_flow:tournament_stats_ok", "run_flow:tournament_board_return"] if auto_home else []
    assert [c["reason"] for c in tapper.calls] == expected
    assert sim["screen"] == ("home" if auto_home else "tournament_stats")
    assert collector.navigator.step_failures == 0


def test_a_leaderboard_opened_from_home_is_left_alone(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    sim = {"screen": "home"}
    monkeypatch.setattr(
        screens, "identify",
        lambda _f: _make_home_screen() if sim["screen"] == "home" else screens.Screen("tournament_board", {}, {"return": bar}),
    )
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    tapper = SpyTapper()
    collector = GemCollector(SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store)
    collector.running = True
    _tick_now(collector)  # Home seen (auto_battle off: nothing to tap)
    sim["screen"] = "tournament_board"
    for _ in range(3):
        _tick_now(collector)
    assert tapper.calls == []


@pytest.mark.parametrize("battle_first", [False, True])
def test_a_leaderboard_seen_at_startup_waits_for_proof_it_follows_a_run(tmp_path: Path, monkeypatch, battle_first):
    """Nothing seen since startup: origin unknown, left alone. After a battle with no Home between: closed."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("tournament_board", {}, {"return": bar}))
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    tapper = SpyTapper()
    collector = GemCollector(SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store)
    collector.running = True
    if battle_first:
        collector.navigator.on_enter_battle(flow_enabled=True)
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == (["run_flow:tournament_board_return"] if battle_first else [])


def test_one_leaderboard_return_per_run_end(tmp_path: Path, monkeypatch):
    """The return tap spends the run-end proof: the board seen again (a missed tap, or reopened) is not tapped again."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("tournament_board", {}, {"return": bar}))
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    tapper = SpyTapper()
    collector = GemCollector(SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store)
    collector.running = True
    collector.navigator.on_enter_battle(flow_enabled=True)
    for _ in range(4):
        collector.navigator.cooldown_until = 0.0
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_board_return"]


def test_an_offer_over_the_leaderboard_holds_and_notifies_once(tmp_path: Path, monkeypatch, tournament_capture_dir):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("unknown", {"tournament_offer": True}, {}))
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    toasts: list[tuple[str, str]] = []
    tapper = SpyTapper()
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)), profile_store=store,
    )
    collector.running = True
    collector.navigator.on_enter_battle(flow_enabled=True)
    for _ in range(3):
        _tick_now(collector)
    assert tapper.calls == []
    assert len(toasts) == 1 and "Tournament leaderboard" in toasts[0][0]


def test_each_new_offer_dialog_notifies_again(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """Offer -> clean board -> Home -> offer again: two notices (the flag resets on any frame without the offer)."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    seq = iter([
        screens.Screen("unknown", {"tournament_offer": True}, {}),
        screens.Screen("tournament_board", {}, {"return": bar}),
        _make_home_screen(),
        screens.Screen("unknown", {"tournament_offer": True}, {}),
    ])
    monkeypatch.setattr(screens, "identify", lambda _f: next(seq))
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    toasts: list[tuple[str, str]] = []
    collector = GemCollector(
        SpyFrames(), cfg, tapper=SpyTapper(), flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)), profile_store=store,
    )
    collector.running = True
    for _ in range(4):
        _tick_now(collector)
    assert len(toasts) == 2


def test_an_unread_frame_inside_one_offer_does_not_notify_twice(tmp_path: Path, monkeypatch, tournament_capture_dir):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    offer = screens.Screen("unknown", {"tournament_offer": True}, {})
    seq = iter([offer, screens.Screen("unknown", {}, {}), offer])
    monkeypatch.setattr(screens, "identify", lambda _f: next(seq))
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    toasts: list[tuple[str, str]] = []
    collector = GemCollector(
        SpyFrames(), cfg, tapper=SpyTapper(), flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)), profile_store=store,
    )
    collector.running = True
    for _ in range(3):
        _tick_now(collector)
    assert len(toasts) == 1


def test_a_battle_between_two_offers_rearms_the_notice(tmp_path: Path, monkeypatch, tournament_capture_dir):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    offer = screens.Screen("unknown", {"tournament_offer": True}, {})
    monkeypatch.setattr(screens, "identify", lambda _f: offer)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    toasts: list[tuple[str, str]] = []
    collector = GemCollector(
        SpyFrames(), cfg, tapper=SpyTapper(), flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, t: toasts.append((m, t)), profile_store=store,
    )
    collector.running = True
    _tick_now(collector)
    collector.navigator.on_enter_battle(flow_enabled=True)
    _tick_now(collector)
    assert len(toasts) == 2
