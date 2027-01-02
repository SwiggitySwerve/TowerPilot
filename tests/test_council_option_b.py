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
from towerpilot.input import TapRefused
from towerpilot.routines import guild, store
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

    def fake_tap(pt, f, *, reason="", input_display=None, drift_px=None):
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
    ctrl.cursor = guild.new_cursor()  # what start() gives the run

    now = 100.0
    for _ in range(160):  # each claim retaps every _RETAP_SEC, then waits _REVEAL_WAIT_SEC from its last tap
        now += 1.0
        if not ctrl.step(battle_closed if state["returned"] else frame, now):
            break

    assert ctrl.active is False
    assert ctrl.phase == "aborted"
    assert "Claim target did not clear after 3 attempts (guild_chest)" in (ctrl.error or "")
    assert ctrl.last_results["guild_rewards"]["ok"] is False
    assert taps.count("battle_menu:claim_guild_500") == 3 * guild._MAX_CHEST_TAPS
    assert saved_kinds == ["guild_chest"]
    assert any(e.get("event") == "battle_menu_aborted" for e in logs)


_GUILD_BODY = [(550, 120, "Total Contribution: 580")]
_LIVE_TAPS = guild._MAX_CHEST_TAPS  # the live retap cap, read before any test patches it
_GUILD_500 = (755, 680, "500")


def _run_guild_chest_with_slow_reveal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    reveal_after: float,
    odd_reads: dict[float, list[tuple[int, int, str]]] | None = None,
    next_missed: frozenset[float] = frozenset(),
    reveal_text: tuple[tuple[int, int, str], ...] = ((1439, 289, "150M COINS"),),
    also: tuple[tuple[int, int, str], ...] = (),
    checkmark_after: float | None = None,
    lost_replies: int = 0,
    refused_claims: frozenset[int] = frozenset(),
    body_read_fails_at: frozenset[float] = frozenset(),
    capture_fails_at: frozenset[float] = frozenset(),
    dropped_taps: int = 0,
    max_chest_taps: int = 1,
) -> tuple[Any, list[tuple[float, str]], list[dict[str, Any]]]:
    """Step the Guild routine 1 s apart against the 500 chest, whose reveal opens `reveal_after` s after its first tap.

    `odd_reads` maps seconds since that tap to the Guild body OCR returns on that tick; on a `next_missed` tick the
    reveal's NEXT goes unread. `reveal_text` is what the reveal shows between SKIP and NEXT. `also` adds chest labels
    to every default Guild read; from `checkmark_after` s the 500 chest shows its checkmark. Once the return bar is
    tapped the battle HUD is back. Taps come back as (seconds since the first claim tap, reason).
    The claim taps numbered in `refused_claims` (from 0) are refused before ADB (None, never sent); the first
    `lost_replies` claim taps sent reach the game but lose their reply (TapRefused, sent). On a `body_read_fails_at` tick the
    worker's Guild body read (full frame, scale 1.5) times out; on a `capture_fails_at` tick the screencap fails.
    The game ignores the first `dropped_taps` claim taps sent (a busy battle drops taps); the reveal counts from the
    first one it takes. Log entries carry the absolute `clock` too.
    Each claim taps its chest once unless `max_chest_taps` is raised: these timelines pin the reveal machinery (lost
    replies, refusals, failing reads, checkmarks, crediting the right chest); the retap tests pass the live value.
    """
    monkeypatch.setattr(guild, "_MAX_CHEST_TAPS", max_chest_taps)
    monkeypatch.setattr(reference_frames, "save_reference_frame", lambda f, kind, keep=None: tmp_path / f"{kind}.png")
    state: dict[str, Any] = {
        "clock": 100.0,
        "tapped_at": None,
        "skipped": False,
        "returned": False,
        "claim_calls": 0,
        "lost": lost_replies,
        "dropped": dropped_taps,
    }
    taps: list[tuple[float, str]] = []
    logs: list[dict[str, Any]] = []
    hdr_w = detectors.scale_rect(battle_menu.REF_OVERLAY_HEADER, _SHAPE)[2]
    bar_w = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, _SHAPE)[2]

    def since_tap() -> float | None:
        return None if state["tapped_at"] is None else state["clock"] - state["tapped_at"]

    def fake_lines(crops):
        cw = crops[0].shape[1]
        elapsed = since_tap()
        if elapsed is not None and elapsed >= reveal_after and not state["skipped"]:
            body = [(358, 850, "SKIP"), *reveal_text]
            body += [] if elapsed in next_missed else [(1945, 451, "NEXT")]
            return [[]] if cw in (hdr_w, bar_w) else [body]
        if cw == hdr_w:
            return [[(100, 40, "GUILD")]]
        if cw == bar_w:
            return [[(2440, 300, "Tap To Return To Game")]]
        if elapsed in (odd_reads or {}):
            return [(odd_reads or {})[elapsed]]
        return [[*_GUILD_BODY, *also] if state["skipped"] else [*_GUILD_BODY, _GUILD_500, *also]]

    def fake_tap(pt, f, *, reason="", input_display=None, drift_px=None):
        claim = reason.startswith("battle_menu:claim_guild_")
        if claim and drift_px != 0:  # every chest press, first tap and retaps alike, starts and ends on one pixel
            raise AssertionError(f"chest tap not stationary: drift_px={drift_px!r}")
        if claim:
            state["claim_calls"] += 1
        if claim and state["claim_calls"] - 1 in refused_claims:
            taps.append((since_tap(), reason))
            return None  # refused before ADB: never reached the game
        if claim and state["dropped"]:
            state["dropped"] -= 1
            taps.append((since_tap(), reason))
            return {"ok": True}  # sent, but the game never took it
        if reason == "battle_menu:claim_guild_500" and state["tapped_at"] is None:
            state["tapped_at"] = state["clock"]
        taps.append((since_tap(), reason))
        if reason.startswith("battle_menu:skip_reward_"):
            state["skipped"] = True
        if reason.startswith("battle_menu:return_"):
            state["returned"] = True
        if claim and state["lost"]:
            state["lost"] -= 1
            raise TapRefused("ADB tap failed: reply timed out", sent=True)  # reached the game, reply lost
        return {"ok": True}

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["returned"] else "obscured")
    x, y, w, h = guild.detect_guild_claimables(_blank(), [*_GUILD_BODY, _GUILD_500])["chest_claims"][0][1]

    def grab():
        frame = _blank()
        elapsed = since_tap()
        if elapsed in capture_fails_at:
            raise OSError("screencap timed out")
        if checkmark_after is not None and elapsed is not None and elapsed >= checkmark_after:
            frame[y : y + h, x : x + w] = (0, 255, 0)  # the 500 chest's claimed checkmark
        return frame, None

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=grab,
        check_foreground=lambda disp: (True, ""),
        tap=fake_tap,
        swipe=lambda *a, **k: {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, "at": since_tap(), "clock": state["clock"], **kw}),
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "history.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    ctrl.active, ctrl.task, ctrl.phase = True, "guild_rewards", "work"
    ctrl.cursor = guild.new_cursor()  # what start() gives the run
    read_lines = ctrl._read_lines

    def flaky_read_lines(img, *, scale=1.0):
        if scale == 1.5 and img.shape[1] == _SHAPE[1] and since_tap() in body_read_fails_at:
            raise subprocess.TimeoutExpired("winocr-warm (lock_wait)", 2.5)
        return read_lines(img, scale=scale)

    ctrl._read_lines = flaky_read_lines
    for _ in range(80):
        state["clock"] += 1.0
        if not ctrl.step(_blank(), state["clock"]):
            break
    return ctrl, taps, logs


def test_guild_chest_claim_waits_for_a_slow_reveal_instead_of_retapping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Live 2026-12-01 (250) and 2026-12-02 (500): the Guild screen kept showing the chest unclaimed for ~6 s after the
    # claim tap before the reward reveal opened. Re-checked after one step, every chest took 5 to 14 taps, and with the
    # 3-strike cap the routine would abort before the reveal ever arrived.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, odd_reads={3.0: [_GUILD_500]}  # one tick missing the total
    )
    reasons = [r for _t, r in taps]
    assert reasons.count("battle_menu:claim_guild_500") == 1
    assert reasons.count("battle_menu:skip_reward_guild_rewards") == 1
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert any(e.get("event") == "guild_reward_claimed" and e.get("threshold") == 500 for e in logs)
    assert ctrl._claims_done == 1
    assert any(e.get("event") == "guild_rewards_read" and e.get("total_contribution") == 580 for e in logs)


def test_a_dropped_guild_chest_tap_is_retapped_within_seconds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Live 2026-12-07: on a busy battle the game ignored chest taps; with one tap per 15 s wait the 100 chest opened
    # on its third tap after ~35 s, and two auto runs gave up after three taps. A chest that still reads claimable is
    # retapped every 2 s, so two dropped taps cost seconds, and the one reveal counts the claim once.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=6.0, dropped_taps=2, max_chest_taps=_LIVE_TAPS)
    claim_taps = [r for _t, r in taps if r == "battle_menu:claim_guild_500"]
    assert 3 <= len(claim_taps) <= 5
    first_tap_clock = 101.0  # the routine's first step
    claimed = [e for e in logs if e.get("event") == "guild_reward_claimed"]
    assert len(claimed) == 1 and claimed[0]["clock"] - first_tap_clock <= 12.0
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_guild_chest_retaps_never_tap_another_chest_before_its_reveal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Retaps go to the pending claim's own chest only: the 250 waits until the 500's reveal has come and gone
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, dropped_taps=2, also=(_GUILD_250,), max_chest_taps=_LIVE_TAPS
    )
    reasons = [r for _t, r in taps]
    assert reasons.index("battle_menu:claim_guild_250") > reasons.index("battle_menu:skip_reward_guild_rewards")
    assert [e["threshold"] for e in logs if e.get("event") == "guild_reward_claimed"][:1] == [500]


def test_a_guild_chest_whose_reveal_was_seen_is_not_retapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The reveal ends the claim: a chest still drawn claimable after it is never tapped again
    stale = {float(t): [*_GUILD_BODY, _GUILD_500] for t in range(2, 9)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=1.0, odd_reads=stale, max_chest_taps=_LIVE_TAPS
    )
    assert [t for t, r in taps if r == "battle_menu:claim_guild_500"] == [0.0]
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [1.0]
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_guild_chest_retaps_stop_at_the_cap_then_wait_out_the_reveal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Five taps 2 s apart, then the full reveal wait from the last one; with no reveal the claim settles unverified and
    # the next claim on the same chest starts its own taps
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=99.0, max_chest_taps=_LIVE_TAPS)
    claim_times = [t for t, r in taps if r == "battle_menu:claim_guild_500"]
    assert claim_times[:6] == [0.0, 2.0, 4.0, 6.0, 8.0, 24.0]
    assert [e["at"] for e in logs if e.get("event") == "battle_menu_claim_unverified"][:1] == [24.0]



def test_guild_chest_retaps_refused_before_adb_still_settle_the_claim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Review of #130: a retap refused before ADB moved neither the retap time nor the reveal wait and skipped the wait
    # check, so a refusal that lasted retapped every tick and the claim never settled
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=99.0, refused_claims=frozenset(range(1, 200)), max_chest_taps=_LIVE_TAPS
    )
    before_settle = [t for t, r in taps if r == "battle_menu:claim_guild_500" and t is not None and t < 16.0]
    assert before_settle == [0.0, 2.0, 4.0, 6.0, 8.0, 10.0, 12.0, 14.0]  # the first tap, then one attempt per 2 s
    assert [e["at"] for e in logs if e.get("event") == "battle_menu_claim_unverified"][:1] == [16.0]


def test_a_guild_retap_that_aborts_still_waits_for_the_earlier_taps_reveal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Review of #130: a retap refused into a return (a Home-entry re-read failing) dropped the pending claim, so the
    # return bar was tapped while the first tap's reveal was still on its way and the reveal opened over the run
    tap_chest = guild._tap_chest
    calls = {"n": 0}

    def refused_retap(rt, fresh, disp, thr, rect):
        calls["n"] += 1
        if calls["n"] == 2:
            rt._abort_via_return("refused Home tap (battle_menu:claim_guild_500): target unreadable")
            return False
        return tap_chest(rt, fresh, disp, thr, rect)

    monkeypatch.setattr(guild, "_tap_chest", refused_retap)
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=6.0, max_chest_taps=_LIVE_TAPS)
    reasons = [r for _t, r in taps]
    assert reasons == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [6.0]


@pytest.mark.parametrize(
    "odd_read",
    [
        pytest.param(_GUILD_BODY, id="chest-label-dropped"),
        pytest.param([(550, 120, "Total Contribution: 58"), _GUILD_500], id="total-misread-58"),
        pytest.param([(550, 120, "Total Contribution: ,050"), _GUILD_500], id="total-misread-comma-050"),
    ],
)
def test_one_partial_guild_read_does_not_confirm_the_claim_before_its_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, odd_read: list[tuple[int, int, str]]
):
    # Review of #113: a tick where the tapped chest's label or the total misread made the chest look gone, so the
    # claim counted and the routine tapped return before the reveal opened
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=6.0, odd_reads={3.0: odd_read})
    assert [r for _t, r in taps] == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    claimed = [e for e in logs if e.get("event") == "guild_reward_claimed"]
    assert [e["at"] for e in claimed] == [6.0]  # counted at the reveal, not at the bad read
    assert ctrl._claims_done == 1
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)


def test_guild_chest_still_claimable_after_its_reveal_is_not_retapped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The first Guild read after the reveal can still show the chest unclaimed: the reveal is the proof, so the claim
    # counts at the reveal and the stale chest is never retapped
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, odd_reads={7.0: [*_GUILD_BODY, _GUILD_500]}
    )
    assert [r for _t, r in taps].count("battle_menu:claim_guild_500") == 1
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [6.0]
    assert ctrl._claims_done == 1


def test_guild_chest_reveal_just_inside_the_wait_is_claimed_with_no_retap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=14.0)
    assert [r for _t, r in taps].count("battle_menu:claim_guild_500") == 1
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert ctrl._claims_done == 1


def test_guild_chest_wait_expiry_never_retaps_on_the_same_tick(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # The wait runs 15 s from the tap; the tick it runs out on keeps the claim pending for one more look, which
    # records it unverified and retaps the still-claimable chest. The late reveal then counts the retap's claim.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=17.0)
    assert [t for t, r in taps if r == "battle_menu:claim_guild_500"] == [0.0, 16.0]
    assert [e["at"] for e in logs if e.get("event") == "battle_menu_claim_unverified"] == [16.0]
    assert [r for _t, r in taps].count("battle_menu:skip_reward_guild_rewards") == 1
    assert ctrl._claims_done == 1


@pytest.mark.parametrize(
    ("reveal_after", "odd_reads"),
    [
        pytest.param(16.0, None, id="reveal-on-the-tick-after-the-wait"),
        pytest.param(14.0, {15.0: [*_GUILD_BODY, _GUILD_500]}, id="stale-read-after-a-reveal-at-the-wait-end"),
    ],
)
def test_guild_chest_reveal_at_the_wait_end_is_counted_without_a_retap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reveal_after: float, odd_reads
):
    # Review of #113: the wait's expiry dropped the pending claim, so a reveal on the next tick hit the worker as a
    # wrong screen (abort, reveal left open), and a reveal then one stale read finished with 0 claimed
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=reveal_after, odd_reads=odd_reads
    )
    assert [r for _t, r in taps] == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert ctrl._claims_done == 1 and ctrl.error is None


_STALE_500 = [*_GUILD_BODY, _GUILD_500]  # the chest still drawn claimable, no checkmark yet


@pytest.mark.parametrize(
    ("reveal_after", "odd_reads"),
    [
        # R1: the reveal near the wait's end, then the chest kept reading claimable past it
        pytest.param(13.0, {14.0: _STALE_500, 15.0: _STALE_500, 16.0: _STALE_500}, id="reveal-13-stale-to-16"),
        # R2: the reveal on the tick after the extra look, then one stale read
        pytest.param(16.0, {17.0: _STALE_500}, id="reveal-16-stale-at-17"),
        # R2: an early reveal, then the chest kept reading claimable until past the wait
        pytest.param(6.0, {float(t): _STALE_500 for t in range(7, 17)}, id="reveal-6-stale-to-16"),
    ],
)
def test_guild_chest_whose_reveal_was_seen_is_never_tapped_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reveal_after: float, odd_reads
):
    # Re-check of #113: the reveal for the pending claim was seen and SKIPped, but the chest still read claimable when
    # the wait ran out, so the claim settled unverified and the chest its first tap had opened was tapped again
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=reveal_after, odd_reads=odd_reads
    )
    assert [r for _t, r in taps] == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [reveal_after]
    assert ctrl._claims_done == 1 and ctrl.error is None


@pytest.mark.parametrize(
    "bad_read",
    [
        pytest.param(_GUILD_BODY, id="chest-label-dropped"),
        pytest.param([(550, 120, "Total Contribution: 58"), _GUILD_500], id="total-misread-58"),
    ],
)
def test_one_bad_guild_read_after_the_wait_does_not_end_the_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, bad_read
):
    # R3: on the tick after the extra look one read lost the chest, the claim settled unverified and the routine
    # headed back, so the reveal opening next tick met the return phase: abort, reveal left open over the overlay
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=17.0, odd_reads={16.0: bad_read}
    )
    assert [r for _t, r in taps] == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    assert not any(e.get("event") == "battle_menu_claim_unverified" for e in logs)
    assert ctrl._claims_done == 1 and ctrl.error is None and ctrl.left_overlay is None


def test_guild_reveal_opening_after_the_claim_settled_is_skipped_before_returning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # The chest stayed unreadable for _MAX_FAILURES ticks past the wait, so the claim settled unverified and the routine
    # began its return; the reveal then opened. It is SKIPped by the same checks, never left open over the overlay.
    unread = {float(t): _GUILD_BODY for t in range(16, 20)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=20.0, odd_reads=unread)
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (20.0, "battle_menu:skip_reward_guild_rewards"),
        (23.0, "battle_menu:return_guild_rewards"),  # 21 back on the Guild screen, 22 nothing more to claim
    ]
    assert [e["at"] for e in logs if e.get("event") == "battle_menu_claim_unverified"] == [19.0]
    # Sol round 1 S3: the settled claim's own reveal still counts it, once
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(20.0, 500)]
    assert ctrl._claims_done == 1 and ctrl.error is None and ctrl.left_overlay is None


def test_late_guild_reveal_with_next_unread_once_is_still_skipped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Sol round 1 S1: on the return tick the reveal's NEXT went unread, so the frame went down the return-bar path,
    # whose missing bar aborted the routine with the reveal left open. The post-claim step waits and SKIPs it instead.
    unread = {float(t): _GUILD_BODY for t in range(16, 20)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=20.0, odd_reads=unread, next_missed=frozenset({20.0})
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (21.0, "battle_menu:skip_reward_guild_rewards"),
        (24.0, "battle_menu:return_guild_rewards"),
    ]
    assert ctrl._claims_done == 1 and ctrl.error is None and ctrl.left_overlay is None


def test_no_other_guild_chest_is_tapped_while_a_settled_claim_may_still_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Sol round 1 S2: the 500 chest went unread until its claim settled, the 250 chest read claimable on that tick and
    # was tapped, and the 500's late reveal was then counted as the 250's, which was never tapped again
    unread_500 = {float(t): [*_GUILD_BODY, (755, 360, "250")] for t in range(16, 20)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=20.0, odd_reads=unread_500)
    assert [r for _t, r in taps] == [
        "battle_menu:claim_guild_500",
        "battle_menu:skip_reward_guild_rewards",
        "battle_menu:return_guild_rewards",
    ]
    assert [e["threshold"] for e in logs if e.get("event") == "guild_reward_claimed"] == [500]
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_guild_reveal_after_the_unverified_cap_counts_and_ends_the_run_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Sol round 2 S3: three unverified attempts hit the cap and the routine headed back to abort; the chest's reveal then
    # opened. It is SKIPped and counted, the abort its attempts set is dropped, and no further claim tap is made.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=49.0)
    assert [t for t, r in taps if r == "battle_menu:claim_guild_500"] == [0.0, 16.0, 32.0]
    assert [(t, r) for t, r in taps if r != "battle_menu:claim_guild_500"] == [
        (49.0, "battle_menu:skip_reward_guild_rewards"),
        (50.0, "battle_menu:return_guild_rewards"),
    ]
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [49.0]
    assert ctrl.error is None
    assert ctrl.last_results["guild_rewards"]["ok"] is True and ctrl.last_results["guild_rewards"]["claimed"] == 1


def test_late_guild_reveal_with_spend_text_counts_nothing_and_aborts(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Sol round 2 S5: a SKIP / NEXT screen also showing BUY was counted as the settled claim's reveal before the
    # denylist refused it. Spend text proves nothing: no count and no tap, the routine aborts.
    unread = {float(t): _GUILD_BODY for t in range(16, 20)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=20.0, odd_reads=unread, reveal_text=((1439, 289, "BUY"),)
    )
    assert [r for _t, r in taps] == ["battle_menu:claim_guild_500"]
    assert not any(e.get("event") == "guild_reward_claimed" for e in logs)
    assert ctrl._claims_done == 0 and ctrl.error is not None


_GUILD_250 = (755, 360, "250")


def test_a_checkmark_before_the_reveal_keeps_the_reveal_owed_to_its_chest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Sol round 3 S8: the 500 checkmark showed a tick before its reveal, the routine tapped the 250, and the 500's reveal
    # was counted as the 250's. The 500 still owes its reveal: no other chest is tapped until it has come and gone.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, checkmark_after=5.0, also=(_GUILD_250,)
    )
    reasons = [r for _t, r in taps]
    assert reasons[:2] == ["battle_menu:claim_guild_500", "battle_menu:skip_reward_guild_rewards"]
    assert reasons.index("battle_menu:claim_guild_250") > reasons.index("battle_menu:skip_reward_guild_rewards")
    assert [e["threshold"] for e in logs if e.get("event") == "guild_reward_claimed"][:1] == [500]
    assert reasons.count("battle_menu:claim_guild_500") == 1


def test_a_checkmark_does_not_end_the_wait_for_a_later_reveal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Sol round 4 S10: the 500 checkmark at 5 s counted the claim and sent the routine to the return bar at 6 s, before
    # its reveal at 7 s, with the 250 still claimable. The wait runs its full time for the reveal.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=7.0, checkmark_after=5.0, also=(_GUILD_250,)
    )
    assert [(t, r) for t, r in taps][:3] == [
        (0.0, "battle_menu:claim_guild_500"),
        (7.0, "battle_menu:skip_reward_guild_rewards"),
        (8.0, "battle_menu:claim_guild_250"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"][:1] == [(7.0, 500)]


def test_a_checkmark_with_no_reveal_counts_once_the_wait_is_out(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=99.0, checkmark_after=5.0)
    assert [(t, r) for t, r in taps] == [(0.0, "battle_menu:claim_guild_500"), (17.0, "battle_menu:return_guild_rewards")]
    assert [e["at"] for e in logs if e.get("event") == "guild_reward_claimed"] == [16.0]
    assert ctrl.error is None and ctrl.last_results["guild_rewards"]["claimed"] == 1


def test_a_reveal_after_a_checkmark_counted_its_chest_is_not_credited_to_another(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Sol round 5 S13: the 500 checkmark counted it once the wait was out and the 250 was tapped at once, so the 500's
    # reveal at 17 s was credited to the 250. The checkmarked chest keeps its reveal: no other chest before it comes.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=17.0, checkmark_after=5.0, also=(_GUILD_250,)
    )
    reasons = [r for _t, r in taps]
    assert reasons[:2] == ["battle_menu:claim_guild_500", "battle_menu:skip_reward_guild_rewards"]
    assert [t for t, r in taps if r == "battle_menu:skip_reward_guild_rewards"] == [17.0]
    claimed = [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"]
    assert claimed == [(16.0, 500)]  # counted by its checkmark, never again by its reveal nor as the 250's


def test_another_chest_is_claimed_once_a_late_reveal_has_cleared(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    # Sol round 3 S4: the 500's reveal opened after its claim settled and the routine had begun its return; once SKIP
    # brought the Guild screen back, the 250 that still read claimable was left for a later check that may not come
    unread = {float(t): [*_GUILD_BODY, _GUILD_250] for t in range(16, 20)}
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=20.0, odd_reads=unread, also=(_GUILD_250,)
    )
    assert [(t, r) for t, r in taps][:3] == [
        (0.0, "battle_menu:claim_guild_500"),
        (20.0, "battle_menu:skip_reward_guild_rewards"),
        (22.0, "battle_menu:claim_guild_250"),
    ]
    assert [e["threshold"] for e in logs if e.get("event") == "guild_reward_claimed"] == [500]


def test_a_guild_claim_tap_whose_reply_was_lost_still_waits_for_its_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Re-check of #113 (F1): the claim tap reached the game but its ADB reply was lost (TapRefused, sent). The routine
    # saw no result, recorded no pending claim and retapped the chest 1 s later with no wait for the reveal.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=6.0, lost_replies=1)
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (8.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(6.0, 500)]
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_no_other_guild_chest_is_tapped_while_a_lost_reply_claim_may_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # F1 with two chests: after the lost reply the 500's label dropped from one read, so the 250 was tapped while the
    # 500's reveal was owed, and that reveal was then credited to the 250
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, lost_replies=1, also=(_GUILD_250,), odd_reads={1.0: [*_GUILD_BODY, _GUILD_250]}
    )
    assert [(t, r) for t, r in taps][:3] == [
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (7.0, "battle_menu:claim_guild_250"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"][:1] == [(6.0, 500)]


def test_a_guild_claim_tap_refused_before_adb_is_retried_without_a_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # A refusal that never reached the game (None from the dispatcher) owes no reveal: the next tick taps again
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(tmp_path, monkeypatch, reveal_after=6.0, refused_claims=frozenset({0}))
    assert [(t, r) for t, r in taps] == [
        (None, "battle_menu:claim_guild_500"),
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (8.0, "battle_menu:return_guild_rewards"),
    ]
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_one_guild_read_timeout_while_a_claim_waits_does_not_lose_its_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Re-check of #113 (F2): the post-claim step read the Guild screen back and cleared _waiting_dismiss, then the
    # worker's body read timed out before setting it again. The reveal on the next tick reached the worker as a wrong
    # screen: the pending claim was dropped, the routine aborted and the real claim was never counted.
    notices: list[str] = []
    monkeypatch.setattr(battle_menu.BattleMenuRoutine, "_save_side_menu_reference", lambda self, f: notices.append("ref"))
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, body_read_fails_at=frozenset({5.0})
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (8.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(6.0, 500)]
    assert any(e.get("event") == "battle_menu_step_error" and e["at"] == 5.0 for e in logs)
    assert ctrl._claims_done == 1 and ctrl.error is None and notices == []


def test_one_guild_read_timeout_while_a_settled_claim_still_owes_its_reveal_does_not_lose_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # F2 for a settled claim: the wait ran out with the chest still claimable, its retap was refused before ADB, and
    # the next tick's body read timed out. The reveal opening after that is the first tap's: SKIPped and counted.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=18.0, refused_claims=frozenset({1}), body_read_fails_at=frozenset({17.0})
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (16.0, "battle_menu:claim_guild_500"),  # refused before ADB
        (18.0, "battle_menu:skip_reward_guild_rewards"),
        (22.0, "battle_menu:return_guild_rewards"),  # its credit resumes work once: one more Guild read, no tap
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(18.0, 500)]
    assert ctrl._claims_done == 1 and ctrl.error is None


def test_guild_body_reads_that_keep_timing_out_while_a_claim_waits_still_abort(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Sol round 1 S1: the Guild screen reading back must not reset the failure count before a worker read that keeps
    # failing, or the routine owns every tick forever instead of aborting after _MAX_FAILURES
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=99.0, body_read_fails_at=frozenset(float(t) for t in range(1, 80))
    )
    # The reveal still owed, the cap leaves through the return phase: it waits out the reveal's 15 s, then three more looks
    # for a prompt (its full reads still fail), then the bar
    assert [(t, r) for t, r in taps] == [(0.0, "battle_menu:claim_guild_500"), (18.0, "battle_menu:return_guild_rewards")]
    assert [e["at"] for e in logs if e.get("event") == "battle_menu_step_error"] == [1.0, 2.0, 3.0, 4.0]
    assert ctrl.active is False and (ctrl.error or "").startswith("step kept failing")
    assert ctrl._claims_done == 0


def test_guild_reads_that_keep_failing_while_its_reveal_is_owed_still_skip_and_count_the_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Independent check of #115 (P1): four body reads in a row timed out while the 500's reveal was owed, so the
    # failure cap hard-aborted. The pending claim was dropped, the Guild overlay was left for the popup escape (which
    # has no SKIP path) and the reveal opening at 6 s sat over it with the battle behind; the claim was never counted.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, body_read_fails_at=frozenset({1.0, 2.0, 3.0, 4.0})
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (7.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(6.0, 500)]
    assert ctrl.active is False and ctrl._claims_done == 1
    assert (ctrl.error or "").startswith("step kept failing")  # the reads did keep failing: still reported


def test_screencaps_that_keep_failing_while_a_guild_reveal_is_owed_still_skip_and_count_the_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # P1 through the capture cap: four screencaps in a row failed while the 500's reveal was owed, and the same hard
    # abort dropped the claim and left the overlay for an escape that cannot SKIP the reveal opening behind it
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path, monkeypatch, reveal_after=6.0, capture_fails_at=frozenset({1.0, 2.0, 3.0, 4.0})
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (6.0, "battle_menu:skip_reward_guild_rewards"),
        (7.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(6.0, 500)]
    assert ctrl.active is False and (ctrl.error or "").startswith("capture failed")


def test_intermittent_screencap_failures_while_holding_for_an_owed_reveal_do_not_end_the_hold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # Sol round 2 S1: in the return phase's hold, screencaps failing every other tick kept adding up across the
    # readable frames between them, so the cap hard-aborted at 11 s before the reveal opened at 12 s
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path,
        monkeypatch,
        reveal_after=12.0,
        body_read_fails_at=frozenset({1.0, 2.0, 3.0, 4.0}),
        capture_fails_at=frozenset({5.0, 7.0, 9.0, 11.0}),
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (12.0, "battle_menu:skip_reward_guild_rewards"),
        (13.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(12.0, 500)]
    assert ctrl.active is False and (ctrl.error or "").startswith("step kept failing")


def test_guild_reads_that_keep_failing_after_a_settled_claim_still_skip_its_late_reveal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # P1 for a settled claim: the wait ran out with the chest still claimable, its retap was refused before ADB, and
    # the next four body reads timed out. The reveal opening after that is the first tap's: SKIPped and counted.
    ctrl, taps, logs = _run_guild_chest_with_slow_reveal(
        tmp_path,
        monkeypatch,
        reveal_after=21.0,
        refused_claims=frozenset({1}),
        body_read_fails_at=frozenset({17.0, 18.0, 19.0, 20.0}),
    )
    assert [(t, r) for t, r in taps] == [
        (0.0, "battle_menu:claim_guild_500"),
        (16.0, "battle_menu:claim_guild_500"),  # refused before ADB
        (21.0, "battle_menu:skip_reward_guild_rewards"),
        (22.0, "battle_menu:return_guild_rewards"),
    ]
    assert [(e["at"], e["threshold"]) for e in logs if e.get("event") == "guild_reward_claimed"] == [(21.0, 500)]
    assert ctrl.active is False and ctrl._claims_done == 1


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
    ctrl.cursor = guild.new_cursor()  # what start() gives the run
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
    # the header, the entry screens' four anchor crops (none of them here), then the leaderboard's crops
    seq = iter(["TOURNAMENT", "", "", "", "", bar, body, rank_list, foot, *prizes, button])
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
    navigator._tourney_entry_profile = "tournament"
    navigator._tourney_step = "trophy"
    navigator._tourney_tap_at = time.monotonic()  # nav's trophy tap just went out, expecting the trophy's results
    home = screens._build_home_screen(
        _SHAPE, btn_label="BATTLE", btn_rect=(290, 1980, 500, 150), tier=1, highest_wave=None,
        tournament_open=True, tournament_timer="OPEN", trophy_rect=screens.REF_HOME_DEFAULT_TROPHY,
    )
    navigator._expected_next = home.targets["tournament"].expects  # what the real trophy tap expects
    navigator._expected_from, navigator._expected_target = "home", "tournament"
    navigator.step_failures = 2  # two earlier unrelated misses: a false verify failure here would hard-hold
    cfg = {"run_flow": {"auto_battle": True, "auto_home": True, "auto_retry": False, "auto_resume": False}, "run_rules": {}}
    acted = navigator.step(_blank(), now=100.0, cfg=cfg, profile_store=store_p, on_run_ended_fn=lambda f: None,
                           on_battle_started_fn=lambda **k: None)
    assert acted is False
    assert taps == [] and notifies == []
    assert navigator.tournament_ticket_pending is False and navigator.hold_reason is None
    assert not any(e.get("event") == "nav_verify_failed" for e in logs)
    assert navigator._tourney_entry_profile is None and navigator._tourney_step is None
    assert navigator._expected_next is None
    assert navigator.step_failures == 0 and navigator._tourney_ok_tapped is True
    # The next read claims the prize: its one CLAIM, no ticket tap
    navigator.step(_blank(), now=200.0, cfg=cfg, profile_store=store_p, on_run_ended_fn=lambda f: None,
                   on_battle_started_fn=lambda **k: None)
    assert len(taps) == 1 and navigator._tourney_prize_claimed_id == "T1"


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
