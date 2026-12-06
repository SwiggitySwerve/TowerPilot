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
        self.beat: dict[str, Any] = {"running": False, "thread_alive": False, "stuck": None, "last_tick_sec_ago": None}
        self.logs: list[tuple[str, str, dict[str, Any]]] = []

    def heartbeat(self) -> dict[str, Any]:
        return dict(self.beat)

    def log(self, msg: str, *, event: str = "info", **data: Any) -> None:
        self.logs.append((event, msg, data))

    def events(self) -> list[str]:
        return [e for e, _, _ in self.logs]

    def ticking(self) -> None:
        self.running = True
        self.beat = {"running": True, "thread_alive": True, "stuck": None, "last_tick_sec_ago": 0.2}


class FakeFrames:
    serial = "127.0.0.1:16384"


def _health(collector: FakeCollector, clock: Clock, *, harvest: bool, adb: dict, game: dict) -> StartupHealth:
    def adb_check(frames: Any) -> tuple[bool, str | None, int | None]:
        return adb["ok"], adb.get("detail"), adb.get("display", 1)

    def game_check(serial: str, display: int | None) -> tuple[bool, str | None]:
        game.setdefault("seen", []).append(display)
        return game["ok"], game.get("detail")

    return StartupHealth(collector, FakeFrames(), harvest_on=harvest, clock=clock, adb_check=adb_check, game_check=game_check)


def test_each_link_logs_once_then_one_summary_line():
    clock, col = Clock(), FakeCollector()
    adb, game = {"ok": False, "detail": "no_server"}, {"ok": False, "detail": "game_not_on_screen"}
    health = _health(col, clock, harvest=True, adb=adb, game=game)

    assert health.poll() is False
    assert health.snapshot() == {
        "done": False, "elapsed_sec": 0.0, "waiting_for": "ADB", "detail": "no_server", "stuck": False,
    }

    clock.t += 7
    adb["ok"] = True
    col.ticking()
    assert health.poll() is False
    assert health.snapshot()["waiting_for"] == "game in front"
    assert health.snapshot()["detail"] == "game_not_on_screen"

    clock.t += 3
    game["ok"] = True
    assert health.poll() is True
    assert col.events() == ["startup_link_ready"] * 3 + ["startup_ready"]
    assert col.logs[-1][1] == "Startup ready in 10s: ADB 7s, game in front 10s, Harvesting 7s"
    assert health.snapshot()["done"] is True and health.snapshot()["waiting_for"] is None

    clock.t += 5
    assert health.poll() is True
    assert len(col.logs) == 4  # nothing logged again


def test_every_link_must_hold_in_the_same_check():
    """A link that was ready once and failed again is not counted: startup finishes on one consistent check."""
    clock, col = Clock(), FakeCollector()
    adb, game = {"ok": True}, {"ok": False, "detail": "game_not_on_screen"}
    health = _health(col, clock, harvest=False, adb=adb, game=game)
    health.poll()  # ADB ready, game not
    adb.update(ok=False, detail="offline")
    game["ok"] = True
    assert health.poll() is False
    assert health.snapshot()["waiting_for"] == "ADB" and health.snapshot()["detail"] == "offline"
    assert col.events() == ["startup_link_ready"]  # ADB's first success, logged once


def test_the_game_check_uses_this_checks_display_and_waits_for_adb():
    clock, col = Clock(), FakeCollector()
    adb, game = {"ok": True, "display": 1}, {"ok": False}
    health = _health(col, clock, harvest=False, adb=adb, game=game)
    health.poll()
    adb["display"] = 2  # MuMu exposes the game display later
    health.poll()
    adb["ok"] = False
    health.poll()
    assert game["seen"] == [1, 2]  # no game check without ADB in the same check
    assert health.snapshot()["waiting_for"] == "ADB"


def test_with_harvesting_saved_off_only_the_connection_is_expected():
    clock, col = Clock(), FakeCollector()
    health = _health(col, clock, harvest=False, adb={"ok": True}, game={"ok": True})
    clock.t += 4
    assert health.poll() is True
    assert col.logs[-1][1] == "Startup ready in 4s: ADB 4s, game in front 4s (Harvesting off)"


def test_harvesting_counts_once_its_loop_has_ticked():
    clock, col = Clock(), FakeCollector()
    health = _health(col, clock, harvest=True, adb={"ok": True}, game={"ok": True})
    col.beat = {"running": False, "thread_alive": False, "stuck": None, "last_tick_sec_ago": 4.0}
    col.running = True  # restarted after the snapshot was taken: the snapshot alone decides
    assert health.poll() is False
    assert health.snapshot()["detail"] == "Harvesting is not running"
    col.beat = {"running": True, "thread_alive": True, "stuck": None, "last_tick_sec_ago": None}  # no tick yet
    assert health.poll() is False
    assert health.snapshot()["detail"] == "no collector tick yet"
    col.beat = {"running": True, "thread_alive": True, "stuck": "collector tick stuck for 61s", "last_tick_sec_ago": 3.0}
    assert health.poll() is False
    assert health.snapshot()["detail"] == "collector tick stuck for 61s"
    col.ticking()
    assert health.poll() is True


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


def test_the_adb_check_needs_the_fresh_display_to_match_the_tap_gates(monkeypatch):
    calls: list[tuple] = []

    class Frames(FakeFrames):
        gate: Any = 1

        @property
        def input_display(self) -> int:
            if isinstance(self.gate, Exception):
                raise self.gate
            return self.gate

    def get_state(serial: str, *, track: bool = True) -> str:
        calls.append(("state", track))
        return state["value"]

    state, fresh = {"value": "offline"}, {"value": ("2", 1)}
    monkeypatch.setattr(startup_health.adb, "get_state", get_state)
    monkeypatch.setattr(startup_health.adb, "resolve_game_display", lambda serial: fresh["value"])
    monkeypatch.setattr(startup_health.adb, "recover", lambda *a, **k: calls.append(("recover",)))
    frames = Frames()
    assert startup_health.check_adb(frames) == (False, "offline", None)
    state["value"] = "device"
    assert startup_health.check_adb(frames) == (True, None, 1)
    fresh["value"] = ("2", 2)  # Android remapped the display; the capture still holds 1
    assert startup_health.check_adb(frames) == (False, "game display moved (taps use 1, now 2)", None)
    frames.gate = 2
    assert startup_health.check_adb(frames) == (True, None, 2)
    frames.gate = RuntimeError("Secondary display 2 has no matching logical input display")
    ok, detail, _ = startup_health.check_adb(frames)
    assert ok is False and detail.startswith("display lookup failed (Secondary display 2")
    assert ("recover",) not in calls
    assert all(c == ("state", False) for c in calls)


def test_an_untracked_state_read_leaves_the_offline_timer_alone(monkeypatch):
    from towerpilot import adb

    class Offline(Exception):
        pass

    def refuse(*a, **k):
        raise adb.AdbError("device offline")

    monkeypatch.setattr(adb.socket, "create_connection", refuse)
    adb._offline_since.clear()
    assert adb.get_state("127.0.0.1:16384", track=False) == "offline"
    assert adb._offline_since == {}
    assert adb.get_state("127.0.0.1:16384") == "offline"
    assert (adb.HOST, "127.0.0.1:16384") in adb._offline_since
    adb._offline_since.clear()
