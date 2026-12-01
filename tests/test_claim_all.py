"""Claim-all queue: one press of Run per reward routine through request_routine, spaced by the one-owner rule."""
from __future__ import annotations

import pytest

from tests.support.fakes import FakeFrames, battle_frame, blank_frame, make_app, make_collector, record_adb_taps
from towerpilot import __version__, owners, screens
from towerpilot.runtime import routine_scheduler
from towerpilot.schema.status import StatusModel

REWARDS = ["daily_quests", "guild_rewards", "event_missions", "store_gift"]


@pytest.fixture
def col(monkeypatch):
    sent = record_adb_taps(monkeypatch)
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
    collector, _ = make_collector(frame=battle_frame())
    collector.running = True
    starts: list[tuple] = []

    def fake_start(task, *, battle_live, trigger="manual", entry="battle", resync=False):
        starts.append((task, trigger, entry))
        collector._battle_menu.active = True
        collector._battle_menu.task = task
        collector._battle_menu._trigger = trigger
        return {}

    monkeypatch.setattr(collector._battle_menu, "start", fake_start)
    collector._starts = starts
    collector._sent = sent
    yield collector
    assert sent == []  # claim-all never taps on its own; every test ends with no ADB tap sent


def _finish(col):
    col._battle_menu.active = False


def test_refused_with_harvesting_off(col):
    col.running = False
    res = col.request_claim_all()
    assert res["outcome"] == "refused" and res["reason"] == "harvesting_off"
    assert res["message"] == routine_scheduler._ROUTINE_REFUSALS["harvesting_off"]
    assert col._claim_queue == [] and col._starts == []
    assert col._sent == []


def test_queued_in_live_battle_starts_the_first(col):
    res = col.request_claim_all()
    assert res["outcome"] == "queued" and res["tasks"] == REWARDS
    assert col._starts == [("daily_quests", "claim_all", "battle")]
    assert col._claim_queue == REWARDS[1:]
    assert col._sent == []


def test_queue_advances_one_routine_at_a_time(col):
    col.request_claim_all()
    col._step_claim_queue(1e9)
    assert len(col._starts) == 1 and col._claim_queue == REWARDS[1:]  # active routine: nothing starts
    _finish(col)
    col._step_claim_queue(1e9 + 100)
    assert [s[0] for s in col._starts] == REWARDS[:2] and col._claim_queue == REWARDS[2:]
    _finish(col)
    col._step_claim_queue(1e9 + 200)
    assert [s[0] for s in col._starts] == REWARDS[:3] and col._claim_queue == REWARDS[3:]
    _finish(col)
    col._step_claim_queue(1e9 + 300)
    assert [s[0] for s in col._starts] == REWARDS and col._claim_queue == []
    assert col._sent == []


def test_transient_refusal_keeps_the_head_and_retries_slowly(col):
    col.request_claim_all()
    now = 1e9
    col._step_claim_queue(now)  # routine_active: head stays
    assert col._claim_queue == REWARDS[1:]
    assert col._claim_next_try_at == now + routine_scheduler._HOME_AUTO_CHECK_SEC
    _finish(col)
    col._step_claim_queue(now + 1.0)  # too soon
    assert len(col._starts) == 1
    col._step_claim_queue(now + routine_scheduler._HOME_AUTO_CHECK_SEC)
    assert len(col._starts) == 2


@pytest.mark.parametrize(
    "reason",
    ["routine_active", "scan_running", "setup_test_active", "nav_owns_screen", "home_ad_pending", "not_home"],
)
def test_every_transient_refusal_keeps_the_head(col, monkeypatch, reason):
    asked: list[tuple[str, str]] = []

    def refuse(task, *, trigger="manual"):
        asked.append((task, trigger))
        return {"outcome": "refused", "task": task, "reason": reason, "message": reason}

    monkeypatch.setattr(col, "request_routine", refuse)
    col._claim_queue = list(REWARDS)
    now = 1e9
    col._step_claim_queue(now)
    assert col._claim_queue == REWARDS
    assert col._claim_next_try_at == now + routine_scheduler._HOME_AUTO_CHECK_SEC
    col._step_claim_queue(now + routine_scheduler._HOME_AUTO_CHECK_SEC - 0.001)  # not yet
    assert asked == [("daily_quests", "claim_all")]
    col._step_claim_queue(now + routine_scheduler._HOME_AUTO_CHECK_SEC)
    assert asked == [("daily_quests", "claim_all")] * 2 and col._claim_queue == REWARDS


def test_second_request_is_refused_while_active(col):
    col.request_claim_all()
    res = col.request_claim_all()
    assert res["outcome"] == "refused" and res["reason"] == "claim_all_active"
    assert res["message"] == "Claim all is already running"
    assert col._claim_queue == REWARDS[1:]


def test_cancel_and_stop_and_harvesting_off_empty_the_queue(col):
    col.request_claim_all()
    col.cancel_battle_menu()
    assert col._claim_queue == []
    col.request_claim_all()
    col.stop()
    assert col._claim_queue == []
    col.running = True
    col._claim_queue = list(REWARDS)
    col._claim_next_try_at = 0.0
    col.running = False
    col._step_claim_queue(1e9)
    assert col._claim_queue == []


def test_a_tick_that_started_a_queued_routine_starts_no_auto_routine(col, monkeypatch):
    started: list[str] = []
    monkeypatch.setattr(col, "_start_due_auto_routine", lambda *a, **k: started.append("auto"))
    col._claim_queue = list(REWARDS)
    col.step_once()
    assert [s[0] for s in col._starts] == ["daily_quests"]
    assert started == []  # the routine is active, so the auto step is refused by screen_free


def test_every_start_goes_through_routine_decision(col, monkeypatch):
    requests: list[str] = []
    real = owners.screen_free

    def spy(snap, request):
        requests.append(request)
        return real(snap, request)

    monkeypatch.setattr(owners, "screen_free", spy)
    col.request_claim_all()
    _finish(col)
    col._step_claim_queue(1e9)
    assert col._starts and set(requests) <= {"manual_routine", "manual_routine_home"}
    assert len(requests) == len(col._starts)


def test_status_validates_with_the_new_keys(col):
    col.request_claim_all()
    st = col.status()
    assert st["routines"]["claim_queue"] == REWARDS[1:]
    assert st["battle_menu"]["last_results"] == {}
    col._battle_menu.last_results["history"] = {
        "at": 1.0, "ok": True, "summary": "ok", "trigger": "auto", "entry": "battle", "claimed": None,
    }
    StatusModel.model_validate({"version": __version__, **col.status()})


def test_api_claim_all(tmp_path, monkeypatch):
    sent = record_adb_taps(monkeypatch)
    app = make_app(tmp_path, FakeFrames(battle_frame()))
    try:
        gem = app.extensions["towerpilot"]["collector"]
        client = app.test_client()
        monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
        monkeypatch.setattr(gem._battle_menu, "start", lambda *a, **k: {})
        gem.running = True
        r = client.post("/api/routines", json={"action": "claim_all"})
        assert r.status_code == 200
        body = r.get_json()
        assert body["claim_all"]["outcome"] == "queued" and "battle_menu" in body and "status" in body
        r = client.post("/api/routines", json={"action": "claim_all"})
        assert r.status_code == 409
        body = r.get_json()
        assert body["error"] == "Claim all is already running" and body["claim_all"]["reason"] == "claim_all_active"
        assert client.post("/api/routines", json={"action": "bogus"}).status_code == 400
        assert sent == []
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def test_claim_all_stays_active_until_the_last_started_routine_finishes(col):
    col.request_claim_all()
    _finish(col)
    col._step_claim_queue(1e9)
    _finish(col)
    col._step_claim_queue(1e9 + 100)
    _finish(col)
    col._step_claim_queue(1e9 + 200)
    assert col._claim_queue == [] and col._battle_menu.active is True  # Store Gift running, queue empty
    assert col.claim_all_active() is True
    assert col.status()["routines"]["claim_all_active"] is True
    res = col.request_claim_all()
    assert res["outcome"] == "refused" and res["reason"] == "claim_all_active"
    assert [s[0] for s in col._starts] == REWARDS  # nothing queued twice
    _finish(col)
    assert col.claim_all_active() is False
    assert col.request_claim_all()["outcome"] == "queued"


def test_a_manual_rerun_of_the_batch_last_routine_is_not_counted_as_claim_all(col):
    col.request_claim_all()
    _finish(col)
    col._step_claim_queue(1e9)
    _finish(col)
    col._step_claim_queue(1e9 + 100)
    _finish(col)
    col._step_claim_queue(1e9 + 200)
    assert col._starts[-1] == ("store_gift", "claim_all", "battle")
    _finish(col)  # no claim-queue step runs in between (e.g. Run Flow took that tick)
    col._battle_menu.start("store_gift", battle_live=True)  # the person runs the same routine again by hand
    assert col.claim_all_active() is False
    assert col.request_claim_all()["outcome"] == "queued"
