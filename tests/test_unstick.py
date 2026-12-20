"""The Unstick control: ends the owner on the screen (soft, then hard on a second press), drops a queued scan and Claim
all, releases nav's hold and makes nav read the screen again, with no tap of its own; refused while a tick is hung."""
from __future__ import annotations

import copy
import threading

import pytest

from tests.support.fakes import make_app, record_adb_taps
from tests.test_stuck_watch import Frames, Owner, _events
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.runtime import stuck_watch


@pytest.fixture
def col(tmp_path):
    c = GemCollector(Frames(), copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "events.jsonl")
    c.events, c.notices = [], []
    c.log = lambda msg, *, event="info", **data: c.events.append((event, data))
    c.set_notifier(lambda msg, title="": c.notices.append(msg))
    c.menu_state = "obscured"
    c._nav.current_screen = "home"
    return c


def test_a_routine_is_soft_cancelled_then_hard_cancelled_on_a_second_press(col):
    routine = Owner(active=True, task="history", phase="work", cancels=[], left_overlay=None)
    col._battle_menu = routine
    assert col.stuck_cancelling() is None
    first = col.unstick()
    assert routine.cancels == ["soft"] and first["actions"] == ["soft cancel of routine history in phase work"]
    routine.phase = "return_to_game"  # the soft cancel's verified return is still running
    col._track_stuck(1.0)
    assert col.stuck_cancelling() == "routine history in phase return_to_game"  # the dashboard keeps Unstick up
    col.unstick()
    assert routine.cancels == ["soft", "hard"]
    routine.active = False
    col._track_stuck(2.0)
    assert col.stuck_cancelling() is None


def test_a_setup_test_is_cancelled_and_its_run_state_cleared(col):
    col._setup_tester = Owner(active=True, phase="confirm_surrender", cancels=[])
    col.current_wave, col._run_started_at = 42, 123.0
    col.unstick()
    assert col._setup_tester.cancels == ["soft"]
    assert col.current_wave is None and col._run_started_at is None


def test_a_queued_scan_claim_all_and_hold_are_dropped_and_nav_reads_again(col):
    col._scanner = Owner(running=False, queued=True, phase="idle", progress="", cancels=[])
    col._claim_queue, col._claim_refused_since = ["daily_quests", "guild_rewards"], 5.0
    col._nav.hold_reason = "ticket_dialog"
    col._nav.last_scan, col._nav.cooldown_until = 1e9, 1e9
    res = col.unstick()
    assert col._scanner.cancels == ["soft"]
    assert col._claim_queue == [] and col._claim_refused_since is None
    assert col._nav.hold_reason is None
    assert col._nav.last_scan == 0.0 and col._nav.cooldown_until == 0.0
    assert res == {
        "outcome": "done",
        "actions": ["queued scan dropped", "Claim all dropped (daily_quests, guild_rewards)", "hold ticket_dialog released"],
    }
    assert _events(col, "unstick")[0]["actions"] == res["actions"]


def test_the_stuck_report_is_cleared_and_the_watch_starts_again(col):
    col._nav.hold_reason = "ticket_dialog"
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.SCREEN_STUCK_SEC)
    assert col.stuck_reason is not None
    col.unstick()
    assert col.stuck_reason is None and col.heartbeat()["no_progress"] is None
    col._nav.hold_reason = "ticket_dialog"  # held again on the next read: a full deadline before another report
    col._track_stuck(stuck_watch.SCREEN_STUCK_SEC + 1)
    col._track_stuck(2 * stuck_watch.SCREEN_STUCK_SEC)
    assert col.stuck_reason is None


def test_nothing_on_the_screen_still_answers(col):
    assert col.unstick() == {"outcome": "done", "actions": []}


def test_routine_unstick_checks_for_new_work_under_the_collector_lock(col):
    col.running = True
    col._claim_queue = ["daily_quests"]
    col._nav.hold_reason = "ticket_dialog"
    assert col.unstick(idle_only=True)["outcome"] == "refused"
    assert col._claim_queue == ["daily_quests"] and col._nav.hold_reason == "ticket_dialog"
    col._claim_queue.clear()
    assert col.unstick(idle_only=True)["outcome"] == "done"
    assert col._unstick_escape and col._nav.hold_reason is None


def test_routine_unstick_refuses_harvesting_off_or_invalid_options(tmp_path):
    app = make_app(tmp_path)
    try:
        client = app.test_client()
        assert client.post("/api/unstick", json={"idle_only": True}).status_code == 409
        assert client.post("/api/unstick", json={"idle_only": "yes"}).status_code == 400
        assert client.post("/api/unstick", data={"idle_only": "true"}).status_code == 400
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_routine_unstick_preserves_an_in_flight_prize_check(col):
    col.running = True
    col._nav._expected_from, col._nav._expected_target = "tournament_prize", "claim"
    col._nav._expected_next = ("tournament_board", "home")
    assert col.unstick(idle_only=True)["outcome"] == "refused"
    assert col._nav.prize_claim_pending and not col._unstick_escape


def test_routine_unstick_cannot_acknowledge_a_concurrent_touch(col, monkeypatch):
    col.running = True
    monkeypatch.setattr(col, "release_user_hold", lambda: pytest.fail("only the stuck banner may release a touch"))
    assert col.unstick(idle_only=True)["outcome"] == "done"


def test_a_hung_tick_refuses_unstick(col, monkeypatch):
    monkeypatch.setattr(stuck_watch, "UNSTICK_LOCK_SEC", 0.1)
    held, release = threading.Event(), threading.Event()

    def hold():
        with col._lock:
            held.set()
            release.wait(5.0)

    t = threading.Thread(target=hold, daemon=True)
    t.start()
    held.wait(5.0)
    try:
        res = col.unstick()
    finally:
        release.set()
        t.join(5.0)
    assert res["outcome"] == "refused" and res["reason"] == "tick_hung"
    assert col.events == []  # answered without telemetry


def test_api_unstick_answers_at_once_and_sends_no_tap(tmp_path, monkeypatch):
    taps = record_adb_taps(monkeypatch)
    app = make_app(tmp_path)
    try:
        client = app.test_client()
        app.extensions["towerpilot"]["collector"]._nav.hold_reason = "ticket_dialog"
        res = client.post("/api/unstick", json={})
        assert res.status_code == 200
        body = res.get_json()
        assert body["unstick"]["actions"] == ["hold ticket_dialog released"]
        assert "status" not in body  # never waits on the next tick's lock; the dashboard's poll refreshes
        assert not [cmd for cmd in taps if "input" in cmd]
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_api_unstick_refused_while_a_tick_is_hung(tmp_path, monkeypatch):
    app = make_app(tmp_path)
    try:
        col = app.extensions["towerpilot"]["collector"]
        monkeypatch.setattr(col, "unstick", lambda **kw: {"outcome": "refused", "reason": "tick_hung", "message": "hung"})
        res = app.test_client().post("/api/unstick", json={})
        assert res.status_code == 409 and res.get_json()["error"] == "hung" and "status" not in res.get_json()
    finally:
        app.extensions["towerpilot"]["shutdown"]()
