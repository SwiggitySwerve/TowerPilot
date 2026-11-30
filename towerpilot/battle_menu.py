"""In-battle Side Menu routine controller & Battle History persistent store.

Safely opens the live battle side menu (`REF_SIDE_MENU_TOGGLE`) to execute
read-only observations and zero-spend free reward claims without ever ending
or disrupting a live battle:
- `history`:       View Battle History -> scrape authoritative Coins, Coins/hr,
                   Cells, Wave, Tier, Date, and exact real duration -> merge into
                   `data/battle_history.json` to reconcile the Run Ledger.
- `cards`:         View Cards -> scan owned/equipped cards into AccountStore.
- `modules`:       View Modules -> scan equipped/owned modules into AccountStore.
- `daily_quests`:  View Daily Missions -> claim completed free quests (excluding
                   5-gem reroll icons) and unlocked Weekly Challenge reward chests.
- `guild_rewards`: View Guild -> claim unlocked free Guild contribution chests
                   (100 / 250 / 500 / 750), strictly excluding Store and Leave.
- `event_missions`: View Event (star icon) Missions tab -> claim completed free
                   mission medals (`CLAIM n`) top-down, verified by the medal counter,
                   stopping at the first COMPLETED card. Never touches the Event Boost
                   price button, Event Shop, or Bots.

`guild_rewards`, `event_missions` and `daily_quests` also have a Home entry (`entry="home"`):
off-battle, on a confirmed Home, tap the rail's Event / Guild "Ends in" label or the top-right
MISSIONS button, verify the opened screen's header, run the same claim work, and return via
the verified bar to Home.

Safety invariants (CLAUDE.md Rules 2 & 3):
- Runs 1 step per collector tick (0 extra threads) with fresh ADB + foreground
  checks before every tap/swipe.
- Every dismiss/return tap verifies the frame is an unobstructed overlay with
  zero promo/purchase/denylisted text; return-to-game taps require fresh OCR
  reading `RETURN TO GAME` inside the bottom bar.
- Every tap passes a point-level forbidden-zone check (Store, EXIT BATTLE,
  Guild Leave, Guild Store).
- Daily/Guild claims are verified on the subsequent frame before incrementing
  claim counters or logging claimed events.
"""
from __future__ import annotations

import copy
import threading
import time
from typing import Any, Callable

import numpy as np

from towerpilot import detectors, loadouts, ocr, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines import registry
from towerpilot.routines.daily import (
    _CHEST_ART_GREY_MIN,
    _CHEST_CLAIMED_GREEN_MIN,
    _COMPLETED_RE,
    _chest_artwork_ratio,
    _white_lock_ratio,
    detect_daily_missions_claimables,
)
from towerpilot.routines.event import (
    _EVT_BTN_BORDER_PX,
    _EVT_BTN_FILL_MAX_BGR,
    _EVT_BTN_GLOW_HSV,
    _EVT_BTN_H,
    _EVT_BTN_MIN_GLOW_COLS,
    _EVT_BTN_MIN_SOLIDITY,
    _EVT_BTN_W,
    _EVT_CLAIM_RE,
    _EVT_PURCHASE_RE,
    _EVT_SETTLE_CHECKS,
    _EVT_STAGE_RE,
    _EVT_VERIFY_CHECKS,
    _MAX_EVT_PAGES,
    _MAX_EVT_TOP_SWIPES,
    _REF_EVT_BUY_GUARD_PX,
    _REF_EVT_CLAIM_LX,
    _REF_EVT_LIST_Y,
    _REF_EVT_MEDALS_BOX,
    _REF_EVT_SWIPE_X,
    detect_event_claim_button,
    detect_event_mission_claims,
)
from towerpilot.routines.geometry import (
    _TASK_ICON_RECTS,
    REF_FORBIDDEN_EXIT,
    REF_FORBIDDEN_GUILD_LEAVE,
    REF_FORBIDDEN_GUILD_STORE,
    REF_FORBIDDEN_STORE,
    REF_MENU_CARDS,
    REF_MENU_CLOSE,
    REF_MENU_DAILY,
    REF_MENU_EVENT,
    REF_MENU_GUILD,
    REF_MENU_HISTORY,
    REF_MENU_MODULES,
    REF_OVERLAY_HEADER,
    REF_RETURN_BAR,
    REF_REWARD_DISMISS_PT,
    _pt_in_rect,
)
from towerpilot.routines.guild import _CONTRIB_RE, _GUILD_CHEST_X_BY_THRESHOLD, detect_guild_claimables
from towerpilot.routines.history import (
    _CELLS_RE,
    _COINS_RE,
    _CPH_RE,
    _DATE_RE,
    _TIER_RE,
    _WAVE_RE,
    DEFAULT_HISTORY_PATH,
    BattleHistoryStore,
    _date_sort_key,
    history_entry_key,
    parse_battle_history_page,
)
from towerpilot.routines.vision import (
    _DANGER_OVERLAY_RE,
    _clean_amount,
    _estimate_token_center_x,
    _find_green_claim_buttons,
    _green_checkmark_ratio,
    _has_dangerous_overlay_text,
)

VALID_TASKS = registry.task_ids()

# Off-battle the same overlays open from Home (Event / Guild from the left rail, Daily Missions from the
# top-right MISSIONS button): task -> (Home entry / overlay name, header token on the opened screen)
_HOME_RAIL_ENTRY: dict[str, tuple[str, str]] = registry.home_entry_map()
HOME_ENTRY_TASKS = tuple(_HOME_RAIL_ENTRY)
# Home-entry taps are menu taps: a 16px inset that still holds after the tapper's jitter and press drift
_HOME_TAP_MARGIN_PX = 16 + TAP_JITTER_PX + TAP_DRIFT_PX


def _home_tap_fit(rect: tuple[int, int, int, int]) -> tuple[int, int] | None:
    """(edge margin, jitter cap) for a Home-entry tap in `rect`: the 16px inset and press drift always hold;
    jitter only goes as far as the rect leaves room. None when even inset + drift does not fit."""
    room = (min(rect[2], rect[3]) - 1) // 2 - 16 - TAP_DRIFT_PX
    if room < 0:
        return None
    jitter = min(TAP_JITTER_PX, room)
    return 16 + TAP_DRIFT_PX + jitter, jitter

_STEP_DELAY_SEC = 1.0
_MOD_STEP_DELAY_SEC = 0.55
_MAX_FAILURES = 4
_MAX_SCROLL_PAGES = 3
_MAX_MOD_INV_PAGES = 5
_MAX_MOD_INV_TOP_SWIPES = 4
_MAX_MOD_INV_TAPS = 50
_MOD_INV_STALL_MAD = 2.5
_MAX_CLAIMS_PER_RUN = 10
_MAX_RETURN_ATTEMPTS = 4

# Module scan safety fences (1080x2560 reference)
_REF_MOD_SLOT_X = (100, 980)
_REF_MOD_SLOT_Y = (450, 870)
_REF_MOD_INV_X = (40, 1040)
_REF_MOD_INV_Y = (1100, 2235)
_REF_MOD_INV_ROI = (30, 1090, 1020, 1170)
_REF_MOD_SAFE_DISMISS = (540, 140)
_REF_MOD_BUY_Y = (310, 420)
_REF_MOD_CLOSE_X_MIN = 680
_REF_MOD_CLOSE_Y = (130, 900)

if set(_TASK_ICON_RECTS) != set(VALID_TASKS):
    raise RuntimeError(
        "routine registry and _TASK_ICON_RECTS disagree: "
        f"{sorted(set(VALID_TASKS) ^ set(_TASK_ICON_RECTS))} need an icon rect in routines/geometry.py"
    )

_TASK_LABELS: dict[str, str] = registry.labels()










































class BattleMenuRoutine:
    """Single-step-per-tick controller for safe in-battle Side Menu routines."""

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
        self.entry: str = "battle"
        self.phase: str = "idle"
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
        self._cancelling: bool = False
        self._abort_reason_after_return: str | None = None
        self._reset_module_cursor()
        self._reset_event_cursor()

    def _reset_event_cursor(self) -> None:
        self._evt_substate: str = "top"
        self._evt_top_swipes: int = 0
        self._evt_tab_taps: int = 0
        self._evt_last_sig: tuple[str, ...] | None = None
        self._evt_prev_medals: int | None = None
        self._evt_settle_waits: int = 0

    def _reset_module_cursor(self) -> None:
        self._mod_substate: str = "init"
        self._mod_preset: str | None = None
        self._mod_slots: dict[str, dict[str, Any]] = {}
        self._mod_slot_idx: int = 0
        self._mod_current_slot: str | None = None
        self._mod_current_base: dict[str, Any] = {}
        self._mod_inv_page: int = 0
        self._mod_inv_top_swipes: int = 0
        self._mod_inv_queue: list[dict[str, Any]] = []
        self._mod_inv_taps: int = 0
        self._mod_inv_has_lower: bool = False
        self._mod_inv_prev_roi: np.ndarray | None = None
        self._mod_seen_sigs: list[tuple[str, np.ndarray]] = []
        self._mod_current_tile: dict[str, Any] | None = None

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

    def start(self, task: str, *, battle_live: bool, trigger: str = "manual", entry: str = "battle") -> dict[str, Any]:
        """`entry="battle"`: open via the live battle side menu. `entry="home"`: open via the Home rail."""
        if task not in VALID_TASKS:
            raise ValueError(f"task must be one of {VALID_TASKS}")
        if entry == "home":
            if task not in HOME_ENTRY_TASKS:
                raise ValueError(f"{_TASK_LABELS[task]} has no Home entry")
        elif entry != "battle":
            raise ValueError("entry must be 'battle' or 'home'")
        elif not battle_live:
            raise RuntimeError("Battle Menu routines require a live battle on screen")
        with self._lock:
            if self.active:
                raise RuntimeError(f"Battle Menu routine already running ({self.task})")
            self.active = True
            self.task = task
            self.entry = entry
            if entry == "home":
                self.phase = "open_home_target"
                self.detail = f"Opening {_TASK_LABELS[task]} from Home"
            else:
                self.phase = "open_menu"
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
            self._cancelling = False
            self._abort_reason_after_return = None
            self._reset_module_cursor()
            self._reset_event_cursor()
            where = ", from Home" if entry == "home" else ""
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
                and self.phase in ("work", "return_to_game", "close_menu", "verify_home_target")
                and not self._stop_event.is_set()
            ):
                self._cancelling = True
                self._waiting_dismiss = False
                self._pending_claim = None
                self._return_attempts = 0
                if not (
                    self.task == "modules"
                    and self.phase == "work"
                    and self._mod_substate in ("read_slot_detail", "verify_slot_closed", "read_inv_detail", "verify_inv_closed")
                ):
                    self.phase = "return_to_game"
                self.detail = "Cancelling — returning cleanly to battle"
                self._next_step_at = 0.0
                self._log(f"Battle Menu routine cancelling ({task})", event="battle_menu_cancelled", task=task)
                return self.status()
            self.active = False
            self.task = None
            self.phase = "idle"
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
        if self._stop_event.is_set():
            self.cancel(hard=True)
            return None
        try:
            fresh, disp = self._grab()
        except Exception as exc:
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                self._abort(f"capture failed: {exc}")
            return None
        ok, why = self._check_fg(disp)
        if not ok:
            self._abort(f"foreground blocked: {why}")
            return None
        return fresh, disp

    def _abort(self, reason: str) -> bool:
        task = self.task
        self.active = False
        self.phase = "aborted"
        self.detail = reason
        self.error = reason
        self._cancelling = False
        self._abort_reason_after_return = None
        self._pending_claim = None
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
        self.phase = "return_to_game"
        self.detail = f"Returning to battle ({reason})"
        return True

    def _finish(self, result: dict[str, Any], summary: str) -> bool:
        task = self.task or "unknown"
        if self._cancelling:
            self.active = False
            self.task = None
            self.phase = "idle"
            self.detail = ""
            self.error = None
            self._cancelling = False
            return False
        if self._abort_reason_after_return:
            return self._abort(self._abort_reason_after_return)
        self.active = False
        self.phase = "done"
        self.detail = summary
        self.error = None
        self.last_result = {"task": task, "summary": summary, **result}
        self.last_completed_at[task] = round(time.time(), 3)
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
    ) -> dict[str, Any] | None:
        """Single point-level safety fence enforced on EVERY Battle Menu routine tap.

        Home-entry taps are menu taps (CLAUDE.md rule 3): they also need `target`, validated on this frame.
        """
        menu_state = detectors.side_menu_state(frame)
        forbidden: list[tuple[int, int, int, int]] = []
        # Keep EXIT BATTLE & STORE fences unconditional; exempt only header-verified Guild 750 chest
        if not (allow_guild_750_chest and guild_guard and menu_state == "obscured"):
            forbidden.append(REF_FORBIDDEN_EXIT)
        if not allow_close_toggle:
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
        if target.name.startswith("rail_") or target.name == "home_missions":
            # Home identified and the entry label re-read on this frame by the open step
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

    def _tap_point(self, rect: tuple[int, int, int, int], battle_inset: int) -> tuple[int, int] | None:
        """Battle taps sample as before; Home-entry taps keep the inset plus drift (and capped jitter) or get no point."""
        if self.entry == "home":
            fit = _home_tap_fit(rect)
            return None if fit is None else detectors.sample_strict_interior_point(rect, margin_px=fit[0])
        return detectors.sample_interior_point(rect, inset_px=battle_inset)

    def _frame_has_forbidden_overlay(self, frame: np.ndarray) -> str | None:
        """Check header & return bar for promo/purchase/game-stats/forbidden text (Rule 2)."""
        hdr = self._read_header(frame)
        if _has_dangerous_overlay_text(hdr) or screens.is_forbidden_label(hdr):
            return f"forbidden or purchase overlay detected ({hdr[:48]})"
        bar = self._read_return_bar(frame)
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

    def _tap_verified_reward_dismiss(self, frame: np.ndarray, disp: int | None, *, reason: str) -> bool:
        """Dismiss a reward modal ONLY when battle HUD is obscured and zero promo/spend/stats text is shown."""
        if detectors.side_menu_state(frame) in ("closed", "open"):
            return False
        danger = self._frame_has_forbidden_overlay(frame)
        if danger:
            self._abort(danger)
            return False
        # Require either verified RETURN TO GAME bar or explicit reward-popup text (never blind on unknown modal)
        bar_text = self._read_return_bar(frame)
        hdr = self._read_header(frame)
        safe_context = (
            "RETURN TO GAME" in bar_text
            or "CONTINUE" in bar_text
            or "DAILY" in hdr
            or "MISSION" in hdr
            or "GUILD" in hdr
            or "REWARD" in hdr
            or "CLAIMED" in hdr
        )
        if not safe_context:
            self._abort("unidentified overlay during reward dismiss — refusing blind tap")
            return False
        pt = detectors.scale_point(REF_REWARD_DISMISS_PT, frame.shape)
        return (
            self._safe_tap(
                (int(round(pt[0])), int(round(pt[1]))),
                frame,
                reason=reason,
                input_display=disp,
                guild_guard=(self.task == "guild_rewards"),
            )
            is not None
        )

    def step(self, frame: np.ndarray, now: float) -> bool:
        """Execute at most one verified step. Returns True while owning the loop."""
        with self._lock:
            if not self.active or self.task is None:
                return False
            if now < self._next_step_at:
                return True

            if self.phase == "open_menu":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "open":
                    self.phase = "open_target"
                    self.detail = f"Opening {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                if mstate == "closed":
                    rect = detectors.scale_rect(detectors.REF_SIDE_MENU_TOGGLE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    res = self._safe_tap(pt, fresh, reason="battle_menu:open", input_display=disp, allow_close_toggle=True)
                    if res is not None:
                        self.phase = "open_target"
                        self.detail = f"Opening {_TASK_LABELS[self.task]}"
                        self._failures = 0
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("battle side menu toggle not visible")
                self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == "open_target":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if mstate == "closed":
                    self.phase = "open_menu"
                    self._next_step_at = now + 0.4
                    return True
                if mstate != "open":
                    # Never treat an unexpected obscured screen (run ended / promo popup) as our target overlay
                    return self._abort("battle HUD obscured before target icon was tapped")
                scaled_icon = detectors.scale_rect(_TASK_ICON_RECTS[self.task], fresh.shape)
                pt = detectors.sample_interior_point(scaled_icon, inset_px=12)
                res = self._safe_tap(pt, fresh, reason=f"battle_menu:open_{self.task}", input_display=disp)
                if res is not None:
                    self.phase = "work"
                    self.detail = f"Reading {_TASK_LABELS[self.task]}"
                    self._failures = 0
                    self._next_step_at = now + self._step_delay_sec
                return self.active

            if self.phase == "open_home_target":
                return self._step_open_home_target(now)

            if self.phase == "verify_home_target":
                return self._step_verify_home_target(now)

            if self.phase == "work":
                return self._step_work(now)

            if self.phase == "return_to_game":
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return self.active
                fresh, disp = grabbed
                mstate = detectors.side_menu_state(fresh)
                if self.entry == "home":
                    # Success only on a confirmed Home; a battle HUD here was not this routine's doing
                    if mstate in ("closed", "open"):
                        return self._abort("battle HUD on screen before Home was confirmed")
                    if screens.identify(fresh).name == "home":
                        return self._complete_current_task()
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
                    self.phase = "close_menu"
                    self._failures = 0
                    self._next_step_at = now + 0.3
                    return True
                self._return_attempts += 1
                if self._return_attempts > _MAX_RETURN_ATTEMPTS:
                    return self._abort("could not return to battle from overlay")
                ok = self._tap_verified_return_to_game(fresh, disp, reason=f"battle_menu:return_{self.task}")
                if not self.active:
                    return False
                if ok:
                    self._next_step_at = now + self._step_delay_sec
                return True

            if self.phase == "close_menu":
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
                self.phase = "return_to_game"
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
        if scr.name == "home" and rail_entry == "daily":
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
                self.phase = "verify_home_target"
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
        if screens.identify_rail_overlay(hdr, bar) == rail_entry:
            self.phase = "work"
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
        return self._finish({}, "Routine finished")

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

        danger = self._frame_has_forbidden_overlay(fresh)
        if danger:
            return self._abort(danger)

        if task == "history":
            hdr = self._read_header(fresh)
            if "HISTORY" not in hdr:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected BATTLE HISTORY, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            lines = self._read_lines(fresh, scale=1.0)
            parsed = parse_battle_history_page(lines, frame_height=fresh.shape[0])
            new_on_page = 0
            for item in parsed:
                k = history_entry_key(item)
                if k not in self._seen_keys:
                    self._seen_keys.add(k)
                    self._accumulated_runs.append(item)
                    new_on_page += 1
            self._page += 1
            self._failures = 0
            self.detail = f"Battle History page {self._page} ({len(self._accumulated_runs)} runs)"
            if self._page < _MAX_SCROLL_PAGES and new_on_page > 0:
                sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
                self._swipe(
                    (int(round(540 * sx)), int(round(1920 * sy))),
                    (int(round(540 * sx)), int(round(720 * sy))),
                    fresh,
                    duration_ms=550,
                    reason=f"battle_menu:scroll_history_{self._page}",
                    input_display=disp,
                )
                self._next_step_at = now + self._step_delay_sec
                return True
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        if task == "cards":
            hdr = self._read_header(fresh)
            if "CARD" not in hdr and self._page == 0:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected CARDS, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            obs = loadouts.parse_cards_page(fresh)
            cards_found = obs.get("cards") or []
            new_cards = 0
            for c in cards_found:
                slug = str(c.get("slug") or c.get("name") or "")
                if slug and slug not in self._seen_items:
                    self._seen_items.add(slug)
                    new_cards += 1
            if cards_found or obs.get("active_slots"):
                self._account_store.record_cards_scan(
                    obs.get("active_preset"),
                    cards_found,
                    active_slots=obs.get("active_slots"),
                )
            self._page += 1
            self._failures = 0
            self.detail = f"Cards page {self._page} ({len(self._seen_items)} seen)"
            if self._page < _MAX_SCROLL_PAGES and new_cards > 0:
                sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
                self._swipe(
                    (int(round(540 * sx)), int(round(2050 * sy))),
                    (int(round(540 * sx)), int(round(1150 * sy))),
                    fresh,
                    duration_ms=550,
                    reason=f"battle_menu:scroll_cards_{self._page}",
                    input_display=disp,
                )
                self._next_step_at = now + self._step_delay_sec
                return True
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        if task == "modules":
            return self._step_modules_work(fresh, disp, now)

        if task == "event_missions":
            return self._step_event_work(fresh, disp, now)

        if task == "daily_quests":
            if self._waiting_dismiss and self.entry == "home":
                # From Home there is no fixed-point dismiss: wait until Daily Missions is identified again
                if screens.identify_rail_overlay(self._read_header(fresh), self._read_return_bar(fresh)) != "daily":
                    self._failures += 1
                    if self._failures >= _MAX_FAILURES:
                        return self._abort("Weekly chest reward popup did not clear; not tapping an unidentified popup")
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._waiting_dismiss = False
                self._failures = 0
            if self._waiting_dismiss:
                self._waiting_dismiss = False
                self._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_daily_reward")
                if not self.active:
                    return False
                self._next_step_at = now + self._step_delay_sec
                return True
            hdr = self._read_header(fresh)
            if "DAILY" not in hdr and "MISSION" not in hdr:
                return self._abort_via_return(f"expected DAILY MISSIONS, saw '{hdr[:32]}'")

            lines = self._read_lines(fresh, scale=1.5)
            found = detect_daily_missions_claimables(fresh, lines, button_ocr_fn=self._button_ocr_fn)

            # From Home, mission claims are picked and counted by the exact CLAIM label only
            home_labels = self._home_daily_claim_labels(fresh, lines) if self.entry == "home" else []
            claim_count = len(home_labels) if self.entry == "home" else len(found["mission_claims"])

            # Verify any pending claim from previous tick before tapping again
            if self._pending_claim is not None:
                pk = self._pending_claim.get("kind")
                if pk == "daily_quest":
                    prev_cnt = int(self._pending_claim.get("prev_count", 0))
                    still = claim_count >= prev_cnt
                    self._confirm_pending_claim(kind="daily_quest", still_present=still)
                elif pk == "daily_chest":
                    # Positive evidence only: the tapped chest box now shows the claimed checkmark
                    x, y, w, h = self._pending_claim.get("rect") or (0, 0, 0, 0)
                    still = _green_checkmark_ratio(fresh[y : y + h, x : x + w]) < _CHEST_CLAIMED_GREEN_MIN
                    self._confirm_pending_claim(kind="daily_chest", still_present=still)

            if self._claim_attempts < _MAX_CLAIMS_PER_RUN:
                if home_labels:
                    return self._tap_home_daily_claim(fresh, disp, lines, home_labels, now)
                if found["mission_claims"] and self.entry != "home":
                    rect = found["mission_claims"][0]
                    pt = detectors.sample_interior_point(rect, inset_px=10)
                    res = self._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp)
                    if res is not None:
                        self._claim_attempts += 1
                        self._pending_claim = {"kind": "daily_quest", "prev_count": len(found["mission_claims"])}
                        self._failures = 0
                        self.detail = f"Claiming daily quest ({self._claim_attempts})"
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
                if found["chest_claims"]:
                    ms, rect = found["chest_claims"][0]
                    if self.entry == "home" and (
                        not screens.daily_chest_row_clean(lines, fresh.shape) or screens.text_in_rect(lines, rect, fresh.shape)
                    ):
                        return self._abort_via_return("unexpected text in the Weekly Challenge row; not tapping a chest")
                    x, y, w, h = rect
                    if self.entry == "home" and _chest_artwork_ratio(fresh[y : y + h, x : x + w]) < _CHEST_ART_GREY_MIN:
                        return self._abort_via_return(f"no chest artwork at Weekly chest ({ms}); not tapping")
                    pt = self._tap_point(rect, 14)
                    if pt is None:
                        return self._abort_via_return(f"Weekly chest ({ms}) too small for an inset tap")
                    res = self._safe_tap(
                        pt,
                        fresh,
                        reason=f"battle_menu:claim_weekly_{ms}",
                        input_display=disp,
                        target=screens.Target("daily_chest", rect, str(ms), ("daily",)),
                    )
                    if res is not None:
                        self._claim_attempts += 1
                        self._pending_claim = {"kind": "daily_chest", "key": ms, "rect": rect}
                        self._waiting_dismiss = True
                        self._failures = 0
                        self.detail = f"Claiming weekly chest ({ms})"
                        self._next_step_at = now + self._step_delay_sec
                    return self.active
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True

        if task == "guild_rewards":
            if self._waiting_dismiss and self.entry == "home":
                # From Home there is no fixed-point dismiss: wait until the Guild screen is identified again
                if screens.identify_rail_overlay(self._read_header(fresh), self._read_return_bar(fresh)) != "guild":
                    self._failures += 1
                    if self._failures >= _MAX_FAILURES:
                        return self._abort("Guild reward popup did not clear; not tapping an unidentified popup")
                    self._next_step_at = now + self._step_delay_sec
                    return True
                self._waiting_dismiss = False
                self._failures = 0
            if self._waiting_dismiss:
                self._waiting_dismiss = False
                self._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_guild_reward")
                if not self.active:
                    return False
                self._next_step_at = now + self._step_delay_sec
                return True
            hdr = self._read_header(fresh)
            if "GUILD" not in hdr:
                return self._abort_via_return(f"expected GUILD, saw '{hdr[:32]}'")

            lines = self._read_lines(fresh, scale=1.5)
            found = detect_guild_claimables(fresh, lines)

            if self._pending_claim is not None and self._pending_claim.get("kind") == "guild_chest":
                thr = self._pending_claim.get("key")
                still = any(t == thr for t, _ in found["chest_claims"])
                self._confirm_pending_claim(kind="guild_chest", still_present=still)

            if self._claim_attempts < _MAX_CLAIMS_PER_RUN and found["chest_claims"]:
                thr, rect = found["chest_claims"][0]
                pt = self._tap_point(rect, 12)
                if pt is None:
                    return self._abort_via_return(f"Guild chest ({thr}) too small for an inset tap")
                res = self._safe_tap(
                    pt,
                    fresh,
                    reason=f"battle_menu:claim_guild_{thr}",
                    input_display=disp,
                    guild_guard=True,
                    allow_guild_750_chest=(thr == 750),
                    target=screens.Target("guild_chest", rect, str(thr), ("guild",)),
                )
                if res is not None:
                    self._claim_attempts += 1
                    self._pending_claim = {
                        "kind": "guild_chest",
                        "key": thr,
                        "total_contribution": found["total_contribution"],
                    }
                    self._waiting_dismiss = True
                    self._failures = 0
                    self.detail = f"Claiming Guild chest ({thr})"
                    self._next_step_at = now + self._step_delay_sec
                return self.active
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True

        self.phase = "return_to_game"
        return True

    @staticmethod
    def _is_forbidden_module_detail(detail: dict[str, Any]) -> bool:
        if detail.get("forbidden"):
            return True
        for key in ("name", "forbidden_text", "popup_text", "raw_text"):
            val = detail.get(key)
            if isinstance(val, str) and screens.is_forbidden_label(val):
                return True
        for sub in detail.get("substats") or ():
            if isinstance(sub, str) and screens.is_forbidden_label(sub):
                return True
        return False

    @staticmethod
    def _safe_mod_dismiss_pt(close_center: Any, frame_shape: tuple[int, ...]) -> tuple[int, int]:
        fh, fw = int(frame_shape[0]), int(frame_shape[1])
        sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
        if isinstance(close_center, (tuple, list)) and len(close_center) == 2:
            cx, cy = int(round(close_center[0])), int(round(close_center[1]))
            in_buy = int(round(_REF_MOD_BUY_Y[0] * sy)) <= cy <= int(round(_REF_MOD_BUY_Y[1] * sy))
            in_exit = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_EXIT, frame_shape))
            in_store = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_STORE, frame_shape))
            if (
                not in_buy
                and not in_exit
                and not in_store
                and int(round(_REF_MOD_CLOSE_X_MIN * sx)) <= cx < fw
                and int(round(_REF_MOD_CLOSE_Y[0] * sy)) <= cy <= int(round(_REF_MOD_CLOSE_Y[1] * sy))
            ):
                return (cx, cy)
        dx, dy = detectors.scale_point(_REF_MOD_SAFE_DISMISS, frame_shape)
        return (int(round(dx)), int(round(dy)))

    def _mod_inv_roi(self, frame: np.ndarray) -> np.ndarray:
        x, y, w, h = detectors.scale_rect(_REF_MOD_INV_ROI, frame.shape)
        return frame[y : y + h, x : x + w].copy()

    def _step_modules_work(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Walk all 4 main equipped module slots + Epic+ inventory tiles (ignoring Rare/Common)."""
        parse_eq = self._parse_modules_fn or loadouts.parse_modules_equipped
        parse_det = self._parse_detail_fn or loadouts.parse_module_detail
        detect_inv = self._detect_mod_inv_fn or loadouts.detect_module_inventory_tiles
        delay = min(self._step_delay_sec, _MOD_STEP_DELAY_SEC)
        fh, fw = fresh.shape[:2]
        sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)

        # 1) Initial screen verify + read 4 outer equipped slots
        if self._mod_substate == "init":
            hdr = self._read_header(fresh)
            if "MODULE" not in hdr:
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort_via_return(f"expected MODULES, saw '{hdr[:32]}'")
                self._next_step_at = now + self._step_delay_sec
                return True
            obs = parse_eq(fresh)
            self._mod_preset = obs.get("active_preset")
            self._mod_slots = dict(obs.get("slots") or {})
            self._mod_slot_idx = 0
            self._failures = 0
            for slot_key, entry in self._mod_slots.items():
                if not isinstance(entry, dict):
                    continue
                if entry.get("level") is None and not entry.get("rarity") and not entry.get("slug"):
                    continue
                self._account_store.record_module_slot(
                    self._mod_preset,
                    slot_key,
                    {
                        "slug": entry.get("slug"),
                        "name": entry.get("name"),
                        "level": entry.get("level"),
                        "rarity": entry.get("rarity") or "",
                    },
                )
            self._mod_substate = "tap_slot"

        # 2) Tap each of the 4 main equipped slots to read exact module name & substats
        if self._mod_substate == "tap_slot":
            if self._mod_slot_idx >= len(loadouts.MODULE_SLOT_ORDER):
                self._mod_inv_top_swipes = 0
                self._mod_inv_prev_roi = None
                self._mod_substate = "scroll_inv_top"
            else:
                slot = loadouts.MODULE_SLOT_ORDER[self._mod_slot_idx]
                slot_info = dict(self._mod_slots.get(slot) or {})
                center = slot_info.get("center")
                if isinstance(center, (tuple, list)) and len(center) == 2:
                    cx, cy = int(round(center[0])), int(round(center[1]))
                else:
                    rx, ry, rw, rh = detectors.scale_rect(loadouts.REF_MODULE_SLOTS[slot], fresh.shape)
                    cx, cy = rx + rw // 2, ry + rh // 2
                if not (
                    int(round(_REF_MOD_SLOT_X[0] * sx)) <= cx <= int(round(_REF_MOD_SLOT_X[1] * sx))
                    and int(round(_REF_MOD_SLOT_Y[0] * sy)) <= cy <= int(round(_REF_MOD_SLOT_Y[1] * sy))
                ):
                    self._mod_slot_idx += 1
                    return True
                res = self._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_slot_{slot}", input_display=disp)
                if res is None:
                    return self.active
                self._mod_current_slot = slot
                self._mod_current_base = slot_info
                self._mod_substate = "read_slot_detail"
                self.detail = f"Reading equipped {slot.title()} ({self._mod_slot_idx + 1}/4)"
                self._next_step_at = now + delay
                return True

        # 3) Read opened equipped-slot detail popup & dismiss safely
        if self._mod_substate == "read_slot_detail":
            slot = self._mod_current_slot or loadouts.MODULE_SLOT_ORDER[min(self._mod_slot_idx, 3)]
            detail = parse_det(fresh)
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                if detail.get("slug"):
                    merged = {
                        "slug": detail.get("slug"),
                        "name": detail.get("name"),
                        "slot": detail.get("slot") or slot,
                        # Slot level (player's slot, read off the Modules screen); modules have no level
                        "level": self._mod_current_base.get("level") if self._mod_current_base.get("level") is not None else detail.get("level"),
                        "rarity": detail.get("rarity") or self._mod_current_base.get("rarity") or "",
                        "substats": list(detail.get("substats") or []),
                    }
                    self._account_store.record_module_slot(self._mod_preset, slot, merged)
                    self._seen_items.add(str(merged["slug"]))
                else:
                    self._log(
                        f"Equipped module slot '{slot}' did not match catalog",
                        event="module_slot_unmatched",
                        slot=slot,
                        popup_text=str(detail.get("popup_text") or "")[:240],
                    )
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                if self._safe_tap(pt, fresh, reason=f"battle_menu:mod_close_{slot}", input_display=disp) is None:
                    return self.active
                self._mod_slot_idx += 1
                self._mod_substate = "verify_slot_closed"
                self._failures = 0
                self._next_step_at = now + delay
                return True
            hdr = self._read_header(fresh)
            if "MODULE" in hdr:
                self._mod_slot_idx += 1
                self._mod_substate = "tap_slot"
                self._failures = 0
                self._next_step_at = now + 0.25
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return(f"could not read module detail for {slot}")
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "verify_slot_closed":
            detail = parse_det(fresh)
            if detail is None and "MODULE" in self._read_header(fresh):
                self._failures = 0
                if self._cancelling:
                    self.phase = "return_to_game"
                    self._next_step_at = now + 0.2
                    return True
                self._mod_substate = "tap_slot"
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("module detail popup did not close")
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                self._safe_tap(pt, fresh, reason="battle_menu:mod_close_retry", input_display=disp)
            self._next_step_at = now + delay
            return self.active

        # 3b) Scroll Modules Inventory back to top (game persists last scroll offset across opens)
        if self._mod_substate == "scroll_inv_top":
            inv_roi = self._mod_inv_roi(fresh)
            at_top = False
            if self._mod_inv_top_swipes > 0 and self._mod_inv_prev_roi is not None:
                if inv_roi.shape == self._mod_inv_prev_roi.shape and inv_roi.size > 0:
                    mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - self._mod_inv_prev_roi.astype(np.float32))))
                    if mad < _MOD_INV_STALL_MAD:
                        at_top = True
            if at_top or self._mod_inv_top_swipes >= _MAX_MOD_INV_TOP_SWIPES:
                self._mod_inv_prev_roi = None
                self._mod_substate = "scan_inv_page"
            else:
                self._mod_inv_prev_roi = inv_roi
                self._mod_inv_top_swipes += 1
                self._swipe(
                    (int(round(540 * sx)), int(round(1240 * sy))),
                    (int(round(540 * sx)), int(round(2060 * sy))),
                    fresh,
                    duration_ms=480,
                    reason=f"battle_menu:scroll_mod_inv_top_{self._mod_inv_top_swipes}",
                    input_display=disp,
                )
                self.detail = "Scrolling Modules inventory to top"
                self._next_step_at = now + 0.6
                return True

        # 4) Scan visible Epic+ inventory tiles (skip Rare/Common & visual dupes)
        if self._mod_substate == "scan_inv_page":
            inv_roi = self._mod_inv_roi(fresh)
            if self._mod_inv_page > 0 and self._mod_inv_prev_roi is not None:
                if inv_roi.shape == self._mod_inv_prev_roi.shape and inv_roi.size > 0:
                    mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - self._mod_inv_prev_roi.astype(np.float32))))
                    if mad < _MOD_INV_STALL_MAD:
                        self.phase = "return_to_game"
                        self._next_step_at = now + 0.4
                        return True
            self._mod_inv_prev_roi = inv_roi

            detected = detect_inv(fresh)
            self._mod_inv_has_lower = bool(detected.get("has_lower_tier"))
            queue: list[dict[str, Any]] = []
            for tile in detected.get("tiles") or []:
                if self._mod_inv_taps + len(queue) >= _MAX_MOD_INV_TAPS:
                    break
                rar = str(tile.get("rarity") or "")
                sig = tile.get("sig")
                if isinstance(sig, np.ndarray) and loadouts.is_duplicate_module_sig(rar, sig, self._mod_seen_sigs):
                    continue
                if isinstance(sig, np.ndarray):
                    self._mod_seen_sigs.append((rar, sig))
                queue.append(tile)
            self._mod_inv_queue = queue
            if queue:
                self._mod_substate = "tap_inv_tile"
            else:
                return self._advance_mod_inv_page(fresh, disp, now)

        # 5) Tap queued Epic+ inventory tile -> read detail -> record unique module -> dismiss
        if self._mod_substate == "tap_inv_tile":
            if not self._mod_inv_queue or self._mod_inv_taps >= _MAX_MOD_INV_TAPS:
                return self._advance_mod_inv_page(fresh, disp, now)
            tile = self._mod_inv_queue.pop(0)
            cx, cy = int(round(tile["center"][0])), int(round(tile["center"][1]))
            if not (
                int(round(_REF_MOD_INV_X[0] * sx)) <= cx <= int(round(_REF_MOD_INV_X[1] * sx))
                and int(round(_REF_MOD_INV_Y[0] * sy)) <= cy <= int(round(_REF_MOD_INV_Y[1] * sy))
            ):
                self._next_step_at = now + 0.1
                return True
            res = self._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_inv_{self._mod_inv_taps}", input_display=disp)
            if res is None:
                return self.active
            self._mod_inv_taps += 1
            self._mod_current_tile = tile
            self._mod_substate = "read_inv_detail"
            self.detail = f"Inspecting Epic+ inventory ({len(self._seen_items)} unique, {self._mod_inv_taps} checked)"
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "read_inv_detail":
            detail = parse_det(fresh)
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                if detail.get("slug"):
                    tile_rar = (self._mod_current_tile or {}).get("rarity") or ""
                    self._account_store.record_module_item(
                        {
                            "slug": detail.get("slug"),
                            "name": detail.get("name"),
                            "slot": detail.get("slot") or "",
                            "rarity": detail.get("rarity") or tile_rar,
                            "substats": list(detail.get("substats") or []),
                        }
                    )
                    self._seen_items.add(str(detail["slug"]))
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                if self._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close", input_display=disp) is None:
                    return self.active
                self._mod_substate = "verify_inv_closed"
                self._failures = 0
                self._next_step_at = now + delay
                return True
            if "MODULE" in self._read_header(fresh):
                self._mod_substate = "tap_inv_tile"
                self._failures = 0
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("could not read inventory module detail")
            self._next_step_at = now + delay
            return True

        if self._mod_substate == "verify_inv_closed":
            detail = parse_det(fresh)
            if detail is None and "MODULE" in self._read_header(fresh):
                self._failures = 0
                if self._cancelling:
                    self.phase = "return_to_game"
                    self._next_step_at = now + 0.2
                    return True
                self._mod_substate = "tap_inv_tile"
                self._next_step_at = now + 0.2
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("inventory module popup did not close")
            if detail is not None:
                if self._is_forbidden_module_detail(detail):
                    return self._abort("forbidden prompt detected on module popup")
                pt = self._safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
                self._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close_retry", input_display=disp)
            self._next_step_at = now + delay
            return self.active

        self.phase = "return_to_game"
        return True

    def _advance_mod_inv_page(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Scroll Modules Inventory down one page if Epic+ rows remain, else return to battle."""
        if (
            self._mod_inv_has_lower
            or self._mod_inv_page + 1 >= _MAX_MOD_INV_PAGES
            or self._mod_inv_taps >= _MAX_MOD_INV_TAPS
        ):
            self.detail = f"Modules scan done ({len(self._seen_items)} unique)"
            self.phase = "return_to_game"
            self._failures = 0
            self._next_step_at = now + 0.4
            return True
        sx = fresh.shape[1] / float(detectors.REF_W)
        sy = fresh.shape[0] / float(detectors.REF_H)
        self._swipe(
            (int(round(540 * sx)), int(round(2060 * sy))),
            (int(round(540 * sx)), int(round(1240 * sy))),
            fresh,
            duration_ms=520,
            reason=f"battle_menu:scroll_mod_inv_{self._mod_inv_page + 1}",
            input_display=disp,
        )
        self._mod_inv_page += 1
        self._mod_substate = "scan_inv_page"
        self.detail = f"Scrolling Modules inventory (page {self._mod_inv_page + 1}, {len(self._seen_items)} unique)"
        self._next_step_at = now + 0.75
        return True

    @staticmethod
    def _home_daily_claim_labels(fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> list[tuple[int, int, str]]:
        """Exact CLAIM labels on the Daily mission cards, top first (left of the reroll icons)."""
        sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
        return sorted(
            (int(ly), int(lx), t)
            for ly, lx, t in lines
            if t.strip().upper() == "CLAIM" and lx <= 860 * sx and 560 * sy <= ly <= 2280 * sy
        )

    def _tap_home_daily_claim(
        self,
        fresh: np.ndarray,
        disp: int | None,
        lines: list[tuple[int, int, str]],
        labels: list[tuple[int, int, str]],
        now: float,
    ) -> bool:
        """Home-entry Daily claim: tap the real CLAIM button under the topmost exact CLAIM label on a mission
        card, only when that label is the button's only text. The battle entry keeps its own aim."""
        sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
        ly, lx, text = labels[0]
        label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
        lane = (int(round(120 * sx)), ly - int(round(40 * sy)), int(round(740 * sx)), int(round(130 * sy)))
        button = detect_event_claim_button(fresh, label_box, lane)
        if button is None:
            return self._abort_via_return("Daily CLAIM button not found unambiguously; not tapping")
        outer, _fill = button
        if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, labels[0], outer, fresh.shape):
            return self._abort_via_return("other text on the Daily CLAIM button; not tapping")
        tap_rect = screens.event_claim_tap_rect(outer, lane)
        if tap_rect is None or not screens.box_inside(label_box, tap_rect):
            return self._abort_via_return("Daily CLAIM label is off the claim lane; not tapping")
        pt = self._tap_point(tap_rect, 16)
        if pt is None:
            return self._abort_via_return("Daily CLAIM button too small for an inset tap")
        target = screens.Target("daily_claim", tap_rect, text, ("daily",), label_box=label_box)
        res = self._safe_tap(pt, fresh, reason="battle_menu:claim_daily_quest", input_display=disp, target=target)
        if res is not None:
            self._claim_attempts += 1
            self._pending_claim = {"kind": "daily_quest", "prev_count": len(labels)}
            self._failures = 0
            self.detail = f"Claiming daily quest ({self._claim_attempts})"
            self._next_step_at = now + self._step_delay_sec
        return self.active

    def _step_event_work(self, fresh: np.ndarray, disp: int | None, now: float) -> bool:
        """Claim completed Event Missions top-down; stop at the first COMPLETED card or the list footer.

        One action per tick: a CLAIM tap is counted only when the medal counter rises on the
        next frame. Claimed cards advance in place to their next stage (which may already be
        met), so the same page is re-read after every claim before scrolling on.
        """
        hdr = self._read_header(fresh)
        if "EVENT" not in hdr:
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return(f"expected EVENT screen, saw '{hdr[:32]}'")
            self._next_step_at = now + self._step_delay_sec
            return True

        lines = self._read_lines(fresh, scale=1.0)
        found = detect_event_mission_claims(lines, fresh.shape)
        sx = fresh.shape[1] / float(detectors.REF_W)
        sy = fresh.shape[0] / float(detectors.REF_H)

        medals = found["medals"]
        prev_medals, self._evt_prev_medals = self._evt_prev_medals, medals
        if self._pending_claim is not None and self._pending_claim.get("kind") == "event_mission":
            before = self._pending_claim.get("medals_before")
            rose = before is not None and medals is not None and medals > before
            checks = int(self._pending_claim.get("checks", 0))
            if not rose and checks < _EVT_VERIFY_CHECKS:
                # The medal counter counts up for ~2s after a claim: re-read before judging
                self._pending_claim["checks"] = checks + 1
                self._next_step_at = now + 0.8
                return True
            self._pending_claim["medals_after"] = medals
            self._confirm_pending_claim(kind="event_mission", still_present=not rose)

        if not found["on_missions"]:
            # The Event screen may reopen on Event Shop / Bots: switch to Missions once, by its re-read label
            tab = next(
                (
                    ly
                    for ly, lx, t in lines
                    if t.strip().upper() == "MISSIONS" and lx < 330 * sx and 240 * sy <= ly <= 340 * sy
                ),
                None,
            )
            if tab is not None and self._evt_tab_taps < 1:
                self._evt_tab_taps += 1
                pt = (int(round(170 * sx)), int(tab + round(20 * sy)))
                tab_rect = (int(round(90 * sx)), int(tab - round(15 * sy)), int(round(160 * sx)), int(round(70 * sy)))
                if self.entry == "home":
                    pt = self._tap_point(tab_rect, 16)
                    if pt is None:
                        return self._abort_via_return("Missions tab too small for an inset tap")
                tab_target = screens.Target("missions_tab", tab_rect, "MISSIONS", ("event",))
                if self._safe_tap(pt, fresh, reason="battle_menu:event_missions_tab", input_display=disp, target=tab_target) is None:
                    return self.active
                self.detail = "Opening Event Missions tab"
                self._next_step_at = now + self._step_delay_sec
                return True
            self._failures += 1
            if self._failures >= _MAX_FAILURES:
                return self._abort_via_return("Event Missions list not found")
            self._next_step_at = now + self._step_delay_sec
            return True
        self._failures = 0
        lane = int(round(_REF_EVT_SWIPE_X * sx))
        grab_dy = int(round(12 * sy))
        drag_px = int(round(900 * sy))

        if self._evt_substate == "top":
            if found["at_top"] or self._evt_top_swipes >= _MAX_EVT_TOP_SWIPES:
                self._evt_substate = "scan"
            else:
                self._evt_top_swipes += 1
                upper = [y for y, _t in found["desc"] if 400 * sy <= y <= 1400 * sy]
                y0 = (upper[0] + grab_dy) if upper else int(round(1300 * sy))
                self._swipe(
                    (lane, y0),
                    (lane, min(y0 + drag_px, int(round(2300 * sy)))),
                    fresh,
                    duration_ms=480,
                    reason=f"battle_menu:scroll_event_top_{self._evt_top_swipes}",
                    input_display=disp,
                )
                self.detail = "Scrolling Event Missions to top"
                self._next_step_at = now + 0.8
                return True

        if found["claims"] and self._claim_attempts < _MAX_CLAIMS_PER_RUN:
            # Let the previous claim's count-up finish, so it cannot verify this claim
            moving = medals is not None and prev_medals is not None and medals != prev_medals
            if moving and self._evt_settle_waits < _EVT_SETTLE_CHECKS:
                self._evt_settle_waits += 1
                self._next_step_at = now + 0.6
                return True
            self._evt_settle_waits = 0
            ly, lx, text = found["claim_labels"][0]
            claim_lane = tap_rect = found["claims"][0]
            label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
            if self.entry == "home":
                # Tap the real CLAIM button under this label, only when the label is its only text
                button = detect_event_claim_button(fresh, label_box, claim_lane)
                if button is None:
                    return self._abort_via_return("Event CLAIM button not found unambiguously; not tapping")
                outer, _fill = button
                if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, (ly, lx, text), outer, fresh.shape):
                    return self._abort_via_return("other text on the Event CLAIM button; not tapping")
                tap_rect = screens.event_claim_tap_rect(outer, claim_lane)
                if tap_rect is None or not screens.box_inside(label_box, tap_rect):
                    return self._abort_via_return("Event CLAIM label is off the claim lane; not tapping")
                # Never past the mission list's top or bottom edge
                list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
                top, bottom = max(tap_rect[1], list_lo), min(tap_rect[1] + tap_rect[3], list_hi)
                tap_rect = (tap_rect[0], top, tap_rect[2], bottom - top) if bottom > top else None
                if tap_rect is None or not screens.box_inside(label_box, tap_rect) or _home_tap_fit(tap_rect) is None:
                    tap_rect = None  # too near the list edge for a safe inset tap: scroll it into view below
            if tap_rect is not None:
                pt = self._tap_point(tap_rect, 16)
                if pt is None:
                    return self._abort_via_return("Event claim button too small for an inset tap")
                claim_target = screens.Target("event_claim", tap_rect, text, ("event",), label_box=label_box)
                res = self._safe_tap(pt, fresh, reason="battle_menu:claim_event_mission", input_display=disp, target=claim_target)
                if res is not None:
                    self._claim_attempts += 1
                    self._pending_claim = {"kind": "event_mission", "medals_before": found["medals"]}
                    self.detail = f"Claiming event mission ({self._claim_attempts})"
                    self._next_step_at = now + max(self._step_delay_sec, 1.2)
                return self.active

        sig = tuple(t for _y, t in found["desc"])
        if (
            found["completed_seen"]
            or found["end_seen"]
            or self._page >= _MAX_EVT_PAGES
            or self._claim_attempts >= _MAX_CLAIMS_PER_RUN
            or sig == self._evt_last_sig  # last scroll did not move the list
        ):
            self.detail = f"Event Missions done ({self._claims_done} claimed)"
            self.phase = "return_to_game"
            self._next_step_at = now + 0.4
            return True

        self._evt_last_sig = sig
        lower = [y for y, _t in found["desc"] if 1500 * sy <= y <= 2300 * sy]
        y0 = (lower[-1] + grab_dy) if lower else int(round(2200 * sy))
        self._swipe(
            (lane, y0),
            (lane, max(y0 - drag_px, int(round(400 * sy)))),
            fresh,
            duration_ms=520,
            reason=f"battle_menu:scroll_event_{self._page + 1}",
            input_display=disp,
        )
        self._page += 1
        self.detail = f"Scrolling Event Missions (page {self._page + 1})"
        self._next_step_at = now + 0.8
        return True
