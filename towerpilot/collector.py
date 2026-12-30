"""Minimal background gem collector supporting OCR/vision detection or timer mode.

Taps Ad Gems and Floating Gems during verified battles and the Home rail Ad Gem as a
verified menu tap (one harvest entry point; the screen picks the routine), and delegates all
off-battle navigation (GAME STATS -> HOME/RETRY, Home -> Cards/Modules/Tier/BATTLE/RESUME)
to `towerpilot.nav.MenuNavigator`. Never surrenders or cancels an active run.
"""
from __future__ import annotations

import functools
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

from towerpilot import detectors, run_rules
from towerpilot.app_updater import AppUpdater
from towerpilot.battle_menu import BattleHistoryStore, BattleMenuRoutine
from towerpilot.capture import FrameSource
from towerpilot.input import Tapper
from towerpilot.known_screens import OFF_BATTLE_SCREENS
from towerpilot.loadouts import AccountStore
from towerpilot.enums import NAV_STATE_CONFIRMING_BATTLE, HoldReason
from towerpilot.nav import MenuNavigator, VerifiedTapContext, _flow_any_enabled as _nav_flow_any_enabled
from towerpilot.profiles import ProfileStore
from towerpilot.routines import registry as routine_registry
from towerpilot.scanner import InventoryScanner
from towerpilot.setup_test import SetupTester
from towerpilot.telemetry import RUN_END_EVENTS, Telemetry, recover_open_run
from towerpilot.runtime.harvest import HarvestMixin
from towerpilot.runtime.popup_escape import PopupEscapeMixin
from towerpilot.runtime.memory_stores import _MemoryAccountStore, _MemoryBattleHistoryStore, _MemoryProfileStore
from towerpilot.runtime.routine_scheduler import ROUTINE_PATHS, RoutineSchedulerMixin, _ROUTINE_REFUSALS  # noqa: F401  (re-exported)
from towerpilot.runtime.run_observer import RunObserverMixin
from towerpilot.runtime.status import StatusMixin
from towerpilot.runtime.stuck_watch import StuckWatchMixin
from towerpilot.runtime.tap_gates import TapGatesMixin
from towerpilot.runtime.touch_watch import TouchWatch
from towerpilot.runtime.user_hold import UserHoldMixin
from towerpilot.runtime.harvest import _FAILURE_BACKOFF_SEC, _SCAN_ERROR_LOG_EVERY_SEC
from towerpilot.error_throttle import ErrorLogThrottle

_TAP_MAX_PER_SEC = 3.0
_AD_DELAY_SEC = (2.0, 6.0)
_FG_TAPS_PER_BURST = 3
_FLOW_SCAN_INTERVAL_SEC = 3.0
_FLOW_COOLDOWN_SEC = 15.0
_FLOW_DELAY_SEC = (2.0, 4.0)
_HOME_START_DELAY_SEC = 30.0  # the owner, 2026-12-06: start the next battle about 30 s after Home is seen
_WAVE_SCAN_INTERVAL_SEC = 5.0
# One tick normally takes well under 10 s (OCR reads time out at 2.5 s); a minute in one tick means it is blocked
TICK_HUNG_SEC = 60.0
_STOP_JOIN_SEC = 3.0
_LEGACY_POLICY_HOLDS = HoldReason.POLICY


class GemCollector(
    TapGatesMixin, HarvestMixin, PopupEscapeMixin, RoutineSchedulerMixin, RunObserverMixin, StatusMixin, StuckWatchMixin,
    UserHoldMixin,
):
    """Owns the background gem-collection thread, timers, detection state, and telemetry."""

    def __init__(
        self,
        frame_source: FrameSource,
        cfg: dict[str, Any],
        *,
        tapper: Tapper | None = None,
        rng: random.Random | None = None,
        ad_delay_sec: tuple[float, float] = _AD_DELAY_SEC,
        fg_taps_per_burst: int = _FG_TAPS_PER_BURST,
        max_taps_per_sec: float = _TAP_MAX_PER_SEC,
        flow_delay_sec: tuple[float, float] = _FLOW_DELAY_SEC,
        home_start_delay_sec: float | None = None,
        wave_scan_interval_sec: float = _WAVE_SCAN_INTERVAL_SEC,
        event_log_path: Path | None = None,
        now_local_fn: Callable[[], datetime] | None = None,
        on_notify: Callable[[str, str], None] | None = None,
        profile_store: ProfileStore | None = None,
        telemetry: Telemetry | None = None,
        account_store: AccountStore | None = None,
        history_store: BattleHistoryStore | None = None,
        scan_step_delay_sec: tuple[float, float] = (0.6, 1.0),
        touch_watch: TouchWatch | None = None,
    ) -> None:
        self._frames = frame_source
        self._cfg = cfg
        self._tapper = tapper or Tapper()
        self._rng = rng or random.Random()
        self._ad_delay_sec = ad_delay_sec
        self._fg_taps_per_burst = fg_taps_per_burst
        self._max_taps_per_sec = max_taps_per_sec
        self._flow_delay_sec = flow_delay_sec
        self._wave_scan_interval_sec = wave_scan_interval_sec
        self._event_log_path = event_log_path
        self._now_local_fn = now_local_fn or datetime.now
        self._on_notify = on_notify

        self._lock = threading.RLock()
        self._stop_event = threading.Event()
        # Lifecycle lock, never held across a tick: start() publishes `running` and its started thread under it, and
        # stop() reads them and signals under it, so a stop never sees a half-started loop
        self._life_lock = threading.Lock()
        self._shut_down = False  # set under _life_lock by the final stop: no later start() runs a loop
        self._thread: threading.Thread | None = None
        # Written by the loop outside the lock, so heartbeat() can tell a hung tick from a busy one without waiting
        self._tick_started_at: float | None = None
        self._tick_done_at: float | None = None

        self.running = False

        # Telemetry & modular profile store
        self._telemetry = telemetry if telemetry is not None else Telemetry(event_log_path=event_log_path)
        self._profile_store = profile_store if profile_store is not None else _MemoryProfileStore(cfg)
        snap = self._profile_store.snapshot()
        active_prof = self._profile_store.get(snap.get("active_id"))
        if active_prof is not None:
            self._telemetry.set_profile(active_prof["id"], active_prof["name"])

        # Live battle observation & freeze-watch state
        self.battle_live = False
        self.menu_state = "unknown"
        self.foreground_blocker: str | None = None
        self._reset_tap_path()
        self._last_battle_state: tuple[bool, str] | None = None
        self._last_capture_error: str | None = None
        now_mono = time.monotonic()
        recovered = recover_open_run(event_log_path)
        self._run_started_at: float | None = recovered["started_at"] if recovered else None
        self._run_start_exact: bool = bool(recovered["exact"]) if recovered else False
        if recovered and recovered.get("iteration_id"):
            self._telemetry.resume_iteration(recovered["iteration_id"])
        self._saw_non_battle: bool = False
        # A known info popup a stray tap opened over the battle (runtime/popup_escape.py)
        self._popup_watch_from: float | None = None
        self._popup_next_check_at: float = 0.0
        self._popup_taps: int = 0
        self._popup_last_hud: bool = False
        self._popup_notified: bool = False
        self._popup_seen: bool = False  # the last read recognised a popup or overlay
        self._popup_verify_only: bool = False  # a Home episode nav saw end after a tap: no more taps, only the Home read
        self._unstick_escape: bool = False  # the person's Unstick armed the episode for whichever overlay is up
        self._unidentified_since: float | None = None
        self._unidentified_notified: bool = False
        self.current_wave: int | None = None
        self.current_tier: int | None = recovered["tier"] if recovered else None
        self._wave_last_scan: float = now_mono
        self._wave_fresh_pending: bool = False  # next wave scan must read an uncached ADB frame
        self._wave_changed_at: float = now_mono
        self._hud_meta_last_scan: float = now_mono
        self._run_start_coins: float | None = None
        self._run_start_coins_at: float | None = None
        self._low_coins_streak: int = 0
        self._high_coins_streak: int = 0
        self._coins_rebased_low: bool = False
        self._pending_coin_val: float | None = None
        self.current_coins: float | None = None
        self.current_coins_raw: str | None = None
        self.live_coins_per_hour: float | None = None
        self.live_coins_per_hour_fmt: str | None = None
        self._battle_is_tournament: bool = False
        self.frozen: bool = False
        self._freeze_notified: bool = False

        # Ad Gem routine state
        self.ad_last_scan = 0.0
        self._ad_scan_errors = ErrorLogThrottle(_SCAN_ERROR_LOG_EVERY_SEC)
        self.ad_cooldown_until = 0.0
        self.ad_next_timer_at = 0.0
        self.ad_pending_due_at: float | None = None
        self.ad_visible_hit: detectors.AdGemHit | None = None
        self.ad_status = "stopped" if cfg["ad_gems"]["enabled"] else "off"
        self.ad_count = 0
        # Home-screen Ad Gem (same goal, Home rail button, menu-tap rules)
        self._home_ad_due_at: float | None = None
        self._home_ad_verify_at: float | None = None

        # Floating Gem routine state
        self.fg_last_scan = 0.0
        self.fg_cooldown_until = 0.0
        self.fg_next_timer_at = 0.0
        self.fg_status = "stopped" if cfg["floating_gems"]["enabled"] else "off"
        self.fg_count = 0
        self._reset_fg_check()

        # Out-of-battle navigation state machine
        self._stats_logged_for_run = False
        nav_ctx = VerifiedTapContext(
            grab_verified_frame=self._grab_verified_frame,
            check_foreground=self._check_foreground,
            tap=functools.partial(self._dispatch_menu_tap, raise_if_sent=True),
            log=self.log,
            notify=self._notify,
            stop_event=self._stop_event,
            rng=self._rng,
            now_local_fn=self._now_local_fn,
            delay_sec=flow_delay_sec,
            home_start_delay_sec=_HOME_START_DELAY_SEC if home_start_delay_sec is None else home_start_delay_sec,
            scan_interval_sec=_FLOW_SCAN_INTERVAL_SEC,
            cooldown_sec=_FLOW_COOLDOWN_SEC,
            failure_backoff_sec=_FAILURE_BACKOFF_SEC,
            paused=lambda: self._user_touch_blocks_tap(),
            start_app_update=lambda confirm: self._updater.start(confirm),
        )
        self._updater = AppUpdater(
            serial=lambda: self._cfg["adb"]["serial"],
            grab_frame=self._grab_verified_frame,
            tap=functools.partial(self._dispatch_menu_tap, raise_if_sent=True),
            log=self.log,
            notify=self._notify,
            halted=lambda: self._stop_event.is_set() or self._user_touch_blocks_tap(),
        )
        self._nav = MenuNavigator(nav_ctx)
        flow_cfg = cfg.get("run_flow", {})
        self._nav.nav_state = "stopped" if self._flow_any_enabled(flow_cfg) else "off"

        # Automated off-battle inventory scanner (0 extra threads, stepped in step_once)
        self._account_store = account_store if account_store is not None else _MemoryAccountStore()
        self._scanner = InventoryScanner(
            grab_verified_frame=self._grab_verified_frame,
            check_foreground=self._check_foreground,
            tap=self._dispatch_menu_tap,
            swipe=self._dispatch_menu_swipe,
            log=self.log,
            notify=self._notify,
            stop_event=self._stop_event,
            account_store=self._account_store,
            rng=self._rng,
            step_delay_sec=scan_step_delay_sec,
        )

        # Explicit user-triggered low-wave setup test / surrender controller (0 extra threads)
        self._setup_tester = SetupTester(
            grab_verified_frame=self._grab_verified_frame,
            check_foreground=self._check_foreground,
            tap=self._dispatch_menu_tap,
            log=self.log,
            notify=self._notify,
            stop_event=self._stop_event,
        )

        # In-battle Side Menu routine controller & Battle History store (0 extra threads)
        self._history_store = history_store if history_store is not None else _MemoryBattleHistoryStore()
        self._battle_menu = BattleMenuRoutine(
            grab_verified_frame=self._grab_verified_frame,
            check_foreground=self._check_foreground,
            tap=functools.partial(self._dispatch_menu_tap, raise_if_sent=True),  # _safe_tap records a possible send
            swipe=self._dispatch_menu_swipe,
            log=self.log,
            history_store=self._history_store,
            account_store=self._account_store,
            notify=self._notify,
            on_finish=self._on_routine_finished,
            stop_event=self._stop_event,
            user_interrupted=self._user_touch_blocks_tap,
        )
        self._auto_routine_next_at: dict[str, float] = {
            task: now_mono + delay for task, delay in routine_registry.first_delays().items()
        }
        # The start or finish each auto routine waits its interval from (an interval change re-times from it); None
        # while a fixed wait is in charge: startup, auto switched on, a refused start
        self._auto_routine_anchor: dict[str, float | None] = dict.fromkeys(self._auto_routine_next_at)
        self._auto_routine_failures: dict[str, int] = {}  # failed runs in a row, per routine: a sooner retry
        self._home_auto_check_at: float = 0.0
        self._claim_queue: list[str] = []
        self._claim_next_try_at: float = 0.0
        self._claim_refused_since: float | None = None  # when the Claim all head was first refused
        self._claim_last_refusal: str | None = None
        self._reset_stuck_watch()
        # The person's own touches on the game (runtime/touch_watch.py): read only while Harvesting is ON
        self._touch_watch = touch_watch if touch_watch is not None else TouchWatch(lambda: self._cfg["adb"]["serial"], self.log)
        self._reset_user_hold()
        self._avail_home: bool = False
        self._avail_home_frame: np.ndarray | None = None

        self._reset_timers(now_mono)

    @property
    def telemetry(self) -> Telemetry:
        return self._telemetry

    @property
    def profile_store(self) -> ProfileStore:
        return self._profile_store

    @property
    def account_store(self) -> AccountStore:
        return self._account_store

    @property
    def history_store(self) -> BattleHistoryStore:
        return self._history_store

    @property
    def battle_menu(self) -> BattleMenuRoutine:
        return self._battle_menu

    def is_battle_live(self) -> bool:
        with self._lock:
            return self._effective_battle_live()

    @property
    def nav_lock(self) -> threading.RLock:
        """Held by every collector tick; hold it to change the profile slot between ticks, never mid-tick."""
        return self._lock

    @property
    def navigator(self) -> MenuNavigator:
        return self._nav

    @property
    def scanner(self) -> InventoryScanner:
        return self._scanner

    def set_notifier(self, fn: Callable[[str, str], None] | None) -> None:
        self._on_notify = fn  # one attribute write: no lock, so the tray can detach while a tick is blocked

    def _notify(self, message: str, title: str = "Tower Pilot") -> None:
        fn = self._on_notify
        if callable(fn):
            try:
                fn(message, title)
            except Exception:
                pass

    _flow_any_enabled = staticmethod(_nav_flow_any_enabled)

    def _rules_cfg(self) -> dict[str, Any]:
        raw = self._cfg.get("run_rules")
        return raw if isinstance(raw, dict) else {}

    def log(self, msg: str, *, event: str = "info", **data: Any) -> None:
        self._telemetry.log(msg, event=event, **data)
        if event in RUN_END_EVENTS:  # a run is over: its start (recovered or first HUD) is never the next run's
            self._run_started_at, self._run_start_exact = None, False
            if self._cfg.get("routines", {}).get("auto_sync_history"):
                # The owner, 2026-12-09: Battle History synced after each run end too (its exact duration, cells and
                # coins/hr for the ledger), through the auto run's own admission
                self._auto_routine_next_at["history"] = time.monotonic()
                self._auto_routine_anchor["history"] = None

    def reconfigure(self, cfg: dict[str, Any]) -> None:
        with self._lock:
            old_mode = self._cfg["mode"]
            old_ad = self._cfg["ad_gems"]
            old_fg = self._cfg["floating_gems"]
            old_flow = self._cfg.get("run_flow")
            old_rules = self._cfg.get("run_rules")
            old_routines = self._cfg.get("routines") or {}
            self._cfg = cfg
            now = time.monotonic()

            new_routines = cfg.get("routines") or {}
            intervals = {task: interval_sec for task, _enabled, interval_sec in self._auto_schedule()}
            for spec in routine_registry.auto_specs():
                key, task = spec.auto.flag_key, spec.id
                anchor = self._auto_routine_anchor[task]
                if new_routines.get(key) and not old_routines.get(key):
                    self._auto_routine_next_at[task] = now + 2.0
                    self._auto_routine_anchor[task] = None
                elif anchor is not None:  # a new interval counts from the same start or finish
                    self._auto_routine_next_at[task] = anchor + self._auto_wait_sec(task, intervals[task])

            if cfg["mode"] != old_mode:
                self.ad_pending_due_at = None
                self.ad_visible_hit = None
                if cfg["mode"] == "timer":
                    self._reset_timers(now)
                self.log(
                    f"Mode switched to {cfg['mode'].upper()}",
                    event="mode_changed",
                    mode=cfg["mode"],
                )

            if (
                float(cfg["ad_gems"]["timer_interval_sec"]) != float(old_ad["timer_interval_sec"])
                or (cfg["ad_gems"]["enabled"] and not old_ad["enabled"])
            ):
                self.ad_next_timer_at = now + float(cfg["ad_gems"]["timer_interval_sec"])
            if not cfg["ad_gems"]["enabled"]:
                self.ad_pending_due_at = None
                self.ad_visible_hit = None
                self.ad_status = "off"
            elif not self.running:
                self.ad_status = "stopped"

            if (
                float(cfg["floating_gems"]["timer_interval_sec"]) != float(old_fg["timer_interval_sec"])
                or (cfg["floating_gems"]["enabled"] and not old_fg["enabled"])
            ):
                self.fg_next_timer_at = now + float(cfg["floating_gems"]["timer_interval_sec"])
            if not cfg["floating_gems"]["enabled"]:
                self.fg_status = "off"
            elif not self.running:
                self.fg_status = "stopped"

            flow_cfg = cfg.get("run_flow", {})
            flow_or_rules_changed = (flow_cfg != old_flow) or (cfg.get("run_rules") != old_rules)
            is_legacy_hold = self._nav.hold_reason in HoldReason.POLICY
            is_safety_hold = self._nav.hold_reason is not None and not is_legacy_hold
            if flow_or_rules_changed and not is_safety_hold and not self._nav.prize_claim_pending:
                self._nav.reset_verification(clear_presets=False, clear_tier=False)  # a sent CLAIM's result is still read
            if bool(flow_cfg.get("auto_battle")) != bool(old_flow.get("auto_battle")):
                self._nav.restart_home_wait()  # Auto Re-Battle switched on while on Home: the 30 s start from now

            if not self._flow_any_enabled(flow_cfg):
                if is_legacy_hold:
                    self._nav.clear_hold()
                if not is_safety_hold:
                    self._nav.nav_state = "off"
            elif not self.running:
                if is_legacy_hold:
                    self._nav.clear_hold()
                if not is_safety_hold:
                    self._nav.nav_state = "stopped"
            elif (flow_cfg.get("auto_battle") or flow_cfg.get("auto_retry")) and not self.battle_live:
                action, reason = run_rules.decide_home_action(
                    self._now_local_fn(),
                    runs_restarted=self._nav.runs_restarted,
                    rules=self._rules_cfg(),
                    detected_tier=self.current_tier,
                    check_tier=(self._nav.hold_reason == HoldReason.TIER_MISMATCH),
                )
                if action != "hold":
                    if is_legacy_hold:
                        self._nav.clear_hold()
                        self._nav.nav_state = "watching"
                elif not is_safety_hold:
                    if (
                        self._nav.pending_action is not None
                        and self._nav.pending_action[0] in ("home_battle", "end_stats_retry")
                    ):
                        self._nav.pending_action = None
                    self._nav.hold_reason = reason
                    self._nav.nav_state = run_rules.hold_label(
                        reason,
                        self._rules_cfg(),
                        self._nav.runs_restarted,
                        detected_tier=self.current_tier,
                    )

    def _reset_transient_state(self, *, gem_state: str, nav_state: str, clear_tap_path: bool = False) -> None:
        """Reset transient run/watch flags shared by start() and _finish_stop()."""
        self.foreground_blocker = None
        if clear_tap_path:
            self._reset_tap_path()
        self._last_battle_state = None
        self._last_capture_error = None
        self.ad_pending_due_at = None
        self.ad_visible_hit = None
        self._reset_fg_check()
        self._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True, clear_home=True)
        self._updater.cancel("Harvesting changed")
        self._reset_stuck_watch()
        self.frozen = False
        self._freeze_notified = False
        self.ad_status = gem_state if self._cfg["ad_gems"]["enabled"] else "off"
        self.fg_status = gem_state if self._cfg["floating_gems"]["enabled"] else "off"
        self._nav.nav_state = nav_state if self._flow_any_enabled(self._cfg.get("run_flow", {})) else "off"

    def start(self) -> bool:
        if self.running:
            return False  # read before the locks: a stop still waiting on a blocked tick keeps `running` True
        # The tick lock first: a start waiting on a blocked tick must not hold the lifecycle lock stop() needs
        with self._lock, self._life_lock:
            if self.running or self._shut_down:  # a Harvest ON that waited out the app's shutdown starts nothing
                return False
            self._stop_event.clear()
            self.running = True
            now_mono = time.monotonic()
            self._reset_timers(now_mono)
            self._reset_transient_state(gem_state="starting", nav_state="watching", clear_tap_path=True)
            # A fresh start: no episode or notice carries over from before the stop
            self._reset_popup_episode()
            self._unidentified_since, self._unidentified_notified = None, False
            self._wave_last_scan = now_mono
            self._wave_changed_at = now_mono
            # A fresh loop: no tick of an earlier loop counts as this one's (the startup check reads these)
            self._tick_started_at, self._tick_done_at = None, None
            self._reset_user_hold()  # a touch from before this start is not one to wait out
            self._touch_watch.start()
            self._thread = threading.Thread(target=self._run_loop, name="gem-collector", daemon=True)
            self._thread.start()
            self.log(
                f"Harvesting ON ({self._cfg['mode'].upper()})",
                event="harvest_started",
                mode=self._cfg["mode"],
                ad_gems=bool(self._cfg["ad_gems"]["enabled"]),
                floating_gems=bool(self._cfg["floating_gems"]["enabled"]),
            )
            return True

    def stop(self, *, final: bool = False) -> bool:
        """Never waits on a blocked tick. The stop event takes effect at once (no further tick, no owner tap) and each
        loop finishes its own stop as it exits, so a loop that outlives the join (a blocked tick) finishes it when the
        tick returns; until then `running` stays True, so start() cannot clear the stop event and run a second loop
        beside the blocked one."""
        with self._life_lock:  # read before the signal (the loop may finish the stop right after it), never mid-start
            self._shut_down = self._shut_down or final
            was_running = bool(self.running)
            thread = self._thread
            self._stop_event.set()
        if thread is threading.current_thread():
            return was_running  # this loop finishes the stop as it exits
        if thread is not None:
            thread.join(timeout=_STOP_JOIN_SEC)
            if thread.is_alive():
                self.log(
                    "Harvesting OFF requested; finishing when the blocked collector tick returns",
                    event="harvest_stop_deferred",
                )
                return was_running
        # No loop, or one that died without its own cleanup; a no-op when the loop already finished it
        self._finish_stop(thread, wait=False)
        return was_running

    def _finish_stop(self, thread: threading.Thread | None, *, wait: bool = True) -> bool:
        """The stop's cleanup, only for the loop it belongs to: never for a loop a later start() began. The loop runs
        it as it exits (`wait`); a caller's fallback for a loop that died without it never waits on the lock."""
        if not self.running or self._thread is not thread:
            return False
        if not self._lock.acquire(timeout=-1 if wait else 0.5):
            self.log("Harvesting OFF cleanup skipped: the collector lock is held", event="harvest_stop_cleanup_skipped")
            return False
        try:
            if not self.running or self._thread is not thread:
                return False
            self.running = False
            self._claim_queue.clear()
            self._thread = None
            self._reset_transient_state(gem_state="stopped", nav_state="stopped")
            # After a stop the person is in control and may open the same screens from Home: a restart never arms
            # the popup watch on its own, and no routine's left-open overlay carries over
            self._popup_last_hud = False
            self._battle_menu.left_overlay = None
            self._unstick_escape = False
            self._touch_watch.stop()
            self._reset_user_hold()
            if self._scanner.running or self._scanner.queued:
                self._scanner.cancel(hard=True)
            if self._setup_tester.active:
                self._setup_tester.cancel()
            if self._battle_menu.active:
                self._battle_menu.cancel(hard=True)
            self.log(
                "Harvesting OFF",
                event="harvest_stopped",
                ad_count=self.ad_count,
                floating_count=self.fg_count,
            )
            return True
        finally:
            self._lock.release()

    def step_once(self) -> None:
        """Execute one observation + decision pass (directly unit-testable)."""
        now = time.monotonic()
        self._track_stuck(now)  # first: a capture that keeps failing is watched too
        self._track_ocr_health()
        self._expire_claim_queue(now)  # on every tick, also those an owner or a failing capture takes
        if self._tick_updater():  # before the capture: the game, and so its picture, is gone while it installs
            return
        try:
            frame, _backend = self._frames.latest_or_grab(max_age_sec=1.2)
        except Exception as exc:
            self.battle_live = False
            msg = str(exc)
            if msg != self._last_capture_error:
                self._last_capture_error = msg
                self.log(f"Capture error: {msg}", event="capture_error", error=msg)
            return
        self._last_capture_error = None

        if self._step_user_hold(frame, now):  # the person is using the game: no tap of any kind
            return
        if self._tick_setup_test(frame, now):
            self._unidentified_since = None  # an owner holds the screen
            self._nav.restart_home_wait()
            return
        # Preview capture can block. Start routine timing after it so post-swipe delays survive a slow capture.
        if self._tick_routine(frame, time.monotonic()):
            self._unidentified_since = None
            self._nav.restart_home_wait()
            # The routine started clean (start() clears left_overlay): no earlier popup episode outlives it, so its
            # abort handoff starts a fresh one
            self._reset_popup_episode()
            return

        ok, why = self._check_safety_guard(frame, check_foreground=False)
        in_battle_hud = self.menu_state in ("closed", "open")
        if self._nav.tournament_ticket_pending:
            # A popup can look like a battle in the stream. Only nav's fresh read can settle a ticket tap.
            self._tick_navigator(frame, now)
            if self._nav.tournament_ticket_pending or not in_battle_hud or self._nav.current_screen != "battle":
                return
        self._track_popup_watch(in_battle_hud, now)
        battle_state = (ok, why)
        if battle_state != self._last_battle_state:
            self._last_battle_state = battle_state
            if ok:
                self.log(f"Battle live (menu {self.menu_state})", event="battle_live", menu_state=self.menu_state)
            else:
                self.log(f"Waiting for battle ({why})", event="battle_waiting", reason=why, menu_state=self.menu_state)

        if not in_battle_hud:
            self.frozen = False
            self._freeze_notified = False
            self._saw_non_battle = True
            if self._fg_tapped_at is not None:  # logged now, so it stays this run's
                self._settle_floating_gem(collected=False, now=now)
            if self._tick_scanner(frame, now) or self._tick_info_popup(frame, now):
                self._nav.restart_home_wait()
                return
            nav_acted = self._tick_navigator(frame, now)
            self._track_unidentified_screen(False, now, frame)  # after this tick's recognisers and nav had their turn
            if nav_acted:
                return
        else:
            self._track_unidentified_screen(True, now)
            self._tick_in_battle(frame, now)

        # One harvest entry point; the screen picks the routine: battle HUD rail vs Home rail.
        if not in_battle_hud:
            # No battle HUD on a screen nav knows is outside a run: say so instead of "hud_obscured".
            off_why = "off_battle" if ok or self._nav.current_screen in OFF_BATTLE_SCREENS else why
            self.fg_status = f"waiting ({off_why})" if self._cfg["floating_gems"]["enabled"] else "off"
            self.ad_pending_due_at = None
            self._step_home_ad_gem(frame, now, waiting_why=off_why)
            self._step_claim_queue(now)
            self._step_home_auto_routines(frame, now)
            return

        self._settle_home_ad_gem_for_battle()
        self._step_ad_gems(frame, now)
        self._step_floating_gems(frame, now)
        self._step_claim_queue(now)
        self._step_auto_routines(now)

    def _tick_updater(self) -> bool:
        """A running game update steps alone; True when it consumed the tick."""
        if self._updater.owns_screen() and self._user_touch_blocks_tap():
            self._updater.cancel("you touched the screen")
        if not self._updater.owns_screen():
            self._updater.step()  # an install given up on may land late: then it owns the screen from the next tick
            return False
        self._nav.nav_state = self._updater.status
        self._updater.step()
        if not self._updater.owns_screen():
            self._nav.reset_verification(clear_presets=False, clear_tier=False, clear_home=True)
            self._nav.nav_state = "watching"
        return True

    def _tick_setup_test(self, frame: np.ndarray, now: float) -> bool:
        """The Setup Test steps first; True when it consumed the tick."""
        if not self._setup_tester.active:
            return False
        owned = self._setup_tester.step(frame, now, known_wave=self.current_wave)
        if not self._setup_tester.active:
            self._clear_setup_test_run_state()
        return bool(owned)

    def _clear_setup_test_run_state(self) -> None:
        """Clear stale run-start & wave state so the next run never inherits pre-surrender duration."""
        self._run_started_at = None
        self._run_start_exact = False
        self.current_wave = None
        self._reset_live_coins()

    def _tick_routine(self, frame: np.ndarray, now: float) -> bool:
        """An active Battle Menu routine steps next; True when it consumed the tick."""
        return self._battle_menu.active and bool(self._battle_menu.step(frame, now))

    def _tick_scanner(self, frame: np.ndarray, now: float) -> bool:
        """Off battle: a running scan steps, a queued one starts on a confirmed Home (never while nav's prize CLAIM
        result is unread); True when it consumed the tick."""
        if self._scanner.running:
            self._scanner.step(frame, now)
            return True
        if self._scanner.queued and not self._nav.prize_claim_pending and self._scanner.try_start_from_frame(frame, now):
            # nav's GAME STATS -> HOME tap landed on the Home the scan just confirmed (no second read)
            self._nav.verify_on(self._scanner.started_on, cfg=self._cfg)
            self._scanner.step(frame, now)
            return True
        return False

    def _tick_navigator(self, frame: np.ndarray, now: float) -> bool:
        """Off battle, last owner: the navigator; True when it acted."""
        self._nav.current_tier = self.current_tier
        acted = self._nav.step(
            frame,
            now,
            cfg=self._cfg,
            profile_store=self._profile_store,
            on_run_ended_fn=self._record_run_ended,
            on_battle_started_fn=self._on_battle_started,
            force_home=self._scanner.queued,
        )
        if self._nav.current_tier is not None:
            self.current_tier = self._nav.current_tier
        return bool(acted)

    def _tick_in_battle(self, frame: np.ndarray, now: float) -> None:
        """A live battle: no owner may hold the screen; settle the navigator, then watch the wave and HUD."""
        if self._scanner.running:
            self._scanner.abort_for_battle()
        flow_cfg = self._cfg.get("run_flow", {})
        # This tick's frame was captured before any settle/recheck below: if the run was credited then, the frame is
        # the stale preview even when a fresh verified frame clears the guard during this tick.
        stale_preview = self._nav.settled_run_credited
        self._nav.settle_pending_start(self._profile_store, self._on_battle_started, self._record_run_ended, now)
        self._nav.on_enter_battle(flow_enabled=self._flow_any_enabled(flow_cfg))
        if self._nav.pending_start_ids:  # the preview HUD alone cannot confirm it
            self._nav.nav_state = NAV_STATE_CONFIRMING_BATTLE  # "waiting (confirming BATTLE start)"
        self._nav.recheck_settled_run(now)  # a fresh verified battle frame means a real new run
        if not self._nav.settled_run_credited:  # else this HUD is the stale run credited from fresh GAME STATS
            self._stats_logged_for_run = False
        if self._run_started_at is None:
            self._run_started_at = time.time()
            self._run_start_exact = self._saw_non_battle
        if stale_preview and not self._nav.settled_run_credited:
            # Cleared this tick: cached stream frames may still hold the stale preview, so the new run's first wave
            # scan reads an uncached ADB frame, captured after the clear.
            self._wave_fresh_pending = True
        elif not (stale_preview or self._nav.settled_run_credited):
            if not self._wave_fresh_pending:
                self._step_wave_watch(frame, now)
            elif now - self._wave_last_scan >= self._wave_scan_interval_sec:
                try:
                    fresh = self._frames.grab_adb()
                except Exception:
                    self._wave_last_scan = now  # retry at the next scan interval
                else:
                    self._wave_fresh_pending = False
                    self._step_wave_watch(fresh, now)
        self._step_hud_meta(frame, now)

    def request_stop(self) -> None:
        """Lock-free: no further tick starts and no owner sends another tap, even while a tick is blocked."""
        self._stop_event.set()

    def heartbeat(self) -> dict[str, Any]:
        """Lock-free liveness of the collector thread, readable while a tick holds the lock. `stuck` names the
        problem when one tick has run past TICK_HUNG_SEC (until it returns, a pending stop included) or Harvesting is on
        but its loop is dead, else None."""
        now = time.monotonic()
        thread = self._thread
        started, done = self._tick_started_at, self._tick_done_at
        busy = started is not None and (done is None or done < started)
        alive = thread is not None and thread.is_alive()
        busy_sec = now - started if busy and started is not None else None
        stuck = None
        if alive and busy_sec is not None and busy_sec >= TICK_HUNG_SEC:
            stuck = f"collector tick stuck for {int(busy_sec)}s"
        elif self.running and not alive and not self._stop_event.is_set():
            stuck = "collector thread is not running"
        return {
            "running": bool(self.running),
            "thread_alive": alive,
            "tick_busy_sec": round(busy_sec, 1) if busy_sec is not None else None,
            "last_tick_sec_ago": round(now - done, 1) if done is not None else None,
            "stuck": stuck,
            "no_progress": self.stuck_reason,  # the stuck watch's report: a state that stopped moving
        }

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            self._tick_started_at = started
            try:
                with self._lock:
                    if not self._stop_event.is_set():  # a stop that came while this tick waited for the lock
                        self.step_once()
            except Exception as exc:
                self.log(f"Collector error: {exc}", event="collector_error", error=str(exc))
            self._tick_done_at = time.monotonic()
            # Wake at an active routine's deadline when it falls between regular ticks. Keep polling while a
            # longer wait runs, and never spin on an overdue step (e.g. capture failed before the routine ran).
            wake_at = started + 0.5
            due = self._battle_menu.next_step_at
            if due is not None and due > started:
                wake_at = min(wake_at, due)
            self._stop_event.wait(max(0.05, wake_at - self._tick_done_at))
        self._finish_stop(threading.current_thread())
