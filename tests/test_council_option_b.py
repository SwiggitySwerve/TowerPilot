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


# --- Step 1: in-battle Cards/Modules overlay bleed-through guard ------------


@pytest.mark.parametrize("bar_text", ["Tap To Return To Game", "RETURN", "TO GAME", "TAP TO"])
def test_screens_rejects_partial_return_bar_on_modules_overlay(bar_text: str):
    calls = iter(["MODULES", "INVENTORY MERGE SHATTER", bar_text])
    scr = screens.identify(_blank(), ocr_fn=lambda crops: [next(calls, "") for _ in crops])
    assert scr.name == "unknown"
    assert scr.facts.get("battle_overlay") is True
    assert scr.targets == {}


@pytest.mark.parametrize("enter_battle", [True, False], ids=["in-battle", "startup-unset"])
def test_nav_blocks_modules_and_cards_until_home_seen(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, enter_battle: bool
):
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
    if enter_battle:
        navigator.on_enter_battle(flow_enabled=True)
        assert navigator._home_since_battle is False
    else:
        assert navigator._home_since_battle is None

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
    assert navigator.current_screen == "unknown"
    assert navigator.nav_state == "watching (battle overlay)"
    assert navigator.verified_modules_preset is None

    # After seeing Home (verified), Harvesting OFF -> ON resets _home_since_battle; a cached pre-restart Home
    # preview frame cannot rearm loadout navigation when fresh ADB capture shows the Modules overlay instead.
    navigator._note_screen(screens.Screen("home", {}, {}), _blank(), now=105.0, verified=True)
    assert navigator._home_since_battle is True
    navigator.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True, clear_home=True)
    assert navigator._home_since_battle is None
    assert navigator.current_screen == "unknown"

    cached_home_frame = np.full(_SHAPE, 10, dtype=np.uint8)
    live_modules_frame = np.full(_SHAPE, 20, dtype=np.uint8)
    navigator._ctx.grab_verified_frame = lambda: (live_modules_frame, None)
    monkeypatch.setattr(
        navigator,
        "_identify_screen",
        lambda frame, allow_resume=False: screens.Screen("home", {}, {})
        if int(frame[0, 0, 0]) == 10
        else fake_modules,
    )
    acted_cached = navigator.step(
        cached_home_frame,
        now=120.0,
        cfg=cfg,
        profile_store=store_p,
        on_run_ended_fn=lambda f: None,
        on_battle_started_fn=lambda: None,
    )
    assert acted_cached is False
    assert navigator._home_since_battle is None
    assert taps == []
    acted_after_restart = navigator.step(
        live_modules_frame,
        now=130.0,
        cfg=cfg,
        profile_store=store_p,
        on_run_ended_fn=lambda f: None,
        on_battle_started_fn=lambda: None,
    )
    assert acted_after_restart is False
    assert taps == []
    assert navigator.current_screen == "unknown"

    # A fresh verified Battle read inside _execute_verified_tap clears earlier Home proof too,
    # so an in-battle Modules overlay on the next tick cannot dispatch nav:modules_home.
    navigator._note_screen(screens.Screen("home", {}, {}), _blank(), now=135.0, verified=True)
    assert navigator._home_since_battle is True
    battle_frame = np.full(_SHAPE, 30, dtype=np.uint8)
    navigator._ctx.grab_verified_frame = lambda: (battle_frame, None)
    monkeypatch.setattr(
        navigator,
        "_identify_screen",
        lambda frame, allow_resume=False, legacy_kind=None: screens.Screen("battle", {"menu_state": "closed"}, {})
        if int(frame[0, 0, 0]) == 30
        else fake_modules,
    )
    ok, _res, _scr = navigator._execute_verified_tap(
        expected_screen="home", target_name="nav_cards", reason="nav:home_cards"
    )
    assert ok is False
    assert navigator._home_since_battle is False
    navigator.cooldown_until = 0.0
    acted_after_battle_read = navigator.step(
        live_modules_frame,
        now=150.0,
        cfg=cfg,
        profile_store=store_p,
        on_run_ended_fn=lambda f: None,
        on_battle_started_fn=lambda: None,
    )
    assert acted_after_battle_read is False
    assert taps == []
    assert navigator.current_screen == "unknown"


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


def test_alternating_unverified_guild_chests_still_hit_three_strike_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    saved: list[str] = []
    monkeypatch.setattr(reference_frames, "save_reference_frame", lambda f, kind, keep=None: saved.append(kind) or tmp_path / "x.png")
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (_blank(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda *a, **k: {"ok": True},
        swipe=lambda *a, **k: {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "history.json"),
    )
    ctrl.active, ctrl.task, ctrl.phase = True, "guild_rewards", "work"
    for key in (250, 500, 250):
        ctrl._pending_claim = {"kind": "guild_chest", "key": key}
        aborted = ctrl._confirm_pending_claim(kind="guild_chest", still_present=True, frame=_blank())
    assert aborted is True
    assert ctrl._unverified_streak == 3
    assert saved == ["guild_chest"]
    assert ctrl.phase == "return_to_game"
    assert "3 attempts (guild_chest)" in (ctrl._abort_reason_after_return or "")

    # Verified claim resets streak and returns explicit False (bool contract)
    ctrl.phase = "work"
    ctrl._pending_claim = {"kind": "guild_chest", "key": 500}
    assert ctrl._confirm_pending_claim(kind="guild_chest", still_present=False, frame=_blank()) is False
    assert ctrl._unverified_streak == 0


def test_event_mission_aborts_on_unverified_tenth_claim_even_when_mission_rows_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    saved: list[str] = []
    taps: list[str] = []
    monkeypatch.setattr(reference_frames, "save_reference_frame", lambda f, kind, keep=None: saved.append(kind) or tmp_path / "x.png")
    from towerpilot.routines import event

    hdr_w = detectors.scale_rect(battle_menu.REF_OVERLAY_HEADER, _SHAPE)[2]

    def fake_lines(crops):
        if crops[0].shape[1] == hdr_w:
            return [[(100, 40, "EVENT")]]
        # OCR lost mission rows (on_missions=False, Missions tab visible) and medals unreadable after 10th claim
        return [[(280, 120, "MISSIONS")]]

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (_blank(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda pt, f, **k: taps.append(k.get("reason", "")) or {"ok": True},
        swipe=lambda *a, **k: {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "history.json"),
        lines_fn=fake_lines,
    )
    ctrl.active, ctrl.task, ctrl.phase = True, "event_missions", "work"
    ctrl.cursor = event.new_cursor()
    ctrl.cursor.substate = "scan"
    ctrl._claim_attempts = 10
    ctrl._pending_claim = {"kind": "event_mission", "medals_before": 100, "checks": 99}

    event.step_work(ctrl, _blank(), None, now=100.0)
    assert taps == []
    assert saved == ["event_mission"]
    assert ctrl.phase == "return_to_game"
    assert "event_mission" in (ctrl._abort_reason_after_return or "")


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
        with pytest.raises(subprocess.TimeoutExpired) as ei:
            worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 0.05)
        assert "lock_wait" in str(ei.value.cmd)
        assert ei.value.timeout > 0
        assert closed == []

        # Non-blocking acquisition fails immediately without waiting for budget
        t0 = time.monotonic()
        with ocr.nonblocking_lock():
            with pytest.raises(subprocess.TimeoutExpired) as ei_nb:
                worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 5.0)
        assert time.monotonic() - t0 < 0.5
        assert "lock_wait" in str(ei_nb.value.cmd)
        assert closed == []
    finally:
        worker._lock.release()


def test_warm_ocr_cold_startup_waits_for_ready_before_starting_read_budget(monkeypatch: pytest.MonkeyPatch):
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

    def fake_start():
        q: queue.Queue[str | None] = queue.Queue()
        worker._proc, worker._lines = _FakeProc(), q  # type: ignore[assignment]

        def delayed():
            time.sleep(0.18)  # longer than the 0.10s caller read budget
            q.put("TP_OCR_READY")
            q.put("TP_OCR_BEGIN\t1")
            q.put("TP_OCR_IMAGE\t0")
            q.put("TP_OCR_DONE\t1")

        threading.Thread(target=delayed, daemon=True).start()

    monkeypatch.setattr(worker, "_start", fake_start)
    lines = worker.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 0.10)
    assert lines == ["TP_OCR_IMAGE\t0"]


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


def test_routine_availability_nonblocking_lock_falls_back_under_contention():
    class _DummyScheduler(RoutineSchedulerMixin):
        def __init__(self) -> None:
            self._lock = threading.RLock()
            self._frames = type("F", (), {"last_frame": _blank()})()
            self._avail_home = None
            self._avail_home_frame = None

        def _routine_decision(self, task: str, on_hud: bool, home_fn):
            return {"available": bool(home_fn()), "reason": None}

        @staticmethod
        def _home_read(frame: np.ndarray) -> bool | None:
            try:
                ocr._WARM.recognize([{"index": 0, "path": "x.png"}], time.monotonic() + 5.0)
                return True
            except subprocess.TimeoutExpired:
                return None

    sched = _DummyScheduler()
    ocr._WARM._lock.acquire()
    try:
        t0 = time.monotonic()
        decisions = sched.routine_availability()
        assert time.monotonic() - t0 < 0.5
        assert isinstance(decisions, dict)
    finally:
        ocr._WARM._lock.release()


# --- Step 3c: Tournament prize screen classification ------------------------


def _prize_board_ocr(
    *,
    bar: str = "Tap To Return To Game",
    body_prize: str = "Gems 230 Stones 56",
    extra_body: str = "",
    extra_foot: str = "",
    extra_prize_col: str = "",
    button: str = "cLAlM",
    body: str | None = None,
    foot: str | None = None,
    col0: str = "Your prize for reaching rank 12 in the tournament",
    col2: str = "11 - 12 230 56",
    rank_list: str = "Platinum League RANK NAME WAVE 12 Player 450",
):
    body = body if body is not None else (
        f"Platinum League You finished rank 12 Your prize for reaching rank 12 in the tournament {body_prize} {extra_body}"
    )
    foot = (foot if foot is not None else "CLAIM Tournament ID: FEEHFIEUCHVTSFDR ") + extra_foot
    prizes = (col0, ("Prize Rank Gems Stones " + extra_prize_col).strip(), col2)
    seq = iter(["TOURNAMENT", bar, body, rank_list, foot, *prizes, button])
    return lambda crops: [next(seq, "") for _ in crops]


@pytest.mark.parametrize(
    "body_prize",
    [
        "Gems 230 Stones 56",
        "Prize Rank Gems Stones 11 - 12 230 56",
    ],
    ids=["column-order", "table-order"],
)
def test_tournament_finished_prize_screen_offers_only_its_claim(body_prize: str):
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr(body_prize=body_prize))
    assert scr.name == "tournament_prize"
    assert set(scr.targets) == {"claim"}
    claim = scr.targets["claim"]
    assert claim.rect == screens.REF_TOURNEY_PRIZE_CLAIM and claim.label == "cLAlM"
    assert claim.expects == ("tournament_board", "home")
    assert scr.facts == {"tournament_id": "FEEHFIEUCHVTSFDR"}


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": "Platinum League You finished rank 13 Your prize for reaching rank 12 in the tournament Gems 230 Stones 56"},
        {"col0": "Your prize for reaching rank 13 in the tournament"},
        {"col2": "9 - 10 230 56"},
        {"extra_foot": "Time left to join 2h"},
        {"button": "CLAIM REWARDS"},
        {"button": "cLAlM", "foot": "Tournament ID: FEEHFIEUCHVTSFDR"},
        {"bar": "Tap To Return"},
        {"extra_body": "€4.99"},
        {"extra_body": "BATTLE Time left to join 2h"},
        {"extra_body": "₹4.99"},
        {"extra_body": "USD 5"},
        {"extra_body": "5 USD"},
        {"extra_body": "AED 5"},
        {"extra_body": "SAR 5"},
        {"extra_body": "5 KWD"},
        {"extra_body": "ZWG 5"},
        {"extra_body": "4,99"},
        {"rank_list": "Platinum League RANK NAME WAVE 12 Player 450 €4.99"},
    ],
    ids=["rank-line", "banner-rank", "row-range", "foot-text", "button-text", "foot-no-claim", "partial-bar",
         "euro-price", "entry-controls", "rupee-price", "usd-code-before", "usd-code-after", "aed", "sar", "kwd-after", "zwg",
         "decimal-amount", "rank-list-price"],
)
def test_a_prize_screen_that_is_not_exactly_its_layout_has_no_claim(kwargs: dict[str, str]):
    """Rank line, banner and prize row must name one rank; the button reads exactly CLAIM, the foot only CLAIM and
    the Tournament ID, the bar exactly its label. Anything else: the prize screen with no target (nav holds)."""
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr(**kwargs))
    assert scr.name == "tournament_prize"
    assert scr.targets == {}


@pytest.mark.parametrize("player", ["Bob 450", "BOB42 450", "Try2Win 450", "Top 450"])
def test_three_letter_player_names_are_not_prices(player: str):
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr(rank_list=f"Platinum League RANK NAME WAVE 12 {player}"))
    assert scr.name == "tournament_prize" and set(scr.targets) == {"claim"}


@pytest.mark.parametrize(
    "change",
    [
        {"name": "battle"},
        {"rect": screens.REF_TOURNEY_BOARD_BATTLE},
        {"label": "CLAIM 50 Gems"},
        {"label": "BUY"},
        {"expects": ("battle",)},
        {"inset_px": 0},
    ],
)
def test_the_prize_claim_validator_takes_only_its_own_target(change: dict[str, Any]):
    good = screens.Target("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM", ("tournament_board", "home"))
    assert screens.validate_target("tournament_prize", good)
    assert not screens.validate_target("unknown", good)
    assert not screens.validate_target("tournament_board", good)
    bad = screens.Target(**{**good.__dict__, **change})
    assert not screens.validate_target("tournament_prize", bad)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"bar": "Tap To Return To Game 50 Gems"},
        {"body_prize": "50 Gems 230 Stones 56"},
        {"extra_body": "GET ANOTHER TICKET"},
        {"extra_body": "SPECIAL OFFER $4.99"},
        {"extra_body": "50 Gems"},
        {"extra_body": "Gems 50", "extra_prize_col": "Gems 50"},
        {"extra_foot": "50 Gems"},
        {"extra_foot": "BUY"},
    ],
)
def test_modal_offer_over_tournament_prize_screen_still_flags_tournament_offer(kwargs: dict[str, str]):
    scr = screens.identify(_blank(), ocr_fn=_prize_board_ocr(**kwargs))
    assert scr.name == "unknown"
    assert scr.targets == {}
    assert scr.facts.get("tournament_offer") is True


def test_tournament_stats_ok_may_open_the_prize_screen():
    """The run's TOURNAMENT STATS OK may land on the finished tournament's prize: a verified result, not a failure."""
    reads = iter(["TOURNAMENT STATS", "OK"])
    scr = screens._identify_tournament_stats(_blank(), lambda crops: [next(reads, "") for _ in crops])
    assert scr is not None and scr.targets["ok"].expects == ("home", "tournament_board", "tournament_prize")


def _prize_nav(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, screen: screens.Screen):
    logs: list[dict[str, Any]] = []
    notifies: list[str] = []
    taps: list[Any] = []
    monkeypatch.setattr("towerpilot.nav.reference_frames.save_reference_frame",
                        lambda frame, subdir, keep=20: tmp_path / f"{subdir}.png")
    ctx = nav.VerifiedTapContext(
        grab_verified_frame=lambda: (_blank(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda *a, **k: taps.append(a) or {"ok": True, "x": 1, "y": 1},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        notify=lambda msg, title="": notifies.append(msg),
        stop_event=threading.Event(),
        rng=random.Random(0),
        now_local_fn=datetime.now,
        delay_sec=(0.0, 0.0),
    )
    navigator = nav.MenuNavigator(ctx)
    monkeypatch.setattr(navigator, "_identify_screen", lambda frame, **_kw: screen)
    return navigator, logs, notifies, taps, profiles.ProfileStore(tmp_path / "profiles.json")


@pytest.mark.parametrize("why", ["no-claim-target", "end-stats-home-off"])
def test_nav_holds_and_notifies_an_unclaimable_prize_once_with_zero_taps(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, why: str):
    navigator, logs, notifies, taps, store_p = _prize_nav(tmp_path, monkeypatch, screens.Screen("tournament_prize", {}, {}))
    if why == "end-stats-home-off":
        claim = screens.Target("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM", ("tournament_board", "home"))
        monkeypatch.setattr(navigator, "_identify_screen", lambda frame, **_kw: screens.Screen("tournament_prize", {"tournament_id": "T1"}, {"claim": claim}))
    cfg = {"run_flow": {"auto_battle": True, "auto_home": why != "end-stats-home-off", "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    for now in (10.0, 15.0, 20.0):
        navigator.step(_blank(), now=now, cfg=cfg, profile_store=store_p, on_run_ended_fn=lambda f: None,
                       on_battle_started_fn=lambda **k: None)
    prize_logs = [e for e in logs if e.get("event") == "tournament_prize_hold"]
    assert len(prize_logs) == 1
    assert not any(e.get("event") == "tournament_offer_hold" for e in logs)
    assert len(notifies) == 1 and "prize is ready to claim" in notifies[0]
    assert taps == []
    assert navigator.current_screen == "tournament_prize"


def test_tournament_trophy_opening_a_prize_screen_ends_the_entry_with_no_ticket_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Nav's trophy tap opened a finished tournament's prize: no ticket is at stake, so no ticket hold. The entry
    ends, and the leaderboard nav's own tap opened is nav's to leave once the prize is claimed."""
    claim = screens.Target("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM", ("tournament_board", "home"))
    navigator, logs, notifies, taps, store_p = _prize_nav(
        tmp_path, monkeypatch, screens.Screen("tournament_prize", {"tournament_id": "T1"}, {"claim": claim}),
    )
    navigator._expected_next, navigator._expected_from, navigator._expected_target = ("tournament_board",), "home", "tournament"
    navigator._tourney_entry_profile = "tournament"
    cfg = {"run_flow": {"auto_battle": True, "auto_home": True, "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    acted = navigator.step(_blank(), now=100.0, cfg=cfg, profile_store=store_p, on_run_ended_fn=lambda f: None,
                           on_battle_started_fn=lambda **k: None)
    assert acted is False
    assert taps == [] and notifies == []
    assert navigator.tournament_ticket_pending is False and navigator.hold_reason is None
    assert navigator._tourney_entry_profile is None and navigator._expected_next is None
    assert navigator.step_failures == 0 and navigator._tourney_ok_tapped is True


def test_an_unconfirmed_prize_claim_send_is_verified_like_a_confirmed_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """The CLAIM went out over ADB but its transport failed: the result is still read on a fresh frame."""
    claim = screens.Target("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM", ("tournament_board", "home"))
    navigator, logs, _notifies, _taps, store_p = _prize_nav(
        tmp_path, monkeypatch, screens.Screen("tournament_prize", {"tournament_id": "T1"}, {"claim": claim}),
    )

    def refused(*_a, **_k):
        raise nav.TapRefused("adb timeout", sent=True)

    navigator._ctx.tap = refused
    cfg = {"run_flow": {"auto_battle": False, "auto_home": True, "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    navigator.step(_blank(), now=10.0, cfg=cfg, profile_store=store_p, on_run_ended_fn=lambda f: None,
                   on_battle_started_fn=lambda **k: None)
    assert navigator._tourney_prize_claimed_id == "T1"
    assert (navigator._expected_from, navigator._expected_target) == ("tournament_prize", "claim")
    assert navigator._expected_next == claim.expects
    # Another routine's read (a queued scan's Home) never settles it: only the fresh ADB read does
    navigator.verify_on(screens.Screen("home", {}, {}), cfg=cfg)
    assert navigator._expected_target == "claim"
    monkeypatch.setattr(navigator, "_identify_screen", lambda frame, **_kw: screens.Screen("home", {}, {}))
    navigator.cooldown_until = 0.0
    off = {"run_flow": {"auto_battle": False, "auto_home": False, "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    # Run Flow turned off meanwhile: the result is still read
    navigator.step(_blank(), now=100.0, cfg=off, profile_store=store_p, on_run_ended_fn=lambda f: None,
                   on_battle_started_fn=lambda **k: None)
    assert navigator._expected_next is None
    assert any(e.get("event") == "tournament_prize_claimed" for e in logs)
