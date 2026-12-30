"""No-progress watch: one place that notices the bot has stopped moving, whatever kept it there. Never taps.

Every tick forms a progress key. For a Setup Test, Battle Menu routine or inventory scan it tracks the owner,
phase and progress within the routine or scan. With no owner and no live battle HUD it tracks the last screen
nav identified, nav's hold, a queued scan, the Claim all head, the foreground blocker and the last capture error (nav's
status text is left out: it carries live countdowns). A live battle HUD has no key: the wave watch (run_observer)
covers a frozen battle.

A key that stays the same past its deadline is reported once (`stuck_detected` and a notice naming the state) and kept
in `stuck_reason` until the key changes (`stuck_cleared`). An owner stuck in one phase is also ended through its own
cancel(): the soft cancel first (a routine's verified return to the game), the hard one if the same owner is still
stuck a deadline later. Off battle with no owner it only reports: a hold, an unknown screen or the game out of front
waits for the person (or the Unstick control) with no tap.

The Unstick control (`unstick`, POST /api/unstick) is the person's way to do the same at once: it ends the owner on the
screen through the same soft-then-hard cancel, drops a queued scan and Claim all, releases nav's hold and expectations
and makes nav read the screen afresh on the next tick. It sends no tap itself. With no owner on the screen it arms the
popup episode (runtime/popup_escape.py) for whichever Event / Guild / Daily Missions / Battle History / Store screen,
relic info box over the Event screen, or TOURNAMENT HEAT box over the battle, is up: that episode's verified, bounded OK / return bar taps leave it (live
2026-12-10: a relic box held the Event screen over the battle). Whatever else holds the screen (a ticket dialog, the
game out of front) is found again and held again.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from towerpilot import ocr

# How long one state may stay unchanged before it counts as stuck. Every owner is bounded by its own retry limits;
# this is the backstop for a loop nothing else ends, so it is long enough for the slowest legitimate phase.
OWNER_STUCK_SEC = 600.0
# A routine reports work within a phase (pages, inventory tiles and claims). Leave a full minute for any one
# operation, including slow captures and OCR retries. The verified return gets its own deadline.
ROUTINE_STUCK_SEC = 60.0
SCREEN_STUCK_SEC = 600.0
# How long Unstick waits for the collector lock: a tick holding it longer is hung, which only /api/health can report.
UNSTICK_LOCK_SEC = 3.0
# Screen reading (OCR) failing this long is reported with its error; both that notice and an unchanged off-battle stuck
# state are repeated at RENOTIFY_SEC while they last (one balloon overnight is easy to miss; live 2026-12-04).
OCR_DOWN_SEC = 120.0
RENOTIFY_SEC = 1800.0
OCR_PROBE_SEC = 60.0  # while failing, one background read this often so the record can clear with nothing else reading


def _describe(key: tuple[Any, ...], nav_state: str | None = None, capture_error: str | None = None) -> str:
    kind = key[0]
    if kind == "setup_test":
        return f"Setup Test in phase {key[1]}"
    if kind == "routine":
        return f"routine {key[1]} in phase {key[2]}"
    if kind == "scan":
        return f"inventory scan in phase {key[1]}"
    _, screen, hold, scan_queued, claim_head, fg_blocker, capture_failing = key
    parts = ["screen reading (OCR) failing"] if nav_state == "ocr error" else []
    parts.append(f"last screen nav identified {screen or 'unknown'}")
    if hold:
        parts.append(f"hold {hold}")
    if nav_state:
        parts.append(f"nav {nav_state}")
    if scan_queued:
        parts.append("a scan queued")
    if claim_head:
        parts.append(f"Claim all waiting on {claim_head}")
    if fg_blocker:
        parts.append(f"game not in front ({fg_blocker})")
    if capture_failing:
        parts.append(f"capture failing ({capture_error})")
    return ", ".join(parts)


class StuckWatchMixin:
    """Collector step that reports a state with no progress and ends a stuck owner; see the module docstring."""

    def _owner_key(self) -> tuple[Any, ...] | None:
        """A pending touch can pause the watch before the next good frame lets the hold cancel this owner."""
        if self._setup_tester.active:
            return ("setup_test", str(self._setup_tester.phase))
        if self._battle_menu.active:
            routine = self._battle_menu
            return ("routine", routine.task, str(routine.phase), routine.work_progress)
        if self._scanner.running:
            return ("scan", str(self._scanner.phase), self._scanner.progress)
        return None

    def _progress_key(self) -> tuple[Any, ...] | None:
        if self._user_touch_blocks_tap():
            if self._last_capture_error is None:
                return None
            # A capture outage prevents the hold from stepping. Report it as a screen issue, never cancel or tap.
        elif (owner := self._owner_key()) is not None:
            return owner
        if self.menu_state in ("closed", "open") and self._last_capture_error is None:
            return None  # a live battle HUD (a failing capture leaves the last HUD state behind, so it is watched)
        return (
            "screen",
            self._nav.current_screen,
            self._nav.hold_reason,
            bool(self._scanner.queued),
            self._claim_queue[0] if self._claim_queue else None,
            self.foreground_blocker,
            self._last_capture_error is not None,  # one state while it fails, whichever error text (MuMu or ADB)
        )

    def _reset_stuck_watch(self) -> None:
        self._stuck_key: tuple[Any, ...] | None = None
        self._stuck_since = 0.0
        self.stuck_reason: str | None = None
        self._stuck_soft_cancelled: tuple[Any, ...] | None = None  # the owner a soft cancel already tried to end
        self._stuck_notified_at: float | None = None
        self._ocr_down_notified: tuple[float, float] | None = None  # (outage start, wall time of its last notice)
        self._ocr_probe_at = 0.0
        self._ocr_probe_thread: threading.Thread | None = None

    def _track_ocr_health(self) -> None:
        """Report screen reading (OCR) failing for OCR_DOWN_SEC, again every RENOTIFY_SEC, and its recovery; while it
        fails, start one background read every OCR_PROBE_SEC so it can clear. Never taps."""
        h = ocr.health()  # one consistent snapshot for the whole decision
        since = h.get("fail_since")
        if not h.get("failing") or since is None:
            if self._ocr_down_notified is not None:
                self.log("Screen reading (OCR) works again", event="ocr_recovered")
            self._ocr_down_notified = None
            return
        wall = time.time()
        if not self.running:
            return
        probe = self._ocr_probe_thread
        if wall - self._ocr_probe_at >= OCR_PROBE_SEC and (probe is None or not probe.is_alive()):
            self._ocr_probe_at = wall
            self._ocr_probe_thread = threading.Thread(target=ocr.probe, name="ocr-probe", daemon=True)
            self._ocr_probe_thread.start()
        if wall - float(since) < OCR_DOWN_SEC:
            return
        last = self._ocr_down_notified
        if last is not None and last[0] == since and wall - last[1] < RENOTIFY_SEC:
            return
        self._ocr_down_notified = (float(since), wall)
        msg = (
            f"Screen reading (OCR) has failed for {int((wall - float(since)) // 60)} min ({h.get('fails')} reads in a "
            f"row): {h.get('last_error')}. Routines wait; GAME STATS is still closed by its layout. If it persists, "
            "restart Tower Pilot."
        )
        self.log(msg, event="ocr_down", fails=h.get("fails"), error=h.get("last_error"))
        self._notify(msg)

    def _track_stuck(self, now: float) -> None:
        """Called once per tick, before anything else reads the screen (so a failing capture is watched too)."""
        key = self._progress_key()
        if key is None or key[0] == "screen":
            self._stuck_soft_cancelled = None  # no owner on the screen: the next one starts with a soft cancel
        if key != self._stuck_key:
            if self.stuck_reason is not None:
                self.log(f"No longer stuck: {self.stuck_reason}", event="stuck_cleared", reason=self.stuck_reason)
            self._stuck_key, self._stuck_since, self.stuck_reason = key, now, None
            self._stuck_notified_at = None
            return
        if key is None:
            return
        held = now - self._stuck_since
        deadline = {"screen": SCREEN_STUCK_SEC, "routine": ROUTINE_STUCK_SEC}.get(key[0], OWNER_STUCK_SEC)
        if held < deadline:
            return
        if key[0] == "screen":
            if self.stuck_reason is None:
                # The unidentified-screen hold already sent its one notice for this same state: report, no second toast
                same_hold = key[1] == "unknown" and not key[5] and not key[6] and self._unidentified_notified
                reason = _describe(key, self._nav.nav_state, self._last_capture_error)
                self._report_stuck(f"no progress for {int(held)}s: {reason}", key, action="none", toast=not same_hold)
                self._stuck_notified_at = now
            elif (
                self._flow_any_enabled(self._cfg.get("run_flow", {}))
                and now - (self._stuck_notified_at or self._stuck_since) >= RENOTIFY_SEC
            ):
                # Still the same state with Run Flow on: say so again, with how long (still no tap; rule 2 holds)
                self._stuck_notified_at = now
                reason = _describe(key, self._nav.nav_state, self._last_capture_error)
                msg = f"still no progress after {int(held // 60)} min: {reason}"
                self.log(f"Stuck: {msg}", event="stuck_renotified", reason=msg)
                self._notify(f"Tower Pilot is still stuck: {msg}")
            return
        owner = key[:2]  # the kind (and the routine's task): a new phase of the same owner is not a new owner
        hard = self._stuck_soft_cancelled == owner
        action = "hard_cancel" if hard else "soft_cancel"
        if self.stuck_reason is None:  # one report per unchanged key; a later hard cancel is only logged
            self._report_stuck(f"{_describe(key)} for {int(held)}s; {'hard' if hard else 'soft'} cancel", key, action=action)
        else:
            self.log(f"Stuck: {_describe(key)}; hard cancel", event="stuck_cancel", kind=key[0], action=action)
        self._stuck_since = now  # the cancel gets its own deadline
        self._cancel_owner(key, hard=hard, stall_reason=f"{_describe(key)} stalled for {int(held)}s")

    def _cancel_owner(self, key: tuple[Any, ...], *, hard: bool, stall_reason: str | None = None) -> None:
        """End the owner `key` names through its own cancel; a later cancel of the same owner is the hard one."""
        self._stuck_soft_cancelled = key[:2]
        if key[0] == "setup_test":
            self._setup_tester.cancel()
            self._clear_setup_test_run_state()
        elif key[0] == "routine":
            self._battle_menu.cancel(hard=hard, stall_reason=stall_reason)
        else:
            self._scanner.cancel(hard=hard)

    def stuck_cancelling(self) -> str | None:
        """The owner a soft cancel (the watch's or Unstick's) is still ending, else None; another Unstick forces it."""
        key = self._owner_key()
        if key is None or self._stuck_soft_cancelled != key[:2]:
            return None
        return _describe(key)

    def unstick(self, *, idle_only: bool = False) -> dict[str, Any]:
        """The person's Unstick control; see the module docstring. Refused when a tick holds the lock past
        UNSTICK_LOCK_SEC."""
        if not self._lock.acquire(timeout=UNSTICK_LOCK_SEC):
            return {  # no telemetry here: the hung tick may hold its lock too; /api/health reports the hung tick
                "outcome": "refused",
                "reason": "tick_hung",
                "message": f"A collector tick has held the lock for over {int(UNSTICK_LOCK_SEC)}s; see /api/health",
            }
        try:
            done: list[str] = []
            key = self._owner_key()
            if idle_only:
                # The Routines button is available before a stall. Recheck here in case work started
                # after the last dashboard poll. Only the stuck banner can interrupt another owner.
                if not self.running or self._stop_event.is_set():
                    return {"outcome": "refused", "reason": "off", "message": "Gem Harvesting is off"}
                if (key is not None or self._scanner.queued or self._claim_queue or self._user_touch_blocks_tap()
                        or self._nav.owns_screen() or self._nav.pending_start_ids):
                    return {"outcome": "refused", "reason": "busy", "message": "The game is in use. Try again when idle."}
            if key is not None:
                hard = self._user_touch_blocks_tap() or self._stuck_soft_cancelled == key[:2]
                self._cancel_owner(key, hard=hard)
                done.append(f"{'hard' if hard else 'soft'} cancel of {_describe(key)}")
            if self._scanner.queued and not self._scanner.running:
                self._scanner.cancel()
                done.append("queued scan dropped")
            if self._claim_queue:
                done.append(f"Claim all dropped ({', '.join(self._claim_queue)})")
                self._claim_queue.clear()
                self._claim_refused_since = None
            if not idle_only and self.release_user_hold():
                done.append("pause for your touches ended")
            if self._nav.hold_reason:
                done.append(f"hold {self._nav.hold_reason} released")
            if key is None:
                # No owner: an Event / Guild / Daily Missions / Battle History / Store screen (or a relic info box over
                # the Event screen) still up is left by the popup episode's verified OK / return bar taps
                if self.arm_unstick_escape(time.monotonic()):  # it taps only if such a screen is found
                    done.append("Checking GAME STATS and open menus.")
            self._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True)
            self._nav.last_scan = self._nav.cooldown_until = 0.0  # nav reads the screen again on the next tick
            self._stuck_key, self.stuck_reason = None, None  # the next tick starts a fresh watch
            self.log(f"Unstick: {'; '.join(done) or 'nothing held the screen'}", event="unstick", actions=done)
            return {"outcome": "done", "actions": done}
        finally:
            self._lock.release()

    def _report_stuck(self, reason: str, key: tuple[Any, ...], *, action: str, toast: bool = True) -> None:
        self.stuck_reason = reason
        self.log(f"Stuck: {reason}", event="stuck_detected", reason=reason, kind=key[0], action=action)
        if toast:
            self._notify(f"Tower Pilot looks stuck: {reason}")
