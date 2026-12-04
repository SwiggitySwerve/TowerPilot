"""Off-battle harvest: the Home screen's Ad Gem CLAIM is claimed as a verified menu tap.

Harvesting has one entry point (step_once); the screen decides the routine. In battle the
HUD Ad Gem routine runs; on Home the same goal uses the Home rail button, under menu-tap rules
(identified Home on a fresh ADB frame, re-detected target, 16px inset, verified post-condition).
"""
from __future__ import annotations

import copy
import json
import subprocess
import time

import numpy as np

from towerpilot import adb, detectors, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG

from tests.test_collector import FakeFrames, _battle_frame

_HOME_HIT = detectors.AdGemHit(rect=(2, 217, 226, 125), center=(115, 279), text="CLAIM")


def _off_battle_frame() -> np.ndarray:
    return np.zeros((2560, 1080, 3), dtype=np.uint8)


def _setup(monkeypatch, tmp_path, *, screen_name="home"):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False
    state = {"offer": True, "screen": screen_name, "rois": []}

    def fake_detect(frame, *a, **kw):
        state["rois"].append(kw.get("search_roi"))
        return _HOME_HIT if state["offer"] else None

    taps: list[str] = []

    def fake_shell(serial, cmd, **kw):
        taps.append(cmd)
        state["offer"] = False  # the game removes the button once claimed
        return b""

    monkeypatch.setattr(detectors, "detect_ad_gem", fake_detect)
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen(state["screen"]))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", fake_shell)
    log = tmp_path / "events.jsonl"
    collector = GemCollector(
        FakeFrames(_off_battle_frame()), cfg, ad_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0, event_log_path=log
    )
    return collector, state, taps, log


def _events(log) -> list[dict]:
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _advance(collector, sec: float) -> None:
    """Pull every pending deadline back so the next tick acts without sleeping."""
    collector.ad_last_scan -= sec
    collector.ad_cooldown_until -= sec
    if collector._home_ad_due_at is not None:
        collector._home_ad_due_at -= sec
    if collector._home_ad_verify_at is not None:
        collector._home_ad_verify_at -= sec


def test_home_ad_gem_is_tapped_then_counted_only_after_the_button_is_gone(monkeypatch, tmp_path):
    collector, state, taps, log = _setup(monkeypatch, tmp_path)

    collector.step_once()  # spots the Home offer and taps it (zero delay)
    assert len(taps) == 1
    assert collector.ad_count == 0, "a tap alone is not a collection"
    assert state["rois"] and all(roi == detectors.REF_HOME_AD_GEM_ROI for roi in state["rois"])

    _advance(collector, 10.0)
    collector.step_once()  # post-condition: Home still up, button gone
    assert collector.ad_count == 1
    assert len(taps) == 1
    collected = [e for e in _events(log) if e["event"] == "home_ad_gem_collected"]
    assert len(collected) == 1 and collected[0]["context"] == "home"
    assert not any(e["event"] == "ad_gem_collected" for e in _events(log)), "Home gems are not battle-iteration gems"
    tapped = [e for e in _events(log) if e["event"] == "ad_gem_tapped"]
    assert len(tapped) == 1 and tapped[0]["context"] == "home"


def test_home_ad_gem_stays_unverified_when_the_button_does_not_go_away(monkeypatch, tmp_path):
    collector, state, taps, log = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: taps.append(cmd) or b"")  # offer never clears

    collector.step_once()
    _advance(collector, 10.0)
    collector.step_once()

    assert len(taps) == 1
    assert collector.ad_count == 0
    assert any(e["event"] == "ad_gem_unverified" for e in _events(log))
    assert collector.ad_cooldown_until > time.monotonic(), "an unverified claim must back off, not retap"


def test_no_home_tap_off_an_identified_home_screen(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path, screen_name="unknown")

    collector.step_once()
    _advance(collector, 10.0)
    collector.step_once()

    assert taps == []
    assert collector.ad_count == 0


def test_no_home_tap_when_the_foreground_is_blocked(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.mumu.store/Ad", f"{adb.GAME_PKG}/Activity"])

    collector.step_once()

    assert taps == []
    assert collector.ad_count == 0


def test_battle_hud_hands_harvest_back_to_the_battle_routine(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path)
    collector._home_ad_due_at = time.monotonic() + 60.0  # a Home claim was scheduled

    collector._frames.frame = _battle_frame()
    collector.step_once()

    assert collector._home_ad_due_at is None, "the pending Home tap is cancelled"
    assert taps == [] or all(roi is None for roi in state["rois"]), "battle uses the full HUD rail, not the Home ROI"
    assert all(roi is None for roi in state["rois"])


def test_battle_starting_mid_verification_records_the_claim_unverified(monkeypatch, tmp_path):
    collector, state, taps, log = _setup(monkeypatch, tmp_path)
    collector.step_once()  # Home tap; verification pending
    assert collector._home_ad_verify_at is not None

    collector._frames.frame = _battle_frame()
    collector.step_once()

    assert collector._home_ad_verify_at is None
    assert collector.ad_count == 0
    unverified = [e for e in _events(log) if e["event"] == "ad_gem_unverified"]
    assert len(unverified) == 1 and unverified[0]["reason"] == "battle_started"
    assert collector.ad_cooldown_until > time.monotonic()


def test_home_claim_needs_an_exact_claim_label(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path)
    priced = detectors.AdGemHit(rect=_HOME_HIT.rect, center=_HOME_HIT.center, text="BUY CLAIM $4.99")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda frame, *a, **kw: priced)

    collector.step_once()
    _advance(collector, 10.0)
    collector.step_once()

    assert taps == []


def test_home_claim_must_sit_in_the_rail_ad_gem_band(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path)
    low = detectors.AdGemHit(rect=(2, 900, 226, 125), center=(115, 962), text="CLAIM")
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda frame, *a, **kw: low)

    collector.step_once()
    _advance(collector, 10.0)
    collector.step_once()

    assert taps == []


def test_home_harvest_runs_while_a_scan_waits_for_a_paused_run(monkeypatch, tmp_path):
    collector, state, taps, log = _setup(monkeypatch, tmp_path)
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen("home", {"has_resume": True}))
    collector._scanner.request_scan(scope="cards", battle_live=True, queue_if_battle=True)  # default: no paused-run opt-in
    assert collector._scanner.queued

    collector.step_once()

    assert collector._scanner.queued and not collector._scanner.running
    assert len(taps) == 1
    assert any(e["event"] == "ad_gem_tapped" for e in _events(log))


def test_home_routine_is_chosen_by_screen_even_with_the_battle_guard_off(monkeypatch, tmp_path):
    collector, state, taps, log = _setup(monkeypatch, tmp_path)
    collector._cfg["safety"]["battle_only"] = False

    collector.step_once()

    assert state["rois"] and all(roi == detectors.REF_HOME_AD_GEM_ROI for roi in state["rois"])
    assert any(e["event"] == "ad_gem_tapped" and e["context"] == "home" for e in _events(log))


def test_home_gem_counts_in_totals_without_opening_a_battle_iteration(tmp_path):
    from towerpilot.telemetry import Telemetry

    tel = Telemetry(tmp_path / "events.jsonl", session_id="s1", now_fn=lambda: 1_800_000_000.0)
    entry = tel.log("Ad Gem collected (home)", event="home_ad_gem_collected", context="home", count=1)

    assert entry["iteration_id"] is None
    snap = tel.snapshot()
    assert snap["all_time"]["ad_gems"] == 1 and snap["all_time"]["total_gems"] == 1
    assert snap["iterations"] == []


def test_home_harvest_respects_the_ad_gem_toggle(monkeypatch, tmp_path):
    collector, state, taps, _log = _setup(monkeypatch, tmp_path)
    collector._cfg["ad_gems"]["enabled"] = False

    collector.step_once()

    assert taps == []
    assert state["rois"] == []
    assert collector.ad_status == "off"


def test_home_ad_gem_validator_takes_only_digits_and_an_unclipped_button():
    """Sol r2 S1: no currency glyphs, and a contour clipped by the band edge is refused."""
    shape = (2560, 1080, 3)
    good = (2, 217, 226, 125)
    assert screens.validate_home_ad_gem("CLAIM", good, shape)
    assert screens.validate_home_ad_gem("6 CLAIM", good, shape)
    for text in ("€9 CLAIM", "£9 CLAIM", "$9 CLAIM", "BUY CLAIM", "CLAIM $4.99", "Claimed"):
        assert not screens.validate_home_ad_gem(text, good, shape), text
    bx, by, bw, bh = detectors.REF_HOME_AD_GEM_ROI
    assert not screens.validate_home_ad_gem("CLAIM", (2, by, 226, 125), shape), "touches the band's top edge"
    assert not screens.validate_home_ad_gem("CLAIM", (2, by + bh - 125, 226, 125), shape), "touches the band's bottom edge"


def test_home_gem_event_carries_no_run_or_profile_context(tmp_path):
    """Sol r2 S7: even mid-iteration with a profile set, a Home gem is not stamped with either."""
    from towerpilot.telemetry import Telemetry

    tel = Telemetry(tmp_path / "events.jsonl", session_id="s1", now_fn=lambda: 1_800_000_000.0)
    tel.set_profile("farm-default", "Farming")
    tel.log("Battle live", event="battle_live")
    entry = tel.log("Ad Gem collected (home)", event="home_ad_gem_collected", context="home", count=1)

    assert entry["iteration_id"] is None
    assert entry["profile_id"] is None and entry["profile_name"] is None
    assert tel.snapshot()["all_time"]["ad_gems"] == 1




def test_an_ocr_outage_logs_each_scan_error_once_then_a_count_every_5_min(monkeypatch, tmp_path):
    """Live 2026-12-04: with OCR down the 2 s Ad Gem scan logged one error each time (about 3,000 lines). Two errors
    taking turns (Sol S1) are each throttled on their own."""
    collector, _state, taps, log = _setup(monkeypatch, tmp_path)
    real_monotonic, clock = time.monotonic, {"offset": 0.0}
    monkeypatch.setattr(time, "monotonic", lambda: real_monotonic() + clock["offset"])
    raised: list[str] = []

    def down(frame, *a, **kw):
        if len(raised) % 2:
            raised.append("startup")
            raise subprocess.SubprocessError("winocr-warm exited during startup")
        raised.append("timeout")
        raise subprocess.TimeoutExpired("winocr-warm", 1.9 if len(raised) % 4 == 1 else 2.0)

    monkeypatch.setattr(detectors, "detect_ad_gem", down)
    for _ in range(30):
        clock["offset"] += 3.0  # past the 2 s scan interval, well inside 5 min
        collector.step_once()
    errors = [e for e in _events(log) if e["event"] == "ad_gem_error"]
    assert len(raised) == 30 and len(errors) == 2 and taps == []

    clock["offset"] += 300.0
    collector.step_once()
    errors = [e for e in _events(log) if e["event"] == "ad_gem_error"]
    assert len(errors) == 3 and errors[2]["context"] == "home"
    again = raised[-1]
    assert errors[2]["msg"].endswith(f"(repeated {raised[:-1].count(again) - 1}x since last logged)")
