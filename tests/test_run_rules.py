"""Offline unit tests for run rules, GAME STATS ledger scraping and the freeze watch."""
from __future__ import annotations

import copy
import time
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import pytest
import yaml

from app import create_app
from towerpilot import adb, detectors, run_rules
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG


def _battle_frame() -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    # Bright pixels in wave ROI so read_wave_ocr does not short-circuit
    wx, wy, ww, wh = detectors.REF_WAVE_BOX
    cv2.rectangle(frame, (wx + 5, wy + 5), (wx + ww - 5, wy + wh - 5), (255, 255, 255), -1)
    return frame


def _stats_frame() -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    # Bright regions inside upper & coins ROIs so read_end_stats invokes ocr_fn
    ux, uy, uw, uh = detectors.REF_STATS_UPPER
    cx, cy, cw, ch = detectors.REF_STATS_COINS
    cv2.rectangle(frame, (ux + 20, uy + 20), (ux + 200, uy + 80), (240, 240, 240), -1)
    cv2.rectangle(frame, (cx + 20, cy + 20), (cx + 200, cy + 80), (240, 240, 240), -1)
    return frame


class FakeFrames:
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

    def close(self) -> None:
        pass


def test_parse_and_format_coins_case_sensitive_suffixes():
    assert run_rules.parse_coins("17.75T") == 17.75e12
    assert run_rules.parse_coins("4.20q") == 4.20e15
    assert run_rules.parse_coins("4.20Q") == 4.20e18
    assert run_rules.parse_coins("1.5s") == 1.5e21
    assert run_rules.parse_coins("1.5S") == 1.5e24
    assert run_rules.parse_coins("950") == 950.0
    assert run_rules.parse_coins("bad") is None

    assert run_rules.format_coins(17.75e12) == "17.75T"
    assert run_rules.format_coins(4.2e15) == "4.20q"
    assert run_rules.format_coins(4.2e18) == "4.20Q"
    assert run_rules.format_coins(1.5e21) == "1.50s"
    assert run_rules.format_coins(1.5e24) == "1.50S"


def test_parse_end_stats_real_ocr_fixture_and_sum_check():
    upper = "GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter Death defied O times"
    coins = "coins earned ad coins earned total coins 11.84T @ + 5.90T @ = 17.75T @"

    parsed = run_rules.parse_end_stats(upper, coins)
    assert parsed["wave"] == 8996
    assert parsed["tier"] == 9
    assert parsed["highest_wave"] == 9020
    assert parsed["killed_by"] == "Scatter"
    assert parsed["coins_raw"] == "11.84T"
    assert parsed["ad_coins_raw"] == "5.90T"
    assert parsed["total_coins_raw"] == "17.75T"
    assert parsed["coins_verified"] is True

    # Recovers OCR split decimal like "5.9 OT"
    split_coins = "coins earned ad coins earned total coins 11.84T @ + 5.9 OT @ = 17.75T@"
    parsed_split = run_rules.parse_end_stats(upper, split_coins)
    assert parsed_split["ad_coins_raw"] == "5.90T"
    assert parsed_split["coins_verified"] is True

    # Mismatched OCR sum flags coins_verified=False while preserving raw total
    bad_coins = "11.84T + 5.90T = 99.00T"
    parsed_bad = run_rules.parse_end_stats(upper, bad_coins)
    assert parsed_bad["total_coins_raw"] == "99.00T"
    assert parsed_bad["coins_verified"] is False


@pytest.mark.parametrize("total", ["1. 03T", "I.03T", "l.03T"])
def test_a_misread_one_in_the_total_is_repaired(total):
    """Live 2026-12-04 15:00: a run's 1.03T total was stored as "03T" (3T): the 1 was dropped before its decimal."""
    parsed = run_rules.parse_end_stats("GAME STATS Wave 1597 Tier 10", f"691.95B + 345.23B = {total}")
    assert parsed["total_coins_raw"] == "1.03T"
    assert parsed["coins_verified"] is True


def test_a_total_that_adds_up_is_kept_as_read_and_a_lone_total_is_repaired():
    """Sol S1 / S2: the repair never rewrites a line that already adds up, and a total read alone is repaired too."""
    kept = run_rules.parse_end_stats("GAME STATS", "100 + 23 = I.123")
    assert kept["total_coins_raw"] == "123" and kept["coins_verified"] is True
    assert run_rules.parse_end_stats("GAME STATS", "I.03T")["total_coins_raw"] == "1.03T"


@pytest.mark.parametrize("total", ["I.01T", "l.01T", "1. 01T"])
@pytest.mark.parametrize("operands", ["670B + 340B", "1.00T + 4.90B"])
def test_a_misread_total_within_the_sum_tolerance_is_still_repaired(total, operands):
    """Sol S3: "01T" (1T) passes the 3% sum check; a repaired 1.01T that adds up wins, rounded amounts included."""
    parsed = run_rules.parse_end_stats("GAME STATS", f"{operands} = {total}")
    assert parsed["total_coins_raw"] == "1.01T" and parsed["coins_verified"] is True


# The live run_ended record from 2026-12-04 15:00, stored before the leading-1 repair (logs/events.jsonl)
_LIVE_03T_RUN = {
    "event": "run_ended", "tier": 10, "wave": 1597, "coins_raw": "691.95B", "ad_coins_raw": "345.23B",
    "total_coins_raw": "03T", "coins_earned": 691.95e9, "ad_coins_earned": 345.23e9, "total_coins": 3e12,
    "coins_verified": False, "duration_sec": 8229.9, "duration_exact": True, "coins_per_hour": None,
    "coins_per_hour_fmt": None,
}


def test_a_stored_run_whose_total_lost_its_leading_one_is_repaired_once():
    """A run stored as "03T" (3T) before the repair reads 1.03T from its stored amounts, with Coins/hr; a second pass is a no-op."""
    fixed = run_rules.repair_run_coins(_LIVE_03T_RUN)
    assert fixed["total_coins_raw"] == "1.03T" and fixed["total_coins"] == pytest.approx(1.03e12)
    assert fixed["coins_verified"] is True
    assert fixed["coins_per_hour"] == pytest.approx(1.03e12 / (8229.9 / 3600.0))
    assert fixed["coins_per_hour_fmt"] == "450.6B"
    assert _LIVE_03T_RUN["total_coins_raw"] == "03T"  # the stored record itself is left as it was
    assert run_rules.repair_run_coins(fixed) == fixed


def test_a_stored_total_within_the_sum_tolerance_is_repaired_and_coins_per_hour_follows():
    """Sol S3 on stored runs: "01T" (1T) passed the 3% check and got a Coins/hr from 1T; both now come from 1.01T."""
    run = {**_LIVE_03T_RUN, "coins_raw": "670B", "ad_coins_raw": "340B", "total_coins_raw": "01T", "total_coins": 1e12,
           "coins_verified": True, "duration_sec": 3600.0, "coins_per_hour": 1e12, "coins_per_hour_fmt": "1.00T"}
    fixed = run_rules.repair_run_coins(run)
    assert fixed["total_coins_raw"] == "1.01T" and fixed["coins_per_hour_fmt"] == "1.01T"


@pytest.mark.parametrize(
    "coins",
    [
        {"coins_raw": "12.23T", "ad_coins_raw": "6.10T", "total_coins_raw": "18.34T"},  # read right
        {"coins_raw": "100", "ad_coins_raw": "23", "total_coins_raw": "123"},  # adds up as read, no decimal
        {"coins_raw": "691.95B", "ad_coins_raw": "345.23B", "total_coins_raw": "25T"},  # 1.25T does not add up either
        {"coins_raw": None, "ad_coins_raw": None, "total_coins_raw": "03T"},  # nothing to check the total against
        {"coins_raw": "691.95B", "ad_coins_raw": None, "total_coins_raw": "03T"},
        {"coins_raw": None, "ad_coins_raw": None, "total_coins_raw": None},
    ],
)
def test_a_stored_run_is_left_alone_unless_its_repaired_total_adds_up(coins):
    run = {**_LIVE_03T_RUN, **coins}
    assert run_rules.repair_run_coins(run) is run


def test_decide_home_action_conditions_and_midnight_wrap():
    rules = copy.deepcopy(DEFAULT_CONFIG["run_rules"])
    noon = datetime(2026, 11, 26, 12, 0)
    assert run_rules.decide_home_action(noon, runs_restarted=0, rules=rules) == ("battle", "ok")

    # Finish & stop
    rules["finish_and_stop"] = True
    assert run_rules.decide_home_action(noon, runs_restarted=0, rules=rules) == ("hold", "finish_and_stop")
    rules["finish_and_stop"] = False

    # Max runs
    rules["max_runs"] = 3
    assert run_rules.decide_home_action(noon, runs_restarted=2, rules=rules) == ("battle", "ok")
    assert run_rules.decide_home_action(noon, runs_restarted=3, rules=rules) == ("hold", "max_runs")
    rules["max_runs"] = 0

    # Quiet window wrapping midnight (23:00 -> 07:00)
    rules["no_start_enabled"] = True
    rules["no_start_from"] = "23:00"
    rules["no_start_until"] = "07:00"
    assert run_rules.decide_home_action(datetime(2026, 11, 26, 23, 30), runs_restarted=0, rules=rules) == (
        "hold",
        "no_start_window",
    )
    assert run_rules.decide_home_action(datetime(2026, 11, 27, 6, 59), runs_restarted=0, rules=rules) == (
        "hold",
        "no_start_window",
    )
    assert run_rules.decide_home_action(datetime(2026, 11, 27, 7, 0), runs_restarted=0, rules=rules) == (
        "battle",
        "ok",
    )


def test_passive_run_ledger_logs_once_computes_cph_and_notifies(tmp_path: Path, monkeypatch):
    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_home"] = False
    cfg["run_flow"]["auto_battle"] = False
    cfg["run_rules"]["profile_name"] = "T9 eHP"
    cfg["run_rules"]["notify_on_death"] = True

    frames = FakeFrames(_battle_frame())
    home_hit = detectors.ButtonHit(rect=(549, 1663, 449, 148), center=(773, 1737), label="HOME", screen="game_stats")
    toasts: list[tuple[str, str]] = []
    taps: list[str] = []

    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: taps.append(cmd) or b"")
    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda frame: home_hit)
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda frame: run_rules.parse_end_stats(
            "GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter",
            "11.84T + 5.90T = 17.75T",
        ),
    )

    collector = GemCollector(frames, cfg, event_log_path=log_file, on_notify=lambda m, t: toasts.append((m, t)))
    # Simulate a full run that started 3h12m ago
    collector._run_started_at = time.time() - (3 * 3600 + 12 * 60)
    collector._run_start_exact = True
    frames.frame = _stats_frame()

    # Pass 1: passively logs run_ended without tapping anything
    collector.step_once()
    # Pass 2: repeated frame does NOT log duplicate run_ended
    collector.flow_last_scan = 0.0
    collector.step_once()

    assert taps == []
    assert collector.runs_logged == 1
    assert len(toasts) == 1
    assert "T9 W8996" in toasts[0][0]
    assert "17.75T" in toasts[0][0]
    assert "killed by Scatter" in toasts[0][0]

    ledger = collector.runs_ledger()
    assert len(ledger["runs"]) == 1
    run = ledger["runs"][0]
    assert run["tier"] == 9
    assert run["wave"] == 8996
    assert run["profile"] == "T9 eHP"
    assert run["coins_per_hour"] is not None and 5.4e12 < run["coins_per_hour"] < 5.7e12
    assert len(ledger["by_tier"]) == 1
    assert ledger["by_tier"][0]["tier"] == 9
    assert ledger["by_tier"][0]["coins_per_hour_fmt"].endswith("T")

    # Reloaded from JSONL on a fresh collector instance
    reloaded = GemCollector(frames, cfg, event_log_path=log_file)
    assert reloaded.runs_logged == 1
    assert reloaded.runs_ledger()["runs"][0]["wave"] == 8996


def test_mid_run_attach_does_not_inflate_coins_per_hour(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    frames = FakeFrames(_battle_frame())
    home_hit = detectors.ButtonHit(rect=(549, 1663, 449, 148), center=(773, 1737), label="HOME", screen="game_stats")
    monkeypatch.setattr(detectors, "detect_end_stats_home", lambda frame: home_hit)
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda frame: run_rules.parse_end_stats(
            "GAME STATS Wave 5300 Tier 9 Highest Wave: 9020 Killed By Ray",
            "10.00T + 5.00T = 15.00T",
        ),
    )

    collector = GemCollector(frames, cfg, event_log_path=tmp_path / "events.jsonl")
    # First observation is ALREADY in battle (mid-run attach) -> duration_exact is False
    collector.step_once()
    assert collector._run_start_exact is False

    # 10 minutes later the run ends -> logged, but coins_per_hour is NOT inflated
    collector._run_started_at = time.time() - 600.0
    frames.frame = _stats_frame()
    collector.step_once()

    ledger = collector.runs_ledger()
    assert len(ledger["runs"]) == 1
    assert ledger["runs"][0]["duration_exact"] is False
    assert ledger["runs"][0]["coins_per_hour"] is None
    assert ledger["by_tier"][0]["coins_per_hour"] is None


def test_finish_and_stop_still_exits_stats_then_holds_on_home(tmp_path: Path, monkeypatch):
    log_file = tmp_path / "events.jsonl"
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_home"] = True
    cfg["run_flow"]["auto_battle"] = True
    cfg["run_rules"]["finish_and_stop"] = True

    from towerpilot import screens

    frames = FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8))
    stats_scr = screens.Screen(
        "game_stats", {"has_retry": False}, {"home": screens.Target("home", (549, 1663, 449, 148), "HOME", ("home",))}
    )
    home_scr = screens.Screen(
        "home", {"tier": 9}, {"battle": screens.Target("battle", (300, 1970, 510, 160), "BATTLE", ("battle",))}
    )

    screen = {"cur": "stats"}
    monkeypatch.setattr(
        screens,
        "identify",
        lambda f: stats_scr if screen["cur"] == "stats" else (home_scr if screen["cur"] == "home" else screens.Screen("unknown", {}, {})),
    )
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(
        frames,
        cfg,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        event_log_path=log_file,
    )
    # 1) GAME STATS -> HOME still fires even with finish_and_stop armed
    collector.step_once()
    assert len(tapped) == 1
    assert collector.flow_status == "tapped HOME"

    # 2) On Home -> holds instead of tapping BATTLE
    screen["cur"] = "home"
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert len(tapped) == 1
    assert collector.runs_restarted == 0
    assert collector.flow_hold_reason == "finish_and_stop"
    assert "finish & stop" in collector.flow_status


def test_freeze_detection_alerts_once_and_clears_on_wave_advance(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["ad_gems"]["enabled"] = False
    cfg["floating_gems"]["enabled"] = False
    cfg["run_rules"]["freeze_timeout_min"] = 5

    frames = FakeFrames(_battle_frame())
    wave_state = {"val": 420}
    monkeypatch.setattr(detectors, "read_wave_reading", lambda frame: (wave_state["val"], True))
    toasts: list[str] = []

    collector = GemCollector(
        frames,
        cfg,
        wave_scan_interval_sec=0.0,
        event_log_path=tmp_path / "events.jsonl",
        on_notify=lambda m, t: toasts.append(m),
    )
    collector.step_once()
    assert collector.current_wave == 420
    assert collector.frozen is False

    # Simulate wave unchanged for > 5 minutes
    collector._wave_changed_at = time.monotonic() - 310.0
    collector.step_once()
    assert collector.frozen is True
    assert len(toasts) == 1
    assert "420" in toasts[0]

    # Repeated frozen ticks do not spam notifications
    collector.step_once()
    assert len(toasts) == 1

    # Wave advances -> clears frozen flag
    wave_state["val"] = 421
    collector.step_once()
    assert collector.frozen is False
    assert collector.current_wave == 421


def test_api_run_rules_and_runs_endpoints(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    frames = FakeFrames(_battle_frame())
    app = create_app(config_path=cfg_path, frame_source=frames)
    client = app.test_client()
    try:
        # GET /api/runs starts empty
        r0 = client.get("/api/runs")
        assert r0.status_code == 200
        assert r0.get_json() == {"runs": [], "by_tier": []}

        # Update run rules and run_flow via POST /api/run-rules
        upd = client.post(
            "/api/run-rules",
            json={
                "profile_name": "Overnight T9",
                "finish_and_stop": True,
                "max_runs": 4,
                "no_start_enabled": True,
                "no_start_from": "22:30",
                "no_start_until": "06:30",
                "freeze_timeout_min": 15,
                "notify_on_death": False,
                "run_flow": {"auto_home": True, "auto_battle": True},
            },
        )
        assert upd.status_code == 200
        st = upd.get_json()
        assert st["run_rules"] == {
            "profile_name": "Overnight T9",
            "finish_and_stop": True,
            "max_runs": 4,
            "expected_tier": 0,
            "no_start_enabled": True,
            "no_start_from": "22:30",
            "no_start_until": "06:30",
            "freeze_timeout_min": 15,
            "notify_on_death": False,
        }
        assert st["run_flow"]["auto_home"] is True
        assert st["run_flow"]["auto_battle"] is True

        saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
        assert saved["run_rules"]["profile_name"] == "Overnight T9"
        assert saved["run_rules"]["max_runs"] == 4

        # Reset run counter action
        collector = app.extensions["towerpilot"]["collector"]
        collector.runs_restarted = 3
        rst = client.post("/api/run-rules", json={"action": "reset_run_count"})
        assert rst.status_code == 200
        assert rst.get_json()["run_flow"]["runs_restarted"] == 0

        # Invalid values rejected with 400
        for bad in (
            {"max_runs": -1},
            {"no_start_from": "25:00"},
            {"freeze_timeout_min": 500},
            {"profile_name": "x" * 41},
            {"action": "nope"},
            {"unknown_key": 1},
        ):
            res = client.post("/api/run-rules", json=bad)
            assert res.status_code == 400
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_detect_home_battle_extracts_tier_and_end_stats_preserves_retry_rect():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    hit = detectors.detect_home_battle(
        frame,
        ocr_fn=lambda crops: ["BATTLE", "DIFFICULTY Tier 11", "BATTLE"],
    )
    assert hit is not None
    assert hit.tier == 11

    # Draw two green buttons in STATS button band for RETRY and HOME
    cv2.rectangle(frame, (80, 1660), (500, 1810), (40, 220, 40), -1)
    cv2.rectangle(frame, (560, 1660), (980, 1810), (40, 220, 40), -1)
    stats_hit = detectors.detect_end_stats_home(
        frame,
        ocr_fn=lambda crops: ["GAME STATS", "RETRY", "HOME"],
    )
    assert stats_hit is not None
    assert stats_hit.label == "HOME"
    assert stats_hit.retry_rect is not None

    retry_hit = detectors.detect_end_stats_retry(
        frame,
        ocr_fn=lambda crops: ["GAME STATS", "RETRY", "HOME"],
    )
    assert retry_hit is not None
    assert retry_hit.label == "RETRY"

    # RESUME rejected by default, accepted when allow_resume=True, TOURNAMENT always rejected
    assert detectors.detect_home_battle(frame, ocr_fn=lambda c: ["BATTLE", "DIFFICULTY Tier 9", "RESUME"]) is None
    res_hit = detectors.detect_home_battle(
        frame, allow_resume=True, ocr_fn=lambda c: ["BATTLE", "DIFFICULTY Tier 9", "RESUME"]
    )
    assert res_hit is not None and res_hit.label == "RESUME" and res_hit.tier == 9
    assert detectors.detect_home_battle(
        frame, allow_resume=True, ocr_fn=lambda c: ["TOURNAMENT", "DIFFICULTY Tier 9", "RESUME"]
    ) is None


def test_collector_auto_retry_falls_back_to_home_when_holding(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_retry"] = True
    cfg["run_flow"]["auto_home"] = True

    from towerpilot import screens

    frames = FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8))
    retry_rect = (80, 1660, 420, 150)
    stats_scr = screens.Screen(
        "game_stats",
        {"has_retry": True},
        {
            "home": screens.Target("home", (560, 1660, 420, 150), "HOME", ("home",)),
            "retry": screens.Target("retry", retry_rect, "RETRY", ("battle",)),
        },
    )
    monkeypatch.setattr(screens, "identify", lambda f: stats_scr)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(
        frames,
        cfg,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        event_log_path=tmp_path / "events.jsonl",
    )
    # Normal run end -> taps RETRY directly and increments runs_restarted
    collector.step_once()
    assert len(tapped) == 1
    assert collector.flow_status == "tapped RETRY"
    assert collector.runs_restarted == 1

    # Ignored RETRY tap (GAME STATS still visible after cooldown) must NOT double-log run_ended
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Killed By Scatter", "10T + 5T = 15T"),
    )
    collector._stats_logged_for_run = False
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert collector.runs_logged == 1
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert collector.runs_logged == 1  # not double-logged

    # Arm finish_and_stop -> falls back to tapping HOME and PRESERVES hold reason/banner
    cfg2 = copy.deepcopy(cfg)
    cfg2["run_rules"]["finish_and_stop"] = True
    collector.reconfigure(cfg2)
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert collector.flow_hold_reason == "finish_and_stop"
    assert "finish & stop" in collector.flow_status

    # Once on Home (no stats screen), hold status stays visible instead of resetting to 'watching'
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen("unknown", {}, {}))
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert collector.flow_hold_reason == "finish_and_stop"
    assert "finish & stop" in collector.flow_status


def test_collector_auto_resume_and_expected_tier_guard(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"]["auto_battle"] = True
    cfg["run_flow"]["auto_resume"] = True
    cfg["run_rules"]["expected_tier"] = 11

    from towerpilot import screens

    frames = FakeFrames(np.zeros((2560, 1080, 3), dtype=np.uint8))
    state = {"mode": "wrong_tier"}

    def fake_screen(frame):
        if state["mode"] == "wrong_tier":
            return screens.Screen(
                "home", {"tier": 9}, {"battle": screens.Target("battle", (300, 1970, 510, 160), "BATTLE", ("battle",))}
            )
        if state["mode"] == "resume":
            return screens.Screen(
                "home",
                {"tier": 9, "has_resume": True},
                {"resume": screens.Target("resume", (300, 1970, 510, 160), "RESUME", ("battle",))},
            )
        return screens.Screen("unknown", {}, {})

    monkeypatch.setattr(screens, "identify", fake_screen)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    tapped: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: tapped.append(cmd) or b"")

    collector = GemCollector(
        frames,
        cfg,
        flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0,
        event_log_path=tmp_path / "events.jsonl",
    )
    # 1) Wrong tier on Home -> holds with tier_mismatch (no tap!)
    collector.step_once()
    assert tapped == []
    assert collector.flow_hold_reason == "tier_mismatch"
    assert "T9 != T11" in collector.flow_status

    # 2) Crashed run RESUME appears -> taps RESUME even if finish_and_stop is armed
    cfg2 = copy.deepcopy(cfg)
    cfg2["run_rules"]["finish_and_stop"] = True
    collector.reconfigure(cfg2)
    state["mode"] = "resume"
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert len(tapped) == 1
    assert collector.flow_status == "tapped RESUME"
    assert collector.runs_restarted == 0
    assert collector._run_start_exact is False


def test_a_newer_battle_history_run_leads_the_default_run_ledger(tmp_path: Path, monkeypatch):
    """With 50 older live runs, the default ledger used to cut off a newer run imported from game history."""
    collector = GemCollector(FakeFrames(_battle_frame()), copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "events.jsonl")
    old = datetime(2026, 11, 20, 12).timestamp()
    live = [{"ts": old - i * 3600, "tier": 9, "wave": 1000 + i} for i in range(50)]  # newest first, as telemetry gives
    hist = [{"date": "12/1/2026", "tier": 10, "wave": 399}, {"tier": 8, "wave": 7}]  # one newer, one undated
    monkeypatch.setattr(collector._telemetry, "runs_ledger", lambda limit=50: {"runs": live[:limit], "by_tier": []})
    monkeypatch.setattr(collector._history_store, "snapshot", lambda: {"runs": hist})

    runs = collector.runs_ledger()["runs"]

    assert len(runs) == 50
    assert runs[0]["wave"] == 399
    assert [r["wave"] for r in runs[1:]] == [1000 + i for i in range(49)]  # live runs keep their order behind it


def test_a_timestamp_out_of_range_falls_back_to_the_history_date():
    runs = [{"ts": 1e20, "date": "11/2/2026", "wave": 1}, {"date": "12/1/2026", "wave": 2}]
    assert [r["wave"] for r in run_rules.newest_first(runs)] == [2, 1]


def test_summarize_by_tier_computes_median_and_max_cph_and_wave():
    runs = [
        # Short aborted outlier: 0.45T/hr, W1500
        {"tier": 10, "wave": 1500, "profile": "Farming", "total_coins": 0.45e12, "duration_sec": 3600.0, "duration_exact": True, "coins_verified": True},
        # Normal run: 1.72T/hr, W8100
        {"tier": 10, "wave": 8100, "profile": "Farming", "total_coins": 17.2e12, "duration_sec": 36000.0, "duration_exact": True, "coins_verified": True},
        # Best run: 1.80T/hr, W8240
        {"tier": 10, "wave": 8240, "profile": "Farming", "total_coins": 18.0e12, "duration_sec": 36000.0, "duration_exact": True, "coins_verified": True},
        # Inexact duration run: counted in runs & waves, excluded from CPH stats
        {"tier": 10, "wave": 7900, "profile": "Farming", "total_coins": 99.0e12, "duration_sec": 600.0, "duration_exact": False, "coins_verified": True},
    ]
    rows = run_rules.summarize_by_tier(runs)
    assert len(rows) == 1
    row = rows[0]
    assert row["runs"] == 4
    assert row["median_wave"] == 8000
    assert row["best_wave"] == 8240
    assert row["median_coins_per_hour"] == pytest.approx(1.72e12)
    assert row["median_coins_per_hour_fmt"] == "1.72T"
    assert row["max_coins_per_hour"] == pytest.approx(1.80e12)
    assert row["max_coins_per_hour_fmt"] == "1.80T"


def _hist_row(date: str, coins: float, raw: str, cells: str) -> dict:
    return {"source": "battle_history", "date": date, "tier": 10, "tournament": False, "wave": 8186,
            "total_coins": coins, "total_coins_raw": raw, "coins_verified": True, "cells_raw": cells,
            "cells": 1.0, "duration_sec": 39000.0, "duration_exact": True, "coins_per_hour": 1.8e12}


def test_a_battle_history_row_from_another_date_is_not_merged():
    """iter-0057 (ended 12/8, 19.62T) took the 11/27 T10 W8186 row (18.94T, within 5%) and its date and cells."""
    run = {"ts": datetime(2026, 12, 8, 11, 52, 36).timestamp(), "tier": 10, "wave": 8186,
           "total_coins": 19.62e12, "total_coins_raw": "19.62T", "duration_sec": 39131.5, "duration_exact": True}
    old = _hist_row("11/27/2026", 18.94e12, "18.94T", "210.45K")

    merged = run_rules.merge_battle_history_runs([run], [old])

    assert merged[0] == run  # left as it was: no date, cells or history repair borrowed
    assert merged[1] == old  # the other day's row stays its own ledger row


def test_a_battle_history_row_merges_on_the_runs_end_date_or_the_day_before():
    end = datetime(2026, 12, 8, 0, 3).timestamp()  # GAME STATS read just after midnight; the game dated it 12/7
    run = {"ts": end, "tier": 10, "wave": 8186, "total_coins": 19.62e12, "duration_sec": 39000.0, "duration_exact": True}
    prev_day = _hist_row("12/7/2026", 19.62e12, "19.62T", "1K")
    same_day = _hist_row("12/8/2026", 19.60e12, "19.60T", "2K")

    assert run_rules.merge_battle_history_runs([run], [prev_day])[0]["cells_raw"] == "1K"
    merged = run_rules.merge_battle_history_runs([run], [prev_day, same_day])
    assert merged[0]["cells_raw"] == "2K"  # the end date wins over the day before
    assert merged[0]["date"] == "12/8/2026"
    assert merged[1] == prev_day


def _live(ts: datetime, coins: float, **kw) -> dict:
    return {"ts": ts.timestamp(), "tier": 10, "wave": 8186, "total_coins": coins, "duration_sec": 39000.0,
            "duration_exact": True, **kw}


def test_a_run_never_takes_the_day_befores_row_from_that_days_own_run():
    """Runs come newest first: an unsynced run on 12/8 must not take 12/7's row from the 12/7 run."""
    newer = _live(datetime(2026, 12, 8, 0, 20), 19.62e12)  # its own 12/8 row is not synced yet
    older = _live(datetime(2026, 12, 7, 11, 0), 19.60e12)
    row = _hist_row("12/7/2026", 19.60e12, "19.60T", "1K")

    merged = run_rules.merge_battle_history_runs([newer, older], [row])

    assert "cells_raw" not in merged[0]
    assert merged[1]["cells_raw"] == "1K"
    assert len(merged) == 2


def test_the_day_before_is_allowed_only_shortly_after_midnight():
    """Watched GAME STATS reads come within about a minute of the run's end, so a read later in the day is that day's run."""
    row = _hist_row("12/7/2026", 19.62e12, "19.62T", "1K")
    assert run_rules.merge_battle_history_runs([_live(datetime(2026, 12, 8, 0, 59), 19.62e12)], [row])[0]["cells_raw"] == "1K"
    assert "cells_raw" not in run_rules.merge_battle_history_runs([_live(datetime(2026, 12, 8, 1, 0), 19.62e12)], [row])[0]


def test_the_closest_same_day_row_by_coins_wins():
    run = _live(datetime(2026, 12, 8, 11, 52), 19.62e12)
    far = _hist_row("12/8/2026", 19.00e12, "19.00T", "far")
    unknown = {**_hist_row("12/8/2026", 0.0, None, "unknown"), "total_coins": None}
    near = _hist_row("12/8/2026", 19.60e12, "19.60T", "near")

    assert run_rules.merge_battle_history_runs([run], [far, unknown, near])[0]["cells_raw"] == "near"
    assert run_rules.merge_battle_history_runs([run], [unknown, far])[0]["cells_raw"] == "far"
    assert run_rules.merge_battle_history_runs([run], [unknown])[0]["cells_raw"] == "unknown"


def test_a_repaired_duration_moves_the_start_with_it():
    end = datetime(2026, 12, 8, 11, 52, 36).timestamp()
    run = {"ts": end, "tier": 10, "wave": 8186, "total_coins": 19.62e12, "duration_sec": 15622.4,
           "duration_exact": False, "started_at": None}
    merged = run_rules.merge_battle_history_runs([run], [_hist_row("12/8/2026", 19.62e12, "19.62T", "1K")])[0]
    assert merged["reconciled_from_history"] is True
    assert merged["started_at"] == pytest.approx(end - 39000.0, abs=0.01)


def _tourney_row(date: str, coins: float, duration: float, cells: str) -> dict:
    return {"source": "battle_history", "date": date, "tier": 8, "tournament": True, "wave": 1642,
            "total_coins": coins, "total_coins_raw": f"{coins / 1e9:.2f}B", "coins_verified": True, "cells_raw": cells,
            "cells": 1.0, "duration_sec": duration, "duration_exact": True, "coins_per_hour": coins / duration * 3600,
            "profile": "Tournament"}


def _tourney_live(ts: datetime, duration: float) -> dict:
    """A tournament's live ledger row (TOURNAMENT STATS read nothing): no tier, wave or coins; an inexact duration."""
    return {"ts": ts.timestamp(), "tournament": True, "tier": None, "wave": None, "total_coins": None,
            "duration_sec": duration, "duration_exact": False, "ad_gems": 2, "floating_gems": 1, "profile": "Tournament"}


def test_a_live_tournament_row_takes_its_days_tournament_row_by_the_closest_duration():
    """The owner, 2026-12-09: a tournament's gems in a live row that merges with its Battle History row, never twice."""
    live = _tourney_live(datetime(2026, 12, 5, 15, 3), 1250.0)
    farm = _hist_row("12/5/2026", 19.6e12, "19.60T", "9K")
    early = _tourney_row("12/5/2026", 1.6e9, 1192.5, "6.77K")
    late = _tourney_row("12/5/2026", 1.5e9, 1200.0, "6.86K")

    merged = run_rules.merge_battle_history_runs([live], [farm, early, late])  # the closer one listed last

    assert len(merged) == 3
    row = merged[0]
    assert (row["ad_gems"], row["floating_gems"], row["tournament"]) == (2, 1, True)
    assert (row["tier"], row["wave"], row["cells_raw"], row["duration_sec"]) == (8, 1642, "6.86K", 1200.0)
    assert row["total_coins"] == 1.5e9 and row["duration_exact"] is True and row["date"] == "12/5/2026"
    assert farm in merged and early in merged and late not in merged


def test_a_live_tournament_row_never_takes_a_farming_row():
    live = _tourney_live(datetime(2026, 12, 5, 15, 3), 1250.0)
    farm = {**_hist_row("12/5/2026", 1.5e9, "1.50B", "9K"), "tier": None, "wave": None, "duration_sec": 1250.0}
    merged = run_rules.merge_battle_history_runs([live], [farm])
    assert merged == [live, farm]


def test_tournament_durations_compare_in_seconds():
    """Neon (PR #141): 100 s off beats 110 s off, whichever side."""
    live = _tourney_live(datetime(2026, 12, 5, 15, 3), 1200.0)
    shorter = _tourney_row("12/5/2026", 1.5e9, 1100.0, "1K")
    longer = _tourney_row("12/5/2026", 1.6e9, 1310.0, "2K")
    assert run_rules.merge_battle_history_runs([live], [longer, shorter])[0]["cells_raw"] == "1K"


def test_a_tournament_far_from_every_rows_duration_takes_none():
    live = _tourney_live(datetime(2026, 12, 5, 15, 3), 300.0)
    row = _tourney_row("12/5/2026", 1.5e9, 1200.0, "1K")
    assert run_rules.merge_battle_history_runs([live], [row]) == [live, row]


def test_a_later_unsynced_tournament_never_takes_an_earlier_ones_row():
    """Neon (PR #141): live rows come newest first; with the day's later tournament not synced yet, the earlier one
    keeps its own row (tournaments match oldest first, the day's oldest free row when durations cannot tell)."""
    later = {**_tourney_live(datetime(2026, 12, 5, 15, 3), 0.0), "duration_sec": None}
    earlier = {**_tourney_live(datetime(2026, 12, 5, 2, 17), 0.0), "duration_sec": None}
    synced = _tourney_row("12/5/2026", 1.6e9, 1192.5, "1K")
    merged = run_rules.merge_battle_history_runs([later, earlier], [synced])
    assert "cells_raw" not in merged[0] and merged[1]["cells_raw"] == "1K" and len(merged) == 2
