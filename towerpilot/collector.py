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
from towerpilot.battle_menu import BattleHistoryStore, BattleMenuRoutine
from towerpilot.capture import FrameSource
from towerpilot.input import Tapper
from towerpilot.loadouts import AccountStore
from towerpilot.nav import MenuNavigator, VerifiedTapContext
from towerpilot.profiles import ProfileStore
from towerpilot.routines import registry as routine_registry
from towerpilot.scanner import InventoryScanner
from towerpilot.setup_test import SetupTester
from towerpilot.telemetry import Telemetry, recover_open_run
from towerpilot.runtime.harvest import HarvestMixin
from towerpilot.runtime.memory_stores import _MemoryAccountStore, _MemoryBattleHistoryStore, _MemoryProfileStore
from towerpilot.runtime.routine_scheduler import ROUTINE_PATHS, RoutineSchedulerMixin
from towerpilot.runtime.run_observer import RunObserverMixin
from towerpilot.runtime.status import StatusMixin, _OFF_BATTLE_SCREENS
from towerpilot.runtime.tap_gates import TapGatesMixin
from towerpilot.runtime.harvest import _FAILURE_BACKOFF_SEC

_TAP_MAX_PER_SEC = 3.0
_AD_DELAY_SEC = (2.0, 6.0)
_FG_TAPS_PER_BURST = 3
_FLOW_SCAN_INTERVAL_SEC = 3.0
_FLOW_COOLDOWN_SEC = 15.0
_FLOW_DELAY_SEC = (2.0, 4.0)
_WAVE_SCAN_INTERVAL_SEC = 5.0
_LEGACY_POLICY_HOLDS = frozenset({"finish_and_stop", "max_runs", "no_start_window", "tier_mismatch", "auto_continue_off"})

# The routine request admission (_routine_decision, request_routine and this table) stays here:
# tests/test_enums.py reads its refusal literals from collector.py's source.
_ROUTINE_REFUSALS: dict[str, str] = {
    "harvesting_off": "Turn Gem Harvesting ON before running a routine",
    "setup_test_active": "Cannot run a routine while a Setup Test is active",
    "routine_active": "Another Battle Menu routine is already running",
    "scan_running": "An inventory scan is already running",
    "battle_only": "{label} runs only from the battle side menu; start it during a live battle",
    "not_home": "{label} runs off-battle only from the Home screen; open Home and try again",
}


class GemCollector(TapGatesMixin, HarvestMixin, RoutineSchedulerMixin, RunObserverMixin, StatusMixin):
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
        wave_scan_interval_sec: float = _WAVE_SCAN_INTERVAL_SEC,
        event_log_path: Path | None = None,
        now_local_fn: Callable[[], datetime] | None = None,
        on_notify: Callable[[str, str], None] | None = None,
        profile_store: ProfileStore | None = None,
        telemetry: Telemetry | None = None,
        account_store: AccountStore | None = None,
        history_store: BattleHistoryStore | None = None,
        scan_step_delay_sec: tuple[float, float] = (0.6, 1.0),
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
        self._thread: threading.Thread | None = None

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
        self._last_battle_state: tuple[bool, str] | None = None
        self._last_capture_error: str | None = None
        now_mono = time.monotonic()
        recovered = recover_open_run(event_log_path)
        self._run_started_at: float | None = recovered["started_at"] if recovered else None
        self._run_start_exact: bool = bool(recovered["exact"]) if recovered else False
        if recovered and recovered.get("iteration_id"):
            self._telemetry.resume_iteration(recovered["iteration_id"])
        self._saw_non_battle: bool = False
        self.current_wave: int | None = None
        self.current_tier: int | None = recovered["tier"] if recovered else None
        self._wave_last_scan: float = now_mono
        self._wave_changed_at: float = now_mono
        self._hud_meta_last_scan: float = now_mono
        self._run_start_coins: float | None = None
        self._run_start_coins_at: float | None = None
        self._low_coins_streak: int = 0
        self._high_coins_streak: int = 0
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
            scan_interval_sec=_FLOW_SCAN_INTERVAL_SEC,
            cooldown_sec=_FLOW_COOLDOWN_SEC,
            failure_backoff_sec=_FAILURE_BACKOFF_SEC,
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
            tap=self._dispatch_menu_tap,
            swipe=self._dispatch_menu_swipe,
            log=self.log,
            history_store=self._history_store,
            account_store=self._account_store,
            notify=self._notify,
            stop_event=self._stop_event,
        )
        self._auto_routine_next_at: dict[str, float] = {
            task: now_mono + delay for task, delay in routine_registry.first_delays().items()
        }
        self._home_auto_check_at: float = 0.0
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
        with self._lock:
            self._on_notify = fn

    def _notify(self, message: str, title: str = "Tower Pilot") -> None:
        fn = self._on_notify
        if callable(fn):
            try:
                fn(message, title)
            except Exception:
                pass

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
        reason: str | None = None
        if not self.running:
            reason = "harvesting_off"
        elif self._setup_tester.active:
            reason = "setup_test_active"
        elif self._battle_menu.active:
            reason = "routine_active"
        elif self._scanner.running:
            reason = "scan_running"
        elif via is None:
            reason = "battle_only"
        elif via == "home_menu" and on_home is not None and not on_home():
            reason = "not_home"  # off-battle is not proof of Home (GAME STATS, popups, Cards/Modules)
        message = None
        if reason is not None:
            message = _ROUTINE_REFUSALS[reason].format(label=routine_registry.by_id(task).refusal_label)
        return {"context": context, "via": via, "available": reason is None, "reason": reason, "message": message}

    def request_routine(self, task: str, *, trigger: str = "manual") -> dict[str, Any]:
        """Run `task` by the path that fits where the game is now; never leave a live run to get elsewhere."""
        with self._lock:
            frame = self._fresh_frame()
            on_hud = frame is not None and detectors.menu_toggle_visible(frame)
            # The same Home decision as status, made fresh on this frame before any input
            dec = {"task": task, **self._routine_decision(task, on_hud, lambda: frame is not None and self._home_confirmed(frame))}
            label = routine_registry.by_id(task).refusal_label
            if dec["reason"] is not None:
                return {**dec, "outcome": "refused"}
            if dec["via"] == "battle_menu":
                self._battle_menu.start(task, battle_live=True, trigger=trigger)
                return {**dec, "outcome": "started", "message": f"Started {label} (battle side menu)"}
            if dec["via"] == "home_menu":
                self._battle_menu.start(task, battle_live=False, trigger=trigger, entry="home")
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

    @staticmethod
    def _flow_any_enabled(flow_cfg: dict[str, Any]) -> bool:
        return bool(
            flow_cfg.get("auto_home")
            or flow_cfg.get("auto_battle")
            or flow_cfg.get("auto_retry")
            or flow_cfg.get("auto_resume")
        )

    def _rules_cfg(self) -> dict[str, Any]:
        raw = self._cfg.get("run_rules")
        return raw if isinstance(raw, dict) else {}

    def log(self, msg: str, *, event: str = "info", **data: Any) -> None:
        self._telemetry.log(msg, event=event, **data)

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
            for spec in routine_registry.auto_specs():
                key, task = spec.auto.flag_key, spec.id
                if new_routines.get(key) and not old_routines.get(key):
                    self._auto_routine_next_at[task] = now + 2.0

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
            is_legacy_hold = self._nav.hold_reason in _LEGACY_POLICY_HOLDS
            is_safety_hold = self._nav.hold_reason is not None and not is_legacy_hold
            if flow_or_rules_changed and not is_safety_hold:
                self._nav.reset_verification(clear_presets=False, clear_tier=False)

            if not self._flow_any_enabled(flow_cfg):
                if is_legacy_hold:
                    self._nav.hold_reason = None
                    self._nav._last_hold_reason = None
                if not is_safety_hold:
                    self._nav.nav_state = "off"
            elif not self.running:
                if is_legacy_hold:
                    self._nav.hold_reason = None
                    self._nav._last_hold_reason = None
                if not is_safety_hold:
                    self._nav.nav_state = "stopped"
            elif (flow_cfg.get("auto_battle") or flow_cfg.get("auto_retry")) and not self.battle_live:
                action, reason = run_rules.decide_home_action(
                    self._now_local_fn(),
                    runs_restarted=self._nav.runs_restarted,
                    rules=self._rules_cfg(),
                    detected_tier=self.current_tier,
                    check_tier=(self._nav.hold_reason == "tier_mismatch"),
                )
                if action != "hold":
                    if is_legacy_hold:
                        self._nav.hold_reason = None
                        self._nav._last_hold_reason = None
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

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return False
            self._stop_event.clear()
            self.running = True
            now_mono = time.monotonic()
            self._reset_timers(now_mono)
            self.foreground_blocker = None
            self._last_battle_state = None
            self._last_capture_error = None
            self.ad_pending_due_at = None
            self.ad_visible_hit = None
            self._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True)
            self._wave_last_scan = now_mono
            self._wave_changed_at = now_mono
            self.frozen = False
            self._freeze_notified = False
            self.ad_status = "starting" if self._cfg["ad_gems"]["enabled"] else "off"
            self.fg_status = "starting" if self._cfg["floating_gems"]["enabled"] else "off"
            flow_cfg = self._cfg.get("run_flow", {})
            self._nav.nav_state = "watching" if self._flow_any_enabled(flow_cfg) else "off"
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

    def stop(self) -> bool:
        self._stop_event.set()
        with self._lock:
            if not self.running:
                return False
            thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        with self._lock:
            self.running = False
            self._thread = None
            self.foreground_blocker = None
            self._last_battle_state = None
            self._last_capture_error = None
            self.ad_pending_due_at = None
            self.ad_visible_hit = None
            self._nav.reset_verification(clear_presets=False, clear_tier=False, clear_hold=True)
            if self._scanner.running or self._scanner.queued:
                self._scanner.cancel(hard=True)
            if self._setup_tester.active:
                self._setup_tester.cancel()
            if self._battle_menu.active:
                self._battle_menu.cancel(hard=True)
            self.frozen = False
            self._freeze_notified = False
            self.ad_status = "stopped" if self._cfg["ad_gems"]["enabled"] else "off"
            self.fg_status = "stopped" if self._cfg["floating_gems"]["enabled"] else "off"
            flow_cfg = self._cfg.get("run_flow", {})
            self._nav.nav_state = "stopped" if self._flow_any_enabled(flow_cfg) else "off"
            self.log(
                "Harvesting OFF",
                event="harvest_stopped",
                ad_count=self.ad_count,
                floating_count=self.fg_count,
            )
            return True

    def step_once(self) -> None:
        """Execute one observation + decision pass (directly unit-testable)."""
        now = time.monotonic()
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

        if self._setup_tester.active:
            owned = self._setup_tester.step(frame, now, known_wave=self.current_wave)
            if not self._setup_tester.active:
                # Clear stale run-start & wave state so the next run never inherits pre-surrender duration
                self._run_started_at = None
                self._run_start_exact = False
                self.current_wave = None
                self._reset_live_coins()
            if owned:
                return

        if self._battle_menu.active:
            if self._battle_menu.step(frame, now):
                return

        ok, why = self._check_safety_guard(frame, check_foreground=False)
        in_battle_hud = self.menu_state in ("closed", "open")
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
            if self._scanner.running:
                self._scanner.step(frame, now)
                return
            if self._scanner.queued and self._scanner.try_start_from_frame(frame, now):
                # nav's GAME STATS -> HOME tap landed on the Home the scan just confirmed (no second read)
                self._nav.verify_on(self._scanner.started_on, cfg=self._cfg)
                self._scanner.step(frame, now)
                return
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
            if acted:
                return
        else:
            if self._scanner.running:
                self._scanner.abort_for_battle()
            flow_cfg = self._cfg.get("run_flow", {})
            self._nav.settle_pending_start(self._profile_store, self._on_battle_started, self._record_run_ended, now)
            self._nav.on_enter_battle(flow_enabled=self._flow_any_enabled(flow_cfg))
            if self._nav.pending_start_ids:  # the preview HUD alone cannot confirm it
                self._nav.nav_state = "waiting (confirming BATTLE start)"
            self._nav.recheck_settled_run(now)  # a fresh verified battle frame means a real new run
            if not self._nav.settled_run_credited:  # else this HUD is the stale run credited from fresh GAME STATS
                self._stats_logged_for_run = False
            if self._run_started_at is None:
                self._run_started_at = time.time()
                self._run_start_exact = self._saw_non_battle
            self._step_wave_watch(frame, now)
            self._step_hud_meta(frame, now)

        # One harvest entry point; the screen picks the routine: battle HUD rail vs Home rail.
        if not in_battle_hud:
            # No battle HUD on a screen nav knows is outside a run: say so instead of "hud_obscured".
            off_why = "off_battle" if ok or self._nav.current_screen in _OFF_BATTLE_SCREENS else why
            self.fg_status = f"waiting ({off_why})" if self._cfg["floating_gems"]["enabled"] else "off"
            self.ad_pending_due_at = None
            self._step_home_ad_gem(frame, now, waiting_why=off_why)
            self._step_home_auto_routines(frame, now)
            return

        self._settle_home_ad_gem_for_battle()
        self._step_ad_gems(frame, now)
        self._step_floating_gems(frame, now)
        self._step_auto_routines(now)

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                with self._lock:
                    self.step_once()
            except Exception as exc:
                self.log(f"Collector error: {exc}", event="collector_error", error=str(exc))
            elapsed = time.monotonic() - started
            self._stop_event.wait(max(0.05, 0.5 - elapsed))
