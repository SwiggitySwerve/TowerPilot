"""The startup health check: each link a run needs, logged once when ready, one summary, one stuck notice."""
from __future__ import annotations

from typing import Any

from towerpilot.runtime import startup_health
from towerpilot.runtime.startup_health import StartupHealth


class Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


class FakeCollector:
    def __init__(self) -> None:
        self.running = False
        self.screen = "unknown"
        self.logs: list[tuple[str, str, dict[str, Any]]] = []

    def heartbeat(self) -> dict[str, Any]:
        return {"screen": self.screen}

    def log(self, msg: str, *, event: str = "info", **data: Any) -> None:
        self.logs.append((event, msg, data))

    def events(self) -> list[str]:
        return [e for e, _, _ in self.logs]


class FakeFrames:
    serial = "127.0.0.1:16384"


def _health(collector: FakeCollector, clock: Clock, *, harvest: bool, adb: dict, game: dict) -> StartupHealth:
    return StartupHealth(
        collector, FakeFrames(), harvest_wanted=lambda: harvest, clock=clock,
        adb_check=lambda frames: (adb["ok"], adb.get("detail"), 1),
        game_check=lambda serial, display: (game["ok"], game.get("detail")),
    )


def test_each_link_logs_once_then_one_summary_line():
    clock, col = Clock(), FakeCollector()
    adb, game = {"ok": False, "detail": "no_server"}, {"ok": False, "detail": "game_not_on_screen"}
    health = _health(col, clock, harvest=True, adb=adb, game=game)

    assert health.poll() is False
    snap = health.snapshot()
    assert snap["waiting_for"] == "ADB" and snap["detail"] == "no_server" and not snap["stuck"]

    clock.t += 7
    adb["ok"] = True
    col.running = True
    assert health.poll() is False
    assert health.snapshot()["waiting_for"] == "game in front"
    assert health.snapshot()["detail"] == "game_not_on_screen"

    clock.t += 3
    game["ok"] = True
    col.screen = "home"
    assert health.poll() is True
    assert col.events() == ["startup_link_ready"] * 4 + ["startup_ready"]
    summary = col.logs[-1][1]
    assert summary == "Startup ready in 10s: ADB 7s, game in front 10s, Harvesting 7s, screen read 10s"
    assert health.snapshot()["done"] is True

    clock.t += 5
    assert health.poll() is True
    assert len(col.logs) == 5  # nothing logged again


def test_the_game_check_waits_for_adb():
    clock, col = Clock(), FakeCollector()
    seen: list[str] = []
    health = StartupHealth(
        col, FakeFrames(), harvest_wanted=lambda: False, clock=clock,
        adb_check=lambda frames: (False, "device offline", None),
        game_check=lambda serial, display: seen.append(serial) or (True, None),
    )
    health.poll()
    assert seen == []
    links = {link["key"]: link for link in health.snapshot()["links"]}
    assert links["game"]["state"] == "waiting"


def test_with_harvesting_saved_off_only_the_connection_is_expected():
    clock, col = Clock(), FakeCollector()
    health = _health(col, clock, harvest=False, adb={"ok": True}, game={"ok": True})
    clock.t += 4
    assert health.poll() is True
    assert col.logs[-1][1] == "Startup ready in 4s: ADB 4s, game in front 4s (Harvesting off)"
    states = {link["key"]: link["state"] for link in health.snapshot()["links"]}
    assert states == {"adb": "ready", "game": "ready", "harvesting": "off", "screen": "off"}


def test_a_link_missing_after_five_minutes_is_reported_once_with_its_reason():
    clock, col = Clock(), FakeCollector()
    notices: list[str] = []
    game = {"ok": False, "detail": "covered_by:com.android.launcher"}
    health = _health(col, clock, harvest=False, adb={"ok": True}, game=game)
    health.notify = notices.append

    health.poll()
    clock.t += startup_health.STUCK_AFTER_SEC - 1
    health.poll()
    assert "startup_stuck" not in col.events()

    clock.t += 1
    health.poll()
    clock.t += 30
    health.poll()
    assert col.events().count("startup_stuck") == 1
    assert notices == ["Startup stuck: game in front not ready after 5 min (covered_by:com.android.launcher)"]
    snap = health.snapshot()
    assert snap["stuck"] is True and snap["waiting_for"] == "game in front"

    game["ok"] = True
    assert health.poll() is True
    assert col.events()[-1] == "startup_ready"


def test_a_screen_is_read_only_while_harvesting_runs():
    clock, col = Clock(), FakeCollector()
    col.screen = "home"  # left over, but Harvesting is not running
    health = _health(col, clock, harvest=True, adb={"ok": True}, game={"ok": True})
    assert health.poll() is False
    assert health.snapshot()["waiting_for"] == "Harvesting"
