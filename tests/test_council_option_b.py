"""Regression tests for Modified Option B fixes (Steps 0-3)."""
from __future__ import annotations

import queue
import random
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from towerpilot import battle_menu, detectors, loadouts, nav, ocr, profiles, reference_frames, screens
from towerpilot.routines import store
from towerpilot.runtime.routine_scheduler import RoutineSchedulerMixin

_SHAPE = (2560, 1080, 3)


def _blank() -> np.ndarray:
    return np.zeros(_SHAPE, dtype=np.uint8)


# --- Step 0: test capture isolation -----------------------------------------


def test_conftest_isolates_reference_frame_capture_root(tmp_path: Path):
    assert reference_frames.CAPTURE_ROOT == tmp_path / "logs" / "captures"
    assert "TowerPilot" not in str(reference_frames.CAPTURE_ROOT)


# --- Step 1: in-battle Cards/Modules overlay bleed-through guard ------------


@pytest.mark.parametrize("bar_text", ["Tap To Return To Game", "RETURN", "TO GAME", "TAP TO"])
def test_screens_rejects_partial_return_bar_on_modules_overlay(bar_text: str):
    calls = iter(["MODULES", "INVENTORY MERGE SHATTER", bar_text])
    scr = screens.identify(_blank(), ocr_fn=lambda crops: [next(calls, "") for _ in crops])
    assert scr.name == "unknown"
    assert scr.facts.get("battle_overlay") is True
    assert scr.targets == {}


def test_nav_blocks_modules_and_cards_after_battle_until_home_seen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    taps: list[tuple[tuple[int, int], str]] = []
    store_p = profiles.ProfileStore(tmp_path / "profiles.json")
    ctx = nav.VerifiedTapContext(
        grab_verified_frame=lambda: (_blank(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda pt, frame, **kw: taps.append((pt, kw.get("reason", ""))) or {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        rng=random.Random(0),
        now_local_fn=datetime.now,
    )
    navigator = nav.MenuNavigator(ctx)
    navigator.on_enter_battle(flow_enabled=True)
    assert navigator._home_since_battle is False

    # Simulate an in-battle Modules overlay whose return bar was missed by OCR
    fake_modules = screens.Screen(
        "modules",
        {"active_preset": "Preset 1"},
        {"nav_home": screens.Target("nav_home", screens.REF_NAV_HOME, "HOME", ("home",))},
    )
    monkeypatch.setattr(navigator, "_identify_screen", lambda frame, allow_resume=False: fake_modules)

    cfg = {"run_flow": {"auto_battle": True, "auto_home": True, "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    acted = navigator.step(
        _blank(),
        now=100.0,
        cfg=cfg,
        profile_store=store_p,
        on_run_ended_fn=lambda f: None,
        on_battle_started_fn=lambda: None,
    )
    assert acted is False
    assert taps == []
    assert navigator.nav_state == "watching (battle overlay)"
    assert navigator.verified_modules_preset is None


# --- Step 2: stop silent ok=True on exhausted unverified claims -------------


def test_guild_chest_aborts_and_saves_frame_after_three_unverified_attempts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    frame = _blank()
    saved_kinds: list[str] = []
    monkeypatch.setattr(
        reference_frames,
        "save_reference_frame",
        lambda f, kind, keep=None: saved_kinds.append(kind) or (tmp_path / f"{kind}.png"),
    )

    state = {"returned": False}
    taps: list[str] = []
    logs: list[dict[str, Any]] = []
    battle_closed = _blank()
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    battle_closed[y + 2 : y + h - 2, x + 2 : x + w - 2] = 0
    # Draw white toggle icon so side_menu_state(battle_closed) == "closed"
    import cv2

    cv2.rectangle(battle_closed, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(battle_closed, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)

    hdr_w = detectors.scale_rect(battle_menu.REF_OVERLAY_HEADER, _SHAPE)[2]
    bar_w = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, _SHAPE)[2]

    def fake_lines(crops):
        if state["returned"]:
            return [[]]
        cw = crops[0].shape[1]
        if cw == hdr_w:
            return [[(100, 40, "GUILD")]]
        if cw == bar_w:
            return [[(2440, 300, "Tap To Return To Game")]]
        return [[(550, 120, "Total Contribution: 580"), (755, 680, "500")]]

    def fake_tap(pt, f, *, reason="", input_display=None):
        taps.append(reason)
        if reason.startswith("battle_menu:return_"):
            state["returned"] = True
        return {"ok": True}

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: ((battle_closed if state["returned"] else frame).copy(), None),
        check_foreground=lambda disp: (True, ""),
        tap=fake_tap,
        swipe=lambda *a, **k: {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "history.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    ctrl.active = True
    ctrl.task = "guild_rewards"
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 1.0
        if not ctrl.step(battle_closed if state["returned"] else frame, now):
            break

    assert ctrl.active is False
    assert ctrl.phase == "aborted"
    assert "Claim target did not clear after 3 attempts (guild_chest)" in (ctrl.error or "")
    assert ctrl.last_results["guild_rewards"]["ok"] is False
    assert taps.count("battle_menu:claim_guild_500") == 3
    assert saved_kinds == ["guild_chest"]
    assert any(e.get("event") == "battle_menu_aborted" for e in logs)


# --- Step 3a: Store Gift OCR cooldown tolerance -----------------------------


@pytest.mark.parametrize("cd", ["7h 19m", "1411 37m", "lh 24m", "lh 6m", "IOh 8m", "0h 45m"])
def test_store_gift_accepts_ocr_mangled_cooldowns_without_tapping(cd: str):
    lines = [(1444, 302, "x 20"), (1572, 271, "FREE"), (1714, 256, cd)]
    st, target = store.store_gift_tile(lines, _SHAPE)
    assert (st, target) == ("cooldown", None)


@pytest.mark.parametrize("bad", ["$4.99", "BUY 50 GEMS", "VISIT OUR WEBSITE", "100 GEMS", "1411"])
def test_store_gift_still_rejects_prices_and_foreign_text(bad: str):
    lines = [(1444, 302, "x 20"), (1572, 271, "FREE"), (1714, 256, bad)]
    st, target = store.store_gift_tile(lines, _SHAPE)
    assert (st, target) == ("foreign", None)


# --- Step 3b/2d: WinOCR lock_wait/read reporting & Flask non-contention -----


def test_warm_ocr_lock_wait_reports_stage_and_keeps_worker_alive(monkeypatch: pytest.MonkeyPatch):
    worker = ocr.WarmOCR()
    closed = []
    monkeypatch.setattr(worker, "close", lambda: closed.append(True))

    worker._lock.acquire()
    try:
        assert worker.is_busy() is True
        with pytest.raises(subprocess.TimeoutExpired) as ei:
            worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 0.05)
        assert "lock_wait" in str(ei.value.cmd)
        assert ei.value.timeout > 0
        assert closed == []
    finally:
        worker._lock.release()


def test_warm_ocr_post_write_read_timeout_closes_worker_to_prevent_desync(monkeypatch: pytest.MonkeyPatch):
    worker = ocr.WarmOCR()

    class _FakeStdin:
        def write(self, data: bytes) -> int:
            return len(data)

        def flush(self) -> None:
            pass

        def close(self) -> None:
            pass

    class _FakeProc:
        stdin = _FakeStdin()

        def poll(self):
            return None

        def terminate(self) -> None:
            pass

        def wait(self, timeout=None) -> int:
            return 0

    worker._proc = _FakeProc()  # type: ignore[assignment]
    worker._lines = queue.Queue()
    closed = []
    orig_close = worker.close
    monkeypatch.setattr(worker, "close", lambda: (closed.append(True), orig_close()))

    with pytest.raises(subprocess.TimeoutExpired) as ei:
        worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 0.05)
    assert "read" in str(ei.value.cmd)
    assert ei.value.timeout > 0
    assert closed == [True]


def test_routine_availability_skips_ocr_when_warm_worker_busy(monkeypatch: pytest.MonkeyPatch):
    class _DummyScheduler(RoutineSchedulerMixin):
        def __init__(self) -> None:
            self._lock = threading.RLock()
            self._frames = type("F", (), {"last_frame": _blank()})()
            self._avail_home = None
            self._avail_home_frame = None

        def _routine_decision(self, task: str, on_hud: bool, home_fn):
            return {"available": bool(home_fn()), "reason": None}

    sched = _DummyScheduler()
    ocr_called = []
    monkeypatch.setattr(ocr, "is_busy", lambda: True)
    monkeypatch.setattr(sched, "_home_read", lambda frame: ocr_called.append(True) or True)

    decisions = sched.routine_availability()
    assert ocr_called == []
    assert isinstance(decisions, dict)


# --- Step 3c: Tournament prize screen classification ------------------------


def _prize_board_ocr(*, extra_body: str = "", extra_foot: str = "", button: str = "cLAlM"):
    body = "Platinum League You finished rank 12 Your prize for reaching rank 12 in the tournament Gems 230 Stones 56 " + extra_body
    rank_list = "Platinum League RANK NAME WAVE 12 Player 450"
    foot = "CLAIM Tournament ID: FEEHFIEUCHVTSFDR " + extra_foot
    prizes = ("Your prize for reaching rank 12 in the tournament", "Prize Rank Gems Stones", "11 - 12 230 56")
    seq = iter(["TOURNAMENT", "Tap To Return To Game", body, rank_list, foot, *prizes, button])
    return lambda crops: [next(seq, "") for _ in crops]


def test_tournament_finished_prize_screen_holds_as_prize_not_offer():
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr())
    assert scr.name == "unknown"
    assert scr.targets == {}
    assert scr.facts.get("tournament_prize") is True
    assert not scr.facts.get("tournament_offer")


@pytest.mark.parametrize(
    "kwargs",
    [
        {"extra_body": "GET ANOTHER TICKET"},
        {"extra_body": "SPECIAL OFFER $4.99"},
        {"extra_foot": "50 Gems"},
        {"extra_foot": "BUY"},
    ],
)
def test_modal_offer_over_tournament_prize_screen_still_flags_tournament_offer(kwargs: dict[str, str]):
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr(**kwargs))
    assert scr.name == "unknown"
    assert scr.targets == {}
    assert scr.facts.get("tournament_offer") is True
    assert not scr.facts.get("tournament_prize")


def test_nav_logs_and_notifies_tournament_prize_hold_once_with_zero_taps():
    logs: list[dict[str, Any]] = []
    notifies: list[str] = []
    taps: list[Any] = []
    ctx = nav.VerifiedTapContext(
        grab_verified_frame=lambda: (_blank(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda *a, **k: taps.append(a) or {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        notify=lambda msg, title="": notifies.append(msg),
        stop_event=threading.Event(),
        rng=random.Random(0),
        now_local_fn=datetime.now,
    )
    navigator = nav.MenuNavigator(ctx)
    prize_scr = screens.Screen("unknown", {"tournament_prize": True}, {})
    navigator._note_screen(prize_scr, _blank(), now=10.0)
    navigator._note_screen(prize_scr, _blank(), now=15.0)

    prize_logs = [e for e in logs if e.get("event") == "tournament_prize_hold"]
    assert len(prize_logs) == 1
    assert not any(e.get("event") == "tournament_offer_hold" for e in logs)
    assert len(notifies) == 1 and "prize is ready to claim" in notifies[0]
    assert taps == []
