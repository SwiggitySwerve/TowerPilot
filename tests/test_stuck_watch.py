"""The stuck watch: one notice for a state with no progress, an owner stuck in one phase ended through its own cancel
(soft, then hard), never a tap; and a Claim all batch that cannot start its head gives up instead of retrying forever."""
from __future__ import annotations

import copy
from types import SimpleNamespace

import numpy as np
import pytest

from tests.support.fakes import battle_frame
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.runtime import routine_scheduler, stuck_watch

_STUCK = stuck_watch.SCREEN_STUCK_SEC


class Frames:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.active_backend = "adb"
        self.last_error = None
        self.last_frame_size = (1080, 2560)
        self.input_display = None
        self.last_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)

    def latest_or_grab(self, max_age_sec: float = 1.2):
        if self.error is not None:
            raise self.error
        return self.last_frame.copy(), "adb"

    def close(self) -> None:
        pass


class Owner(SimpleNamespace):
    """A screen owner stand-in that records its cancels."""

    work_progress = ()

    def cancel(self, hard: bool = False, *, stall_reason: str | None = None):
        self.cancels.append("hard" if hard else "soft")
        return {}


@pytest.fixture
def col(tmp_path):
    c = GemCollector(Frames(), copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "events.jsonl")
    c.events, c.notices = [], []
    c.log = lambda msg, *, event="info", **data: c.events.append((event, data))
    c.set_notifier(lambda msg, title="": c.notices.append(msg))
    c.menu_state = "obscured"
    c._nav.current_screen = "home"
    return c


def _events(c, name):
    return [d for e, d in c.events if e == name]


def test_an_unchanged_off_battle_state_is_reported_once_and_cleared_when_it_moves(col):
    col._nav.hold_reason = "ticket_dialog"
    col._track_stuck(0.0)
    col._track_stuck(_STUCK - 1)
    assert col.stuck_reason is None and col.notices == []

    col._track_stuck(_STUCK)
    col._track_stuck(_STUCK + 100)
    assert len(col.notices) == 1
    assert "last screen nav identified home" in col.stuck_reason and "hold ticket_dialog" in col.stuck_reason
    assert _events(col, "stuck_detected")[0]["action"] == "none"

    col._nav.current_screen = "game_stats"
    col._track_stuck(_STUCK + 101)
    assert col.stuck_reason is None
    assert len(_events(col, "stuck_cleared")) == 1


def test_a_live_battle_hud_is_never_stuck(col):
    col.menu_state = "closed"
    for t in (0.0, _STUCK, 3 * _STUCK):
        col._track_stuck(t)
    assert col.notices == [] and col.stuck_reason is None


@pytest.mark.parametrize(
    ("detail", "expect"),
    [
        ({"foreground_blocker": "com.android.chrome"}, "game not in front (com.android.chrome)"),
        ({"_last_capture_error": "adb socket closed"}, "capture failing (adb socket closed)"),
        ({"_claim_queue": ["daily_quests"]}, "Claim all waiting on daily_quests"),
    ],
)
def test_the_notice_names_what_holds_the_state(col, detail, expect):
    for attr, value in detail.items():
        setattr(col, attr, value)
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert expect in col.stuck_reason


def test_a_routine_stuck_in_one_phase_is_cancelled_soft_then_hard(col):
    routine = Owner(active=True, task="history", phase="work", cancels=[], left_overlay=None)
    col._battle_menu = routine
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC)
    assert routine.cancels == ["soft"]
    assert _events(col, "stuck_detected")[0]["action"] == "soft_cancel"

    routine.phase = "return_to_game"  # the soft cancel's verified return, stuck too
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC + 1)
    col._track_stuck(2 * stuck_watch.OWNER_STUCK_SEC + 1)
    assert routine.cancels == ["soft", "hard"]
    assert len(col.notices) == 2


def test_routine_watch_allows_long_scans_and_recovers_a_stalled_return(col):
    routine = col._battle_menu
    routine.start("history", battle_live=True, trigger="auto")
    routine.phase = "work"
    for page in range(15):
        routine._page = page
        col._track_stuck(page * 50.0)
    assert routine.active and not col.notices
    col._track_stuck(759.0)
    assert routine.phase == "work"
    col._track_stuck(760.0)
    assert routine.phase == "return_to_game" and routine.active
    assert routine.left_overlay is None
    col._track_stuck(761.0)
    col._track_stuck(821.0)
    assert not routine.active and routine.left_overlay == "history"
    assert col._auto_routine_failures["history"] == 1
    assert routine.last_results["history"]["ok"] is False


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("phase", ["work", "return_to_game"])
def test_history_scrolling_to_the_top_counts_as_progress(col, monkeypatch, entry, phase):
    routine = col._battle_menu
    routine.start("history", battle_live=entry == "battle", entry=entry)
    routine.phase = phase
    routine._page = 10
    monkeypatch.setattr(routine, "_read_lines", lambda *a, **kw: [(300, 90, "Tier 10 Wave 500")])
    monkeypatch.setattr("towerpilot.screens.identify", lambda f: SimpleNamespace(name="unknown"))
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (frame, None))
    monkeypatch.setattr(routine, "_read_header", lambda f: "BATTLE HISTORY")
    monkeypatch.setattr(routine, "_read_return_bar", lambda f: "TAP TO RETURN TO GAME")
    monkeypatch.setattr(routine, "_swipe", lambda *a, **kw: {"sent": True})
    for i in range(17):
        # A moving half-size list with the scrollbar still below the top after a minute of slow swipes.
        frame = np.full((1280, 540, 3), 30 + 10 * i, np.uint8)
        frame[141:1190, 534:] = 214
        y = 1050 - 50 * i
        frame[y : y + 80, 534:] = 94
        col._track_stuck(4.0 * i)
        assert routine.phase == phase
        assert routine.step(frame, 4.0 * i)
    assert not col.notices
    if phase == "work":
        assert routine.cursor.top_swipes == 17
    else:
        assert routine._restore_swipes == 17 and routine._return_attempts == 0
        assert routine.cursor.top_swipes == 0 and not routine.cursor.top_seen


@pytest.mark.parametrize("entry", ["home", "battle"])
def test_alternating_weekly_chests_cannot_reset_the_refusal_limit(col, monkeypatch, entry):
    routine = col._battle_menu
    routine.start("daily_quests", battle_live=entry == "battle", entry=entry)
    routine.phase, routine._home_overlay_verified = "work", entry == "home"
    frame = col._frames.last_frame
    frame[324:415, 114:205] = frame[323:414, 300:391] = (230, 60, 230)
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (frame, None))
    monkeypatch.setattr(routine, "_read_header", lambda f: "DAILY MISSIONS")
    monkeypatch.setattr(routine, "_read_return_bar", lambda f: "TAP TO RETURN TO GAME")
    monkeypatch.setattr(routine, "_read_lines", lambda f, **kw: lines)
    refused = []
    routine._tap = lambda pt, f, **kw: refused.append(kw["reason"])
    for tick in range(12):
        # Each target settles for two reads. The next pair of reads misses or rediscovers chest 5.
        lines = [(196, 803, "completed 10/35"), (447, 323, "10")]
        if tick % 4 < 2:
            lines.insert(1, (448, 137, "5"))
        if not routine.step(frame, float(tick)):
            break
    assert refused == ["battle_menu:claim_weekly_5", "battle_menu:claim_weekly_10"] * 2
    assert not routine.active and routine.left_overlay == "daily"
    assert routine._claim_attempts == 0 and "not sent" in routine.error


def test_changes_to_waiting_text_do_not_reset_the_watch(col):
    routine = col._battle_menu
    routine.start("daily_quests", battle_live=True)
    routine.phase = "work"
    for tick in range(7):
        routine.detail = f"Waiting for Weekly chest ({5 if tick % 2 else 10}) to hold still"
        col._track_stuck(tick * 10.0)
    assert routine.phase == "return_to_game"


def test_slow_guild_retaps_count_as_progress_only_when_sent(col, monkeypatch):
    routine = col._battle_menu
    routine.start("guild_rewards", battle_live=True)
    routine.phase = "work"
    frame = col._frames.last_frame
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (frame, None))
    monkeypatch.setattr(routine, "_read_header", lambda f: "GUILD")
    monkeypatch.setattr(routine, "_read_return_bar", lambda f: "TAP TO RETURN TO GAME")
    monkeypatch.setattr(routine, "_read_lines", lambda f, **kw: [(550, 120, "Total Contribution: 580"), (755, 680, "500")])
    routine._tap = lambda *a, **kw: {"ok": True}
    assert routine.step(frame, 0.0)
    col._track_stuck(0.0)
    routine._tap = lambda *a, **kw: None
    assert routine.step(frame, 3.0)
    col._track_stuck(3.0)
    assert col._stuck_since == 0.0
    routine._tap = lambda *a, **kw: {"ok": True}
    for now in (14.0, 28.0, 42.0, 56.0):
        assert routine.step(frame, now)
        col._track_stuck(now)
    col._track_stuck(60.0)
    assert routine.phase == "work" and routine._pending_claim["taps"] == 5
    assert routine._pending_claim["reveal_due"] == 71.0
    col._track_stuck(116.0)
    assert routine.phase == "return_to_game"


def test_watch_recognizes_store_gift_and_reveal_as_separate_steps(col):
    routine = col._battle_menu
    routine.start("store_gift", battle_live=True)
    routine.phase = "work"
    for i, stage in enumerate(("tile", "reveal", "after")):
        routine.cursor.stage = stage
        col._track_stuck(35.0 * i)
    col._track_stuck(129.0)
    assert routine.phase == "work" and not col.notices
    col._track_stuck(130.0)
    assert routine.phase == "return_to_game"


@pytest.mark.parametrize("substate", ["read_slot_detail", "read_inv_detail"])
def test_cancelled_module_read_returns_when_the_popup_is_already_gone(col, monkeypatch, substate):
    routine = col._battle_menu
    routine.start("modules", battle_live=True)
    routine.phase, routine.cursor.substate = "work", substate
    frame = col._frames.last_frame
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (frame, None))
    monkeypatch.setattr(routine, "_read_header", lambda f: "MODULES")
    monkeypatch.setattr(routine, "_read_return_bar", lambda f: "TAP TO RETURN TO GAME")
    monkeypatch.setattr(routine, "_parse_detail_fn", lambda f: None)
    routine.cancel()
    assert routine.step(frame, 60.0)
    assert routine.phase == "return_to_game"


def test_a_watchdog_return_still_schedules_a_retry_after_the_hud_is_back(col, monkeypatch):
    routine = col._battle_menu
    routine.start("daily_quests", battle_live=True, trigger="auto")
    routine.phase = "work"
    col._track_stuck(0.0)
    col._track_stuck(60.0)
    assert routine.phase == "return_to_game"
    fresh = battle_frame()
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (fresh, None))
    assert not routine.step(fresh, 61.0)
    assert routine.left_overlay is None and routine.phase == "aborted"
    assert "work" in routine.error and col._auto_routine_failures["daily_quests"] == 1
    assert len(col.notices) == 1


def test_a_watchdog_return_does_not_leave_a_pending_guild_reveal(col, monkeypatch):
    routine = col._battle_menu
    routine.start("guild_rewards", battle_live=True)
    routine.phase, routine._claim_attempts = "work", 1
    routine._pending_claim = {"kind": "guild_chest", "key": 500, "reveal_proves": True, "reveal_due": 70.0}
    frame = col._frames.last_frame
    monkeypatch.setattr(routine, "_verified_grab_and_fg", lambda: (frame, None))
    monkeypatch.setattr(routine, "_read_header", lambda f: "GUILD")
    monkeypatch.setattr(routine, "_read_return_bar", lambda f: "TAP TO RETURN TO GAME")
    monkeypatch.setattr(routine, "_read_lines", lambda f, **kw: [])
    taps = []
    routine._tap = lambda pt, f, **kw: taps.append(kw["reason"]) or {"ok": True}
    col._track_stuck(0.0)
    col._track_stuck(60.0)
    assert routine.step(frame, 61.0) and not taps
    assert routine.step(frame, 70.0) and taps == ["battle_menu:return_guild_rewards"]


@pytest.mark.parametrize("entry", ["home", "battle"])
def test_stalled_open_never_hands_off_an_unverified_target(col, entry):
    routine = col._battle_menu
    routine.start("event_missions", battle_live=entry == "battle", entry=entry)
    routine.phase = "verify_home_target" if entry == "home" else "open_target"
    col._track_stuck(0.0)
    col._track_stuck(60.0)
    col._track_stuck(61.0)
    col._track_stuck(121.0)
    assert not routine.active and routine.left_overlay is None
    assert col._auto_routine_failures["event_missions"] == 1


def test_a_new_owner_starts_again_with_a_soft_cancel(col):
    routine = Owner(active=True, task="history", phase="work", cancels=[], left_overlay=None)
    col._battle_menu = routine
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC)
    routine.active = False  # it ended; Home in between
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC + 1)
    routine.active, routine.task, routine.phase = True, "event_missions", "work"
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC + 2)
    col._track_stuck(2 * stuck_watch.OWNER_STUCK_SEC + 2)
    assert routine.cancels == ["soft", "soft"]


def test_a_stuck_scan_and_setup_test_are_cancelled(col):
    col._scanner = Owner(running=True, queued=False, phase="cards", progress="Page 2", cancels=[])
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC)
    assert col._scanner.cancels == ["soft"]

    col._scanner.running = False
    col._setup_tester = Owner(active=True, phase="tap_exit", cancels=[])
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC + 1)
    col._track_stuck(2 * stuck_watch.OWNER_STUCK_SEC + 1)
    assert col._setup_tester.cancels == ["soft"]


def test_progress_inside_an_owner_phase_resets_the_clock(col):
    col._scanner = Owner(running=True, queued=False, phase="cards", progress="Page 1", cancels=[])
    col._track_stuck(0.0)
    col._scanner.progress = "Page 2"
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC - 1)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC + 1)
    assert col._scanner.cancels == []


def test_a_failing_capture_is_watched_from_the_tick(tmp_path):
    c = GemCollector(Frames(RuntimeError("adb socket closed")), copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "e.jsonl")
    c.step_once()
    c.step_once()
    assert c._stuck_key is not None and c._stuck_key[-1] is True


def test_unstick_cancels_setup_before_releasing_a_touch_during_capture_failure(col):
    col.running = True
    col._setup_tester.start_surrender(battle_live=True, current_wave=1)
    col._touch_watch = SimpleNamespace(last_touch_at=1.0)
    col._frames.error = RuntimeError("capture unavailable")
    col.step_once()
    assert col._user_touch_blocks_tap() and col._setup_tester.active
    col.unstick()
    assert not col._setup_tester.active and not col._unstick_escape
    assert not col._user_touch_blocks_tap()


def test_unstick_before_first_hold_tick_forgets_who_opened_the_leaderboard(col):
    col.running = True
    col._nav.on_enter_battle(flow_enabled=True)
    col._nav._tourney_ok_tapped = True
    col._nav.verified_cards_preset = "Farm"
    col.ad_pending_due_at = col._home_ad_due_at = 10.0
    col._touch_watch = SimpleNamespace(last_touch_at=1.0)
    col.unstick()
    assert col._nav._home_since_battle is None and not col._nav._tourney_ok_tapped
    assert col._nav.verified_cards_preset is None
    assert col.ad_pending_due_at is None and col._home_ad_due_at is None


@pytest.mark.parametrize("with_owner", [True, False])
def test_touch_during_capture_failure_reports_outage_without_recovery(col, with_owner):
    if with_owner:
        col._battle_menu.start("event_missions", battle_live=True)
    col._touch_watch = SimpleNamespace(last_touch_at=1.0)
    col._frames.error = RuntimeError("capture unavailable")
    col.step_once()
    col._track_stuck(1.0)
    col._track_stuck(_STUCK + 1.0)
    assert col.stuck_reason and "capture failing (capture unavailable)" in col.stuck_reason
    assert _events(col, "stuck_detected")[0]["action"] == "none"
    assert col._battle_menu.active == with_owner and not col._unstick_escape
    col._last_capture_error = None
    col._track_stuck(_STUCK + 2.0)
    assert not col.stuck_reason and col._user_touch_blocks_tap()


def test_claim_all_gives_up_on_a_head_refused_too_long(col):
    col._claim_queue = ["daily_quests", "guild_rewards"]
    calls: list[str] = []
    col.request_routine = lambda task, trigger: calls.append(task) or {"outcome": "refused", "reason": "routine_active"}

    t = 0.0
    while col._claim_queue and t <= routine_scheduler._CLAIM_GIVE_UP_SEC + 10:
        col._expire_claim_queue(t)
        col._step_claim_queue(t)
        t += routine_scheduler._HOME_AUTO_CHECK_SEC
    assert col._claim_queue == []
    gave_up = _events(col, "claim_all_gave_up")
    assert len(gave_up) == 1 and gave_up[0]["dropped"] == ["daily_quests", "guild_rewards"]
    assert len(col.notices) == 1 and "routine_active" in col.notices[0]
    assert set(calls) == {"daily_quests"}


def test_claim_all_head_clock_restarts_for_each_task(col):
    col._claim_queue = ["daily_quests", "guild_rewards"]
    replies = {"daily_quests": {"outcome": "started"}, "guild_rewards": {"outcome": "refused", "reason": "not_home"}}
    col.request_routine = lambda task, trigger: replies[task]
    col._step_claim_queue(0.0)  # daily starts
    col._step_claim_queue(routine_scheduler._CLAIM_GIVE_UP_SEC)  # guild's first refusal: its own clock starts now
    col._expire_claim_queue(routine_scheduler._CLAIM_GIVE_UP_SEC + 1)
    assert col._claim_queue == ["guild_rewards"]


def test_nav_status_countdowns_do_not_reset_the_clock(col):
    """nav's status text carries live countdowns; only what it is doing counts as progress."""
    col._nav.hold_reason = None
    for i, t in enumerate((0.0, _STUCK / 2, _STUCK)):
        col._nav.nav_state = f"cooldown ({30 - i}s)"
        col._track_stuck(t)
    assert len(col.notices) == 1 and "nav cooldown (28s)" in col.stuck_reason


def test_health_reports_the_stuck_watch(col):
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert col.heartbeat()["no_progress"] == col.stuck_reason is not None


def test_a_capture_failing_after_a_battle_is_watched(col):
    """A failing capture leaves the last HUD state behind; the error is what the watch sees."""
    col.menu_state = "closed"
    col._last_capture_error = "adb socket closed"
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert "capture failing (adb socket closed)" in col.stuck_reason


def test_claim_all_expires_on_ticks_that_never_retry(col):
    """Once refused, the batch expires even when owners or a failing capture take every later tick."""
    col._claim_queue = ["daily_quests"]
    col.request_routine = lambda task, trigger: {"outcome": "refused", "reason": "routine_active"}
    col._step_claim_queue(0.0)
    col._expire_claim_queue(routine_scheduler._CLAIM_GIVE_UP_SEC - 1)
    assert col._claim_queue == ["daily_quests"]
    col._expire_claim_queue(routine_scheduler._CLAIM_GIVE_UP_SEC)
    assert col._claim_queue == [] and len(_events(col, "claim_all_gave_up")) == 1


def test_a_new_claim_all_batch_starts_its_own_clock(col):
    col.running = True
    col._claim_refused_since = 0.0  # left over from a cancelled batch
    col.request_routine = lambda task, trigger: {"outcome": "refused", "reason": "not_home"}
    col.request_claim_all()
    assert col._claim_refused_since is not None and col._claim_refused_since > 0.0


def test_a_hard_cancel_after_a_soft_one_on_the_same_state_is_not_reported_twice(col):
    scan = Owner(running=True, queued=False, phase="cards", progress="Page 2", cancels=[])
    col._scanner = scan
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC)
    col._track_stuck(2 * stuck_watch.OWNER_STUCK_SEC)  # the soft cancel left the same phase and progress
    assert scan.cancels == ["soft", "hard"]
    assert len(_events(col, "stuck_detected")) == 1 and len(col.notices) == 1
    assert _events(col, "stuck_cancel")[0]["action"] == "hard_cancel"


def test_a_watchdog_cancelled_setup_test_clears_its_run_state(col):
    col._setup_tester = Owner(active=True, phase="confirm_surrender", cancels=[])
    col.current_wave, col._run_started_at = 42, 123.0
    col._track_stuck(0.0)
    col._track_stuck(stuck_watch.OWNER_STUCK_SEC)
    assert col._setup_tester.cancels == ["soft"]
    assert col.current_wave is None and col._run_started_at is None


def test_harvest_off_clears_the_stuck_report(col):
    col.running = True
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert col.stuck_reason is not None
    col.stop()
    assert col.stuck_reason is None and col.heartbeat()["no_progress"] is None


def test_an_unknown_screen_already_notified_gets_no_second_toast(col):
    col._nav.current_screen = "unknown"
    col._unidentified_notified = True  # the one-minute unidentified-screen notice already went out
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert col.stuck_reason is not None and col.notices == []
    assert len(_events(col, "stuck_detected")) == 1


def test_a_capture_failing_with_changing_errors_is_one_state(col):
    """MuMu and ADB errors alternate during one outage; the report names the latest."""
    col.menu_state = "closed"
    for i, t in enumerate((0.0, _STUCK / 2, _STUCK)):
        col._last_capture_error = ("mumu capture failed", "adb socket closed")[i % 2]
        col._track_stuck(t)
    assert col.stuck_reason is not None and "capture failing (mumu capture failed)" in col.stuck_reason
    assert len(col.notices) == 1


def test_a_capture_outage_after_an_unknown_screen_notice_still_toasts(col):
    col._nav.current_screen = "unknown"
    col._unidentified_notified = True
    col._last_capture_error = "adb socket closed"
    col._track_stuck(0.0)
    col._track_stuck(_STUCK)
    assert len(col.notices) == 1 and "capture failing" in col.notices[0]


def test_routine_clock_starts_after_a_slow_preview(col, monkeypatch):
    clock = [100.0]
    monkeypatch.setattr("towerpilot.collector.time.monotonic", lambda: clock[0])
    routine = col._battle_menu
    routine.start("event_missions", battle_live=True)
    seen = []

    def delayed_preview(**kwargs):
        clock[0] += 0.9
        return col._frames.last_frame, "adb"

    monkeypatch.setattr(col._frames, "latest_or_grab", delayed_preview)
    monkeypatch.setattr(routine, "step", lambda frame, now: seen.append(now) or True)
    col.step_once()
    assert seen == [100.9]
