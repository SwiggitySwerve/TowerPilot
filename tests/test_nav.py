"""Offline unit tests for MenuNavigator, GemCollector profile/telemetry wiring, and /api/profiles + /api/metrics."""
from __future__ import annotations

import copy
import json
import os
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from app import create_app
from towerpilot import adb, detectors, nav, ocr, reference_frames, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.input import TapRefused
from towerpilot.profiles import ProfileStore
from towerpilot.telemetry import Telemetry

_SHAPE = (2560, 1080, 3)
# time.monotonic() on Windows ticks every ~15.6 ms, so `due` and the read after it often see the same value; the
# upper bound is then exact and float addition can land a hair above it (238.859 + 30.0 - 238.859 > 30.0).
_CLOCK_EPS = 1e-9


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
            "tournament", screens.REF_HOME_DEFAULT_TROPHY, "TOURNAMENT",
            ("tournament_ticket", "tournament_join", "tournament_board", "tournament_prize"),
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


def _return_target() -> screens.Target:
    return screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))


def _make_tournament_board() -> screens.Screen:
    """The leaderboard (an entered tournament): its Return bar is its only target."""
    return screens.Screen("tournament_board", {"tournament_id": "BOARDTOURNAMENT1", "join_left_sec": 54180},
                          {"return": _return_target()})


def _make_tournament_ticket() -> screens.Screen:
    return screens.Screen("tournament_ticket", {}, {
        "claim": screens.Target("claim", screens.REF_TOURNEY_TICKET_CLAIM, "CLAIM", ("tournament_join", "tournament_board", *screens.CALENDAR_LEAVES_TO)),
    })


def _make_tournament_join() -> screens.Screen:
    return screens.Screen("tournament_join", {"tournament_id": None, "join_left_sec": 54180}, {
        "battle": screens.Target("battle", screens.REF_TOURNEY_JOIN_BATTLE, "BATTLE", ("tournament_heat",)),
        "return": _return_target(),
    })


def _make_tournament_heat() -> screens.Screen:
    return screens.Screen("tournament_heat", {}, {
        "battle": screens.Target("battle", screens.REF_TOURNEY_HEAT_BATTLE, "BATTLE", ("battle",)),
    })


_ENTRY_SCREENS = {
    "tournament_ticket": _make_tournament_ticket,
    "tournament_join": _make_tournament_join,
    "tournament_heat": _make_tournament_heat,
    "tournament_board": _make_tournament_board,
}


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


def test_tournament_switches_presets_then_enters_via_the_trophy_join_and_heat(tmp_path: Path, monkeypatch):
    """A scheduled Tournament profile equips presets, then starts only after the verified Heat BATTLE."""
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
        if sim["screen"] in _ENTRY_SCREENS:
            return _ENTRY_SCREENS[sim["screen"]]()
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
            sim["screen"] = "tournament_join"
        elif cur == "tournament_join" and _point_in_rect(x, y, screens.REF_TOURNEY_JOIN_BATTLE):
            assert store.snapshot()["tournament_entry"] is not None  # saved before the join BATTLE
            sim["screen"] = "tournament_heat"
        elif cur == "tournament_heat" and _point_in_rect(x, y, screens.REF_TOURNEY_HEAT_BATTLE):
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

    # Home -> trophy -> verified pre-join screen -> join BATTLE -> verified Heat dialog -> its BATTLE -> verified battle
    for _ in range(3):
        _tick_now(collector)
    assert collector.runs_restarted == 0
    _tick_now(collector)
    assert len(tapper.calls) == 8 and sim["screen"] == "battle"
    assert collector.runs_restarted == 1
    assert collector.flow_hold_reason is None and not toasts


def _assert_entered_then_left(tapper) -> None:
    """nav opened a Tournament screen, entered nothing and left it by Return; afterwards no tournament tap."""
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons[:2] == ["run_flow:tournament_open", "run_flow:tournament_board_return"], reasons
    assert not [r for r in reasons[2:] if r.startswith("run_flow:tournament")], reasons


_ENTRY = ["run_flow:tournament_open", "run_flow:tournament_join", "run_flow:tournament_heat"]
_TAP_RECTS = {
    "run_flow:tournament_open": screens.REF_HOME_DEFAULT_TROPHY,
    "run_flow:tournament_claim": screens.REF_TOURNEY_TICKET_CLAIM,
    "run_flow:tournament_join": screens.REF_TOURNEY_JOIN_BATTLE,
    "run_flow:tournament_heat": screens.REF_TOURNEY_HEAT_BATTLE,
    "run_flow:tournament_board_return": screens.REF_BATTLE_RETURN_BAR,
}


def _tourney_reasons(tapper) -> list[str]:
    return [c["reason"] for c in tapper.calls if c["reason"].startswith("run_flow:tournament")]


@pytest.fixture
def tournament_entry(tmp_path, monkeypatch):
    """Home -> trophy -> (the free ticket reveal) -> pre-join screen -> join BATTLE -> Heat dialog -> Heat BATTLE ->
    `after_ticket`. `sim["fresh"]` overrides a screen on fresh ADB frames (marked pixel), never on a blank preview."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": True, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.set_auto_tournament(True)
    store.release_tournament_entry()  # the switch's hold on an already-open tournament, released by a closed Home
    store.activate("tournament")
    frames = SpyFrames()
    frames.frame[0, 0, 0] = 1
    offer = screens.Screen("unknown", {"tournament_offer": True})
    sim = {"screen": "home", "fresh": {}, "after_ticket": offer, "free_ticket": False, "after_trophy": "tournament_join"}
    captures = []

    def identify(frame):
        name = sim["screen"]
        if name == "home":
            return _make_home_screen(tournament_open=True)
        if name == "result":
            return sim["after_ticket"]
        base = _ENTRY_SCREENS[name]()
        return sim["fresh"].get(name, base) if frame[0, 0, 0] == 1 else base

    def on_tap(rec):
        rect = _TAP_RECTS.get(rec["reason"])
        if rect is not None:
            assert _point_in_rect(rec["x"], rec["y"], rect), rec
        reason = rec["reason"]
        if reason == "run_flow:tournament_open":
            sim["screen"] = "tournament_ticket" if sim["free_ticket"] else sim["after_trophy"]
        elif reason == "run_flow:tournament_claim":
            sim["screen"] = "tournament_join"
        elif reason == "run_flow:tournament_join":
            sim["screen"] = "tournament_heat"
        elif reason == "run_flow:tournament_heat":
            sim["screen"] = "result"
            frames.frame[100:150, 100:150] = 255
        elif reason == "run_flow:tournament_board_return" and sim["screen"] in ("tournament_join", "tournament_board"):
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


def test_the_trophy_tap_waits_the_home_start_delay_and_a_left_home_cancels_it(tournament_entry):
    """The owner, 2026-12-06: the next battle starts about 30 s after Home is seen; the open tournament's trophy is
    that start. Another screen identified meanwhile cancels it, and no trophy tap is sent."""
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._ctx.home_start_delay_sec = 30.0
    _tick_now(collector)
    key, target, due = collector._nav.pending_action
    assert key == "tournament_open" and 25.0 <= due - time.monotonic() <= 30.0 + _CLOCK_EPS
    assert not [c for c in tapper.calls if c["reason"] == "run_flow:tournament_open"]
    sim["screen"] = "tournament_join"  # the person opened the Tournament screen during the wait
    _tick_now(collector)
    assert collector._nav.pending_action is None
    assert not [c for c in tapper.calls if c["reason"] == "run_flow:tournament_open"]


@pytest.mark.parametrize("free_ticket", [False, True])
def test_a_full_entry_from_home_with_and_without_the_free_ticket(tournament_entry, free_ticket):
    """The live flow (2026-12-05): trophy, the free 1 TICKET reveal when shown, the pre-join BATTLE, the Heat dialog's
    BATTLE, then the battle HUD. On f40d8527 nav opened the trophy and then held on the pre-join screen."""
    collector, tapper, store, sim, _frames, _captures, toasts = tournament_entry
    store.activate("farm-default")  # Auto Tournament takes the slot; the tournament profile is saved before the spend
    sim["free_ticket"], sim["after_ticket"] = free_ticket, screens.Screen("battle")
    seen = []
    original_tap = tapper.tap

    def tap(*args, **kwargs):
        snap = store.snapshot()
        seen.append((kwargs.get("reason"), snap["tournament_entry"] is not None, snap["active_id"]))
        return original_tap(*args, **kwargs)

    tapper.tap = tap
    for _ in range(6):
        _tick_now(collector)
    expected = _ENTRY[:1] + (["run_flow:tournament_claim"] if free_ticket else []) + _ENTRY[1:]
    assert [c["reason"] for c in tapper.calls][:len(expected)] == expected
    assert _tourney_reasons(tapper) == expected
    by_reason = {r: (stored, active) for r, stored, active in seen}
    assert by_reason["run_flow:tournament_open"][0] is False
    assert by_reason["run_flow:tournament_join"] == (True, "farm-default")  # entry saved before the join BATTLE
    assert by_reason["run_flow:tournament_heat"] == (True, "tournament")  # profile active before the spend
    assert collector.runs_restarted == 1 and collector.flow_hold_reason is None and not toasts
    assert collector._nav.tournament_entered


@pytest.mark.parametrize("offer", [False, True])
def test_tournament_ticket_popup_holds_captures_and_notifies_once(tournament_entry, tmp_path, offer):
    collector, tapper, _store, sim, frames, captures, toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("unknown", {"tournament_offer": True} if offer else {})
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == _ENTRY
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert collector.runs_restarted == 0
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert (tmp_path / "tournament.png").read_bytes() == frames.frame.tobytes()
    assert len(toasts) == 1 and "saved a reference frame" in toasts[0]
    events = [json.loads(line) for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sum(e["event"] == "tournament_ticket_hold" for e in events) == 1
    # The user dismisses the popup back to the Tournament screens, then Home. No second ticket on this tournament.
    for screen in ("tournament_join", "home", "tournament_board", "tournament_heat"):
        sim["screen"] = screen
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1


def test_a_verified_entry_keeps_the_one_ticket_limit_and_farming_resumes(tournament_entry):
    """A Tournament profile always wants entry: after the run, the same open tournament is not entered again, and the
    next profile runs instead of Home waiting until the tournament closes."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(5):
        _tick_now(collector)
    assert collector.runs_restarted == 1 and len(tapper.calls) == 3
    assert store.snapshot()["tournament_entry"] is not None  # saved before the join tap: a restart keeps the limit
    for _ in range(3):
        sim["screen"] = "home"
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls[3:]]
    assert reasons and all(r == "run_flow:home_battle" for r in reasons)


def test_a_closed_tournament_lifts_the_limit_even_when_run_flow_starts_nothing(tournament_entry, monkeypatch):
    """The closure check runs on the tick's Home read, before any profile or run choice (Sol S1, round 3)."""
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(5):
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
    assert len(tapper.calls) == 3


def test_auto_tournament_enters_an_open_tournament_after_a_farming_run(tournament_entry):
    """The Auto Tournament switch: Farming is active, the tournament is open at Home, so the trophy is tapped."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    store.set_auto_tournament(True)  # already on in the fixture: no new hold
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]


@pytest.mark.parametrize("stored_by", ["earlier_entry", "switch_on", "person_entry"])
def test_a_stored_entry_means_no_trophy_and_no_join(tournament_entry, stored_by):
    """An entry in the store (nav's own, the switch-on hold, or a person entry; a restart reads the same store) means
    no trophy and no join BATTLE: farming runs instead, until a fresh ADB Home reads the tournament closed."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    if stored_by == "earlier_entry":
        assert store.reserve_tournament_entry() is not None
    elif stored_by == "switch_on":
        store.set_auto_tournament(False)
        store.set_auto_tournament(True)
        store.activate("tournament")
    else:
        store.record_tournament_entry()
    collector._nav._tourney_ticket_tried = False  # whatever this session did
    for _ in range(3):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons and all(r == "run_flow:home_battle" for r in reasons)


def test_a_closed_tournament_lifts_the_limit_with_run_flow_off(tournament_entry, monkeypatch):
    """Run Flow switched off in the closed window still sees the closure (Sol S1, round 4)."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    sim["after_ticket"] = screens.Screen("battle")
    for _ in range(5):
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
    assert store.snapshot()["tournament_entry"] is None
    assert len(tapper.calls) == 3


# The fresh ADB reads after nav's trophy tap: 1 the pre-join screen, 2 its join BATTLE tap frame, 3 the Heat dialog,
# 4 the Heat BATTLE tap frame. (the nth read, the tournament taps sent before it)
_ENTRY_READS = [(1, _ENTRY[:1]), (2, _ENTRY[:1]), (3, _ENTRY[:2]), (4, _ENTRY[:2])]
_READ_IDS = ["join_read", "join_tap_frame", "heat_read", "heat_tap_frame"]


def _replace_read(monkeypatch, sim, n: int, replacement) -> dict[str, int]:
    """From the trophy on, the nth fresh read (and every later one) returns `replacement(frame)`."""
    reads = {"n": 0}
    real = screens.identify

    def identify(frame):
        if sim["screen"] in _ENTRY_SCREENS and frame[0, 0, 0] == 1:
            reads["n"] += 1
            if reads["n"] >= n:
                return replacement(frame)
        return real(frame)

    monkeypatch.setattr(screens, "identify", identify)
    return reads


@pytest.mark.parametrize(("n", "sent"), _ENTRY_READS, ids=_READ_IDS)
def test_a_blocked_entry_holds_in_its_own_tick_and_nothing_else_acts(tournament_entry, monkeypatch, n, sent):
    """Home on any entry read holds and saves and notifies in that tick; Home harvest never runs in the gap, and a
    later battle is not credited as a tournament entry when no ticket was sent (Sol S6, round 4)."""
    collector, tapper, store, sim, _frames, captures, toasts = tournament_entry
    harvest = []
    monkeypatch.setattr(collector, "_step_home_ad_gem", lambda *a, **kw: harvest.append(a))
    _tick_now(collector)  # the trophy
    harvest.clear()
    home = _make_home_screen(tournament_open=True)
    _replace_read(monkeypatch, sim, n, lambda _f: home)
    for _ in range(2 if n >= 3 else 1):
        _tick_now(collector)  # the read that refuses the entry
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and len(toasts) == 1 and harvest == []
    for _ in range(2):
        _tick_now(collector)
    assert harvest == [] and [c["reason"] for c in tapper.calls] == sent
    assert store.snapshot()["tournament_entry"] is not None  # the person may enter while it holds
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("battle"))
    _tick_now(collector)
    assert collector.runs_restarted == 0 and not collector._battle_is_tournament
    assert not collector._nav.tournament_ticket_pending


@pytest.mark.parametrize(("n", "sent"), _ENTRY_READS, ids=_READ_IDS)
def test_an_unreadable_entry_read_holds_and_says_no_frame(tournament_entry, monkeypatch, n, sent):
    """A capture that fails on any entry read holds too, consumes the tick and says no frame was saved (Sol S6)."""
    collector, tapper, _store, _sim, frames, captures, toasts = tournament_entry
    harvest = []
    monkeypatch.setattr(collector, "_step_home_ad_gem", lambda *a, **kw: harvest.append(a))
    _tick_now(collector)  # the trophy
    harvest.clear()
    grabs = {"n": 0}
    real_grab = frames.grab_adb

    def fail_grab():
        grabs["n"] += 1
        if grabs["n"] >= n:
            raise RuntimeError("adb socket closed")
        return real_grab()

    monkeypatch.setattr(frames, "grab_adb", fail_grab)
    for _ in range(2 if n >= 3 else 1):
        _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == sent
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert captures == [] and len(toasts) == 1 and "reference frame unavailable" in toasts[0]
    assert harvest == []


@pytest.mark.parametrize(("n", "sent"), _ENTRY_READS, ids=_READ_IDS)
def test_an_ocr_error_on_an_entry_read_still_saves_its_frame(tournament_entry, monkeypatch, n, sent):
    """Capture and foreground passed, only the read failed: that exact frame is saved (Sol S6, round 6)."""
    collector, tapper, _store, sim, frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy

    def ocr_fails(_frame):
        raise TimeoutError("OCR timed out")

    _replace_read(monkeypatch, sim, n, ocr_fails)
    for _ in range(2 if n >= 3 else 1):
        _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == sent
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


def test_a_rejected_join_read_saves_that_read_not_a_later_one(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, _frames, captures, _toasts = tournament_entry
    _tick_now(collector)  # the trophy
    changed = screens.Screen("unknown", {"tournament_offer": True})
    reads = _replace_read(monkeypatch, sim, 2, lambda _f: changed)
    _tick_now(collector)
    assert reads["n"] == 2  # the pre-join read and the join BATTLE's tap-frame read; the hold reads nothing again
    assert len(captures) == 1 and len(tapper.calls) == 1


def test_releasing_a_held_offer_does_not_notify_or_save_it_again(tournament_entry):
    collector, tapper, _store, _sim, _frames, captures, toasts = tournament_entry
    for _ in range(6):
        _tick_now(collector)
    assert len(captures) == 1 and len(toasts) == 1
    collector.unstick()
    for _ in range(3):  # the same offer dialog, now read by the ordinary screen detection (Sol S4)
        _tick_now(collector)
    assert len(captures) == 1 and len(toasts) == 1 and len(tapper.calls) == 3


@pytest.mark.parametrize("tap_frame", ["offer", "leaderboard", "heat_offer", "heat_without_battle"])
def test_a_screen_that_changes_on_a_battle_tap_frame_holds_with_no_tap(tournament_entry, monkeypatch, tap_frame):
    """The screen verified, then its BATTLE tap frame shows something else: hold, save, notify; never loop (Sol S6)."""
    collector, tapper, store, sim, _frames, captures, toasts = tournament_entry
    _tick_now(collector)  # the trophy
    heat = tap_frame.startswith("heat")
    changed = {
        "offer": screens.Screen("unknown", {"tournament_offer": True}),
        "leaderboard": _make_tournament_board(),
        "heat_offer": screens.Screen("unknown", {"tournament_offer": True}),
        "heat_without_battle": screens.Screen("tournament_heat", {}, {}),
    }[tap_frame]
    _replace_read(monkeypatch, sim, 4 if heat else 2, lambda _f: changed)
    for _ in range(4):
        _tick_now(collector)
    assert [tap["reason"] for tap in tapper.calls] == (_ENTRY[:2] if heat else _ENTRY[:1])
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and len(toasts) == 1
    assert store.snapshot()["tournament_entry"] is not None
    sim["screen"] = "home"
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tournament_open=True))
    for _ in range(3):
        _tick_now(collector)
    assert _tourney_reasons(tapper) == (_ENTRY[:2] if heat else _ENTRY[:1])  # held: no trophy loop


def test_the_ticket_hold_saves_its_frame_even_right_after_another_capture(tournament_entry):
    collector, tapper, _store, _sim, frames, captures, toasts = tournament_entry
    collector._nav._last_capture_at = float("inf")  # any rate limit would refuse every save
    for _ in range(6):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == 1 and np.array_equal(captures[0], frames.frame)
    assert "saved a reference frame" in toasts[0]


@pytest.mark.parametrize("release", ["unstick", "harvest_off"])
def test_a_person_can_release_the_ticket_hold(tournament_entry, release, monkeypatch):
    """A dismissed popup holds until the tournament closes; Unstick or Harvesting OFF hands nav back at once."""
    collector, tapper, _store, sim, frames, _captures, _toasts = tournament_entry
    for _ in range(6):
        _tick_now(collector)
    assert collector._nav.tournament_ticket_pending and collector.flow_hold_reason == "tournament_ticket_popup"
    if release == "unstick":
        assert collector.unstick()["outcome"] == "done"
    else:
        collector.stop()
    assert not collector._nav.tournament_ticket_pending and not collector._nav.owns_screen()
    assert collector.flow_hold_reason is None
    assert len(tapper.calls) == 3  # releasing taps nothing
    collector.running = True  # Harvesting back ON (no loop thread here: ticks run by hand, so clear what start() clears)
    collector._stop_event.clear()
    # Home again with the same tournament still open: no second trophy or ticket tap (Sol S1); the next profile may run
    for screen in ("home", "home", "tournament_join", "home"):
        sim["screen"] = screen
        _tick_now(collector)
    assert _tourney_reasons(tapper) == _ENTRY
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
    assert _tourney_reasons(tapper) == _ENTRY


@pytest.mark.parametrize("changed_to", ["offer", "unread_button", "switched_off", "end_stats", "home_bounce"])
def test_tournament_entry_rechecks_the_trophy_result_and_tap_frame(tournament_entry, changed_to):
    collector, tapper, store, sim, frames, _captures, _toasts = tournament_entry
    _tick_now(collector)
    assert len(tapper.calls) == 1 and sim["screen"] == "tournament_join"
    join = _make_tournament_join()
    if changed_to == "switched_off":
        store.set_auto_tournament(False)  # Auto Tournament off between the trophy and the join BATTLE (Sol S3)
    elif changed_to == "offer":
        sim["fresh"]["tournament_join"] = screens.Screen("unknown", {"tournament_offer": True})
    elif changed_to == "end_stats":
        sim["fresh"]["tournament_join"] = screens.Screen("tournament_stats")
    elif changed_to == "home_bounce":
        sim["fresh"]["tournament_join"] = _make_home_screen(tournament_open=True)
    else:
        sim["fresh"]["tournament_join"] = screens.Screen(join.name, dict(join.facts), {"return": join.targets["return"]})
    # Keep the preview readable, even when the verified read loses its button or sees a dialog.
    frames.latest_or_grab = lambda **_kw: (_blank_frame(), "mumu")
    for _ in range(3):
        _tick_now(collector)
    # nav's own pre-join screen with no BATTLE sent (switched off, or no BATTLE read): nav backs out through Return
    if changed_to in ("switched_off", "unread_button"):
        _assert_entered_then_left(tapper)
        assert store.snapshot()["tournament_entry"] is None or changed_to == "switched_off"
    else:
        assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]
    assert "run_flow:tournament_join" not in [c["reason"] for c in tapper.calls]


@pytest.mark.parametrize("auto_home", [True, False])
def test_a_join_refused_by_a_stored_entry_is_left_by_return_whatever_end_stats_home_says(tournament_entry, auto_home):
    """Sol S8 (round 5): nav opened the trophy on a stale view, and the store refuses the reservation: no join BATTLE,
    and nav's own pre-join screen is closed by Return even with End Stats -> Home off."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"]["auto_home"] = auto_home
    entry = store.reserve_tournament_entry()
    collector._nav._tourney_entered_stored = False  # a stale view: the trophy is opened
    collector._nav._sync_tourney_store = lambda _store: None
    for _ in range(3):
        _tick_now(collector)
    _assert_entered_then_left(tapper)
    assert store.snapshot()["tournament_entry"] == entry  # the stored entry is never removed by the refusal


def test_a_refused_join_is_left_in_the_same_tick_and_a_later_screen_is_the_persons(tournament_entry):
    """Audit / Sol S12, S14: the join BATTLE refused on nav's own pre-join screen (Finish & Stop) is followed by Return
    in that tick; a Tournament screen the person opens later, whatever nav read in between, gets no nav tap."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # the verified trophy tap
    collector._cfg["run_rules"]["finish_and_stop"] = True
    _tick_now(collector)  # the slot hold refuses the join BATTLE on nav's own screen, and nav leaves it
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert store.snapshot()["tournament_entry"] is None  # no reservation kept
    sim["screen"] = "home"
    for _ in range(5):
        _tick_now(collector)
    collector._cfg["run_rules"]["finish_and_stop"] = False
    for screen in ("tournament_join", "tournament_ticket", "tournament_heat", "tournament_board"):
        sim["screen"] = screen  # later, the person opens them
        for _ in range(2):
            _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]


@pytest.mark.parametrize("variant", ["auto_battle_off", "scan_queued", "switched_off"])
def test_its_own_join_screen_without_battle_sent_is_left_by_return(tournament_entry, variant):
    """Audit: after nav's trophy tap, the join BATTLE is skipped (Run Flow BATTLE off, a queued scan forcing Home, or
    Auto Tournament off): nav opened that screen, so it leaves by Return, and no reservation is kept."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)
    if variant == "auto_battle_off":
        collector._cfg["run_flow"]["auto_battle"] = False
    elif variant == "scan_queued":
        collector._scanner.queued = True
    else:
        store.set_auto_tournament(False)
    for _ in range(5):
        _tick_now(collector)
    _assert_entered_then_left(tapper)
    if variant != "switched_off":  # (switching off on purpose leaves no hold of its own)
        assert store.snapshot()["tournament_entry"] is None


def test_a_leaderboard_after_the_trophy_is_recorded_left_and_not_reopened(tournament_entry):
    """The trophy opens the leaderboard: the tournament is already entered (by hand). Never its BATTLE: the entry is
    recorded, nav leaves by Return, and farming runs rather than a trophy/Return loop."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    store.activate("farm-default")
    sim["after_trophy"] = "tournament_board"
    for _ in range(12):
        _tick_now(collector)
    _assert_entered_then_left(tapper)
    assert "run_flow:home_battle" in [c["reason"] for c in tapper.calls]
    assert store.snapshot()["tournament_entry"] is not None and collector._nav.tournament_entered


def test_a_leaderboard_after_the_free_ticket_is_recorded_and_left(tournament_entry):
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    sim["free_ticket"] = True
    tapper._on_tap_orig = tapper._on_tap

    def on_tap(rec):
        tapper._on_tap_orig(rec)
        if rec["reason"] == "run_flow:tournament_claim":
            sim["screen"] = "tournament_board"

    tapper._on_tap = on_tap
    for _ in range(4):
        _tick_now(collector)
    assert _tourney_reasons(tapper) == [
        "run_flow:tournament_open", "run_flow:tournament_claim", "run_flow:tournament_board_return"]
    assert store.snapshot()["tournament_entry"] is not None


def test_the_free_claim_only_right_after_nav_s_own_trophy(tournament_entry, monkeypatch):
    """The ticket reveal after nav's join BATTLE (not after its trophy) is not claimed: hold. A reveal seen outside an
    episode is never claimed either."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    tapper._on_tap_orig = tapper._on_tap

    def on_tap(rec):
        tapper._on_tap_orig(rec)
        if rec["reason"] == "run_flow:tournament_join":
            sim["screen"] = "tournament_ticket"

    tapper._on_tap = on_tap
    for _ in range(4):
        _tick_now(collector)
    assert _tourney_reasons(tapper) == _ENTRY[:2]
    assert collector.flow_hold_reason == "tournament_ticket_popup" and len(toasts) == 1


@pytest.mark.parametrize("screen", ["tournament_ticket", "tournament_join", "tournament_heat"])
def test_an_entry_screen_outside_nav_s_episode_gets_no_tap(tournament_entry, screen):
    """The free reveal, the pre-join screen and the Heat dialog are tapped only in nav's own episode, in the tick after
    its own tap; one the person opened (or one seen at startup, or after a battle) is never nav's."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    sim["screen"] = screen
    for _ in range(3):
        _tick_now(collector)
    collector.navigator.on_enter_battle(flow_enabled=True)
    for _ in range(3):
        _tick_now(collector)
    assert tapper.calls == [] and store.snapshot()["tournament_entry"] is None


@pytest.mark.parametrize("why", ["switched_off", "reservation_gone", "finish_and_stop"])
def test_a_refused_heat_battle_holds_with_no_tap_and_keeps_an_entry(tournament_entry, why):
    """The spend tap needs the slot still the tournament's and this entry's own reservation still stored: otherwise no
    Heat BATTLE, a hold (the Heat dialog has no allowlisted way out), and an entry stays stored."""
    collector, tapper, store, _sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    _tick_now(collector)  # join BATTLE (reserved)
    assert [c["reason"] for c in tapper.calls] == _ENTRY[:2]
    if why == "switched_off":
        store.set_auto_tournament(False)
    elif why == "reservation_gone":
        store.release_tournament_entry()
    else:
        collector._cfg["run_rules"]["finish_and_stop"] = True
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == _ENTRY[:2]
    assert collector._nav.tournament_ticket_pending or collector.flow_hold_reason is not None
    assert store.snapshot()["tournament_entry"] is not None
    assert collector.runs_restarted == 0


def test_an_unsaved_person_entry_blocks_the_tournament_until_it_is_saved(tournament_entry, monkeypatch):
    """Sol S24 (round 13): saving the entry for a battle the person started fails: no tournament tap until the save
    goes through on a later tick."""
    collector, tapper, store, sim, _frames, _captures, _toasts = tournament_entry
    nav_ = collector._nav
    nav_._tourney_ticket_profile, nav_._tourney_ticket_held, nav_._tourney_ticket_tried = "tournament", True, False
    real_record = store.record_tournament_entry
    monkeypatch.setattr(store, "record_tournament_entry", lambda: (_ for _ in ()).throw(OSError("disk busy")))
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("battle"))
    _tick_now(collector)  # the person's battle: the save fails
    assert nav_._person_entry_unsaved and not nav_.tournament_enterable
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tournament_open=True))
    sim["screen"] = "home"
    for _ in range(3):
        _tick_now(collector)
    assert _tourney_reasons(tapper) == []
    monkeypatch.setattr(store, "record_tournament_entry", real_record)
    _tick_now(collector)  # the retry saves it
    assert not nav_._person_entry_unsaved and store.snapshot()["tournament_entry"] is not None


@pytest.mark.parametrize("late_after", ["trophy", "join"])
@pytest.mark.parametrize("battle_shown", [True, False])
def test_a_screen_read_long_after_nav_s_tap_is_not_claimed(tournament_entry, late_after, battle_shown):
    """Spend audit: capture fails right after nav's trophy (or join) tap; a screen read minutes later may be the
    person's: no BATTLE, no Return, one notice."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # nav's trophy tap
    if late_after == "join":
        _tick_now(collector)  # nav's join tap
    collector._nav._tourney_tap_at -= 600  # ten minutes of failed captures since
    name = "tournament_heat" if late_after == "join" else "tournament_join"
    if not battle_shown:
        screen = _ENTRY_SCREENS[name]()
        sim["fresh"][name] = screens.Screen(screen.name, dict(screen.facts),
                                            {k: t for k, t in screen.targets.items() if k != "battle"})
    for _ in range(3):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert reasons == (_ENTRY[:2] if late_after == "join" else _ENTRY[:1])
    assert len(toasts) == 1 and "could not check the Tournament screen in time" in toasts[0]


def test_a_newer_entry_cancels_an_older_pending_release(tournament_entry):
    """Sol S25 (round 14): a closed Home's release failed and is still pending when nav reserves the next tournament;
    the late release must not erase that reservation."""
    collector, _tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    nav_ = collector._nav
    nav_._tourney_release_pending = True  # an older closed Home, release not saved yet
    entry = nav_._reserve_tournament_entry(store)
    assert entry is not None
    nav_._sync_tourney_store(store)
    assert store.snapshot()["tournament_entry"] == entry


def test_harvesting_off_on_ends_an_ok_tap_s_return_authorization(tournament_entry):
    """Sol S28 (round 14): nav tapped TOURNAMENT STATS OK, then Harvesting OFF/ON: a board seen next is of unknown
    origin, so no Return."""
    collector, _tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._tourney_ok_tapped = True
    collector._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True, clear_home=True)
    assert collector._nav._tourney_ok_tapped is False


def test_a_restart_during_a_held_entry_sends_no_ticket(tournament_entry, tmp_path, monkeypatch):
    """Spend audit / Sol S24 (round 14): nav's entry is held (the pre-join read showed an offer), the person may enter
    from it, and Tower Pilot restarts before it sees the battle: the saved entry still blocks every entry afterwards."""
    collector, tapper, store, sim, frames, _captures, _toasts = tournament_entry
    sim["fresh"]["tournament_join"] = screens.Screen("unknown", {"tournament_offer": True})
    _tick_now(collector)  # trophy
    _tick_now(collector)  # the pre-join read is an offer dialog: entry held
    assert collector._nav.tournament_ticket_pending
    assert store.snapshot()["tournament_entry"] is not None
    # restart: a fresh collector on the same store; the pre-join screen now offers BATTLE again
    sim["fresh"], sim["screen"] = {}, "home"
    restarted = GemCollector(
        frames, collector._cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events2.jsonl"),
    )
    restarted.running = True
    for _ in range(4):
        _tick_now(restarted)
    assert _tourney_reasons(tapper) == ["run_flow:tournament_open"]


def test_a_capture_that_stalls_past_the_window_sends_no_battle(tournament_entry, monkeypatch):
    """Sol S29 (round 15): the pre-join read starts in time, but the join BATTLE's tap frame comes back after the
    window: no BATTLE (and the Return is refused too), one notice."""
    collector, tapper, store, _sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    nav_ = collector._nav
    join = _make_tournament_join()
    calls = {"n": 0}

    def identify(_frame):
        calls["n"] += 1
        if calls["n"] == 2:  # the join BATTLE's tap frame: the capture stalled for ten minutes
            nav_._tourney_tap_at -= 600
        return join

    monkeypatch.setattr(screens, "identify", identify)
    _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert not [r for r in reasons if r in ("run_flow:tournament_join", "run_flow:tournament_board_return")]
    assert len(toasts) == 1
    assert store.snapshot()["tournament_entry"] is None  # nothing reserved for a tap that never went out


def test_run_flow_off_ends_the_after_run_return_proofs(tournament_entry):
    """Sol S30 (round 15): nav tapped TOURNAMENT STATS OK, then Run Flow is turned off: nothing is watched, so a board
    seen after it is back on is of unknown origin."""
    collector, _tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._nav._tourney_ok_tapped, collector._nav._home_since_battle = True, False
    for key in ("auto_home", "auto_battle", "auto_retry", "auto_resume"):
        collector._cfg["run_flow"][key] = False
    _tick_now(collector)
    assert collector._nav._tourney_ok_tapped is False and collector._nav._home_since_battle is None


def test_the_same_tick_return_needs_the_same_screen_on_its_tap_frame(tournament_entry, monkeypatch):
    """Sol S19: the Return tap's fresh frame shows another Tournament screen than the one nav opened: no tap, one
    notice."""
    collector, tapper, _store, _sim, _frames, _captures, toasts = tournament_entry
    _tick_now(collector)  # trophy
    collector._cfg["run_rules"]["finish_and_stop"] = True  # the join BATTLE will be refused
    join, other = _make_tournament_join(), _make_tournament_board()
    reads = iter([join, join])  # the episode read and the join BATTLE's tap frame; then the Return's frame
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]
    assert toasts == ["Tower Pilot opened a Tournament screen and could not leave it. Tap Return To Game."]


@pytest.mark.parametrize("tap_frame_id", ["QWERTYUIOPASDFGH", None])
def test_the_leaderboard_return_is_bound_to_the_board_read_after_the_trophy(tournament_entry, monkeypatch, tap_frame_id):
    """Sol S19 (round 10): nav read leaderboard A after its trophy; the Return's frame shows B (or no ID read): no
    Return on it, one notice."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    sim["after_trophy"] = "tournament_board"
    _tick_now(collector)  # trophy
    first, other = _make_tournament_board(), _make_tournament_board()
    first.facts["tournament_id"] = "FEEHFIEUCHVTSFDR"
    other.facts["tournament_id"] = tap_frame_id
    reads = iter([first])  # the episode's fresh read; every later frame shows the other board
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, other))
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open"]
    assert toasts == ["Tower Pilot opened a Tournament screen and could not leave it. Tap Return To Game."]


def test_an_unidentified_read_does_not_use_up_the_check_after_nav_s_own_return(tournament_entry, monkeypatch):
    """Sol S20 (round 10): the first read after nav's own Return is unidentified; the screen is still up later: one
    notice."""
    collector, tapper, _store, sim, frames, _captures, toasts = tournament_entry
    tapper._on_tap = lambda rec: sim.update(screen="tournament_join") if rec["reason"] == "run_flow:tournament_open" else None
    _tick_now(collector)
    collector._cfg["run_rules"]["finish_and_stop"] = True
    _tick_now(collector)  # the join BATTLE refused, Return sent; the game ignores it
    join = _make_tournament_join()
    reads = iter([screens.Screen("unknown")])
    monkeypatch.setattr(screens, "identify", lambda frame: next(reads, join))
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert toasts == ["Tower Pilot opened a Tournament screen and could not leave it. Tap Return To Game."]


def test_a_closed_home_ends_the_wait_after_leaving_its_screen_with_no_entry_saved(tournament_entry, monkeypatch):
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
def test_an_unconfirmed_trophy_tap_claims_no_screen(tournament_entry, monkeypatch, landed):
    """Sol S22 (round 11) / audit: the trophy's ADB send is unconfirmed. Whether the pre-join screen opened from it or
    the person opens it afterwards, it is not nav's: no BATTLE, no Return, one notice."""
    collector, tapper, store, sim, _frames, _captures, toasts = tournament_entry
    original_tap = tapper.tap

    def dispatch(*args, **kwargs):
        if kwargs.get("reason") == "run_flow:tournament_open":
            if landed:
                original_tap(*args, **kwargs)  # the screen opens
            raise TapRefused("Trophy tap delivered without confirmation", sent=True)
        return original_tap(*args, **kwargs)

    monkeypatch.setattr(tapper, "tap", dispatch)
    _tick_now(collector)
    sim["screen"] = "tournament_join"  # opened by that tap, or by the person
    for _ in range(4):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert not [r for r in reasons if r in ("run_flow:tournament_join", "run_flow:tournament_board_return")]
    assert store.snapshot()["tournament_entry"] is None
    assert len(toasts) == 1 and "may not have gone through" in toasts[0]


def test_a_battle_the_person_starts_during_a_held_entry_blocks_the_tournament(tournament_entry, monkeypatch):
    """Audits (ticket): nav's entry held, and the person starts a battle (in that tournament or, after a rollover, a
    later one): an entry is stored, so no join BATTLE goes out until a closed Home."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    nav_ = collector._nav
    nav_._tourney_ticket_profile, nav_._tourney_ticket_held, nav_._tourney_ticket_tried = "tournament", True, False
    monkeypatch.setattr(screens, "identify", lambda _f: screens.Screen("battle"))
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"] is not None
    assert store.reserve_tournament_entry() is None
    assert _tourney_reasons(tapper) == []


def test_a_return_that_leaves_the_screen_up_is_notified_once(tournament_entry, monkeypatch):
    """Sol S20: the own-screen Return went out but the screen is still there: one notice, no second Return."""
    collector, tapper, _store, sim, _frames, _captures, toasts = tournament_entry
    tapper._on_tap = lambda rec: sim.update(screen="tournament_join") if rec["reason"] == "run_flow:tournament_open" else None
    _tick_now(collector)
    collector._cfg["run_rules"]["finish_and_stop"] = True
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_open", "run_flow:tournament_board_return"]
    assert toasts == ["Tower Pilot opened a Tournament screen and could not leave it. Tap Return To Game."]


def test_a_stored_entry_still_sends_run_ends_home_so_its_closure_is_seen(tournament_entry, monkeypatch):
    """Audit (blocker): with Auto Retry on, an entry only a closed Home releases does not turn every run end into
    RETRY; the run end goes Home, where the closed tournament releases it."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    collector._cfg["run_flow"]["auto_retry"] = True
    store.activate("farm-default")
    assert store.reserve_tournament_entry() is not None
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


def test_each_entry_step_is_sent_in_the_tick_that_verified_its_screen(tournament_entry):
    """No countdown between a step's read and its tap: nothing can change the screen in between (Sol S2)."""
    collector, tapper, _store, _sim, _frames, _captures, _toasts = tournament_entry
    _tick_now(collector)  # send the trophy
    collector.navigator._ctx.delay_sec = (1.0, 1.0)
    _tick_now(collector)  # verify the pre-join screen and send its BATTLE, re-read on its own tap frame
    assert collector.navigator.pending_action is None
    _tick_now(collector)  # verify the Heat dialog and send its BATTLE
    assert collector.navigator.pending_action is None
    assert [tap["reason"] for tap in tapper.calls] == _ENTRY


def test_a_stored_entry_clears_on_a_closed_home(tournament_entry, monkeypatch):
    """Sol S4 (round 4): an entry is released by a verified closed Home (BATTLE off: nothing else would read Home)."""
    collector, _tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    assert store.reserve_tournament_entry() is not None
    collector._cfg["run_flow"]["auto_battle"] = False
    closed = _make_home_screen(tournament_open=False)
    closed.facts["tournament_closed"] = True
    monkeypatch.setattr(screens, "identify", lambda frame: closed)
    _tick_now(collector)
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"] is None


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


def test_no_join_tap_when_the_entry_cannot_be_saved(tournament_entry, monkeypatch):
    """Sol S1 / S2: an unsaved (or unreadable) entry limit never reads as "not entered": no join BATTLE, and nav's own
    pre-join screen is left by Return."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry

    def unreadable(*_a):
        raise OSError("profile store unreadable")

    monkeypatch.setattr(store, "reserve_tournament_entry", unreadable)
    for _ in range(3):
        _tick_now(collector)
    reasons = [c["reason"] for c in tapper.calls]
    assert "run_flow:tournament_join" not in reasons and "run_flow:tournament_heat" not in reasons
    _assert_entered_then_left(tapper)


def test_an_unsent_join_tap_removes_its_own_reservation(tournament_entry, monkeypatch):
    """A join BATTLE the tapper refused before sending: nothing was entered, so its reservation is removed."""
    collector, tapper, store, _sim, _frames, _captures, _toasts = tournament_entry
    original_tap = tapper.tap

    def refuse_join(*args, **kwargs):
        if kwargs.get("reason") == "run_flow:tournament_join":
            raise TapRefused("allow_taps is disabled")
        return original_tap(*args, **kwargs)

    monkeypatch.setattr(tapper, "tap", refuse_join)
    _tick_now(collector)
    _tick_now(collector)
    assert store.snapshot()["tournament_entry"] is None
    assert "run_flow:tournament_heat" not in [c["reason"] for c in tapper.calls]


def test_dry_run_trophy_cannot_authorize_a_ticket(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, _frames, _captures, _toasts = tournament_entry
    original_tap = tapper.tap
    monkeypatch.setattr(tapper, "tap", lambda _serial, x, y, **_kw: {"x": x, "y": y, "dry_run": True, "dispatched": False})
    _tick_now(collector)
    assert not tapper.calls
    sim["screen"] = "tournament_join"  # the user opened it
    monkeypatch.setattr(tapper, "tap", original_tap)
    _tick_now(collector)
    assert not tapper.calls


def test_unconfirmed_heat_dispatch_holds_without_resending(tournament_entry, monkeypatch):
    collector, tapper, _store, _sim, _frames, captures, toasts = tournament_entry
    original_tap = tapper.tap

    def dispatch(*args, **kwargs):
        result = original_tap(*args, **kwargs)
        if result["reason"] == "run_flow:tournament_heat":
            raise TapRefused("Ticket tap delivered without confirmation", sent=True)
        return result

    monkeypatch.setattr(tapper, "tap", dispatch)
    for _ in range(6):
        _tick_now(collector)
    assert len(tapper.calls) == 3
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(captures) == len(toasts) == 1


@pytest.mark.parametrize("step", ["run_flow:tournament_join", "run_flow:tournament_claim"])
def test_an_unconfirmed_entry_step_holds_and_keeps_the_entry(tournament_entry, monkeypatch, step):
    """Sol round 1 S1: the join BATTLE's (or the free CLAIM's) send is unconfirmed. If it never arrived, the Heat dialog
    or pre-join screen read next may be the person's, so nav taps nothing more: it holds, notifies once, and the entry
    stays stored (it may have been spent)."""
    collector, tapper, store, sim, _frames, _captures, toasts = tournament_entry
    sim["free_ticket"], sim["after_ticket"] = step == "run_flow:tournament_claim", screens.Screen("battle")
    original_tap = tapper.tap

    def dispatch(*args, **kwargs):
        result = original_tap(*args, **kwargs)
        if result["reason"] == step:
            raise TapRefused("Tap delivered without confirmation", sent=True)
        return result

    monkeypatch.setattr(tapper, "tap", dispatch)
    for _ in range(5):
        _tick_now(collector)
    reasons = _tourney_reasons(tapper)
    assert reasons[-1] == step and "run_flow:tournament_heat" not in reasons
    assert collector.flow_hold_reason == "tournament_ticket_popup" and len(toasts) == 1
    assert store.snapshot()["tournament_entry"] is not None and collector.runs_restarted == 0


def test_tournament_ticket_waits_for_the_verified_hud_even_on_a_battle_preview(tournament_entry, monkeypatch):
    collector, tapper, _store, sim, frames, _captures, _toasts = tournament_entry
    for _ in range(3):
        _tick_now(collector)
    monkeypatch.setattr(detectors, "side_menu_state", lambda *_a, **_kw: "closed")
    monkeypatch.setattr(frames, "latest_or_grab", lambda **_kw: (_blank_frame(), "mumu"))
    monkeypatch.setattr(detectors, "read_wave_reading", lambda _f: (None, False))
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda _f: {})
    _tick_now(collector)
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    assert len(tapper.calls) == 3 and collector.runs_restarted == 0
    offer = sim["after_ticket"]
    adb_identify = screens.identify

    def preview_battle_adb_offer(frame):  # the preview (blank) reads battle; the ADB grab (marked) still the popup
        return screens.Screen("battle") if frame[0, 0, 0] == 0 else offer

    monkeypatch.setattr(screens, "identify", preview_battle_adb_offer)
    _tick_now(collector)
    assert len(tapper.calls) == 3 and collector.runs_restarted == 0
    assert collector.flow_hold_reason == "tournament_ticket_popup"
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen("battle") if frame[0, 0, 0] == 1 else adb_identify(frame))
    _tick_now(collector)
    assert len(tapper.calls) == 3 and collector.runs_restarted == 1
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
def test_tournament_stats_ok_then_the_leaderboard_return_bar_reach_home(
    tmp_path: Path, monkeypatch, auto_home, tournament_capture_dir,
):
    """A finished tournament: TOURNAMENT STATS' OK opens the leaderboard, whose return bar goes Home (End Stats -> Home).
    Its frame is kept once (its tier, wave and coins are not read yet)."""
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
    if os.name == "nt":  # the handle-verified reference writer is Windows-only; with Run Flow off nav reads no screen
        assert len(list(tournament_capture_dir.glob("*.png"))) == (1 if auto_home else 0)


def test_the_board_at_the_top_prize_after_ok_is_read_and_left_by_its_return_bar(tmp_path: Path, monkeypatch):
    """Live 2026-12-08 23:26: after OK the board at rank 1 (no Next Prize column) read as unknown and nav held. The
    real classifier, fed that board's OCR, now reads it and nav leaves by the return bar alone."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    sim = {"screen": "tournament_stats"}
    ok = screens.Target("ok", screens.REF_TOURNEY_STATS_OK, "OK", ("home", "tournament_board"))
    rank_list = "Platinum League Try again to improve your position and win better prizes Rank Name Wave 2 Recure 1750"
    foot = "BATTLE Time left to join: 17h 32m Tournament ID\x07. RSUFSEVRWVUVSCRS"
    reads = {  # real OCR of the evidence frames, keyed by crop size (frames are never committed: CLAUDE.md rule 5)
        (screens.REF_SCREEN_HEADER[3], screens.REF_SCREEN_HEADER[2]): "TOURNAMENT",
        (screens.REF_BATTLE_RETURN_BAR[3], screens.REF_BATTLE_RETURN_BAR[2]): "Tap To Return To Game",
        (screens.REF_TOURNEY_BOARD_BODY[3], screens.REF_TOURNEY_BOARD_BODY[2]):
            rank_list + " Current Prize Rank 1 View all Gems 425 rizes A Stones 180 " + foot,
        (screens.REF_TOURNEY_BOARD_LIST[3], screens.REF_TOURNEY_BOARD_LIST[2]): rank_list,
        (screens.REF_TOURNEY_BOARD_FOOT[3], screens.REF_TOURNEY_BOARD_FOOT[2]): foot,
        (screens.REF_TOURNEY_PRIZE_CURRENT[3], screens.REF_TOURNEY_PRIZE_CURRENT[2]): "Current Prize Rank 1 Gems 425 A Stones 180",
        (screens.REF_TOURNEY_PRIZE_BUTTON[3], screens.REF_TOURNEY_PRIZE_BUTTON[2]): "View all rizes",
        (screens.REF_TOURNEY_BOARD_BATTLE[3], screens.REF_TOURNEY_BOARD_BATTLE[2]): "BATTLE",
    }
    real_identify = screens.identify

    def fake_identify(_frame):
        if sim["screen"] == "tournament_stats":
            return screens.Screen("tournament_stats", {}, {"ok": ok})
        if sim["screen"] == "tournament_board":
            board = np.zeros((2560, 1080, 3), dtype=np.uint8)
            return real_identify(board, ocr_fn=lambda crops: [reads.get(c.shape[:2], "") for c in crops])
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
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_stats_ok", "run_flow:tournament_board_return"]
    assert sim["screen"] == "home" and collector.navigator.step_failures == 0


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


def _make_prize_screen(tournament_id: str = "FEEHFIEUCHVTSFDR") -> screens.Screen:
    claim = screens.Target("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM", ("tournament_board", "home"))
    return screens.Screen("tournament_prize", {"tournament_id": tournament_id}, {"claim": claim})


def _prize_collector(tmp_path: Path, monkeypatch, identify, on_tap, *, auto_home: bool = True, auto_battle: bool = False):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": auto_home, "auto_battle": auto_battle, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    monkeypatch.setattr(screens, "identify", identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    toasts: list[str] = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        on_notify=lambda m, _t: toasts.append(m), profile_store=store,
        telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )
    collector.running = True
    collector.navigator.on_enter_battle(flow_enabled=True)  # a tournament run just ended
    return collector, tapper, toasts


def _events(tmp_path: Path) -> list[str]:
    return [json.loads(line)["event"] for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("after_claim", ["tournament_board", "home"])
def test_a_finished_tournaments_prize_is_claimed_once_then_the_board_goes_home(tmp_path: Path, monkeypatch, tournament_capture_dir, after_claim):
    """Prize screen -> CLAIM (verified on a fresh frame: the board without its prize, or Home) -> Return bar -> Home."""
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    sim = {"screen": "prize"}

    def identify(_frame):
        if sim["screen"] == "prize":
            return _make_prize_screen()
        if sim["screen"] == "tournament_board":
            return screens.Screen("tournament_board", {}, {"return": bar})
        return _make_home_screen()

    def on_tap(rec):
        if sim["screen"] == "prize" and _point_in_rect(rec["x"], rec["y"], screens.REF_TOURNEY_PRIZE_CLAIM):
            sim["screen"] = after_claim
        elif sim["screen"] == "tournament_board" and _point_in_rect(rec["x"], rec["y"], screens.REF_BATTLE_RETURN_BAR):
            sim["screen"] = "home"
        else:
            raise AssertionError(f"Unexpected tap {rec}")

    collector, tapper, toasts = _prize_collector(tmp_path, monkeypatch, identify, on_tap)
    for _ in range(5):
        _tick_now(collector)
    expected = ["run_flow:tournament_prize_claim"]
    if after_claim == "tournament_board":
        expected.append("run_flow:tournament_board_return")
    assert [c["reason"] for c in tapper.calls] == expected
    assert sim["screen"] == "home"
    assert toasts == [] and collector.flow_hold_reason is None
    assert _events(tmp_path).count("tournament_prize_claimed") == 1
    assert collector.navigator.step_failures == 0


@pytest.mark.parametrize("after_claim", ["prize", "unknown", "offer", "unread"])
def test_a_prize_claim_that_does_not_verify_holds_with_no_further_tap(tmp_path: Path, monkeypatch, tournament_capture_dir, after_claim):
    """The CLAIM's result is read fresh for up to three scans: still the prize, an unknown screen (a reward reveal), an
    offer, or nothing readable means a hard hold there, the frame saved and one notice; nothing is tapped after it, not
    even the leaderboard's Return bar, until the person releases it (here: a new battle)."""
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    sim = {"screen": "prize", "id": "FEEHFIEUCHVTSFDR"}

    def identify(_frame):
        if sim["screen"] == "prize":
            return _make_prize_screen(sim["id"])
        if sim["screen"] == "unread":
            raise RuntimeError("ocr down")
        if sim["screen"] == "board":
            return screens.Screen("tournament_board", {}, {"return": bar})
        return screens.Screen("unknown", {"tournament_offer": True} if sim["screen"] == "offer" else {}, {})

    def on_tap(rec):
        assert sim["screen"] == "prize" and _point_in_rect(rec["x"], rec["y"], screens.REF_TOURNEY_PRIZE_CLAIM)
        sim["screen"] = after_claim

    collector, tapper, toasts = _prize_collector(tmp_path, monkeypatch, identify, on_tap)
    collector.navigator._tourney_offer_notified = True  # an earlier offer's notice never silences this attempt's
    for _ in range(8):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"]
    assert collector.flow_hold_reason == "nav_verify_failed"
    assert len(toasts) == 1 and ("Tournament leaderboard" if after_claim == "offer" else "could not confirm") in toasts[0]
    events = _events(tmp_path)
    assert events.count("tournament_prize_unverified") == 1 and "tournament_prize_claimed" not in events
    if os.name == "nt":  # the handle-verified reference writer is Windows-only
        assert len(list(tournament_capture_dir.glob("*.png"))) >= 1
    # An offer shows during the hold (one notice per attempt), then the person closes whatever showed: the
    # leaderboard after a run, still held, so no Return tap
    for screen in ("offer", "board", "board", "board"):
        sim["screen"] = screen
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"] and len(toasts) == 1
    # A battle (here a stale preview's) releases the hold but never re-arms this tournament's CLAIM
    sim["screen"] = "prize"
    collector.navigator.on_enter_battle(flow_enabled=True)
    for _ in range(2):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"]
    # The next finished tournament's prize (a new Tournament ID) is claimed
    sim["id"] = "NEXTTOURNEY01"
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"] * 2


def test_tournament_stats_ok_onto_a_prize_claims_it_and_goes_home(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """TOURNAMENT STATS OK -> the prize screen is a verified step (even after two earlier failed steps) -> CLAIM ->
    the leaderboard -> Return -> Home."""
    ok = screens.Target("ok", screens.REF_TOURNEY_STATS_OK, "OK", ("home", "tournament_board", "tournament_prize"))
    bar = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("home",))
    sim = {"screen": "stats"}

    def identify(_frame):
        return {
            "stats": lambda: screens.Screen("tournament_stats", {}, {"ok": ok}),
            "prize": _make_prize_screen,
            "board": lambda: screens.Screen("tournament_board", {}, {"return": bar}),
        }.get(sim["screen"], _make_home_screen)()

    def on_tap(rec):
        pt = (rec["x"], rec["y"])
        nxt = {("stats", "ok"): "prize", ("prize", "claim"): "board", ("board", "return"): "home"}
        rects = {"ok": screens.REF_TOURNEY_STATS_OK, "claim": screens.REF_TOURNEY_PRIZE_CLAIM,
                 "return": screens.REF_BATTLE_RETURN_BAR}
        hit = [name for name, rect in rects.items() if (sim["screen"], name) in nxt and _point_in_rect(*pt, rect)]
        assert len(hit) == 1, f"Unexpected tap {rec} on {sim['screen']}"
        sim["screen"] = nxt[(sim["screen"], hit[0])]

    collector, tapper, toasts = _prize_collector(tmp_path, monkeypatch, identify, on_tap)
    collector.navigator.step_failures = 2
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == [
        "run_flow:tournament_stats_ok", "run_flow:tournament_prize_claim", "run_flow:tournament_board_return",
    ]
    assert sim["screen"] == "home" and toasts == [] and collector.flow_hold_reason is None


def test_the_prize_claim_rereads_its_tap_frame(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """The preview read the prize screen, the fresh ADB tap frame reads an offer over it: no tap."""
    reads = iter([_make_prize_screen(), screens.Screen("unknown", {"tournament_offer": True}, {})])
    collector, tapper, _toasts = _prize_collector(
        tmp_path, monkeypatch, lambda _f: next(reads, screens.Screen("unknown", {}, {})), lambda rec: None,
    )
    _tick_now(collector)
    assert tapper.calls == []


def test_end_stats_home_off_leaves_the_prize_to_the_person(tmp_path: Path, monkeypatch, tournament_capture_dir):
    collector, tapper, toasts = _prize_collector(
        tmp_path, monkeypatch, lambda _f: _make_prize_screen(), lambda rec: None, auto_home=False, auto_battle=True,
    )
    for _ in range(3):
        _tick_now(collector)
    assert tapper.calls == []
    assert len(toasts) == 1 and "prize is ready to claim" in toasts[0]


def test_a_prize_opened_by_the_entry_trophy_is_claimed_then_the_entry_starts_over(tournament_entry, monkeypatch):
    """Home -> trophy -> a finished tournament's prize (no ticket at stake: no hold) -> CLAIM -> the board nav's trophy
    opened -> Return -> Home -> trophy -> the new tournament's pre-join screen -> BATTLE -> Heat BATTLE."""
    collector, tapper, _store, _sim, _frames, _captures, toasts = tournament_entry
    sim = {"screen": "home", "claimed": False}

    def identify(_frame):
        if sim["screen"] == "home":
            return _make_home_screen(tournament_open=True)
        if sim["screen"] == "prize":
            return _make_prize_screen()
        if sim["screen"] == "board":
            return _make_tournament_board()
        if sim["screen"] == "join":
            return _make_tournament_join()
        if sim["screen"] == "heat":
            return _make_tournament_heat()
        return screens.Screen("battle", {"menu_state": "closed"})

    def on_tap(rec):
        pt = (rec["x"], rec["y"])
        if sim["screen"] == "home" and _point_in_rect(*pt, screens.REF_HOME_DEFAULT_TROPHY):
            sim["screen"] = "join" if sim["claimed"] else "prize"
        elif sim["screen"] == "prize" and _point_in_rect(*pt, screens.REF_TOURNEY_PRIZE_CLAIM):
            sim["screen"], sim["claimed"] = "board", True
        elif sim["screen"] == "board" and _point_in_rect(*pt, screens.REF_BATTLE_RETURN_BAR):
            sim["screen"] = "home"
        elif sim["screen"] == "join" and _point_in_rect(*pt, screens.REF_TOURNEY_JOIN_BATTLE):
            sim["screen"] = "heat"
        elif sim["screen"] == "heat" and _point_in_rect(*pt, screens.REF_TOURNEY_HEAT_BATTLE):
            sim["screen"] = "battle"
        else:
            raise AssertionError(f"Unexpected tap {rec} on {sim['screen']}")

    monkeypatch.setattr(screens, "identify", identify)
    tapper._on_tap = on_tap
    for _ in range(12):
        _tick_now(collector)
        if sim["screen"] == "battle":
            break
    assert [c["reason"] for c in tapper.calls] == [
        "run_flow:tournament_open", "run_flow:tournament_prize_claim", "run_flow:tournament_board_return",
        "run_flow:tournament_open", "run_flow:tournament_join", "run_flow:tournament_heat",
    ]
    assert sim["screen"] == "battle" and toasts == []


def test_a_queued_scan_waits_for_the_prize_claims_result(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """CLAIM lands on Home and a scan is queued: the CLAIM's fresh read settles first; the scan starts after."""
    sim = {"screen": "prize"}
    collector, tapper, _toasts = _prize_collector(
        tmp_path, monkeypatch,
        lambda _f: _make_prize_screen() if sim["screen"] == "prize" else _make_home_screen(),
        lambda rec: sim.update(screen="home"),
    )
    _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"]
    assert collector.navigator.prize_claim_pending
    collector._scanner.queued = True
    _tick_now(collector)
    assert not collector._scanner.running and not collector.navigator.prize_claim_pending
    assert _events(tmp_path).count("tournament_prize_claimed") == 1


def test_a_run_flow_change_keeps_the_claims_pending_result(tmp_path: Path, monkeypatch, tournament_capture_dir):
    """Turning on another Run Flow option while the CLAIM's result is unread does not drop that read."""
    sim = {"screen": "prize"}
    collector, tapper, _toasts = _prize_collector(
        tmp_path, monkeypatch,
        lambda _f: _make_prize_screen() if sim["screen"] == "prize" else screens.Screen("unknown", {}, {}),
        lambda rec: sim.update(screen="reveal"),
    )
    _tick_now(collector)
    assert collector.navigator.prize_claim_pending
    cfg = copy.deepcopy(collector._cfg)
    cfg["run_flow"]["auto_retry"] = True
    collector.reconfigure(cfg)
    assert collector.navigator.prize_claim_pending
    for _ in range(4):
        _tick_now(collector)
    assert collector.flow_hold_reason == "nav_verify_failed"
    assert [c["reason"] for c in tapper.calls] == ["run_flow:tournament_prize_claim"]


def _make_event_boost_offer() -> screens.Screen:
    close = screens.Target("close", screens.REF_EVENT_BOOST_X, "X", ("home",))
    return screens.Screen("event_boost_offer", {"title": "Supercharge your rewards!", "panel": "EVENT BOOST"}, {"close": close})


def _event_boost_collector(tmp_path: Path, monkeypatch, sim: dict[str, Any], *, closes: bool):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")
    monkeypatch.setattr(screens, "identify", lambda _f: _make_event_boost_offer() if sim["screen"] == "offer" else _make_home_screen())
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])

    def on_tap(rec):
        # Only the X: the price button (about 825, 1570) or anywhere else on the dialog fails the test
        assert sim["screen"] == "offer" and _point_in_rect(rec["x"], rec["y"], screens.REF_EVENT_BOOST_X), rec
        if closes:
            sim["screen"] = "home"

    toasts: list[str] = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store,
        on_notify=lambda m, _t: toasts.append(m),
    )
    collector.running = True
    return collector, tapper, toasts


def test_the_event_boost_offer_over_home_is_closed_by_its_x(tmp_path: Path, monkeypatch):
    sim = {"screen": "offer"}
    collector, tapper, toasts = _event_boost_collector(tmp_path, monkeypatch, sim, closes=True)
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:event_boost_close"]
    assert sim["screen"] == "home" and collector.navigator.current_screen == "home"
    assert collector.navigator.step_failures == 0  # the post-condition (Home) held
    assert toasts == []


def test_an_event_boost_offer_that_stays_gets_three_taps_then_the_post_condition_hold(tmp_path: Path, monkeypatch):
    sim = {"screen": "offer"}
    collector, tapper, toasts = _event_boost_collector(tmp_path, monkeypatch, sim, closes=False)
    for _ in range(10):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:event_boost_close"] * 3
    assert collector.navigator.nav_state == "holding (nav failed 3x on event_boost_offer)"
    assert len(toasts) == 1 and "event_boost_offer" in toasts[0]


def test_unread_frames_between_x_taps_do_not_extend_the_bound(tmp_path: Path, monkeypatch):
    sim = {"screen": "offer"}
    collector, tapper, _toasts = _event_boost_collector(tmp_path, monkeypatch, sim, closes=False)
    reads = iter(["offer", "offer", "unknown"] * 20)  # nav read, its tap frame, then an unread frame
    real = screens.identify

    def flaky(frame):
        return screens.Screen("unknown", {}, {}) if next(reads) == "unknown" else real(frame)

    monkeypatch.setattr(screens, "identify", flaky)
    for _ in range(20):
        _tick_now(collector)
    assert 1 <= len(tapper.calls) <= 3


def _make_update_popup() -> screens.Screen:
    close = screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "X", ("home",))
    return screens.Screen(
        "update_available",
        {"title": "UPDATE AVAILABLE", "body": "A new version of the game is available!", "button": "PLAY STORE",
         "home_button": "BATTLE"},
        {"close": close},
    )


def _update_popup_collector(tmp_path: Path, monkeypatch, sim: dict[str, Any], *, closes: bool, flow_on: bool = True):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": flow_on, "auto_battle": False, "auto_retry": False, "auto_resume": False}
    # The dialog's pixel layout is on the frame exactly while the sim shows it (the test frame itself is blank)
    monkeypatch.setattr(screens, "update_available_layout", lambda _f: sim["screen"] in ("update", "layout_only"))
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    log_path = tmp_path / "events.jsonl"
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")

    def fake_identify(_f):
        if sim["screen"] == "update":
            return _make_update_popup()
        if sim["screen"] == "game_stats":
            return screens.Screen(
                "game_stats",
                {"has_retry": True},
                {"home": screens.Target("home", screens.REF_STATS_DEFAULT_HOME, "HOME", ("home",))},
            )
        if sim["screen"] == "unknown":
            return screens.Screen("unknown", {}, {})
        if sim["screen"] == "layout_only":  # the layout matched, but the read is another dialog
            return _make_event_boost_offer()
        if sim["screen"] == "ocr_fail":
            raise RuntimeError("OCR down")
        return _make_home_screen()

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])

    def on_tap(rec):
        if sim["screen"] == "game_stats":
            assert _point_in_rect(rec["x"], rec["y"], screens.REF_STATS_DEFAULT_HOME), rec
            sim["screen"] = "update"
            return
        # Only the X: PLAY STORE or anywhere else on the dialog fails the test
        assert sim["screen"] == "update" and _point_in_rect(rec["x"], rec["y"], screens.REF_UPDATE_AVAILABLE_X), rec
        assert not _point_in_rect(rec["x"], rec["y"], screens.REF_UPDATE_AVAILABLE_BUTTON), rec
        if closes:
            sim["screen"] = "home"

    toasts: list[str] = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store,
        telemetry=Telemetry(event_log_path=log_path), on_notify=lambda m, _t: toasts.append(m),
    )
    collector.running = True
    return collector, tapper, toasts, log_path


def _read_events(log_path: Path) -> list[str]:
    if not log_path.exists():
        return []
    return [json.loads(line)["event"] for line in log_path.read_text(encoding="utf-8").splitlines()]


def test_update_popup_over_home_is_closed_by_its_x(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True)
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert sim["screen"] == "home" and collector.navigator.current_screen == "home"
    assert collector.navigator.step_failures == 0
    assert toasts == []
    events = _read_events(log_path)
    assert "update_available_detected" in events
    assert "tap_sent" in events
    assert events.count("update_available_closed") == 1


def test_update_popup_repeat_opens_log_each_close_and_reset_failures(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True)
    for _ in range(4):
        _tick_now(collector)
    assert sim["screen"] == "home" and collector.navigator.step_failures == 0
    # Popup reappears in a later episode: fresh 3-tap budget and a second logged close
    sim["screen"] = "update"
    for _ in range(4):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"] * 2
    assert sim["screen"] == "home" and collector.navigator.step_failures == 0
    assert toasts == []
    assert _read_events(log_path).count("update_available_closed") == 2


def test_update_popup_after_end_stats_home_closes_and_recovers(tmp_path: Path, monkeypatch):
    sim = {"screen": "game_stats"}
    collector, tapper, toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True)
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home", "run_flow:update_available_close"]
    assert sim["screen"] == "home" and collector.navigator.current_screen == "home"
    assert collector.navigator.step_failures == 0
    assert toasts == []
    assert _read_events(log_path).count("update_available_closed") == 1


def test_update_popup_that_stays_gets_three_taps_then_post_condition_hold(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=False)
    for _ in range(10):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"] * 3
    assert collector.navigator.nav_state == "holding (nav failed 3x on update_available)"
    assert len(toasts) == 1 and "update_available" in toasts[0]


def test_update_popup_is_closed_with_run_flow_off(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True, flow_on=False)
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert sim["screen"] == "home" and collector.navigator.step_failures == 0
    assert collector.navigator.nav_state == "off"  # Home back: nav is off again, nothing else is started
    assert toasts == []
    assert _read_events(log_path).count("update_available_closed") == 1


def test_update_popup_that_stays_with_run_flow_off_holds_until_it_is_gone(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=False, flow_on=False,
    )
    for _ in range(12):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"] * 3
    assert collector.navigator.nav_state == "holding (nav failed 3x on update_available)"
    assert len(toasts) == 1
    sim["screen"] = "home"  # the person closes it: the read of Home ends the hold
    _tick_now(collector)
    assert collector.navigator.nav_state == "off" and collector.navigator.hold_reason is None
    assert collector.navigator.step_failures == 0
    sim["screen"] = "update"  # a later dialog gets a fresh 3-tap budget
    for _ in range(12):
        _tick_now(collector)
    assert len(tapper.calls) == 6 and len(toasts) == 2


def test_run_flow_off_popup_hold_outlasts_a_frame_without_the_dialog(tmp_path: Path, monkeypatch):
    """After the 3rd X tap, a preview frame that misses the layout (a glitch, a transition) and reads as nothing does
    not end the hold: no 4th tap, no second notice."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=False, flow_on=False,
    )
    for _ in range(12):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1
    sim["screen"] = "unknown"
    for _ in range(3):
        _tick_now(collector)
    sim["screen"] = "update"
    for _ in range(12):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1
    assert collector.navigator.nav_state == "holding (nav failed 3x on update_available)"


def test_a_run_flow_on_popup_hold_survives_run_flow_off(tmp_path: Path, monkeypatch):
    """3 X taps with Run Flow on, then Run Flow off with the dialog still up: no 4th tap, no second notice (Neon, PR #133
    round 2)."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=False)
    for _ in range(10):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1
    collector._cfg["run_flow"]["auto_home"] = False
    for _ in range(10):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1
    assert collector.navigator.nav_state == "holding (nav failed 3x on update_available)"


@pytest.mark.parametrize("flow_on_after", [False, True])
def test_a_popup_hold_ends_when_the_dialog_is_closed_by_hand(tmp_path: Path, monkeypatch, flow_on_after):
    """The dialog closed by hand ends its hold on the first read of Home, also when Run Flow is turned on meanwhile:
    Run Flow is never left holding on Home (Neon, PR #133 round 2)."""
    sim = {"screen": "update"}
    collector, tapper, _toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=False, flow_on=False,
    )
    for _ in range(12):
        _tick_now(collector)
    assert collector.navigator.hold_reason is not None
    sim["screen"] = "home"
    collector._cfg["run_flow"]["auto_home"] = flow_on_after
    _tick_now(collector)
    assert collector.navigator.hold_reason is None and collector.navigator.step_failures == 0
    assert len(tapper.calls) == 3


def test_a_run_flow_off_popup_hold_ends_after_the_dialog_is_missing_for_a_while(tmp_path: Path, monkeypatch):
    """Dialog gone and the screen never read (OCR down): the hold keeps its label, then ends once the layout has been
    missing for _UPDATE_POPUP_GONE_SEC, so it cannot wedge nav with Run Flow off (Neon, PR #133 round 2)."""
    sim = {"screen": "update"}
    collector, tapper, _toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=False, flow_on=False,
    )
    for _ in range(12):
        _tick_now(collector)
    navigator = collector.navigator
    sim["screen"] = "ocr_fail"
    for _ in range(3):
        _tick_now(collector)
    assert navigator.nav_state == "holding (nav failed 3x on update_available)"  # not "ocr error"
    navigator._update_popup_gone_since -= nav._UPDATE_POPUP_GONE_SEC
    _tick_now(collector)
    assert navigator.hold_reason is None and navigator.nav_state == "off"
    assert len(tapper.calls) == 3


def test_run_flow_off_a_frame_without_the_dialog_between_x_taps_keeps_the_budget(tmp_path: Path, monkeypatch):
    """After a missed X tap and before the next, one frame that misses the layout and reads as nothing does not reset
    the count: still 3 X taps in all (Neon, PR #133 round 3)."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=False, flow_on=False,
    )
    navigator = collector.navigator
    for _ in range(12):
        _tick_now(collector)
        if tapper.calls:
            break
    assert len(tapper.calls) == 1 and navigator._expected_from == "update_available"
    sim["screen"] = "unknown"  # the X tap's post-condition reads nothing (a miss), then a frame without the dialog
    _tick_now(collector)
    assert navigator.step_failures == 1 and navigator._expected_from is None and navigator.pending_action is None
    _tick_now(collector)
    sim["screen"] = "update"
    for _ in range(12):
        _tick_now(collector)
    assert len(tapper.calls) == 3 and len(toasts) == 1
    assert navigator.nav_state == "holding (nav failed 3x on update_available)"


def test_a_third_miss_onto_another_screen_keeps_the_run_flow_hold(tmp_path: Path, monkeypatch):
    """Run Flow on: an X tap that lands on another recognised screen (an EVENT BOOST offer) as the 3rd miss is an
    ordinary nav hold, kept until Unstick, and the offer gets no tap (Neon, PR #133 round 3)."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=False)
    monkeypatch.setattr(tapper, "_on_tap", lambda _rec: sim.update(screen="layout_only"))
    navigator = collector.navigator
    navigator.step_failures = 2
    for _ in range(10):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert navigator.hold_reason is not None and len(toasts) == 1


def test_run_flow_off_ends_a_stale_entry_step_before_the_popup_close(tmp_path: Path, monkeypatch):
    """Run Flow turned off right after nav's trophy tap, the dialog already up: only its X, and no entry hold or record
    (Neon, PR #133)."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=True, flow_on=False,
    )
    navigator = collector.navigator
    navigator._tourney_step, navigator._tourney_tap_at = "trophy", time.monotonic()
    navigator._tourney_entry_profile = collector._profile_store.snapshot().get("active_id")
    assert navigator._tourney_entry_profile
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert navigator._tourney_step is None and not navigator.tournament_ticket_pending
    assert not collector._profile_store.snapshot().get("tournament_entry")
    assert toasts == []


def test_run_flow_off_drops_another_scheduled_tap(tmp_path: Path, monkeypatch):
    """An EVENT BOOST close Run Flow scheduled is never sent once Run Flow is off, even with the update layout matching
    and the offer read on the tap frame (Neon, PR #133)."""
    sim = {"screen": "layout_only"}
    collector, tapper, _toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=True, flow_on=False,
    )
    monkeypatch.setattr(tapper, "_on_tap", lambda rec: pytest.fail(f"tapped {rec}"))
    collector.navigator.pending_action = ("event_boost_close", _make_event_boost_offer().targets["close"], 0.0)
    for _ in range(6):
        _tick_now(collector)
    assert tapper.calls == []


def test_run_flow_off_drops_another_taps_post_condition(tmp_path: Path, monkeypatch):
    """A GAME STATS -> HOME post-condition left from Run Flow, two misses already counted, neither fails on the dialog
    nor spends its budget (Neon, PR #133)."""
    sim = {"screen": "update"}
    collector, tapper, toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=True, flow_on=False,
    )
    navigator = collector.navigator
    navigator._expected_next, navigator._expected_from, navigator._expected_target = ("home",), "game_stats", "home"
    navigator.step_failures = 2
    for _ in range(6):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:update_available_close"]
    assert navigator.hold_reason is None and navigator.step_failures == 0 and toasts == []


@pytest.mark.parametrize("seen", ["layout_only", "game_stats"])
def test_run_flow_off_closes_only_the_update_popup(tmp_path: Path, monkeypatch, seen):
    """With Run Flow off the dialog's X is nav's one tap: an EVENT BOOST read behind a matching layout, and GAME STATS,
    get none."""
    sim = {"screen": seen}
    collector, tapper, _toasts, _log_path = _update_popup_collector(
        tmp_path, monkeypatch, sim, closes=True, flow_on=False,
    )
    monkeypatch.setattr(tapper, "_on_tap", lambda rec: pytest.fail(f"tapped {rec}"))
    for _ in range(6):
        _tick_now(collector)
    assert tapper.calls == []
    assert collector.navigator.nav_state == "off"


def test_update_popup_unread_frames_between_x_taps_do_not_extend_bound(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, _toasts, _log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=False)
    reads = iter(["update", "update", "unknown"] * 20)
    real = screens.identify

    def flaky(frame):
        return screens.Screen("unknown", {}, {}) if next(reads) == "unknown" else real(frame)

    monkeypatch.setattr(screens, "identify", flaky)
    for _ in range(20):
        _tick_now(collector)
    assert 1 <= len(tapper.calls) <= 3


def test_update_popup_refuses_tap_when_tap_frame_changes(tmp_path: Path, monkeypatch):
    sim = {"screen": "update"}
    collector, tapper, _toasts, log_path = _update_popup_collector(tmp_path, monkeypatch, sim, closes=True)
    # Preview sees the dialog; the fresh ADB tap frame reads unknown (e.g. title or price changed)
    reads = iter(["update", "unknown", "unknown", "unknown"])
    real = screens.identify

    def vanish(frame):
        return screens.Screen("unknown", {}, {}) if next(reads, "unknown") == "unknown" else real(frame)

    monkeypatch.setattr(screens, "identify", vanish)
    for _ in range(4):
        _tick_now(collector)
    assert tapper.calls == []
    assert "auto_restart_gone" in _read_events(log_path)


def _make_calendar(*, claim: bool = True) -> screens.Screen:
    leaves = ("home", "event_boost_offer", "update_available", "welcome_back", "free_ticket")
    targets = {"close": screens.Target("close", screens.REF_CALENDAR_X, "X", leaves)}
    if claim:
        targets["claim"] = screens.Target(
            "claim", screens.REF_CALENDAR_CLAIM, "CLAIM", ("holiday_calendar", "calendar_reveal", *leaves)
        )
    return screens.Screen("holiday_calendar", {"title": "Holiday Login Calendar"}, targets)


def _make_welcome_back() -> screens.Screen:
    resume = screens.Target("resume", screens.REF_WELCOME_RESUME, "Resume", ("battle",))
    return screens.Screen("welcome_back", {"tier": 11, "wave": 5586, "resumes_left": 25}, {"resume": resume})


def _make_free_ticket() -> screens.Screen:
    leaves = ("tournament_ticket", "holiday_calendar", "home", "event_boost_offer", "update_available", "welcome_back")
    claim = screens.Target("claim", screens.REF_FREE_TICKET_CLAIM, "CLAIM", leaves)
    return screens.Screen("free_ticket", {}, {"claim": claim})


def _calendar_collector(
    tmp_path: Path, monkeypatch, sim: dict[str, Any], after: dict[tuple[str, str], str], *, auto_resume: bool = False,
):
    """A collector on a scripted game: `after` maps (screen, tapped control) to the next screen; any other tap fails."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = {"auto_home": True, "auto_battle": False, "auto_retry": False, "auto_resume": auto_resume}
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")
    monkeypatch.setattr(adb, "visible_windows", lambda *_a, **_kw: [f"{adb.GAME_PKG}/Activity"])
    seen = {
        "calendar": _make_calendar, "claimed": lambda: _make_calendar(claim=False), "offer": _make_event_boost_offer,
        "home": _make_home_screen, "reveal": lambda: screens.Screen("unknown", {}, {}),
        "welcome": _make_welcome_back, "loading": lambda: screens.Screen("unknown", {}, {}),
        "free_ticket": _make_free_ticket, "ticket_reveal": _make_tournament_ticket,
    }
    monkeypatch.setattr(screens, "identify", lambda _f: seen[sim["screen"]]())
    lines = [(358, 850, "SKIP"), (1439, 380, "150 GEMS"), (1943, 470, "CLAIM")]
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **_kw: [lines if sim["screen"] == "reveal" else [] for _ in crops])
    controls = {
        ("calendar", "claim"): screens.REF_CALENDAR_CLAIM, ("calendar", "x"): screens.REF_CALENDAR_X,
        ("claimed", "x"): screens.REF_CALENDAR_X, ("reveal", "claim"): screens.REF_STORE_REVEAL_CLAIM,
        ("offer", "x"): screens.REF_EVENT_BOOST_X, ("welcome", "resume"): screens.REF_WELCOME_RESUME,
        ("free_ticket", "claim"): screens.REF_FREE_TICKET_CLAIM,
        ("ticket_reveal", "claim"): screens.REF_TOURNEY_TICKET_CLAIM,
    }

    def on_tap(rec):
        hit = [k for k, r in controls.items() if k[0] == sim["screen"] and _point_in_rect(rec["x"], rec["y"], r)]
        assert len(hit) == 1, (sim, rec)
        sim["screen"] = after.get(hit[0], sim["screen"])

    toasts: list[str] = []
    tapper = SpyTapper(on_tap=on_tap)
    collector = GemCollector(
        SpyFrames(), cfg, tapper=tapper, flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, profile_store=store,
        telemetry=Telemetry(tmp_path / "events.jsonl"), on_notify=lambda m, _t: toasts.append(m),
    )
    collector.running = True
    return collector, tapper, toasts


def test_a_run_saved_by_a_crash_is_resumed_after_the_calendar_over_it(tmp_path: Path, monkeypatch):
    """Live 2026-12-22 10:32: the emulator crashed at wave 5586; the restarted game showed the calendar, then WELCOME
    BACK, which read as unknown and held Run Flow."""
    sim = {"screen": "claimed"}
    collector, tapper, toasts = _calendar_collector(
        tmp_path, monkeypatch, sim, {("claimed", "x"): "welcome", ("welcome", "resume"): "loading"}, auto_resume=True,
    )
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:calendar_close", "run_flow:welcome_back_resume"]
    assert collector.current_tier == 11 and toasts == []
    events = [json.loads(ln) for ln in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["tier"] for e in events if e["event"] == "home_resume_tapped"] == [11]  # the same run goes on


@pytest.mark.parametrize("reveal", [False, True])
def test_the_free_ticket_offered_over_home_is_claimed(tmp_path: Path, monkeypatch, reveal):
    """Live 2026-12-22 18:56: a run ended after a new tournament opened, and HOME showed the game's Free Ticket dialog,
    which read as unknown and held Run Flow. Its CLAIM may open the reveal the trophy used to open."""
    after = {("free_ticket", "claim"): "ticket_reveal" if reveal else "home", ("ticket_reveal", "claim"): "home"}
    collector, tapper, toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "free_ticket"}, after)
    for _ in range(6):
        _tick_now(collector)
    expected = ["run_flow:free_ticket_claim"] + ["run_flow:free_ticket_reveal_claim"] * reveal
    assert [c["reason"] for c in tapper.calls] == expected
    assert collector.navigator.step_failures == 0 and collector.navigator.hold_reason is None and toasts == []
    events = [json.loads(ln)["event"] for ln in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events.count("free_ticket_claimed") == 1


@pytest.mark.parametrize("shown,first", [("free_ticket", []), ("ticket_reveal", ["run_flow:free_ticket_claim"])])
def test_a_free_ticket_screen_that_stays_ends_in_a_hold(tmp_path: Path, monkeypatch, shown, first):
    collector, tapper, toasts = _calendar_collector(
        tmp_path, monkeypatch, {"screen": "free_ticket"}, {("free_ticket", "claim"): shown},
    )
    for _ in range(20):
        _tick_now(collector)
    stays = "run_flow:free_ticket_reveal_claim" if first else "run_flow:free_ticket_claim"
    assert [c["reason"] for c in tapper.calls] == [*first, stays, stays, stays] and len(toasts) == 1


def test_a_free_ticket_that_comes_back_after_its_reveal_ends_in_a_hold(tmp_path: Path, monkeypatch):
    """Each screen is an accepted result of the other's CLAIM, so only the count per visit ends the loop."""
    after = {("free_ticket", "claim"): "ticket_reveal", ("ticket_reveal", "claim"): "free_ticket"}
    collector, tapper, toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "free_ticket"}, after)
    for _ in range(20):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:free_ticket_claim", "run_flow:free_ticket_reveal_claim"] * 3
    assert collector.navigator.hold_reason == "nav_verify_failed" and len(toasts) == 1


@pytest.mark.parametrize("claimed_ago", [None, 61.0])
def test_a_ticket_reveal_nav_did_not_just_open_is_left_alone(tmp_path: Path, monkeypatch, claimed_ago):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "ticket_reveal"}, {})
    if claimed_ago is not None:
        collector.navigator._free_ticket_claimed_at = time.monotonic() - claimed_ago
    for _ in range(4):
        _tick_now(collector)
    assert tapper.calls == [] and collector.navigator.nav_state == "watching (tournament)"


def test_the_free_ticket_is_left_alone_with_run_flow_off(tmp_path: Path, monkeypatch):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "free_ticket"}, {})
    collector._cfg["run_flow"]["auto_home"] = False
    for _ in range(4):
        _tick_now(collector)
    assert tapper.calls == []


def test_the_free_ticket_is_not_claimed_when_the_dialog_changed_on_the_tap_frame(tmp_path: Path, monkeypatch):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "free_ticket"}, {})
    reads = iter([_make_free_ticket()])
    monkeypatch.setattr(screens, "identify", lambda _f: next(reads, screens.Screen("unknown", {}, {})))
    _tick_now(collector)
    assert tapper.calls == []


def test_the_welcome_back_dialog_is_left_alone_with_auto_resume_off(tmp_path: Path, monkeypatch):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "welcome"}, {})
    for _ in range(4):
        _tick_now(collector)
    assert tapper.calls == [] and collector.navigator.resume_pending
    assert collector.navigator.nav_state == "watching (resume pending)"
    assert collector.status()["run_outlook"]["code"] == "auto_resume_off"


def test_a_welcome_back_dialog_that_stays_ends_in_a_hold(tmp_path: Path, monkeypatch):
    """Each press may spend one of the game's few resumes."""
    collector, tapper, toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "welcome"}, {}, auto_resume=True)
    for _ in range(20):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:welcome_back_resume"] * 3 and len(toasts) == 1
    assert collector.navigator.nav_state == "holding (nav failed 3x on welcome_back)"


def test_a_start_whose_tap_was_never_confirmed_is_settled_by_the_welcome_back_dialog(tmp_path: Path, monkeypatch):
    sim = {"screen": "welcome"}
    collector, tapper, _toasts = _calendar_collector(
        tmp_path, monkeypatch, sim, {("welcome", "resume"): "loading"}, auto_resume=True,
    )
    collector.navigator._pending_start = ("farm-default", None)
    for _ in range(3):
        _tick_now(collector)
    assert collector.navigator._pending_start is None
    assert [c["reason"] for c in tapper.calls] == ["run_flow:welcome_back_resume"]


def test_resume_is_not_tapped_when_the_dialog_changed_on_the_tap_frame(tmp_path: Path, monkeypatch):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "welcome"}, {}, auto_resume=True)
    reads = iter([_make_welcome_back()])
    monkeypatch.setattr(screens, "identify", lambda _f: next(reads, screens.Screen("unknown", {}, {})))
    _tick_now(collector)
    assert tapper.calls == []


def test_the_login_calendar_is_claimed_then_closed_then_the_offer_under_it(tmp_path: Path, monkeypatch):
    """The 2026-12-21 outage: the calendar opened over Home with the EVENT BOOST offer under it."""
    sim = {"screen": "calendar"}
    collector, tapper, toasts = _calendar_collector(tmp_path, monkeypatch, sim, {
        ("calendar", "claim"): "reveal", ("reveal", "claim"): "claimed", ("claimed", "x"): "offer", ("offer", "x"): "home",
    })
    for _ in range(8):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == [
        "run_flow:calendar_claim", "run_flow:calendar_dismiss", "run_flow:calendar_close", "run_flow:event_boost_close",
    ]
    assert sim["screen"] == "home" and collector.navigator.step_failures == 0 and toasts == []
    events = [json.loads(ln) for ln in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [e["prize"] for e in events if e["event"] == "holiday_calendar_claimed"] == ["150 GEMS"]


def test_reads_between_calendar_steps_never_end_in_a_hold(tmp_path: Path, monkeypatch):
    """Live, the HOME tap that finds the calendar is already strike 1 of 3; a reveal read mid-animation, opening and
    closing, must not make it a hard hold with the X still to tap."""
    sim = {"screen": "calendar"}
    collector, tapper, toasts = _calendar_collector(tmp_path, monkeypatch, sim, {
        ("calendar", "claim"): "reveal", ("reveal", "claim"): "claimed", ("claimed", "x"): "home",
    })
    collector.navigator.step_failures = 1
    real, blurred = screens.identify, []

    def identify(frame):
        reason = tapper.calls[-1]["reason"] if tapper.calls else ""
        if reason in ("run_flow:calendar_claim", "run_flow:calendar_dismiss") and reason not in blurred:
            blurred.append(reason)
            return screens.Screen("unknown", {"mid_animation": True}, {})
        return real(frame)

    monkeypatch.setattr(screens, "identify", identify)
    for _ in range(10):
        _tick_now(collector)
    assert len(blurred) == 2 and sim["screen"] == "home"
    assert collector.flow_hold_reason is None and toasts == []


def test_a_claim_that_never_works_is_left_by_the_x(tmp_path: Path, monkeypatch):
    sim = {"screen": "calendar"}
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, sim, {("calendar", "x"): "home"})
    for _ in range(8):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:calendar_claim"] * 3 + ["run_flow:calendar_close"]
    assert sim["screen"] == "home"
    assert "holiday_calendar_claimed" not in (tmp_path / "events.jsonl").read_text(encoding="utf-8")


def test_a_claim_the_preview_missed_stops_the_x(tmp_path: Path, monkeypatch):
    """The preview read no CLAIM but the tap frame does: no X tap, and the reward is claimed next."""
    sim = {"screen": "calendar"}
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, sim, {("calendar", "claim"): "home"})
    reads = iter([_make_calendar(claim=False)])
    real = screens.identify
    monkeypatch.setattr(screens, "identify", lambda f: next(reads, None) or real(f))
    for _ in range(3):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:calendar_claim"]


def test_a_reveal_nav_did_not_open_is_never_tapped(tmp_path: Path, monkeypatch):
    collector, tapper, _toasts = _calendar_collector(tmp_path, monkeypatch, {"screen": "reveal"}, {})
    for _ in range(4):
        _tick_now(collector)
    assert tapper.calls == []
