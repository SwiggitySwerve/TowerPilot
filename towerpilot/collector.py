"""Minimal background gem collector supporting OCR/vision detection or timer mode.

Taps Ad Gems and Floating Gems during verified battles and the Home rail Ad Gem as a
verified menu tap (one harvest entry point; the screen picks the routine), and delegates all
off-battle navigation (GAME STATS -> HOME/RETRY, Home -> Cards/Modules/Tier/BATTLE/RESUME)
to `towerpilot.nav.MenuNavigator`. Never surrenders or cancels an active run.
"""
from __future__ import annotations

import copy
import functools
import math
import random
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np

from towerpilot import adb, detectors, run_rules, screens
from towerpilot.battle_menu import (
    HOME_ENTRY_TASKS,
    VALID_TASKS as BATTLE_MENU_TASKS,
    BattleHistoryStore,
    BattleMenuRoutine,
)
from towerpilot.capture import CaptureError, FrameSource
from towerpilot.input import TAP_JITTER_PX, TapRefused, Tapper
from towerpilot.loadouts import AccountStore
from towerpilot.nav import MenuNavigator, VerifiedTapContext, run_outlook
from towerpilot.profiles import (
    ProfileStore, done_reason, presets_match, preview_next, should_direct_retry, tier_matches,
)
from towerpilot.scanner import InventoryScanner, validate_scope as validate_scan_scope
from towerpilot.setup_test import SetupTester
from towerpilot.telemetry import DEFAULT_EVENT_LOG_PATH, Telemetry, recover_open_run

# Built-in humanization & geometry defaults (kept out of config bloat)
_TAP_JITTER_PX = TAP_JITTER_PX
_TAP_PRESS_MS = (65, 130)
_TAP_MAX_PER_SEC = 3.0

_AD_SCAN_INTERVAL_SEC = 2.0
_AD_DELAY_SEC = (2.0, 6.0)
_AD_COOLDOWN_SEC = 60.0
_AD_DEFAULT_TAP_POINT = (120, 680)
_HOME_AD_VERIFY_SEC = 2.0
_HOME_AUTO_CHECK_SEC = 5.0
_MENU_TAP_INSET_PX = 16

_FG_SCAN_INTERVAL_SEC = 1.5
_FG_COOLDOWN_SEC = 45.0
_FG_TAPS_PER_BURST = 3
_FG_ORBIT_CENTER = (510, 805)
_FG_ORBIT_RADIUS = 170.0
_FG_ORBIT_ANGLE_DEG = 135.0
_FG_ORBIT_SPREAD_DEG = 6.0
_FG_ORBIT_JITTER = 0.03

_TIMER_SKIP_BACKOFF_SEC = 5.0
_FAILURE_BACKOFF_SEC = 5.0

_FLOW_SCAN_INTERVAL_SEC = 3.0
_FLOW_COOLDOWN_SEC = 15.0
_FLOW_DELAY_SEC = (2.0, 4.0)
_WAVE_SCAN_INTERVAL_SEC = 5.0
_HUD_META_SCAN_INTERVAL_SEC = 15.0
_LEGACY_POLICY_HOLDS = frozenset({"finish_and_stop", "max_runs", "no_start_window", "tier_mismatch", "auto_continue_off"})
_OFF_BATTLE_SCREENS = frozenset({"home", "cards", "modules"})  # nav screens that are known to be outside a run

# Routine goal -> game context -> mechanism. The same goal uses different controls in battle (side
# menu) and on Home; a missing context means the goal cannot run there. Nothing ever leaves a live
# run (end round / pause / surrender) to reach another context. Event and Guild open from the Home
# rail and Daily Quests from the Home MISSIONS n/8 button ("home_menu"); History is not mapped yet.
_HOME_PATHS: dict[str, str] = {"cards": "scan", "modules": "scan", **{t: "home_menu" for t in HOME_ENTRY_TASKS}}
ROUTINE_PATHS: dict[str, dict[str, str]] = {
    task: {"battle": "battle_menu", **({"home": _HOME_PATHS[task]} if task in _HOME_PATHS else {})}
    for task in BATTLE_MENU_TASKS
}

_ROUTINE_REFUSALS: dict[str, str] = {
    "harvesting_off": "Turn Gem Harvesting ON before running a routine",
    "setup_test_active": "Cannot run a routine while a Setup Test is active",
    "routine_active": "Another Battle Menu routine is already running",
    "scan_running": "An inventory scan is already running",
    "battle_only": "{label} runs only from the battle side menu; start it during a live battle",
    "not_home": "{label} runs off-battle only from the Home screen; open Home and try again",
}


class _MemoryProfileStore(ProfileStore):
    """In-memory ProfileStore used when GemCollector is constructed without an explicit store."""

    def __init__(self, cfg: dict[str, Any] | None = None) -> None:
        super().__init__(path=Path("__memory_profiles__.json"))
        self._mem_data: dict[str, Any] | None = None
        self.seed_from_config(cfg)

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)

    def seed_from_config(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            if self._mem_data is not None and self._mem_data.get("profiles"):
                return copy.deepcopy(self._mem_data)
            return super().seed_from_config(cfg)


class _MemoryAccountStore(AccountStore):
    """In-memory AccountStore used when GemCollector is constructed without an explicit store."""

    def __init__(self) -> None:
        super().__init__(path=Path("__memory_account__.json"))
        self._mem_data: dict[str, Any] | None = None

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)


class _MemoryBattleHistoryStore(BattleHistoryStore):
    """In-memory BattleHistoryStore used when GemCollector is constructed without an explicit store."""

    def __init__(self) -> None:
        super().__init__(path=Path("__memory_history__.json"))
        self._mem_data: dict[str, Any] | None = None

    def _read_unlocked(self) -> dict[str, Any]:
        return copy.deepcopy(self._mem_data) if self._mem_data is not None else self._empty()

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        self._mem_data = copy.deepcopy(data)


class GemCollector:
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
            "history": now_mono + 60.0,
            "daily_quests": now_mono + 90.0,
            "guild_rewards": now_mono + 120.0,
            "event_missions": now_mono + 150.0,
        }
        self._home_auto_check_at: float = 0.0
        self._avail_home: bool = False
        self._avail_home_frame: np.ndarray | None = None

        self._reset_timers(now_mono)

    # --- Compatibility properties delegating to MenuNavigator / Telemetry ---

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

    def _attach_history_meta(self, st: dict[str, Any]) -> dict[str, Any]:
        hsnap = self._history_store.snapshot()
        st["history_synced_at"] = hsnap.get("synced_at")
        st["history_count"] = len(hsnap.get("runs") or [])
        return st

    def battle_menu_status(self) -> dict[str, Any]:
        with self._lock:
            st = self._attach_history_meta(self._battle_menu.status())
            now_mono = time.monotonic()
            rcfg = self._routines_cfg()
            next_auto: dict[str, float | None] = {}
            for key, task in (
                ("auto_sync_history", "history"),
                ("auto_claim_daily", "daily_quests"),
                ("auto_claim_guild", "guild_rewards"),
                ("auto_claim_event", "event_missions"),
            ):
                runs_here = self.battle_live or task in HOME_ENTRY_TASKS  # Event / Guild also run from Home
                if self.running and runs_here and bool(rcfg.get(key, False)):
                    due = self._auto_routine_next_at.get(task, now_mono)
                    next_auto[task] = max(0.0, round(due - now_mono, 1))
                else:
                    next_auto[task] = None
            st["next_auto_sec"] = next_auto
            return st

    def cancel_battle_menu(self) -> dict[str, Any]:
        with self._lock:
            return self._attach_history_meta(self._battle_menu.cancel())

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

    def scan_status(self) -> dict[str, Any]:
        with self._lock:
            return self._scanner.status()

    def _effective_battle_live(self) -> bool:
        battle_live = self.battle_live
        if not self.running or self._last_battle_state is None:
            preview = getattr(self._frames, "last_frame", None)
            if preview is not None:
                menu_state = detectors.side_menu_state(preview)
                battle_live = (not self._cfg["safety"]["battle_only"]) or menu_state in ("closed", "open")
        return bool(battle_live)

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
            message = _ROUTINE_REFUSALS[reason].format(label=task.replace("_", " ").title())
        return {"context": context, "via": via, "available": reason is None, "reason": reason, "message": message}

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
        # identify() is OCR: run it without the collector lock so a slow read never stalls the collector loop
        home = self._home_read(preview)
        with self._lock:
            # Never cache a failed read, and keep the first good answer another request stored for this frame
            if home is not None and preview is not self._avail_home_frame:
                self._avail_home, self._avail_home_frame = home, preview
            elif home is None and preview is self._avail_home_frame:
                home = self._avail_home  # this read failed, but another request answered this same frame
            return {task: self._routine_decision(task, on_hud, lambda: bool(home)) for task in ROUTINE_PATHS}

    def request_routine(self, task: str, *, trigger: str = "manual") -> dict[str, Any]:
        """Run `task` by the path that fits where the game is now; never leave a live run to get elsewhere."""
        with self._lock:
            frame = self._fresh_frame()
            on_hud = frame is not None and detectors.menu_toggle_visible(frame)
            # The same Home decision as status, made fresh on this frame before any input
            dec = {"task": task, **self._routine_decision(task, on_hud, lambda: frame is not None and self._home_confirmed(frame))}
            label = task.replace("_", " ").title()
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

    def _queue_scan_until_home(
        self, scope: str, frame: np.ndarray | None, *, allow_paused_run: bool = False
    ) -> dict[str, Any]:
        """Off-battle is not proof of Home (popups, run-end stats): queue, then start only if `frame` confirms it."""
        self._scanner.request_scan(scope=scope, battle_live=True, queue_if_battle=True, allow_paused_run=allow_paused_run)
        if frame is not None:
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
            if require_running and not self.running:
                raise RuntimeError("Turn Gem Harvesting ON before starting an inventory scan")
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
            self._setup_tester._validate_max_wave(max_wave)
            if require_running and not self.running:
                raise RuntimeError("Turn Gem Harvesting ON before running a setup test")
            if self._battle_menu.active:
                raise RuntimeError("Cannot start a setup test while a Battle Menu routine is active")
            battle_live = self._effective_battle_live()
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

    @property
    def flow_status(self) -> str:
        return self._nav.nav_state

    @flow_status.setter
    def flow_status(self, value: str) -> None:
        self._nav.nav_state = value

    @property
    def flow_hold_reason(self) -> str | None:
        return self._nav.hold_reason

    @flow_hold_reason.setter
    def flow_hold_reason(self, value: str | None) -> None:
        self._nav.hold_reason = value

    @property
    def flow_pending_action(self) -> tuple[str, Any, float] | None:
        return self._nav.pending_action

    @flow_pending_action.setter
    def flow_pending_action(self, value: tuple[str, Any, float] | None) -> None:
        self._nav.pending_action = value

    @property
    def flow_last_scan(self) -> float:
        return self._nav.last_scan

    @flow_last_scan.setter
    def flow_last_scan(self, value: float) -> None:
        self._nav.last_scan = value

    @property
    def flow_cooldown_until(self) -> float:
        return self._nav.cooldown_until

    @flow_cooldown_until.setter
    def flow_cooldown_until(self, value: float) -> None:
        self._nav.cooldown_until = value

    @property
    def runs_restarted(self) -> int:
        return self._nav.runs_restarted

    @runs_restarted.setter
    def runs_restarted(self, value: int) -> None:
        self._nav.runs_restarted = value

    @property
    def runs_logged(self) -> int:
        return int(self._telemetry.snapshot()["all_time"]["runs_completed"])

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

    def reset_runs_restarted(self) -> None:
        with self._lock:
            self._nav.runs_restarted = 0
            snap = self._profile_store.snapshot()
            for pid in {snap.get("active_id"), snap.get("queued_id")}:
                if not pid:
                    continue
                prof = self._profile_store.get(pid)
                if prof is not None and int((prof.get("runtime") or {}).get("runs_completed", 0) or 0) > 0:
                    prof["runtime"]["runs_completed"] = 0
                    self._profile_store.upsert(prof)
            if self._nav.hold_reason == "max_runs":
                self._nav.hold_reason = None
                self._nav._last_hold_reason = None
                self._nav._last_hold_profile = None
                if self.running:
                    self._nav.nav_state = "watching"
            self.log("Run counter reset to 0", event="run_count_reset")

    def runs_ledger(self, limit: int = 50) -> dict[str, Any]:
        with self._lock:
            base = self._telemetry.runs_ledger(limit=1000)
            hist = self._history_store.snapshot().get("runs") or []
            if not hist:
                return {"runs": base["runs"][:limit], "by_tier": base["by_tier"]}
            merged = run_rules.merge_battle_history_runs(base["runs"], hist)
            return {
                "runs": merged[:limit],
                "by_tier": run_rules.summarize_by_tier(merged),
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

    def _reset_timers(self, now: float) -> None:
        self.ad_next_timer_at = now + float(self._cfg["ad_gems"]["timer_interval_sec"])
        self.fg_next_timer_at = now + float(self._cfg["floating_gems"]["timer_interval_sec"])

    def _tap_cfg(self) -> dict[str, Any]:
        """Build the tapper safety dict: harvesting ON permits taps; guards stay enforced."""
        return {
            "screen": self._cfg["screen"],
            "safety": {
                "allow_taps": True,
                "dry_run": False,
                "jitter_px": _TAP_JITTER_PX,
                "press_ms": list(_TAP_PRESS_MS),
                "max_taps_per_sec": self._max_taps_per_sec,
            },
        }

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
            for key, task in (
                ("auto_sync_history", "history"),
                ("auto_claim_daily", "daily_quests"),
                ("auto_claim_guild", "guild_rewards"),
                ("auto_claim_event", "event_missions"),
            ):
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

    def _grab_verified_frame(self) -> tuple[np.ndarray, int | None]:
        """Capture a fresh ADB frame atomically paired with its logical input display."""
        grab_paired = getattr(self._frames, "grab_adb_with_display", None)
        if callable(grab_paired):
            return grab_paired()
        frame = self._frames.grab_adb()
        return frame, self._frames.input_display

    def _resolve_input_display(self) -> tuple[bool, int | None, str]:
        try:
            return True, self._frames.input_display, "ok"
        except CaptureError as exc:
            return False, None, f"unpaired_display:{exc}"

    def _check_foreground(self, input_display: int | None) -> tuple[bool, str]:
        serial = self._cfg["adb"]["serial"]
        try:
            if input_display is not None:
                wins = adb.visible_windows(serial, timeout=4.0, display_id=input_display)
            else:
                wins = adb.visible_windows(serial, timeout=4.0)
            blocker = adb.foreground_blocker(wins)
        except Exception as exc:
            self.foreground_blocker = f"windows_unreadable:{type(exc).__name__}"
            return False, self.foreground_blocker
        self.foreground_blocker = blocker
        if blocker is not None:
            return False, blocker
        return True, "ok"

    def _check_safety_guard(
        self,
        frame: np.ndarray,
        *,
        check_foreground: bool = True,
        input_display: int | None = None,
    ) -> tuple[bool, str]:
        """Verify the emulator is unobstructed in a live battle before sending input."""
        self.menu_state = detectors.side_menu_state(frame)
        if not self._cfg["safety"]["battle_only"]:
            self.foreground_blocker = None
            self.battle_live = True
            return True, "guard_disabled"

        if self.menu_state == "obscured":
            self.battle_live = False
            return False, "hud_obscured"

        if check_foreground:
            fg_ok, fg_why = self._check_foreground(input_display)
            if not fg_ok:
                self.battle_live = False
                return False, fg_why

        self.battle_live = True
        return True, "ok"

    def _safe_tap_point(self, pt: tuple[int, int], frame: np.ndarray) -> tuple[bool, str]:
        if detectors.in_ability_row(pt, frame.shape):
            return False, "in_ability_row"
        pad = _TAP_JITTER_PX + 4
        if detectors.in_open_side_menu(pt, frame, pad=pad):
            return False, "under_open_side_menu"
        return True, "ok"

    def _dispatch_tap(
        self,
        pt: tuple[int, int],
        frame: np.ndarray,
        reason: str,
        *,
        input_display: int | None = None,
        display_resolved: bool = False,
    ) -> dict[str, Any] | None:
        if self._stop_event.is_set():
            return None
        if not display_resolved:
            disp_ok, input_display, disp_why = self._resolve_input_display()
            if not disp_ok:
                self.log(f"Skipped {reason}: {disp_why}", event="tap_skipped", reason=reason, why=disp_why)
                return None
        ok, why = self._safe_tap_point(pt, frame)
        if not ok:
            self.log(f"Skipped {reason}: {why}", event="tap_skipped", reason=reason, why=why, point=list(pt))
            return None
        if self._stop_event.is_set():
            return None
        try:
            return self._tapper.tap(
                self._cfg["adb"]["serial"],
                pt[0],
                pt[1],
                cfg=self._tap_cfg(),
                input_display=input_display,
                reason=reason,
                frame_size=(int(frame.shape[1]), int(frame.shape[0])),
                stop_event=self._stop_event,
            )
        except TapRefused as exc:
            self.log(f"Tap refused ({reason}): {exc}", event="tap_refused", reason=reason, error=str(exc), point=list(pt))
            return None

    def _dispatch_menu_tap(
        self,
        pt: tuple[int, int],
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None = None,
        jitter_px: int | None = None,
        raise_if_sent: bool = False,
    ) -> dict[str, Any] | None:
        """Dispatch a MenuNavigator-validated off-battle tap through Tapper. None means the tap was refused;
        with `raise_if_sent`, a refusal after the ADB command went out (its `__cause__` is the transport
        error, so the tap may have reached the game) is re-raised instead.

        `jitter_px` caps this tap's jitter (a small verified target); it never raises the configured jitter.
        """
        if self._stop_event.is_set():
            return None
        tap_cfg = self._tap_cfg()
        if jitter_px is not None:
            tap_cfg["safety"]["jitter_px"] = max(0, min(int(tap_cfg["safety"]["jitter_px"]), int(jitter_px)))
        try:
            return self._tapper.tap(
                self._cfg["adb"]["serial"],
                pt[0],
                pt[1],
                cfg=tap_cfg,
                input_display=input_display,
                reason=reason,
                frame_size=(int(frame.shape[1]), int(frame.shape[0])),
                stop_event=self._stop_event,
            )
        except TapRefused as exc:
            self.log(f"Tap refused ({reason}): {exc}", event="tap_refused", reason=reason, error=str(exc), point=list(pt))
            if raise_if_sent and exc.__cause__ is not None:
                raise
            return None

    def _dispatch_menu_swipe(
        self,
        start: tuple[int, int],
        end: tuple[int, int],
        frame: np.ndarray,
        *,
        duration_ms: int = 550,
        reason: str = "",
        input_display: int | None = None,
    ) -> dict[str, Any] | None:
        """Dispatch a scanner-validated off-battle swipe through Tapper."""
        if self._stop_event.is_set():
            return None
        try:
            return self._tapper.swipe(
                self._cfg["adb"]["serial"],
                start[0],
                start[1],
                end[0],
                end[1],
                duration_ms=duration_ms,
                cfg=self._tap_cfg(),
                input_display=input_display,
                reason=reason,
                frame_size=(int(frame.shape[1]), int(frame.shape[0])),
                stop_event=self._stop_event,
            )
        except TapRefused as exc:
            self.log(
                f"Swipe refused ({reason}): {exc}",
                event="tap_refused",
                reason=reason,
                error=str(exc),
                start=list(start),
                end=list(end),
            )
            return None

    def _fail_ad_attempt(self) -> None:
        self.ad_pending_due_at = None
        self.ad_visible_hit = None
        self.ad_cooldown_until = max(self.ad_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)

    def _collect_ad_gem(self, *, trigger: str, rect: tuple[int, int, int, int] | None = None) -> bool:
        """Verify live battle on a fresh ADB frame, then tap Ad Gem."""
        if self._stop_event.is_set():
            return False
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self.ad_status = "capture error"
            self._fail_ad_attempt()
            self.log(f"Ad Gem capture failed: {exc}", event="ad_gem_error", trigger=trigger, error=str(exc))
            return False

        ok, why = self._check_safety_guard(fresh, check_foreground=True, input_display=input_display)
        if not ok:
            self.ad_status = f"skipped ({why})"
            self._fail_ad_attempt()
            self.log(f"Ad Gem skipped ({trigger}): {why}", event="ad_gem_skipped", trigger=trigger, reason=why)
            if trigger == "timer":
                self.ad_next_timer_at = time.monotonic() + _TIMER_SKIP_BACKOFF_SEC
            return False

        target_rect = rect
        if trigger == "ocr":
            try:
                confirmed = detectors.detect_ad_gem(fresh)
            except Exception as exc:
                self.ad_status = "ocr error"
                self._fail_ad_attempt()
                self.log(f"Ad Gem OCR recheck failed: {exc}", event="ad_gem_error", trigger=trigger, error=str(exc))
                return False
            if confirmed is None:
                self._fail_ad_attempt()
                self.ad_status = "offer gone"
                self.log("Ad Gem disappeared before tap", event="ad_gem_gone", trigger=trigger)
                return False
            target_rect = confirmed.rect
            self.ad_visible_hit = confirmed

        if target_rect is not None:
            pt = detectors.sample_interior_point(target_rect, rng=self._rng)
        else:
            sx, sy = detectors.scale_point(_AD_DEFAULT_TAP_POINT, fresh.shape)
            pt = (int(round(sx)), int(round(sy)))

        res = self._dispatch_tap(
            pt,
            fresh,
            reason=f"ad_gem:{trigger}",
            input_display=input_display,
            display_resolved=True,
        )
        if res is None:
            self._fail_ad_attempt()
            return False

        now = time.monotonic()
        self.ad_cooldown_until = now + _AD_COOLDOWN_SEC
        self.ad_next_timer_at = now + float(self._cfg["ad_gems"]["timer_interval_sec"])
        self.ad_pending_due_at = None
        self.ad_visible_hit = None
        if trigger == "timer":
            self.ad_status = "timer tapped"
            self.log(
                f"Ad Gem timer tap at {res['x']},{res['y']}",
                event="ad_gem_attempted",
                trigger=trigger,
                x=res["x"],
                y=res["y"],
            )
        else:
            self.ad_count += 1
            self.ad_status = "collected"
            self.log(
                f"Ad Gem collected ({trigger}) at {res['x']},{res['y']}",
                event="ad_gem_collected",
                trigger=trigger,
                x=res["x"],
                y=res["y"],
                count=self.ad_count,
            )
        return True

    def _collect_floating_gem(
        self,
        *,
        trigger: str,
        detected: detectors.FloatingGemHit | None = None,
    ) -> bool:
        """Verify live battle on a fresh ADB frame before EACH tap in the burst."""
        if self._stop_event.is_set():
            return False
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self.fg_status = "capture error"
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            self.log(f"Floating Gem capture failed: {exc}", event="floating_gem_error", trigger=trigger, error=str(exc))
            return False

        ok, why = self._check_safety_guard(fresh, check_foreground=True, input_display=input_display)
        if not ok:
            self.fg_status = f"skipped ({why})"
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            self.log(f"Floating Gem skipped ({trigger}): {why}", event="floating_gem_skipped", trigger=trigger, reason=why)
            if trigger == "timer":
                self.fg_next_timer_at = time.monotonic() + _TIMER_SKIP_BACKOFF_SEC
            return False

        center = detectors.scale_point(_FG_ORBIT_CENTER, fresh.shape)
        radius = _FG_ORBIT_RADIUS * (fresh.shape[1] / detectors.REF_W)

        points: list[tuple[int, int]]
        if detected is not None:
            fresh_hit = detectors.detect_floating_gem(fresh)
            if fresh_hit is not None:
                points = [fresh_hit.center]
            else:
                measured_r = math.hypot(detected.center[0] - center[0], detected.center[1] - center[1])
                points = detectors.orbit_tap_points(
                    center,
                    measured_r if measured_r >= 30 else radius,
                    _FG_ORBIT_ANGLE_DEG,
                    self._fg_taps_per_burst,
                    _FG_ORBIT_SPREAD_DEG,
                    _FG_ORBIT_JITTER,
                    rng=self._rng,
                )
        else:
            points = detectors.orbit_tap_points(
                center,
                radius,
                _FG_ORBIT_ANGLE_DEG,
                self._fg_taps_per_burst,
                _FG_ORBIT_SPREAD_DEG,
                _FG_ORBIT_JITTER,
                rng=self._rng,
            )

        tapped = []
        current_frame = fresh
        for idx, pt in enumerate(points):
            if self._stop_event.is_set():
                break
            if idx > 0:
                try:
                    current_frame, input_display = self._grab_verified_frame()
                except Exception as exc:
                    self.log(
                        f"Floating Gem burst aborted on capture: {exc}",
                        event="floating_gem_error",
                        trigger=trigger,
                        error=str(exc),
                    )
                    break
                ok_step, why_step = self._check_safety_guard(
                    current_frame,
                    check_foreground=True,
                    input_display=input_display,
                )
                if not ok_step:
                    self.fg_status = f"aborted ({why_step})"
                    self.log(
                        f"Floating Gem burst aborted ({trigger}): {why_step}",
                        event="floating_gem_skipped",
                        trigger=trigger,
                        reason=why_step,
                    )
                    break
            res = self._dispatch_tap(
                pt,
                current_frame,
                reason=f"floating_gem:{trigger}",
                input_display=input_display,
                display_resolved=True,
            )
            if res is not None:
                tapped.append(res)

        if not tapped:
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            return False

        now = time.monotonic()
        self.fg_cooldown_until = now + _FG_COOLDOWN_SEC
        self.fg_next_timer_at = now + float(self._cfg["floating_gems"]["timer_interval_sec"])
        if trigger == "timer":
            self.fg_status = "timer tapped"
            self.log(
                f"Floating Gem timer tap ({len(tapped)} tap{'s' if len(tapped) != 1 else ''})",
                event="floating_gem_attempted",
                trigger=trigger,
                points=[[r["x"], r["y"]] for r in tapped],
            )
        else:
            self.fg_count += 1
            self.fg_status = "collected"
            self.log(
                f"Floating Gem collected ({trigger}, {len(tapped)} tap{'s' if len(tapped) != 1 else ''})",
                event="floating_gem_collected",
                trigger=trigger,
                points=[[r["x"], r["y"]] for r in tapped],
                count=self.fg_count,
            )
        return True

    def _reset_live_coins(self) -> None:
        self._run_start_coins = None
        self._run_start_coins_at = None
        self._low_coins_streak = 0
        self._high_coins_streak = 0
        self._pending_coin_val = None
        self.current_coins = None
        self.current_coins_raw = None
        self.live_coins_per_hour = None
        self.live_coins_per_hour_fmt = None
        self._battle_is_tournament = False

    def _on_battle_started(self, *, exact: bool, tier: int | None, kind: str) -> None:
        self._run_started_at = time.time()
        self._run_start_exact = exact
        self._reset_live_coins()
        if exact or kind == "home_battle":  # every new run starts without the previous run's wave
            self.current_wave = None
        if kind in ("home_battle", "home_resume"):
            self._stats_logged_for_run = False
        if exact or kind == "home_resume":  # an actual BATTLE, RETRY or RESUME dispatch: a new run is live
            self._nav.settled_run_credited = False
        if tier is not None:
            self.current_tier = tier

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

    def _routines_cfg(self) -> dict[str, Any]:
        raw = self._cfg.get("routines")
        return raw if isinstance(raw, dict) else {}

    def _auto_schedule(self) -> tuple[tuple[str, bool, float], ...]:
        """(task, auto enabled, interval sec) in priority order; shared by the battle and Home auto steps."""
        rcfg = self._routines_cfg()
        return (
            ("history", bool(rcfg.get("auto_sync_history", False)), max(5, int(rcfg.get("history_interval_min", 60) or 60)) * 60.0),
            ("daily_quests", bool(rcfg.get("auto_claim_daily", False)), max(5, int(rcfg.get("daily_interval_min", 30) or 30)) * 60.0),
            ("guild_rewards", bool(rcfg.get("auto_claim_guild", False)), max(5, int(rcfg.get("guild_interval_min", 60) or 60)) * 60.0),
            ("event_missions", bool(rcfg.get("auto_claim_event", False)), max(5, int(rcfg.get("event_interval_min", 30) or 30)) * 60.0),
        )

    def _step_home_auto_routines(self, frame: np.ndarray, now: float) -> None:
        """Auto Event / Guild claims while the player sits idle on a confirmed Home and nothing else owns the screen."""
        if (
            not self.running
            or self._battle_menu.active
            or self._setup_tester.active
            or self._scanner.running
            or self._scanner.queued
            or self._nav.owns_screen()
            or self._home_ad_due_at is not None
            or self._home_ad_verify_at is not None
            or now < self._home_auto_check_at
        ):
            return

        def on_home() -> bool:
            self._home_auto_check_at = now + _HOME_AUTO_CHECK_SEC  # identify() is OCR: not every tick off Home
            return self._home_confirmed(frame)

        self._start_due_auto_routine(now, entry="home", admit=on_home)

    def _step_auto_routines(self, now: float) -> None:
        """Periodically trigger auto-enabled Battle Menu routines when battle is live and calm."""
        if (
            not self.running
            or not self.battle_live
            or self._battle_is_tournament
            or self.ad_pending_due_at is not None
            or self._battle_menu.active
            or self._setup_tester.active
            or self._scanner.running
        ):
            return
        self._start_due_auto_routine(now, entry="battle")

    def _start_due_auto_routine(self, now: float, *, entry: str, admit: Callable[[], bool] | None = None) -> None:
        """Start the first due auto routine this context can run; `admit` is checked only once one is due."""
        for task, enabled, interval_sec in self._auto_schedule():
            if not enabled or (entry == "home" and task not in HOME_ENTRY_TASKS):
                continue
            if now < self._auto_routine_next_at.get(task, 0.0):
                continue
            if admit is not None and not admit():
                return  # stays due
            try:
                self._battle_menu.start(task, battle_live=(entry == "battle"), trigger="auto", entry=entry)
                self._auto_routine_next_at[task] = now + interval_sec
            except Exception:
                # Back off briefly instead of consuming the full 30-60 min schedule
                self._auto_routine_next_at[task] = now + 30.0
            return

    def _step_wave_watch(self, frame: np.ndarray, now: float) -> None:
        """Passively read current wave every ~5s and alert if the emulator freezes."""
        if now - self._wave_last_scan < self._wave_scan_interval_sec:
            return
        self._wave_last_scan = now
        try:
            wave = detectors.read_wave_ocr(frame)
        except Exception:
            return
        if wave is None:
            return

        if self.current_wave is None or wave != self.current_wave:
            was_frozen = self.frozen
            self.current_wave = wave
            self._wave_changed_at = now
            self.frozen = False
            self._freeze_notified = False
            if was_frozen:
                self.log(f"Battle resumed at Wave {wave}", event="battle_unfrozen", wave=wave)
            return

        freeze_min = int(self._rules_cfg().get("freeze_timeout_min", 10) or 0)
        if freeze_min > 0 and (now - self._wave_changed_at) >= freeze_min * 60.0:
            if not self.frozen:
                self.frozen = True
                self.log(
                    f"Battle frozen at Wave {wave} for {freeze_min}+ min",
                    event="battle_frozen",
                    wave=wave,
                    minutes=freeze_min,
                )
            if not self._freeze_notified:
                self._freeze_notified = True
                self._notify(f"Battle frozen at Wave {wave} for {freeze_min}+ min")

    def _step_hud_meta(self, frame: np.ndarray, now: float) -> None:
        """Passively read battle Tier + top-left HUD coin balance every ~15s for live Coins/hr."""
        if now - self._hud_meta_last_scan < _HUD_META_SCAN_INTERVAL_SEC:
            return
        self._hud_meta_last_scan = now
        try:
            meta = detectors.read_battle_hud_meta(frame)
        except Exception:
            return
        if meta.get("tournament"):
            self._battle_is_tournament = True
        tier = meta.get("tier")
        if isinstance(tier, int) and self.current_tier is None:
            self.current_tier = tier
        coins = meta.get("coins")
        coins_raw = meta.get("coins_raw")
        if isinstance(coins, (int, float)) and coins >= 0:
            cval = float(coins)
            now_wall = time.time()
            fmt_raw = str(coins_raw) if coins_raw else run_rules.format_coins(cval)

            if self._run_start_coins is None:
                self._run_start_coins = cval
                self._run_start_coins_at = now_wall
                self._low_coins_streak = 0
                self._high_coins_streak = 0
                self._pending_coin_val = None
                self.current_coins = cval
                self.current_coins_raw = fmt_raw
                return

            def _consistent_pending(val: float) -> bool:
                p = self._pending_coin_val
                return p is not None and (p == 0.0 if val == 0.0 else abs(val - p) / max(val, p, 1.0) <= 0.15)

            # Lower reading: require 3 consecutive consistent readings before rebasing (blocks 1-2 frame OCR dips,
            # while allowing a genuinely bad high initial baseline like 662.5T -> 66.25T to self-heal).
            if cval < self._run_start_coins or (self.current_coins is not None and cval < self.current_coins):
                self._high_coins_streak = 0
                self._low_coins_streak = (self._low_coins_streak + 1) if _consistent_pending(cval) else 1
                self._pending_coin_val = cval
                if self._low_coins_streak >= 3:
                    self._run_start_coins = cval
                    self._run_start_coins_at = now_wall
                    self._low_coins_streak = 0
                    self._pending_coin_val = None
                    self.current_coins = cval
                    self.current_coins_raw = fmt_raw
                    self.live_coins_per_hour = None
                    self.live_coins_per_hour_fmt = None
                return

            # Upward jump > 1.5x: require 2 consecutive consistent readings before accepting (blocks 1-frame spikes
            # while allowing a bad low initial baseline like 6.25T -> 66.25T or long-pause growth to recover).
            if self.current_coins is not None and self.current_coins >= 1e6 and cval > self.current_coins * 1.5:
                self._low_coins_streak = 0
                self._high_coins_streak = (self._high_coins_streak + 1) if _consistent_pending(cval) else 1
                self._pending_coin_val = cval
                if self._high_coins_streak < 2:
                    return
                self._high_coins_streak = 0
                self._pending_coin_val = None
                # Confirmed upward jump (>1.5x): always rebase cleanly so a decimal-drop misread
                # (e.g. 6.62T -> 662T twice) never inflates Coins/hr as fake earnings.
                self._run_start_coins = cval
                self._run_start_coins_at = now_wall
                self.current_coins = cval
                self.current_coins_raw = fmt_raw
                self.live_coins_per_hour = None
                self.live_coins_per_hour_fmt = None
                return

            self._low_coins_streak = 0
            self._high_coins_streak = 0
            self._pending_coin_val = None
            self.current_coins = cval
            self.current_coins_raw = fmt_raw
            if self._run_start_coins_at is not None:
                dt = now_wall - self._run_start_coins_at
                delta = cval - self._run_start_coins
                if dt >= 60.0 and delta > 0:
                    cph = delta / (dt / 3600.0)
                    self.live_coins_per_hour = cph
                    self.live_coins_per_hour_fmt = run_rules.format_coins(cph)

    def _record_run_ended(self, frame: np.ndarray) -> dict[str, Any] | None:
        """Passively scrape GAME STATS once per run end, log to telemetry, and notify."""
        if self._stats_logged_for_run:
            return None
        try:
            parsed = detectors.read_end_stats(frame)
        except Exception:
            parsed = None
        if not parsed:
            return None

        self._stats_logged_for_run = True
        now_wall = time.time()
        duration_sec: float | None = None
        duration_exact = bool(self._run_start_exact)
        if self._run_started_at is not None and now_wall >= self._run_started_at:
            duration_sec = round(now_wall - self._run_started_at, 1)
        self._run_started_at = None
        self._run_start_exact = False
        self._reset_live_coins()

        tier = parsed["tier"] if parsed.get("tier") is not None else self.current_tier
        wave = parsed["wave"] if parsed.get("wave") is not None else self.current_wave
        if tier is not None:
            self.current_tier = tier

        total_coins = parsed.get("total_coins")
        coins_per_hour: float | None = None
        if (
            duration_exact
            and parsed.get("coins_verified", True)
            and isinstance(total_coins, (int, float))
            and total_coins > 0
            and duration_sec is not None
            and duration_sec >= 30.0
        ):
            coins_per_hour = total_coins / (duration_sec / 3600.0)

        rules = self._rules_cfg()
        snap = self._profile_store.snapshot()
        active_prof = self._profile_store.get(snap.get("active_id"))
        profile_label = (
            active_prof["name"]
            if active_prof is not None
            else str(rules.get("profile_name") or "").strip()
        )
        profile_id = active_prof["id"] if active_prof is not None else None
        record: dict[str, Any] = {
            "ts": round(now_wall, 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now_wall)),
            "event": "run_ended",
            "tier": tier,
            "wave": wave,
            "highest_wave": parsed.get("highest_wave"),
            "killed_by": parsed.get("killed_by"),
            "coins_raw": parsed.get("coins_raw"),
            "ad_coins_raw": parsed.get("ad_coins_raw"),
            "total_coins_raw": parsed.get("total_coins_raw"),
            "coins_earned": parsed.get("coins_earned"),
            "ad_coins_earned": parsed.get("ad_coins_earned"),
            "total_coins": total_coins,
            "coins_verified": bool(parsed.get("coins_verified", False)),
            "duration_sec": duration_sec,
            "duration_exact": duration_exact,
            "coins_per_hour": coins_per_hour,
            "coins_per_hour_fmt": run_rules.format_coins(coins_per_hour) if coins_per_hour else None,
            "profile": profile_label,
            "profile_id": profile_id,
            "profile_name": profile_label or None,
        }
        summary = run_rules.format_death_toast(record)
        record["msg"] = f"Run ended: {summary}"

        self.log(
            record["msg"],
            event="run_ended",
            profile_id=profile_id,
            profile_name=profile_label or None,
            tier=tier,
            wave=wave,
            highest_wave=parsed.get("highest_wave"),
            killed_by=parsed.get("killed_by"),
            coins_raw=parsed.get("coins_raw"),
            ad_coins_raw=parsed.get("ad_coins_raw"),
            total_coins_raw=parsed.get("total_coins_raw"),
            coins_earned=parsed.get("coins_earned"),
            ad_coins_earned=parsed.get("ad_coins_earned"),
            total_coins=total_coins,
            coins_verified=bool(parsed.get("coins_verified", False)),
            duration_sec=duration_sec,
            duration_exact=duration_exact,
            coins_per_hour=coins_per_hour,
            coins_per_hour_fmt=record["coins_per_hour_fmt"],
            profile=profile_label,
        )
        if bool(rules.get("notify_on_death", True)):
            self._notify(summary)
        return record

    def _step_ad_gems(self, frame: np.ndarray, now: float) -> None:
        ad_cfg = self._cfg["ad_gems"]
        if not ad_cfg["enabled"]:
            self.ad_status = "off"
            return
        if now < self.ad_cooldown_until:
            self.ad_status = f"cooldown ({int(self.ad_cooldown_until - now)}s)"
            return

        mode = self._cfg["mode"]
        if mode == "ocr":
            if self.ad_pending_due_at is not None:
                if now >= self.ad_pending_due_at:
                    rect = self.ad_visible_hit.rect if self.ad_visible_hit is not None else None
                    self._collect_ad_gem(trigger="ocr", rect=rect)
                    return
                self.ad_status = f"tapping in {self.ad_pending_due_at - now:.1f}s"
                return

            if now - self.ad_last_scan >= _AD_SCAN_INTERVAL_SEC:
                self.ad_last_scan = now
                try:
                    hit = detectors.detect_ad_gem(frame)
                except Exception as exc:
                    self.ad_status = "ocr error"
                    self.log(f"Ad Gem OCR failed: {exc}", event="ad_gem_error", trigger="ocr", error=str(exc))
                    hit = None
                if hit is not None:
                    self.ad_visible_hit = hit
                    dmin, dmax = self._ad_delay_sec
                    delay = self._rng.uniform(float(dmin), float(dmax))
                    self.ad_pending_due_at = now + delay
                    self.ad_status = f"tapping in {delay:.1f}s"
                    self.log(
                        f"Ad Gem spotted ({hit.text}), tapping in {delay:.1f}s",
                        event="ad_gem_spotted",
                        ocr_text=hit.text,
                        rect=list(hit.rect),
                        delay_sec=round(delay, 2),
                    )
                    if delay <= 0.05:
                        self._collect_ad_gem(trigger="ocr", rect=hit.rect)
                    return
                self.ad_visible_hit = None

            self.ad_status = "watching"
            return

        if now >= self.ad_next_timer_at:
            self._collect_ad_gem(trigger="timer")
            return
        self.ad_status = "timer armed"

    def _clear_home_ad_gem(self) -> None:
        self._home_ad_due_at = None
        self._home_ad_verify_at = None

    def _settle_home_ad_gem_for_battle(self) -> None:
        """Battle took the screen: drop a pending Home tap; a tap awaiting its check stays unverified."""
        if self._home_ad_verify_at is not None:
            self.ad_cooldown_until = max(self.ad_cooldown_until, time.monotonic() + _AD_COOLDOWN_SEC)
            self.log(
                "Home Ad Gem claim unverified (battle started)",
                event="ad_gem_unverified",
                context="home",
                reason="battle_started",
            )
        self._clear_home_ad_gem()

    def _step_home_ad_gem(self, frame: np.ndarray, now: float, *, waiting_why: str) -> None:
        """Off-battle harvest: claim the Home rail Ad Gem, the Home-screen form of the battle Ad Gem."""
        if not self._cfg["ad_gems"]["enabled"]:
            self._clear_home_ad_gem()
            self.ad_status = "off"
            return
        if self._home_ad_verify_at is not None:
            if now >= self._home_ad_verify_at:
                self._verify_home_ad_gem()
            else:
                self.ad_status = "verifying (home)"
            return
        if now < self.ad_cooldown_until:
            self.ad_status = f"cooldown ({int(self.ad_cooldown_until - now)}s)"
            return
        if self._cfg["mode"] != "ocr":
            self.ad_status = f"waiting ({waiting_why})"
            return
        if self._home_ad_due_at is not None:
            if now >= self._home_ad_due_at:
                self._collect_home_ad_gem()
                return
            self.ad_status = f"tapping in {self._home_ad_due_at - now:.1f}s (home)"
            return
        if now - self.ad_last_scan < _AD_SCAN_INTERVAL_SEC:
            return
        self.ad_last_scan = now
        try:
            hit = detectors.detect_ad_gem(frame, search_roi=detectors.REF_HOME_AD_GEM_ROI)
            on_home = hit is not None and screens.identify(frame).name == "home"
        except Exception as exc:
            self.ad_status = "ocr error"
            self.log(f"Home Ad Gem OCR failed: {exc}", event="ad_gem_error", trigger="ocr", context="home", error=str(exc))
            return
        if hit is None:
            self.ad_status = "watching (off-battle)"
            return
        if not screens.validate_home_ad_gem(hit.text, hit.rect, frame.shape):
            self.ad_status = "waiting (label not allowed)"
            return
        if not on_home:
            self.ad_status = "waiting (not home)"
            return
        dmin, dmax = self._ad_delay_sec
        delay = self._rng.uniform(float(dmin), float(dmax))
        self._home_ad_due_at = now + delay
        self.ad_status = f"tapping in {delay:.1f}s (home)"
        self.log(
            f"Home Ad Gem spotted ({hit.text}), tapping in {delay:.1f}s",
            event="ad_gem_spotted",
            context="home",
            ocr_text=hit.text,
            rect=list(hit.rect),
            delay_sec=round(delay, 2),
        )
        if delay <= 0.05:
            self._collect_home_ad_gem()

    def _fail_home_ad_gem(self, status: str, msg: str, **fields: Any) -> None:
        self._clear_home_ad_gem()
        self._fail_ad_attempt()
        self.ad_status = status
        self.log(msg, context="home", **fields)

    def _collect_home_ad_gem(self) -> None:
        """Menu tap: fresh ADB frame, game in front, identified Home, re-detected CLAIM, 16px inset."""
        self._home_ad_due_at = None
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self._fail_home_ad_gem("capture error", f"Home Ad Gem capture failed: {exc}", event="ad_gem_error", error=str(exc))
            return
        fg_ok, fg_why = self._check_foreground(input_display)
        if not fg_ok:
            self._fail_home_ad_gem(
                f"skipped ({fg_why})", f"Home Ad Gem skipped: {fg_why}", event="ad_gem_skipped", reason=fg_why
            )
            return
        try:
            screen_name = screens.identify(fresh).name
            hit = detectors.detect_ad_gem(fresh, search_roi=detectors.REF_HOME_AD_GEM_ROI) if screen_name == "home" else None
        except Exception as exc:
            self._fail_home_ad_gem("ocr error", f"Home Ad Gem OCR recheck failed: {exc}", event="ad_gem_error", error=str(exc))
            return
        if screen_name != "home":
            self._fail_home_ad_gem(
                "skipped (not home)", f"Home Ad Gem skipped: screen is {screen_name}", event="ad_gem_skipped", reason="not_home"
            )
            return
        if hit is None:
            self._fail_home_ad_gem("offer gone", "Home Ad Gem disappeared before tap", event="ad_gem_gone")
            return
        if not screens.validate_home_ad_gem(hit.text, hit.rect, fresh.shape):
            self._fail_home_ad_gem(
                "skipped (label not allowed)",
                f"Home Ad Gem skipped: label {hit.text!r} at {list(hit.rect)} not allowed",
                event="ad_gem_skipped",
                reason="label_not_allowed",
            )
            return
        pt = detectors.sample_interior_point(hit.rect, inset_px=_MENU_TAP_INSET_PX, rng=self._rng)
        res = self._dispatch_menu_tap(pt, fresh, reason="ad_gem:home", input_display=input_display)
        if res is None:
            self._clear_home_ad_gem()
            self._fail_ad_attempt()
            return
        self._home_ad_verify_at = time.monotonic() + _HOME_AD_VERIFY_SEC
        self.ad_status = "verifying (home)"
        self.log(
            f"Home Ad Gem tapped at {res['x']},{res['y']}",
            event="ad_gem_tapped",
            context="home",
            x=res["x"],
            y=res["y"],
        )

    def _verify_home_ad_gem(self) -> None:
        """Post-condition: still on Home and the CLAIM button is gone. Only then does it count."""
        self._home_ad_verify_at = None
        self.ad_cooldown_until = time.monotonic() + _AD_COOLDOWN_SEC
        try:
            fresh, _input_display = self._grab_verified_frame()
            screen_name = screens.identify(fresh).name
            still_there = detectors.detect_ad_gem(fresh, search_roi=detectors.REF_HOME_AD_GEM_ROI) is not None
        except Exception as exc:
            self.ad_status = "unverified (home)"
            self.log(f"Home Ad Gem claim unverified: {exc}", event="ad_gem_unverified", context="home", error=str(exc))
            return
        if screen_name == "home" and not still_there:
            self.ad_count += 1
            self.ad_status = "collected (home)"
            self.log(
                "Ad Gem collected (home)",
                event="home_ad_gem_collected",
                trigger="ocr",
                context="home",
                count=self.ad_count,
            )
            return
        why = "button_still_shown" if screen_name == "home" else f"screen_{screen_name}"
        self.ad_status = "unverified (home)"
        self.log(f"Home Ad Gem claim unverified ({why})", event="ad_gem_unverified", context="home", reason=why)

    def _step_floating_gems(self, frame: np.ndarray, now: float) -> None:
        fg_cfg = self._cfg["floating_gems"]
        if not fg_cfg["enabled"]:
            self.fg_status = "off"
            return
        if now < self.fg_cooldown_until:
            self.fg_status = f"cooldown ({int(self.fg_cooldown_until - now)}s)"
            return

        mode = self._cfg["mode"]
        if mode == "ocr":
            if now - self.fg_last_scan >= _FG_SCAN_INTERVAL_SEC:
                self.fg_last_scan = now
                hit = detectors.detect_floating_gem(frame)
                if hit is not None:
                    self.log(
                        f"Floating Gem spotted (score {hit.score})",
                        event="floating_gem_spotted",
                        score=hit.score,
                        center=list(hit.center),
                    )
                    self._collect_floating_gem(trigger="vision", detected=hit)
                    return
            self.fg_status = "watching"
            return

        if now >= self.fg_next_timer_at:
            self._collect_floating_gem(trigger="timer")
            return
        self.fg_status = "timer armed"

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

    def status(self) -> dict[str, Any]:
        """Minimal status payload matching the shared /api/status contract."""
        availability = self.routine_availability()  # may OCR the preview: outside the collector lock
        with self._lock:
            now = time.monotonic()
            mode = self._cfg["mode"]
            ad_cfg = self._cfg["ad_gems"]
            fg_cfg = self._cfg["floating_gems"]

            fw, fh = self._frames.last_frame_size or (
                self._cfg["screen"]["width"],
                self._cfg["screen"]["height"],
            )

            # Refresh battle HUD indicator passively from latest preview frame when idle
            battle_live = self.battle_live
            menu_state = self.menu_state
            blocker = self.foreground_blocker
            if not self.running:
                preview = getattr(self._frames, "last_frame", None)
                if preview is not None:
                    menu_state = detectors.side_menu_state(preview)
                    battle_live = (not self._cfg["safety"]["battle_only"]) or menu_state in ("closed", "open")
                    if battle_live:
                        self.foreground_blocker = None
                        blocker = None

            ad_status = "off" if not ad_cfg["enabled"] else (self.ad_status if self.running else "stopped")
            fg_status = "off" if not fg_cfg["enabled"] else (self.fg_status if self.running else "stopped")
            flow_cfg = self._cfg.get("run_flow", {})
            flow_any = self._flow_any_enabled(flow_cfg)
            flow_status = "off" if not flow_any else (self._nav.nav_state if self.running else "stopped")
            rules_cfg = self._rules_cfg()
            elapsed_sec: float | None = None
            if battle_live and self._run_started_at is not None:
                elapsed_sec = max(0.0, round(time.time() - self._run_started_at, 1))

            store_snap = self._profile_store.snapshot()
            by_id = {p["id"]: p for p in store_snap.get("profiles") or []}
            active_id = store_snap.get("active_id")
            queued_id = store_snap.get("queued_id")
            active_prof = by_id.get(active_id)
            queued_prof = by_id.get(queued_id)
            nxt = preview_next(
                self._now_local_fn(), store_snap,
                tournament_open=self._nav._last_tournament_open,
                global_finish_and_stop=bool(rules_cfg.get("finish_and_stop", False)),
            )
            next_prof = by_id.get(nxt["id"])
            if nxt["hold"] is None:
                # Same global run-start rules navigation applies before BATTLE / RETRY.
                rule_hold = self._nav._legacy_guard(
                    rules_cfg, profile=next_prof, detected_tier=self.current_tier, check_tier=False, has_tier_arrows=False,
                )
                if rule_hold is not None:
                    nxt = {**nxt, "source": None, "hold": rule_hold}
            # nav's GAME STATS guard and RETRY decision, from the same functions and arguments nav.step uses.
            tier_hold = self._nav._legacy_guard(
                rules_cfg, profile=next_prof or active_prof, detected_tier=self.current_tier,
                check_tier=True, has_tier_arrows=False,
            )
            retry_ok = should_direct_retry(
                active_prof, next_prof, hold_reason=nxt["hold"] or tier_hold,
                presets_verified=next_prof is not None and presets_match(
                    next_prof, self._nav.verified_cards_preset, self._nav.verified_modules_preset,
                ),
                tier_verified=next_prof is not None and tier_matches(
                    next_prof, self.current_tier, ceiling_reached=self._nav.ceiling_tier_reached,
                ),
                queue_pending=bool(queued_id) and (next_prof is None or queued_id != next_prof["id"]),
            )

            metrics_snap = self._telemetry.snapshot()
            all_time = metrics_snap["all_time"]
            screen_name = (
                "battle"
                if (not self.running and menu_state in ("closed", "open") and self._nav.current_screen == "unknown")
                else self._nav.current_screen
            )

            return {
                "running": self.running,
                "mode": mode,
                "ad_gems": {
                    "enabled": bool(ad_cfg["enabled"]),
                    "timer_interval_sec": float(ad_cfg["timer_interval_sec"]),
                    "status": ad_status,
                    "next_timer_sec": max(0.0, round(self.ad_next_timer_at - now, 1))
                    if self.running and mode == "timer" and ad_cfg["enabled"]
                    else None,
                    "count": self.ad_count,
                },
                "floating_gems": {
                    "enabled": bool(fg_cfg["enabled"]),
                    "timer_interval_sec": float(fg_cfg["timer_interval_sec"]),
                    "status": fg_status,
                    "next_timer_sec": max(0.0, round(self.fg_next_timer_at - now, 1))
                    if self.running and mode == "timer" and fg_cfg["enabled"]
                    else None,
                    "count": self.fg_count,
                },
                "run_flow": {
                    "auto_home": bool(flow_cfg.get("auto_home")),
                    "auto_battle": bool(flow_cfg.get("auto_battle")),
                    "auto_retry": bool(flow_cfg.get("auto_retry")),
                    "auto_resume": bool(flow_cfg.get("auto_resume")),
                    "status": flow_status,
                    "runs_restarted": self._nav.runs_restarted,
                    "holding": bool(self._nav.hold_reason),
                    "hold_reason": self._nav.hold_reason,
                    "runs_logged": int(all_time["runs_completed"]),
                },
                "run_rules": {
                    "profile_name": str(rules_cfg.get("profile_name", "")),
                    "finish_and_stop": bool(rules_cfg.get("finish_and_stop", False)),
                    "max_runs": int(rules_cfg.get("max_runs", 0) or 0),
                    "expected_tier": int(rules_cfg.get("expected_tier", 0) or 0),
                    "no_start_enabled": bool(rules_cfg.get("no_start_enabled", False)),
                    "no_start_from": str(rules_cfg.get("no_start_from", "23:00")),
                    "no_start_until": str(rules_cfg.get("no_start_until", "07:00")),
                    "freeze_timeout_min": int(rules_cfg.get("freeze_timeout_min", 10) or 0),
                    "notify_on_death": bool(rules_cfg.get("notify_on_death", True)),
                },
                "profile": {
                    "active_id": active_id,
                    "active_name": active_prof["name"] if active_prof else None,
                    "active_kind": active_prof["kind"] if active_prof else None,
                    "queued_id": queued_id,
                    "queued_name": queued_prof["name"] if queued_prof else None,
                    "auto_continue": bool(store_snap.get("auto_continue", True)),
                    "next_id": nxt["id"],
                    "next_name": next_prof["name"] if next_prof else None,
                    "next_source": nxt["source"],
                    "next_wait": nxt["wait_reason"],
                    "next_hold": nxt["hold"],
                    "done": {pid: why for pid, p in by_id.items() if (why := done_reason(p)) is not None},
                    "screen": screen_name,
                    "nav_state": self._nav.nav_state,
                    "verified_cards": self._nav.verified_cards_preset,
                    "verified_modules": self._nav.verified_modules_preset,
                },
                "telemetry": {
                    "session_id": self._telemetry.session_id,
                    "iteration_id": self._telemetry.iteration_id,
                    "all_time_gems": int(all_time["total_gems"]),
                    "all_time_runs": int(all_time["runs_completed"]),
                },
                "stream": {
                    "backend": self._frames.active_backend,
                    "frame_size": [int(fw), int(fh)],
                    "error": self._frames.last_error,
                },
                "battle": {
                    "live": bool(battle_live),
                    "menu_state": menu_state,
                    "blocker": blocker,
                    # The last run's wave only; current_wave itself stays for the run ledger and Setup Test.
                    "wave": None if screen_name in _OFF_BATTLE_SCREENS else self.current_wave,
                    "tier": self.current_tier,
                    "elapsed_sec": elapsed_sec,
                    "frozen": self.frozen,
                    "coins_raw": self.current_coins_raw,
                    "live_coins_per_hour": self.live_coins_per_hour,
                    "live_coins_per_hour_fmt": self.live_coins_per_hour_fmt,
                },
                "scan": self._scanner.status(),
                "setup_test": self._setup_tester.status(),
                "routines": {
                    "auto_sync_history": bool(self._routines_cfg().get("auto_sync_history", False)),
                    "auto_claim_daily": bool(self._routines_cfg().get("auto_claim_daily", False)),
                    "auto_claim_guild": bool(self._routines_cfg().get("auto_claim_guild", False)),
                    "auto_claim_event": bool(self._routines_cfg().get("auto_claim_event", False)),
                    "history_interval_min": int(self._routines_cfg().get("history_interval_min", 60) or 60),
                    "daily_interval_min": int(self._routines_cfg().get("daily_interval_min", 30) or 30),
                    "guild_interval_min": int(self._routines_cfg().get("guild_interval_min", 60) or 60),
                    "event_interval_min": int(self._routines_cfg().get("event_interval_min", 30) or 30),
                    "availability": availability,
                },
                "battle_menu": self.battle_menu_status(),
                "run_outlook": run_outlook(
                    running=self.running, flow=flow_cfg, screen=screen_name, resume_pending=self._nav.resume_pending,
                    hold_reason=self._nav.hold_reason, pending_start=bool(self._nav.pending_start_ids),
                    next_hold=nxt["hold"], tier_hold=tier_hold, retry_ok=retry_ok,
                    run_settled=self._stats_logged_for_run and self.current_tier is not None,
                    foreground_blocker=blocker, scan_queued=self._scanner.queued,
                ),
                "recent": self._telemetry.recent(limit=20),
            }
