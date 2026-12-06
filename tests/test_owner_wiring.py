"""The owner protocol as wired into GemCollector: tick order, _owner_snapshot and screen_free at each admission path."""
from __future__ import annotations

import itertools
import re
import time

import pytest

from tests.support.fakes import battle_frame, blank_frame, make_collector, record_adb_taps
from towerpilot import __version__
from towerpilot import collector as collector_mod
from towerpilot import owners, screens
from towerpilot.owners import OWNER_ORDER, OwnerSnapshot
from towerpilot.schema.status import StatusModel

_AUTO_ON = {"routines": {"auto_claim_event": True}}

# owner -> (how to make it active, the step call that proves it stepped)
_OWNERS = {
    "setup_test": (lambda col: setattr(col._setup_tester, "active", True), "setup.step"),
    "routine": (lambda col: setattr(col._battle_menu, "active", True), "routine.step"),
    "scanner": (lambda col: setattr(col._scanner, "running", True), "scan.step"),
    "navigator": (lambda col: setattr(col._nav, "pending_action", ("end_stats_home", None, 0.0)), "nav.step"),
}


def _spy_steps(col, monkeypatch, consumes: str | None):
    """Record every owner step; the owner named in `consumes` reports that it used the tick."""
    calls: list[str] = []

    def make(name, owner_name):
        def spy(*args, **kwargs):
            calls.append(name)
            return owner_name == consumes

        return spy

    monkeypatch.setattr(col._setup_tester, "step", make("setup.step", "setup_test"))
    monkeypatch.setattr(col._battle_menu, "step", make("routine.step", "routine"))
    monkeypatch.setattr(col._scanner, "step", make("scan.step", "scanner"))
    monkeypatch.setattr(col._scanner, "try_start_from_frame", lambda *a, **k: False)
    monkeypatch.setattr(col._nav, "step", make("nav.step", "navigator"))
    return calls


def test_step_once_offers_the_tick_to_owners_in_owner_order(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    seen: list[str] = []
    for name in OWNER_ORDER:
        monkeypatch.setattr(col, f"_tick_{name}", lambda frame, now, n=name: seen.append(n) or False)
    col.step_once()
    assert tuple(seen) == OWNER_ORDER


@pytest.mark.parametrize("request_name", ["manual_routine", "manual_routine_home"])
def test_every_manual_routine_refusal_has_a_message_and_reaches_the_decision(monkeypatch, request_name):
    from towerpilot.runtime import routine_scheduler

    col, _ = make_collector(frame=blank_frame())
    col.running = True
    for _fact, _refuses, reason in owners.ADMISSION_CHECKS[request_name]:
        assert reason in routine_scheduler._ROUTINE_REFUSALS
        monkeypatch.setattr(owners, "screen_free", lambda snap, request, r=reason: r)
        dec = col._routine_decision("daily_quests", True)
        assert dec["reason"] == reason and dec["available"] is False
        assert dec["message"] == routine_scheduler._ROUTINE_REFUSALS[reason].format(label="Daily Quests")


def test_an_owner_refusal_without_a_named_branch_still_refuses_a_manual_routine(monkeypatch):
    from towerpilot.runtime import routine_scheduler

    col, _ = make_collector(frame=blank_frame())
    col.running = True
    monkeypatch.setattr(owners, "screen_free", lambda snap, request: "nav_owns_screen")
    monkeypatch.setitem(routine_scheduler._ROUTINE_REFUSALS, "nav_owns_screen", "The navigator owns the screen")
    dec = col._routine_decision("daily_quests", True)
    assert dec["available"] is False
    assert dec["reason"] == "nav_owns_screen"


def test_any_owner_refusal_refuses_a_scan(monkeypatch):
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    monkeypatch.setattr(owners, "screen_free", lambda snap, request: "scan_queued")
    with pytest.raises(RuntimeError):
        col.request_scan()


def test_setup_test_admission_uses_the_effective_battle_state(monkeypatch):
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    col.battle_live = False
    monkeypatch.setattr(col, "_effective_battle_live", lambda: True)
    seen: list[bool] = []
    real = owners.screen_free

    def spy(snap, request):
        seen.append(snap.battle_live)
        return real(snap, request)

    monkeypatch.setattr(owners, "screen_free", spy)
    monkeypatch.setattr(col._setup_tester, "start_iteration", lambda **kw: {"active": True})
    col.request_setup_test()
    assert seen[-1] is True


def test_setup_test_refusals_come_before_the_battle_preview_read(monkeypatch):
    col, _ = make_collector(frame=blank_frame())
    col.running = False

    def broken_preview():
        raise RuntimeError("preview read failed")

    monkeypatch.setattr(col, "_effective_battle_live", broken_preview)
    with pytest.raises(RuntimeError, match="Turn Gem Harvesting ON"):
        col.request_setup_test()


@pytest.mark.parametrize("higher,lower", list(itertools.combinations(OWNER_ORDER, 2)))
def test_when_two_owners_are_active_the_higher_one_steps_and_the_lower_does_not(higher, lower, monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    calls = _spy_steps(col, monkeypatch, consumes=higher)
    _OWNERS[higher][0](col)
    _OWNERS[lower][0](col)
    col.step_once()
    assert _OWNERS[higher][1] in calls
    assert _OWNERS[lower][1] not in calls


def test_a_lower_owner_steps_once_every_higher_owner_declines_the_tick(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    calls = _spy_steps(col, monkeypatch, consumes="navigator")
    for name in ("setup_test", "routine", "scanner"):
        _OWNERS[name][0](col)
    col._scanner.running = False  # a running scanner always consumes the off-battle tick
    col.step_once()
    assert calls == ["setup.step", "routine.step", "nav.step"]


def test_owner_snapshot_reflects_each_controller(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    assert col._owner_snapshot() == OwnerSnapshot()
    col.running = True
    col._setup_tester.active = True
    assert col._owner_snapshot() == OwnerSnapshot(running=True, setup_test_active=True)
    col._setup_tester.active = False
    col._battle_menu.active = True
    assert col._owner_snapshot() == OwnerSnapshot(running=True, routine_active=True)
    col._battle_menu.active = False
    col._scanner.running = True
    assert col._owner_snapshot() == OwnerSnapshot(running=True, scan_running=True)
    col._scanner.running = False
    col._scanner.queued = True
    assert col._owner_snapshot() == OwnerSnapshot(running=True, scan_queued=True)
    col._scanner.queued = False
    col._nav.pending_action = object()
    assert col._owner_snapshot() == OwnerSnapshot(running=True, nav_owns_screen=True)
    col._nav.pending_action = None
    col._home_ad_due_at = 1.0
    assert col._owner_snapshot() == OwnerSnapshot(running=True, home_ad_pending=True)
    col._home_ad_due_at = None
    col._home_ad_verify_at = 1.0
    assert col._owner_snapshot() == OwnerSnapshot(running=True, home_ad_pending=True)
    col._home_ad_verify_at = None
    col.battle_live = True
    col._battle_is_tournament = True
    col.ad_pending_due_at = 1.0
    assert col._owner_snapshot() == OwnerSnapshot(
        running=True, battle_live=True, tournament=True, ad_pending=True
    )


@pytest.fixture
def requests_seen(monkeypatch):
    record_adb_taps(monkeypatch)
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
    seen: list[str] = []
    real = owners.screen_free

    def spy(snap, request):
        seen.append(request)
        return real(snap, request)

    monkeypatch.setattr(owners, "screen_free", spy)
    return seen


def test_routine_decision_asks_for_a_manual_routine(requests_seen):
    col, _ = make_collector(frame=blank_frame())
    col._routine_decision("history", True)
    assert requests_seen == ["manual_routine"]


def test_home_auto_step_asks_for_the_home_auto_routine(requests_seen):
    col, _ = make_collector(_AUTO_ON, frame=blank_frame())
    col.running = True
    col._step_home_auto_routines(blank_frame(), time.monotonic() + 1e6)
    assert requests_seen == ["auto_routine_home"]


def test_battle_auto_step_asks_for_the_battle_auto_routine(requests_seen):
    col, _ = make_collector(_AUTO_ON, frame=battle_frame())
    col.running = True
    col._step_auto_routines(time.monotonic() + 1e6)
    assert requests_seen == ["auto_routine_battle"]


def test_request_scan_asks_for_a_scan(requests_seen):
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    col.request_scan()
    assert requests_seen == ["scan"]
    with pytest.raises(RuntimeError, match="Turn Gem Harvesting ON before starting an inventory scan"):
        col.running = False
        col.request_scan()


def test_request_setup_test_asks_for_a_setup_test_and_keeps_its_refusals(requests_seen):
    col, _ = make_collector(frame=battle_frame())
    with pytest.raises(RuntimeError, match="Turn Gem Harvesting ON before running a setup test"):
        col.request_setup_test()
    col.running = True
    col._battle_menu.active = True
    with pytest.raises(RuntimeError, match="Cannot start a setup test while a Battle Menu routine is active"):
        col.request_setup_test()
    assert requests_seen == ["setup_test", "setup_test"]


def test_request_setup_test_without_require_running_still_refuses_an_active_routine(requests_seen):
    col, _ = make_collector(frame=battle_frame())
    col._battle_menu.active = True
    with pytest.raises(RuntimeError, match="Battle Menu routine is active"):
        col.request_setup_test(require_running=False)


def test_the_collector_no_longer_reads_navigator_or_setup_test_privates():
    sources = [collector_mod.__file__, *(p for p in _runtime_files())]
    pattern = re.compile(r"nav\._legacy_guard|nav\._last_|setup_tester\._validate_max_wave")
    for path in sources:
        text = open(path, encoding="utf8").read()
        assert not pattern.search(text), path


def test_nav_clear_hold_matches_the_writes_it_replaced(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    nav = col._nav
    nav._set_hold("max_runs", col._rules_cfg(), profile={"id": "p"})
    nav.pending_action = ("home_battle",)
    nav.clear_hold()
    assert nav.hold_reason is None and nav.last_hold_reason is None
    assert nav.last_hold_profile == {"id": "p"} and nav.pending_action == ("home_battle",)
    nav._set_hold("max_runs", col._rules_cfg(), profile={"id": "p"})
    nav.clear_hold(profile=True)
    assert nav.hold_reason is None and nav.last_hold_reason is None and nav.last_hold_profile is None


def _runtime_files():
    from pathlib import Path

    return sorted(Path(collector_mod.__file__).parent.joinpath("runtime").glob("*.py"))


@pytest.mark.parametrize("active", [None, *OWNER_ORDER])
def test_status_keeps_the_contract_with_each_owner_active(active, monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    if active is not None:
        _OWNERS[active][0](col)
    status = col.status()
    assert "owner" not in status and "owners" not in status
    StatusModel.model_validate({"version": __version__, **status})  # extra keys are forbidden by the model


def _spy_claim_order(col, monkeypatch):
    calls: list[str] = []
    monkeypatch.setattr(col, "_step_claim_queue", lambda now: calls.append("claim"))
    monkeypatch.setattr(col, "_step_auto_routines", lambda now: calls.append("auto_battle"))
    monkeypatch.setattr(col, "_step_home_auto_routines", lambda frame, now: calls.append("auto_home"))
    return calls


def test_claim_queue_runs_before_the_battle_auto_routines(monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=battle_frame())
    col.running = True
    calls = _spy_claim_order(col, monkeypatch)
    col.step_once()
    assert calls == ["claim", "auto_battle"]


def test_claim_queue_runs_before_the_home_auto_routines(monkeypatch):
    record_adb_taps(monkeypatch)
    monkeypatch.setattr(screens, "identify", lambda frame: screens.Screen(name="home"))
    col, _ = make_collector(frame=blank_frame())
    col.running = True
    calls = _spy_claim_order(col, monkeypatch)
    monkeypatch.setattr(col, "_step_home_ad_gem", lambda *a, **k: None)
    monkeypatch.setattr(col, "_tick_navigator", lambda frame, now: False)
    col.step_once()
    assert calls == ["claim", "auto_home"]


@pytest.mark.parametrize("owner", ["setup_test", "routine"])
def test_claim_queue_never_runs_in_a_tick_an_owner_consumed(owner, monkeypatch):
    record_adb_taps(monkeypatch)
    col, _ = make_collector(frame=battle_frame())
    col.running = True
    calls = _spy_claim_order(col, monkeypatch)
    _spy_steps(col, monkeypatch, consumes=owner)
    _OWNERS[owner][0](col)
    col.step_once()
    assert calls == []
