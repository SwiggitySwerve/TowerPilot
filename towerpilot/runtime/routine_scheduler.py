"""Routine, scan and Setup Test admission, availability and the auto schedule.

Moved verbatim from towerpilot/collector.py; every method keeps `self` and its attribute names.
"""
from __future__ import annotations

import dataclasses
import time
from typing import Any, Callable

import numpy as np

from towerpilot import detectors, ocr, owners, screens
from towerpilot.battle_menu import HOME_ENTRY_TASKS
from towerpilot.routines import registry as routine_registry
from towerpilot.scanner import validate_scope as validate_scan_scope

_HOME_AUTO_CHECK_SEC = 5.0
# A failed run (an abort: a claim the game never took, reads that kept failing) is retried this long after it, doubling
# for each failure in a row and never longer than the routine's interval, so a passing fault costs minutes, not hours
# (the owner, 2026-12-07)
_RETRY_AFTER_FAILURE_SEC = 10 * 60.0
# A Claim all head refused this long (another owner, not on Home, ...) is dropped with the rest of the batch
_CLAIM_GIVE_UP_SEC = 300.0

# Routine goal -> game context -> mechanism. The same goal uses different controls in battle (side
# menu) and on Home; a missing context means the goal cannot run there. Nothing ever leaves a live
# run (end round / pause / surrender) to reach another context. Event and Guild open from the Home
# rail, Daily Quests from the Home MISSIONS n/8 button, Battle History from the Home right-rail
# History icon and Store Gift from the bottom-bar Store tab ("home_menu").
ROUTINE_PATHS: dict[str, dict[str, str]] = routine_registry.routine_paths()

_ROUTINE_REFUSALS: dict[str, str] = {
    "harvesting_off": "Turn Gem Harvesting ON before running a routine",
    "setup_test_active": "Cannot run a routine while a Setup Test is active",
    "routine_active": "Another Battle Menu routine is already running",
    "scan_running": "An inventory scan is already running",
    "battle_only": "{label} runs only from the battle side menu; start it during a live battle",
    "not_home": "{label} runs off-battle only from the Home screen; open Home and try again",
    "nav_owns_screen": "Cannot start {label} while Run Flow is navigating; try again in a moment",
    "home_ad_pending": "Cannot start {label} while the Home Ad Gem is being collected; try again in a moment",
    "user_active": "Paused while you are using the game; {label} can run once the battle or Home is back",
}


_SCAN_REFUSALS: dict[str, str] = {
    "harvesting_off": "Turn Gem Harvesting ON before starting an inventory scan",
    "setup_test_active": "Cannot start an inventory scan while a Setup Test is active",
    "routine_active": "Cannot start an inventory scan while a Battle Menu routine is active",
}

_SETUP_TEST_REFUSALS: dict[str, str] = {
    "harvesting_off": "Turn Gem Harvesting ON before running a setup test",
    "setup_test_active": "A Setup Test is already active",
    "routine_active": "Cannot start a setup test while a Battle Menu routine is active",
    "scan_running": "Cannot start a setup test while an inventory scan is running",
    "scan_queued": "Cannot start a setup test while an inventory scan is queued",
}


class RoutineSchedulerMixin:
    """Routine, scan and Setup Test admission, availability and the auto schedule."""

    def _owner_snapshot(self, *, battle_live: bool | None = None) -> owners.OwnerSnapshot:
        """Who holds the screen and the facts every admission path reads; `battle_live` overrides the tick's own flag."""
        return owners.OwnerSnapshot(
            running=self.running,
            setup_test_active=self._setup_tester.owns_screen(),
            routine_active=self._battle_menu.owns_screen(),
            scan_running=self._scanner.owns_screen(),
            scan_queued=self._scanner.queued,
            nav_owns_screen=self._nav.owns_screen(),
            home_ad_pending=self._home_ad_due_at is not None or self._home_ad_verify_at is not None,
            battle_live=self.battle_live if battle_live is None else battle_live,
            tournament=self._battle_is_tournament,
            ad_pending=self.ad_pending_due_at is not None,
        )

    def cancel_battle_menu(self) -> dict[str, Any]:
        with self._lock:
            self._claim_queue.clear()
            return self._attach_history_meta(self._battle_menu.cancel())

    def _fresh_frame(self) -> np.ndarray | None:
        """One age-checked frame for a routine decision and the scan admission that follows it."""
        try:
            frame, _backend = self._frames.latest_or_grab(max_age_sec=1.5)
        except Exception:
            return None
        return frame

    def _routine_decision(
        self, task: str, on_battle_hud: bool, on_home: Callable[[], bool] | None = None
    ) -> dict[str, Any]:
        """Which path `task` takes given whether the battle HUD is on screen (no input).

        `on_home` decides Home eligibility for a `home_menu` path; it runs only when that is the last question.
        """
        paths = ROUTINE_PATHS.get(task)
        if paths is None:
            raise ValueError(f"task must be one of {tuple(ROUTINE_PATHS)}")
        context = "battle" if on_battle_hud else "off_battle"
        via = paths.get("battle") if context == "battle" else paths.get("home")
        # A Home-menu routine off-battle also waits for the navigator and the Home Ad Gem (one owner at a time)
        request = "manual_routine_home" if via == "home_menu" and context == "off_battle" else "manual_routine"
        # Every owner refusal is a key of _ROUTINE_REFUSALS (tests/test_owner_wiring.py checks it against the table)
        reason = "user_active" if self._user_touch_blocks_tap() else owners.screen_free(self._owner_snapshot(), request)
        if reason is None:
            if via is None:
                reason = "battle_only"
            elif via == "home_menu" and on_home is not None and not on_home():
                reason = "not_home"  # off-battle is not proof of Home (GAME STATS, popups, Cards/Modules)
        message = None
        if reason is not None:
            message = _ROUTINE_REFUSALS[reason].format(label=routine_registry.by_id(task).label)
        return {"context": context, "via": via, "available": reason is None, "reason": reason, "message": message}

    def request_routine(self, task: str, *, trigger: str = "manual", resync: bool = False) -> dict[str, Any]:
        """Run `task` by the path that fits where the game is now; never leave a live run to get elsewhere.
        `resync` (Battle History only) replaces the stored history with the game's whole list."""
        if resync and task != "history":
            raise ValueError("resync applies to Battle History only")
        with self._lock:
            frame = self._fresh_frame()
            on_hud = frame is not None and detectors.menu_toggle_visible(frame)
            # The same Home decision as status, made fresh on this frame before any input
            dec = {"task": task, **self._routine_decision(task, on_hud, lambda: frame is not None and self._home_confirmed(frame))}
            label = routine_registry.by_id(task).label
            if dec["reason"] is not None:
                return {**dec, "outcome": "refused"}
            if dec["via"] == "battle_menu":
                self._battle_menu.start(task, battle_live=True, trigger=trigger, resync=resync)
                return {**dec, "outcome": "started", "message": f"Started {label} (battle side menu)"}
            if dec["via"] == "home_menu":
                self._battle_menu.start(task, battle_live=False, trigger=trigger, entry="home", resync=resync)
                return {**dec, "outcome": "started", "message": f"Started {label} (Home)"}
            scan = self._queue_scan_until_home(task, frame)
            if scan["running"]:
                return {**dec, "outcome": "started", "message": f"Started {label} scan from Home"}
            return {
                **dec,
                "outcome": "queued",
                "reason": "waiting_for_home",
                "message": f"{label} scan queued; it starts once the Home screen is confirmed",
            }

    def request_claim_all(self) -> dict[str, Any]:
        """Queue the reward routines; each one starts through request_routine, one at a time."""
        with self._lock:
            tasks = list(routine_registry.reward_ids())
            if not self.running:
                return {
                    "outcome": "refused", "tasks": tasks, "reason": "harvesting_off",
                    "message": _ROUTINE_REFUSALS["harvesting_off"],
                }
            if self._user_touch_blocks_tap():
                return {
                    "outcome": "refused", "tasks": tasks, "reason": "user_active",
                    "message": "Paused while you are using the game; Claim all can run once the battle or Home is back",
                }
            if self.claim_all_active():
                return {
                    "outcome": "refused", "tasks": tasks, "reason": "claim_all_active",
                    "message": "Claim all is already running",
                }
            self._claim_queue = list(tasks)
            self._claim_next_try_at = 0.0
            self._claim_refused_since = None
            self._step_claim_queue(time.monotonic())
            return {"outcome": "queued", "tasks": tasks, "reason": None, "message": "Claim all queued"}

    def claim_all_active(self) -> bool:
        """A Claim all batch runs until its queue is empty and the routine it started last has finished."""
        stopped = self._user_routine is not None and self._user_routine[1] == "claim_all"  # by the person's touch
        return (
            bool(self._claim_queue) or stopped
            or (self._battle_menu.owns_screen() and self._battle_menu.trigger == "claim_all")
        )

    def _step_claim_queue(self, now: float) -> None:
        """Press Run for the head of the claim-all queue; a transient refusal keeps it and retries later, for up to
        _CLAIM_GIVE_UP_SEC, after which the batch is dropped and reported."""
        if not self._claim_queue or now < self._claim_next_try_at:
            return
        head = self._claim_queue[0]
        if ocr.failing():  # a routine that cannot read its screen only strands an overlay: wait, like any refusal
            res: dict[str, Any] = {"outcome": "refused", "reason": "ocr_failing", "message": "Screen reading (OCR) is failing"}
        else:
            res = self.request_routine(head, trigger="claim_all")
        if res["outcome"] in ("started", "queued") or res.get("reason") == "battle_only":
            self._claim_queue.pop(0)
            self._claim_refused_since = None  # the next head gets its own clock
        elif res.get("reason") == "harvesting_off":
            self._claim_queue.clear()
            self._claim_refused_since = None
        else:
            if self._claim_refused_since is None:
                self._claim_refused_since = now
            self._claim_last_refusal = res.get("reason") or res.get("message")
            self._claim_next_try_at = now + _HOME_AUTO_CHECK_SEC

    def _expire_claim_queue(self, now: float) -> None:
        """Drop the batch once its head has been refused for _CLAIM_GIVE_UP_SEC; checked on every collector tick."""
        since = self._claim_refused_since
        if self._user_hold_since is not None:
            return  # the person is using the game: the batch waits, and its clock starts again after
        if not self._claim_queue or since is None or now - since < _CLAIM_GIVE_UP_SEC:
            return
        head, waited = self._claim_queue[0], int(now - since)
        reason = self._claim_last_refusal
        dropped = list(self._claim_queue)
        self._claim_queue.clear()
        self._claim_refused_since = None
        self.log(
            f"Claim all gave up: {head} refused for {waited}s ({reason}); dropped {', '.join(dropped)}",
            event="claim_all_gave_up",
            task=head,
            reason=reason,
            dropped=dropped,
        )
        self._notify(f"Claim all gave up: {head} could not start for {waited // 60} min ({reason})")

    @staticmethod
    def _home_read(frame: np.ndarray) -> bool | None:
        """Home eligibility for the Home rail routines, shared by status, manual runs and auto runs.
        None when the read itself failed (OCR timeout or error): no answer, not a "no"."""
        try:
            return screens.identify(frame).name == "home"
        except Exception:
            return None

    @classmethod
    def _home_confirmed(cls, frame: np.ndarray) -> bool:
        return bool(cls._home_read(frame))

    def routine_availability(self) -> dict[str, dict[str, Any]]:
        """Advisory per-task availability from the latest preview (a run request re-decides on a fresh frame)."""
        with self._lock:
            preview = getattr(self._frames, "last_frame", None)
            on_hud = preview is not None and detectors.menu_toggle_visible(preview)
            # Answered once per preview frame (the frame object is held, so `is` cannot alias)
            home = self._avail_home if preview is not None and preview is self._avail_home_frame else None
            needed: list[bool] = []
            decisions = {task: self._routine_decision(task, on_hud, lambda: needed.append(True) or bool(home)) for task in ROUTINE_PATHS}
            if not needed or home is not None or preview is None:
                return decisions
        # identify() is OCR: run it without the collector lock, and acquire the warm OCR lock non-blockingly so /api/status never contends.
        with ocr.nonblocking_lock():
            home = self._home_read(preview)
        with self._lock:
            # Never cache a failed read, and keep the first good answer another request stored for this frame
            if home is not None and preview is not self._avail_home_frame:
                self._avail_home, self._avail_home_frame = home, preview
            elif home is None and preview is self._avail_home_frame:
                home = self._avail_home  # this read failed, but another request answered this same frame
            return {task: self._routine_decision(task, on_hud, lambda: bool(home)) for task in ROUTINE_PATHS}

    def _queue_scan_until_home(
        self, scope: str, frame: np.ndarray | None, *, allow_paused_run: bool = False
    ) -> dict[str, Any]:
        """Off-battle is not proof of Home (popups, run-end stats): queue, then start only if `frame` confirms it."""
        self._scanner.request_scan(scope=scope, battle_live=True, queue_if_battle=True, allow_paused_run=allow_paused_run)
        if frame is not None and not self._nav.prize_claim_pending:  # a sent prize CLAIM's result is read first
            self._scanner.try_start_from_frame(frame, time.monotonic())
        return self._scanner.status()

    def request_scan(
        self,
        *,
        scope: str = "all",
        queue_if_battle: bool = True,
        require_running: bool = True,
        allow_paused_run: bool = False,
    ) -> dict[str, Any]:
        """`allow_paused_run`: the user opted in to scanning while Home shows RESUME (run left via Go Home)."""
        with self._lock:
            if self._user_touch_blocks_tap():
                raise RuntimeError("Paused while you are using the game; start the scan once the battle or Home is back")
            snap = self._owner_snapshot()
            if not require_running:
                snap = dataclasses.replace(snap, running=True)
            refusal = owners.screen_free(snap, "scan")
            if refusal is not None:
                raise RuntimeError(_SCAN_REFUSALS.get(refusal, f"Cannot start an inventory scan now ({refusal})"))
            validate_scan_scope(scope)
            frame = self._fresh_frame()
            if frame is not None and detectors.menu_toggle_visible(frame):
                return self._scanner.request_scan(
                    scope=scope, battle_live=True, queue_if_battle=queue_if_battle, allow_paused_run=allow_paused_run
                )
            if queue_if_battle:
                return self._queue_scan_until_home(scope, frame, allow_paused_run=allow_paused_run)
            # No queueing: start only on a confirmed Home, and refuse without touching scan state otherwise
            if self._scanner.queued:
                raise RuntimeError("A scan is already queued for the Home screen")
            if not self._scanner.running and (
                frame is None or not self._scanner.home_confirmed(frame, allow_paused_run=allow_paused_run)
            ):
                raise RuntimeError("Home screen not confirmed; open Home or allow the scan to queue")
            return self._scanner.request_scan(scope=scope, battle_live=False, allow_paused_run=allow_paused_run)

    def cancel_scan(self) -> dict[str, Any]:
        with self._lock:
            return self._scanner.cancel()

    def setup_test_status(self) -> dict[str, Any]:
        with self._lock:
            return self._setup_tester.status()

    def request_setup_test(
        self,
        *,
        action: str = "start",
        max_wave: int = 50,
        profile_id: str | None = None,
        require_running: bool = True,
    ) -> dict[str, Any]:
        with self._lock:
            if action == "cancel":
                return self._setup_tester.cancel()
            if action not in ("start", "surrender"):
                raise ValueError("action must be 'start', 'surrender', or 'cancel'")
            # Validate max_wave & profile_id BEFORE mutating any profile or state
            self._setup_tester.validate_max_wave(max_wave)
            if self._user_touch_blocks_tap():
                raise RuntimeError("Paused while you are using the game; run the setup test once the battle is back")
            snap = self._owner_snapshot()
            if not require_running:
                snap = dataclasses.replace(snap, running=True)
            refusal = owners.screen_free(snap, "setup_test")
            if refusal in _SETUP_TEST_REFUSALS:
                raise RuntimeError(_SETUP_TEST_REFUSALS[refusal])
            battle_live = self._effective_battle_live()
            # Decide again on the effective battle state the Setup Test itself will use
            refusal = owners.screen_free(dataclasses.replace(snap, battle_live=battle_live), "setup_test")
            # a "tournament" refusal is raised by the Setup Test itself, with its own wave guard
            if refusal not in (None, "tournament"):
                raise RuntimeError(f"Cannot start a setup test now ({refusal})")
            if action == "surrender":
                return self._setup_tester.start_surrender(
                    battle_live=battle_live,
                    current_wave=self.current_wave,
                    is_tournament=self._battle_is_tournament,
                    max_wave=max_wave,
                )
            if profile_id is not None and self._profile_store.get(profile_id) is None:
                raise KeyError(f"Unknown profile: {profile_id}")
            st = self._setup_tester.start_iteration(
                battle_live=battle_live,
                current_wave=self.current_wave,
                is_tournament=self._battle_is_tournament,
                max_wave=max_wave,
            )
            if profile_id:
                self._profile_store.queue_next(profile_id)
            return st

    def _routines_cfg(self) -> dict[str, Any]:
        raw = self._cfg.get("routines")
        return raw if isinstance(raw, dict) else {}

    def _auto_schedule(self) -> tuple[tuple[str, bool, float], ...]:
        """(task, auto enabled, interval sec) in priority order; shared by the battle and Home auto steps."""
        rcfg = self._routines_cfg()
        return tuple(
            (
                spec.id,
                bool(rcfg.get(spec.auto.flag_key, False)),
                max(5, int(rcfg.get(spec.auto.interval_key, spec.auto.default_interval_min) or spec.auto.default_interval_min)) * 60.0,
            )
            for spec in routine_registry.auto_specs()
        )

    def _step_home_auto_routines(self, frame: np.ndarray, now: float) -> None:
        """Auto Home-entry routines while the player sits idle on a confirmed Home and nothing else owns the screen."""
        if owners.screen_free(self._owner_snapshot(), "auto_routine_home") is not None or now < self._home_auto_check_at:
            return

        def on_home() -> bool:
            self._home_auto_check_at = now + _HOME_AUTO_CHECK_SEC  # identify() is OCR: not every tick off Home
            return self._home_confirmed(frame)

        self._start_due_auto_routine(now, entry="home", admit=on_home)

    def _step_auto_routines(self, now: float) -> None:
        """Periodically trigger auto-enabled Battle Menu routines when battle is live and calm."""
        if owners.screen_free(self._owner_snapshot(), "auto_routine_battle") is not None:
            return
        self._start_due_auto_routine(now, entry="battle")

    def _start_due_auto_routine(self, now: float, *, entry: str, admit: Callable[[], bool] | None = None) -> None:
        """Start the first due auto routine this context can run; `admit` is checked only once one is due. None starts
        while screen reading (OCR) is failing: a routine that cannot read its screen leaves an overlay over the run
        (live 2026-12-04 00:49); they stay due."""
        if ocr.failing():
            return
        for task, enabled, interval_sec in self._auto_schedule():
            if not enabled or (entry == "home" and task not in HOME_ENTRY_TASKS):
                continue
            if now < self._auto_routine_next_at[task]:
                continue
            if admit is not None and not admit():
                return  # stays due
            try:
                self._battle_menu.start(task, battle_live=(entry == "battle"), trigger="auto", entry=entry)
                # Until it finishes, the start is the anchor (a run cancelled before its finish records none)
                self._auto_routine_next_at[task] = now + self._auto_wait_sec(task, interval_sec)
                self._auto_routine_anchor[task] = now
            except Exception:
                # Back off briefly instead of consuming the full 30-60 min schedule
                self._auto_routine_next_at[task] = now + 30.0
                self._auto_routine_anchor[task] = None
            return

    def _on_routine_finished(self, task: str, at: float, ok: bool) -> None:
        """The engine finished (ok) or aborted a routine (an auto, manual or Claim all run): an auto routine waits from
        that finish, its interval or a failure's retry wait (the owner, 2026-12-07). Runs inside the engine's step, on
        the collector tick."""
        if task not in self._auto_routine_anchor:
            return  # no auto schedule (Card and Module Inventory)
        self._auto_routine_failures[task] = 0 if ok else self._auto_routine_failures.get(task, 0) + 1
        intervals = {t: interval_sec for t, _enabled, interval_sec in self._auto_schedule()}
        self._auto_routine_anchor[task] = at
        self._auto_routine_next_at[task] = at + self._auto_wait_sec(task, intervals[task])

    def _auto_wait_sec(self, task: str, interval_sec: float) -> float:
        """How long after its last finish an auto routine runs again: its interval, or sooner after failures."""
        fails = self._auto_routine_failures.get(task, 0)
        if fails == 0:
            return interval_sec
        return min(interval_sec, _RETRY_AFTER_FAILURE_SEC * 2 ** min(fails - 1, 10))
