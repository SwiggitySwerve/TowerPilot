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

from towerpilot import detectors, loadouts, ocr, screens
from towerpilot.enums import RoutineEntry, RoutinePhase
from towerpilot.gates import FrameRefusal, verified_frame
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines import registry
from towerpilot.routines import cards, daily, event, guild, history, modules, store
from towerpilot.routines.constants import (
    _MAX_FAILURES,
    _MAX_RETURN_ATTEMPTS,
    _MAX_REWARD_TAPS,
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
    _pt_in_rect,
)
from towerpilot.routines.history import BattleHistoryStore
from towerpilot.routines.vision import _has_dangerous_overlay_text, _home_tap_fit


VALID_TASKS = registry.task_ids()
# A gem prize as a reveal shows it ("50 GEMS", "+1,000 Gems"): a number and the word alone, nothing else on the line
_REVEAL_GEM_PRIZE_RE = re.compile(r"\+?\s*\d[\d,.]*\s*[KMBTQ]?\s*GEMS?", re.IGNORECASE)

# Off-battle the same overlays open from Home (Event / Guild from the left rail, Daily Missions from the
# top-right MISSIONS button): task -> (Home entry / overlay name, header token on the opened screen)
_HOME_RAIL_ENTRY: dict[str, tuple[str, str]] = registry.home_entry_map()
HOME_ENTRY_TASKS = tuple(_HOME_RAIL_ENTRY)
# Home-entry taps are menu taps: a 16px inset that still holds after the tapper's jitter and press drift
_HOME_TAP_MARGIN_PX = 16 + TAP_JITTER_PX + TAP_DRIFT_PX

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
    "modules": modules.new_cursor,
    "event_missions": event.new_cursor,
    "daily_quests": daily.new_cursor,
    store.TASK: store.new_cursor,
}
# Store Gift taps that are not on the Store itself (side menu toggle, cart icon, return bar); every other tap the
# routine makes must carry a store_* target that passes _store_tap_refusal
_STORE_NON_STORE_REASONS = frozenset({
    "battle_menu:open", "battle_menu:close", f"battle_menu:open_{store.TASK}", f"battle_menu:return_{store.TASK}",
    f"battle_menu:home_open_{store.TASK}",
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
        stop_event: threading.Event | None = None,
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
        self._swipe = swipe
        self._log = log
        self._history_store = history_store
        self._account_store = account_store
        self._notify = notify
        self._stop_event = stop_event or threading.Event()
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
        self._next_step_at: float = 0.0
        self._failures: int = 0
        self._return_attempts: int = 0
        self._page: int = 0
        self._claims_done: int = 0
        self._claim_attempts: int = 0
        self._pending_claim: dict[str, Any] | None = None
        self._accumulated_runs: list[dict[str, Any]] = []
        self._seen_keys: set[tuple[Any, ...]] = set()
        self._seen_items: set[str] = set()
        self._waiting_dismiss: bool = False
        self._reward_waits: int = 0
        self._reward_taps: int = 0
        self._cancelling: bool = False
        self._abort_reason_after_return: str | None = None
        # The overlay ('event' / 'guild' / 'daily' / 'store') a routine opened from the battle may have left open when it aborted
        # past opening it. The collector's popup escape may return from that one screen only while this names it
        # (cleared on the next start, the battle HUD back, a known screen, the episode's end, or a stop).
        self.left_overlay: str | None = None
        self.cursor: Any = None
        self.last_results: dict[str, dict[str, Any]] = {}
        self._trigger: str = "manual"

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

    def start(self, task: str, *, battle_live: bool, trigger: str = "manual", entry: str = RoutineEntry.BATTLE) -> dict[str, Any]:
        """`entry="battle"`: open via the live battle side menu. `entry="home"`: open via the Home rail."""
        if task not in VALID_TASKS:
            raise ValueError(f"task must be one of {VALID_TASKS}")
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
            self._next_step_at = 0.0
            self._failures = 0
            self._return_attempts = 0
            self._page = 0
            self._claims_done = 0
            self._claim_attempts = 0
            self._pending_claim = None
            self._accumulated_runs = []
            self._seen_keys = set()
            self._seen_items = set()
            self._waiting_dismiss = False
            self._reward_waits = 0
            self._reward_taps = 0
            self._cancelling = False
            self._abort_reason_after_return = None
            self.left_overlay = None
            cursor_factory = WORKER_CURSORS.get(task)
            self.cursor = cursor_factory() if cursor_factory else None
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

    def cancel(self, *, hard: bool = False) -> dict[str, Any]:
        """Cancel the routine. When `hard=False` and an overlay is open, drains via verified return-to-game first."""
        with self._lock:
            was = self.active
            task = self.task
            if not was:
                return self.status()
            if (
                not hard
                and self.phase
                in (RoutinePhase.WORK, RoutinePhase.RETURN_TO_GAME, RoutinePhase.CLOSE_MENU, RoutinePhase.VERIFY_HOME_TARGET)
                and not self._stop_event.is_set()
            ):
                self._cancelling = True
                self._waiting_dismiss = False
                self._pending_claim = None
                self._return_attempts = 0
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
            self.active = False
            self.task = None
            self.phase = RoutinePhase.IDLE
            self.detail = ""
            self.error = None
            self._cancelling = False
            self._abort_reason_after_return = None
            self._log(f"Battle Menu routine cancelled ({task})", event="battle_menu_cancelled", task=task)
            return self.status()

    def _read_lines(self, img: np.ndarray, *, scale: float = 1.0) -> list[tuple[int, int, str]]:
        if self._lines_fn is not None:
            batches = self._lines_fn([img])
            return batches[0] if batches else []
        batches = ocr.read_lines([img], scale=scale, timeout=2.5)
        return batches[0] if batches else []

    def _read_header(self, frame: np.ndarray) -> str:
        hx, hy, hw, hh = detectors.scale_rect(REF_OVERLAY_HEADER, frame.shape)
        crop = frame[hy : hy + hh, hx : hx + hw]
        if self._lines_fn is not None:
            lines = self._read_lines(crop, scale=1.5)
            return " ".join(t for _, _, t in lines).upper()
        texts = ocr.read_texts([crop], scale=1.5, timeout=2.0)
        return (texts[0] if texts else "").upper()

    def _read_return_bar(self, frame: np.ndarray) -> str:
        rx, ry, rw, rh = detectors.scale_rect(REF_RETURN_BAR, frame.shape)
        crop = frame[ry : ry + rh, rx : rx + rw]
        if self._lines_fn is not None:
            lines = self._read_lines(crop, scale=1.5)
            return " ".join(t for _, _, t in lines).upper()
        texts = ocr.read_texts([crop], scale=1.5, timeout=2.0)
        return (texts[0] if texts else "").upper()

    def _verified_grab_and_fg(self) -> tuple[np.ndarray, int | None] | None:
        result = verified_frame(self._grab, self._check_fg, self._stop_event)
        if isinstance(result, FrameRefusal):
            if result.kind == "stopped":
                self.cancel(hard=True)
            elif result.kind == "capture_failed":
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    self._abort(f"capture failed: {result.error}")
            else:
                self._abort(f"foreground blocked: {result.detail}")
            return None
        return result.frame, result.input_display

    def _abort(self, reason: str) -> bool:
        task = self.task
        # Only phases entered after the overlay was verified open (OPEN_TARGET can abort before its tap is sent)
        opened = self.phase in (RoutinePhase.WORK, RoutinePhase.RETURN_TO_GAME)
        self.left_overlay = (
            _HOME_RAIL_ENTRY[task][0]
            if task in _HOME_RAIL_ENTRY and self.entry == RoutineEntry.BATTLE and opened and not self._stop_event.is_set()
            else None
        )
        self.active = False
        self.phase = RoutinePhase.ABORTED
        self.detail = reason
        self.error = reason
        self._cancelling = False
        self._abort_reason_after_return = None
        self._pending_claim = None
        if task is not None:
            self.last_results[task] = {
                "at": round(time.time(), 3),
                "ok": False,
                "summary": reason,
                "trigger": self._trigger,
                "entry": str(self.entry),
                "claimed": None,
            }
        self._log(f"Battle Menu routine aborted ({task}): {reason}", event="battle_menu_aborted", task=task, reason=reason)
        if callable(self._notify):
            try:
                self._notify(f"Battle Menu routine paused ({task}): {reason}")
            except Exception:
                pass
        return False

    def _abort_via_return(self, reason: str) -> bool:
        """Attempt bounded verified return-to-game before finalizing an abort, so overlays don't strand harvesting."""
        self._abort_reason_after_return = reason
        self._waiting_dismiss = False
        self._pending_claim = None
        self._return_attempts = 0
        self.phase = RoutinePhase.RETURN_TO_GAME
        self.detail = f"Returning to battle ({reason})"
        return True

    def _finish(self, result: dict[str, Any], summary: str) -> bool:
        task = self.task or "unknown"
        if self._cancelling:
            self.active = False
            self.task = None
            self.phase = RoutinePhase.IDLE
            self.detail = ""
            self.error = None
            self._cancelling = False
            return False
        if self._abort_reason_after_return:
            return self._abort(self._abort_reason_after_return)
        self.active = False
        self.phase = RoutinePhase.DONE
        self.detail = summary
        self.error = None
        self.last_result = {"task": task, "summary": summary, **result}
        self.last_completed_at[task] = round(time.time(), 3)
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
        pt: tuple[int, int],
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None,
        allow_close_toggle: bool = False,
        guild_guard: bool = False,
        allow_guild_750_chest: bool = False,
        target: screens.Target | None = None,
        allow_store_icon: bool = False,
    ) -> dict[str, Any] | None:
        """Single point-level safety fence enforced on EVERY Battle Menu routine tap.

        Home-entry taps are menu taps (CLAUDE.md rule 3): they also need `target`, validated on this frame. Every
        Store Gift tap on the Store itself, from either entry, needs a store_* target that passes _store_tap_refusal.
        """
        menu_state = detectors.side_menu_state(frame)
        forbidden: list[tuple[int, int, int, int]] = []
        # Keep EXIT BATTLE & STORE fences unconditional; exempt only header-verified Guild 750 chest
        if not (allow_guild_750_chest and guild_guard and menu_state == "obscured"):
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
        if self.task == store.TASK and (
            reason not in _STORE_NON_STORE_REASONS or (target is not None and target.name.startswith("store_"))
        ):
            why = self._store_tap_refusal(pt, frame, target)
            if why is not None:
                msg = f"refused Store tap ({reason}): {why}"
                if reason.startswith("battle_menu:return_"):
                    self._abort(msg)  # leaving is the refused tap
                else:
                    self._abort_via_return(msg)
                return None
            fit = _home_tap_fit(target.rect) if target is not None else None
            return self._tap(pt, frame, reason=reason, input_display=input_display, jitter_px=fit[1] if fit else 0)
        # literal on purpose: this gate's body stays identical to the pre-split battle_menu._safe_tap
        if self.entry == "home":
            why = self._home_tap_refusal(pt, frame, target)
            if why is not None:
                msg = f"refused Home tap ({reason}): {why}"
                if reason.startswith(("battle_menu:return_", "battle_menu:home_open_")):
                    self._abort(msg)  # nothing to leave, or leaving is the refused tap
                else:
                    self._abort_via_return(msg)
                return None
            # Jitter capped to the room inside the verified target (target is set: the gate passed)
            fit = _home_tap_fit(target.rect) if target is not None else None
            return self._tap(pt, frame, reason=reason, input_display=input_display, jitter_px=fit[1] if fit else 0)
        return self._tap(pt, frame, reason=reason, input_display=input_display)

    def _home_tap_refusal(self, pt: tuple[int, int], frame: np.ndarray, target: screens.Target | None) -> str | None:
        """Rule 3 menu-tap gate for a Home-entry tap: why it is refused on this frame, or None."""
        if target is None:
            return "no validated target"
        fit = _home_tap_fit(target.rect)
        x, y, w, h = target.rect
        if fit is None or not (
            x + fit[0] <= pt[0] <= x + w - 1 - fit[0] and y + fit[0] <= pt[1] <= y + h - 1 - fit[0]
        ):
            return "tap point inside the inset margin"
        if target.name == "reward_skip":
            # A claim's reward reveal covers the overlay: SKIP in its button and NEXT re-read on this frame, no
            # spend text, and the target is exactly the SKIP button
            try:
                lines = self._read_lines(frame)
            except ocr.ERRORS as exc:
                return f"reward reveal not re-read ({exc})"
            if not self._is_reward_reveal(frame, lines):
                return "screen not identified as a reward reveal"
            if self._reward_screen_has_spend_text(frame, lines):
                return "forbidden or purchase text on the reward reveal"
            skip = detectors.scale_rect(REF_REWARD_SKIP_BUTTON, frame.shape)
            return None if target.rect == skip else "target reward_skip is not the SKIP button"
        if target.name.startswith("rail_") or target.name in ("home_missions", "nav_store"):
            # Home identified and the entry label (or, for the Store tab, the allowlisted rect) checked by the open step
            return None if screens.validate_target("home", target, frame.shape) else f"target {target.name} not allowed on home"
        # Inside an overlay: name the actual screen on this frame, then validate the target against it
        overlay = _HOME_RAIL_ENTRY[self.task or ""][0]
        actual = screens.identify_rail_overlay(self._read_header(frame), self._read_return_bar(frame))
        if actual is None:
            return "screen not identified as an Event, Guild or Daily Missions overlay"
        if target.name != "return" and actual != overlay:
            return f"screen is the {actual.title()} overlay, not {overlay.title()}"
        if not screens.validate_target(actual, target, frame.shape):
            return f"target {target.name} not allowed on the {actual.title()} overlay"
        return None

    def _store_tap_refusal(self, pt: tuple[int, int], frame: np.ndarray, target: screens.Target | None) -> str | None:
        """Rule 2 / 3 gate for a tap on the Store, from either entry: why it is refused on this frame, or None.

        The only Store taps: the free gift's CLAIM REWARDS, the gem reveal's CLAIM, and (from Home) the Battle tab back.
        Each is re-read on this very frame (the Store header, the gift tile or the reveal) and must be the same target.
        """
        if target is None or not target.name.startswith("store_"):
            return "no validated Store target"
        fit = _home_tap_fit(target.rect)
        x, y, w, h = target.rect
        if fit is None or not (
            x + fit[0] <= pt[0] <= x + w - 1 - fit[0] and y + fit[0] <= pt[1] <= y + h - 1 - fit[0]
        ):
            return "tap point inside the inset margin"
        try:
            lines = self._read_lines(frame)
            if screens.has_modal_offer_text([t for _y, _x, t in lines]):
                return "an offer dialog is on the screen"
            if target.name == "store_reveal_claim":
                again = screens.store_reveal_target(lines, frame.shape)
                if again is None or again.rect != target.rect:
                    return "screen not identified as the gift's gem reveal"
                return None if screens.validate_target("store_reveal", target, frame.shape) else "reveal CLAIM not allowed"
            battle = self.entry != RoutineEntry.HOME
            if not screens.identify_store_screen(self._read_header(frame), self._read_return_bar(frame), battle=battle):
                return "screen not identified as the Store"
        except ocr.ERRORS as exc:
            return f"Store not re-read ({exc})"
        if target.name == "store_gift":
            state, again = screens.store_gift_tile(lines, frame.shape)
            if state != "claimable" or again is None or again.rect != target.rect:
                return f"free gift tile not verified on the tap frame ({state})"
        elif target.name == "store_nav_battle":
            if battle:
                return "the Battle tab is only the Home Store's way back"
            if screens.text_in_rect(lines, target.rect, frame.shape):
                return "text on the Battle tab (an icon): something covers it"
        else:
            return f"target {target.name} not allowed on the Store"
        return None if screens.validate_target("store", target, frame.shape) else f"target {target.name} not allowed on the Store"

    def _tap_point(self, rect: tuple[int, int, int, int], battle_inset: int) -> tuple[int, int] | None:
        """Battle taps sample as before; Home-entry taps keep the inset plus drift (and capped jitter) or get no point."""
        if self.entry == RoutineEntry.HOME:
            fit = _home_tap_fit(rect)
            return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])
        return detectors.sample_interior_point(rect, inset_px=battle_inset)

    def _frame_has_forbidden_overlay(self, frame: np.ndarray) -> str | None:
        """Check header & return bar for promo/purchase/game-stats/forbidden text (Rule 2)."""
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
            self._abort(f"return bar not verified (saw '{bar_text[:40]}') — refusing blind tap")
            return False
        scaled = detectors.scale_rect(REF_RETURN_BAR, frame.shape)
        pt = self._tap_point(scaled, 16)
        if pt is None:
            self._abort("return bar too small for an inset tap")
            return False
        target = screens.Target("return", scaled, bar_text, ("home",))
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
            return self._tap_reward_skip(frame, disp, now, lines, overlay)
        if self.entry == RoutineEntry.HOME:
            back = screens.identify_rail_overlay(hdr, bar) == overlay
        else:
            back = token in hdr and screens.is_return_bar_label(bar)
        if back:
            self._waiting_dismiss = False
            self._reward_waits = self._reward_taps = 0
            self._failures = 0
            return False
        seen = "; ".join(t.strip() for _, _, t in lines[:4] if t.strip()) or "no text"
        return self._wait_reward_screen(now, f"saw '{seen[:80]}'")

    def _tap_reward_skip(
        self, frame: np.ndarray, disp: int | None, now: float, lines: list[tuple[int, int, str]], overlay: str
    ) -> bool:
        """One verified SKIP tap on a reward reveal; every attempt counts against the cap, sent or not."""
        if self._reward_screen_has_spend_text(frame, lines):
            self._abort("forbidden or purchase text on a reward reveal — refusing tap")
            return True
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
        """Execute at most one verified step. Returns True while owning the loop."""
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
                scaled_icon = detectors.scale_rect(_TASK_ICON_RECTS[self.task], fresh.shape)
                pt = detectors.sample_interior_point(scaled_icon, inset_px=12)
                res = self._safe_tap(
                    pt, fresh, reason=f"battle_menu:open_{self.task}", input_display=disp, allow_store_icon=is_store
                )
                if res is not None:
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
                return self._step_work(now)

            if self.phase == RoutinePhase.RETURN_TO_GAME:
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
                    if self.task == store.TASK:
                        return self._step_store_leave(fresh, disp, now)
                    if not screens.is_return_bar_label(self._read_return_bar(fresh)):
                        # Mid-transition or an unexpected screen: wait, never tap blind
                        self._return_attempts += 1
                        if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                            return self._abort("Home not confirmed after leaving the overlay")
                        self._next_step_at = now + self._step_delay_sec
                        return True
                if mstate == "closed":
                    return self._complete_current_task()
                if mstate == "open":
                    self.phase = RoutinePhase.CLOSE_MENU
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                if self.task == store.TASK:
                    handled = self._step_store_leave(fresh, disp, now)
                    if handled is not None:
                        return handled
                self._return_attempts += 1
                if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                    return self._abort("could not return to battle from overlay")
                ok = self._tap_verified_return_to_game(fresh, disp, reason=f"battle_menu:return_{self.task}")
                if not self.active:
                    return False
                if ok:
                    self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == RoutinePhase.CLOSE_MENU:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "closed":
                    return self._complete_current_task()
                if mstate == "open":
                    self._failures += 1
                    if self._failures > _MAX_FAILURES:
                        return self._abort("could not close Battle Menu after repeated taps")
                    rect = detectors.scale_rect(REF_MENU_CLOSE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    self._safe_tap(pt, fresh, reason="battle_menu:close", input_display=disp, allow_close_toggle=True)
                    self._next_step_at = now + 0.8
                    return self.active
                # Unexpected overlay popped back -> bounded verified return
                self.phase = RoutinePhase.RETURN_TO_GAME
                self._next_step_at = now + 0.5
                return True

            return False

    def _read_rail_lines(self, frame: np.ndarray) -> list[tuple[int, int, str]]:
        """OCR the Home left rail; lines come back in frame coordinates."""
        rx, ry, rw, rh = detectors.scale_rect(screens.REF_HOME_LEFT_RAIL, frame.shape)
        lines = self._read_lines(frame[ry : ry + rh, rx : rx + rw], scale=2.0)
        return [(y + ry, x + rx, t) for y, x, t in lines]

    def _read_missions_lines(self, frame: np.ndarray) -> list[tuple[int, int, str]]:
        """OCR the Home top-right MISSIONS button region; lines come back in frame coordinates."""
        rx, ry, rw, rh = detectors.scale_rect(screens.REF_HOME_MISSIONS_ROI, frame.shape)
        lines = self._read_lines(frame[ry : ry + rh, rx : rx + rw], scale=1.0)  # 2.0 misreads it as "Miss10Ns"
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
            target = screens.home_missions_target(self._read_missions_lines(fresh), fresh.shape)
            why = "MISSIONS button label not found unambiguously"
        elif scr.name == "home":
            target = screens.home_rail_target(
                self._read_rail_lines(fresh), rail_entry, fresh.shape, scr.facts.get("trophy_rect")
            )
            why = f"{rail_entry.title()} label not found unambiguously below the Tournament entry"
        if target is not None and screens.validate_target("home", target, fresh.shape):
            pt = self._tap_point(target.rect, target.inset_px)
            why = "rail label too small for an inset tap"
        if pt is not None:
            res = self._safe_tap(pt, fresh, reason=f"battle_menu:home_open_{task}", input_display=disp, target=target)
            if not self.active:
                return False
            if res is not None:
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
            stats = self._history_store.merge_runs(self._accumulated_runs)
            return self._finish(
                stats,
                f"Battle History synced ({stats['added']} new, {stats['total']} total runs)",
            )
        if task == "cards":
            return self._finish(
                {"cards_seen": len(self._seen_items)},
                f"Cards scanned in battle ({len(self._seen_items)} cards)",
            )
        if task == "modules":
            return self._finish(
                {"modules_seen": len(self._seen_items)},
                f"Modules scanned in battle ({len(self._seen_items)} modules)",
            )
        if task == "daily_quests":
            return self._finish(
                {"claimed": self._claims_done},
                f"Daily Quests checked ({self._claims_done} claimed)",
            )
        if task == "guild_rewards":
            return self._finish(
                {"claimed": self._claims_done},
                f"Guild Rewards checked ({self._claims_done} claimed)",
            )
        if task == "event_missions":
            return self._finish(
                {"claimed": self._claims_done},
                f"Event Missions checked ({self._claims_done} claimed)",
            )
        if task == store.TASK:
            return self._finish(
                {"claimed": self._claims_done},
                f"Store Gift checked ({self._claims_done} claimed)",
            )
        return self._finish({}, "Routine finished")

    def _step_store_leave(self, fresh: np.ndarray, disp: int | None, now: float) -> bool | None:
        """Store Gift leaving the Store: collect a gem reveal still covering it (its verified CLAIM), or from Home tap
        the bottom-bar Battle tab on a verified Store. None from the battle with no reveal: the return bar step runs."""
        try:
            lines = self._read_lines(fresh)
        except ocr.ERRORS:
            lines = []
        reveal = screens.store_reveal_target(lines, fresh.shape)
        if reveal is not None:
            return store.tap_reveal_claim(self, fresh, disp, now, reveal, reason=f"battle_menu:return_collect_{store.TASK}")
        if self.entry != RoutineEntry.HOME:
            return None
        self._return_attempts += 1
        if self._return_attempts > _MAX_RETURN_ATTEMPTS:
            return self._abort("Home not confirmed after leaving the Store")
        if screens.identify_store_screen(self._read_header(fresh), self._read_return_bar(fresh), battle=False):
            rect = detectors.scale_rect(screens.REF_NAV_HOME, fresh.shape)
            pt = store.menu_tap_point(rect)
            if pt is None:
                return self._abort("Battle tab too small for an inset tap")
            target = screens.Target("store_nav_battle", rect, "BATTLE", ("home",))
            self._safe_tap(pt, fresh, reason=f"battle_menu:return_{store.TASK}", input_display=disp, target=target)
            if not self.active:
                return False
        # Otherwise mid-transition or an unexpected screen: wait, never tap blind
        self._next_step_at = now + self._step_delay_sec
        return True

    def _confirm_pending_claim(self, *, kind: str, still_present: bool) -> None:
        """Verify on the next frame that the tapped claim target disappeared before counting/logging."""
        pending = self._pending_claim
        if pending is None or pending.get("kind") != kind:
            return
        self._pending_claim = None
        if still_present:
            self._log(
                f"Claim target did not clear ({kind}) — not counted",
                event="battle_menu_claim_unverified",
                task=self.task,
                claim_kind=kind,
            )
            return
        self._claims_done += 1
        if kind == "daily_quest":
            self.detail = f"Claimed daily quest #{self._claims_done}"
            self._log("Daily Quest claimed", event="daily_quest_claimed", count=self._claims_done)
        elif kind == "daily_chest":
            ms = pending.get("key")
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
        elif kind == "guild_chest":
            thr = pending.get("key")
            self.detail = f"Claimed Guild chest ({thr})"
            self._log(
                f"Guild reward chest ({thr}) claimed",
                event="guild_reward_claimed",
                threshold=thr,
                total_contribution=pending.get("total_contribution"),
                count=self._claims_done,
            )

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
