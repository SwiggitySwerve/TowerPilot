"""The stuck watch: one notice for a state with no progress, an owner stuck in one phase ended through its own cancel
(soft, then hard), never a tap; and a Claim all batch that cannot start its head gives up instead of retrying forever."""
from __future__ import annotations

import copy
from types import SimpleNamespace

import numpy as np
import pytest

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

    def cancel(self, hard: bool = False):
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
