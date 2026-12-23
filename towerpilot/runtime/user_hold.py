"""Hands off while the person plays: no tap of any kind from their touch on the game until they are done.

A touch on the emulator (runtime/touch_watch.py; Tower Pilot's own taps never show there) starts a hold. While it lasts
the collector sends nothing: no battle start, Run Flow step, routine, scan, Setup Test step, popup close or gem tap
(each dispatcher also refuses, for a touch that lands mid-tick), and the dashboard refuses to start a routine, scan or
Setup Test. A routine or running scan it interrupts is cancelled with no tap (the person has the screen; a soft cancel's
return taps would fight them) and taken up again on release; a Setup Test is cancelled. Nav forgets what it had verified
(presets, the tier ceiling, Home): the person may have changed any of it. A run end on the screen meanwhile is still read
(GAME STATS, as nav reads it with Run Flow off, no tap): the person may leave it before the hold ends.

The hold ends once there has been no touch for USER_QUIET_SEC and the screen is back where the bot carries on by itself:
the battle HUD (its side menu open or closed: back from a screen opened through it, it stays open; routines use it as
found and gem taps keep out from under it), or a screen nav handles off battle (Home, GAME STATS, TOURNAMENT STATS, the
popups nav closes; with a prize CLAIM's result still unread, the Tournament screens it is read from). Every touch
restarts the quiet time. A long wait is notified once; Unstick ends the hold at once.
"""
from __future__ import annotations

import time

import numpy as np

from towerpilot import detectors, screens

USER_QUIET_SEC = 30.0  # the owner, 2026-12-08: a 30 s back-off after the person's last touch
USER_WAIT_NOTIFY_SEC = 600.0  # quiet but on a screen to wait at this long: one notice (a menu left open overnight)
_RESUME_CHECK_SEC = 3.0  # off battle, how often the screen is read while waiting for one to carry on from
_RESUME_SCREENS = frozenset({
    "home", "game_stats", "tournament_stats", "update_available", "event_boost_offer", "holiday_calendar",
    "welcome_back", "free_ticket",
})
_PRIZE_RESUME_SCREENS = frozenset({"tournament_board", "tournament_prize"})  # nav only reads a sent CLAIM's result there
# The dashboard's Unstick banner after a long wait (the stuck watch itself is quiet during the hold)
_LONG_WAIT_REASON = "paused for your touches: waiting for the battle or Home"


class UserHoldMixin:
    """Collector step and tap refusal for the person's touches; see the module docstring."""

    def _reset_user_hold(self) -> None:
        self._user_hold_since: float | None = None
        # The latest touch a release (or a Harvesting start) already accounted for: only a later one starts a hold
        self._user_released_touch: float | None = self._touch_watch.last_touch_at
        self._user_routine: tuple | None = None  # (task, trigger, resync, from battle) of the routine it stopped
        self._user_scan: tuple | None = None  # (scope, allow_paused_run) of the scan it stopped
        self._user_resume_check_at = 0.0
        self._user_stats_check_at = 0.0
        self._user_waiting_since: float | None = None
        self._user_wait_notified = False
        self._user_nav_state: str | None = None  # nav's status line before the hold, for a hold nav still has after

    def _user_touch_pending(self) -> float | None:
        """The person's latest touch when no release covered it yet."""
        touched = self._touch_watch.last_touch_at
        if touched is None or (self._user_released_touch is not None and touched <= self._user_released_touch):
            return None
        return touched

    def _user_touch_blocks_tap(self) -> bool:
        return self._user_hold_since is not None or self._user_touch_pending() is not None

    def release_user_hold(self) -> bool:
        """Unstick: end the hold now; what it stopped is dropped, like the rest of Unstick's queued work."""
        if not self._user_touch_blocks_tap():
            return False
        if self._user_hold_since is None:
            # Unstick beat the first successful preview after a touch. The game may already have changed.
            self._forget_interrupted_screen()
        self._user_released_touch = self._touch_watch.last_touch_at
        self._user_hold_since = None
        self._user_routine = self._user_scan = None
        self._user_waiting_since, self._user_wait_notified = None, False
        self._wave_changed_at = time.monotonic()  # the wave watch was not stepped: no freeze from the time held
        self._clear_long_wait_banner()
        return True

    def _clear_long_wait_banner(self) -> None:
        if self.stuck_reason == _LONG_WAIT_REASON:
            self.stuck_reason = None

    def _step_user_hold(self, frame: np.ndarray, now: float) -> bool:
        """True while the hold owns this tick (nothing else steps); False once released or with no touch."""
        touched = self._user_touch_pending()
        if touched is None:
            return False
        if self._user_hold_since is None:
            self._begin_user_hold(now)
        self._read_run_end_under_hold(frame, now)
        if now - touched < USER_QUIET_SEC:
            self._user_resume_check_at = 0.0
            self._user_waiting_since, self._user_wait_notified = None, False
            self._set_user_hold_status("paused: you are using the game")
            return True
        if not self._user_screen_resumable(frame, now):
            self._set_user_hold_status("paused: waiting for the battle or Home")
            if self._user_waiting_since is None:
                self._user_waiting_since = now
                self.log(
                    f"No touch for {int(USER_QUIET_SEC)}s; Tower Pilot carries on once the battle or Home is back",
                    event="user_hold_waiting",
                )
            elif not self._user_wait_notified and now - self._user_waiting_since >= USER_WAIT_NOTIFY_SEC:
                self._user_wait_notified = True
                self.stuck_reason = _LONG_WAIT_REASON  # shows the dashboard's banner with its Unstick button
                self._notify("Tower Pilot is paused until the battle or Home is back, or Unstick.")
            return True
        latest = self._touch_watch.last_touch_at
        if latest is not None and latest > touched:
            return True  # a touch came while the screen was read: still the person's
        self._end_user_hold(touched, frame, now)
        return False

    def _read_run_end_under_hold(self, frame: np.ndarray, now: float) -> None:
        """A run end the hold hides from nav (the person may leave GAME STATS by RETRY or HOME before it ends): GAME STATS
        read as nav reads it with Run Flow off, with no tap, once per run. Nothing nav verifies on a fresh frame runs here
        (it moves nav's own state): a BATTLE tap ADB could not confirm, or a run its settle credited, is left to nav
        after the hold; that settle reads the run end itself, to its run's profile. Neither is a run's battle on the
        preview over a tournament ticket's wait. The battle tick's own bookkeeping is never copied here: after a run end
        read here, the tick meets the next run as one it first sees (logged live, started not exactly)."""
        if self._nav.pending_start_ids or self._nav.settled_run_credited or self._nav.tournament_ticket_pending:
            return
        if detectors.side_menu_state(frame) in ("closed", "open"):
            # The battle: the run, or the person's next one after RETRY (a later frame than its run end's): unread
            self._stats_logged_for_run = False
            return
        if self._stats_logged_for_run or now < self._user_stats_check_at:
            return
        self._user_stats_check_at = now + _RESUME_CHECK_SEC
        try:
            on_stats = detectors.detect_end_stats_home(frame) is not None
        except Exception:
            on_stats = False
        if on_stats and self._nav.record_run_end(frame, self._profile_store, self._record_run_ended) is not None:
            # The tick saw neither this end nor the next start: no battle state to carry on from, no watched start
            self._last_battle_state, self._saw_non_battle = None, False

    def _user_screen_resumable(self, frame: np.ndarray, now: float) -> bool:
        if detectors.side_menu_state(frame) in ("closed", "open"):  # the battle HUD
            return True
        if now < self._user_resume_check_at:
            return False
        self._user_resume_check_at = now + _RESUME_CHECK_SEC
        try:
            name: str | None = screens.identify(frame).name
        except Exception:
            name = None  # an unread screen
        if name in _RESUME_SCREENS or (self._nav.prize_claim_pending and name in _PRIZE_RESUME_SCREENS):
            return True
        # Screen reading down: GAME STATS by its layout, as nav's own fallback finds it
        return name in (None, "unknown") and detectors.game_stats_layout(frame) is not None

    def _set_user_hold_status(self, text: str) -> None:
        """The dashboard's Run Flow and gem status lines name the hold."""
        self._nav.nav_state = text
        if self._cfg["ad_gems"]["enabled"]:
            self.ad_status = text
        if self._cfg["floating_gems"]["enabled"]:
            self.fg_status = text

    def _forget_interrupted_screen(self) -> None:
        self._reset_popup_episode(clear_overlay=True)  # an overlay left open is the person's now
        self._unidentified_since, self._unidentified_notified = None, False
        self.ad_pending_due_at, self.ad_visible_hit = None, None
        self._home_ad_due_at = self._home_ad_verify_at = None
        if self._fg_tapped_at is not None:  # the person may take the gem, or end the run, before it is read again
            self._settle_floating_gem(collected=False, now=time.monotonic())
        self._nav.forget_verified()

    def _begin_user_hold(self, now: float) -> None:
        self._user_hold_since = now
        self._user_waiting_since, self._user_wait_notified = None, False
        self._user_nav_state = self._nav.nav_state
        if self._setup_tester.active:
            self._setup_tester.cancel()  # the person's own test: theirs to start again
            self._clear_setup_test_run_state()
        if self._battle_menu.active:
            bm = self._battle_menu
            self._user_routine = (bm.task, bm.trigger, bool(getattr(bm.cursor, "resync", False)), bm.entry == "battle")
            bm.cancel(hard=True)
        if self._scanner.running:  # a queued scan sends nothing while held: it stays queued
            self._user_scan = (self._scanner.scope, bool(self._scanner.allow_paused_run))
            self._scanner.cancel(hard=True)
        self._forget_interrupted_screen()
        if not self._nav.prize_claim_pending:  # a sent prize CLAIM's result is still read first
            self._nav.reset_verification(clear_presets=False, clear_tier=False)
        stopped = [f"routine {self._user_routine[0]}"] if self._user_routine else []
        stopped += [f"scan {self._user_scan[0]}"] if self._user_scan else []
        what = f"; {' and '.join(stopped)} stopped, taken up again after" if stopped else ""
        self.log(
            f"You touched the game: Tower Pilot is hands off until {int(USER_QUIET_SEC)}s after your last touch and "
            f"the battle or Home is back{what}",
            event="user_hold_started", stopped=stopped,
        )

    def _end_user_hold(self, touched: float, frame: np.ndarray, now: float) -> None:
        held = int(now - (self._user_hold_since or now))
        self._user_released_touch = touched
        self._user_hold_since = None
        self._user_waiting_since, self._user_wait_notified = None, False
        self._clear_long_wait_banner()
        self._wave_changed_at = now  # the wave watch was not stepped: no freeze from the time held
        self._claim_refused_since = None  # a Claim all head's give-up clock starts again
        self._nav.restart_home_wait()
        if self._nav.hold_reason is not None and self._user_nav_state:
            self._nav.nav_state = self._user_nav_state  # a hold nav kept through the touch shows again
        self.log(f"Carrying on after your touches ({held}s hands off)", event="user_hold_ended", held_sec=held)
        routine, self._user_routine = self._user_routine, None
        scan, self._user_scan = self._user_scan, None
        if routine is not None:
            self._resume_user_routine(routine, frame, now)
        if scan is not None:
            scope, allow_paused_run = scan
            try:
                st = self.request_scan(scope=scope, allow_paused_run=allow_paused_run)
                outcome = "queued" if st.get("queued") else "started"
            except (RuntimeError, ValueError) as exc:
                outcome = f"refused ({exc})"
            self.log(f"Stopped scan {scope}: {outcome}", event="user_hold_resumed", task="scan", outcome=outcome)

    def _resume_user_routine(self, routine: tuple, frame: np.ndarray, now: float) -> None:
        """Take up the routine the hold stopped the way it was started: an auto run is due again (its own admission
        and guards apply), a Claim all run goes back to the head of its batch, a manual run is asked for again only in
        the context it was started in (never turned into a Home scan after a battle run)."""
        task, trigger, resync, from_battle = routine
        if trigger == "auto":
            if task in self._auto_routine_next_at:
                self._auto_routine_next_at[task] = now
            outcome = "due again"
        elif trigger == "claim_all":
            if task not in self._claim_queue:  # never twice in one batch
                self._claim_queue.insert(0, task)
            self._claim_next_try_at = 0.0
            outcome = "back in Claim all"
        elif from_battle != detectors.menu_toggle_visible(frame):
            outcome = "not taken up (the game is no longer where it started)"
        else:
            res = self.request_routine(task, trigger=trigger, resync=resync)
            outcome = f"{res['outcome']} ({res.get('message')})"
        self.log(f"Stopped {task}: {outcome}", event="user_hold_resumed", task=task, outcome=outcome)
