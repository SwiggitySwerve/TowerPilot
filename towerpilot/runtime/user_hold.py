"""Hands off while the person plays: no tap of any kind from their touch on the game until they are done.

A touch on the emulator (runtime/touch_watch.py; Tower Pilot's own taps never show there) starts a hold. While it lasts
the collector sends nothing: no battle start, Run Flow step, routine, scan, Setup Test step, popup close or gem tap
(each dispatcher also refuses, for a touch that lands mid-tick). An owner it interrupts is cancelled with no tap (the
person has the screen; a soft cancel's return taps would fight them) and a routine or scan is asked for again on
release. Nav forgets what it had verified (presets, Home, its expectations): the person may have changed any of it.

The hold ends once there has been no touch for USER_QUIET_SEC and the screen is back where the bot carries on by itself:
the battle HUD with the side menu closed, or a screen nav handles off battle (Home, GAME STATS, TOURNAMENT STATS, the
popups nav closes). Every touch restarts the quiet time. Then the tick carries on as usual: nav's own Home wait before a
battle start, the auto routines, the re-asked routine or scan.
"""
from __future__ import annotations

import numpy as np

from towerpilot import detectors, screens

USER_QUIET_SEC = 30.0  # the owner, 2026-12-08: a 30 s back-off after the person's last touch
_RESUME_CHECK_SEC = 3.0  # off battle, how often the screen is read while waiting for one to carry on from
_RESUME_SCREENS = frozenset({"home", "game_stats", "tournament_stats", "update_available", "event_boost_offer"})


class UserHoldMixin:
    """Collector step and tap refusal for the person's touches; see the module docstring."""

    def _reset_user_hold(self) -> None:
        self._user_hold_since: float | None = None
        # The latest touch a release (or a Harvesting start) already accounted for: only a later one starts a hold
        self._user_released_touch: float | None = self._touch_watch.last_touch_at
        self._user_interrupted: tuple | None = None  # ("routine", task, trigger, resync) or ("scan", scope)
        self._user_resume_check_at = 0.0
        self._user_wait_logged = False

    def _user_touch_pending(self) -> float | None:
        """The person's latest touch when no release covered it yet."""
        touched = self._touch_watch.last_touch_at
        if touched is None or (self._user_released_touch is not None and touched <= self._user_released_touch):
            return None
        return touched

    def _user_touch_blocks_tap(self) -> bool:
        return self._user_hold_since is not None or self._user_touch_pending() is not None

    def _step_user_hold(self, frame: np.ndarray, now: float) -> bool:
        """True while the hold owns this tick (nothing else steps); False once released or with no touch."""
        touched = self._user_touch_pending()
        if touched is None:
            return False
        if self._user_hold_since is None:
            self._begin_user_hold(now)
        quiet = now - touched
        if quiet < USER_QUIET_SEC:
            self._user_resume_check_at = 0.0
            self._set_user_hold_status("paused: you are using the game")
            return True
        if not self._user_screen_resumable(frame, now):
            self._set_user_hold_status("paused: waiting for the battle or Home")
            if not self._user_wait_logged:
                self._user_wait_logged = True
                self.log(
                    "No touch for 30s; Tower Pilot carries on once the battle (side menu closed) or Home is back",
                    event="user_hold_waiting",
                )
            return True
        self._end_user_hold(touched, now)
        return False

    def _user_screen_resumable(self, frame: np.ndarray, now: float) -> bool:
        state = detectors.side_menu_state(frame)
        if state == "closed":
            return True
        if state == "open":
            return False
        if now < self._user_resume_check_at:
            return False
        self._user_resume_check_at = now + _RESUME_CHECK_SEC
        try:
            return screens.identify(frame).name in _RESUME_SCREENS
        except Exception:
            return False  # an unread screen is not one to carry on from

    def _set_user_hold_status(self, text: str) -> None:
        """The dashboard's Run Flow and gem status lines name the hold."""
        self._nav.nav_state = text
        if self._cfg["ad_gems"]["enabled"]:
            self.ad_status = text
        if self._cfg["floating_gems"]["enabled"]:
            self.fg_status = text

    def _begin_user_hold(self, now: float) -> None:
        self._user_hold_since = now
        self._user_wait_logged = False
        interrupted: tuple | None = None
        if self._setup_tester.active:
            self._setup_tester.cancel()  # the person's own test: theirs to start again
        if self._battle_menu.active:
            bm = self._battle_menu
            interrupted = ("routine", bm.task, bm.trigger, bool(getattr(bm.cursor, "resync", False)))
            bm.cancel(hard=True)
        if self._scanner.running or self._scanner.queued:
            interrupted = ("scan", self._scanner.scope)
            self._scanner.cancel(hard=True)
        self._user_interrupted = interrupted
        self._reset_popup_episode(clear_overlay=True)  # an overlay left open is the person's now
        self._unidentified_since, self._unidentified_notified = None, False
        self.ad_pending_due_at, self.ad_visible_hit = None, None
        self._home_ad_due_at = self._home_ad_verify_at = None
        if not self._nav.prize_claim_pending:  # a sent prize CLAIM's result is still read first
            self._nav.reset_verification(clear_presets=True, clear_tier=False, clear_home=True)
        what = f"; {interrupted[0]} {interrupted[1]} stopped, asked for again after" if interrupted else ""
        self.log(
            f"You touched the game: Tower Pilot is hands off until {int(USER_QUIET_SEC)}s after your last touch and "
            f"the battle or Home is back{what}",
            event="user_hold_started",
            interrupted=list(interrupted) if interrupted else None,
        )

    def _end_user_hold(self, touched: float, now: float) -> None:
        held = int(now - (self._user_hold_since or now))
        self._user_released_touch = touched
        self._user_hold_since = None
        self._wave_changed_at = now  # the wave watch was not stepped: no freeze from the time held
        self._nav.restart_home_wait()
        interrupted, self._user_interrupted = self._user_interrupted, None
        self.log(f"Carrying on after your touches ({held}s hands off)", event="user_hold_ended", held_sec=held)
        if interrupted is None:
            return
        if interrupted[0] == "routine":
            _, task, trigger, resync = interrupted
            res = self.request_routine(task, trigger=trigger, resync=resync)
            if res["outcome"] == "refused" and task in self._auto_routine_next_at:
                self._auto_routine_next_at[task] = now  # stays due for the auto schedule
            self.log(
                f"Interrupted {task}: {res['outcome']} ({res.get('message')})",
                event="user_hold_resumed", task=task, outcome=res["outcome"],
            )
        else:
            try:
                st = self.request_scan(scope=interrupted[1])
                outcome = "queued" if st.get("queued") else "started"
            except (RuntimeError, ValueError) as exc:
                outcome = f"refused ({exc})"
            self.log(f"Interrupted scan: {outcome}", event="user_hold_resumed", task="scan", outcome=outcome)
