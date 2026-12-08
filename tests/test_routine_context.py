"""Context-aware routine requests: one server-side decision of where the game is and which path a goal takes.

Battle side-menu routines run only in a live battle; Cards/Modules also have a Home-screen scan path;
nothing ever leaves a live run to reach another context.
"""
from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
import pytest

from app import create_app
from towerpilot import battle_menu, detectors, screens
from towerpilot.collector import ROUTINE_PATHS


def _battle_frame() -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    return frame


def _obscured_frame() -> np.ndarray:
    return np.zeros((2560, 1080, 3), dtype=np.uint8)


class Frames:
    def __init__(self, frame: np.ndarray) -> None:
        self.set_frame(frame)
        self.active_backend = "mumu"
        self.last_error = None
        self.input_display = None

    def set_frame(self, frame: np.ndarray) -> None:
        self.frame = frame
        self.last_frame = frame
        self.last_frame_size = (frame.shape[1], frame.shape[0])

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), "mumu"

    def grab_adb(self):
        return self.frame.copy()

    def read_frame(self, *, prefer_preview: bool = True):
        return self.frame.copy(), "mumu"

    def close(self) -> None:
        pass


@pytest.fixture
def ctx(tmp_path: Path):
    frames = Frames(_battle_frame())
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=frames)
    collector = app.extensions["towerpilot"]["collector"]
    collector.running = True
    try:
        yield app.test_client(), collector, frames
    finally:
        collector.running = False
        app.extensions["towerpilot"]["shutdown"]()


def test_every_battle_menu_task_has_a_path_and_home_paths_are_mapped_per_goal():
    assert set(ROUTINE_PATHS) == set(battle_menu.VALID_TASKS)
    home = {
        "history": "home_menu",
        "cards": "scan", "modules": "scan",
        "event_missions": "home_menu", "guild_rewards": "home_menu", "daily_quests": "home_menu",
        "store_gift": "home_menu",
    }
    for task, paths in ROUTINE_PATHS.items():
        assert paths.get("battle") == "battle_menu"
        assert paths.get("home") == home.get(task), task


@pytest.mark.parametrize("task", battle_menu.VALID_TASKS)
def test_in_battle_every_task_starts_through_the_side_menu(ctx, task):
    client, collector, _frames = ctx
    res = client.post("/api/routines", json={"action": "run", "task": task})
    assert res.status_code == 200
    body = res.get_json()
    assert body["routine"]["outcome"] == "started"
    assert body["routine"]["context"] == "battle"
    assert body["routine"]["via"] == "battle_menu"
    assert body["battle_menu"]["active"] is True and body["battle_menu"]["task"] == task


def test_off_battle_battle_only_tasks_are_refused_with_a_reason(ctx, monkeypatch):
    """A task with no Home path in ROUTINE_PATHS is refused off-battle with reason 'battle_only'."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setitem(ROUTINE_PATHS, "history", {"battle": "battle_menu"})
    res = client.post("/api/routines", json={"action": "run", "task": "history"})
    assert res.status_code == 409
    body = res.get_json()
    assert body["routine"]["outcome"] == "refused"
    assert body["routine"]["reason"] == "battle_only"
    assert "battle" in body["error"].lower()
    assert collector.battle_menu.active is False


def test_off_battle_scan_waits_for_a_confirmed_home_screen(ctx, monkeypatch):
    """Not-a-battle is not proof of Home (popups, run-end stats): queue, never start blind."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    res = client.post("/api/routines", json={"action": "run", "task": "cards"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["routine"]["outcome"] == "queued"
    assert body["routine"]["via"] == "scan"
    assert body["routine"]["reason"] == "waiting_for_home"
    assert collector.scan_status()["running"] is False
    assert collector.scan_status()["queued"] is True


def test_off_battle_scan_starts_on_a_confirmed_home_screen(ctx, monkeypatch):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="home"))
    res = client.post("/api/routines", json={"action": "run", "task": "modules"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["routine"]["outcome"] == "started"
    assert body["routine"]["via"] == "scan"
    assert collector.scan_status()["running"] is True
    assert collector.scan_status()["scope"] == "modules"


def test_explicit_account_scan_on_an_unconfirmed_screen_queues_instead_of_starting(ctx, monkeypatch):
    """Regression: /api/account scan used to start immediately on any non-battle frame."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    res = client.post("/api/account", json={"action": "scan", "scope": "all"})
    assert res.status_code == 200
    scan = res.get_json()["scan"]
    assert scan["running"] is False and scan["queued"] is True


def test_busy_requests_are_refused_with_a_distinct_reason(ctx):
    client, collector, _frames = ctx
    assert client.post("/api/routines", json={"action": "run", "task": "history"}).status_code == 200
    res = client.post("/api/routines", json={"action": "run", "task": "cards"})
    assert res.status_code == 409
    assert res.get_json()["routine"]["reason"] == "routine_active"


def test_harvesting_off_is_refused(ctx):
    client, collector, _frames = ctx
    collector.running = False
    res = client.post("/api/routines", json={"action": "run", "task": "history"})
    assert res.status_code == 409
    assert res.get_json()["routine"]["reason"] == "harvesting_off"


def test_status_availability_matches_the_context(ctx, monkeypatch):
    client, collector, frames = ctx
    avail = client.get("/api/status").get_json()["routines"]["availability"]
    assert avail["event_missions"] == {
        "context": "battle", "via": "battle_menu", "available": True, "reason": None, "message": None,
    }

    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name="home"))
    avail = client.get("/api/status").get_json()["routines"]["availability"]
    for task in ("event_missions", "guild_rewards", "daily_quests", "store_gift", "history"):
        assert avail[task] == {"context": "off_battle", "via": "home_menu", "available": True, "reason": None, "message": None}
    assert avail["cards"] == {"context": "off_battle", "via": "scan", "available": True, "reason": None, "message": None}


@pytest.mark.parametrize("task", ["event_missions", "guild_rewards", "daily_quests", "store_gift", "history"])
def test_off_battle_home_menu_tasks_start_from_a_confirmed_home(ctx, monkeypatch, task):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name="home"))
    res = client.post("/api/routines", json={"action": "run", "task": task})
    assert res.status_code == 200
    body = res.get_json()
    assert body["routine"]["outcome"] == "started"
    assert body["routine"]["context"] == "off_battle" and body["routine"]["via"] == "home_menu"
    assert body["battle_menu"]["active"] is True and body["battle_menu"]["task"] == task
    assert collector.battle_menu.entry == "home"


def test_off_battle_history_resync_passes_resync_flag_on_home_entry(ctx, monkeypatch):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name="home"))
    res = client.post("/api/routines", json={"action": "run", "task": "history", "resync": True})
    assert res.status_code == 200
    assert collector.battle_menu.entry == "home"
    assert collector.battle_menu.cursor.resync is True


@pytest.mark.parametrize("screen_name", ["game_stats", "unknown"])
def test_s7_status_and_dispatch_share_the_home_decision(ctx, monkeypatch, screen_name):
    """Sol S7: on GAME STATS the status used to enable Event / Guild Run while the endpoint refused it."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name=screen_name))
    avail = client.get("/api/status").get_json()["routines"]["availability"]
    for task in ("event_missions", "guild_rewards"):
        assert avail[task]["available"] is False and avail[task]["reason"] == "not_home"
        res = client.post("/api/routines", json={"action": "run", "task": task})
        assert res.status_code == 409 and res.get_json()["routine"]["reason"] == avail[task]["reason"]
    assert avail["cards"]["available"] is True  # the scan path still queues off Home


def test_r2_s7_home_cache_drops_when_the_preview_changes(ctx, monkeypatch):
    """Sol round 2: Home -> GAME STATS inside the cache window kept Run enabled while dispatch refused it."""
    client, collector, frames = ctx
    shown = {"name": "home"}
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name=shown["name"]))
    frames.set_frame(_obscured_frame())
    assert client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]["available"] is True

    stats = _obscured_frame()
    stats[900:1700, 100:980] = (90, 60, 40)  # the GAME STATS panel covers the middle of the screen
    frames.set_frame(stats)
    shown["name"] = "game_stats"
    avail = client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]
    assert avail["available"] is False and avail["reason"] == "not_home"


def test_r3_s7_home_cache_is_keyed_to_the_exact_preview_frame(ctx, monkeypatch):
    """Sol: two real previews (OCR `home` / `unknown`) shared a coarse signature, so status kept Run enabled."""
    client, collector, frames = ctx
    shown = {"name": "home"}
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name=shown["name"]))
    frames.set_frame(_obscured_frame())
    assert client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]["available"] is True

    frames.set_frame(_obscured_frame())  # a new preview that looks the same at coarse resolution
    shown["name"] = "unknown"
    avail = client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]
    assert avail["available"] is False and avail["reason"] == "not_home"


def test_r4_s9_status_identify_runs_outside_the_collector_lock(ctx, monkeypatch):
    """Sol: the advisory status OCR held the collector lock, so a slow read stalled the next collector tick."""
    import threading

    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    lock_free: list[bool] = []

    def try_lock(out: list[bool]) -> None:  # an RLock is released by the thread that took it
        got = collector._lock.acquire(timeout=0.3)
        if got:
            collector._lock.release()
        out.append(got)

    def slow_identify(f, *a, **kw):
        probe: list[bool] = []
        t = threading.Thread(target=try_lock, args=(probe,))
        t.start()
        t.join()
        lock_free.append(probe[0])
        return screens.Screen(name="home")

    monkeypatch.setattr(screens, "identify", slow_identify)
    avail = client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]

    assert lock_free == [True], "another thread (the collector loop) could take the lock during the status identify"
    assert avail["available"] is True


def test_r5_s3_a_failed_status_read_never_overwrites_a_good_answer(ctx, monkeypatch):
    """Sol: two status requests read the same preview; the timed-out one overwrote the other's Home answer."""
    import subprocess

    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    calls = {"n": 0}

    def racing_identify(f, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            collector.routine_availability()  # a concurrent request reads the same frame and succeeds first
            raise subprocess.TimeoutExpired("winocr-warm", 2.5)
        return screens.Screen(name="home")

    monkeypatch.setattr(screens, "identify", racing_identify)
    # This request's read times out; it answers with the Home result the other request stored for this frame
    timed_out = collector.routine_availability()
    assert timed_out["event_missions"]["available"] is True

    avail = client.get("/api/status").get_json()["routines"]["availability"]["event_missions"]
    assert avail["available"] is True
    assert calls["n"] == 2, "the good answer for this frame is reused, not re-read"


@pytest.mark.parametrize("screen_name", ["unknown", "game_stats", "cards"])
def test_off_battle_event_is_refused_off_home(ctx, monkeypatch, screen_name):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(name=screen_name))
    res = client.post("/api/routines", json={"action": "run", "task": "event_missions"})
    assert res.status_code == 409
    body = res.get_json()
    assert body["routine"]["outcome"] == "refused" and body["routine"]["reason"] == "not_home"
    assert "home" in body["error"].lower()
    assert collector.battle_menu.active is False


def _home_marker_frame() -> np.ndarray:
    f = np.zeros((2560, 1080, 3), dtype=np.uint8)
    f[0, 0] = (7, 7, 7)
    return f


def _identify_home_only_on_marker(frame) -> screens.Screen:
    return screens.Screen(name="home" if int(frame[0, 0, 0]) == 7 else "unknown")


def test_routing_uses_the_current_frame_not_the_last_battle_tick(ctx, monkeypatch):
    """A battle tick followed by a Home frame routes to the Home path, not the side menu."""
    client, collector, frames = ctx
    collector.battle_live = True
    collector._last_battle_state = True  # last collector tick said battle
    frames.set_frame(_home_marker_frame())
    monkeypatch.setattr(screens, "identify", _identify_home_only_on_marker)
    body = client.post("/api/routines", json={"action": "run", "task": "modules"}).get_json()
    assert body["routine"]["via"] == "scan"
    assert body["routine"]["outcome"] == "started"
    assert collector.battle_menu.active is False


def test_scan_admission_never_uses_a_stale_preview_frame(ctx, monkeypatch):
    """An old Home preview must not start a scan when the current capture is unconfirmed."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())       # what a fresh capture shows now
    frames.last_frame = _home_marker_frame()  # stale preview from earlier
    monkeypatch.setattr(screens, "identify", _identify_home_only_on_marker)
    body = client.post("/api/routines", json={"action": "run", "task": "cards"}).get_json()
    assert body["routine"]["outcome"] == "queued"
    assert collector.scan_status()["running"] is False

    acct = client.post("/api/account", json={"action": "scan", "scope": "all"}).get_json()
    assert acct["scan"]["running"] is False and acct["scan"]["queued"] is True


def test_home_screen_routes_to_the_scan_even_when_battle_only_guard_is_off(ctx, monkeypatch):
    client, collector, frames = ctx
    collector._cfg["safety"]["battle_only"] = False
    frames.set_frame(_home_marker_frame())
    monkeypatch.setattr(screens, "identify", _identify_home_only_on_marker)
    body = client.post("/api/routines", json={"action": "run", "task": "modules"}).get_json()
    assert body["routine"]["via"] == "scan"
    assert collector.battle_menu.active is False


def test_in_battle_cards_overlay_is_not_the_home_cards_screen():
    """The side-menu Cards overlay shares CARDS / ACTIVE text with Home Cards; its return bar tells them apart."""
    lines = [
        (114, 33, "CARDS"),
        (520, 60, "ACTIVE"),
        (900, 60, "INVENTORY"),
        (2440, 235, "Tap To Return To Game"),
    ]
    assert screens.identify_from_ocr("CARDS", lines).name != "cards"

    def ocr(crops):
        if len(crops) == 1 and crops[0].shape[1] == 740 and crops[0].shape[0] == 120:
            return ["Tap To Return To Game"]  # bottom return bar
        if len(crops) == 1:
            return ["CARDS"]
        if len(crops) == 2:
            return ["ACTIVE", "INVENTORY"]
        return [f"Preset {i}" for i in range(1, len(crops) + 1)]

    assert screens.identify(_obscured_frame(), ocr_fn=ocr).name != "cards"


def test_scan_starts_only_on_a_confirmed_home_screen_not_a_cards_lookalike(ctx, monkeypatch):
    """If the return bar OCR comes back empty, an in-battle Cards overlay can still look like Home Cards.
    Only the Home screen (BATTLE header + difficulty + BATTLE button) admits a scan."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    for lookalike in ("cards", "modules"):
        collector.cancel_scan()
        monkeypatch.setattr(screens, "identify", lambda f, n=lookalike: screens.Screen(name=n))
        body = client.post("/api/routines", json={"action": "run", "task": "cards"}).get_json()
        assert body["routine"]["outcome"] == "queued"
        assert collector.scan_status()["running"] is False


def test_partial_return_bar_read_still_marks_a_battle_overlay():
    for bar in ("RETURN", "Tap To Return", "To Game"):
        lines = [(114, 33, "CARDS"), (520, 60, "ACTIVE"), (2440, 235, bar)]
        assert screens.identify_from_ocr("CARDS", lines).name != "cards", bar


def test_account_scan_without_queueing_is_refused_when_home_is_not_confirmed(ctx, monkeypatch):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    res = client.post("/api/account", json={"action": "scan", "scope": "all", "queue_if_battle": False})
    assert res.status_code == 409
    scan = collector.scan_status()
    assert scan["running"] is False and scan["queued"] is False


def test_refused_no_queue_scan_leaves_an_existing_queued_scan_untouched(ctx, monkeypatch):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    assert client.post("/api/routines", json={"action": "run", "task": "cards"}).get_json()["routine"]["outcome"] == "queued"
    res = client.post("/api/account", json={"action": "scan", "scope": "modules", "queue_if_battle": False})
    assert res.status_code == 409
    scan = collector.scan_status()
    assert scan["queued"] is True and scan["scope"] == "cards"


def test_refused_no_queue_scan_does_not_touch_scanner_state(ctx, monkeypatch):
    """A refused request must not clear the last scan error, swap the scope, or log queue/cancel events."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    collector.scanner.scope, collector.scanner.error = "cards", "Paused: live battle detected"
    events: list[str] = []
    monkeypatch.setattr(collector.scanner, "_log", lambda msg, **kw: events.append(kw.get("event", "")))
    res = client.post("/api/account", json={"action": "scan", "scope": "modules", "queue_if_battle": False})
    assert res.status_code == 409
    scan = collector.scan_status()
    assert scan["scope"] == "cards" and scan["error"] == "Paused: live battle detected"
    assert scan["queued"] is False and scan["running"] is False
    assert events == []


def test_invalid_scope_is_a_400_even_with_a_scan_queued(ctx, monkeypatch):
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="unknown"))
    client.post("/api/routines", json={"action": "run", "task": "cards"})
    res = client.post("/api/account", json={"action": "scan", "scope": "relics", "queue_if_battle": False})
    assert res.status_code == 400


def test_paused_run_home_scans_only_with_explicit_opt_in(ctx, monkeypatch):
    """Home with RESUME (a run left via Exit Battle > Go Home) blocks scans unless the request opts in."""
    client, collector, frames = ctx
    frames.set_frame(_obscured_frame())
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen(name="home", facts={"has_resume": True}))
    default = client.post("/api/account", json={"action": "scan", "scope": "all"}).get_json()["scan"]
    assert default["running"] is False and default["queued"] is True
    collector.cancel_scan()

    res = client.post("/api/account", json={"action": "scan", "scope": "all", "allow_paused_run": True})
    assert res.status_code == 200
    assert res.get_json()["scan"]["running"] is True
