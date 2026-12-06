"""/api/status contract: every producer's output validates against towerpilot.schema.status.StatusModel.

The model is a test-time contract only (no runtime module imports it). The committed JSON Schema fixture makes a
contract change one reviewable diff; regenerate it with ``TP_UPDATE_SCHEMA=1 python -m pytest tests/test_status_contract.py``.
"""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.support.fakes import (
    FakeFrames,
    battle_frame,
    blank_frame,
    fake_identify,
    make_app,
    make_collector,
    record_adb_taps,
    tick_now,
)
from towerpilot import __version__
from towerpilot.schema.status import StatusModel

SCHEMA_FIXTURE = Path(__file__).parent / "fixtures" / "status.schema.json"


def _validate(body: dict) -> StatusModel:
    return StatusModel.model_validate({"version": __version__, **body})


def test_schema_fixture_matches_model():
    schema = StatusModel.model_json_schema()
    if os.environ.get("TP_UPDATE_SCHEMA") == "1":
        SCHEMA_FIXTURE.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    assert SCHEMA_FIXTURE.exists(), "run once with TP_UPDATE_SCHEMA=1 to create the fixture"
    assert json.loads(SCHEMA_FIXTURE.read_text(encoding="utf-8")) == json.loads(json.dumps(schema, sort_keys=True))


def test_flask_status_payload_validates(tmp_path):
    app = make_app(tmp_path, FakeFrames(battle_frame()))
    try:
        body = app.test_client().get("/api/status").get_json()
        assert body["version"] == __version__
        StatusModel.model_validate(body)
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_unknown_top_level_key_is_rejected(tmp_path):
    app = make_app(tmp_path, FakeFrames(battle_frame()))
    try:
        body = app.test_client().get("/api/status").get_json()
    finally:
        app.extensions["towerpilot"]["shutdown"]()
    with pytest.raises(ValidationError):
        StatusModel.model_validate({**body, "surprise": 1})


def test_unknown_nested_key_is_rejected():
    collector, _ = make_collector()
    body = collector.status()
    body["battle"] = {**body["battle"], "surprise": 1}
    with pytest.raises(ValidationError):
        _validate(body)


def test_fresh_off_state_validates():
    collector, _ = make_collector(frame=blank_frame())
    st = _validate(collector.status())
    assert st.running is False


def test_harvesting_on_in_battle_validates(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    collector.running = True
    tick_now(collector)
    st = _validate(collector.status())
    assert st.running is True and st.battle.live is True
    assert st.routines.availability["history"].via == "battle_menu"


def test_off_battle_home_validates(monkeypatch):
    record_adb_taps(monkeypatch)
    fake_identify(monkeypatch, {"screen": "home"})
    collector, _ = make_collector({"run_flow": {"auto_home": True}}, frame=blank_frame())
    collector.running = True
    tick_now(collector)
    st = _validate(collector.status())
    assert st.profile.screen == "home"
    assert st.routines.availability["event_missions"].context == "off_battle"


def test_routine_active_validates(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, _ = make_collector()
    collector.running = True
    assert collector.request_routine("history")["outcome"] == "started"
    st = _validate(collector.status())
    assert st.battle_menu.active is True and st.battle_menu.task == "history"
    assert st.routines.availability["daily_quests"].reason == "routine_active"


def test_scan_queued_validates():
    collector, _ = make_collector()
    collector.running = True
    collector.request_scan(scope="all")
    st = _validate(collector.status())
    assert st.scan.queued is True or st.scan.running is True
    assert st.routines.availability["cards"].reason in (None, "scan_running")


def test_setup_test_idle_validates():
    collector, _ = make_collector()
    st = _validate(collector.status())
    assert st.setup_test.active is False and st.setup_test.phase == "idle"


def test_nav_hold_validates():
    collector, _ = make_collector()
    collector.running = True
    collector.navigator._set_hold("max_runs", collector._rules_cfg())
    st = _validate(collector.status())
    assert st.run_flow.holding is True and st.run_flow.hold_reason == "max_runs"


def test_routines_catalog_lists_registry_in_order():
    from towerpilot.routines import registry

    collector, _ = make_collector()
    st = _validate(collector.status())
    assert [e.id for e in st.routines.catalog] == list(registry.task_ids())
    assert len(st.routines.catalog) == 7
    for entry in st.routines.catalog:
        spec = registry.by_id(entry.id)
        assert entry.label == spec.label
        assert entry.auto_key == (spec.auto.flag_key if spec.auto else None)
        assert entry.interval_key == (spec.auto.interval_key if spec.auto else None)


def test_startup_health_in_the_status_payload_validates(tmp_path):
    from types import SimpleNamespace

    from towerpilot.runtime.startup_health import StartupHealth

    app = make_app(tmp_path, FakeFrames(battle_frame()))
    ext = app.extensions["towerpilot"]
    try:
        assert app.test_client().get("/api/status").get_json()["startup"] is None  # no tray, no check
        ext["startup"] = StartupHealth(
            ext["collector"], SimpleNamespace(serial="127.0.0.1:16384"), harvest_wanted=lambda: True,
            adb_check=lambda frames: (True, None, None), game_check=lambda serial, display: (False, "game_not_on_screen"),
        )
        ext["startup"].poll()
        body = app.test_client().get("/api/status").get_json()
        st = StatusModel.model_validate(body)
        assert st.startup is not None and st.startup.waiting_for == "game in front"
        assert st.startup.detail == "game_not_on_screen" and st.startup.done is False
        assert ext["collector"].heartbeat()["screen"] == "unknown"  # the real collector's lock-free screen read
    finally:
        ext["shutdown"]()
