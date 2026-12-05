"""Labs-style profile slot: selection applies only at run boundaries, and a run keeps its profile."""
from __future__ import annotations

import copy
import json
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from app import create_app
from tests.test_nav import (
    SpyFrames,
    SpyTapper,
    _make_cards_screen,
    _make_game_stats_screen,
    _make_home_screen,
    _point_in_rect,
    _tick_now,
)
from towerpilot import adb, detectors, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.input import TapRefused
from towerpilot.profiles import ProfileStore
from towerpilot.telemetry import Telemetry


def _slot_sim(monkeypatch, start: str):
    """Fake game: battle / game_stats / home / cards, with HOME, RETRY, BATTLE and Cards taps moving between them."""
    sim = {"screen": start, "cards": "Preset 1"}

    def fake_identify(_frame: np.ndarray) -> screens.Screen:
        if sim["screen"] == "game_stats":
            return _make_game_stats_screen(tier=9)
        if sim["screen"] == "home":
            return _make_home_screen(tier=9)
        if sim["screen"] == "cards":
            return _make_cards_screen(active_preset=sim["cards"])
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    def on_tap(rec: dict[str, Any]) -> None:
        x, y, cur = rec["x"], rec["y"], sim["screen"]
        if cur == "game_stats" and _point_in_rect(x, y, screens.REF_STATS_DEFAULT_HOME):
            sim["screen"] = "home"
        elif cur == "game_stats" and _point_in_rect(x, y, screens.REF_STATS_DEFAULT_RETRY):
            sim["screen"] = "battle"
        elif cur == "home" and _point_in_rect(x, y, detectors.REF_HOME_BATTLE_BTN):
            sim["screen"] = "battle"
        elif cur == "home" and _point_in_rect(x, y, screens.REF_NAV_CARDS):
            sim["screen"] = "cards"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_CARDS_DEFAULT_PILLS[2]):
            sim["cards"] = "Preset 3"
        elif cur == "cards" and _point_in_rect(x, y, screens.REF_NAV_HOME):
            sim["screen"] = "home"
        else:
            raise AssertionError(f"Unexpected tap at ({x},{y}) on {cur} ({rec['reason']})")

    monkeypatch.setattr(screens, "identify", fake_identify)
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(
        detectors,
        "read_end_stats",
        lambda _f: run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Highest Wave: 9020 Killed By Scatter", "10T + 5T = 15T"),
    )
    return sim, SpyTapper(on_tap=on_tap)


def _collector(tmp_path: Path, cfg: dict[str, Any], store: ProfileStore, tapper: SpyTapper, **kw: Any) -> GemCollector:
    kw.setdefault("flow_delay_sec", (0.0, 0.0))
    return GemCollector(
        SpyFrames(), cfg, tapper=tapper, max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"), **kw,
    )


def _flow(**on: bool) -> dict[str, bool]:
    return {key: bool(on.get(key, False)) for key in ("auto_home", "auto_battle", "auto_retry", "auto_resume")}


def _racing(collector: GemCollector, order: list[str], threads: list[threading.Thread]):
    """Wrap a store write so a collector tick (holding the nav lock, as _run_loop does) races it."""
    def racing(orig):
        def wrapper(*args, **kwargs):
            def tick() -> None:
                with collector.nav_lock:
                    _tick_now(collector)
                    order.append("tick")
            t = threading.Thread(target=tick)
            threads.append(t)
            t.start()
            t.join(timeout=0.3)
            order.append("write")
            return orig(*args, **kwargs)
        return wrapper
    return racing


def _make_due(collector: GemCollector) -> str:
    """Fast-forward a scheduled start tap's countdown; returns its action key."""
    key, tgt, _due = collector.flow_pending_action
    collector.flow_pending_action = (key, tgt, 0.0)
    return key


def test_queued_profile_applies_only_after_game_stats_and_never_taps_in_battle(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm", "enabled": False, "priority": 10})

    sim, tapper = _slot_sim(monkeypatch, "battle")
    collector = _collector(tmp_path, cfg, store, tapper)

    # The user picks Farm B mid-run: nothing changes while the battle is live
    store.queue_next("farm-b")
    for _ in range(3):
        _tick_now(collector)
    assert tapper.calls == []
    assert store.snapshot()["active_id"] == "farm-default"
    assert store.snapshot()["queued_id"] == "farm-b"
    assert collector.status()["profile"]["next_id"] == "farm-b"

    # Run ends: the run is credited to the old profile, and the switch goes via Home (never a direct RETRY)
    sim["screen"] = "game_stats"
    _tick_now(collector)
    assert sim["screen"] == "home"
    farm = store.get("farm-default")
    assert farm["runtime"]["runs_completed"] == 1
    assert farm["runtime"]["last_result"]["wave"] == 8996
    assert store.snapshot()["active_id"] == "farm-default"

    # Home: Farm B becomes active, BATTLE is tapped, and the queue is consumed
    _tick_now(collector)
    assert sim["screen"] == "battle"
    snap = store.snapshot()
    assert snap["active_id"] == "farm-b" and snap["queued_id"] is None

    # Farm B keeps looping (disabled, and only an equal-priority profile is enabled) with a direct RETRY
    sim["screen"] = "game_stats"
    _tick_now(collector)
    assert sim["screen"] == "battle"
    assert store.get("farm-b")["runtime"]["runs_completed"] == 1
    assert store.snapshot()["active_id"] == "farm-b"
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home", "run_flow:home_battle", "run_flow:end_stats_retry"]


def test_auto_continue_off_goes_home_then_holds_and_releases_on_queue(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.set_auto_continue(False)

    sim, tapper = _slot_sim(monkeypatch, "game_stats")
    collector = _collector(tmp_path, cfg, store, tapper)
    assert collector.status()["profile"]["next_hold"] == "auto_continue_off"

    # Run ends: no RETRY; exits to Home
    _tick_now(collector)
    assert sim["screen"] == "home"
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home"]

    # Home: holds with a clear label and no tap
    _tick_now(collector)
    _tick_now(collector)
    assert len(tapper.calls) == 1
    assert collector.flow_hold_reason == "auto_continue_off"
    assert collector.flow_status == "holding (auto-continue off)"

    # "Run again" queues the active profile: released on the next tick, one run starts
    store.queue_next("farm-default")
    _tick_now(collector)
    assert sim["screen"] == "battle"
    assert store.snapshot()["queued_id"] is None
    assert collector.flow_hold_reason is None

    # Next boundary holds again
    sim["screen"] = "home"
    _tick_now(collector)
    assert len(tapper.calls) == 2
    assert collector.flow_hold_reason == "auto_continue_off"


def test_queued_switch_without_end_stats_home_waits_with_label(tmp_path: Path, monkeypatch):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.queue_next("tier-push")

    _sim, tapper = _slot_sim(monkeypatch, "game_stats")
    collector = _collector(tmp_path, cfg, store, tapper)
    _tick_now(collector)
    assert tapper.calls == []
    assert collector.flow_status == "waiting (Up next needs End Stats -> Home)"


def test_now_only_queues_and_never_changes_the_running_profile(tmp_path: Path, monkeypatch):
    """"now" is accepted for compatibility but queues like "next": the active profile only changes at a start tap."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "data" / "profiles.json")
    store.seed_from_config(cfg)
    sim, tapper = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, tapper)
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames(), collector=collector)
    client = app.test_client()
    try:
        # Off-battle, before any run: still only queued
        body = client.post("/api/profiles/tier-push/activate", json={"mode": "now"}).get_json()
        assert (body["store"]["active_id"], body["store"]["queued_id"]) == ("farm-default", "tier-push")
        client.post("/api/profiles/tier-push/activate", json={"mode": "cancel"})

        # Mid-run (BATTLE tapped, HUD not yet seen): "now" queues; the run is credited to the profile it started with
        _tick_now(collector)
        assert sim["screen"] == "battle"
        body = client.post("/api/profiles/tier-push/activate", json={"mode": "now"}).get_json()
        assert (body["store"]["active_id"], body["store"]["queued_id"]) == ("farm-default", "tier-push")
        sim["screen"] = "game_stats"
        _tick_now(collector)
        assert store.get("farm-default")["runtime"]["runs_completed"] == 1
        assert store.get("tier-push")["runtime"]["runs_completed"] == 0
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_delete_refuses_the_active_profile_and_clears_a_deleted_queue(tmp_path: Path):
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames())
    client = app.test_client()
    ext = app.extensions["towerpilot"]
    try:
        r = client.delete("/api/profiles/farm-default")
        assert r.status_code == 409
        assert "switch to another profile first" in r.get_json()["error"]
        assert ext["profile_store"].snapshot()["active_id"] == "farm-default"

        client.post("/api/profiles/tier-push/activate", json={"mode": "next"})
        assert client.delete("/api/profiles/tier-push").status_code == 200
        assert ext["profile_store"].snapshot()["queued_id"] is None
    finally:
        ext["shutdown"]()


def test_auto_tournament_switch_turns_every_tournament_profile_on_with_no_run_cap(tmp_path: Path):
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames())
    client = app.test_client()
    ext = app.extensions["towerpilot"]
    try:
        r_on = client.post("/api/profile-slot", json={"auto_tournament": True})
        assert r_on.status_code == 200
        tourney = next(p for p in r_on.get_json()["store"]["profiles"] if p["kind"] == "tournament")
        assert tourney["enabled"] is True and tourney["max_runs"] == 0  # the starter's 1-run cap would end it for good
        r_off = client.post("/api/profile-slot", json={"auto_tournament": False})
        assert not any(p["enabled"] for p in r_off.get_json()["store"]["profiles"] if p["kind"] == "tournament")
        for bad in ({"auto_tournament": "yes"}, {"auto_tournament": True, "auto_continue": True}):
            assert client.post("/api/profile-slot", json=bad).status_code == 400
    finally:
        ext["shutdown"]()


def test_auto_tournament_adds_a_tournament_profile_when_there_is_none(tmp_path: Path):
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config({})
    store.delete("tournament")
    snap = store.set_auto_tournament(True)
    added = [p for p in snap["profiles"] if p["kind"] == "tournament"]
    assert len(added) == 1 and added[0]["enabled"] is True and added[0]["max_runs"] == 0
    store.release_tournament_entry()  # the switch's hold on an already-open tournament, released by a closed Home
    assert store.reserve_tournament_entry("A1B2C3D4E5", None) is True
    assert store.reserve_tournament_entry("A1B2C3D4E5", None) is False
    store.release_tournament_entry()
    assert store.snapshot()["tournament_entry"] is None


def test_an_unreadable_store_is_never_replaced_or_written(tmp_path: Path):
    """Sol S2: a store that cannot be read is not reseeded, and the switch and the reservation refuse to write it."""
    path = tmp_path / "profiles.json"
    path.write_text("{not json", encoding="utf-8")
    store = ProfileStore(path)
    store.seed_from_config({})
    assert path.read_text(encoding="utf-8") == "{not json"
    writes = (
        lambda: store.set_auto_tournament(True), lambda: store.reserve_tournament_entry(None, None),
        lambda: store.set_auto_continue(False), lambda: store.queue_next(None),  # Sol S2 (round 3): every write
        lambda: store.upsert({"name": "New", "kind": "farm"}),
    )
    for write in writes:
        with pytest.raises(OSError):
            write()
    assert path.read_text(encoding="utf-8") == "{not json"


def test_an_unreadable_store_answers_profile_writes_with_a_json_error(tmp_path: Path):
    """Audit: a zero-filled profiles.json is never reseeded; every dashboard write answers 503 with a JSON error."""
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    path = data_dir / "profiles.json"
    path.write_bytes(b"\x00" * 512)
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames())
    client = app.test_client()
    try:
        responses = (
            client.post("/api/profiles", json={"name": "New", "kind": "farm"}),
            client.post("/api/profiles/farm-default/activate", json={"mode": "cancel"}),
            client.post("/api/profiles/farm-default/reset"),
            client.delete("/api/profiles/farm-default"),
            client.post("/api/profile-slot", json={"auto_tournament": True}),
        )
        # reset and delete look the profile up in the (empty) store first: not found
        assert [(r.status_code, r.is_json) for r in responses] == [(503, True)] * 2 + [(404, True)] * 2 + [(503, True)]
        assert path.read_bytes() == b"\x00" * 512
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_profile_slot_endpoint_toggles_and_status_reports_next(tmp_path: Path):
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames())
    client = app.test_client()
    ext = app.extensions["towerpilot"]
    try:
        prof = client.get("/api/status").get_json()["profile"]
        assert prof["auto_continue"] is True
        assert (prof["next_id"], prof["next_name"], prof["next_source"], prof["next_wait"], prof["next_hold"]) == (
            "farm-default", "Farming", "loop", None, None,
        )

        r_off = client.post("/api/profile-slot", json={"auto_continue": False})
        assert r_off.status_code == 200
        body = r_off.get_json()
        assert body["store"]["auto_continue"] is False
        assert body["status"]["profile"]["auto_continue"] is False
        assert body["status"]["profile"]["next_hold"] == "auto_continue_off"
        assert ext["profile_store"].snapshot()["auto_continue"] is False

        for bad in ({"auto_continue": "yes"}, {}, {"auto_continue": True, "bogus": 1}, [True]):
            assert client.post("/api/profile-slot", json=bad).status_code == 400
        assert client.post("/api/profile-slot", data="nope", content_type="application/json").status_code == 400
        assert client.post(
            "/api/profile-slot", json={"auto_continue": True}, headers={"Origin": "http://evil.example"}
        ).status_code == 403

        assert client.post("/api/profile-slot", json={"auto_continue": True}).status_code == 200
        client.post("/api/profiles/tier-push/activate", json={"mode": "next"})
        prof = client.get("/api/status").get_json()["profile"]
        assert (prof["next_id"], prof["next_name"], prof["next_source"]) == ("tier-push", "Tier Push", "queued")

        # A queue that cannot start yet waits while the active profile keeps looping
        client.post("/api/profiles/tournament/activate", json={"mode": "next"})
        prof = client.get("/api/status").get_json()["profile"]
        assert (prof["next_id"], prof["next_source"], prof["next_wait"]) == ("farm-default", "loop", "tournament_closed")
    finally:
        ext["shutdown"]()


# --- Review round 1 (S1-S8) --------------------------------------------------


def test_slot_writes_never_land_mid_tick(tmp_path: Path, monkeypatch):
    """Queue and DELETE writes wait for the current tick: its slot pick, start tap and promotion see one state."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "data" / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    _sim, tapper = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, tapper)
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames(), collector=collector)
    client = app.test_client()
    order: list[str] = []
    threads: list[threading.Thread] = []
    racing = _racing(collector, order, threads)
    try:
        monkeypatch.setattr(store, "queue_next", racing(store.queue_next))
        client.post("/api/profiles/farm-b/activate", json={"mode": "now"})
        for t in threads:
            t.join(timeout=5)
        assert order == ["write", "tick"]

        # A profile edit (switching a tournament off) waits for the tick too (Sol S3, round 4)
        order.clear()
        monkeypatch.setattr(store, "upsert", racing(store.upsert))
        client.post("/api/profiles", json={**store.get("tournament"), "enabled": False})
        for t in threads:
            t.join(timeout=5)
        assert order == ["write", "tick"]

        # The DELETE guard and its write share the same lock (a tick may promote a profile to active)
        order.clear()
        monkeypatch.setattr(store, "delete", racing(store.delete))
        client.delete("/api/profiles/tournament")
        for t in threads:
            t.join(timeout=5)
        assert order == ["write", "tick"]
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_scheduled_battle_rechecks_slot_when_due(tmp_path: Path, monkeypatch):
    """S4a: Auto-Continue turned off during the BATTLE countdown cancels the tap."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    sim, tapper = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, tapper, flow_delay_sec=(3.0, 3.0))

    _tick_now(collector)
    assert tapper.calls == [] and collector.flow_pending_action[0] == "home_battle"
    store.set_auto_continue(False)
    _make_due(collector)
    collector.step_once()
    assert tapper.calls == []
    assert sim["screen"] == "home"
    assert collector.flow_pending_action is None
    assert collector.flow_hold_reason == "auto_continue_off"


def test_scheduled_retry_rechecks_slot_when_due(tmp_path: Path, monkeypatch):
    """S4b: queuing another profile during the RETRY countdown cancels RETRY and routes via Home."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    sim, tapper = _slot_sim(monkeypatch, "game_stats")
    collector = _collector(tmp_path, cfg, store, tapper, flow_delay_sec=(3.0, 3.0))

    _tick_now(collector)
    assert tapper.calls == [] and collector.flow_pending_action[0] == "end_stats_retry"
    store.queue_next("tier-push")
    _make_due(collector)
    collector.step_once()
    assert tapper.calls == []
    assert collector.flow_pending_action is None

    _tick_now(collector)
    assert _make_due(collector) == "end_stats_home"
    collector.step_once()
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home"]
    assert sim["screen"] == "home"
    assert store.get("farm-default")["runtime"]["runs_completed"] == 1


def test_unchanged_countdowns_fire_exactly_once(tmp_path: Path, monkeypatch):
    """The start-tap rechecks never block or repeat a BATTLE / RETRY whose slot did not change."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    sim, tapper = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, tapper, flow_delay_sec=(3.0, 3.0))

    _tick_now(collector)
    assert _make_due(collector) == "home_battle"
    collector.step_once()
    sim["screen"] = "game_stats"
    _tick_now(collector)
    assert _make_due(collector) == "end_stats_retry"
    collector.step_once()
    collector.step_once()
    assert [c["reason"] for c in tapper.calls] == ["run_flow:home_battle", "run_flow:end_stats_retry"]
    assert sim["screen"] == "battle"


def test_cancel_during_setup_keeps_previous_profile_active(tmp_path: Path, monkeypatch):
    """S5: a queued profile becomes active only when its run starts; cancelling mid-setup restores the old one."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm", "enabled": False, "presets": {"cards": "Preset 3"}})
    store.queue_next("farm-b")
    sim, tapper = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, tapper)

    _tick_now(collector)
    assert sim["screen"] == "cards"
    assert store.snapshot()["active_id"] == "farm-default"

    store.queue_next(None)
    for _ in range(3):
        _tick_now(collector)
    assert sim["screen"] == "battle"
    assert sim["cards"] == "Preset 1"
    assert store.snapshot()["active_id"] == "farm-default"


def test_status_preview_reports_global_quiet_hold(tmp_path: Path):
    """S6: the Up next preview applies the same run-start rules as navigation."""
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(DEFAULT_CONFIG)
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_rules"].update({"no_start_enabled": True, "no_start_from": "23:00", "no_start_until": "07:00"})
    collector = _collector(tmp_path, cfg, store, SpyTapper(), now_local_fn=lambda: datetime(2026, 11, 27, 23, 30))
    prof = collector.status()["profile"]
    assert (prof["next_source"], prof["next_hold"]) == (None, "no_start_window")


def test_status_reports_done_reason_per_profile(tmp_path: Path):
    """S8: the card's DONE badge comes from the server's completion rule."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.record_run_ended("tier-push", {"wave": 100})
    collector = _collector(tmp_path, cfg, store, SpyTapper())
    assert collector.status()["profile"]["done"] == {"tier-push": "max_runs"}


# --- Review round 2 -----------------------------------------------------------


def test_auto_continue_toggle_is_serialized_with_ticks(tmp_path: Path, monkeypatch):
    """S4: the toggle lands either before a tick's final pick or after its tap, never between them."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "data" / "profiles.json")
    store.seed_from_config(cfg)
    _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, SpyTapper())
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames(), collector=collector)
    order: list[str] = []
    threads: list[threading.Thread] = []
    try:
        monkeypatch.setattr(store, "set_auto_continue", _racing(collector, order, threads)(store.set_auto_continue))
        assert app.test_client().post("/api/profile-slot", json={"auto_continue": False}).status_code == 200
        for t in threads:
            t.join(timeout=5)
        assert order == ["write", "tick"]
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_retry_rechecks_slot_after_its_fresh_stats_scrape(tmp_path: Path, monkeypatch):
    """S4: the scrape just before RETRY can finish the profile and queue its successor; RETRY must not fire."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    farm = store.get("farm-default")
    farm.update({"max_runs": 1, "then": "tier-push"})
    store.upsert(farm)
    _slot_sim(monkeypatch, "game_stats")
    reads = {"n": 0}

    def read_once_late(_f):
        reads["n"] += 1  # the scan's scrape misses; the fresh-frame scrape before RETRY reads it
        if reads["n"] == 1:
            return None
        return run_rules.parse_end_stats("GAME STATS Wave 8996 Tier 9 Killed By Scatter", "10T + 5T = 15T")

    monkeypatch.setattr(detectors, "read_end_stats", read_once_late)
    tapper = SpyTapper()
    collector = _collector(tmp_path, cfg, store, tapper)

    _tick_now(collector)
    assert store.snapshot()["queued_id"] == "tier-push"
    assert tapper.calls == []


def _flaky_activate(monkeypatch, store: ProfileStore, failures: int) -> None:
    real_activate = store.activate
    left = {"n": failures}

    def flaky(pid):
        if left["n"]:
            left["n"] -= 1
            raise PermissionError("profiles.json locked")
        return real_activate(pid)

    monkeypatch.setattr(store, "activate", flaky)


def test_new_active_profile_is_saved_before_the_battle_tap(tmp_path: Path, monkeypatch):
    """N1: the run's profile is saved as active before BATTLE is tapped, so credit survives a restart."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    path = tmp_path / "profiles.json"
    store = ProfileStore(path)
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    sim, tapper = _slot_sim(monkeypatch, "home")
    _flaky_activate(monkeypatch, store, failures=1)
    toasts: list[str] = []
    collector = _collector(tmp_path, cfg, store, tapper, on_notify=lambda m, _t: toasts.append(m))

    # Save fails: no tap, a clear hold, one notification
    _tick_now(collector)
    assert tapper.calls == [] and sim["screen"] == "home"
    assert collector.flow_hold_reason == "profile_save_failed"
    assert collector.flow_status == "holding (profile save failed)"
    assert len(toasts) == 1

    # Retried on the next tick: saved, then tapped
    _tick_now(collector)
    assert sim["screen"] == "battle" and len(tapper.calls) == 1
    assert ProfileStore(path).snapshot()["active_id"] == "farm-b"

    # Restart mid-run: a fresh process credits the run from the store alone
    sim["screen"] = "game_stats"
    restarted = _collector(tmp_path, cfg, ProfileStore(path), SpyTapper())
    _tick_now(restarted)
    assert ProfileStore(path).get("farm-b")["runtime"]["runs_completed"] == 1
    assert ProfileStore(path).get("farm-default")["runtime"]["runs_completed"] == 0


def test_refused_battle_tap_restores_the_previous_active_profile(tmp_path: Path, monkeypatch):
    """N2 + Q2: a BATTLE tap that never went out leaves the store as it was before the attempt, so cancelling the
    queue really cancels; and a later successful start is attributed to the profile that actually starts."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "data" / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    sim, spy = _slot_sim(monkeypatch, "home")
    refuse = {"n": 1}

    class RefusingTapper(SpyTapper):
        def tap(self, *a, **kw):
            if refuse["n"]:
                refuse["n"] -= 1
                raise TapRefused("refused by tapper")
            return spy.tap(*a, **kw)

    log_path = tmp_path / "events.jsonl"
    collector = GemCollector(
        SpyFrames(), cfg, tapper=RefusingTapper(), flow_delay_sec=(0.0, 0.0), max_taps_per_sec=100.0,
        profile_store=store, telemetry=Telemetry(event_log_path=log_path),
    )
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames(), collector=collector)
    client = app.test_client()
    try:
        _tick_now(collector)  # save farm-b OK, tap refused
        assert spy.calls == [] and sim["screen"] == "home"
        assert store.snapshot()["active_id"] == "farm-default"
        # S2: nothing is left pending, so the restored active profile is protected from DELETE straight away
        assert client.delete("/api/profiles/farm-default").status_code == 409

        assert client.post("/api/profiles/farm-b/activate", json={"mode": "cancel"}).status_code == 200
        _tick_now(collector)
        assert sim["screen"] == "battle"
        assert store.snapshot()["active_id"] == "farm-default"
        assert store.get("farm-b")["runtime"]["runs_completed"] == 0

        # Q2: queue farm-b again, refuse once more, then start it: the tap is attributed to farm-b
        sim["screen"] = "home"
        refuse["n"] = 1
        client.post("/api/profiles/farm-b/activate", json={"mode": "next"})
        _tick_now(collector)
        _tick_now(collector)
        assert sim["screen"] == "battle" and store.snapshot()["active_id"] == "farm-b"
        rows = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
        tapped = [r for r in rows if r["event"] == "home_battle_tapped"]
        assert [r.get("profile_id") for r in tapped] == ["farm-default", "farm-b"]
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def _adb_failing_tapper(spy: SpyTapper, *, failures: int, sent: bool) -> SpyTapper:
    """Tapper whose first `failures` taps fail at the ADB layer: `sent=False` is a connect failure (nothing reaches
    the game), `sent=True` a reply timeout after the tap already reached it."""
    left = {"n": failures}

    class AdbFailingTapper(SpyTapper):
        def tap(self, *a, **kw):
            if left["n"]:
                left["n"] -= 1
                if sent:
                    spy.tap(*a, **kw)
                cause = TimeoutError("adb reply timed out") if sent else ConnectionRefusedError("adb connect refused")
                raise TapRefused(f"ADB tap failed: {cause}") from cause
            return spy.tap(*a, **kw)

    return AdbFailingTapper()


def test_adb_connect_failure_settles_on_home_and_cancel_really_cancels(tmp_path: Path, monkeypatch):
    """S3 + N2: a BATTLE whose ADB dispatch failed is settled by the next verified frame. Home still showing means
    it did not land: the previous profile is restored, so a cancel made meanwhile really cancels."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=False))

    _tick_now(collector)
    assert spy.calls == [] and sim["screen"] == "home"

    store.queue_next(None)  # the user cancels while the start is unsettled
    _tick_now(collector)
    assert sim["screen"] == "battle"
    assert store.snapshot()["active_id"] == "farm-default"
    assert [c["reason"] for c in spy.calls] == ["run_flow:home_battle"]


def test_adb_timeout_after_battle_settles_on_battle_and_consumes_the_queue(tmp_path: Path, monkeypatch):
    """NEW: BATTLE reached the game but its ADB reply timed out. The next frame shows battle, so the start is
    confirmed and its queue entry consumed; with Auto-Continue off, GAME STATS then never RETRYs."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.set_auto_continue(False)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=True))

    _tick_now(collector)
    assert sim["screen"] == "battle"
    assert store.snapshot()["queued_id"] == "farm-b"  # not yet confirmed

    _tick_now(collector)  # battle frame confirms the start
    assert store.snapshot()["queued_id"] is None
    assert store.snapshot()["active_id"] == "farm-b"

    sim["screen"] = "game_stats"
    _tick_now(collector)
    assert "run_flow:end_stats_retry" not in [c["reason"] for c in spy.calls]
    assert store.get("farm-b")["runtime"]["runs_completed"] == 1


def test_unsettled_start_taps_nothing_until_a_frame_settles_it(tmp_path: Path, monkeypatch):
    """While a start is unsettled, nav taps nothing on screens that cannot settle it, then resumes once Home does."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_battle=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=False))

    _tick_now(collector)
    sim["screen"] = "cards"  # nav would normally tap Cards -> Home here
    _tick_now(collector)
    _tick_now(collector)
    assert spy.calls == []

    sim["screen"] = "home"
    _tick_now(collector)
    assert sim["screen"] == "battle"
    assert store.snapshot()["active_id"] == "farm-b"  # the queue was still set, so farm-b is re-picked and started


def _queued_farm_b(tmp_path: Path, **flow: bool) -> tuple[dict[str, Any], ProfileStore]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(**flow)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm"})
    store.queue_next("farm-b")
    return cfg, store


def test_pending_start_is_settled_from_the_fresh_adb_frame_not_the_preview(tmp_path: Path, monkeypatch):
    """S4: a stale preview still showing Home must not roll back a start the fresh ADB frame shows in battle."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    truth = screens.identify  # the sim: what a fresh ADB screencap shows

    class StalePreviewFrames(SpyFrames):
        def grab_adb(self):
            fresh = super().grab_adb()
            fresh[0, 0, 0] = 7  # mark fresh ADB frames
            return fresh

    monkeypatch.setattr(screens, "identify", lambda f: truth(f) if f[0, 0, 0] == 7 else _make_home_screen(tier=9))
    collector = GemCollector(
        StalePreviewFrames(), cfg, tapper=_adb_failing_tapper(spy, failures=1, sent=True), flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0, profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )
    _tick_now(collector)  # BATTLE reached the game, ADB reply timed out
    assert sim["screen"] == "battle"
    _tick_now(collector)  # preview: Home; fresh ADB frame: battle
    assert store.snapshot()["active_id"] == "farm-b"
    assert store.snapshot()["queued_id"] is None


def test_start_confirmed_on_game_stats_credits_the_new_run(tmp_path: Path, monkeypatch):
    """S5: confirming via GAME STATS (HUD never seen, previous run's stats already logged) still credits the run."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=True))
    collector._stats_logged_for_run = True  # the previous run's GAME STATS were already logged

    _tick_now(collector)
    sim["screen"] = "game_stats"  # farm-b's run started and ended before its HUD was seen
    collector.flow_cooldown_until = time.monotonic() + 60.0  # a tap cooldown is still in force: the scrape cannot wait
    collector.flow_last_scan = 0.0
    collector.step_once()
    assert store.snapshot()["queued_id"] is None
    assert store.get("farm-b")["runtime"]["runs_completed"] == 1


@pytest.mark.parametrize("stale_hud_ticks", [1, 2])
def test_game_stats_confirmation_behind_a_stale_preview_hud_credits_the_run_once(
    tmp_path: Path, monkeypatch, stale_hud_ticks: int
):
    """S5: settlement credits the run from a fresh GAME STATS frame; no number of stale preview HUD ticks may
    re-arm the once-per-run guard, so the next eligible GAME STATS scrape does not credit the same run again."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    truth = screens.identify

    class StalePreviewFrames(SpyFrames):
        def grab_adb(self):
            fresh = super().grab_adb()
            fresh[0, 0, 0] = 7  # mark fresh ADB frames
            return fresh

    collector = GemCollector(
        StalePreviewFrames(), cfg, tapper=_adb_failing_tapper(spy, failures=1, sent=True), flow_delay_sec=(0.0, 0.0),
        max_taps_per_sec=100.0, profile_store=store, telemetry=Telemetry(event_log_path=tmp_path / "events.jsonl"),
    )
    _tick_now(collector)  # BATTLE reached the game, ADB reply timed out: pending
    sim["screen"] = "game_stats"  # the run already ended; the preview still shows its battle HUD
    monkeypatch.setattr(screens, "identify", lambda f: truth(f) if f[0, 0, 0] == 7 else screens.Screen("battle", {"menu_state": "closed"}, {}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "unknown" if f[0, 0, 0] == 7 else "closed")
    _tick_now(collector)  # settled + credited from the fresh GAME STATS frame
    assert collector.navigator.pending_start_ids == ()
    for _ in range(stale_hud_ticks - 1):
        _tick_now(collector)  # the preview still shows the old run's HUD

    monkeypatch.setattr(screens, "identify", truth)  # the preview catches up: GAME STATS, no HUD
    monkeypatch.setattr(detectors, "side_menu_state", lambda _f: "unknown")
    _tick_now(collector)  # the next eligible GAME STATS scrape
    assert store.get("farm-b")["runtime"]["runs_completed"] == 1
    events = [json.loads(line)["event"] for line in (tmp_path / "events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert events.count("run_ended") == 1


def test_after_a_game_stats_settlement_only_a_fresh_battle_frame_rearms_the_stats_scrape(tmp_path: Path, monkeypatch):
    """A fresh verified HUD after a GAME STATS settlement is a real new run (its GAME STATS are credited); a stale
    preview HUD whose fresh grab still shows GAME STATS is the old run (credited once)."""
    truth = screens.identify

    def settled_on_game_stats(part: str):
        cfg, store = _queued_farm_b(tmp_path / part, auto_battle=True)
        sim, spy = _slot_sim(monkeypatch, "home")
        sim_identify = screens.identify

        class StalePreviewFrames(SpyFrames):
            def grab_adb(self):
                fresh = super().grab_adb()
                fresh[0, 0, 0] = 7  # mark fresh ADB frames
                return fresh

        frames = StalePreviewFrames()
        collector = GemCollector(
            frames, cfg, tapper=_adb_failing_tapper(spy, failures=1, sent=True), flow_delay_sec=(0.0, 0.0),
            max_taps_per_sec=100.0, profile_store=store,
            telemetry=Telemetry(event_log_path=tmp_path / part / "events.jsonl"),
        )
        _tick_now(collector)  # pending
        sim["screen"] = "game_stats"
        monkeypatch.setattr(screens, "identify", lambda f: sim_identify(f) if f[0, 0, 0] == 7 else screens.Screen("battle", {"menu_state": "closed"}, {}))
        monkeypatch.setattr(detectors, "side_menu_state", lambda f: "unknown" if f[0, 0, 0] == 7 else "closed")
        _tick_now(collector)  # settled + credited from the fresh GAME STATS frame (preview: stale HUD)
        assert store.get("farm-b")["runtime"]["runs_completed"] == 1
        return sim, store, frames, collector, sim_identify

    def run_ended_count(part: str) -> int:
        lines = (tmp_path / part / "events.jsonl").read_text(encoding="utf-8").splitlines()
        return [json.loads(line)["event"] for line in lines].count("run_ended")

    # (a) A new run really started (manual BATTLE, or a RETRY whose ADB reply timed out): its GAME STATS count.
    (tmp_path / "a").mkdir()
    sim, store, frames, collector, sim_identify = settled_on_game_stats("a")
    sim["screen"] = "battle"
    _tick_now(collector)  # preview HUD, fresh frame HUD: a real new run
    sim["screen"] = "game_stats"
    monkeypatch.setattr(screens, "identify", sim_identify)
    monkeypatch.setattr(detectors, "side_menu_state", lambda _f: "unknown")
    _tick_now(collector)
    assert store.get("farm-b")["runtime"]["runs_completed"] == 2
    assert run_ended_count("a") == 2

    # (b) The preview HUD is stale: the fresh grab still shows GAME STATS, so the old run is not credited again.
    monkeypatch.setattr(screens, "identify", truth)
    (tmp_path / "b").mkdir()
    sim, store, frames, collector, sim_identify = settled_on_game_stats("b")
    grabs = frames.adb_grabs
    _tick_now(collector)  # preview: stale HUD
    assert frames.adb_grabs == grabs + 1  # the stale HUD was checked against a fresh verified frame
    monkeypatch.setattr(screens, "identify", sim_identify)
    monkeypatch.setattr(detectors, "side_menu_state", lambda _f: "unknown")
    _tick_now(collector)
    assert store.get("farm-b")["runtime"]["runs_completed"] == 1
    assert run_ended_count("b") == 1


def test_confirmed_inexact_start_drops_the_previous_runs_wave(tmp_path: Path, monkeypatch):
    """A start confirmed late (exact=False) is still a new run: the previous run's wave must not carry over."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=True))
    collector.current_wave = 4321  # the previous run's last wave

    _tick_now(collector)
    cfg["run_flow"].update(_flow())
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9, has_resume=True))
    _tick_now(collector)  # confirmed (Home with RESUME)
    assert collector.navigator.pending_start_ids == ()
    assert collector.current_wave is None


def test_hud_with_unverified_foreground_keeps_reporting_the_pending_confirmation(tmp_path: Path, monkeypatch):
    """The preview HUD cannot settle a start: while foreground verification fails, status must not say "in battle"."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=True))

    _tick_now(collector)
    assert sim["screen"] == "battle"
    monkeypatch.setattr(detectors, "side_menu_state", lambda _f: "closed")  # the preview shows the battle HUD
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.mumu.store/Ad", f"{adb.GAME_PKG}/Activity"])
    _tick_now(collector)
    assert collector.navigator.pending_start_ids == ("farm-b", "farm-default")
    assert collector.status()["profile"]["nav_state"] == "waiting (confirming BATTLE start)"


def test_resume_on_home_confirms_a_pending_start_even_with_run_flow_off(tmp_path: Path, monkeypatch):
    """S6 + S10: Home showing RESUME is the paused run that started, and pending starts settle with Run Flow off."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    collector = _collector(tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=True))

    _tick_now(collector)
    cfg["run_flow"].update(_flow())  # the user turns every Run Flow toggle off
    monkeypatch.setattr(screens, "identify", lambda _f: _make_home_screen(tier=9, has_resume=True))
    _tick_now(collector)
    assert store.snapshot()["queued_id"] is None
    assert store.snapshot()["active_id"] == "farm-b"
    assert collector.navigator.pending_start_ids == ()


def test_pending_start_profiles_cannot_be_deleted_and_a_missing_one_does_not_crash(tmp_path: Path, monkeypatch):
    """S7: DELETE refuses both ids of a pending start; a rollback to a profile that vanished anyway just notifies."""
    cfg, store = _queued_farm_b(tmp_path, auto_battle=True)
    sim, spy = _slot_sim(monkeypatch, "home")
    toasts: list[str] = []
    collector = _collector(
        tmp_path, cfg, store, _adb_failing_tapper(spy, failures=1, sent=False), on_notify=lambda m, _t: toasts.append(m),
    )
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=SpyFrames(), collector=collector)
    client = app.test_client()
    try:
        _tick_now(collector)  # pending start (farm-b, previous farm-default)
        assert client.delete("/api/profiles/farm-default").status_code == 409
        assert client.delete("/api/profiles/farm-b").status_code == 409

        store.delete("farm-default")  # gone anyway (store-level)
        _tick_now(collector)  # Home: rollback target is missing -> notify, no exception
        assert any("Could not restore the previous profile" in m for m in toasts)
        assert store.snapshot()["active_id"] == "farm-b"
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_profile_that_cannot_be_saved_never_starts(tmp_path: Path, monkeypatch):
    """Q1: while saving the next profile as active keeps failing, no run starts on it (BATTLE or RETRY)."""
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["run_flow"] = _flow(auto_home=True, auto_battle=True, auto_retry=True)
    store = ProfileStore(tmp_path / "profiles.json")
    store.seed_from_config(cfg)
    store.upsert({"id": "farm-b", "name": "Farm B", "kind": "farm", "max_runs": 1})
    store.queue_next("farm-b")
    sim, tapper = _slot_sim(monkeypatch, "game_stats")
    _flaky_activate(monkeypatch, store, failures=99)
    toasts: list[str] = []
    collector = _collector(tmp_path, cfg, store, tapper, on_notify=lambda m, _t: toasts.append(m))

    for _ in range(5):
        _tick_now(collector)
    assert [c["reason"] for c in tapper.calls] == ["run_flow:end_stats_home"]
    assert sim["screen"] == "home"
    assert store.snapshot()["active_id"] == "farm-default"
    assert store.get("farm-b")["runtime"]["runs_completed"] == 0
    assert collector.flow_hold_reason == "profile_save_failed"
    assert len([m for m in toasts if "Could not save" in m]) == 1
