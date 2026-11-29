"""Proves the shared fakes in tests/support/fakes.py behave as documented."""
from __future__ import annotations

from tests.support.fakes import (
    FakeFrames,
    SpyTapper,
    battle_frame,
    blank_frame,
    fake_identify,
    make_app,
    make_collector,
    record_adb_taps,
    tick_now,
)
from towerpilot import detectors, screens


def test_battle_frame_has_hud_and_blank_does_not():
    assert detectors.menu_toggle_visible(battle_frame())
    assert not detectors.menu_toggle_visible(blank_frame())


def test_fake_frames_set_frame_and_grab_counter():
    frames = FakeFrames(blank_frame())
    frames.set_frame(battle_frame())
    assert frames.last_frame_size == (1080, 2560)
    assert frames.adb_grabs == 0
    frames.grab_adb()
    assert frames.adb_grabs == 1
    assert detectors.menu_toggle_visible(frames.latest_or_grab()[0])


def test_make_collector_is_idle_and_step_sets_battle_live(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, _ = make_collector({"mode": "timer"})
    assert collector.status()["running"] is False
    collector.step_once()
    assert collector.battle_live is True


def test_record_adb_taps_captures_nothing_when_harvesting_is_off(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    off = {"mode": "timer", "ad_gems": {"enabled": False}, "floating_gems": {"enabled": False}}
    collector, _ = make_collector(off, frame=battle_frame())
    collector.ad_next_timer_at = 0.0
    collector.fg_next_timer_at = 0.0
    collector.step_once()
    assert sent == []
    assert collector.battle_live is True


def test_spy_tapper_records_and_fires_callback():
    seen = []
    tapper = SpyTapper(on_tap=seen.append)
    tapper.tap("s", 5, 6, cfg={}, reason="r")
    assert tapper.calls == seen
    assert (tapper.calls[0]["x"], tapper.calls[0]["y"], tapper.calls[0]["reason"]) == (5, 6, "r")


def test_fake_identify_follows_sim_and_tick_now_steps(monkeypatch):
    record_adb_taps(monkeypatch)
    sim = {"screen": "home", "tier": 9}
    fake_identify(monkeypatch, sim)
    assert screens.identify(blank_frame()).name == "home"
    sim["screen"] = "cards"
    assert screens.identify(blank_frame()).name == "cards"
    sim["screen"] = "battle"
    assert screens.identify(blank_frame()).name == "battle"
    collector, _ = make_collector()
    tick_now(collector)
    assert collector.battle_live is True


def test_make_app_serves_status_and_applies_overrides(tmp_path):
    app = make_app(tmp_path, cfg_overrides={"mode": "timer"})
    body = app.test_client().get("/api/status").get_json()
    assert body["running"] is False
    assert body["mode"] == "timer"
