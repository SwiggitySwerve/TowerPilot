"""BattleMenuRoutine engine: the state machine, every tap gate and the verified open/return steps.

Every safety-relevant function (_safe_tap, _home_tap_refusal, the verified return/dismiss taps) lives here;
the per-routine workers in the sibling modules only call them through the routine object.
Import graph, one way: geometry / constants / vision <- workers <- engine <- battle_menu facade.
"""
from __future__ import annotations

import copy
import re
import threading
import time
from typing import Any, Callable

import numpy as np

from towerpilot import detectors, frame_compare, loadouts, ocr, reference_frames, screens
from towerpilot.enums import RoutineEntry, RoutinePhase
from towerpilot.gates import FrameRefusal, verified_frame
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX, TapRefused
from towerpilot.routines import registry
from towerpilot.routines import cards, daily, event, guild, history, modules, store
from towerpilot.routines.constants import (
    _MAX_CLAIMS_PER_RUN,
    _MAX_FAILURES,
    _MAX_RETURN_ATTEMPTS,
    _MAX_REWARD_TAPS,
    _MAX_UNVERIFIED_CLAIMS,
    _REWARD_WAIT_TICKS,
    _STEP_DELAY_SEC,
)
from towerpilot.routines.geometry import (
    _TASK_ICON_RECTS,
    REF_FORBIDDEN_EXIT,
    REF_FORBIDDEN_GUILD_LEAVE,
    REF_FORBIDDEN_GUILD_STORE,
    REF_FORBIDDEN_STORE,
    REF_MENU_CLOSE,
    REF_OVERLAY_HEADER,
    REF_RETURN_BAR,
    REF_REWARD_PRIZE_BAND,
    REF_REWARD_SKIP_BUTTON,
    REF_UNVERIFIED_MENU_ROWS,
    RevealDismiss,
    SideMenuLayout,
    _pt_in_rect,
    _REVEAL_GEM_PRIZE_RE,
    home_history_icon_seen,
    reveal_dismiss,
    read_side_menu_layout,
    tournament_menu_layout,
)
from towerpilot.routines.history import BattleHistoryStore
from towerpilot.routines.vision import _has_dangerous_overlay_text, _home_tap_fit, _inset_refusal


VALID_TASKS = registry.task_ids()
_RESTORE_OWED_STEPS = 20  # steps a run may spend owing clear reads after a prompt read, before it aborts

# Off-battle the same overlays open from Home (Event / Guild from the left rail, Daily Missions from the
# top-right MISSIONS button, Battle History from the right-rail History icon, Store Gift from the bottom-bar
# Store tab): task -> (Home entry / overlay name, header token on the opened screen)
_HOME_RAIL_ENTRY: dict[str, tuple[str, str]] = registry.home_entry_map()
# Battle-only routines' screens the popup escape can leave by their return bar when the routine aborts over them
_BATTLE_ONLY_OVERLAY: dict[str, str] = {"cards": "battle_cards", "modules": "battle_modules"}
HOME_ENTRY_TASKS = tuple(_HOME_RAIL_ENTRY)
# Home-entry taps are menu taps: a 16px inset that still holds after the tapper's jitter and press drift
_HOME_TAP_MARGIN_PX = 16 + TAP_JITTER_PX + TAP_DRIFT_PX
# A Home SKIP gate re-read that could not read the reveal (OCR failed, or SKIP / NEXT missed): no tap, look again
_REVEAL_UNREAD = "reward reveal not re-read"
_SIDE_MENU_CAPTURE_MIN_GAP_SEC = 60.0
_ICON_INSET_PX = 12

if set(_TASK_ICON_RECTS) != set(VALID_TASKS):
    raise RuntimeError(
        "routine registry and _TASK_ICON_RECTS disagree: "
        f"{sorted(set(VALID_TASKS) ^ set(_TASK_ICON_RECTS))} need an icon rect in routines/geometry.py"
    )

_TASK_LABELS: dict[str, str] = registry.labels()

# Per-routine workers: step_work(rt, fresh, disp, now). Keys must be exactly the registry's task ids.
WORKERS = {
    "history": history.step_work,
    "cards": cards.step_work,
    "modules": modules.step_work,
    "daily_quests": daily.step_work,
    "guild_rewards": guild.step_work,
    "event_missions": event.step_work,
    store.TASK: store.step_work,
}
# Per-routine scan cursor factories: start() gives the task a fresh cursor (None for stateless workers)
WORKER_CURSORS = {
    "history": history.new_cursor,
    "modules": modules.new_cursor,
    "event_missions": event.new_cursor,
    "guild_rewards": guild.new_cursor,
    "daily_quests": daily.new_cursor,
    store.TASK: store.new_cursor,
}
# Store Gift taps that are not on the Store (the side menu toggle, the cart icon, the Home cart tab); every other tap
# the routine makes, its way back included, must carry a store_* target that passes store.tap_refusal
_STORE_NON_STORE_REASONS = frozenset({
    "battle_menu:open", "battle_menu:close", f"battle_menu:open_{store.TASK}", f"battle_menu:home_open_{store.TASK}",
})

if set(WORKERS) != set(VALID_TASKS):
    raise RuntimeError(
        "routine registry and engine WORKERS disagree: "
        f"{sorted(set(VALID_TASKS) ^ set(WORKERS))} need a worker module in routines/"
    )


class BattleMenuRoutine:
    """Single-step-per-tick controller for safe in-battle Side Menu routines."""

    name = "routine"

    def __init__(
        self,
        *,
        grab_verified_frame: Callable[[], tuple[np.ndarray, int | None]],
        check_foreground: Callable[[int | None], tuple[bool, str]],
        tap: Callable[..., dict[str, Any] | None],
        swipe: Callable[..., dict[str, Any] | None],
        log: Callable[..., Any],
        history_store: BattleHistoryStore,
        account_store: loadouts.AccountStore,
        notify: Callable[[str], None] | None = None,
        on_finish: Callable[[str, float, bool], None] | None = None,
        stop_event: threading.Event | None = None,
        user_interrupted: Callable[[], bool] | None = None,
        step_delay_sec: float = _STEP_DELAY_SEC,
        lines_fn: Callable[[list[np.ndarray]], list[list[tuple[int, int, str]]]] | None = None,
        button_ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
        parse_modules_fn: Callable[[np.ndarray], dict[str, Any]] | None = None,
        parse_detail_fn: Callable[[np.ndarray], dict[str, Any] | None] | None = None,
        detect_mod_inv_fn: Callable[[np.ndarray], dict[str, Any]] | None = None,
    ) -> None:
        self._grab = grab_verified_frame
        self._check_fg = check_foreground
        self._tap = tap
        self._swipe_fn = swipe
        self._swipe_ended_at: float | None = None  # monotonic, this step's last swipe
        self._log = log
        self._history_store = history_store
        self._account_store = account_store
        self._notify = notify
        # Called with (task, monotonic time, ok) when a routine finishes (ok) or aborts, however it was started; a cancel
        # is no finish
        self._on_finish = on_finish
        self._stop_event = stop_event or threading.Event()
        self._user_interrupted = user_interrupted
        self._step_delay_sec = step_delay_sec
        self._lines_fn = lines_fn
        self._button_ocr_fn = button_ocr_fn
        self._parse_modules_fn = parse_modules_fn
        self._parse_detail_fn = parse_detail_fn
        self._detect_mod_inv_fn = detect_mod_inv_fn

        self._lock = threading.RLock()
        self.active: bool = False
        self.task: str | None = None
        self.entry: str = RoutineEntry.BATTLE
        self.phase: str = RoutinePhase.IDLE
        self.detail: str = ""
        self.error: str | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_completed_at: dict[str, float] = {}
        # Set by _safe_tap: its last call's gate passed (True) or refused (False) the tap; None for a SKIP whose reveal
        # re-read was unreadable (retried, not refused)
        self._tap_gate_passed: bool | None = False
        # Set by _safe_tap: its last call's tap may have reached the game, a reply included or lost (TapRefused, sent)
        self._tap_maybe_sent: bool = False
        self._last_side_menu_capture_at = float("-inf")
        self._unknown_side_menu_notified = False
        self.last_results: dict[str, dict[str, Any]] = {}
        self._trigger: str = "manual"
        self._reset_run_state()

    def _reset_run_state(self) -> None:
        self._next_step_at: float = 0.0
        self._failures: int = 0
        self._toggle_taps: int = 0
        self._close_attempts = 0
        self._unsent_taps = 0
        self._stall_reason: str | None = None
        self._return_attempts: int = 0
        self._return_taps_sent: int = 0
        self._return_prev: np.ndarray | None = None
        self._return_unread: str | None = None  # why the last look refused the return bar; the reason if looks run out
        self._restore_section = ""
        self._restore_swipes = 0
        self._restore_prev: np.ndarray | None = None
        self._restore_stills = 0
        self._restore_blocked_reads = 0  # this run's reads that showed a prompt over the overlay
        self._restore_clear_owed = 0  # clear reads still needed after one, before any drag or return tap
        self._restore_owed_steps = 0  # steps spent owing them
        self._restore_prompt = ""  # what that read showed
        self._page: int = 0
        self._claims_done: int = 0
        self._claim_attempts: int = 0
        self._pending_claim: dict[str, Any] | None = None
        # A settled chest claim (Guild, Weekly Challenge) whose reveal may still open: a reveal then counts it, once, if
        # it was not counted already
        self._unrevealed_claim: dict[str, Any] | None = None
        self._resume_work_after_reveal: bool = False
        self._unverified_streak: int = 0
        self._accumulated_runs: list[dict[str, Any]] = []
        self._seen_keys: set[tuple[Any, ...]] = set()
        self._seen_items: set[str] = set()
        self._waiting_dismiss: bool = False
        self._reward_waits: int = 0
        self._reward_taps: int = 0
        self._cancelling: bool = False
        self._abort_reason_after_return: str | None = None
        self._menu_tap_frame: np.ndarray | None = None
        # The overlay ('event' / 'guild' / 'daily' / 'history' / 'store') a routine opened from the battle, or from
        # Home (not the Store), may have left open when it aborted past opening it; `entry` says which. The collector's
        # popup escape may return from that one screen only while this names it (cleared on the next start, the battle
        # HUD back, a known screen, the episode's end, or a stop).
        self.left_overlay: str | None = None
        self._home_overlay_verified: bool = False  # a cancel or wrong header reaches RETURN_TO_GAME without it
        self.cursor: Any = None

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self.active,
                "task": self.task,
                "phase": self.phase,
                "detail": self.detail,
                "error": self.error,
                "last_result": copy.deepcopy(self.last_result),
                "last_completed_at": dict(self.last_completed_at),
            }

    @property
    def trigger(self) -> str:
        """What started the current (or last) routine: manual, auto or claim_all."""
        return self._trigger

    def last_results_snapshot(self) -> dict[str, dict[str, Any]]:
        with self._lock:
            return copy.deepcopy(self.last_results)

    def start(
        self, task: str, *, battle_live: bool, trigger: str = "manual", entry: str = RoutineEntry.BATTLE, resync: bool = False
    ) -> dict[str, Any]:
        """`entry="battle"`: open via the live battle side menu. `entry="home"`: open via the Home rail.
        `resync` (Battle History only): replace the stored history with the game's whole list."""
        if task not in VALID_TASKS:
            raise ValueError(f"task must be one of {VALID_TASKS}")
        if resync and task != "history":
            raise ValueError("resync applies to Battle History only")
        if entry == RoutineEntry.HOME:
            if task not in HOME_ENTRY_TASKS:
                raise ValueError(f"{_TASK_LABELS[task]} has no Home entry")
        elif entry != RoutineEntry.BATTLE:
            raise ValueError("entry must be 'battle' or 'home'")
        elif not battle_live:
            raise RuntimeError("Battle Menu routines require a live battle on screen")
        with self._lock:
            if self.active:
                raise RuntimeError(f"Battle Menu routine already running ({self.task})")
            self.active = True
            self.task = task
            self.entry = entry
            if entry == RoutineEntry.HOME:
                self.phase = RoutinePhase.OPEN_HOME_TARGET
                self.detail = f"Opening {_TASK_LABELS[task]} from Home"
            else:
                self.phase = RoutinePhase.OPEN_MENU
                self.detail = f"Opening Battle Menu for {_TASK_LABELS[task]}"
            self.error = None
            self._reset_run_state()
            cursor_factory = WORKER_CURSORS.get(task)
            self.cursor = cursor_factory() if cursor_factory else None
            if resync:
                self.cursor.resync = True
            self._trigger = trigger
            where = ", from Home" if entry == RoutineEntry.HOME else ""
            self._log(
                f"Battle Menu routine started: {_TASK_LABELS[task]} ({trigger}{where})",
                event="battle_menu_started",
                task=task,
                trigger=trigger,
                entry=entry,
            )
            return self.status()

    @property
    def next_step_at(self) -> float | None:
        """Monotonic deadline for the collector to wake up for, only while this routine owns the screen."""
        return self._next_step_at if self.active else None

    @property
    def work_progress(self) -> tuple[int | str, ...]:
        """Bounded steps that advance during work. A changing OCR label or refused tap is not progress."""
        if self.phase == RoutinePhase.RETURN_TO_GAME and self._restore_swipes and self._restore_section != "finished":
            return self._restore_section, self._restore_swipes
        if self.phase != RoutinePhase.WORK:
            return ()
        cur = self.cursor
        if isinstance(cur, modules.ModuleCursor):
            return cur.slot_idx, cur.inv_top_swipes, cur.inv_page, cur.inv_taps
        if isinstance(cur, store.StoreCursor):
            return (cur.stage,)
        progress = (self._page, self._claim_attempts, self._claims_done)
        if isinstance(cur, (history.HistoryCursor, event.EventCursor)):
            return (*progress, cur.top_swipes)
        if isinstance(cur, daily.DailyCursor):
            return (*progress, cur.chest_swipes)
        if isinstance(cur, guild.GuildCursor) and self._pending_claim:
            # A sent chest retap extends the reveal window. A refusal only changes the next retry time.
            return (*progress, self._pending_claim.get("taps", 0))
        return progress

    def cancel(self, *, hard: bool = False, stall_reason: str | None = None) -> dict[str, Any]:
        """Drain an open overlay by verified return unless forced. Watchdog timeouts count as failed runs."""
        with self._lock:
            task = self.task
            if not self.active:
                return self.status()
            if stall_reason is not None:
                self._stall_reason = self._stall_reason or stall_reason
            if (
                not hard
                and self.phase
                in (RoutinePhase.WORK, RoutinePhase.RETURN_TO_GAME, RoutinePhase.CLOSE_MENU, RoutinePhase.VERIFY_HOME_TARGET)
                and not self._stop_event.is_set()
            ):
                self._cancelling = True
                self._waiting_dismiss = False
                if self._pending_claim and self._pending_claim.get("reveal_proves"):
                    # A delayed chest reveal still belongs to this claim while returning.
                    self._unrevealed_claim = dict(self._pending_claim)
                self._pending_claim = None
                if not (
                    self.task == "modules"
                    and self.phase == RoutinePhase.WORK
                    and self.cursor.substate in ("read_slot_detail", "verify_slot_closed", "read_inv_detail", "verify_inv_closed")
                ):
                    self.phase = RoutinePhase.RETURN_TO_GAME
                self.detail = "Cancelling — returning cleanly to battle"
                self._next_step_at = 0.0
                self._log(f"Battle Menu routine cancelling ({task})", event="battle_menu_cancelled", task=task)
                return self.status()
            if stall_reason is not None and not self._stop_event.is_set():
                # A stuck return may still have its own verified overlay up. Let the normal abort handoff decide.
                self._abort(self._stall_reason or stall_reason, notify=False)
                return self.status()
            self.active = False
            self.task = None
            self.phase = RoutinePhase.IDLE
            self.detail = ""
            self.error = None
            self._cancelling = False
            self._abort_reason_after_return = None
            self._menu_tap_frame = None
            self._log(f"Battle Menu routine cancelled ({task})", event="battle_menu_cancelled", task=task)
            return self.status()

    def _read_lines(self, img: np.ndarray, *, scale: float = 1.0) -> list[tuple[int, int, str]]:
        if self._lines_fn is not None:
            batches = self._lines_fn([img])
            return batches[0] if batches else []
        batches = ocr.read_lines([img], scale=scale, timeout=2.5)
        return batches[0] if batches else []

    def _read_crop_text(self, frame: np.ndarray, ref_rect: tuple[int, int, int, int]) -> str:
        x, y, w, h = detectors.scale_rect(ref_rect, frame.shape)
        crop = frame[y : y + h, x : x + w]
        if self._lines_fn is not None:
            return " ".join(t for _, _, t in self._read_lines(crop, scale=1.5)).upper()
        texts = ocr.read_texts([crop], scale=1.5, timeout=2.0)
        return (texts[0] if texts else "").upper()

    def _read_header(self, frame: np.ndarray) -> str:
        return self._read_crop_text(frame, REF_OVERLAY_HEADER)

    def _read_return_bar(self, frame: np.ndarray) -> str:
        return self._read_crop_text(frame, REF_RETURN_BAR)

    def _verified_grab_and_fg(self) -> tuple[np.ndarray, int | None] | None:
        result = verified_frame(self._grab, self._check_fg, self._stop_event)
        if isinstance(result, FrameRefusal):
            if result.kind == "stopped":
                self.cancel(hard=True)
            elif result.kind == "capture_failed":
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    self._abort_after_failures(f"capture failed: {result.error}")
            else:
                self._abort(f"foreground blocked: {result.detail}")
            return None
        if detectors.game_stats_layout(result.frame) is not None:
            # The run ended over this routine's screen, in whichever phase: GAME STATS is nav's, with no OCR or tap here
            self._abort("run ended (GAME STATS over the overlay)")
            return None
        return result.frame, result.input_display

    def _save_side_menu_reference(self, frame: np.ndarray) -> None:
        now = time.monotonic()
        if now - self._last_side_menu_capture_at >= _SIDE_MENU_CAPTURE_MIN_GAP_SEC:
            self._last_side_menu_capture_at = now
            reference_frames.save_reference_frame(frame, "side_menu")

    def _static_exit_area_shows_exit(self, frame: np.ndarray) -> bool:
        """A second read, of the static Exit fence's own area: any text there at all (the History icon has none), or
        no read, keeps the static fence."""
        x, y, w, h = detectors.scale_rect(REF_FORBIDDEN_EXIT, frame.shape)
        try:
            lines = self._read_lines(frame[y : y + h, x : x + w])
        except ocr.ERRORS:
            return True
        return any((text or "").strip() for _ly, _lx, text in lines)

    def _abort_unknown_side_menu(self, frame: np.ndarray, reason: str) -> None:
        self._save_side_menu_reference(frame)
        notify = not self._unknown_side_menu_notified
        self._unknown_side_menu_notified = True
        self._abort(reason, notify=notify)

    def _abort(self, reason: str, *, notify: bool = True, hand_off: bool = True) -> bool:
        task = self.task
        # Only phases entered after the overlay was verified open (OPEN_TARGET can abort before its tap is sent). From
        # Home the Store is a bottom-bar tab with no return bar, so it is never left for the escape; the other Home
        # screens only once their header was verified.
        opened = self.phase in (RoutinePhase.WORK, RoutinePhase.RETURN_TO_GAME)
        rail = _HOME_RAIL_ENTRY[task][0] if task in _HOME_RAIL_ENTRY else _BATTLE_ONLY_OVERLAY.get(task or "")
        escapable = self.entry == RoutineEntry.BATTLE or (rail != "store" and self._home_overlay_verified)
        # With clear reads still owed after a prompt, the overlay is the person's: the escape checks less than those reads
        hand = (
            hand_off and rail is not None and escapable and opened
            and not self._stop_event.is_set() and not self._restore_clear_owed
        )
        self.left_overlay = rail if hand else None
        self.active = False
        self.phase = RoutinePhase.ABORTED
        self.detail = reason
        self.error = reason
        self._cancelling = False
        self._abort_reason_after_return = None
        self._menu_tap_frame = None
        self._pending_claim = None
        self._unverified_streak = 0
        if task is not None:
            if self._on_finish is not None:
                self._on_finish(task, time.monotonic(), False)
            self.last_results[task] = {
                "at": round(time.time(), 3),
                "ok": False,
                "summary": reason,
                "trigger": self._trigger,
                "entry": str(self.entry),
                "claimed": None,
            }
        self._log(f"Battle Menu routine aborted ({task}): {reason}", event="battle_menu_aborted", task=task, reason=reason)
        if notify and callable(self._notify):
            try:
                self._notify(f"Battle Menu routine paused ({task}): {reason}")
            except Exception:
                pass
        return False

    def _abort_wrong_screen(self, expected: str, header: str) -> bool:
        """A worker found another screen than the icon it tapped: save that icon tap's menu frame, then return."""
        if self._menu_tap_frame is not None:
            self._save_side_menu_reference(self._menu_tap_frame)
            self._menu_tap_frame = None
        return self._abort_via_return(f"expected {expected}, saw '{header[:32]}'")

    def _abort_via_return(self, reason: str) -> bool:
        """Attempt bounded verified return-to-game before finalizing an abort, so overlays don't strand harvesting."""
        self._abort_reason_after_return = reason
        self._waiting_dismiss = False
        self._pending_claim = None
        self._return_attempts = 0
        self._return_unread = None
        self.phase = RoutinePhase.RETURN_TO_GAME
        self.detail = f"Returning to battle ({reason})"
        return True

    def _finish(self, result: dict[str, Any], summary: str) -> bool:
        task = self.task or "unknown"
        self._menu_tap_frame = None
        if self._stall_reason is not None:
            # The return succeeded, so there is no overlay to recover. The watch already notified the person.
            return self._abort(self._stall_reason, notify=False, hand_off=False)
        if self._cancelling:
            self.active = False
            self.task = None
            self.phase = RoutinePhase.IDLE
            self.detail = ""
            self.error = None
            self._cancelling = False
            return False
        if self._abort_reason_after_return:
            return self._abort(self._abort_reason_after_return, hand_off=False)
        self.active = False
        self.phase = RoutinePhase.DONE
        self.detail = summary
        self.error = None
        self.last_result = {"task": task, "summary": summary, **result}
        self.last_completed_at[task] = round(time.time(), 3)
        if self._on_finish is not None:
            self._on_finish(task, time.monotonic(), True)
        self.last_results[task] = {
            "at": self.last_completed_at[task],
            "ok": True,
            "summary": summary,
            "trigger": self._trigger,
            "entry": str(self.entry),
            "claimed": result.get("claimed"),
        }
        self._log(
            f"Battle Menu routine complete: {summary}",
            event="battle_menu_completed",
            task=task,
            entry=self.entry,
            **result,
        )
        return False

    def _safe_tap(
        self,
        pt: tuple[int, int] | None,
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None,
        allow_close_toggle: bool = False,
        guild_guard: bool = False,
        allow_guild_750_chest: bool = False,
        target: screens.Target | None = None,
        allow_store_icon: bool = False,
        menu_layout: tuple[np.ndarray, SideMenuLayout] | None = None,
    ) -> dict[str, Any] | None:
        """Single point-level safety fence enforced on EVERY Battle Menu routine tap.

        A None point requests the current task's battle icon, resolved and fenced on the same frame.
        Home-entry taps are menu taps (CLAUDE.md rule 3): they also need `target`, validated on this frame. Every
        Store Gift tap on the Store itself, from either entry, needs a store_* target that passes store.tap_refusal.
        """
        self._tap_gate_passed = False
        self._tap_maybe_sent = False
        menu_state = detectors.side_menu_state(frame)
        if menu_state == "open":
            layout = (
                menu_layout[1]
                if menu_layout is not None and menu_layout[0] is frame
                else read_side_menu_layout(frame, self._read_lines)
            )
        else:
            layout = None
        unknown_reason = None
        if layout is not None and layout.name is None:
            unknown_reason = (
                "Side Menu layout unknown (EXIT BATTLE label unreadable)"
                if layout.exit_rect is None
                else "Side Menu layout unknown (EXIT BATTLE position or icons unrecognized)"
            )

        old_exit_row_icon = False
        if pt is None:
            task = self.task
            if (
                layout is None
                or self.entry != RoutineEntry.BATTLE
                or self.phase != RoutinePhase.OPEN_TARGET
                or task is None
                or reason != f"battle_menu:open_{task}"
            ):
                self._abort("cannot open a routine icon without a verified open battle Side Menu")
                return None
            rect = layout.icon_rect(task)
            if rect is None:
                self._abort_unknown_side_menu(frame, unknown_reason or "Side Menu icon row unverified")
                return None
            ix, iy, iw, ih = detectors.scale_rect(rect, frame.shape)
            if layout.exit_rect is not None and layout.exit_rect[1] < iy + ih:
                ih = layout.exit_rect[1] - iy  # Exit Battle sits below every icon: keep only the part above its fence
            if ih < 2 * _ICON_INSET_PX + 8:
                self._abort(f"refused tap inside Exit Battle on the Side Menu ({reason})")
                return None
            pt = detectors.sample_interior_point((ix, iy, iw, ih), inset_px=_ICON_INSET_PX)
            old_exit_row_icon = layout.name in ("tournament", "tournament_heat") and rect[1] >= REF_FORBIDDEN_EXIT[1]
            # S1: one OCR read must not both move the Exit fence and lift the static one. The static fence's own
            # area, read separately on this frame, must show no Exit Battle text before an icon there may cross it.
            if old_exit_row_icon and (
                self._static_exit_area_shows_exit(frame) or tournament_menu_layout(frame) != layout.name
            ):
                self._abort_unknown_side_menu(frame, "Side Menu layout disputed (EXIT BATTLE still in its old row)")
                return None

        if layout is not None and layout.exit_rect is not None and _pt_in_rect(pt, layout.exit_rect):
            refusal = f"refused tap inside Exit Battle on the Side Menu ({reason})"
            if unknown_reason is not None:
                self._abort_unknown_side_menu(frame, f"{unknown_reason}. {refusal}")
            else:
                self._abort(refusal)
            return None
        if unknown_reason is not None and _pt_in_rect(pt, detectors.scale_rect(REF_UNVERIFIED_MENU_ROWS, frame.shape)):
            self._abort_unknown_side_menu(frame, unknown_reason)
            return None

        forbidden: list[tuple[int, int, int, int]] = []
        # A verified tournament History (or Guild) icon occupies the old Exit Battle row. Only its own icon open tap can
        # overlap the static fence on an open menu, and the frame-derived Exit Battle fence above still applies.
        guild_chest = allow_guild_750_chest and guild_guard and menu_state == "obscured"
        if not (old_exit_row_icon or guild_chest):
            forbidden.append(REF_FORBIDDEN_EXIT)
        # The cart icon sits inside the Store fence: exempt only for the Store Gift routine's own battle open tap
        store_icon = (
            allow_store_icon
            and self.task == store.TASK
            and self.entry == RoutineEntry.BATTLE
            and reason == f"battle_menu:open_{store.TASK}"
        )
        if not allow_close_toggle and not store_icon:
            forbidden.append(REF_FORBIDDEN_STORE)
        if guild_guard:
            forbidden.extend((REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE))
        for raw_rect in forbidden:
            if _pt_in_rect(pt, detectors.scale_rect(raw_rect, frame.shape)):
                if menu_state == "obscured" and not reason.startswith("battle_menu:return_"):
                    self._abort_via_return(f"refused tap inside forbidden zone ({reason})")
                else:
                    self._abort(f"refused tap inside forbidden zone ({reason})")
                return None
        # A Store Gift tap on the Store itself, from either entry, is a menu tap gated by store.tap_refusal
        store_tap = self.task == store.TASK and (
            reason not in _STORE_NON_STORE_REASONS or (target is not None and target.name.startswith("store_"))
        )
        jitter: dict[str, int] = {}
        if self.entry == "home" or store_tap:
            if store_tap:
                why, where = store.tap_refusal(self, pt, frame, target), "Store"
            else:
                why, where = self._home_tap_refusal(pt, frame, target), "Home"
            if why is not None:
                if target is not None and target.name == "reward_skip" and why.startswith(_REVEAL_UNREAD):
                    self._tap_gate_passed = None  # not a refusal of what it saw: retried next frame, under _MAX_REWARD_TAPS
                    return None
                msg = f"refused {where} tap ({reason}): {why}"
                if reason.startswith(("battle_menu:return_", "battle_menu:home_open_")):
                    self._abort(msg)  # nothing to leave, or leaving is the refused tap
                else:
                    self._abort_via_return(msg)
                return None
            # Jitter capped to the room inside the verified target (target is set: the gate passed)
            fit = _home_tap_fit(target.rect) if target is not None else None
            jitter["jitter_px"] = fit[1] if fit else 0
        if target is not None and target.name == "guild_chest":
            # Fable (12/9): a chest dims on the press but opens on about 9% of taps; any move between down and up
            # may cancel its click, so its press starts and ends on one pixel
            jitter["drift_px"] = 0
        self._tap_gate_passed = True
        try:
            res = self._tap(pt, frame, reason=reason, input_display=input_display, **jitter)
        except TapRefused as exc:
            # Raised for a refusal past ADB: None to the caller like any refusal, with whether the command was written
            # (its reply lost, an input error) recorded, so the tap may have reached the game
            self._tap_maybe_sent = exc.sent
            res = None
        else:
            self._tap_maybe_sent = res is not None
        # A worker can read a healthy overlay on every tick and reset its read failures while the dispatcher
        # keeps refusing taps. A changing target (e.g. two Weekly chests) cannot renew this budget.
        # Retaps of a pending claim have their own deadline. A refusal must not cut short its reveal wait.
        if self._tap_maybe_sent or self._pending_claim is not None:
            self._unsent_taps = 0
        elif self.phase in (RoutinePhase.OPEN_TARGET, RoutinePhase.WORK):
            # Stop cleanup cancels the owner. A touch that arrived mid-tick needs the owner intact to resume it.
            if self._stop_event.is_set() or (self._user_interrupted and self._user_interrupted()):
                return None
            self._unsent_taps += 1
            if self._unsent_taps >= _MAX_FAILURES:
                self._abort_after_failures(f"tap not sent after {self._unsent_taps} attempts ({reason})")
        return res

    def _home_tap_refusal(self, pt: tuple[int, int], frame: np.ndarray, target: screens.Target | None) -> str | None:
        """Rule 3 menu-tap gate for a Home-entry tap: why it is refused on this frame, or None."""
        if target is None:
            return "no validated target"
        why = _inset_refusal(pt, target.rect)
        if why is not None:
            return why
        if target.name == "reward_skip":
            # A claim's reward reveal covers the overlay: SKIP in its button and NEXT re-read on this frame, no
            # spend text, and the target is exactly the SKIP button
            try:
                lines = self._read_lines(frame)
            except ocr.ERRORS as exc:
                return f"{_REVEAL_UNREAD} ({exc})"
            if self._reward_screen_has_spend_text(frame, lines):
                return "forbidden or purchase text on the reward reveal"  # seen, whatever else was missed: terminal
            if not self._is_reward_reveal(frame, lines):
                return f"{_REVEAL_UNREAD} (SKIP with NEXT below not found)"
            skip = detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame.shape)
            return None if target.rect == skip else "target reward_skip is not the SKIP button"
        if target.name.startswith("rail_") or target.name in ("home_missions", "home_history", "nav_store"):
            if target.name == "home_history" and not home_history_icon_seen(frame):
                return "Battle History icon not confirmed on this frame"
            # Home identified and the entry label (or, for the Store tab, the allowlisted rect) checked by the open step
            return None if screens.validate_target("home", target, frame.shape) else f"target {target.name} not allowed on home"
        if target.name == "reveal_dismiss":
            # A sparse reveal's own OK: the reveal re-read on this frame, the target exactly its OK label's rect
            try:
                lines = self._read_lines(frame)
            except ocr.ERRORS as exc:
                return f"reveal unread ({exc})"
            found = reveal_dismiss(lines, frame.shape)
            if found is None or found.rect != target.rect or found.label.upper().replace("0", "O") != "OK":
                return "reveal OK not confirmed on this frame"
            return None
        if target.name == "relic_ok":
            # The box dims the Event header out of reading: the box itself and the Event return bar, on this frame
            try:
                lines = self._read_lines(frame)
            except ocr.ERRORS as exc:
                return f"relic info box unread ({exc})"
            dialog = event.relic_dialog(lines, frame.shape)
            if dialog is None or dialog.ok_rect != target.rect:  # relic_dialog reads the return bar in these lines
                return "relic info box not confirmed on this frame"
            return None if screens.validate_target("event", target, frame.shape) else "target relic_ok not allowed"
        # Inside an overlay: name the actual screen on this frame, then validate the target against it
        overlay = _HOME_RAIL_ENTRY[self.task or ""][0]
        try:
            actual = screens.identify_rail_overlay(self._read_header(frame), self._read_return_bar(frame))
        except ocr.ERRORS as exc:
            return f"overlay unread ({exc})"
        if actual is None:
            return "screen not identified as an Event, Guild, Daily Missions or Battle History overlay"
        if target.name != "return" and actual != overlay:
            return f"screen is the {actual.title()} overlay, not {overlay.title()}"
        if not screens.validate_target(actual, target, frame.shape):
            return f"target {target.name} not allowed on the {actual.title()} overlay"
        return None

    def _tap_point(self, rect: tuple[int, int, int, int], battle_inset: int) -> tuple[int, int] | None:
        """Battle taps sample as before; Home-entry taps keep the inset plus drift (and capped jitter) or get no point."""
        if self.entry == RoutineEntry.HOME:
            fit = _home_tap_fit(rect)
            return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])
        return detectors.sample_interior_point(rect, inset_px=battle_inset)

    def _frame_has_forbidden_overlay(self, frame: np.ndarray) -> str | None:
        """Check header & return bar for promo/purchase/game-stats/forbidden text (Rule 2)."""
        if detectors.game_stats_layout(frame) is not None:  # by layout: the run ended over this overlay
            return "run ended (GAME STATS over the overlay)"
        hdr = self._read_header(frame)
        # The header is judged before the bar is read: a spend header aborts even when the bar read fails
        return self._forbidden_overlay_text(hdr, "") or self._forbidden_overlay_text("", self._read_return_bar(frame))

    @staticmethod
    def _forbidden_overlay_text(hdr: str, bar: str) -> str | None:
        if _has_dangerous_overlay_text(hdr) or screens.is_forbidden_label(hdr):
            return f"forbidden or purchase overlay detected ({hdr[:48]})"
        if _has_dangerous_overlay_text(bar) or screens.is_forbidden_label(bar):
            return f"forbidden or purchase prompt in bottom bar ({bar[:48]})"
        return None

    def _restore_obstruction(self, fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> str | None:
        """The text of a dialog over a readable overlay, which blocks the drag and the return bar behind it; or None."""
        offer = next((t for _, _, t in lines if screens.has_modal_offer_text([t])), None)
        if offer is not None:
            return offer
        sx, sy = fresh.shape[1] / detectors.REF_W, fresh.shape[0] / detectors.REF_H
        chest_lo, chest_hi = daily.chest_band(sy)
        for y, x, text in lines:
            label = text.strip().upper()
            if label in {"OK", "0K", "SKIP", "NEXT", "YES", "NO"} or re.search(r"\b(CANCEL|CONFIRM|PURCHASE)\b", label):
                return text
            # Event Boost has its own price at the far right of the Missions tab, outside the scroll lane.
            if screens.has_currency_price(text) and not (
                self.task == "event_missions" and x >= 790 * sx and 360 * sy <= y <= 1200 * sy
            ):
                return text
            # The Daily chest band has its own stricter number-only check. A dirty row cannot be scrolled.
            if self.task == "daily_quests" and chest_lo <= y <= chest_hi:
                continue
            if screens.has_gem_price(text):
                return text
            if re.search(r"\bBUY\b", label):
                if self.task == "event_missions" and event.completed_cards_at_top(y, x, label, lines, sx, sy):
                    continue
                # Mission descriptions include "Buy 80 cards" and "Buy 1 workshop upgrades". WinRT can read the count as
                # letters ("Buy IO battle upgrades", live 2026-12-24), which the gem price check above cannot see.
                mission = self.task in ("daily_quests", "event_missions") and x <= 120 * sx and y >= 380 * sy
                if not (mission and re.match(r"BUY\s+[\dIOLS]+\s+(?!GEMS?\b)\w+", label)):
                    return text
        return None

    def _restore_look_again(self, fresh: np.ndarray, text: str | None) -> bool:
        """A prompt over the overlay: no drag or tap on this tick. A list still settling can misread as one (live
        2026-12-30: clear a second later), so only a run's repeated reads abort it. `text` None: nothing was readable."""
        self._restore_prompt = text or self._restore_prompt
        self._restore_clear_owed = 2
        self._restore_blocked_reads += 1
        self._log(
            f"Text over {_TASK_LABELS[self.task]} reads as a prompt ({(text or 'unreadable')[:48]}); looking again",
            event="battle_menu_restore_blocked", task=self.task, text=(text or "")[:80], reads=self._restore_blocked_reads,
        )
        if self._restore_blocked_reads >= _MAX_FAILURES:
            reference_frames.save_reference_frame(fresh, "restore_blocked", keep=6)
            self._abort_restore_blocked()
        return True

    def _abort_restore_blocked(self) -> bool:
        return self._abort(f"dialog or purchase prompt over the routine screen (read '{self._restore_prompt[:48]}')", hand_off=False)

    def _restore_scroll(
        self, fresh: np.ndarray, disp: int | None, event_lines: list[tuple[int, int, str]] | None, clear_owed: int,
    ) -> bool:
        """One optional drag before the first return attempt. Never re-enter work or change scan evidence. `clear_owed`:
        the clear reads owed when this step began."""
        skip = (
            self.task not in ("history", "event_missions", "guild_rewards", "daily_quests") or self._restore_section == "finished"
            or self._cancelling or self._abort_reason_after_return or self._return_attempts or self._return_taps_sent
            or self._waiting_dismiss or self._pending_claim or self._unrevealed_claim
            or (self.task == "history" and (self.cursor.swipe_refused or self._page < 2))
        )
        suspect = clear_owed > 0
        if skip and not suspect:
            return False  # a cancel ends the restore, but never the clear reads owed after a prompt
        try:
            hdr, bar = self._read_header(fresh), self._read_return_bar(fresh)
            if self._forbidden_overlay_text(hdr, bar) or screens.identify_rail_overlay(hdr, bar) != _HOME_RAIL_ENTRY[self.task][0]:
                return suspect and self._restore_look_again(fresh, None)
            lines = event_lines if self.task == "event_missions" else self._read_lines(
                fresh, scale=1.0 if self.task == "history" else 1.5
            )
        except ocr.ERRORS:
            # An optional read must not strand a completed routine, unless a prompt was just seen
            return suspect and self._restore_look_again(fresh, None)
        if not lines:
            if suspect:
                return self._restore_look_again(fresh, None)
            lines = []
        blocked = self._restore_obstruction(fresh, lines)
        if blocked is not None:
            return self._restore_look_again(fresh, blocked)
        if suspect:
            self._restore_clear_owed = clear_owed - 1
            if self._restore_clear_owed:
                return True  # clear once: a dialog read only now and then needs a second clear look
            if skip:
                return False
        if self.task == "history":
            drag = history.restore_drag(fresh, lines)
        elif self.task == "event_missions":
            drag = event.restore_drag(fresh, lines)
        elif self.task == "guild_rewards":
            drag = guild.restore_drag(fresh, lines)
        else:
            drag = daily.restore_drag(fresh, lines, weekly_done=self._restore_section == "daily")
        if drag is None:
            return False
        if self._restore_prev is not None and self._restore_section == drag.section:
            compare = history.list_held_still if self.task == "history" else frame_compare.same_tiles
            self._restore_stills = self._restore_stills + 1 if compare(self._restore_prev, fresh) else 0
            if self._restore_swipes >= drag.limit or self._restore_stills >= (2 if self.task == "history" else 1):
                if drag.section != "weekly":
                    return False
                # A chest row that did not move must not prevent restoring the mission list below it.
                drag = daily.restore_drag(fresh, lines, weekly_done=True)
                if drag is None:
                    return False
        if self._restore_section != drag.section:
            self._restore_section, self._restore_swipes, self._restore_stills = drag.section, 0, 0
        self._restore_swipes += 1
        self._restore_prev = fresh
        sent = self._swipe(
            drag.start, drag.end, fresh, duration_ms=drag.duration_ms,
            reason=f"battle_menu:restore_{drag.section}_{self._restore_swipes}", input_display=disp,
        )
        if sent is None:
            # Even a lost reply may mean the drag landed. Leave on a new frame without retrying it.
            self._restore_section = "finished"
        self.detail = f"Restoring {_TASK_LABELS[self.task]} scroll position"
        return True

    def _swipe(self, *args: Any, **kwargs: Any) -> dict[str, Any] | None:
        try:
            return self._swipe_fn(*args, **kwargs)
        finally:
            self._swipe_ended_at = time.monotonic()  # a lost reply may still have moved the list

    def _return_tap_ready(self, fresh: np.ndarray) -> bool:
        """After a sent return tap the overlay may still show while it closes: tap again only once it has held still
        across two fresh frames, so a second tap never lands on the screen coming back behind it."""
        return not self._return_taps_sent or self._overlay_held_still(fresh)

    def _arm_return_tap(self) -> None:
        """Armed before the send: a tap whose reply is lost may still have reached the device."""
        self._return_taps_sent += 1
        self._return_prev = None

    def _overlay_held_still(self, fresh: np.ndarray) -> bool:
        """True when `fresh` matches the previous fresh frame tile by tile; otherwise remember it and wait."""
        prev, self._return_prev = self._return_prev, fresh
        return prev is not None and frame_compare.same_tiles(prev, fresh)

    def _tap_verified_return_to_game(self, frame: np.ndarray, disp: int | None, *, reason: str) -> bool:
        """Tap the bottom return bar ONLY after fresh OCR confirms `RETURN TO GAME` and zero danger text."""
        if detectors.side_menu_state(frame) in ("closed", "open"):
            return False
        danger = self._frame_has_forbidden_overlay(frame)
        if danger:
            self._abort(danger)
            return False
        bar_text = self._read_return_bar(frame)
        if "RETURN TO GAME" not in bar_text and "RETURN" not in bar_text:
            self._return_unread = f"return bar not verified (saw '{bar_text[:40]}') — refusing blind tap"
            return False  # one unreadable frame: the return phase looks again, up to its own attempt limit
        scaled = detectors.scale_rect(REF_RETURN_BAR, frame.shape)
        pt = self._tap_point(scaled, 16)
        if pt is None:
            self._abort("return bar too small for an inset tap")
            return False
        target = screens.Target("return", scaled, bar_text, ("home",))
        self._arm_return_tap()
        return self._safe_tap(pt, frame, reason=reason, input_display=disp, target=target) is not None

    def _step_reward_screen(self, frame: np.ndarray, disp: int | None, now: float) -> bool:
        """After a claim tap, own the tick until the task's overlay is back; True while it does.

        A chest first animates open with nothing to tap (wait), then a multi-item reveal shows SKIP (one verified
        tap skips every item). The reveal is checked first; the overlay's header and return bar both read again end
        the wait and the worker carries on this tick. Never a blind tap: anything else, an OCR failure included, is
        waited on, bounded, then the routine aborts naming what it saw.
        """
        overlay, token = _HOME_RAIL_ENTRY[self.task]
        try:
            lines = self._read_lines(frame)
            hdr, bar = self._read_header(frame), self._read_return_bar(frame)
        except ocr.ERRORS as exc:
            return self._wait_reward_screen(now, f"OCR failed: {exc}")
        danger = self._forbidden_overlay_text(hdr, bar)
        if danger:
            self._abort(danger)
            return True
        if self._is_reward_reveal(frame, lines):
            if self._reward_screen_has_spend_text(frame, lines):
                self._abort("forbidden or purchase text on a reward reveal — refusing tap")
                return True
            return self._tap_reward_skip(frame, disp, now, overlay)
        if self.task == "event_missions":
            # A relic's info box over the Event screen (a relic claim's result, or its icon tapped): its OK closes it,
            # never left holding the screen (live 2026-12-10). Checked before the overlay counts as back: "EVENT" can
            # read through the box's dim. relic_dialog reads the return bar under it in these lines.
            dialog = event.relic_dialog(lines, frame.shape)
            if dialog is not None:
                event.close_relic_dialog(self, frame, disp, now, dialog)
                return True
        if self.entry == RoutineEntry.HOME:
            back = screens.identify_rail_overlay(hdr, bar) == overlay
        else:
            back = token in hdr and screens.is_return_bar_label(bar)
        if back:
            # A chest claim's reveal still owed (pending, or settled unrevealed) keeps this step first on every tick, so
            # a worker read that fails after this one cannot hand that reveal to the worker as a wrong screen
            self._waiting_dismiss = self._reveal_owed()
            self._reward_waits = self._reward_taps = 0
            if not self._waiting_dismiss:
                self._failures = 0  # else the worker resets it once its own reads succeed: failing reads still abort
            return False
        reveal = reveal_dismiss(lines, frame.shape)
        if reveal is not None and reveal.label.upper().replace("0", "O") == "OK":
            # Any other sparse reveal a claim opened (live 2026-12-10: "New Rare Relic" after the free relic, SKIP and
            # OK, no return bar): its own OK, never left holding the screen. A SKIP alone stays the chest reveal's
            # (SKIP with NEXT, above), which waits for NEXT to read
            return self._tap_reveal_dismiss(frame, disp, now, overlay, reveal)
        seen = "; ".join(t.strip() for _, _, t in lines[:4] if t.strip()) or "no text"
        return self._wait_reward_screen(now, f"saw '{seen[:80]}'")

    def _credit_reveal(self, frame: np.ndarray) -> None:
        """A reveal its SKIP gate passed proves the claim it belongs to, once: the pending claim a reveal proves
        (a chest), else the settled claim it was still owed to (no tap on any other target since), unless counted."""
        pending = self._pending_claim
        if pending is not None and pending.get("reveal_proves"):
            self._confirm_pending_claim(kind=pending["kind"], still_present=False, frame=frame)
            return
        claim, self._unrevealed_claim = self._unrevealed_claim, None
        if claim is None:
            return
        capped = claim.get("capped")
        if capped is None:
            self._resume_work_after_reveal = True  # once the overlay is back, claim what else it offers
        elif self._abort_reason_after_return == capped:
            self._abort_reason_after_return = None  # the cap's abort, proven wrong; the cap still holds (no resume)
        if (claim["kind"], claim.get("key")) not in self._seen_keys:  # its checkmark counted it already
            self._pending_claim = claim
            self._confirm_pending_claim(kind=claim["kind"], still_present=False, frame=frame)

    def _tap_reward_skip(self, frame: np.ndarray, disp: int | None, now: float, overlay: str) -> bool:
        """One verified SKIP tap on a reward reveal; every attempt counts against the cap, sent or not."""
        if self._reward_taps >= _MAX_REWARD_TAPS:
            self._abort(f"reward reveal still showing after {self._reward_taps} SKIP taps — refusing more taps")
            return True
        pt = self._reward_reveal_skip_point(frame)
        if pt is None:
            self._abort("reward reveal SKIP too close to a forbidden zone at this frame size — refusing tap")
            return True
        target = None
        if self.entry == RoutineEntry.HOME:
            target = screens.Target("reward_skip", detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame.shape), "SKIP", (overlay,))
        self._reward_taps += 1
        self._reward_waits = 0
        reason = f"battle_menu:skip_reward_{self.task}"
        self._safe_tap(pt, frame, reason=reason, input_display=disp, guild_guard=(self.task == "guild_rewards"), target=target)
        if self.active and self._tap_gate_passed:
            self._credit_reveal(frame)  # the gate passed this reveal (sent or not): it is proof of its claim
        elif self._tap_gate_passed is False:
            self._unrevealed_claim = None  # refused on what the gate saw: no later reveal proves that claim
        self._next_step_at = now + self._step_delay_sec
        return True

    def _tap_reveal_dismiss(self, frame: np.ndarray, disp: int | None, now: float, overlay: str, reveal: RevealDismiss) -> bool:
        """One verified OK tap on a sparse reveal (geometry.reveal_dismiss), counted against the reveal cap."""
        if self._reward_taps >= _MAX_REWARD_TAPS:
            self._abort(f"reveal ({reveal.title}) still showing after {self._reward_taps} taps — refusing more taps")
            return True
        pt = self._tap_point(reveal.rect, 16)
        if pt is None:
            self._abort(f"reveal {reveal.label} too small for an inset tap")
            return True
        target = screens.Target("reveal_dismiss", reveal.rect, reveal.label, (overlay,))
        self._reward_taps += 1
        self._reward_waits = 0
        reason = f"battle_menu:dismiss_reveal_{self.task}"
        self._safe_tap(pt, frame, reason=reason, input_display=disp, guild_guard=(self.task == "guild_rewards"), target=target)
        self._next_step_at = now + self._step_delay_sec
        return True

    def _wait_reward_screen(self, now: float, seen: str) -> bool:
        """A post-claim tick with nothing to tap: look again next step, abort once the wait runs out."""
        self._reward_waits += 1
        if self._reward_waits >= _REWARD_WAIT_TICKS:
            self._abort(f"reward screen did not clear after a claim ({seen}) — not tapping an unidentified screen")
            return True
        self._next_step_at = now + self._step_delay_sec
        return True

    @staticmethod
    def _is_reward_reveal(frame: np.ndarray, lines: list[tuple[int, int, str]]) -> bool:
        """A chest's multi-item reward reveal: SKIP read inside its button and NEXT read below it."""
        rect = detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame.shape)
        skip = any(t.strip().upper() == "SKIP" and _pt_in_rect((lx, ly), rect) for ly, lx, t in lines)
        below = any(t.strip().upper() == "NEXT" and ly > rect[1] + rect[3] for ly, _lx, t in lines)
        return skip and below

    @staticmethod
    def _reward_screen_has_spend_text(frame: np.ndarray, lines: list[tuple[int, int, str]]) -> bool:
        """Spend, promo or danger text anywhere on a reveal refuses the tap, with one exception: a bare gem prize
        ("50 GEMS") wholly inside the prize band in the middle of the screen is the item won, not a price."""
        band = detectors.scale_rect(REF_REWARD_PRIZE_BAND, frame.shape)
        for ly, lx, t in lines:
            if _has_dangerous_overlay_text(t):
                return True
            if screens.is_forbidden_label(t):
                box = screens.ocr_label_box(ly, lx, t.strip(), frame.shape)
                if not (_REVEAL_GEM_PRIZE_RE.fullmatch(t.strip()) and screens.box_inside(box, band)):
                    return True
        return False

    @staticmethod
    def _reward_reveal_skip_point(frame: np.ndarray) -> tuple[int, int] | None:
        """The SKIP button's centre, or None unless every press the tapper can make from it stays on SKIP and off
        every forbidden zone (jitter and drift move a press up to TAP_JITTER_PX + TAP_DRIFT_PX on each axis)."""
        x, y, w, h = detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame.shape)
        cx, cy = x + w // 2, y + h // 2
        reach = TAP_JITTER_PX + TAP_DRIFT_PX
        if not (x + reach <= cx <= x + w - reach and y + reach <= cy <= y + h - reach):
            return None
        for raw in (REF_FORBIDDEN_STORE, REF_FORBIDDEN_EXIT, REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE):
            fx, fy, fw, fh = detectors.scale_rect(raw, frame.shape)
            if fx - reach <= cx <= fx + fw + reach and fy - reach <= cy <= fy + fh + reach:
                return None
        return cx, cy

    def step(self, frame: np.ndarray, now: float) -> bool:
        """Execute at most one verified step. Returns True while owning the loop. A step that raises (an OCR timeout,
        a parse error) counts as a failure, so a step that keeps raising aborts instead of owning every tick."""
        with self._lock:
            try:
                return self._step_phase(frame, now)
            except Exception as exc:
                if not self.active:
                    return False
                self._failures += 1
                self._log(
                    f"Battle Menu routine step failed ({self._failures}/{_MAX_FAILURES}): {exc}",
                    event="battle_menu_step_error",
                    task=self.task,
                    phase=str(self.phase),
                    error=str(exc),
                )
                if self._failures >= _MAX_FAILURES:
                    return self._abort_after_failures(f"step kept failing: {exc}")
                self._next_step_at = now + self._step_delay_sec
                return True

    def _reveal_owed(self) -> bool:
        """A chest claim's reveal may still open: its pending claim a reveal proves, or a settled claim still owed one."""
        pending = self._pending_claim
        return bool(pending and pending.get("reveal_proves")) or self._unrevealed_claim is not None

    def _abort_after_failures(self, reason: str) -> bool:
        """The failure cap. With a claim's reveal still owed from the overlay's work, leave through the return phase,
        whose post-claim step SKIPs and counts a reveal that opens late (and waits out the reveal's time before the
        return bar); a hard abort would leave that reveal over the overlay, where the popup escape has no SKIP."""
        if not (self.phase == RoutinePhase.WORK and self._reveal_owed()):
            return self._abort(reason)
        pending = self._pending_claim
        if pending is not None and pending.get("reveal_proves"):
            self._unrevealed_claim = dict(pending)  # its reveal now settles it, once, in the return phase
        self._failures = 0  # the return phase's own reads get the full count; it never comes back here (not WORK)
        return self._abort_via_return(reason)

    def _step_phase(self, frame: np.ndarray, now: float) -> bool:
        with self._lock:
            if not self.active or self.task is None:
                return False
            if now < self._next_step_at:
                return True

            if self.phase == RoutinePhase.OPEN_MENU:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "open":
                    self.phase = RoutinePhase.OPEN_TARGET
                    self.detail = f"Opening {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                if mstate == "closed":
                    # Each sent toggle tap resets _failures, and a menu seen closed again in OPEN_TARGET comes back
                    # here, so every toggle attempt is counted (sent, refused, or dispatched with no reply): a menu
                    # that never opens ends the routine.
                    if self._toggle_taps >= _MAX_FAILURES:
                        return self._abort(f"side menu did not open after {self._toggle_taps} toggle attempts")
                    self._toggle_taps += 1
                    rect = detectors.scale_rect(detectors.REF_SIDE_MENU_TOGGLE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    res = self._safe_tap(pt, fresh, reason="battle_menu:open", input_display=disp, allow_close_toggle=True)
                    if res is not None:
                        self.phase = RoutinePhase.OPEN_TARGET
                        self.detail = f"Opening {_TASK_LABELS[self.task]}"
                        self._failures = 0
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("battle side menu toggle not visible")
                self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == RoutinePhase.OPEN_TARGET:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "closed":
                    self.phase = RoutinePhase.OPEN_MENU
                    self._next_step_at = now + 0.4
                    return True
                if mstate != "open":
                    # Never treat an unexpected obscured screen (run ended / promo popup) as our target overlay
                    return self._abort("battle HUD obscured before target icon was tapped")
                is_store = self.task == store.TASK
                if is_store and not store.cart_icon_visible(fresh):
                    return self._abort("Store icon not identified in the side menu")
                layout = read_side_menu_layout(fresh, self._read_lines)
                if layout.icon_rect(self.task) is None and self._failures + 1 < _MAX_FAILURES:
                    # Mid-animation side menu (unreadable or shifted exit label): re-read on a later fresh frame
                    self._failures += 1
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._safe_tap(
                    None,
                    fresh,
                    reason=f"battle_menu:open_{self.task}",
                    input_display=disp,
                    allow_store_icon=is_store,
                    menu_layout=(fresh, layout),
                )
                if self._tap_maybe_sent:  # sent, or its reply lost: either may have opened the overlay
                    self._menu_tap_frame = fresh
                    self._unknown_side_menu_notified = False  # a layout that worked: a later unknown one notifies
                    self.phase = RoutinePhase.WORK
                    self.detail = f"Reading {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + self._step_delay_sec
                return self.active

            if self.phase == RoutinePhase.OPEN_HOME_TARGET:
                return self._step_open_home_target(now)

            if self.phase == RoutinePhase.VERIFY_HOME_TARGET:
                return self._step_verify_home_target(now)

            if self.phase == RoutinePhase.WORK:
                work_started, self._swipe_ended_at = time.monotonic(), None
                active = self._step_work(now)
                if active and self._swipe_ended_at is not None:
                    # Capture, OCR and the blocking swipe can consume the whole delay: count it from the swipe's end, so
                    # the next read is not taken while the list still glides
                    self._next_step_at += self._swipe_ended_at - work_started
                return active

            if self.phase in (RoutinePhase.RETURN_TO_GAME, RoutinePhase.CLOSE_MENU):
                return_started = time.monotonic()
                clear_owed = self._restore_clear_owed
                if clear_owed:
                    # Only a clear read below lowers it: a step that ends before one (a failed capture, a reveal, a relic
                    # box) starts the two over
                    self._restore_clear_owed = 2
                    self._restore_owed_steps += 1
                    if self._restore_owed_steps > _RESTORE_OWED_STEPS:
                        return self._abort_restore_blocked()
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if self.entry == RoutineEntry.HOME:
                    # Success only on a confirmed Home; a battle HUD here was not this routine's doing
                    if mstate in ("closed", "open"):
                        return self._abort("battle HUD on screen before Home was confirmed")
                    if screens.identify(fresh).name == "home":
                        return self._complete_current_task()
                if mstate == "closed":
                    return self._complete_current_task()
                if mstate == "open":
                    # The verified frame already shows the undimmed close X. Use that frame once and check
                    # the result on the next fresh frame. A flicker back to the overlay never renews this budget.
                    self.phase = RoutinePhase.CLOSE_MENU
                    if self._close_attempts >= _MAX_FAILURES:
                        return self._abort("could not close Battle Menu after repeated taps")
                    self._close_attempts += 1
                    rect = detectors.scale_rect(REF_MENU_CLOSE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    self._safe_tap(pt, fresh, reason="battle_menu:close", input_display=disp, allow_close_toggle=True)
                    self._next_step_at = now + 0.8
                    return self.active
                if self.phase == RoutinePhase.CLOSE_MENU:
                    # The overlay came back. Leave a transition tick before trying its verified return.
                    self.phase = RoutinePhase.RETURN_TO_GAME
                    self._next_step_at = now + 0.5
                    return True
                if self.task == store.TASK:
                    return store.step_leave(self, fresh, disp, now)  # the verified Store return bar, not the generic one
                event_lines: list[tuple[int, int, str]] | None = None  # None: not read
                if self.task == "event_missions":
                    # A relic box that opened as leaving began: its OK first, never the return bar under its dim. A failed
                    # full read skips this (the bar's own verified read still refuses a bar the box dims)
                    try:
                        event_lines = self._read_lines(fresh, scale=1.0)
                        dialog = event.relic_dialog(event_lines, fresh.shape)
                    except ocr.ERRORS:
                        event_lines = dialog = None
                    if dialog is not None:
                        event.close_relic_dialog(self, fresh, disp, now, dialog)
                        return self.active
                chest_run = self.task == "guild_rewards" or self._unrevealed_claim is not None or any(
                    key[0] == "daily_chest" for key in self._seen_keys
                )  # Daily Quest claims alone open no reveal
                if chest_run and self._claim_attempts and self._step_reward_screen(fresh, disp, now):
                    # A claim's reveal can open after its claim settled or once leaving began: the post-claim step owns
                    # the tick (its SKIP checks and cap, its bounded wait) until the overlay reads back, so the return
                    # bar is tapped only from the overlay and the reveal is never left open
                    return self.active
                owed = self._unrevealed_claim
                if owed is not None and now < owed.get("reveal_due", now):
                    # The overlay is back but the claim's reveal wait is not out (the failure cap left early): leaving
                    # now could let that reveal open over the battle. Keep looking for it, then take the bar.
                    self._failures = 0  # this tick's capture and reads succeeded: only consecutive failures abort
                    chest = "Guild" if owed.get("kind") == "guild_chest" else "Weekly"
                    self.detail = f"Waiting for {chest} chest ({owed.get('key')}) to open before returning"
                    self._next_step_at = now + self._step_delay_sec
                    return True
                if self._resume_work_after_reveal:
                    self._resume_work_after_reveal = False
                    if not (self._abort_reason_after_return or self._cancelling or self._return_taps_sent):
                        # A settled claim's reveal came and went before leaving began: back to the overlay's work
                        self.phase = RoutinePhase.WORK
                        self._next_step_at = now + self._step_delay_sec
                        return True
                if self._restore_scroll(fresh, disp, event_lines, clear_owed):
                    if self.active:
                        # Capture, OCR and the blocking drag can consume the entire tick delay. Let the list
                        # settle after release so Event Boost's price is not read mid-bounce as a new offer.
                        elapsed = time.monotonic() - return_started
                        self._next_step_at = now + elapsed + self._step_delay_sec
                    return self.active
                self._restore_prev = None
                if self.entry == RoutineEntry.HOME and not screens.is_return_bar_label(self._read_return_bar(fresh)):
                    # Mid-transition or an unexpected screen: wait, never tap blind
                    self._return_attempts += 1
                    if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                        return self._abort("Home not confirmed after leaving the overlay")
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._return_attempts += 1
                if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                    return self._abort(self._return_unread or "could not return to battle from overlay")
                if not self._return_tap_ready(fresh):
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._return_unread = None
                self._tap_verified_return_to_game(fresh, disp, reason=f"battle_menu:return_{self.task}")
                if not self.active:
                    return False
                self._next_step_at = now + self._step_delay_sec
                return True

            return False

    def _read_roi_lines(
        self, frame: np.ndarray, ref_rect: tuple[int, int, int, int], *, scale: float
    ) -> list[tuple[int, int, str]]:
        """OCR a scaled reference region; lines come back in frame coordinates."""
        rx, ry, rw, rh = detectors.scale_rect(ref_rect, frame.shape)
        lines = self._read_lines(frame[ry : ry + rh, rx : rx + rw], scale=scale)
        return [(y + ry, x + rx, t) for y, x, t in lines]

    def _step_open_home_target(self, now: float) -> bool:
        """Menu tap: fresh ADB frame, game in front, identified Home, rail label re-read on that frame, 16px inset."""
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, disp = grabbed
        task = self.task or ""
        rail_entry, _token = _HOME_RAIL_ENTRY[task]
        scr = screens.identify(fresh)
        target = pt = None
        why = f"screen is {scr.name}"
        if scr.name == "home" and rail_entry == "store":
            # A bottom-bar tab like nav_cards / nav_modules: an icon with no label, so Home identified on this frame
            # and the one allowlisted rect
            target = screens.Target("nav_store", detectors.scale_rect(screens.REF_NAV_STORE, fresh.shape), "STORE", ("store",))
            why = "Store tab not allowed"
        elif scr.name == "home" and rail_entry == "daily":
            # scale=1.0: 2.0 misreads MISSIONS as "Miss10Ns"
            target = screens.home_missions_target(self._read_roi_lines(fresh, screens.REF_HOME_MISSIONS_ROI, scale=1.0), fresh.shape)
            why = "MISSIONS button label not found unambiguously"
        elif scr.name == "home" and rail_entry == "history":
            slot = detectors.scale_rect(screens.REF_HOME_HISTORY_SLOT, fresh.shape)
            slot_lines = self._read_roi_lines(fresh, screens.REF_HOME_HISTORY_SLOT, scale=1.0)
            if home_history_icon_seen(fresh) and not screens.text_in_rect(slot_lines, slot, fresh.shape):
                target = screens.Target(
                    "home_history", detectors.scale_rect(screens.REF_HOME_HISTORY, fresh.shape), "HISTORY", ("history",)
                )
            why = "Battle History icon not found unambiguously on the Home right rail"
        elif scr.name == "home":
            target = screens.home_rail_target(
                self._read_roi_lines(fresh, screens.REF_HOME_LEFT_RAIL, scale=2.0), rail_entry, fresh.shape, scr.facts.get("trophy_rect")
            )
            why = f"{rail_entry.title()} label not found unambiguously below the Tournament entry"
        if target is not None and screens.validate_target("home", target, fresh.shape):
            pt = self._tap_point(target.rect, target.inset_px)
            why = "rail label too small for an inset tap"
        if pt is not None:
            self._safe_tap(pt, fresh, reason=f"battle_menu:home_open_{task}", input_display=disp, target=target)
            if not self.active:
                return False
            if self._tap_maybe_sent:  # sent, or its reply lost: either may have opened it, so verify, never retap
                self.phase = RoutinePhase.VERIFY_HOME_TARGET
                self.detail = f"Opening {_TASK_LABELS[task]} from Home"
                self._failures = 0
                self._next_step_at = now + self._step_delay_sec
                return True
            why = "tap refused"
        # No tap made: count it against the retry limit and wait before trying again
        self._failures += 1
        if self._failures >= _MAX_FAILURES:
            return self._abort(f"{_TASK_LABELS[task]} not opened from Home ({why})")
        self._next_step_at = now + self._step_delay_sec
        return True

    def _step_verify_home_target(self, now: float) -> bool:
        """Post-condition of the rail tap: the opened screen's header names the expected screen."""
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, _disp = grabbed
        task = self.task or ""
        rail_entry, token = _HOME_RAIL_ENTRY[task]
        hdr = self._read_header(fresh)
        bar = self._read_return_bar(fresh)
        if rail_entry == "store":
            opened = screens.identify_store_screen(hdr, bar, battle=False)
        else:
            opened = screens.identify_rail_overlay(hdr, bar) == rail_entry
        if opened:
            self._home_overlay_verified = True
            self.phase = RoutinePhase.WORK
            self.detail = f"Reading {_TASK_LABELS[task]}"
            self._failures = 0
            return True
        if screens.is_return_bar_label(bar):
            # A finished overlay with the wrong header: leave it by the verified bar, claim nothing
            return self._abort_via_return(f"expected {token} from the Home rail, saw '{hdr[:32]}'")
        # Still on Home or mid-transition: wait, and give up without a second blind tap
        self._failures += 1
        if self._failures >= _MAX_FAILURES:
            return self._abort(f"{_TASK_LABELS[task]} did not open from the Home rail (saw '{hdr[:32]}')")
        self._next_step_at = now + self._step_delay_sec
        return True

    def _complete_current_task(self) -> bool:
        if self._cancelling or self._abort_reason_after_return:
            return self._finish({}, "")
        task = self.task
        if task == "history":
            try:
                return self._finish(*history.complete_sync(self._history_store, self.cursor, self._accumulated_runs))
            except history.HistorySyncError as exc:
                return self._abort(str(exc))
        if task in ("cards", "modules"):
            count = len(self._seen_items)
            return self._finish({f"{task}_seen": count}, f"{_TASK_LABELS[task]} scanned in battle ({count} {task})")
        if task in registry.reward_ids():
            return self._finish({"claimed": self._claims_done}, f"{_TASK_LABELS[task]} checked ({self._claims_done} claimed)")
        return self._finish({}, "Routine finished")

    def _abort_unverified_claim(self, frame: np.ndarray, kind: str) -> bool:
        """Save a reference frame and fail the routine via verified return when a claim refuses to clear."""
        reference_frames.save_reference_frame(frame, kind, keep=6)
        attempts = max(1, self._unverified_streak)
        reason = f"Claim target did not clear after {attempts} attempts ({kind})"
        if self._unrevealed_claim is not None:
            self._unrevealed_claim["capped"] = reason  # its late reveal proves this abort wrong (_step_reward_screen)
        return self._abort_via_return(reason)

    def _confirm_pending_claim(self, *, kind: str, still_present: bool, frame: np.ndarray) -> bool:
        """Verify on the next frame that the tapped claim target disappeared before counting/logging.

        Counts every consecutive unverified attempt regardless of target key; resets only on a verified claim
        or routine end. Enforces both `_MAX_UNVERIFIED_CLAIMS` and `_MAX_CLAIMS_PER_RUN` here and returns
        True when the routine aborted via verified return, else False.
        """
        pending = self._pending_claim
        if pending is None or pending.get("kind") != kind:
            return False
        self._pending_claim = None
        if still_present:
            self._unverified_streak += 1
            self._log(
                f"Claim target did not clear ({kind}) — not counted",
                event="battle_menu_claim_unverified",
                task=self.task,
                claim_kind=kind,
                streak=self._unverified_streak,
            )
            if self._unverified_streak >= _MAX_UNVERIFIED_CLAIMS or self._claim_attempts >= _MAX_CLAIMS_PER_RUN:
                self._abort_unverified_claim(frame, kind)
                return True
            return False
        self._unverified_streak = 0
        self._claims_done += 1
        if kind == "daily_quest":
            self.detail = f"Claimed daily quest #{self._claims_done}"
            self._log("Daily Quest claimed", event="daily_quest_claimed", count=self._claims_done)
        elif kind == "daily_chest":
            ms = pending.get("key")
            self._seen_keys.add(("daily_chest", ms))  # claimed this run: never tapped or counted again
            self.detail = f"Claimed weekly chest ({ms})"
            self._log("Weekly Challenge chest claimed", event="daily_reward_claimed", milestone=ms, count=self._claims_done)
        elif kind == "event_mission":
            self.detail = f"Claimed event mission #{self._claims_done}"
            self._log(
                "Event Mission claimed",
                event="event_mission_claimed",
                medals=pending.get("medals_after"),
                count=self._claims_done,
            )
        elif kind == "event_relic":
            self.detail = "Claimed the free relic"
            self._log("Event free relic claimed", event="event_relic_claimed", count=self._claims_done)
        elif kind == "guild_chest":
            thr = pending.get("key")
            self._seen_keys.add(("guild_chest", thr))  # claimed this run: never tapped again, even while it reads stale
            self.detail = f"Claimed Guild chest ({thr})"
            self._log(
                f"Guild reward chest ({thr}) claimed",
                event="guild_reward_claimed",
                threshold=thr,
                total_contribution=pending.get("total_contribution"),
                count=self._claims_done,
            )
        return False

    def _step_work(self, now: float) -> bool:
        grabbed = self._verified_grab_and_fg()
        if grabbed is None:
            return self.active
        fresh, disp = grabbed
        task = self.task

        # Never run overlay work or dismiss taps if we are still on the live battle HUD
        mstate = detectors.side_menu_state(fresh)
        if mstate in ("closed", "open"):
            self._failures += 1
            if self._failures >= 2:
                return self._abort("overlay did not open (still on battle HUD)")
            self._next_step_at = now + self._step_delay_sec
            return True

        # After a claim the post-claim step runs the same header / bar safety check on its own bounded reads
        if self._waiting_dismiss:
            if self._step_reward_screen(fresh, disp, now):
                return self.active
        else:
            danger = self._frame_has_forbidden_overlay(fresh)
            if danger:
                return self._abort(danger)
        worker = WORKERS.get(task)
        if worker is not None:
            return worker(self, fresh, disp, now)

        self.phase = RoutinePhase.RETURN_TO_GAME
        return True

    def owns_screen(self) -> bool:
        return self.active
