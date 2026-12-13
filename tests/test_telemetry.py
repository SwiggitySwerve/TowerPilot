"""Tests for towerpilot.telemetry OTEL event logging and persistent metrics engine."""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.request

import pytest

from tests.support.fakes import make_collector
from towerpilot import run_rules
from towerpilot.gem_rules import timed_gem_rate
from towerpilot.telemetry import (
    SCHEMA_VERSION,
    SERVICE_NAME,
    Telemetry,
    derive_severity,
    otel_event_name,
    recover_open_run,
)

_PROM_NAME_RE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*$")


def test_otel_envelope_and_backwards_compat_keys(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    clock = [1_732_680_000.25]
    tel = Telemetry(log_file, session_id="deadbeef", now_fn=lambda: clock[0])
    tel.set_profile("farm-default", "Farm T9")

    tel.log("Start battle", event="home_battle_tapped", x=540, y=2060, tier=9)
    clock[0] += 12.5
    entry = tel.log("Ad Gem collected (ocr)", event="ad_gem_collected", trigger="ocr", count=1, x=130, y=670)
    clock[0] += 1.0
    tel.log("Tap refused", event="tap_refused", reason="ad_gem:ocr", error="rate_limit")
    clock[0] += 1.0
    tel.log("Holding max runs", event="run_hold", reason="max_runs")
    clock[0] += 1.0
    tel.log("Custom event", event="custom_widget_ping", flag=True)

    # Return value & JSONL file contents match
    lines = [json.loads(line) for line in log_file.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 5

    ad_row = lines[1]
    assert ad_row == entry
    # Backwards-compatible flat keys
    assert ad_row["ts"] == 1_732_680_012.75
    assert isinstance(ad_row["iso"], str) and "T" in ad_row["iso"]
    assert ad_row["event"] == "ad_gem_collected"
    assert ad_row["msg"] == "Ad Gem collected (ocr)"
    assert ad_row["trigger"] == "ocr"
    assert ad_row["count"] == 1
    # Standardized OTEL Log Record fields
    assert ad_row["schema_version"] == SCHEMA_VERSION
    assert ad_row["time_unix_nano"] == int(1_732_680_012.75 * 1_000_000_000)
    assert ad_row["severity_text"] == "INFO"
    assert ad_row["otel_event"] == "towerpilot.gem.ad.collected"
    assert ad_row["service"] == SERVICE_NAME
    assert ad_row["session_id"] == "deadbeef"
    assert ad_row["iteration_id"] == "iter-0001"
    assert ad_row["profile_id"] == "farm-default"
    assert ad_row["profile_name"] == "Farm T9"
    assert ad_row["attributes"] == {"trigger": "ocr", "count": 1, "x": 130, "y": 670}

    # Severity auto-derivation & canonical OTEL event mapping + fallback
    assert lines[0]["otel_event"] == "towerpilot.nav.battle.start"
    assert lines[0]["iteration_id"] == "iter-0001"
    assert lines[2]["severity_text"] == "ERROR"
    assert lines[2]["otel_event"] == "towerpilot.tap.refused"
    assert lines[3]["severity_text"] == "WARN"
    assert lines[3]["otel_event"] == "towerpilot.run.hold"
    assert lines[4]["severity_text"] == "INFO"
    assert lines[4]["otel_event"] == "towerpilot.custom.widget.ping"

    # Direct helper checks
    assert derive_severity("ad_gem_error") == "ERROR"
    assert derive_severity("ad_gem_skipped") == "WARN"
    assert derive_severity("battle_frozen") == "WARN"
    assert derive_severity("info", severity="warning") == "WARN"
    assert otel_event_name("end_stats_retry_tapped") == "towerpilot.nav.retry"
    assert otel_event_name("profile_switched") == "towerpilot.profile.switched"


def test_multi_iteration_persistence_across_restarts(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    clock = [1_732_700_000.0]

    tel1 = Telemetry(log_file, session_id="sess0001", now_fn=lambda: clock[0])
    tel1.set_profile("farm-default", "Farm T9")

    # Iteration 1: nav_step -> BATTLE -> 2 ad gems + 1 floating gem -> run_ended (1 hour, 12T coins)
    e_nav = tel1.log("Select preset", event="nav_step", screen="cards", preset="Preset 1")
    e_start = tel1.log("Tap BATTLE", event="home_battle_tapped", tier=9)
    e_ad1 = tel1.log("Ad gem 1", event="ad_gem_collected", trigger="ocr", count=1)
    e_ad2 = tel1.log("Ad gem 2", event="ad_gem_collected", trigger="ocr", count=2)
    e_fg1 = tel1.log("FG 1", event="floating_gem_collected", trigger="vision", count=1)
    e_end1 = tel1.log(
        "Run ended",
        event="run_ended",
        tier=9,
        wave=6000,
        highest_wave=6200,
        killed_by="Scatter",
        duration_sec=3600.0,
        duration_exact=True,
        total_coins=12e12,
        total_coins_raw="12.00T",
        coins_verified=True,
    )
    assert {e_nav["iteration_id"], e_start["iteration_id"], e_ad1["iteration_id"], e_ad2["iteration_id"], e_fg1["iteration_id"], e_end1["iteration_id"]} == {
        "iter-0001"
    }

    # Iteration 2: switch profile -> RETRY -> 1 ad gem + 2 floating gems + freeze + error -> run_ended (30 min, 6T coins)
    clock[0] += 3700.0
    tel1.log("Switched to push", event="profile_switched", profile_id="tier-push", profile_name="Tier Push")
    e_retry = tel1.log("Tap RETRY", event="end_stats_retry_tapped", tier=11)
    e_ad3 = tel1.log("Ad gem 3", event="ad_gem_collected", trigger="ocr", count=3)
    e_fg2 = tel1.log("FG 2", event="floating_gem_collected", trigger="vision", count=2)
    e_fg3 = tel1.log("FG 3", event="floating_gem_collected", trigger="vision", count=3)
    tel1.log("Ad timer tap", event="ad_gem_attempted", trigger="timer")
    tel1.log("FG timer tap", event="floating_gem_attempted", trigger="timer")
    tel1.log("Frozen", event="battle_frozen", wave=4200)
    tel1.log("OCR error", event="ad_gem_error", error="timeout")
    tel1.log("Hold quiet", event="run_hold", reason="no_start_window")
    e_end2 = tel1.log(
        "Run ended",
        event="run_ended",
        tier=11,
        wave=4500,
        highest_wave=4500,
        killed_by="Boss",
        duration_sec=1800.0,
        duration_exact=True,
        total_coins=6e12,
        total_coins_raw="6.00T",
        coins_verified=True,
    )
    assert {e_retry["iteration_id"], e_ad3["iteration_id"], e_fg2["iteration_id"], e_fg3["iteration_id"], e_end2["iteration_id"]} == {
        "iter-0002"
    }

    # Restart: reload a brand-new Telemetry instance from the same events.jsonl
    clock[0] += 50.0
    tel2 = Telemetry(log_file, session_id="sess0002", now_fn=lambda: clock[0])
    clock[0] += 15.0
    snap = tel2.snapshot()

    # Session counters start fresh at 0 on restart
    assert snap["session"]["session_id"] == "sess0002"
    assert snap["session"]["uptime_sec"] == 15.0
    assert snap["session"]["ad_gems"] == 0
    assert snap["session"]["runs_completed"] == 0

    # All-time counters persisted accurately
    at = snap["all_time"]
    assert at["ad_gems"] == 3
    assert at["floating_gems"] == 3
    assert at["total_collections"] == 6 and at["total_gems"] == 24
    assert at["ad_attempts"] == 1
    assert at["floating_attempts"] == 1
    assert at["runs_completed"] == 2
    assert at["runs_restarted"] == 2
    assert at["nav_taps"] == 1  # schema_version>=1 counts only nav_step (no double-count with *_tapped)
    assert at["holds"] == 1
    assert at["errors"] == 1
    assert at["freezes"] == 1
    assert at["total_coins"] == 18e12
    assert at["total_duration_sec"] == 5400.0

    # Per-profile aggregates persisted accurately
    farm = snap["by_profile"]["farm-default"]
    assert farm["profile_name"] == "Farm T9"
    assert farm["runs"] == 1
    assert farm["ad_gems"] == 2
    assert farm["floating_gems"] == 1
    assert farm["total_collections"] == 3 and farm["total_gems"] == 14
    assert farm["avg_wave"] == 6000
    assert farm["best_wave"] == 6000
    assert farm["total_coins"] == 12e12
    assert farm["coins_per_hour"] == 12e12
    assert farm["coins_per_hour_fmt"] == "12.00T"
    assert farm["gems_per_hour"] == 14.0
    assert farm["avg_duration_sec"] == 3600.0

    push = snap["by_profile"]["tier-push"]
    assert push["runs"] == 1
    assert push["ad_gems"] == 1
    assert push["floating_gems"] == 2
    assert push["total_collections"] == 3 and push["total_gems"] == 10
    assert push["coins_per_hour"] == 12e12
    assert push["gems_per_hour"] == 20.0

    # Iterations array is newest-first with exact per-iteration gem counts
    iters = snap["iterations"]
    assert len(iters) == 2
    assert iters[0]["iteration_id"] == "iter-0002"
    assert iters[0]["profile_id"] == "tier-push"
    assert iters[0]["ad_gems"] == 1
    assert iters[0]["floating_gems"] == 2
    assert iters[0]["coins_per_hour_fmt"] == "12.00T"
    assert iters[1]["iteration_id"] == "iter-0001"
    assert iters[1]["profile_id"] == "farm-default"
    assert iters[1]["ad_gems"] == 2
    assert iters[1]["floating_gems"] == 1

    # by_tier aligns with run_rules.summarize_by_tier
    assert len(snap["by_tier"]) == 2
    assert snap["by_tier"][0]["tier"] == 11
    assert snap["by_tier"][1]["tier"] == 9

    # Next iteration after restart continues monotonically at iter-0003
    e_next = tel2.log("Battle 3", event="home_battle_tapped", tier=9)
    assert e_next["iteration_id"] == "iter-0003"
    # Legacy run_rules.load_run_ledger still parses the OTEL-enriched file cleanly
    ledger = run_rules.load_run_ledger(log_file)
    assert len(ledger) == 2
    assert ledger[0]["wave"] == 4500


def test_legacy_jsonl_backwards_compatibility(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    legacy_rows = [
        json.dumps({"ts": 1700000001.0, "iso": "2025-01-01T00:00:01", "event": "battle_live", "msg": "Battle live"}),
        json.dumps({"ts": 1700000100.0, "iso": "2025-01-01T00:01:40", "event": "ad_gem_collected", "msg": "Ad gem", "trigger": "ocr", "count": 1}),
        json.dumps({"ts": 1700000200.0, "iso": "2025-01-01T00:03:20", "event": "floating_gem_collected", "msg": "FG", "trigger": "vision", "count": 1}),
        "not-valid-json{{{",
        "[1, 2, 3]",
        "",
        json.dumps(
            {
                "ts": 1700003601.0,
                "iso": "2025-01-01T01:00:01",
                "event": "run_ended",
                "msg": "Run ended: T9 W5000",
                "tier": 9,
                "wave": 5000,
                "highest_wave": 5100,
                "killed_by": "Fast",
                "total_coins": 5e12,
                "total_coins_raw": "5.00T",
                "coins_verified": True,
                "duration_sec": 3600.0,
                "duration_exact": True,
                "profile": "Legacy Farm",
            }
        ),
        json.dumps({"ts": 1700003610.0, "iso": "2025-01-01T01:00:10", "event": "capture_error", "msg": "ADB lost"}),
    ]
    log_file.write_text("\n".join(legacy_rows) + "\n", encoding="utf-8")

    tel = Telemetry(log_file, session_id="new00001")
    snap = tel.snapshot()

    assert snap["all_time"]["ad_gems"] == 1
    assert snap["all_time"]["floating_gems"] == 1
    assert snap["all_time"]["runs_completed"] == 1
    assert snap["all_time"]["errors"] == 1
    assert snap["iterations"][0]["iteration_id"] == "legacy-0001"
    assert snap["iterations"][0]["profile_name"] == "Legacy Farm"
    assert snap["iterations"][0]["ad_gems"] == 1
    assert snap["iterations"][0]["floating_gems"] == 1
    assert snap["by_profile"]["Legacy Farm"]["total_gems"] == 8
    assert snap["by_profile"]["Legacy Farm"]["coins_per_hour_fmt"] == "5.00T"


def test_a_stored_run_whose_total_lost_its_leading_one_reloads_repaired(tmp_path, monkeypatch):
    """A run stored before the leading-1 repair (total "03T", 3T): reloaded, history and coin stats count 1.03T."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    coins = {
        "tier": 10, "wave": 1597, "coins_raw": "691.95B", "ad_coins_raw": "345.23B", "total_coins_raw": "03T",
        "total_coins": 3e12, "coins_verified": False, "duration_sec": 8229.9, "duration_exact": True,
        "coins_per_hour": None, "coins_per_hour_fmt": None,
    }
    row = {
        "ts": 1700000000.0, "iso": "2025-01-01T00:00:00", "event": "run_ended", "msg": "Run ended", "schema_version": 1,
        "session_id": "sess0001", "iteration_id": "iter-0001", "profile_id": "farm-default", "profile_name": "Farm",
        "attributes": dict(coins), **coins,
    }
    log_file.write_text(json.dumps(row) + "\n", encoding="utf-8")

    tel = Telemetry(log_file, session_id="repair01")
    snap = tel.snapshot()
    assert snap["all_time"]["total_coins"] == 1.03e12
    farm = snap["by_profile"]["farm-default"]
    assert farm["total_coins"] == 1.03e12 and farm["coins_per_hour_fmt"] == "450.6B"
    assert snap["iterations"][0]["total_coins_raw"] == "1.03T"
    assert snap["by_tier"][0]["coins_per_hour_fmt"] == "450.6B"
    run = tel.runs_ledger()["runs"][0]
    assert (run["total_coins_raw"], run["coins_verified"], run["coins_per_hour_fmt"]) == ("1.03T", True, "450.6B")
    assert json.loads(log_file.read_text(encoding="utf-8"))["total_coins_raw"] == "03T"  # the log itself is never rewritten


def test_prometheus_export_format_and_escaping(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    tel = Telemetry(log_file, session_id="prom1234", now_fn=lambda: 1_732_700_000.0)
    tel.set_profile("p1", 'Farm "T9"\nAlpha\\Beta')
    tel.log("Ad gem", event="ad_gem_collected", trigger="ocr")
    tel.log("Run ended", event="run_ended", tier=9, wave=4000, duration_sec=3600.0, total_coins=4e12, coins_verified=True)

    text = tel.to_prometheus()
    assert text.endswith("\n")
    lines = [line for line in text.splitlines() if line]
    type_lines = [line for line in lines if line.startswith("# TYPE ")]
    help_lines = [line for line in lines if line.startswith("# HELP ")]
    assert len(type_lines) >= 10
    assert len(help_lines) == len(type_lines)

    for line in type_lines:
        _, _, name, mtype = line.split(" ", 3)
        assert _PROM_NAME_RE.match(name), f"Invalid Prometheus metric name: {name}"
        assert mtype in ("counter", "gauge")

    # Verify proper Prometheus label escaping
    assert r'profile_name="Farm \"T9\"\nAlpha\\Beta"' in text
    assert 'towerpilot_gems_collected_total{kind="ad",scope="all_time"} 6' in text
    assert 'towerpilot_gem_collections_total{kind="ad",scope="all_time"} 1' in text
    assert 'towerpilot_runs_completed_total{scope="session"} 1' in text
    assert 'towerpilot_profile_coins_per_hour{profile="p1",profile_name="Farm \\"T9\\"\\nAlpha\\\\Beta"}' in text


def test_otlp_json_export_structure(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    tel = Telemetry(tmp_path / "events.jsonl", session_id="otlp5678", now_fn=lambda: 1_732_700_000.0)
    tel.set_profile("farm-default", "Farm T9")
    tel.log("Ad gem", event="ad_gem_collected", trigger="ocr")
    tel.log("Run ended", event="run_ended", tier=9, wave=3000, duration_sec=1800.0, total_coins=3e12, coins_verified=True)

    payload = tel.to_otlp_json()
    assert "resourceMetrics" in payload and len(payload["resourceMetrics"]) == 1
    rm = payload["resourceMetrics"][0]
    res_attrs = {a["key"]: a["value"] for a in rm["resource"]["attributes"]}
    assert res_attrs["service.name"] == {"stringValue": "towerpilot"}
    assert res_attrs["service.instance.id"] == {"stringValue": "otlp5678"}

    scope_metrics = rm["scopeMetrics"]
    assert len(scope_metrics) == 1
    metrics = {m["name"]: m for m in scope_metrics[0]["metrics"]}
    assert "towerpilot.gems.collected" in metrics
    assert "towerpilot.runs.completed" in metrics
    assert "towerpilot.session.uptime" in metrics
    assert "towerpilot.profile.coins_per_hour" in metrics
    assert "towerpilot.profile.gems_per_hour" in metrics

    gems_sum = metrics["towerpilot.gems.collected"]["sum"]
    assert gems_sum["aggregationTemporality"] == 2
    assert gems_sum["isMonotonic"] is True
    assert len(gems_sum["dataPoints"]) == 4
    assert sorted(int(p["asInt"]) for p in gems_sum["dataPoints"]) == [0, 0, 6, 6]
    assert sorted(int(p["asInt"]) for p in metrics["towerpilot.gems.collections"]["sum"]["dataPoints"]) == [0, 0, 1, 1]

    uptime_gauge = metrics["towerpilot.session.uptime"]["gauge"]
    assert len(uptime_gauge["dataPoints"]) == 1


def test_zero_network_calls_when_otlp_endpoint_unset_and_fire_and_forget_when_set(tmp_path, monkeypatch):
    calls: list[tuple[str, bytes]] = []
    done = threading.Event()

    class _DummyResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout=2.0):
        calls.append((req.full_url, req.data))
        done.set()
        return _DummyResp()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)

    tel = Telemetry(tmp_path / "events.jsonl", session_id="net00001")
    tel.log("No network push", event="ad_gem_collected", trigger="ocr")
    assert calls == []

    # Now enable OTLP endpoint and confirm async fire-and-forget POST to /v1/logs
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    tel.log("With network push", event="ad_gem_collected", trigger="ocr")
    assert done.wait(timeout=2.0)
    assert len(calls) == 1
    url, body = calls[0]
    assert url == "http://127.0.0.1:4318/v1/logs"
    decoded = json.loads(body.decode("utf-8"))
    assert decoded["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"] == {"stringValue": "With network push"}

    # Verify unreachable endpoint never raises
    def failing_urlopen(req, timeout=2.0):
        raise OSError("connection refused")

    monkeypatch.setattr(urllib.request, "urlopen", failing_urlopen)
    tel.log("Safe on failure", event="ad_gem_collected", trigger="ocr")


def test_recent_ring_buffer_maxlen_40(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    tel = Telemetry(tmp_path / "events.jsonl", session_id="ring0001")
    for idx in range(55):
        tel.log(f"Event {idx}", event="info", seq=idx)
    recent = tel.recent()
    assert len(recent) == 40
    assert recent[0]["msg"] == "Event 54"
    assert recent[-1]["msg"] == "Event 15"


def test_tap_sent_is_never_exported_over_otlp(tmp_path, monkeypatch):
    pushed: list[str] = []
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    tel = Telemetry(tmp_path / "events.jsonl", session_id="otlp0tap")
    monkeypatch.setattr(tel, "_maybe_push_otlp", lambda entry: pushed.append(entry["event"]))
    tel.log("[tap][nav:home] (1,2) -> sent", event="tap_sent", x=1, y=2)
    tel.log("Ad Gem collected", event="ad_gem_collected", trigger="ocr")
    assert pushed == ["ad_gem_collected"]


def test_tap_sent_goes_to_the_file_but_not_the_dashboard_feed(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    path = tmp_path / "events.jsonl"
    tel = Telemetry(path, session_id="tap00001")
    tel.log("Ad Gem collected", event="info")
    for idx in range(50):
        tel.log(f"[tap][floating_gem:vision] ({idx},1) -> sent", event="tap_sent", x=idx, y=1)
    assert [r["msg"] for r in tel.recent()] == ["Ad Gem collected"]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert sum(1 for r in rows if r["event"] == "tap_sent") == 50


def test_nav_taps_no_double_count_and_legacy_fallback(tmp_path, monkeypatch):
    """Fable #6a: schema_version>=1 counts only nav_step; legacy pre-OTEL *_tapped still counts."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    # Seed 1 legacy pre-OTEL home_battle_tapped (no schema_version)
    log_file.write_text(
        json.dumps({"ts": 1700000001.0, "iso": "2025-01-01T00:00:01", "event": "home_battle_tapped", "msg": "Legacy BATTLE"}) + "\n",
        encoding="utf-8",
    )

    tel = Telemetry(log_file, session_id="nav00001")
    assert tel.snapshot()["all_time"]["nav_taps"] == 1
    assert tel.snapshot()["session"]["nav_taps"] == 0

    # New schema_version=1 nav_step + home_battle_tapped -> only 1 physical nav tap
    tel.log("Tap BATTLE", event="nav_step", screen="home", target="battle")
    tel.log("Home -> BATTLE tapped", event="home_battle_tapped", tier=9)
    tel.log("End Stats -> RETRY tapped", event="end_stats_retry_tapped", tier=9)

    snap = tel.snapshot()
    assert snap["session"]["nav_taps"] == 1
    assert snap["all_time"]["nav_taps"] == 2

    # Reload from disk and verify persisted counts remain identical
    reloaded = Telemetry(log_file, session_id="nav00002")
    assert reloaded.snapshot()["all_time"]["nav_taps"] == 2
    assert reloaded.snapshot()["session"]["nav_taps"] == 0


def _run_ended(tel, **kw):
    fields = {"tier": 10, "wave": 8000, "total_coins": 18e12, "duration_sec": 3600.0, "duration_exact": True}
    fields.update(kw)
    return tel.log("Run ended", event="run_ended", **fields)


def test_a_ledger_run_carries_its_iteration_gems_live_and_after_reload(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    clock = [1_796_000_000.0]
    tel = Telemetry(log_file, session_id="gems0001", now_fn=lambda: clock[0])
    tel.log("Home -> BATTLE", event="home_battle_tapped", tier=10)
    for _ in range(3):
        tel.log("Ad Gem collected", event="ad_gem_collected")
    for _ in range(2):
        tel.log("Floating Gem collected", event="floating_gem_collected")
    clock[0] += 3600.0
    ended = _run_ended(tel)

    def check(t):
        run = t.runs_ledger()["runs"][0]
        it = next(i for i in t.snapshot()["iterations"] if i["iteration_id"] == ended["iteration_id"])
        assert run["iteration_id"] == ended["iteration_id"]
        assert (run["ad_gems"], run["floating_gems"]) == (it["ad_gems"], it["floating_gems"]) == (3, 2)
        for row in (run, it, t.snapshot()["all_time"]):
            assert row["total_collections"] == 5 and row["total_gems"] == 22
            assert row["gem_breakdown"] == {
                "ad": {"collections": 3, "each": 6, "gems": 18},
                "floating": {"collections": 2, "each": 2, "gems": 4},
            }
        assert run["started_at"] == ended["ts"] - 3600.0

    check(tel)
    check(Telemetry(log_file, session_id="gems0002"))


def test_an_inexact_run_has_no_start_time(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    tel = Telemetry(tmp_path / "events.jsonl", session_id="gems0003")
    tel.log("Battle live", event="battle_live")
    _run_ended(tel, duration_exact=False)
    run = tel.runs_ledger()["runs"][0]
    assert run["started_at"] is None
    assert (run["ad_gems"], run["floating_gems"]) == (0, 0)
    assert run["total_collections"] == run["total_gems"] == 0


def test_gem_window_crosses_legacy_ids_but_stops_at_the_recorded_end(tmp_path):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (500, "ad_gem_collected", None, None, {}),
        (400, "home_battle_tapped", None, None, {}),
        (399, "ad_gem_collected", None, None, {"count": 90}),
        (300, "battle_live", "iter-0001", "s1", {}),
        (250, "floating_gem_collected", "iter-0001", "s1", {"points": [[1, 2]] * 3}),
        (200, "battle_live", "iter-0002", "s2", {}),
        (190, "home_ad_gem_collected", None, "s2", {}),
        (180, "ad_gem_attempted", "iter-0002", "s2", {}),
        (170, "tap_sent", "iter-0002", "s2", {}),
        (160, "floating_gem_spotted", "iter-0002", "s2", {}),
        (150, "ad_gem_collected", "iter-0002", "s2", {}),
        (149, "ad_gem_collected", None, "s2", {}),
        (401, "ad_gem_collected", "iter-0002", "s2", {}),
        (99, "floating_gem_collected", "iter-0002", "s2", {}),
        (100, "run_ended", "iter-0002", "s2", {"duration_sec": 100, "duration_exact": False, "profile": "Farm"}),
        (100, "battle_live", "iter-0002", "s2", {}),
        (100, "floating_gem_collected", "iter-0002", "s2", {}),
        (0, "run_ended", "iter-0002", "s2", {"duration_sec": 100}),
    ])
    tel = Telemetry(path)
    second, first = tel.runs_ledger()["runs"]
    assert (first["ad_gems"], first["floating_gems"], first["total_gems"]) == (3, 1, 20)
    assert first["gem_window_start"] == now - 400
    assert second["total_collections"] == 1 and second["total_gems"] == 2
    assert tel.snapshot()["by_profile"]["Farm"]["total_gems"] == 20


def test_window_beats_a_stale_pickup_id_and_an_unfinished_run_cannot_inflate_the_hourly_rate(tmp_path):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (4000, "home_battle_tapped", "iter-0002", "s1", {}),
        (3950, "ad_gem_collected", "iter-0002", "s1", {}),
        (3700, "floating_gem_collected", "iter-0001", "s1", {}),
        (400, "run_ended", "iter-0002", "s1", {"duration_sec": 3600, "profile": "Farm"}),
        (300, "home_battle_tapped", "iter-0003", "s1", {}),
        (0, "ad_gem_collected", "iter-0003", "s1", {"profile": "Farm"}),
    ])
    tel = Telemetry(path)
    assert tel.runs_ledger()["runs"][0]["total_gems"] == 8
    farm = tel.snapshot()["by_profile"]["Farm"]
    assert farm["total_gems"] == 14 and farm["gems_per_hour"] == 8


@pytest.mark.parametrize("attachment", ["ad_gem_attempted", "floating_gem_attempted", "home_resume_tapped", "battle_live"])
def test_an_attachment_with_a_stale_id_cannot_split_the_current_run(tmp_path, attachment):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (500, "home_battle_tapped", "iter-0001", "s1", {}),
        (400, "ad_gem_collected", "iter-0001", "s1", {}),
        (350, attachment, "iter-0000", "s1", {}),
        (300, "floating_gem_collected", "iter-0001", "s1", {}),
        (200, "battle_live", "iter-0002", "s2", {}),
        (100, "run_ended", "iter-0002", "s2", {}),
        (90, "home_battle_tapped", "iter-0002", "s2", {}),
        (80, "ad_gem_collected", "iter-0002", "s2", {}),
        (0, "run_ended", "iter-0002", "s2", {}),
    ])
    second, first = Telemetry(path).runs_ledger()["runs"]
    assert first["total_gems"] == 8 and second["total_gems"] == 6


@pytest.mark.parametrize("attempt", ["ad_gem_attempted", "floating_gem_attempted"])
def test_a_stale_attempt_is_not_the_first_battle_observation_after_restart(tmp_path, attempt):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (6000, "home_battle_tapped", "iter-0001", "s1", {}),
        (5000, "ad_gem_collected", "iter-0001", "s1", {}),
        (3000, attempt, "iter-0999", "s2", {}),
        (2900, "battle_live", "iter-0001", "s2", {}),
        (1000, "floating_gem_collected", "iter-0001", "s2", {}),
        (0, "run_ended", "iter-0001", "s2", {"duration_sec": 6000, "duration_exact": True}),
    ])
    tel = Telemetry(path)
    assert tel.runs_ledger()["runs"][0]["total_gems"] == 8
    assert tel.snapshot()["all_time"][attempt.split("_")[0] + "_attempts"] == 1


@pytest.mark.parametrize("start,end", [("home_battle_tapped", "run_ended"), ("tournament_entered", "tournament_stats_detected")])
@pytest.mark.parametrize("final_id", ["iter-0001", "iter-0002", "iter-0000"])
@pytest.mark.parametrize("resume_session", ["s2", "s2-resumed"])
def test_restart_onto_stats_recognizes_every_id_joined_to_this_battle(tmp_path, start, end, final_id, resume_session):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (6000, start, "iter-0001", "s1", {}),
        (5000, "ad_gem_collected", "iter-0001", "s1", {}),
        (3000, "battle_live", "iter-0002", "s2", {}),
        (2000, "home_resume_tapped", "iter-0000", resume_session, {}),
        (1000, "floating_gem_collected", "iter-0002", resume_session, {}),
        (50, "battle_waiting", final_id, "s3", {}),
        (0, end, final_id, "s3", {"tier": 10, "wave": 200, "duration_sec": 6000}),
    ])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tier": 10, "wave": 200,
             "tournament": end == "tournament_stats_detected", "duration_sec": 6000}]
    for history in (None, hist):
        run, = tel.runs_ledger(history=history)["runs"]
        assert (run["ad_gems"], run["floating_gems"], run["total_gems"]) == (1, 1, 8)
        assert run["gem_window_start"] == now - 6000


@pytest.mark.parametrize("age,expected", [(200000, 2), (172801, 2), (172800, 8), (3000, 8)])
def test_an_older_log_without_sessions_still_limits_the_join_age(tmp_path, age, expected):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (age, "ad_gem_collected", None, None, {}),
        (1500, "battle_waiting", None, None, {}),
        (1000, "battle_live", None, None, {}),
        (500, "floating_gem_collected", None, None, {}),
        (0, "run_ended", None, None, {"duration_sec": 1000, "duration_exact": False}),
    ])
    assert Telemetry(path).runs_ledger()["runs"][0]["total_gems"] == expected


@pytest.mark.parametrize("old_age", [172801, 173300, 173500, 174000])
@pytest.mark.parametrize("session", [None, "upgrade"])
def test_legacy_expiry_keeps_recent_collections_for_history_and_exact_ends(tmp_path, old_age, session):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (old_age, "ad_gem_collected", None, None, {}),
        (1000, "battle_live", None, None, {}),
        (700, "floating_gem_collected", None, None, {}),
        (300, "battle_live", None, session, {}),
        (0, "run_ended", None, session, {"tier": 10, "wave": 200, "duration_sec": 1000, "duration_exact": True}),
    ])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tier": 10, "wave": 200, "duration_sec": 1000}]
    for history in (None, hist):
        run, = tel.runs_ledger(history=history)["runs"]
        assert (run["ad_gems"], run["floating_gems"], run["total_gems"]) == (0, 1, 2)
        assert tel.snapshot(history=history)["iterations"][0]["total_gems"] == 2


@pytest.mark.parametrize("end", ["run_ended", "tournament_stats_detected"])
@pytest.mark.parametrize("source", ["battle_live", "home_resume_tapped", "floating_gem_collected"])
def test_legacy_expiry_keeps_recent_ids_for_a_restart_onto_stats(tmp_path, end, source):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (172801, "ad_gem_collected", "iter-0000", None, {}),
        (1000, source, "iter-0001", None, {}),
        (700, "floating_gem_collected", "iter-0001", None, {}),
        (50, "battle_waiting", "iter-0001", "s2", {}),
        (0, end, "iter-0001", "s2", {"tier": 10, "wave": 200, "duration_sec": 1000}),
    ])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tier": 10, "wave": 200,
             "tournament": end == "tournament_stats_detected", "duration_sec": 1000}]
    for history in (None, hist):
        run, = tel.runs_ledger(history=history)["runs"]
        assert run["total_gems"] == (4 if source == "floating_gem_collected" else 2)
        assert run["ad_gems"] == 0


def test_expired_id_cannot_take_a_more_recent_battles_pickups(tmp_path):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (172801, "ad_gem_collected", "iter-0001", None, {}),
        (1000, "battle_live", "iter-0002", None, {}),
        (700, "floating_gem_collected", "iter-0002", None, {}),
        (50, "battle_waiting", "iter-0001", "s2", {}),
        (0, "run_ended", "iter-0001", "s2", {"duration_sec": 1000}),
    ])
    tel = Telemetry(path)
    assert tel.runs_ledger()["runs"][0]["total_gems"] == 0
    assert tel.snapshot()["all_time"]["total_gems"] == 8


@pytest.mark.parametrize("untimed,with_pickup", [(False, True), (True, False), (True, True)])
def test_ambiguous_tournament_restart_allows_history_to_supply_the_duration(tmp_path, untimed, with_pickup):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [
        (6000, "tournament_entered", "iter-0001", "s1", {}),
        (5000, "ad_gem_collected", "iter-0001", "s1", {}),
        (2100, "battle_waiting", "iter-0001", "s2", {}),
        (2000, "battle_live", "iter-0001", "s2", {"ts": None} if untimed else {}),
    ]
    if with_pickup:
        rows.append((1000, "floating_gem_collected", "iter-0001", "s2", {}))
    _write_sessions(path, now, rows + [(0, "tournament_stats_detected", "iter-0001", "s2", {})])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": True,
             "tier": 10, "wave": 200, "duration_sec": 2000}]
    run, = tel.runs_ledger(history=hist)["runs"]
    assert run["duration_sec"] == 2000 and run["total_gems"] == (2 if with_pickup else 0)
    assert run["gem_window_source"] == "history" and run["iteration_id"] == "iter-0001"
    assert tel.runs_ledger()["runs"][0]["duration_sec"] is None
    if untimed and not with_pickup:
        assert tel.runs_ledger()["runs"][0]["total_gems"] is None


@pytest.mark.parametrize("tournament", [False, True])
@pytest.mark.parametrize("hud_id", [None, "iter-0001", "iter-0002"])
@pytest.mark.parametrize("final_id,duration,expected", [
    ("iter-0001", 6000, 6), ("iter-0001", 2000, 0), ("iter-0002", 6000, 0),
])
def test_an_untimed_hud_after_waiting_defers_the_join_until_stats(
    tmp_path, tournament, hud_id, final_id, duration, expected,
):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    start = "tournament_entered" if tournament else "home_battle_tapped"
    end = "tournament_stats_detected" if tournament else "run_ended"
    stats = {"tier": 10, "wave": 200, "duration_sec": duration, "duration_exact": True}
    _write_sessions(path, now, [
        (6000, start, "iter-0001", "s1", {}),
        (5000, "ad_gem_collected", "iter-0001", "s1", {}),
        (2100, "battle_waiting", "iter-0001", "s2", {}),
        (2000, "battle_live", hud_id, "s2", {"ts": None}),
        (0, end, final_id, "s2", {} if tournament else stats),
    ])
    tel = Telemetry(path)
    before, = tel.runs_ledger()["runs"]
    assert before["total_gems"] == (None if tournament else expected)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": tournament, **stats}]
    run, = tel.runs_ledger(history=hist)["runs"]
    assert (run["iteration_id"], run["total_gems"]) == (final_id, expected)
    assert tel.snapshot()["all_time"]["total_gems"] == 6


@pytest.mark.parametrize("old_session", [None, "s1"])
@pytest.mark.parametrize("hud_id", [None, "iter-0001", "iter-0002"])
@pytest.mark.parametrize("final_id", ["iter-0001", "iter-0002"])
@pytest.mark.parametrize("waiting", [True, False])
def test_an_expired_battle_cannot_erase_a_new_untimed_tournament_hud(
    tmp_path, old_session, hud_id, final_id, waiting,
):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [
        (180000, "battle_live", "iter-0001", old_session, {}),
        (179000, "ad_gem_collected", "iter-0001", old_session, {}),
    ]
    if waiting:
        rows.append((2100, "battle_waiting", "iter-0001", "s2", {}))
    _write_sessions(path, now, rows + [
        (2000, "battle_live", hud_id, "s2", {"ts": None}),
        (0, "tournament_stats_detected", final_id, "s2", {}),
        (-1, "tournament_stats_detected", final_id, "s2", {}),
    ])
    tel = Telemetry(path)
    before, = tel.runs_ledger()["runs"]
    assert before["iteration_id"] == final_id and before["total_gems"] is None
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": True,
             "tier": 8, "wave": 200, "duration_sec": 2000}]
    run, = tel.runs_ledger(history=hist)["runs"]
    assert (run["iteration_id"], run["total_gems"], run["gem_window_source"]) == (final_id, 0, "history")
    assert tel.snapshot()["all_time"]["total_gems"] == 6


@pytest.mark.parametrize("hud_id,end_id", [
    ("iter-0001", "iter-0001"), ("iter-0002", "iter-0002"), (None, None),
    (None, "iter-0002"), ("iter-0002", "iter-0003"),
])
def test_an_untimed_restart_hud_cannot_erase_timed_pickups(hud_id, end_id):
    tel = Telemetry(None)
    tel.metrics.ingest({"event": "home_battle_tapped", "iteration_id": "iter-0001", "session_id": "s1", "ts": 100})
    tel.metrics.ingest({"event": "ad_gem_collected", "iteration_id": "iter-0001", "session_id": "s1", "ts": 150})
    tel.metrics.ingest({"event": "battle_live", "iteration_id": hud_id, "session_id": "s2"})
    tel.metrics.ingest({"event": "run_ended", "iteration_id": end_id, "session_id": "s2", "ts": 1100,
                        "duration_exact": True, "duration_sec": 1000, "tier": 10, "wave": 200})
    assert tel.runs_ledger()["runs"][0]["total_gems"] == 6
    assert tel.snapshot()["iterations"][0]["total_gems"] == 6


@pytest.mark.parametrize("end", ["run_ended", "tournament_stats_detected"])
def test_untimed_continuation_keeps_only_recent_legacy_pickups(tmp_path, end):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    stats = {"tier": 10, "wave": 200, "duration_sec": 1000, "duration_exact": True}
    _write_sessions(path, now, [
        (173000, "ad_gem_collected", "iter-0001", None, {}),
        (1000, "floating_gem_collected", "iter-0002", None, {}),
        (500, "battle_live", "iter-0003", "s2", {"ts": None}),
        (0, end, "iter-0003", "s2", stats if end == "run_ended" else {}),
    ])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)),
             "tournament": end == "tournament_stats_detected", **stats}]
    for history in (None, hist):
        run, = tel.runs_ledger(history=history)["runs"]
        assert (run["ad_gems"], run["floating_gems"], run["total_gems"]) == (0, 1, 2)
    assert tel.snapshot()["all_time"]["total_gems"] == 8


@pytest.mark.parametrize("observation", ["battle_live", "home_resume_tapped"])
@pytest.mark.parametrize("later_wait", [False, True])
def test_untimed_continuation_preserves_the_logged_start_at_an_inexact_end(tmp_path, observation, later_wait):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [
        (1000, "home_battle_tapped", "iter-0001", "s1", {}),
        (950, "ad_gem_collected", "iter-0001", "s1", {}),
    ]
    if observation == "home_resume_tapped":
        rows.append((800, "battle_waiting", None, "s2", {}))
    rows.append((700, observation, None, "s2", {"ts": None}))
    if later_wait:
        rows.append((650, "battle_waiting", None, "s2", {}))
    _write_sessions(path, now, rows + [
        (600, "battle_live", "iter-0001", "s2", {}),
        (0, "run_ended", "iter-0001", "s2", {"duration_exact": False, "duration_sec": 600}),
    ])
    run, = Telemetry(path).runs_ledger()["runs"]
    assert (run["total_gems"], run["gem_window_start"], run["gem_window_source"]) == (6, now - 1000, "logged")


@pytest.mark.parametrize("tournament", [False, True])
@pytest.mark.parametrize("old_session", [None, "s1"])
@pytest.mark.parametrize("pickup_id", ["iter-0001", "iter-0002", None])
def test_untimed_pickup_does_not_validate_the_age_of_a_restart(tmp_path, tournament, old_session, pickup_id):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    start = "tournament_entered" if tournament else "home_battle_tapped"
    end = "tournament_stats_detected" if tournament else "run_ended"
    stats = {"tier": 10, "wave": 200, "duration_sec": 600, "duration_exact": False}
    _write_sessions(path, now, [
        (180000, start, "iter-0001", old_session, {}),
        (179000, "ad_gem_collected", "iter-0001", old_session, {}),
        (600, "battle_live", None, "s2", {"ts": None}),
        (500, "floating_gem_collected", pickup_id, "s2", {"ts": None}),
        (0, end, "iter-0002", "s2", {} if tournament else stats),
    ])
    tel = Telemetry(path)
    before, = tel.runs_ledger()["runs"]
    assert before["duration_sec"] == (None if tournament else 600)
    assert before["total_gems"] is None
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": tournament, **stats}]
    run, = tel.runs_ledger(history=hist)["runs"]
    assert (run["iteration_id"], run["duration_sec"], run["total_gems"]) == ("iter-0002", 600, None)
    assert tel.snapshot()["all_time"]["total_gems"] == 8


@pytest.mark.parametrize("tournament", [False, True])
@pytest.mark.parametrize("observation", ["battle_live", "home_resume_tapped"])
@pytest.mark.parametrize("final_id,expected", [("iter-0003", 4), ("iter-0001", 0)])
@pytest.mark.parametrize("age", [173300, 173301])
def test_legacy_expiry_retains_the_resuming_sessions_id_for_a_second_restart(
    tmp_path, tournament, observation, final_id, expected, age,
):
    """The legacy ad expires either at the first timed pickup or one restart later."""
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    end = "tournament_stats_detected" if tournament else "run_ended"
    stats = {"tier": 10, "wave": 200, "duration_sec": 1000, "duration_exact": True}
    _write_sessions(path, now, [
        (age, "ad_gem_collected", "iter-0001", None, {}),
        (1000, "floating_gem_collected", "iter-0002", None, {}),
        (700, observation, "iter-0003", "s2", {"ts": None}),
        (500, "floating_gem_collected", "iter-0004", "s2", {}),
        (0, end, final_id, "s3", {} if tournament else stats),
    ])
    tel = Telemetry(path)
    if tournament and not expected:
        assert tel.runs_ledger()["runs"] == []
    else:
        hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": tournament, **stats}]
        for history in (None, hist):
            run, = tel.runs_ledger(history=history)["runs"]
            assert (run["iteration_id"], run["total_gems"]) == (final_id, expected)
    assert tel.snapshot()["all_time"]["total_gems"] == 10


@pytest.mark.parametrize("another_hud", [True, False])
@pytest.mark.parametrize("session,final_id", [("s3", "iter-0001"), ("s3", "iter-0002"), (None, "iter-0002")])
def test_untimed_pickup_stays_unknown_when_stats_recover_a_continuing_run(tmp_path, another_hud, session, final_id):
    path = tmp_path / "events.jsonl"
    rows = [
        (1000, "home_battle_tapped", "iter-0001", "s1", {}),
        (900, "ad_gem_collected", "iter-0001", "s1", {}),
        (700, "battle_live", "iter-0002", "s2", {"ts": None}),
        (600, "floating_gem_collected", "iter-0002", "s2", {"ts": None}),
    ]
    if another_hud:
        rows.append((500, "battle_live", "iter-0003", "s3", {"ts": None}))
    _write_sessions(path, 1_796_000_000.0, rows + [
        (0, "run_ended", final_id, session, {"duration_sec": 1000, "duration_exact": True}),
    ])
    tel = Telemetry(path)
    run, = tel.runs_ledger()["runs"]
    assert run["gem_window_source"] == "logged" and run["total_gems"] is None
    assert tel.snapshot()["all_time"]["total_gems"] == 8


@pytest.mark.parametrize("observation", ["battle_live", "home_resume_tapped"])
@pytest.mark.parametrize("late_event", [None, "battle_live", "home_resume_tapped"])
@pytest.mark.parametrize("age", [173300, 173400, 173401])
@pytest.mark.parametrize("final_session", ["s2", "s3"])
def test_tournament_survives_legacy_expiry_with_a_recent_continuation(
    tmp_path, observation, late_event, age, final_session,
):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [
        (age, "ad_gem_collected", "iter-0001", None, {}),
        (600, observation, "iter-0002", "s2", {}),
    ]
    if late_event:
        rows.append((172801, late_event, "iter-0002", "s2", {}))
    _write_sessions(path, now, rows + [(0, "tournament_stats_detected", "iter-0002", final_session, {})])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": True,
             "tier": 10, "wave": 200, "duration_sec": 600}]
    for history in (None, hist):
        run, = tel.runs_ledger(history=history)["runs"]
        assert (run["iteration_id"], run["gem_window_start"], run["total_gems"]) == ("iter-0002", now - 600, 0)
    assert tel.snapshot()["all_time"]["total_gems"] == 6


@pytest.mark.parametrize("tournament", [False, True])
@pytest.mark.parametrize("pending_id,expected", [("iter-0001", None), ("iter-0002", 6)])
@pytest.mark.parametrize("another_hud", [False, True])
def test_stats_recover_only_corroborated_untimed_pickups_after_waiting(
    tmp_path, tournament, pending_id, expected, another_hud,
):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    start = "tournament_entered" if tournament else "home_battle_tapped"
    end = "tournament_stats_detected" if tournament else "run_ended"
    stats = {"tier": 10, "wave": 200, "duration_sec": 1000, "duration_exact": True}
    rows = [
        (1000, start, "iter-0001", "s1", {}),
        (900, "ad_gem_collected", "iter-0001", "s1", {}),
        (800, "battle_waiting", None, "s2", {}),
        (700, "battle_live", pending_id, "s2", {"ts": None}),
        (600, "floating_gem_collected", pending_id, "s2", {"ts": None}),
    ]
    if another_hud:
        rows.append((500, "battle_live", "iter-0001", "s3", {"ts": None}))
    _write_sessions(path, now, rows + [(0, end, "iter-0001", "s3", {} if tournament else stats)])
    tel = Telemetry(path)
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": tournament, **stats}]
    run, = tel.runs_ledger(history=hist)["runs"]
    assert run["total_gems"] == expected
    if not tournament:
        assert tel.runs_ledger()["runs"][0]["total_gems"] == expected
        assert tel.snapshot(history=hist)["all_time"]["gems_per_hour"] == (None if expected is None else 21.6)
    assert tel.snapshot()["all_time"]["total_gems"] == 8


@pytest.mark.parametrize("tournament", [False, True])
@pytest.mark.parametrize("obscured", [False, True])
@pytest.mark.parametrize("first", ["floating_gem_collected", "battle_live", "home_resume_tapped"])
def test_legacy_expiry_preserves_the_recent_restart_boundary_and_duration(tmp_path, tournament, obscured, first):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [(1000, first, "iter-0001", None, {})]
    if obscured:
        rows.append((800, "battle_waiting", None, "s2", {}))
    end = "tournament_stats_detected" if tournament else "run_ended"
    stats = {"duration_exact": False, "duration_sec": 600, "tier": 10, "wave": 200}
    rows.extend([
        (600, "battle_live", "iter-0001", "s2", {}),
        (500, "floating_gem_collected", "iter-0001", "s2", {}),
        (0, end, "iter-0001", "s2", {} if tournament else stats),
    ])
    duration = 600 if obscured else 1000
    gems = 4 if first == "floating_gem_collected" and not obscured else 2
    hist = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tournament": tournament,
             "tier": 10, "wave": 200, "duration_sec": duration}]
    for prefix in ([], [(173300, "ad_gem_collected", None, None, {})]):
        _write_sessions(path, now, prefix + rows)
        tel = Telemetry(path)
        for history in (None, hist):
            run, = tel.runs_ledger(history=history)["runs"]
            assert (run["gem_window_start"], run["total_gems"]) == (now - duration, gems)
            if not tournament:
                assert run["duration_sec"] == duration
                assert tel.snapshot(history=history)["all_time"]["gems_per_hour"] == gems * 3600 / duration


@pytest.mark.parametrize("age", [173300, 173400, 173401])
@pytest.mark.parametrize("duration", [None, 300])
@pytest.mark.parametrize("first", ["battle_live", "floating_gem_collected"])
def test_expired_pre_restart_evidence_cannot_supply_a_duration(tmp_path, age, duration, first):
    path = tmp_path / "events.jsonl"
    rows = [(600, first, "iter-0001", "s2", {})]
    if first == "battle_live":
        rows.append((500, "floating_gem_collected", "iter-0001", "s2", {}))
    rows.append((0, "run_ended", "iter-0001", "s2", {"duration_exact": False, "duration_sec": duration}))
    for prefix in ([], [(age, "ad_gem_collected", "iter-0001", None, {})]):
        _write_sessions(path, 1_796_000_000.0, prefix + rows)
        tel = Telemetry(path)
        run, = tel.runs_ledger()["runs"]
        assert (run["total_gems"], run["duration_sec"]) == (2, duration)
        assert tel.snapshot()["all_time"]["gems_per_hour"] == (None if duration is None else 24.0)


@pytest.mark.parametrize("old_age", [172801, 173300, 173400, 173401, 180000])
@pytest.mark.parametrize("old_id", [None, "iter-0001"])
def test_expired_evidence_cannot_block_a_later_clean_restart(tmp_path, old_age, old_id):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (old_age, "ad_gem_collected", old_id, None, {}),
        (700, "battle_waiting", None, "s2", {}),
        (600, "battle_live", "iter-0001", "s2", {}),
        (500, "ad_gem_collected", "iter-0001", "s2", {}),
        (300, "battle_live", "iter-0002", "s3", {}),
        (0, "run_ended", "iter-0002", "s3", {"duration_sec": 300, "duration_exact": False}),
    ])
    tel = Telemetry(path)
    run, = tel.runs_ledger()["runs"]
    assert (run["duration_sec"], run["total_gems"]) == (600, 6)
    assert tel.snapshot()["all_time"]["total_gems"] == 12


@pytest.mark.parametrize("end_session,age", [("s3", 1000), ("s2", 172801)])
def test_untimed_continuation_is_limited_to_its_session_and_maximum_age(tmp_path, end_session, age):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (age, "home_battle_tapped", "iter-0001", "s1", {}),
        (950, "ad_gem_collected", "iter-0001", "s1", {}),
        (500, "battle_live", None, "s2", {"ts": None}),
        (0, "run_ended", "iter-0002", end_session, {"duration_exact": True, "duration_sec": 1000}),
    ])
    assert Telemetry(path).runs_ledger()["runs"][0]["total_gems"] == 0


@pytest.mark.parametrize("old_session", [None, "s1"])
@pytest.mark.parametrize("age,waiting", [(200000, False), (3000, True), (3000, False)])
def test_a_legacy_window_needs_evidence_to_join_a_later_session(tmp_path, old_session, age, waiting):
    path = tmp_path / "events.jsonl"
    rows = [(age, "ad_gem_collected", None, old_session, {})]
    if waiting:
        rows.append((1500, "battle_waiting", None, "s2", {}))
    _write_sessions(path, 1_796_000_000.0, rows + [
        (1000, "battle_live", "iter-0001", "s3", {}),
        (500, "floating_gem_collected", "iter-0001", "s3", {}),
        (0, "run_ended", "iter-0001", "s3", {"duration_exact": False}),
    ])
    run = Telemetry(path).runs_ledger()["runs"][0]
    assert run["total_gems"] == (2 if waiting or age > 172800 else 8)


@pytest.mark.parametrize("resume,exact,duration", [("home_resume_tapped", False, 1900), ("battle_live", True, 4000)])
def test_a_resume_or_corroborated_start_keeps_earlier_pickups_after_an_obscured_preview(tmp_path, resume, exact, duration):
    path = tmp_path / "events.jsonl"
    _write_sessions(path, 1_796_000_000.0, [
        (4000, "home_battle_tapped", "iter-0069", "s1", {}),
        (3000, "ad_gem_collected", "iter-0069", "s1", {}),
        (2000, "battle_waiting", "iter-0069", "s2", {}),
        (1900, resume, "iter-0069", "s2", {}),
        (500, "floating_gem_collected", "iter-0069", "s2", {}),
        (0, "run_ended", "iter-0069", "s2", {"duration_exact": exact, "duration_sec": duration}),
    ])
    run = Telemetry(path).runs_ledger()["runs"][0]
    assert run["total_gems"] == 8 and run["gem_window_source"] == "logged"


@pytest.mark.parametrize("old_start", ["home_battle_tapped", "tournament_entered"])
@pytest.mark.parametrize("duration,exact", [(2000, False), (2000, True), (6000, True)])
def test_a_manual_farm_cannot_inherit_an_earlier_battle_despite_a_reused_id(tmp_path, old_start, duration, exact):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    restarted = old_start == "home_battle_tapped"
    session = "s2" if restarted else "s1"
    _write_sessions(path, now, [
        (6000, old_start, "iter-0001", "s1", {}),
        (5500, "ad_gem_collected", "iter-0001", "s1", {}),
        (2100, "battle_waiting", "iter-0001", session, {"reason": "hud_obscured"}),
        (2000, "battle_live", "iter-0001", session, {}),
        (1000, "floating_gem_collected", "iter-0001", session, {}),
        (0, "run_ended", "iter-0001", session, {"duration_exact": exact, "duration_sec": duration,
                                                "tier": 10, "wave": 200}),
    ])
    tel = Telemetry(path)
    if duration == 2000 and (exact or restarted):
        assert tel.runs_ledger()["runs"][0]["total_gems"] == 2
    history = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tier": 10, "wave": 200, "duration_sec": 2000}]
    run = tel.runs_ledger(history=history)["runs"][0]
    assert run["total_gems"] == 2 and run["gem_window_start"] == now - 2000
    assert tel.snapshot(history=history)["iterations"][0]["total_gems"] == 2


@pytest.mark.parametrize("missing", ["ad_gem_collected", "run_ended"])
def test_missing_timestamps_cannot_be_reported_as_zero_or_used_for_rates(missing):
    tel = Telemetry(None)
    for ts, event in enumerate(("battle_live", "ad_gem_collected", "run_ended"), start=100):
        tel.metrics.ingest({"ts": None if event == missing else ts, "iteration_id": "iter-0001", "event": event,
                            "profile": "Farm", "duration_sec": 90})
    run = tel.runs_ledger()["runs"][0]
    assert run["total_gems"] is None and run["gem_breakdown"] is None
    snap = tel.snapshot()
    assert snap["iterations"][0]["total_gems"] is None
    assert snap["by_profile"]["Farm"]["gems_per_hour"] is None
    assert snap["all_time"]["total_gems"] == 6


def test_only_the_reconcilable_runs_keep_individual_pickup_timestamps():
    tel = Telemetry(None)
    for index in range(1002):
        tel.metrics.ingest({"event": "ad_gem_collected", "ts": index * 2})
        tel.metrics.ingest({"event": "run_ended", "ts": index * 2 + 1})
    assert len(tel.metrics._unanchored) <= 1000
    assert tel.snapshot()["all_time"]["total_gems"] == 6012


def test_timed_rate_rejects_invalid_durations_and_keeps_real_zero():
    runs = [{"duration_sec": seconds, "total_gems": 6} for seconds in (True, float("inf"), float("nan"), -1, "60")]
    runs.append({"duration_sec": 3600, "total_gems": 0})
    assert timed_gem_rate(runs) == {"gems_per_hour": 0.0, "timed_duration_sec": 3600}


def test_history_repair_is_shared_by_iterations_profiles_and_exporters(tmp_path, monkeypatch):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (4000, "battle_live", "iter-0002", "s1", {}),
        (3900, "ad_gem_collected", "iter-0002", "s1", {}),
        (500, "floating_gem_collected", "iter-0002", "s1", {}),
        (0, "run_ended", "iter-0002", "s1", {"tier": 10, "wave": 200, "profile": "Farm",
                                               "duration_exact": False, "duration_sec": 4000}),
    ])
    history = [{"date": time.strftime("%m/%d/%Y", time.localtime(now)), "tier": 10, "wave": 200, "duration_sec": 1800}]
    tel = Telemetry(path)
    snap = tel.snapshot(history=history)
    run = tel.runs_ledger(history=history)["runs"][0]
    assert run["total_gems"] == snap["iterations"][0]["total_gems"] == 2
    assert snap["iterations"][0]["duration_sec"] == 1800
    assert snap["by_profile"]["Farm"]["gems_per_hour"] == 4.0
    assert snap["by_profile"]["Farm"]["total_gems"] == 2
    assert snap["all_time"]["total_gems"] == 8
    before, after = tel.to_prometheus(), tel.to_prometheus(history=history)
    assert 'towerpilot_profile_gems_per_hour{profile="Farm",profile_name="Farm"} 4' in after
    assert "# TYPE towerpilot_profile_gems gauge" in after
    series = 'towerpilot_profile_gems{profile="Farm",profile_name="Farm",kind="ad"}'
    assert f"{series} 6" in before and f"{series} 0" in after
    for export in (before, after):
        assert "# TYPE towerpilot_gems_collected_total counter" in export
        assert 'towerpilot_gems_collected_total{kind="ad",scope="all_time"} 6' in export
    metrics = tel.to_otlp_json(history=history)["resourceMetrics"][0]["scopeMetrics"][0]["metrics"]
    rate = next(m for m in metrics if m["name"] == "towerpilot.profile.gems_per_hour")
    assert rate["gauge"]["dataPoints"][0]["asDouble"] == 4.0
    assert tel.snapshot()["iterations"][0]["total_gems"] == 8

    from app import create_app

    col, frames = make_collector()
    col._telemetry = tel
    monkeypatch.setattr(col.history_store, "snapshot", lambda: {"runs": history})
    client = create_app(config_path=tmp_path / "config.yaml", frame_source=frames, collector=col).test_client()
    assert client.get("/api/runs").get_json()["runs"][0]["total_gems"] == 2
    assert client.get("/api/metrics").get_json()["iterations"][0]["total_gems"] == 2


def test_history_limits_manual_tournament_without_clipping_a_logged_start(tmp_path, monkeypatch):
    now = 1_796_000_000.0
    path = tmp_path / "events.jsonl"
    _write_sessions(path, now, [
        (6000, "home_battle_tapped", "iter-0001", "s1", {}),
        (5900, "ad_gem_collected", "iter-0001", "s1", {}),
        (3000, "run_ended", "iter-0001", "s1", {"duration_exact": False, "tier": 10, "wave": 100}),
        (2900, "home_battle_tapped", "iter-0002", "s1", {}),
        (2000, "floating_gem_collected", "iter-0002", "s1", {}),
        (300, "ad_gem_collected", "iter-0002", "s1", {}),
        (0, "tournament_stats_detected", "iter-0002", "s1", {}),
    ])
    col, _ = make_collector()
    col._telemetry = Telemetry(path)
    day = time.strftime("%m/%d/%Y", time.localtime(now))
    hist = [
        {"date": day, "tournament": True, "tier": 8, "wave": 70, "duration_sec": 1200},
        {"date": time.strftime("%m/%d/%Y", time.localtime(now - 3000)), "tier": 10, "wave": 100, "duration_sec": 2700},
        {"date": day, "tier": 9, "wave": 42, "duration_sec": 4000},
    ]
    monkeypatch.setattr(col._history_store, "snapshot", lambda: {"runs": hist})
    rows = {r["wave"]: r for r in col.runs_ledger()["runs"]}
    assert rows[70]["total_gems"] == 6 and rows[70]["gem_window_start"] == now - 1200
    assert rows[100]["total_gems"] == 6 and rows[100]["gem_window_start"] == now - 6000
    assert "total_gems" not in rows[42]
    assert col._telemetry.runs_ledger()["runs"][0]["total_gems"] == 8


@pytest.mark.parametrize("context", [{"context": "home"}, {"attributes": {"context": "home"}}])
def test_legacy_home_ad_during_restart_is_outside_the_resumed_battle(tmp_path, context):
    path, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(path, now, [
        (6000, "home_battle_tapped", "iter-0009", "s1", {}),
        (5500, "ad_gem_collected", "iter-0009", "s1", {}),
        (5000, "battle_waiting", "iter-0009", "s2", {}),
        (4800, "ad_gem_collected", "iter-0009", "s2", {"profile": "Farm", **context}),
        (3000, "home_resume_tapped", "iter-0009", "s3", {}),
        (2000, "floating_gem_collected", "iter-0009", "s3", {}),
        (0, "run_ended", "iter-0009", "s3", {"profile": "Farm", "duration_exact": False, "duration_sec": 3000}),
    ])
    tel = Telemetry(path)
    run = tel.runs_ledger()["runs"][0]
    assert run["gem_window_start"] == now - 6000
    assert run["total_gems"] == tel.snapshot()["by_profile"]["Farm"]["total_gems"] == 8
    assert tel.snapshot()["all_time"]["total_gems"] == 14


def test_a_home_ad_gem_never_lands_in_a_run(tmp_path, monkeypatch):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    tel = Telemetry(log_file, session_id="gems0004")
    tel.log("Home -> BATTLE", event="home_battle_tapped", tier=10)
    tel.log("Ad Gem collected", event="ad_gem_collected")
    tel.log("Home Ad Gem collected", event="home_ad_gem_collected")  # mid-run: still outside the run
    _run_ended(tel)
    tel.log("Home Ad Gem collected", event="home_ad_gem_collected")

    for t in (tel, Telemetry(log_file, session_id="gems0005")):
        run = t.runs_ledger()["runs"][0]
        assert (run["ad_gems"], run["floating_gems"]) == (1, 0)
        assert t.snapshot()["all_time"]["ad_gems"] == 3  # Home gems still count in the totals


def _write_log(path, now, rows):
    """rows: (seconds before now, event, iteration_id, extra fields)."""
    path.write_text("".join(json.dumps({"ts": now - ago, "event": ev, "iteration_id": it, **kw}) + "\n"
                            for ago, ev, it, kw in rows), encoding="utf-8")


# The run-over signals that come without a run_ended: a tournament's end (TOURNAMENT STATS) and GAME STATS -> HOME when
# the stats OCR failed
_RUN_OVER = ("tournament_stats_detected", "end_stats_home_tapped")


@pytest.mark.parametrize("ended_by", _RUN_OVER)
def test_a_run_over_without_run_ended_is_not_reopened_after_a_restart(tmp_path, ended_by):
    """iter-0021 (hand-started 12/1 21:25) ended by its tournament's stats; after 5 restarts on Home the
    12/2 01:00 hand-started run inherited its id, gems and a 4 h start."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = [
        (14400.0, "run_ended", "iter-0019", {"tier": 10}),
        (14000.0, "battle_live", "iter-0021", {}),
        (3600.0, ended_by, "iter-0021", {}),
        (3500.0, "home_ad_gem_collected", None, {}),  # Home rail gems: run over or saved alike, never an end
    ]
    _write_log(log_file, now, rows)
    assert recover_open_run(log_file, now=now) is None

    rows.append((60.0, "battle_live", "iter-0021", {}))  # the next run, started by hand
    _write_log(log_file, now, rows)
    rec = recover_open_run(log_file, now=now)
    assert rec is not None and rec["started_at"] == pytest.approx(now - 60.0) and rec["exact"] is False


def test_a_nav_entered_tournament_is_recovered(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_log(log_file, now, [
        (7200.0, "battle_live", "iter-0060", {}),  # a run left open: no end logged
        (1200.0, "tournament_entered", "iter-0061", {"tier": 14}),
        (1199.0, "battle_live", "iter-0061", {}),
    ])
    rec = recover_open_run(log_file, now=now)
    assert rec == {"started_at": pytest.approx(now - 1200.0), "exact": False, "tier": 14, "iteration_id": "iter-0061"}


@pytest.mark.parametrize("ended_by", ("setup_test_surrendered", *_RUN_OVER))
def test_no_gems_leak_into_the_next_hand_started_run(tmp_path, monkeypatch, ended_by):
    """iter-0056: a Setup Test surrendered it; a run started by hand in the same process attaches to the open id."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file = tmp_path / "events.jsonl"
    tel = Telemetry(log_file, session_id="leak0001")
    old = tel.log("Battle live", event="battle_live")["iteration_id"]
    for _ in range(2):
        tel.log("Ad Gem collected", event="ad_gem_collected")
    tel.log("Run over", event=ended_by)
    new = tel.log("Battle live", event="battle_live")["iteration_id"]
    tel.log("Ad Gem collected", event="ad_gem_collected")
    ended = _run_ended(tel)

    assert new != old and ended["iteration_id"] == new
    for t in (tel, Telemetry(log_file, session_id="leak0002")):
        assert t.runs_ledger()["runs"][0]["ad_gems"] == 1


def test_no_gems_leak_across_a_surrender_on_replay_of_an_older_log(tmp_path):
    """Logs written before the fix kept the surrendered run's id for the next hand-started run."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_log(log_file, now, [
        (7200.0, "battle_live", "iter-0056", {}),
        (7100.0, "ad_gem_collected", "iter-0056", {}),
        (7000.0, "floating_gem_collected", "iter-0056", {}),
        (6900.0, "setup_test_surrendered", "iter-0056", {}),
        (3600.0, "battle_live", "iter-0056", {}),
        (3500.0, "ad_gem_collected", "iter-0056", {}),
        (0.0, "run_ended", "iter-0056", {"tier": 10, "wave": 900, "duration_sec": 3600.0, "duration_exact": False}),
    ])
    run = Telemetry(log_file, session_id="leak0003").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["floating_gems"]) == (1, 0)


@pytest.mark.parametrize("ended_by", _RUN_OVER)
def test_a_live_collector_drops_the_open_run_start_on_a_run_over_screen(ended_by):
    """A recovered (or first-HUD) start must not become the start of the next run started by hand."""
    col, _frames = make_collector()
    col._run_started_at, col._run_start_exact = 123.0, True
    col.log("Run over", event=ended_by)
    assert col._run_started_at is None and col._run_start_exact is False


# Seen while a run can still be live or saved, so never a run end (Neon, PR #134 round 2): the Tournament leaderboard
# also opens from the battle side menu over a live run, and Home's BATTLE is read on the preview before any check (a
# stale preview, or RESUME BATTLE misread)
_NOT_AN_END = ("tournament_board_detected", "home_battle_detected")


@pytest.mark.parametrize("seen", _NOT_AN_END)
def test_a_screen_seen_mid_run_keeps_the_run_its_gems_and_its_start(tmp_path, monkeypatch, seen):
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_log(log_file, now, [
        (7200.0, "battle_live", "iter-0062", {}),
        (3600.0, seen, "iter-0062", {}),
    ])
    rec = recover_open_run(log_file, now=now)
    assert rec is not None and rec["iteration_id"] == "iter-0062" and rec["started_at"] == pytest.approx(now - 7200.0)

    tel = Telemetry(tmp_path / "live.jsonl", session_id="mid00001")
    first = tel.log("Battle live", event="battle_live")["iteration_id"]
    tel.log("Ad Gem collected", event="ad_gem_collected")
    tel.log("Seen", event=seen)
    again = tel.log("Battle live", event="battle_live")["iteration_id"]
    tel.log("Ad Gem collected", event="ad_gem_collected")
    ended = _run_ended(tel)
    assert again == first == ended["iteration_id"]
    assert tel.runs_ledger()["runs"][0]["ad_gems"] == 2

    col, _frames = make_collector()
    col._run_started_at, col._run_start_exact = 123.0, True
    col.log("Seen", event=seen)
    assert (col._run_started_at, col._run_start_exact) == (123.0, True)


def _write_sessions(path, now, rows):
    """rows: (seconds before now, event, iteration_id, session_id, extra fields)."""
    path.write_text("".join(json.dumps({"ts": now - ago, "event": ev, "iteration_id": it, "session_id": s, **kw}) + "\n"
                            for ago, ev, it, s, kw in rows), encoding="utf-8")


def _split_run(start_row):
    """The 12/8 run: started at 11:54 after iter-0057's end, through two tray restarts before #134 rejoined a run started
    by hand; the ledger showed iter-0060 alone, 1 ad gem in 234.6 s."""
    rows = [
        (40100.0, "run_ended", "iter-0057", "s1", {"tier": 10, "wave": 8000, "duration_sec": 3600.0, "duration_exact": True}),
        (40090.0, "end_stats_home_tapped", "iter-0058", "s1", {}),
        start_row,
        *[(39000.0 - i, "ad_gem_collected", "iter-0058", "s1", {}) for i in range(9)],
        *[(38000.0 - i, "floating_gem_collected", "iter-0058", "s1", {}) for i in range(10)],
        (16000.0, "harvest_started", None, "s2", {}),
        (15990.0, "battle_live", "iter-0059", "s2", {}),
        *[(15000.0 - i, "ad_gem_collected", "iter-0059", "s2", {}) for i in range(25)],
        (300.0, "harvest_started", None, "s3", {}),
        (290.0, "battle_live", "iter-0060", "s3", {}),
        (200.0, "ad_gem_collected", "iter-0060", "s3", {}),
        (0.0, "run_ended", "iter-0060", "s3", {"tier": 10, "wave": 8404, "duration_sec": 234.6, "duration_exact": False}),
    ]
    return rows


def test_a_run_split_by_tray_restarts_is_one_ledger_row(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, _split_run((40000.0, "battle_live", "iter-0058", "s1", {})))
    tel = Telemetry(log_file, session_id="split001")
    run = tel.runs_ledger()["runs"][0]
    assert run["iteration_id"] == "iter-0060"
    assert (run["ad_gems"], run["floating_gems"]) == (35, 10)
    assert run["duration_sec"] == pytest.approx(40000.0) and run["duration_exact"] is False  # from its first battle_live
    it = tel.snapshot()["iterations"][0]
    assert (it["ad_gems"], it["floating_gems"], it["duration_sec"]) == (35, 10, pytest.approx(40000.0))
    assert tel.snapshot()["all_time"]["total_duration_sec"] == pytest.approx(43600.0)  # metrics agree with the ledger


def test_a_nav_started_run_after_a_restart_is_its_own_run(tmp_path):
    """A run left open (its end missed) and a battle nav starts after a restart: two runs, never one."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (9000.0, "battle_live", "iter-0040", "s1", {}),
        (8000.0, "ad_gem_collected", "iter-0040", "s1", {}),
        (4000.0, "home_battle_tapped", "iter-0041", "s2", {"tier": 10}),
        (3000.0, "ad_gem_collected", "iter-0041", "s2", {}),
        (0.0, "run_ended", "iter-0041", "s2", {"tier": 10, "wave": 900, "duration_sec": 4000.0, "duration_exact": True}),
    ])
    run = Telemetry(log_file, session_id="split002").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["duration_sec"]) == (1, 4000.0)


def test_a_run_after_a_recorded_end_and_a_restart_is_its_own_run(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (9000.0, "battle_live", "iter-0040", "s1", {}),
        (8000.0, "ad_gem_collected", "iter-0040", "s1", {}),
        (5000.0, "run_ended", "iter-0040", "s1", {"tier": 10, "wave": 800, "duration_sec": 4000.0, "duration_exact": False}),
        (4000.0, "battle_live", "iter-0041", "s2", {}),
        (3000.0, "ad_gem_collected", "iter-0041", "s2", {}),
        (0.0, "run_ended", "iter-0041", "s2", {"tier": 10, "wave": 900, "duration_sec": 1000.0, "duration_exact": False}),
    ])
    runs = Telemetry(log_file, session_id="split003").runs_ledger()["runs"]
    assert [(r["iteration_id"], r["ad_gems"], r["duration_sec"]) for r in runs] == [
        ("iter-0041", 1, 1000.0), ("iter-0040", 1, 4000.0),
    ]


def test_a_restart_inside_one_iteration_keeps_the_runs_start(tmp_path):
    """iter-0009 (11/29): the id rejoined after a restart, the start did not; the duration counted from the restart."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (38000.0, "battle_live", "iter-0009", "s1", {}),
        (9000.0, "battle_live", "iter-0009", "s2", {}),
        (0.0, "run_ended", "iter-0009", "s2", {"tier": 10, "wave": 900, "duration_sec": 9000.0, "duration_exact": False}),
    ])
    assert Telemetry(log_file, session_id="split004").runs_ledger()["runs"][0]["duration_sec"] == pytest.approx(38000.0)


def test_an_exact_duration_is_never_replaced(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, _split_run((40000.0, "home_battle_tapped", "iter-0058", "s1", {"tier": 10}))[:-1] + [
        (0.0, "run_ended", "iter-0060", "s3", {"tier": 10, "wave": 8404, "duration_sec": 39999.0, "duration_exact": True}),
    ])
    run = Telemetry(log_file, session_id="split005").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["duration_sec"]) == (35, 39999.0)


def test_a_live_run_continued_after_a_restart_counts_its_pieces(tmp_path, monkeypatch):
    """The live store after a restart: the log so far is replayed, then the run goes on under the new session."""
    monkeypatch.delenv("OTEL_EXPORTER_OTLP_ENDPOINT", raising=False)
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, _split_run((40000.0, "battle_live", "iter-0058", "s1", {}))[:-1])
    clock = [now]
    tel = Telemetry(log_file, session_id="s4", now_fn=lambda: clock[0])
    tel.log("Battle live", event="battle_live", iteration_id="iter-0061")  # pre-#134: a new id after the restart
    tel.log("Ad Gem collected", event="ad_gem_collected", iteration_id="iter-0061")
    tel.log("Run ended", event="run_ended", iteration_id="iter-0061", tier=10, wave=8500, duration_sec=10.0,
            duration_exact=False)
    run = tel.runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["floating_gems"]) == (36, 10)
    assert run["duration_sec"] == pytest.approx(40000.0)


def test_a_run_open_longer_than_a_restart_recovers_is_not_joined(tmp_path):
    """The same 48 h a restart recovers an open run within (recover_open_run): an older open run's end was missed."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (60.0 * 3600.0, "battle_live", "iter-0040", "s1", {}),
        (59.0 * 3600.0, "ad_gem_collected", "iter-0040", "s1", {}),
        (4000.0, "battle_live", "iter-0041", "s2", {}),
        (3000.0, "ad_gem_collected", "iter-0041", "s2", {}),
        (0.0, "run_ended", "iter-0041", "s2", {"tier": 10, "wave": 900, "duration_sec": 4000.0, "duration_exact": False}),
    ])
    run = Telemetry(log_file, session_id="split006").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["duration_sec"]) == (1, 4000.0)


def test_a_restart_off_battle_starts_no_join(tmp_path):
    """Council 2026-12-09: a tray restart in a battle reads the battle first (battle_live on its first tick); one whose
    first read is off battle (the run may have ended while the tray was off) never joins the run left open."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (9000.0, "battle_live", "iter-0040", "s1", {}),
        (8000.0, "ad_gem_collected", "iter-0040", "s1", {}),
        (4100.0, "battle_waiting", None, "s2", {"reason": "hud_obscured"}),
        (4000.0, "battle_live", "iter-0041", "s2", {}),
        (3000.0, "ad_gem_collected", "iter-0041", "s2", {}),
        (0.0, "run_ended", "iter-0041", "s2", {"tier": 10, "wave": 900, "duration_sec": 4000.0, "duration_exact": False}),
    ])
    run = Telemetry(log_file, session_id="split007").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["duration_sec"]) == (1, 4000.0)


def test_a_session_off_battle_in_between_ends_the_join(tmp_path):
    """Neon (PR #139): a session whose first read is off battle, with no battle after it, still means the run may have
    ended while the tray was off; a later session in a battle never joins across it."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (9000.0, "battle_live", "iter-0040", "s1", {}),
        (8000.0, "ad_gem_collected", "iter-0040", "s1", {}),
        (4999.0, "battle_waiting", None, "s2", {"reason": "hud_obscured"}),
        (3999.0, "battle_live", "iter-0041", "s3", {}),
        (3000.0, "ad_gem_collected", "iter-0041", "s3", {}),
        (0.0, "run_ended", "iter-0041", "s3", {"tier": 10, "wave": 900, "duration_sec": 3999.0, "duration_exact": False}),
    ])
    run = Telemetry(log_file, session_id="split008").runs_ledger()["runs"][0]
    assert (run["ad_gems"], run["duration_sec"]) == (1, 3999.0)


def test_a_clock_stepped_back_across_a_restart_joins_nothing(tmp_path):
    """Neon (PR #139): a later session timed before the open run's start is no evidence of the same run, and a duration
    from it would be negative."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (1000.0, "battle_live", "iter-0040", "s1", {}),
        (1100.0, "battle_live", "iter-0041", "s2", {}),
        (1050.0, "run_ended", "iter-0041", "s2", {"tier": 10, "wave": 900, "duration_sec": None, "duration_exact": False}),
    ])
    run = Telemetry(log_file, session_id="split009").runs_ledger()["runs"][0]
    assert run["duration_sec"] is None


def _tournament():
    """iter-0061 (12/8): nav's ticket tap verified 23:04:52, 2 ad and 1 floating gem, TOURNAMENT STATS 23:26:16."""
    farm = {"profile_id": "farm-default", "profile_name": "Farming"}
    return [
        (1284.0, "tournament_entered", "iter-0061", "s1", {"tier": 14, **farm}),
        (1280.0, "battle_live", "iter-0061", "s1", farm),
        (900.0, "ad_gem_collected", "iter-0061", "s1", farm),
        (600.0, "ad_gem_collected", "iter-0061", "s1", farm),
        (300.0, "floating_gem_collected", "iter-0061", "s1", farm),
        (0.0, "tournament_stats_detected", "iter-0061", "s1", farm),
    ]


def test_a_tournament_gets_a_ledger_row_with_its_gems(tmp_path):
    """The owner, 2026-12-09: a tournament's gems were dropped at TOURNAMENT STATS; it gets its own live row (no tier,
    wave or coins: TOURNAMENT STATS is not read; the entry's Home tier is not the tournament's), which its Battle
    History row completes."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, _tournament())
    run = Telemetry(log_file, session_id="tour0001").runs_ledger()["runs"][0]
    assert run["iteration_id"] == "iter-0061" and run["tournament"] is True
    assert (run["ad_gems"], run["floating_gems"]) == (2, 1)
    assert run["duration_sec"] == pytest.approx(1284.0) and run["duration_exact"] is False
    assert (run["tier"], run["wave"], run["total_coins"]) == (None, None, None)
    # Neon (PR #141): the events carry the farming profile's stamp (nav activates the tournament profile without it);
    # the row is the Tournament's, as its Battle History row is
    assert run["profile"] == "Tournament" and "profile_name" not in run and "profile_id" not in run


def test_a_repeated_tournament_stats_read_adds_no_second_row(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, _tournament() + [(-5.0, "tournament_stats_detected", "iter-0061", "s1", {})])
    runs = Telemetry(log_file, session_id="tour0002").runs_ledger()["runs"]
    assert len(runs) == 1


def test_tournament_stats_after_a_run_end_add_no_row(tmp_path):
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (900.0, "battle_live", "iter-0060", "s1", {}),
        (600.0, "run_ended", "iter-0060", "s1", {"tier": 10, "wave": 900, "duration_sec": 300.0, "duration_exact": False}),
        (0.0, "tournament_stats_detected", "iter-0061", "s1", {}),
    ])
    assert len(Telemetry(log_file, session_id="tour0003").runs_ledger()["runs"]) == 1


def test_a_tournament_not_entered_by_nav_has_no_duration(tmp_path):
    """iter-0049 (12/5): a farming run nav started at 13:08 ended unlogged and a tournament was entered by hand at 14:42;
    the open run's start is not the tournament's, so its duration is left to its Battle History row."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    _write_sessions(log_file, now, [
        (6910.0, "home_battle_tapped", "iter-0049", "s1", {"tier": 10}),
        (6909.0, "battle_live", "iter-0049", "s1", {}),
        (600.0, "floating_gem_collected", "iter-0049", "s1", {}),
        (0.0, "tournament_stats_detected", "iter-0049", "s1", {}),
    ])
    run = Telemetry(log_file, session_id="tour0004").runs_ledger()["runs"][0]
    assert run["tournament"] is True and run["duration_sec"] is None and run["floating_gems"] == 1
@pytest.mark.parametrize("ended_by", ("run_ended", "setup_test_surrendered", *_RUN_OVER))
def test_a_run_end_makes_the_battle_history_sync_due(ended_by):
    """The owner, 2026-12-09: Battle History synced after each run end (its exact duration, cells and coins/hr), on top
    of the hourly schedule; only while the auto sync is on."""
    col, _frames = make_collector({"routines": {"auto_sync_history": True}})
    col._auto_routine_next_at["history"] = float("inf")
    col.log("Run over", event=ended_by)
    assert col._auto_routine_next_at["history"] <= time.monotonic()

    off, _frames = make_collector({"routines": {"auto_sync_history": False}})
    off._auto_routine_next_at["history"] = float("inf")
    off.log("Run over", event=ended_by)
    assert off._auto_routine_next_at["history"] == float("inf")


def test_a_restart_onto_tournament_stats_keeps_the_tournaments_row(tmp_path):
    """Neon (PR #141): restarted onto TOURNAMENT STATS, the new session's first read is off battle (that closes the open
    run for joins); the tournament it read is still over, and its gems get their row."""
    log_file, now = tmp_path / "events.jsonl", 1_796_000_000.0
    rows = _tournament()
    _write_sessions(log_file, now, rows[:-1] + [
        (5.0, "battle_waiting", "iter-0061", "s2", {"reason": "hud_obscured"}),
        (0.0, "tournament_stats_detected", "iter-0061", "s2", {}),
    ])
    run = Telemetry(log_file, session_id="tour0005").runs_ledger()["runs"][0]
    assert run["tournament"] is True and (run["ad_gems"], run["floating_gems"]) == (2, 1)
