"""HTTP contract of app.py: patch-route allowlists, forbidden keys, routine/setup-test refusals, loopback guard.

Pins current behaviour (status codes and exact error strings) so a registry-generated allowlist
stays a closed set and Setup Test stays behind request_setup_test. Offline, Flask test client only.
"""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml

import app as app_module
from tests.support.fakes import FakeFrames, blank_frame, make_app, record_adb_taps
from towerpilot import screens

# Typed out on purpose: a registry-derived allowlist must not be able to widen this silently.
EXPECTED_ROUTINES_KEYS = frozenset(
    {
        "auto_sync_history",
        "auto_claim_daily",
        "auto_claim_guild",
        "auto_claim_event",
        "auto_claim_store",
        "history_interval_min",
        "daily_interval_min",
        "guild_interval_min",
        "event_interval_min",
        "store_interval_min",
    }
)

# Config sections / keys that no POST route may change.
FORBIDDEN_TOP_KEYS = ("safety", "allow_taps", "dry_run", "adb", "stream")


@pytest.fixture
def ctx(tmp_path: Path):
    # Overrides force config.yaml onto disk so "unchanged" can be compared byte for byte.
    app = make_app(tmp_path, cfg_overrides={"mode": "ocr"})
    client = app.test_client()
    cfg_path = tmp_path / "config.yaml"
    try:
        yield client, cfg_path, app
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def _err(res, code: int, message: str) -> None:
    assert res.status_code == code, res.get_data(as_text=True)
    assert res.get_json() == {"error": message}


# --- 1. allowlists ---------------------------------------------------------


def test_routines_allowlist_is_the_literal_set():
    assert app_module._ROUTINES_KEYS == EXPECTED_ROUTINES_KEYS


def test_other_allowlists_are_literal_sets():
    assert app_module._HARVEST_TOP_KEYS == frozenset(
        {"running", "mode", "ad_gems", "floating_gems", "run_flow", "run_rules"}
    )
    assert app_module._HARVEST_GEM_KEYS == frozenset({"enabled", "timer_interval_sec"})
    assert app_module._HARVEST_FLOW_KEYS == frozenset({"auto_home", "auto_battle", "auto_retry", "auto_resume"})
    assert app_module._RUN_RULES_KEYS == frozenset(
        {
            "profile_name",
            "finish_and_stop",
            "max_runs",
            "expected_tier",
            "no_start_enabled",
            "no_start_from",
            "no_start_until",
            "freeze_timeout_min",
            "notify_on_death",
        }
    )


@pytest.mark.parametrize("key", sorted(EXPECTED_ROUTINES_KEYS))
def test_every_allowlisted_routines_key_passes_the_allowlist(ctx, key):
    client, _cfg, _app = ctx
    value = True if key.startswith("auto_") else 15
    res = client.post("/api/routines", json={key: value})
    assert res.status_code == 200
    assert res.get_json()["routines"][key] == value


@pytest.mark.parametrize("body", [[1], "text", 3, None])
def test_harvest_rejects_non_object_bodies(ctx, body):
    client, _cfg, _app = ctx
    _err(client.post("/api/harvest", json=body), 400, "JSON object expected")


def test_harvest_rejects_unparseable_body(ctx):
    client, _cfg, _app = ctx
    _err(client.post("/api/harvest", data="nope"), 400, "JSON object expected")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"bogus": 1}, "Unknown fields: bogus"),
        ({"running": "yes"}, "running must be a boolean"),
        ({"mode": "bogus"}, "mode must be one of ('ocr', 'timer')"),
        ({"mode": 3}, "mode must be one of ('ocr', 'timer')"),
        ({"ad_gems": 3}, "ad_gems must be a JSON object"),
        ({"floating_gems": []}, "floating_gems must be a JSON object"),
        ({"ad_gems": {"x": 1}}, "Unknown ad_gems fields: x"),
        ({"floating_gems": {"x": 1}}, "Unknown floating_gems fields: x"),
        ({"ad_gems": {"enabled": "yes"}}, "ad_gems.enabled must be a boolean"),
        ({"ad_gems": {"timer_interval_sec": "x"}}, "ad_gems.timer_interval_sec must be a number"),
        ({"run_flow": 3}, "run_flow must be a JSON object"),
        ({"run_flow": {"x": 1}}, "Unknown run_flow fields: x"),
        ({"run_flow": {"auto_home": "yes"}}, "run_flow.auto_home must be a boolean"),
        ({"run_rules": 3}, "run_rules must be a JSON object"),
        ({"run_rules": {"x": 1}}, "Unknown run_rules fields: x"),
    ],
)
def test_harvest_rejections_use_exact_messages(ctx, body, message):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    _err(client.post("/api/harvest", json=body), 400, message)
    assert cfg_path.read_bytes() == before


@pytest.mark.parametrize("body", [[1], "text", 3])
def test_run_rules_rejects_non_object_bodies(ctx, body):
    client, _cfg, _app = ctx
    _err(client.post("/api/run-rules", json=body), 400, "JSON object expected")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"bogus": 1}, "Unknown fields: bogus"),
        ({"action": "boom"}, "Unknown action: boom"),
        ({"max_runs": "x"}, "run_rules.max_runs must be an integer"),
        ({"finish_and_stop": "x"}, "run_rules.finish_and_stop must be a boolean"),
        ({"run_flow": 3}, "run_flow must be a JSON object"),
        ({"run_flow": {"x": 1}}, "Unknown run_flow fields: x"),
        ({"run_rules": 3}, "run_rules must be a JSON object"),
        ({"run_rules": {"x": 1}}, "Unknown run_rules fields: x"),
    ],
)
def test_run_rules_rejections_use_exact_messages(ctx, body, message):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    _err(client.post("/api/run-rules", json=body), 400, message)
    assert cfg_path.read_bytes() == before


@pytest.mark.parametrize("body", [[1], "text", 3])
def test_routines_rejects_non_object_bodies(ctx, body):
    client, _cfg, _app = ctx
    _err(client.post("/api/routines", json=body), 400, "JSON object expected")


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({"bogus": 1}, "Unknown routines fields: bogus"),
        ({"routines": {"bogus": 1}}, "Unknown routines fields: bogus"),
        ({"routines": 3}, "routines must be a JSON object"),
        ({"auto_sync_history": "yes"}, "routines.auto_sync_history must be a boolean"),
        ({"history_interval_min": "x"}, "routines.history_interval_min must be an integer"),
        ({"history_interval_min": True}, "routines.history_interval_min must be an integer"),
    ],
)
def test_routines_toggle_rejections_use_exact_messages(ctx, body, message):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    _err(client.post("/api/routines", json=body), 400, message)
    assert cfg_path.read_bytes() == before


def test_routines_mixed_valid_and_unknown_key_changes_nothing(ctx):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    _err(client.post("/api/routines", json={"auto_sync_history": True, "bogus": 1}), 400, "Unknown routines fields: bogus")
    assert cfg_path.read_bytes() == before


# --- 2. safety-critical keys are not writable through any POST route ---------


@pytest.mark.parametrize("key", FORBIDDEN_TOP_KEYS)
@pytest.mark.parametrize("route", ["/api/harvest", "/api/run-rules", "/api/routines"])
def test_forbidden_top_level_keys_are_rejected_and_config_unchanged(ctx, key, route):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    prefix = "Unknown routines fields" if route == "/api/routines" else "Unknown fields"
    _err(client.post(route, json={key: {"battle_only": False}}), 400, f"{prefix}: {key}")
    assert cfg_path.read_bytes() == before


@pytest.mark.parametrize("key", FORBIDDEN_TOP_KEYS)
@pytest.mark.parametrize(
    ("route", "section", "prefix"),
    [
        ("/api/harvest", "run_flow", "Unknown run_flow fields"),
        ("/api/harvest", "run_rules", "Unknown run_rules fields"),
        ("/api/harvest", "ad_gems", "Unknown ad_gems fields"),
        ("/api/harvest", "floating_gems", "Unknown floating_gems fields"),
        ("/api/run-rules", "run_flow", "Unknown run_flow fields"),
        ("/api/run-rules", "run_rules", "Unknown run_rules fields"),
        ("/api/routines", "routines", "Unknown routines fields"),
    ],
)
def test_forbidden_keys_nested_in_allowed_sections_are_rejected(ctx, key, route, section, prefix):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    _err(client.post(route, json={section: {key: True}}), 400, f"{prefix}: {key}")
    assert cfg_path.read_bytes() == before


def test_safety_battle_only_is_not_writable_through_the_api(ctx):
    client, cfg_path, app = ctx
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["safety"]["battle_only"] is True
    before = cfg_path.read_bytes()
    attempts = [
        ("/api/harvest", {"safety": {"battle_only": False}}),
        ("/api/harvest", {"run_rules": {"battle_only": False}}),
        ("/api/run-rules", {"safety": {"battle_only": False}}),
        ("/api/run-rules", {"battle_only": False}),
        ("/api/routines", {"safety": {"battle_only": False}}),
        ("/api/routines", {"battle_only": False}),
        ("/api/routines", {"routines": {"battle_only": False}}),
    ]
    for route, body in attempts:
        res = client.post(route, json=body)
        assert res.status_code == 400, (route, body)
    assert cfg_path.read_bytes() == before
    assert yaml.safe_load(cfg_path.read_text(encoding="utf-8"))["safety"]["battle_only"] is True
    assert app.extensions["towerpilot"]["state"]["cfg"]["safety"]["battle_only"] is True

    # A legitimate save through an allowed route leaves the safety section untouched too.
    assert client.post("/api/routines", json={"auto_sync_history": True}).status_code == 200
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert saved["safety"]["battle_only"] is True
    assert saved["routines"]["auto_sync_history"] is True


def test_allowed_posts_do_not_alter_safety_or_tap_flags(ctx):
    client, cfg_path, _app = ctx
    safe_before = {k: yaml.safe_load(cfg_path.read_text(encoding="utf-8")).get(k) for k in FORBIDDEN_TOP_KEYS}
    assert client.post("/api/harvest", json={"mode": "timer", "run_flow": {"auto_home": True}}).status_code == 200
    assert client.post("/api/run-rules", json={"max_runs": 3}).status_code == 200
    assert client.post("/api/routines", json={"auto_claim_daily": True}).status_code == 200
    saved = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    assert {k: saved.get(k) for k in FORBIDDEN_TOP_KEYS} == safe_before


# --- 3. /api/routines run / cancel ------------------------------------------


def test_routines_run_task_must_be_a_string(ctx):
    client, _cfg, _app = ctx
    _err(client.post("/api/routines", json={"action": "run", "task": 3}), 400, "task must be a string")
    _err(client.post("/api/routines", json={"action": "run"}), 400, "task must be a string")


def test_routines_run_unknown_task_is_400_listing_valid_tasks(ctx):
    client, _cfg, _app = ctx
    _err(
        client.post("/api/routines", json={"action": "run", "task": "store"}),
        400,
        "task must be one of ('history', 'cards', 'modules', 'daily_quests', 'guild_rewards', 'event_missions', 'store_gift')",
    )


def test_routines_unknown_action_is_400(ctx):
    client, _cfg, _app = ctx
    _err(client.post("/api/routines", json={"action": "zzz"}), 400, "Unknown action: zzz")


def test_routines_refused_run_is_409_with_the_refusal_message(ctx):
    client, _cfg, _app = ctx
    res = client.post("/api/routines", json={"action": "run", "task": "history"})
    assert res.status_code == 409
    body = res.get_json()
    assert body["error"] == "Turn Gem Harvesting ON before running a routine"
    assert body["routine"]["outcome"] == "refused"
    assert body["routine"]["reason"] == "harvesting_off"
    assert body["routine"]["message"] == body["error"]
    assert body["routine"]["task"] == "history"
    assert body["battle_menu"]["active"] is False


def test_routines_cancel_when_idle_is_200(ctx):
    client, _cfg, _app = ctx
    res = client.post("/api/routines", json={"action": "cancel"})
    assert res.status_code == 200
    assert res.get_json()["battle_menu"]["active"] is False


# --- 4. /api/setup-test ------------------------------------------------------


def test_setup_test_get_reports_idle_and_never_starts(ctx):
    client, _cfg, app = ctx
    collector = app.extensions["towerpilot"]["collector"]
    collector.running = True
    res = client.get("/api/setup-test?action=surrender&max_wave=50")
    assert res.status_code == 200
    assert res.get_json()["active"] is False
    assert client.get("/api/setup-test").get_json()["active"] is False


@pytest.mark.parametrize("method", ["put", "delete", "patch"])
def test_setup_test_other_methods_are_405(ctx, method):
    client, _cfg, _app = ctx
    assert getattr(client, method)("/api/setup-test").status_code == 405


@pytest.mark.parametrize(
    ("body", "code", "message"),
    [
        ([1], 400, "JSON object expected"),
        ({"profile_id": 3}, 400, "profile_id must be a string"),
        ({"action": "zzz"}, 400, "action must be 'start', 'surrender', or 'cancel'"),
        ({"max_wave": 500}, 400, "max_wave must be between 1 and 100"),
        ({"max_wave": 0}, 400, "max_wave must be between 1 and 100"),
        ({}, 409, "Turn Gem Harvesting ON before running a setup test"),
        ({"action": "surrender"}, 409, "Turn Gem Harvesting ON before running a setup test"),
        ({"profile_id": "nope"}, 409, "Turn Gem Harvesting ON before running a setup test"),
    ],
)
def test_setup_test_refusals_with_harvesting_off(ctx, body, code, message):
    client, _cfg, app = ctx
    _err(client.post("/api/setup-test", json=body), code, message)
    assert app.extensions["towerpilot"]["collector"].setup_test_status()["active"] is False


def test_setup_test_unknown_profile_is_404_when_running(ctx):
    client, _cfg, app = ctx
    app.extensions["towerpilot"]["collector"].running = True
    res = client.post("/api/setup-test", json={"action": "start", "profile_id": "nope"})
    assert res.status_code == 404
    assert "nope" in res.get_json()["error"]
    assert app.extensions["towerpilot"]["collector"].setup_test_status()["active"] is False


def test_setup_test_surrender_is_refused_above_the_wave_cap(ctx):
    client, _cfg, app = ctx
    collector = app.extensions["towerpilot"]["collector"]
    collector.running = True
    collector.battle_live = True
    collector.current_wave = 5758
    res = client.post("/api/setup-test", json={"action": "surrender", "max_wave": 50})
    assert res.status_code == 409
    assert "5758" in res.get_json()["error"]
    assert collector.setup_test_status()["active"] is False


def test_setup_test_cancel_is_always_200(ctx):
    client, _cfg, _app = ctx
    res = client.post("/api/setup-test", json={"action": "cancel"})
    assert res.status_code == 200
    assert res.get_json()["setup_test"]["active"] is False


# --- 4b. one screen owner at a time (P7-T1) ------------------------------------


@pytest.fixture
def owner_ctx(tmp_path: Path, monkeypatch):
    sent = record_adb_taps(monkeypatch)
    app = make_app(tmp_path, frame_source=FakeFrames(blank_frame()), cfg_overrides={"mode": "ocr"})
    collector = app.extensions["towerpilot"]["collector"]
    collector.running = True
    try:
        yield app.test_client(), collector, sent
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_scan_request_is_refused_while_a_routine_is_active(owner_ctx):
    client, collector, sent = owner_ctx
    collector._battle_menu.active = True
    _err(
        client.post("/api/account", json={"action": "scan"}),
        409,
        "Cannot start an inventory scan while a Battle Menu routine is active",
    )
    assert not collector._scanner.running and not collector._scanner.queued
    assert sent == []


def test_scan_request_is_refused_while_a_setup_test_is_active(owner_ctx):
    client, collector, sent = owner_ctx
    collector._setup_tester.active = True
    collector._battle_menu.active = True  # the Setup Test is named first
    _err(
        client.post("/api/account", json={"action": "scan"}),
        409,
        "Cannot start an inventory scan while a Setup Test is active",
    )
    assert not collector._scanner.running and not collector._scanner.queued
    assert sent == []


@pytest.mark.parametrize(
    ("setup", "message"),
    [
        ({"_setup_tester.active": True}, "A Setup Test is already active"),
        ({"_scanner.running": True}, "Cannot start a setup test while an inventory scan is running"),
        ({"_scanner.queued": True}, "Cannot start a setup test while an inventory scan is queued"),
    ],
)
def test_setup_test_start_is_refused_while_another_owner_holds_the_screen(owner_ctx, setup, message):
    client, collector, sent = owner_ctx
    for dotted, value in setup.items():
        owner, attr = dotted.split(".")
        setattr(getattr(collector, owner), attr, value)
    was_active = collector._setup_tester.active
    _err(client.post("/api/setup-test", json={"action": "start"}), 409, message)
    assert collector._setup_tester.active is was_active
    assert sent == []


def test_home_routine_is_refused_while_the_navigator_owns_the_screen(owner_ctx, monkeypatch):
    client, collector, sent = owner_ctx
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
    collector._nav.pending_action = object()  # nav.owns_screen()
    res = client.post("/api/routines", json={"action": "run", "task": "event_missions"})
    assert res.status_code == 409
    body = res.get_json()
    assert body["routine"]["reason"] == "nav_owns_screen"
    assert body["error"] == "Cannot start Event Missions while Run Flow is navigating; try again in a moment"
    assert collector._battle_menu.active is False
    assert sent == []


# --- 5. loopback guard -------------------------------------------------------


@pytest.mark.parametrize("host", ["evil.com", "127.0.0.1.evil.com", "localhost@evil.com", "10.0.0.5:8620"])
def test_foreign_host_is_403_on_get_and_post(ctx, host):
    client, _cfg, _app = ctx
    for res in (
        client.get("/api/status", headers={"Host": host}),
        client.get("/", headers={"Host": host}),
        client.post("/api/harvest", json={}, headers={"Host": host}),
    ):
        _err(res, 403, "Untrusted Host header")


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1:8620", "localhost:8620", "[::1]:8620"])
def test_loopback_hosts_are_accepted(ctx, host):
    client, _cfg, _app = ctx
    assert client.get("/api/status", headers={"Host": host}).status_code == 200


@pytest.mark.parametrize("method", ["post", "put", "patch", "delete"])
def test_cross_origin_is_403_on_state_changing_methods(ctx, method):
    client, cfg_path, _app = ctx
    before = cfg_path.read_bytes()
    res = getattr(client, method)("/api/harvest", headers={"Origin": "http://evil.com"})
    _err(res, 403, "Cross-origin request rejected")
    assert cfg_path.read_bytes() == before


def test_cross_origin_delete_on_a_profile_route_is_403(ctx):
    client, _cfg, _app = ctx
    res = client.delete("/api/profiles/farm-default", headers={"Origin": "http://evil.com"})
    _err(res, 403, "Cross-origin request rejected")


def test_cross_origin_referer_is_403_when_origin_is_absent(ctx):
    client, _cfg, _app = ctx
    res = client.post("/api/harvest", json={}, headers={"Referer": "http://evil.com/page"})
    _err(res, 403, "Cross-origin referer rejected")


def test_origin_must_match_port_and_scheme(ctx):
    client, _cfg, _app = ctx
    _err(
        client.post("/api/harvest", json={}, headers={"Origin": "http://localhost:9999"}),
        403,
        "Cross-origin request rejected",
    )
    _err(
        client.post("/api/harvest", json={}, headers={"Origin": "https://localhost"}),
        403,
        "Cross-origin request rejected",
    )


def test_same_origin_post_is_accepted(ctx):
    client, _cfg, _app = ctx
    assert client.post("/api/harvest", json={}, headers={"Origin": "http://localhost"}).status_code == 200
    assert client.post("/api/harvest", json={}, headers={"Referer": "http://localhost/x"}).status_code == 200


def test_present_origin_takes_precedence_over_a_foreign_referer(ctx):
    # Current behaviour: the Referer is only consulted when Origin is absent.
    client, _cfg, _app = ctx
    res = client.post("/api/harvest", json={}, headers={"Origin": "http://localhost", "Referer": "http://evil.com"})
    assert res.status_code == 200


def test_get_requests_ignore_a_foreign_origin(ctx):
    # Current behaviour: Origin/Referer are only checked on POST/PUT/PATCH/DELETE; GET is host-checked only.
    client, _cfg, _app = ctx
    assert client.get("/api/status", headers={"Origin": "http://evil.com"}).status_code == 200


# --- 6. the dashboard shell --------------------------------------------------


def test_index_references_the_static_assets_and_both_are_served(ctx):
    client, _cfg, _app = ctx
    page = client.get("/")
    assert page.status_code == 200
    assert b"/static/style.css" in page.data
    assert b"/static/app.js" in page.data
    assert client.get("/static/style.css").status_code == 200
    assert client.get("/static/app.js").status_code == 200
