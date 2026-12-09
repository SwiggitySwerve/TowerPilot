"""Offline tests for wave OCR underscore fix, restart-safe exact Coins/hr, live HUD Coins/hr, and gated Setup Test."""
from __future__ import annotations

import copy
import dataclasses
import json
import time
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from app import create_app
from towerpilot import adb, detectors, run_rules, screens, telemetry
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.enums import SetupPhase
from towerpilot.setup_test import MAX_ALLOWED_WAVE_CAP, SetupTester


def _battle_frame(*, menu_open: bool = False, bright_wave: bool = True, bright_hud: bool = True) -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    if menu_open:
        # Open side menu panel sits to the right (x=820..1070) with bright borders/text
        cv2.rectangle(frame, (830, 120), (1070, 860), (220, 220, 220), 2)
        cv2.rectangle(frame, (850, 560), (1050, 740), (240, 240, 240), -1)
    if bright_wave:
        wx, wy, ww, wh = detectors.REF_WAVE_PANEL
        cv2.rectangle(frame, (wx + 10, wy + 10), (wx + ww - 10, wy + wh - 10), (240, 240, 240), -1)
    if bright_hud:
        hx, hy, hw, hh = detectors.REF_HUD_COINS
        cv2.rectangle(frame, (hx + 10, hy + 10), (hx + hw - 10, hy + hh - 10), (240, 240, 240), -1)
    return frame


def _confirm_dialog_frame() -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    dx, dy, dw, dh = detectors.REF_CONFIRM_DIALOG
    cv2.rectangle(frame, (dx + 20, dy + 20), (dx + dw - 20, dy + dh - 20), (200, 200, 200), -1)
    return frame


class DummyFrames:
    def __init__(self, frame: np.ndarray) -> None:
        self.frame = frame
        self.last_frame = frame
        self.active_backend = "mumu"
        self.last_error = None
        self.last_frame_size = (frame.shape[1], frame.shape[0])
        self.input_display = None

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), "mumu"

    def grab_adb(self):
        return self.frame.copy()

    def read_frame(self, *, prefer_preview: bool = True):
        return self.frame.copy(), "mumu"

    def close(self) -> None:
        pass


# --- 1. Wave OCR & HUD Meta ----------------------------------------------


def test_read_wave_ocr_handles_underscores_and_ignores_tier_only():
    frame = _battle_frame()
    # Progress bar underscores broke \b(\d+)\b previously
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["5750___", ""]) == 5750
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5,758", ""]) == 5758
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["", "Tier 10 Wave 6120___"]) == 6120
    # Partial read showing only 'Tier 10' must NEVER return Wave 10
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10", ""]) is None


def test_read_wave_ocr_ignores_attack_and_regen_amounts_in_the_panel():
    frame = _battle_frame()
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["64 Tier 10 Wave 7962", ""]) == 7962
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 64.34T Wave 7951 31.47S", ""]) == 7951
    assert detectors.read_wave_reading(frame, ocr_fn=lambda crops: ["Tier 10 64.34T Wave 7951 31.47S", ""]) == (7951, True)
    # No 'Wave' word: an amount is never a wave
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["64.34T Tier 10 31.47S", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Wave 5 758", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Wave 5.758", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["64.34T 31.47S", "64"]) is None
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Wave 5750___", ""]) == 5750
    assert detectors.read_wave_reading(frame, ocr_fn=lambda crops: ["64 Tier 10", ""]) == (64, False)


def test_wave_watch_ignores_a_lower_unlabelled_wave_within_a_run(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    reading = {"val": (7951, True)}
    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: reading["val"])

    collector._wave_last_scan = 0.0
    collector._step_wave_watch(frames.frame, 100.0)
    assert collector.current_wave == 7951

    reading["val"] = (64, False)  # bare '64' (the attack amount) read without the Wave label
    collector._step_wave_watch(frames.frame, 200.0)
    assert collector.current_wave == 7951

    reading["val"] = (7952, False)  # an unlabelled rise is still accepted
    collector._step_wave_watch(frames.frame, 300.0)
    assert collector.current_wave == 7952

    reading["val"] = (12, True)  # a labelled lower wave (a new run) is accepted
    collector._step_wave_watch(frames.frame, 400.0)
    assert collector.current_wave == 12


def test_read_wave_rejects_a_wave_number_split_by_an_amount():
    frame = _battle_frame()
    # '5 758T' is a broken number or an amount after the label, never wave 5
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5 758T", ""]) is None
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5 758T", ""]) is None
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 Wave 64 .34T", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 64 .34T", ""]) is None
    # The surrender guard never accepts a number after the wave: 'Wave 5 758.31T' may be a split 5758
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5 758.31T", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 64.34T Wave 7951 31.47S", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 64.34T Wave 12", ""]) == 12
    # The passive wave watch tolerates a decimal panel amount after the wave
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 64.34T Wave 7951 31.47S", ""]) == 7951
    # A rejected label in one crop never lets another crop's low wave through; crops that disagree fail closed
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758___ 31.47S", "Tier 10 Wave 64"]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758___31.47S", "Tier 10 Wave 64"]) is None
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758___31.47S", ""]) is None
    # One crop, two labels: the cleaner second label never stands in for a malformed first one
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758___31.47S Wave 64", ""]) is None
    assert detectors.read_wave_ocr(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758___31.47S Wave 64", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 5758", "Tier 10 Wave 64"]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["Tier 10 Wave 64", "Tier 10 Wave 64"]) == 64
    assert detectors.read_wave_strict(frame, ocr_fn=lambda crops: ["", "Tier 10 Wave 64"]) == 64


def test_wave_and_tier_read_through_a_dimming_dialog():
    # Live: the END ROUND dialog dims the HUD behind it so the wave text peaks near 45/255, which OCR reads as nothing
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    wx, wy, ww, wh = detectors.REF_WAVE_PANEL
    cv2.rectangle(frame, (wx + 10, wy + 10), (wx + ww - 10, wy + wh - 10), (45, 45, 45), -1)

    def ocr_fn(crops):
        return ["Tier 10 Wave 3" if c.size and int(c.max()) >= 200 else "" for c in crops[:2]] + [""] * (len(crops) - 2)

    assert detectors.read_wave_strict(frame, ocr_fn=ocr_fn) == 3
    assert detectors.read_battle_hud_meta(frame, ocr_fn=ocr_fn)["tier"] == 10


def test_wave_panel_crop_stops_short_of_the_hud_right_column():
    # Live 1080x2560 battle frames: the wave text ends by x~783 and the attack/HP column starts at x>=838. A crop that
    # reached the column read 'Tier 10 325 Wave 33 4', which the strict guard refuses, so the Setup Test never ran.
    x, _y, w, _h = detectors.REF_WAVE_PANEL
    assert x + w <= 835
    assert x + w >= 820  # left-aligned 'Wave 5758' ends near x~810 (~26 px per glyph from x=574)


def test_a_recorded_run_end_lets_the_next_run_start_low_without_the_label(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: (7951, True))
    collector._wave_last_scan = 0.0
    collector._step_wave_watch(frames.frame, 100.0)
    assert collector.current_wave == 7951

    collector._stats_logged_for_run = False
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 7960 Tier 10 Killed By Boss", "2.00T + 1.00T = 3.00T"),
    )
    assert collector._record_run_ended(frames.frame) is not None
    assert collector.current_wave is None

    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: (3, False))  # new run, label not read
    collector._step_wave_watch(frames.frame, 200.0)
    assert collector.current_wave == 3


def test_wave_watch_skips_the_stale_preview_of_a_credited_run(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: {})
    collector._nav.settled_run_credited = True  # the run was credited at settlement; the HUD is its stale preview
    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: (7952, True))
    monkeypatch.setattr(collector._nav, "recheck_settled_run", lambda now: None)
    collector._wave_last_scan = 0.0
    collector._tick_in_battle(frames.frame, 100.0)
    assert collector.current_wave is None

    # A fresh verified battle frame clears the guard mid-tick, but this tick's frame is still the old preview
    monkeypatch.setattr(collector._nav, "recheck_settled_run", lambda now: setattr(collector._nav, "settled_run_credited", False))
    collector._tick_in_battle(frames.frame, 200.0)
    assert collector.current_wave is None

    # Later ticks may still hold the cached stale preview; the first wave scan reads an uncached ADB frame instead
    monkeypatch.setattr(collector._nav, "recheck_settled_run", lambda now: None)
    fresh = frames.frame.copy()
    fresh[0, 0] = (7, 7, 7)
    monkeypatch.setattr(frames, "grab_adb", lambda: fresh.copy())
    monkeypatch.setattr(
        detectors, "read_wave_reading", lambda f: (3, False) if int(f[0, 0, 0]) == 7 else (7952, True)
    )
    for t in (200.5, 201.0):
        collector._tick_in_battle(frames.frame, t)  # the tick's own frame is still the stale preview
        assert collector.current_wave == 3


def test_read_battle_hud_meta_parses_tier_coins_and_tournament():
    frame = _battle_frame()
    meta = detectors.read_battle_hud_meta(
        frame,
        ocr_fn=lambda crops: ["Tier 10 Wave 5758", "", "@ 57.66T"],
    )
    assert meta["tier"] == 10
    assert meta["coins_raw"] == "57.66T"
    assert meta["coins"] == pytest.approx(57.66e12)
    assert meta["tournament"] is False

    tourney = detectors.read_battle_hud_meta(
        frame,
        ocr_fn=lambda crops: ["TOURNAMENT Legends Wave 420", "", "12.50B"],
    )
    assert tourney["tournament"] is True
    assert tourney["coins_raw"] == "12.50B"


# --- 2. Exit Battle & Surrender Confirm OCR detectors --------------------


def test_detect_exit_battle_and_surrender_confirm(monkeypatch):
    closed_frame = _battle_frame(menu_open=False)
    open_frame = _battle_frame(menu_open=True)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "open" if f is open_frame else "closed")

    # Refuses when side menu is closed
    assert detectors.detect_exit_battle_button(closed_frame, lines_fn=lambda c: [[(100, 20, "EXIT BATTLE")]]) is None

    # Detects EXIT BATTLE and END ROUND when open
    hit = detectors.detect_exit_battle_button(open_frame, lines_fn=lambda c: [[(110, 24, "EXIT BATTLE")]])
    assert hit is not None
    assert hit.label == "EXIT BATTLE"

    hit2 = detectors.detect_exit_battle_button(open_frame, lines_fn=lambda c: [[(120, 24, "END ROUND")]])
    assert hit2 is not None
    assert hit2.label == "END ROUND"

    # Confirm dialog: prefers SURRENDER over title and rejects GO HOME / spend dialogs
    dlg = _confirm_dialog_frame()
    conf = detectors.detect_surrender_confirm(
        dlg,
        lines_fn=lambda c: [[
            (80, 180, "EXIT BATTLE?"),
            (520, 120, "GO HOME"),
            (520, 500, "SURRENDER"),
        ]],
    )
    assert conf is not None
    assert conf.label == "SURRENDER"

    conf_yes = detectors.detect_surrender_confirm(
        dlg,
        lines_fn=lambda c: [[
            (90, 180, "END ROUND?"),
            (520, 150, "NO"),
            (520, 500, "YES"),
        ]],
    )
    assert conf_yes is not None
    assert conf_yes.label == "YES"

    # Spend/purchase dialog must always be rejected
    assert (
        detectors.detect_surrender_confirm(
            dlg,
            lines_fn=lambda c: [[(80, 100, "SURRENDER"), (300, 100, "BUY $9.99"), (520, 500, "YES")]],
        )
        is None
    )
    assert (
        detectors.detect_surrender_confirm(
            dlg,
            lines_fn=lambda c: [[(80, 100, "SHATTER MODULE?"), (520, 500, "YES")]],
        )
        is None
    )


# --- 3. Restart-safe exact run recovery & Live Coins/hr ------------------


def test_recover_open_run_preserves_exact_start_across_restarts(tmp_path: Path):
    log_path = tmp_path / "events.jsonl"
    now = time.time()
    started_ts = now - 7200.0
    entries = [
        {"ts": started_ts - 60.0, "event": "run_ended", "tier": 10, "wave": 8186},
        {"ts": started_ts, "event": "home_battle_tapped", "tier": 10, "iteration_id": "iter-0003"},
    ]
    log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")

    rec = telemetry.recover_open_run(log_path, now=now)
    assert rec is not None
    assert rec["started_at"] == pytest.approx(started_ts)
    assert rec["exact"] is True
    assert rec["tier"] == 10
    assert rec["iteration_id"] == "iter-0003"

    # Once run_ended or setup_test_surrendered is logged afterwards, returns None
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now - 10.0, "event": "run_ended", "tier": 10}) + "\n")
    assert telemetry.recover_open_run(log_path, now=now) is None

    # Resuming after a crash marks exact=False
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"ts": now - 5.0, "event": "home_resume_tapped", "tier": 11}) + "\n")
    rec_resume = telemetry.recover_open_run(log_path, now=now)
    assert rec_resume is not None
    assert rec_resume["exact"] is False
    assert rec_resume["tier"] == 11


def test_collector_recovers_open_run_and_computes_live_coins_per_hour(tmp_path: Path, monkeypatch):
    log_path = tmp_path / "events.jsonl"
    now_wall = time.time()
    started_ts = now_wall - 3600.0
    log_path.write_text(
        json.dumps({"ts": started_ts, "event": "home_battle_tapped", "tier": 10}) + "\n",
        encoding="utf-8",
    )

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=log_path)

    # Start timestamp & exactness recovered immediately on init
    assert collector._run_start_exact is True
    assert collector.current_tier == 10
    assert collector._run_started_at == pytest.approx(started_ts)

    # Simulate two HUD coin samples 120s apart (+1.0T coins -> 30.0T/hr)
    samples = iter([
        {"tier": 10, "coins": 50.0e12, "coins_raw": "50.00T", "tournament": False},
        {"tier": 10, "coins": 51.0e12, "coins_raw": "51.00T", "tournament": False},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda frame: next(samples))
    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: (5760, True))

    t0 = 1000.0
    collector._hud_meta_last_scan = 0.0
    monkeypatch.setattr(time, "time", lambda: now_wall)
    collector._step_hud_meta(frames.frame, t0)
    assert collector.current_coins_raw == "50.00T"
    assert collector.live_coins_per_hour is None  # baseline sample

    monkeypatch.setattr(time, "time", lambda: now_wall + 120.0)
    collector._step_hud_meta(frames.frame, t0 + 20.0)
    assert collector.current_coins_raw == "51.00T"
    assert collector.live_coins_per_hour == pytest.approx(30.0e12, rel=1e-3)
    assert collector.live_coins_per_hour_fmt == "30.00T"


# --- 4. SetupTester safety gates & full offline state machine ------------


def test_setup_tester_hard_safety_gates():
    tester = SetupTester(
        grab_verified_frame=lambda: (_battle_frame(), None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda *a, **kw: {"x": 10, "y": 10},
        log=lambda *a, **kw: None,
    )

    # Hard cap > 100 rejected
    with pytest.raises(ValueError):
        tester.start_surrender(battle_live=True, current_wave=5, max_wave=MAX_ALLOWED_WAVE_CAP + 1)
    with pytest.raises(ValueError):
        tester.start_iteration(battle_live=False, current_wave=None, max_wave=0)

    # Tournament rejected
    with pytest.raises(RuntimeError, match="tournament"):
        tester.start_surrender(battle_live=True, current_wave=5, is_tournament=True, max_wave=50)

    # Unreadable wave rejected
    with pytest.raises(RuntimeError, match="unreadable"):
        tester.start_surrender(battle_live=True, current_wave=None, max_wave=50)

    # High wave (e.g. live farm at Wave 5758) strictly refused
    with pytest.raises(RuntimeError, match="Wave 5758"):
        tester.start_surrender(battle_live=True, current_wave=5758, max_wave=50)
    with pytest.raises(RuntimeError, match="Live battle in progress"):
        tester.start_iteration(battle_live=True, current_wave=5758, max_wave=50)


def test_setup_tester_full_iteration_flow_offline(monkeypatch):
    taps: list[str] = []
    events: list[str] = []
    stage = {"name": "home"}

    home_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    battle_closed = _battle_frame(menu_open=False)
    battle_open = _battle_frame(menu_open=True)
    confirm_frame = _confirm_dialog_frame()
    stats_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)

    def current_frame() -> np.ndarray:
        return {
            "home": home_frame,
            "battle_closed": battle_closed,
            "battle_open": battle_open,
            "confirm": confirm_frame,
            "stats": stats_frame,
            "home_done": home_frame,
        }[stage["name"]]

    def fake_tap(pt, frame, *, reason="", input_display=None):
        taps.append(reason)
        transitions = {
            "setup_test:enter_battle": "battle_closed",
            "setup_test:open_side_menu": "battle_open",
            "setup_test:exit battle": "confirm",
            "setup_test:confirm_surrender": "stats",
            "setup_test:stats_home": "home_done",
        }
        if reason in transitions:
            stage["name"] = transitions[reason]
        return {"x": pt[0], "y": pt[1]}

    def fake_identify(frame, **_kw):
        if stage["name"] in ("home", "home_done"):
            return screens.Screen(
                name="home",
                targets={
                    "battle": screens.Target(
                        name="battle",
                        rect=(340, 1780, 400, 150),
                        label="BATTLE",
                        expects=("battle",),
                    )
                },
                facts={"tier": 10},
            )
        if stage["name"] == "stats":
            return screens.Screen(
                name="game_stats",
                targets={
                    "home": screens.Target(
                        name="home",
                        rect=(120, 1900, 320, 120),
                        label="HOME",
                        expects=("home",),
                    )
                },
                facts={},
            )
        return screens.Screen(name="unknown", targets={}, facts={})

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(screens, "validate_target", lambda *a, **kw: True)
    monkeypatch.setattr(
        detectors,
        "menu_toggle_visible",
        lambda f: stage["name"] in ("battle_closed", "battle_open"),
    )
    monkeypatch.setattr(
        detectors,
        "side_menu_state",
        lambda f: "open" if stage["name"] == "battle_open" else ("closed" if stage["name"] == "battle_closed" else "obscured"),
    )
    monkeypatch.setattr(
        detectors,
        "read_battle_hud_meta",
        lambda f: {"tier": 10, "coins": 100.0, "coins_raw": "100", "tournament": False, "readable": True},
    )
    monkeypatch.setattr(detectors, "read_wave_strict", lambda f: 3)
    monkeypatch.setattr(
        detectors,
        "detect_exit_battle_button",
        lambda f: detectors.ButtonHit(rect=(860, 600, 190, 68), center=(955, 634), label="EXIT BATTLE", screen="battle_menu")
        if stage["name"] == "battle_open"
        else None,
    )
    monkeypatch.setattr(
        detectors,
        "detect_surrender_confirm",
        lambda f: detectors.ButtonHit(rect=(540, 1240, 260, 90), center=(670, 1285), label="SURRENDER", screen="surrender_confirm")
        if stage["name"] == "confirm"
        else None,
    )
    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda f: None)

    tester = SetupTester(
        grab_verified_frame=lambda: (current_frame(), None),
        check_foreground=lambda d: (True, "ok"),
        tap=fake_tap,
        log=lambda msg, **kw: events.append(str(kw.get("event", "info"))),
        step_cooldown_sec=0.0,
    )

    st = tester.start_iteration(battle_live=False, current_wave=None, max_wave=50)
    assert st["active"] is True
    assert st["phase"] == "enter_battle"

    now = 100.0
    for _ in range(10):
        if not tester.active:
            break
        tester.step(current_frame(), now, known_wave=3)
        now += 5.0

    assert tester.active is False
    assert tester.phase == "done"
    assert tester.iterations_completed == 1
    assert taps == [
        "setup_test:enter_battle",
        "setup_test:open_side_menu",
        "setup_test:exit battle",
        "setup_test:confirm_surrender",
        "setup_test:stats_home",
    ]
    assert "setup_test_surrendered" in events
    assert "setup_test_completed" in events
    assert "run_ended" not in events


def test_setup_test_flask_api_gates(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    frames = DummyFrames(_battle_frame())
    app = create_app(config_path=cfg_path, frame_source=frames)
    client = app.test_client()
    collector = app.extensions["towerpilot"]["collector"]

    try:
        # GET works when idle
        g = client.get("/api/setup-test")
        assert g.status_code == 200
        assert g.get_json()["active"] is False

        # Refused with 409 when harvesting is OFF
        r_off = client.post("/api/setup-test", json={"action": "start", "max_wave": 50})
        assert r_off.status_code == 409

        # Turn harvesting ON, simulate live high-wave battle (Wave 5758) -> 409 refused!
        collector.running = True
        collector.battle_live = True
        collector.current_wave = 5758
        r_high = client.post("/api/setup-test", json={"action": "surrender", "max_wave": 50})
        assert r_high.status_code == 409
        assert "5758" in r_high.get_json()["error"]

        # max_wave > 100 -> 400
        r_cap = client.post("/api/setup-test", json={"action": "surrender", "max_wave": 500})
        assert r_cap.status_code == 400

        # Low-wave non-tournament battle -> 200 armed, then cancel -> 200 idle
        collector.current_wave = 4
        r_ok = client.post("/api/setup-test", json={"action": "surrender", "max_wave": 50})
        assert r_ok.status_code == 200
        assert r_ok.get_json()["setup_test"]["active"] is True

        r_cancel = client.post("/api/setup-test", json={"action": "cancel"})
        assert r_cancel.status_code == 200
        assert r_cancel.get_json()["setup_test"]["active"] is False

        # P2-3: unknown profile_id returns 404 without mutating state; valid profile_id works when off-battle
        collector.battle_live = False
        frames.frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
        frames.last_frame = frames.frame
        r_missing = client.post("/api/setup-test", json={"action": "start", "max_wave": 50, "profile_id": "nonexistent"})
        assert r_missing.status_code == 404
        r_prof = client.post("/api/setup-test", json={"action": "start", "max_wave": 50, "profile_id": "tier-push"})
        assert r_prof.status_code == 200
        assert r_prof.get_json()["setup_test"]["active"] is True
        client.post("/api/setup-test", json={"action": "cancel"})
    finally:
        collector.running = False
        app.extensions["towerpilot"]["shutdown"]()


def test_p1_2_setup_guard_fails_closed_on_ocr_error_split_wave_and_tier_plus(monkeypatch):
    """P1-2: SetupTester never falls back to cached known_wave, refuses Tier 8+, refuses Wave 0 and split digits."""
    frame = _battle_frame()
    # Strict wave rejects split digits & bare numbers
    assert detectors.read_wave_strict(frame, ocr_fn=lambda c: ["Tier 10 Wave 5 758", ""]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda c: ["37", "Wavc 5758"]) is None
    assert detectors.read_wave_strict(frame, ocr_fn=lambda c: ["Tier 10 Wave 12", ""]) == 12

    # Tier N+ is detected as tournament, and coin parser ignores '$' and '25O.3T'
    meta_t = detectors.read_battle_hud_meta(frame, ocr_fn=lambda c: ["Tier 8+ Wave 12", "", "$1.25M 250.3T"])
    assert meta_t["tournament"] is True
    assert meta_t["coins_raw"] == "250.3T"
    meta_bad = detectors.read_battle_hud_meta(frame, ocr_fn=lambda c: ["Tier 10 Wave 12", "", "25O.3T"])
    assert meta_bad["coins"] is None

    tester = SetupTester(
        grab_verified_frame=lambda: (frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda *a, **kw: {"x": 10, "y": 10},
        log=lambda *a, **kw: None,
    )
    # Wave 0 refused
    with pytest.raises(RuntimeError):
        tester.start_surrender(battle_live=True, current_wave=0, max_wave=50)

    # OCR failure -> readable=False -> guard refuses EVEN when known_wave=12
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: {"tier": None, "coins": None, "coins_raw": None, "tournament": False, "readable": False})
    monkeypatch.setattr(detectors, "read_wave_strict", lambda f: None)
    ok, _why = tester._check_wave_and_tourney_guard(frame, known_wave=12)
    assert ok is False


def test_p2_6_live_coins_per_hour_ignores_single_low_ocr_glitch(tmp_path: Path, monkeypatch):
    """P2-6: One low OCR misread does NOT rebase _run_start_coins or poison live Coins/hr."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")

    samples = iter([
        {"tier": 10, "coins": 250.0e12, "coins_raw": "250.0T", "tournament": False, "readable": True},
        {"tier": 10, "coins": 25.03e12, "coins_raw": "25.03T", "tournament": False, "readable": True},  # 1-frame glitch!
        {"tier": 10, "coins": 250.5e12, "coins_raw": "250.5T", "tournament": False, "readable": True},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda frame: next(samples))

    t0 = 1000.0
    collector._hud_meta_last_scan = 0.0
    monkeypatch.setattr(time, "time", lambda: 10000.0)
    collector._step_hud_meta(frames.frame, t0)
    monkeypatch.setattr(time, "time", lambda: 10120.0)
    collector._step_hud_meta(frames.frame, t0 + 20.0)
    monkeypatch.setattr(time, "time", lambda: 10360.0)  # +360s = 0.1 hr -> +0.5T = 5.0T/hr
    collector._step_hud_meta(frames.frame, t0 + 40.0)

    assert collector.live_coins_per_hour == pytest.approx(5.0e12, rel=1e-2)
    assert collector.live_coins_per_hour_fmt == "5.00T"


def test_hud_coins_reject_a_decimal_read_without_its_suffix():
    """The game shows a balance under 1000 as a whole number and rolls over to K at 1000, so a decimal balance
    always carries a suffix: '66.19' is the live 66.19T with its T dropped, never 66.19 coins (live 2026-11-30)."""
    frame = _battle_frame()
    frame[10:200, 10:300] = 200
    assert detectors.read_battle_hud_meta(frame, ocr_fn=lambda crops: ["Tier 10", "", "66.19"])["coins"] is None
    assert detectors.read_battle_hud_meta(frame, ocr_fn=lambda crops: ["Tier 10", "", "66.19T"])["coins_raw"] == "66.19T"
    assert detectors.read_battle_hud_meta(frame, ocr_fn=lambda crops: ["Tier 1", "", "850"])["coins_raw"] == "850"


def test_p2_a_live_coins_rejects_impossible_mantissa_and_consecutive_low_dips(tmp_path: Path, monkeypatch):
    """P2-A: Suffixed mantissa >= 1000 ('73096T') and repeated low dips never poison live Coins/hr."""
    frame = _battle_frame()
    frame[10:200, 10:300] = 200
    bad_meta = detectors.read_battle_hud_meta(frame, ocr_fn=lambda crops: ["Tier 10", "", "73096T"])
    assert bad_meta["coins"] is None
    good_meta = detectors.read_battle_hud_meta(frame, ocr_fn=lambda crops: ["Tier 10", "", "73.96T"])
    assert good_meta["coins_raw"] == "73.96T"

    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False
    frames = DummyFrames(frame)
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")

    samples = iter([
        {"tier": 10, "coins": 73.0e12, "coins_raw": "73.00T", "tournament": False, "readable": True},
        {"tier": 10, "coins": 0.3e12, "coins_raw": "0.30T", "tournament": False, "readable": True},   # low dip #1
        {"tier": 10, "coins": 0.3e12, "coins_raw": "0.30T", "tournament": False, "readable": True},   # low dip #2
        {"tier": 10, "coins": 73096.0e12, "coins_raw": "73096T", "tournament": False, "readable": True},  # spike
        {"tier": 10, "coins": 73.5e12, "coins_raw": "73.50T", "tournament": False, "readable": True},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(samples))

    t0 = 1000.0
    collector._hud_meta_last_scan = 0.0
    for idx, wall in enumerate((10000.0, 10020.0, 10040.0, 10060.0, 10360.0)):
        monkeypatch.setattr(time, "time", lambda w=wall: w)
        collector._step_hud_meta(frames.frame, t0 + idx * 20.0)

    # +0.5T over 360s (0.1h) = 5.00T/hr — never rebased to 0.3T and never spiked to 330q/hr
    assert collector.current_coins_raw == "73.50T"
    assert collector.live_coins_per_hour == pytest.approx(5.0e12, rel=1e-2)
    assert collector.live_coins_per_hour_fmt == "5.00T"


def test_s1_live_coins_self_heals_from_bad_initial_baseline(tmp_path: Path, monkeypatch):
    """S1: A bad initial baseline (too low OR too high) self-heals via consistent repeated readings."""
    frame = _battle_frame()
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False
    frames = DummyFrames(frame)

    # Case 1: Initial baseline read too low (6.25T instead of 66.25T) -> 2 consistent 66.25T readings rebase cleanly
    c1 = GemCollector(frames, cfg, event_log_path=tmp_path / "events1.jsonl")
    s1 = iter([
        {"tier": 10, "coins": 6.25e12, "coins_raw": "6.25T", "tournament": False},
        {"tier": 10, "coins": 66.25e12, "coins_raw": "66.25T", "tournament": False},
        {"tier": 10, "coins": 66.26e12, "coins_raw": "66.26T", "tournament": False},
        {"tier": 10, "coins": 66.76e12, "coins_raw": "66.76T", "tournament": False},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(s1))
    c1._hud_meta_last_scan = 0.0
    for idx, wall in enumerate((10000.0, 10020.0, 10040.0, 10400.0)):
        monkeypatch.setattr(time, "time", lambda w=wall: w)
        c1._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert c1.current_coins_raw == "66.76T"
    # +0.50T over 360s (0.1h) = 5.00T/hr (NOT fake +60T/hr)
    assert c1.live_coins_per_hour == pytest.approx(5.0e12, rel=1e-2)

    # Case 2: Initial baseline read too high (662.5T instead of 66.25T) -> 3 consistent lower readings rebase cleanly
    c2 = GemCollector(frames, cfg, event_log_path=tmp_path / "events2.jsonl")
    s2 = iter([
        {"tier": 10, "coins": 662.5e12, "coins_raw": "662.5T", "tournament": False},
        {"tier": 10, "coins": 66.25e12, "coins_raw": "66.25T", "tournament": False},
        {"tier": 10, "coins": 66.26e12, "coins_raw": "66.26T", "tournament": False},
        {"tier": 10, "coins": 66.27e12, "coins_raw": "66.27T", "tournament": False},
        {"tier": 10, "coins": 66.77e12, "coins_raw": "66.77T", "tournament": False},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(s2))
    c2._hud_meta_last_scan = 0.0
    for idx, wall in enumerate((10000.0, 10020.0, 10040.0, 10060.0, 10420.0)):
        monkeypatch.setattr(time, "time", lambda w=wall: w)
        c2._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert c2.current_coins_raw == "66.77T"
    assert c2.live_coins_per_hour == pytest.approx(5.0e12, rel=1e-2)

    # Case 3 (S10): Established rate + two 100x decimal-drop misreads (6.62T -> 662T) must rebase, never inflate Coins/hr
    c3 = GemCollector(frames, cfg, event_log_path=tmp_path / "events3.jsonl")
    s3 = iter([
        {"tier": 10, "coins": 6.62e12, "coins_raw": "6.62T", "tournament": False},
        {"tier": 10, "coins": 6.80e12, "coins_raw": "6.80T", "tournament": False},
        {"tier": 10, "coins": 662.0e12, "coins_raw": "662T", "tournament": False},
        {"tier": 10, "coins": 662.0e12, "coins_raw": "662T", "tournament": False},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(s3))
    c3._hud_meta_last_scan = 0.0
    for idx, wall in enumerate((10000.0, 10360.0, 10380.0, 10400.0)):
        monkeypatch.setattr(time, "time", lambda w=wall: w)
        c3._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert c3.live_coins_per_hour is None  # Rebased cleanly instead of publishing ~6500T/hr fake earnings


def test_live_coins_never_credits_the_jump_back_from_a_tiny_rebased_balance(tmp_path: Path, monkeypatch):
    """Three consistent suffix-less reads ('65.7' = 65.7 coins) rebase low; the next real 65.80T must not count as
    earnings just because the rebased balance sat under the old 1e6 floor of the >1.5x jump guard (live: 120T/hr)."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    samples = iter([
        {"tier": 10, "coins": 65.50e12, "coins_raw": "65.50T", "tournament": False},
        {"tier": 10, "coins": 65.7, "coins_raw": "65.7", "tournament": False},
        {"tier": 10, "coins": 65.75, "coins_raw": "65.75", "tournament": False},
        {"tier": 10, "coins": 65.8, "coins_raw": "65.8", "tournament": False},  # 3rd consistent low read: rebase
        {"tier": 10, "coins": 65.80e12, "coins_raw": "65.80T", "tournament": False},
        {"tier": 10, "coins": 65.81e12, "coins_raw": "65.81T", "tournament": False},
        {"tier": 10, "coins": 65.91e12, "coins_raw": "65.91T", "tournament": False},
    ])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(samples))
    collector._hud_meta_last_scan = 0.0
    for idx, wall in enumerate((10000.0, 10015.0, 10030.0, 10045.0, 10060.0, 10075.0, 10435.0)):
        monkeypatch.setattr(time, "time", lambda w=wall: w)
        collector._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert collector.current_coins_raw == "65.91T"
    # +0.10T over 360s (0.1h) = 1.00T/hr, not ~600T/hr from a ~0 baseline
    assert collector.live_coins_per_hour == pytest.approx(1.0e12, rel=1e-2)


def test_live_coins_guards_the_jump_back_after_a_low_rebase_below_1e6(tmp_path: Path, monkeypatch):
    """Three '850.00' misreads of a flat 850.00K balance rebase low; the real 850K must not count as earnings."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    samples = iter(
        [{"tier": 1, "coins": 850.0e3, "coins_raw": "850.00K", "tournament": False}]
        + [{"tier": 1, "coins": 850.0, "coins_raw": "850.00", "tournament": False}] * 3
        + [{"tier": 1, "coins": 850.0e3, "coins_raw": "850.00K", "tournament": False}] * 4
    )
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(samples))
    collector._hud_meta_last_scan = 0.0
    for idx in range(8):
        monkeypatch.setattr(time, "time", lambda w=10000.0 + idx * 60.0: w)
        collector._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert collector.current_coins == 850.0e3
    assert collector.live_coins_per_hour is None  # flat balance: no earnings, not ~51M/hr


def test_live_coins_stays_guarded_through_intermediate_misreads_after_a_low_rebase(tmp_path: Path, monkeypatch):
    """850.00K read as '850.00' x3 (rebase low), then '85000' x2 (a confirmed jump), then the real 850.00K again."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    samples = iter(
        [{"tier": 1, "coins": 850.0e3, "coins_raw": "850.00K", "tournament": False}]
        + [{"tier": 1, "coins": 850.0, "coins_raw": "850.00", "tournament": False}] * 3
        + [{"tier": 1, "coins": 85000.0, "coins_raw": "85000", "tournament": False}] * 2
        + [{"tier": 1, "coins": 850.0e3, "coins_raw": "850.00K", "tournament": False}] * 4
    )
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(samples))
    collector._hud_meta_last_scan = 0.0
    for idx in range(10):
        monkeypatch.setattr(time, "time", lambda w=10000.0 + idx * 60.0: w)
        collector._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert collector.current_coins == 850.0e3
    assert collector.live_coins_per_hour is None  # flat balance: not ~46M/hr


def test_live_coins_counts_ordinary_growth_from_a_small_balance(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    samples = iter([{"tier": 1, "coins": float(c), "coins_raw": str(c), "tournament": False} for c in range(0, 900, 100)])
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: next(samples))
    collector._hud_meta_last_scan = 0.0
    for idx in range(9):
        monkeypatch.setattr(time, "time", lambda w=10000.0 + idx * 15.0: w)
        collector._step_hud_meta(frames.frame, 1000.0 + idx * 20.0)
    assert collector.current_coins == 800.0
    # +800 over 120s = 24,000/hr; no reading was held back as a >1.5x jump
    assert collector.live_coins_per_hour == pytest.approx(24000.0)


def test_p3_routine_countdown_is_none_off_battle_and_failed_start_backs_off(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["routines"]["auto_claim_daily"] = True
    cfg["routines"]["daily_interval_min"] = 30
    frames = DummyFrames(_battle_frame())
    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    collector.running = True
    collector.battle_live = False

    collector._cfg["routines"]["auto_sync_history"] = True
    st = collector.battle_menu_status()
    assert st["next_auto_sec"]["history"] is not None  # Battle History also runs from Home
    collector.running = False
    assert collector.battle_menu_status()["next_auto_sec"]["history"] is None  # no countdown while stopped
    collector.running = True
    collector._cfg["routines"]["auto_sync_history"] = False  # History is scheduled first; keep it out of the battle check

    # Failed start during battle backs off 30s instead of consuming full 30m interval
    collector.battle_live = True
    collector._auto_routine_next_at["daily_quests"] = 0.0
    monkeypatch.setattr(collector._battle_menu, "start", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("busy")))
    collector._step_auto_routines(1000.0)
    assert collector._auto_routine_next_at["daily_quests"] == pytest.approx(1030.0)



# --- 5. Confirm-surrender guard (P7-T2) -----------------------------------

_CONFIRM_HIT = detectors.ButtonHit(
    rect=(540, 1240, 260, 90), center=(670, 1285), label="SURRENDER", screen="surrender_confirm"
)
_GOOD_META = {"tier": 10, "coins": 100.0, "coins_raw": "100", "tournament": False, "readable": True}


def _confirm_rig(
    monkeypatch,
    *,
    hit=_CONFIRM_HIT,
    meta=_GOOD_META,
    wave=3,
    phase=None,
    mode="iteration",
):
    """Tester parked on CONFIRM_SURRENDER with a tap recorder and a notify recorder."""
    taps: list[str] = []
    notes: list[str] = []
    frame = _confirm_dialog_frame()
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: False)
    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda f: None)
    monkeypatch.setattr(detectors, "detect_surrender_confirm", lambda f: hit)
    monkeypatch.setattr(detectors, "read_battle_hud_meta", lambda f: meta)
    monkeypatch.setattr(detectors, "read_wave_strict", lambda f: wave)

    def fake_tap(pt, fr, *, reason="", input_display=None):
        taps.append(reason)
        return {"x": pt[0], "y": pt[1]}

    tester = SetupTester(
        grab_verified_frame=lambda: (frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=fake_tap,
        log=lambda *a, **kw: None,
        notify=notes.append,
        step_cooldown_sec=0.0,
    )
    if mode == "surrender_only":
        tester.start_surrender(battle_live=True, current_wave=3, max_wave=50)
    else:
        tester.start_iteration(battle_live=False, current_wave=None, max_wave=50)
    if phase is not None:
        tester.phase = phase
    return tester, frame, taps, notes


def _assert_refused(tester, taps, notes):
    assert taps == []
    assert tester.active is False
    assert tester.phase == SetupPhase.ABORTED
    assert len(notes) == 1
    assert "confirm-surrender guard refused" in notes[0]


def test_confirm_guard_refuses_tournament_hud(monkeypatch):
    meta = dict(_GOOD_META, tournament=True)
    tester, frame, taps, notes = _confirm_rig(monkeypatch, meta=meta, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


def test_confirm_guard_refuses_wave_above_cap(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, wave=5758, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


@pytest.mark.parametrize(
    "meta,wave",
    [
        (_GOOD_META, None),
        (dict(_GOOD_META, tier=None), 3),
        (dict(_GOOD_META, readable=False), 3),
    ],
)
def test_confirm_guard_refuses_unreadable_wave_or_tier(monkeypatch, meta, wave):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, meta=meta, wave=wave, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0, known_wave=3)
    _assert_refused(tester, taps, notes)


def test_confirm_guard_refuses_hit_outside_dialog_rect(monkeypatch):
    outside = detectors.ButtonHit(rect=(10, 10, 200, 80), center=(110, 50), label="SURRENDER", screen="surrender_confirm")
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=outside, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


def test_confirm_guard_refuses_hit_straddling_dialog_edge(monkeypatch):
    dx, dy, dw, dh = detectors.scale_rect(detectors.REF_CONFIRM_DIALOG, _confirm_dialog_frame().shape)
    edge = detectors.ButtonHit(
        rect=(dx + dw - 100, dy + 100, 200, 80), center=(dx + dw, dy + 140), label="SURRENDER", screen="surrender_confirm"
    )
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=edge, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


def test_confirm_guard_refuses_unexpected_hit_label(monkeypatch):
    other = detectors.ButtonHit(rect=(540, 1240, 260, 90), center=(670, 1285), label="GO HOME", screen="surrender_confirm")
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=other, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


_DECLINE_HIT = detectors.ButtonHit(
    rect=(627, 1375, 260, 90), center=(757, 1420), label="YES", screen="surrender_confirm", decline_rect=(324, 1405, 34, 28)
)


@pytest.mark.parametrize(
    "kw",
    [{"wave": 5758}, {"meta": dict(_GOOD_META, tournament=True)}, {"wave": None}],
)
def test_a_refused_confirm_backs_out_through_no_and_never_taps_yes(monkeypatch, kw):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=_DECLINE_HIT, phase=SetupPhase.CONFIRM_SURRENDER, **kw)
    points = []
    record = tester._tap
    tester._tap = lambda pt, fr, **k: (points.append(pt), record(pt, fr, **k))[1]
    tester.step(frame, 100.0)
    assert taps == ["setup_test:decline"]
    assert tester.phase == SetupPhase.VERIFY_DECLINE
    # the whole dispatched press (point + jitter + drift) stays inside the label area
    reach = detectors.TAP_JITTER_PX + detectors.TAP_DRIFT_PX
    x, y, w, h = _DECLINE_HIT.decline_rect
    (px, py), = points
    assert x <= px - reach and px + reach < x + w and y <= py - reach and py + reach < y + h
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: True)  # the battle HUD is back
    tester.step(frame, 101.0)
    assert tester.phase == SetupPhase.ABORTED
    assert "battle HUD visible after the decline attempt" in notes[0]
    tester.step(frame, 110.0)
    assert taps == ["setup_test:decline"]


def test_a_decline_that_leaves_the_dialog_open_is_reported_and_never_repeated(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=_DECLINE_HIT, wave=5758, phase=SetupPhase.CONFIRM_SURRENDER)
    now = 100.0
    for _ in range(10):
        tester.step(frame, now)
        now += 5.0
    assert taps == ["setup_test:decline"]
    assert tester.phase == SetupPhase.ABORTED
    assert len(notes) == 1 and "could not verify the dialog closed after the decline tap" in notes[0]


def test_a_decline_whose_reply_was_lost_is_still_verified_and_never_repeated(monkeypatch):
    # The dispatcher returns None when the send went out but its reply was lost: verify anyway, never resend
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=_DECLINE_HIT, wave=5758, phase=SetupPhase.CONFIRM_SURRENDER)
    record = tester._tap
    tester._tap = lambda pt, fr, **k: (record(pt, fr, **k), None)[1]
    tester.step(frame, 100.0)
    assert tester.phase == SetupPhase.VERIFY_DECLINE
    monkeypatch.setattr(detectors, "menu_toggle_visible", lambda f: True)
    tester.step(frame, 101.0)
    assert taps == ["setup_test:decline"]
    assert "battle HUD visible after the decline attempt" in notes[0]


def test_a_decline_label_area_too_small_for_the_press_gets_no_tap(monkeypatch):
    # Half-resolution frame: the 34x28 reference area shrinks to 17x14, too small to keep jitter + drift on the label
    small = dataclasses.replace(_DECLINE_HIT, decline_rect=(162, 702, 17, 14))
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=small, wave=5758, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


def test_a_refused_confirm_without_a_verified_decline_taps_nothing(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, wave=5758, phase=SetupPhase.CONFIRM_SURRENDER)
    tester.step(frame, 100.0)
    _assert_refused(tester, taps, notes)


@pytest.mark.parametrize(
    "lines,has_decline",
    [
        # live END ROUND dialog: the NO partner, tapped inside the button left of the dialog centre
        ([(296, 280, "END ROUND"), (393, 104, "Are you sure you want to end the"), (446, 370, "round?"),
          (644, 587, "Yes"), (645, 224, "No")], True),
        ([(80, 180, "EXIT BATTLE?"), (520, 120, "CANCEL"), (520, 500, "SURRENDER")], True),
        ([(80, 180, "EXIT BATTLE?"), (520, 120, "GO HOME"), (520, 500, "SURRENDER")], False),  # may leave the battle
        ([(80, 180, "EXIT BATTLE?"), (520, 60, "NO"), (520, 200, "CANCEL"), (520, 500, "SURRENDER")], False),  # ambiguous
        # a NO label starting so near the dialog centre that a press on it could reach the other half
        ([(80, 180, "END ROUND?"), (520, 420, "NO"), (520, 480, "YES")], False),
        # a NO label at the crop's right edge: the press could run past the area OCR read
        ([(80, 180, "END ROUND?"), (520, 100, "YES"), (520, 860, "NO")], False),
    ],
)
def test_surrender_confirm_offers_only_a_lone_no_or_cancel_partner(lines, has_decline):
    hit = detectors.detect_surrender_confirm(_confirm_dialog_frame(), lines_fn=lambda c: [lines])
    assert hit is not None
    assert (hit.decline_rect is not None) == has_decline
    if lines[-1][2] == "No":
        # every press (sampled 12 px in, then up to jitter + drift) lands on the live 'No' glyphs (x 322-380, y 1404-1440)
        x, y, w, h = hit.decline_rect
        reach = 12 - detectors.TAP_JITTER_PX - detectors.TAP_DRIFT_PX
        assert 322 <= x + reach and x + w - reach <= 380 and 1404 <= y + reach and y + h - reach <= 1440


def test_confirm_guard_happy_path_taps_once_on_the_fresh_frame(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, phase=SetupPhase.CONFIRM_SURRENDER)
    fresh = frame.copy()  # distinct object from the frame step() is handed
    tester._grab = lambda: (fresh, None)
    seen: list[int] = []
    real = tester._check_wave_and_tourney_guard

    def spy(f, **kw):
        seen.append(id(f))
        return real(f, **kw)

    monkeypatch.setattr(tester, "_check_wave_and_tourney_guard", spy)
    tester.step(frame, 100.0)
    assert taps == ["setup_test:confirm_surrender"]
    assert seen == [id(fresh)]
    assert id(frame) not in seen
    assert notes == []
    assert tester.phase == SetupPhase.TAP_HOME


def test_confirm_guard_covers_surrender_only_open_menu_shortcut(monkeypatch):
    meta = dict(_GOOD_META, tournament=True)
    tester, frame, taps, notes = _confirm_rig(monkeypatch, meta=meta, mode="surrender_only")
    assert tester.phase == SetupPhase.OPEN_MENU
    tester.step(frame, 100.0)  # HUD not visible -> shortcut to CONFIRM_SURRENDER
    assert tester.phase == SetupPhase.CONFIRM_SURRENDER
    tester.step(frame, 101.0)
    _assert_refused(tester, taps, notes)


def test_confirm_dialog_with_spend_wording_is_never_tapped(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, hit=None, phase=SetupPhase.CONFIRM_SURRENDER)
    now = 100.0
    for _ in range(6):
        tester.step(frame, now)
        now += 5.0
    assert taps == []
    assert tester.active is False
    assert tester.phase == SetupPhase.ABORTED
    assert tester.error == "Surrender confirmation dialog not found"
    assert len(notes) == 1



# --- 6. Confirm label and one confirm tap (PR #75 review) --------------------

_REAL_DETECT_SURRENDER_CONFIRM = detectors.detect_surrender_confirm


@pytest.mark.parametrize(
    "lines,label",
    [
        ([(80, 300, "SURRENDER"), (520, 150, "NO"), (520, 500, "YES")], "YES"),
        ([(80, 120, "ARE YOU SURE YOU WANT TO SURRENDER?"), (520, 150, "NO"), (520, 500, "YES")], "YES"),
        ([(80, 300, "SURRENDER"), (300, 120, "LEAVE THIS BATTLE?")], None),
        ([(80, 120, "ARE YOU SURE YOU WANT TO"), (130, 400, "SURRENDER"), (180, 300, "THIS RUN?")], None),
        ([(80, 120, "ARE YOU SURE YOU WANT TO"), (130, 400, "SURRENDER"), (520, 150, "NO"), (520, 500, "YES")], "YES"),
        ([(80, 180, "END ROUND?"), (520, 500, "YES")], None),
        ([(80, 180, "END ROUND?"), (300, 150, "NO"), (520, 500, "YES")], None),
        ([(80, 300, "SURRENDER"), (90, 120, "NO")], None),  # a title beside a stray NO: nothing above the row
        # a wrapped prompt line reading SURRENDER with a stray NO beside it: text continues below, not the action row
        ([(80, 120, "ARE YOU SURE YOU WANT TO"), (130, 500, "SURRENDER"), (130, 120, "NO"), (180, 300, "THIS RUN?")], None),
        # the partner must sit across the dialog's centre, like a real two-button row
        ([(80, 180, "END ROUND?"), (520, 520, "NO"), (520, 700, "YES")], None),
        # prompt text continuing just below a bare SURRENDER line (inside the row band) is not a button row
        ([(80, 120, "ARE YOU SURE YOU WANT TO"), (130, 500, "SURRENDER"), (130, 120, "NO"), (160, 300, "THIS RUN?")], None),
        # the battle wave HUD shows through below the button row inside the crop: still a valid NO / YES row
        ([(80, 180, "END ROUND?"), (520, 150, "NO"), (520, 500, "YES"), (890, 460, "Tier 10"), (930, 460, "Wave 3")], "YES"),
        # HUD-looking text outside the wave panel still vetoes the row
        ([(80, 180, "END ROUND?"), (520, 150, "NO"), (520, 500, "YES"), (890, 60, "Tier 10")], None),
        # non-HUD text inside the wave panel is dialog text: a prompt continuing below SURRENDER still vetoes
        ([(780, 120, "ARE YOU SURE YOU WANT TO"), (850, 500, "SURRENDER"), (850, 120, "NO"), (880, 460, "THIS RUN?")], None),
        # a second confirm label starting inside the panel still makes the row ambiguous
        ([(80, 180, "EXIT BATTLE?"), (880, 120, "NO"), (880, 820, "YES"), (880, 460, "SURRENDER")], None),
        # the HUD never supplies the dialog text above a row
        ([(880, 460, "Tier 10 Wave 3"), (930, 120, "NO"), (930, 820, "SURRENDER")], None),
        # a comma-grouped wave with progress-bar underscores after it is still HUD text
        ([(80, 180, "END ROUND?"), (520, 150, "NO"), (520, 500, "YES"), (890, 460, "Tier 10"), (930, 460, "Wave 5,050___")], "YES"),
        # an amount inside the wave panel is not Tier / Wave text, and one above the HUD row is dialog text
        ([(80, 180, "END ROUND?"), (520, 150, "NO"), (520, 500, "YES"), (934, 460, "133.87K")], None),
        ([(80, 180, "END ROUND?"), (520, 150, "NO"), (520, 500, "YES"), (800, 756, "133.87K")], None),
        # the HUD exemption is for lines below the row only, never inside the row band
        ([(80, 180, "END ROUND?"), (880, 120, "NO"), (880, 820, "YES"), (900, 460, "Wave 3")], None),
        ([(80, 180, "EXIT BATTLE?"), (520, 120, "NO"), (520, 400, "YES"), (520, 700, "SURRENDER")], None),  # ambiguous
        ([(80, 180, "EXIT BATTLE?"), (300, 120, "NO"), (300, 500, "YES"), (520, 120, "CANCEL"), (520, 500, "SURRENDER")], None),
        ([(80, 180, "EXIT BATTLE?"), (520, 120, "GO HOME"), (520, 500, "SURRENDER")], "SURRENDER"),
    ],
)
def test_surrender_confirm_takes_only_a_bare_button_label_below_the_title(lines, label):
    hit = detectors.detect_surrender_confirm(_confirm_dialog_frame(), lines_fn=lambda c: [lines])
    assert (hit.label if hit else None) == label


_LIVE_END_ROUND_LINES = [
    (296, 280, "END ROUND"), (393, 104, "Are you sure you want to end the"), (446, 370, "round?"),
    (644, 587, "Yes"), (645, 224, "No"), (934, 756, "133.87K"),
]


@pytest.mark.parametrize(
    "bright_at,extra,label",
    [
        (None, [], "YES"),
        # every line starting in the dimmed area is HUD behind the modal, however many OCR reads
        (None, [(892, 756, "2.14K")], "YES"),
        # bright pixels anywhere from the HUD row down mean foreground content there: the nothing-below veto holds
        (40, [], None),
        (150, [], None),  # below the HUD row itself, where a line starting inside it may reach
    ],
)
def test_lines_below_the_hud_top_are_exempt_only_while_that_area_is_dimmed(bright_at, extra, label):
    # Live END ROUND dialog: the HUD's HP amount shows through below the Yes / No row, dimmed by the modal (peak ~45)
    frame = _confirm_dialog_frame()
    dx, dy, dw, dh = detectors.REF_CONFIRM_DIALOG
    wx, wy, ww, wh = detectors.REF_WAVE_PANEL
    frame[wy : dy + dh, dx : dx + dw] = 20
    frame[wy + 60 : wy + 90, wx + ww + 40 : wx + ww + 140] = 45
    if bright_at is not None:
        frame[wy + bright_at : wy + bright_at + 8, wx + ww + 40 : wx + ww + 140] = 255
    hit = detectors.detect_surrender_confirm(frame, lines_fn=lambda c: [_LIVE_END_ROUND_LINES + extra])
    assert (hit.label if hit else None) == label


def test_an_action_row_read_from_the_dimmed_hud_area_is_never_tapped(monkeypatch):
    # Lines in the verified-dim area are background behind the modal: they never form the YES / NO row
    tester, frame, taps, notes = _confirm_rig(monkeypatch, phase=SetupPhase.CONFIRM_SURRENDER)
    dx, dy, dw, dh = detectors.REF_CONFIRM_DIALOG
    wx, wy, ww, wh = detectors.REF_WAVE_PANEL
    frame[wy : dy + dh, dx : dx + dw] = 20
    frame[wy + 60 : wy + 90, wx + 40 : wx + 400] = 45
    monkeypatch.setattr(detectors, "detect_surrender_confirm", _REAL_DETECT_SURRENDER_CONFIRM)
    lines = [(80, 180, "END ROUND?"), (900, 150, "NO"), (900, 500, "YES")]
    assert detectors.detect_surrender_confirm(frame, lines_fn=lambda c: [lines]) is None
    # nor do they supply the exit context for an unrelated YES / NO dialog
    other = [(80, 180, "RESET SETTINGS?"), (520, 150, "NO"), (520, 500, "YES"), (900, 460, "END ROUND")]
    assert detectors.detect_surrender_confirm(frame, lines_fn=lambda c: [other]) is None
    monkeypatch.setattr(detectors.ocr, "read_lines", lambda items, **kw: [lines])
    now = 100.0
    for _ in range(10):
        tester.step(frame, now)
        now += 5.0
    assert taps == []
    assert tester.phase == SetupPhase.ABORTED


def test_a_wave_crop_too_dark_to_hold_text_is_not_stretched():
    # A crop peaking at 6 holds no readable text; a bright pixel elsewhere must not let it be amplified into one
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    wx, wy, ww, wh = detectors.REF_WAVE_PANEL
    frame[wy + 10 : wy + wh - 10, wx + 10 : wx + ww - 10] = 6
    frame[wy + detectors.REF_ABILITY_ROW_CLOSED_SHIFT + 50, wx + 50] = 40

    def ocr_fn(crops):
        return ["Tier 10 Wave 3" if int(crops[0].max()) >= 200 else ""] + [""] * (len(crops) - 1)

    assert detectors.read_wave_strict(frame, ocr_fn=ocr_fn) is None


def test_confirm_guard_through_the_real_detector_taps_yes_not_the_title(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, phase=SetupPhase.CONFIRM_SURRENDER)
    monkeypatch.setattr(detectors, "detect_surrender_confirm", _REAL_DETECT_SURRENDER_CONFIRM)
    monkeypatch.setattr(
        detectors.ocr,
        "read_lines",
        lambda items, **kw: [[(80, 300, "SURRENDER"), (520, 150, "NO"), (520, 500, "YES")]],
    )
    tester.step(frame, 100.0)
    assert taps == ["setup_test:confirm_yes"]
    assert notes == []


def test_a_dialog_still_up_after_the_confirm_tap_is_never_tapped_again(monkeypatch):
    tester, frame, taps, notes = _confirm_rig(monkeypatch, phase=SetupPhase.CONFIRM_SURRENDER)
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen("unknown"))
    now = 100.0
    for _ in range(10):
        tester.step(frame, now)
        now += 5.0
    assert taps == ["setup_test:confirm_surrender"]
    assert tester.active is False
    assert tester.phase == SetupPhase.ABORTED
    assert len(notes) == 1


def test_recover_open_run_rejoins_a_hand_started_run_after_battle_live(tmp_path: Path, monkeypatch):
    """A run started by hand has no nav start: its battle_live after the last run_ended opens it, so a restarted
    tray keeps its iteration_id instead of splitting the run."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_path = tmp_path / "events.jsonl"
    clock = [time.time() - 7200.0]
    tel = telemetry.Telemetry(log_path, session_id="before01", now_fn=lambda: clock[0])
    tel.log("Home -> BATTLE", event="home_battle_tapped", tier=10)
    tel.log("Run ended", event="run_ended", tier=10, wave=8186)
    clock[0] += 60.0
    first_live = tel.log("Battle live", event="battle_live")
    tel.log("Ad Gem collected", event="ad_gem_collected")
    clock[0] += 600.0
    tel.log("Battle live", event="battle_live")  # the menu closed again: not a new run

    rec = telemetry.recover_open_run(log_path)
    assert rec is not None
    assert rec["iteration_id"] == first_live["iteration_id"]
    assert rec["started_at"] == pytest.approx(first_live["ts"])
    assert rec["exact"] is False

    # The restarted tray (collector.__init__ does exactly this) keeps logging into the same run
    tel2 = telemetry.Telemetry(log_path, session_id="after001")
    tel2.resume_iteration(rec["iteration_id"])
    assert tel2.log("Battle live", event="battle_live")["iteration_id"] == first_live["iteration_id"]
    assert tel2.log("Ad Gem collected", event="ad_gem_collected")["iteration_id"] == first_live["iteration_id"]
    tel2.log("Floating Gem collected", event="floating_gem_collected")
    tel2.log("Run ended", event="run_ended", tier=10, wave=8300)
    run = tel2.runs_ledger()["runs"][0]
    assert run["iteration_id"] == first_live["iteration_id"]
    assert (run["ad_gems"], run["floating_gems"]) == (2, 1)


def test_recover_open_run_keeps_the_exact_nav_start_past_later_battle_live(tmp_path: Path):
    log_path = tmp_path / "events.jsonl"
    now = time.time()
    entries = [
        {"ts": now - 7200.0, "event": "home_battle_tapped", "tier": 10, "iteration_id": "iter-0003"},
        {"ts": now - 7199.0, "event": "battle_live", "iteration_id": "iter-0003"},
        {"ts": now - 600.0, "event": "battle_live", "iteration_id": "iter-0003"},
    ]
    log_path.write_text("\n".join(json.dumps(e) for e in entries) + "\n", encoding="utf-8")
    rec = telemetry.recover_open_run(log_path, now=now)
    assert rec == {"started_at": pytest.approx(now - 7200.0), "exact": True, "tier": 10, "iteration_id": "iter-0003"}
