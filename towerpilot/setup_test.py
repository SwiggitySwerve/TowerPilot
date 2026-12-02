"""Explicit user-triggered Battle Setup Test & gated low-wave surrender controller.

Allows iterating on battle setup (enter battle -> verify wave/HUD -> surrender ->
GAME STATS -> HOME -> hold) WITHOUT ever risking a live farming or tournament run:
- Never scheduled or triggered automatically; requires explicit user command.
- Hard-refuses tournament battles.
- Hard-refuses surrender whenever wave is unreadable or exceeds `max_wave` (hard cap <= 100).
- Runs 1 step per collector tick (zero extra threads) with fresh ADB + foreground checks.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import numpy as np

from towerpilot import detectors, gates, screens
from towerpilot.enums import SetupPhase
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX

MAX_ALLOWED_WAVE_CAP = 100
DEFAULT_MAX_WAVE = 50
_STEP_COOLDOWN_SEC = 1.2
_MAX_FAILURES = 4


class SetupTester:
    """Single-step-per-tick gated setup-test iteration & low-wave surrender controller."""

    def __init__(
        self,
        *,
        grab_verified_frame: Callable[[], tuple[np.ndarray, int | None]],
        check_foreground: Callable[[int | None], tuple[bool, str]],
        tap: Callable[..., dict[str, Any] | None],
        log: Callable[..., Any],
        notify: Callable[[str], None] | None = None,
        stop_event: threading.Event | None = None,
        step_cooldown_sec: float = _STEP_COOLDOWN_SEC,
    ) -> None:
        self._grab = grab_verified_frame
        self._check_fg = check_foreground
        self._tap = tap
        self._log = log
        self._notify = notify
        self._stop_event = stop_event or threading.Event()
        self._cooldown_sec = step_cooldown_sec

        self._lock = threading.RLock()
        self.active: bool = False
        self.mode: str = "idle"  # idle | iteration | surrender_only
        self.phase: str = SetupPhase.IDLE  # idle | enter_battle | wait_battle | open_menu | tap_exit | confirm_surrender | verify_decline | tap_home | done | aborted
        self.max_wave: int = DEFAULT_MAX_WAVE
        self.detail: str = ""
        self.error: str | None = None
        self.iterations_completed: int = 0
        self._next_step_at: float = 0.0
        self._failures: int = 0
        self._toggle_taps: int = 0
        self._stats_home_taps: int = 0
        self._decline_reason: str = ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active": self.active,
                "mode": self.mode,
                "phase": self.phase,
                "max_wave": self.max_wave,
                "detail": self.detail,
                "error": self.error,
                "iterations_completed": self.iterations_completed,
            }

    @staticmethod
    def _validate_max_wave(max_wave: int) -> int:
        if isinstance(max_wave, bool) or not isinstance(max_wave, int):
            raise ValueError("max_wave must be an integer")
        if not (1 <= max_wave <= MAX_ALLOWED_WAVE_CAP):
            raise ValueError(f"max_wave must be between 1 and {MAX_ALLOWED_WAVE_CAP}")
        return max_wave

    validate_max_wave = _validate_max_wave
    name = "setup_test"

    def owns_screen(self) -> bool:
        return self.active

    def start_surrender(
        self,
        *,
        battle_live: bool,
        current_wave: int | None,
        is_tournament: bool = False,
        max_wave: int = DEFAULT_MAX_WAVE,
    ) -> dict[str, Any]:
        """Request an immediate gated surrender of a low-wave non-tournament battle."""
        cap = self._validate_max_wave(max_wave)
        if not battle_live:
            raise RuntimeError("No live battle to surrender")
        if is_tournament:
            raise RuntimeError("Refused: setup-test surrender never cancels a tournament run")
        if current_wave is None or current_wave < 1:
            raise RuntimeError("Refused: current wave is unreadable or invalid; refusing blind surrender")
        if current_wave > cap:
            raise RuntimeError(
                f"Refused: live battle is at Wave {current_wave} (exceeds safety cap {cap})"
            )
        with self._lock:
            self.active = True
            self.mode = "surrender_only"
            self.phase = SetupPhase.OPEN_MENU
            self.max_wave = cap
            self.detail = f"Surrendering Wave {current_wave} (cap {cap})"
            self.error = None
            self._next_step_at = 0.0
            self._failures = 0
            self._toggle_taps = 0
            self._stats_home_taps = 0
            self._log(
                f"Setup test surrender armed at Wave {current_wave} (cap {cap})",
                event="setup_test_started",
                mode="surrender_only",
                wave=current_wave,
                max_wave=cap,
            )
            return self.status()

    def start_iteration(
        self,
        *,
        battle_live: bool,
        current_wave: int | None,
        is_tournament: bool = False,
        max_wave: int = DEFAULT_MAX_WAVE,
    ) -> dict[str, Any]:
        """Start a Home -> Battle -> verify wave <= cap -> Surrender -> Home setup test."""
        cap = self._validate_max_wave(max_wave)
        if battle_live and is_tournament:
            raise RuntimeError("Refused: setup test never cancels a tournament run")
        if battle_live and (current_wave is None or current_wave < 1 or current_wave > cap):
            raise RuntimeError(
                f"Live battle in progress (wave={current_wave}); wait until it finishes before running a setup test"
            )
        with self._lock:
            self.active = True
            self.mode = "iteration"
            self.phase = SetupPhase.OPEN_MENU if battle_live else SetupPhase.ENTER_BATTLE
            self.max_wave = cap
            self.detail = "Entering battle for setup test" if not battle_live else f"Surrendering Wave {current_wave}"
            self.error = None
            self._next_step_at = 0.0
            self._failures = 0
            self._toggle_taps = 0
            self._stats_home_taps = 0
            self._log(
                f"Setup test iteration armed (cap Wave {cap})",
                event="setup_test_started",
                mode="iteration",
                max_wave=cap,
            )
            return self.status()

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            was_active = self.active
            self.active = False
            self.mode = "idle"
            self.phase = SetupPhase.IDLE
            self.detail = ""
            self.error = None
            if was_active:
                self._log("Setup test cancelled", event="setup_test_cancelled")
            return self.status()

    def _abort(self, reason: str) -> bool:
        self.active = False
        self.mode = "idle"
        self.phase = SetupPhase.ABORTED
        self.detail = reason
        self.error = reason
        self._log(f"Setup test aborted: {reason}", event="setup_test_aborted", reason=reason)
        if callable(self._notify):
            try:
                self._notify(f"Setup test aborted: {reason}")
            except Exception:
                pass
        return False

    def _charge_stats_home_tap(self) -> bool:
        """Count one HOME tap on a GAME STATS screen. Once the budget is spent (checked on a fresh frame that still
        shows GAME STATS), abort and return False."""
        if self._stats_home_taps >= _MAX_FAILURES:
            self._abort(f"GAME STATS still showing after {self._stats_home_taps} HOME taps")
            return False
        self._stats_home_taps += 1
        return True

    def _verified_grab_and_fg(self) -> tuple[np.ndarray, int | None] | None:
        res = gates.verified_frame(self._grab, self._check_fg, self._stop_event)
        if isinstance(res, gates.FrameRefusal):
            if res.kind == "stopped":
                self.cancel()
            elif res.kind == "capture_failed":
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    self._abort(f"capture failed: {res.error}")
            else:
                self._abort(f"foreground blocked: {res.detail}")
            return None
        return res.frame, res.input_display

    def _check_wave_and_tourney_guard(self, frame: np.ndarray, *, known_wave: int | None = None) -> tuple[bool, str]:
        """Fail-closed fresh-frame guard: requires readable non-tournament tier and explicit 1 <= Wave <= cap."""
        _ = known_wave  # Never trust cached wave; CLAUDE.md requires fresh readable wave & tier.
        meta = detectors.read_battle_hud_meta(frame)
        if not meta.get("readable", True) or meta.get("tier") is None:
            return False, "battle HUD meta unreadable — refusing blind surrender"
        if meta.get("tournament"):
            return False, "tournament battle detected — surrender strictly forbidden"
        wave = detectors.read_wave_strict(frame)
        if wave is None or wave < 1:
            return False, "wave unreadable — refusing blind surrender"
        if wave > self.max_wave:
            return False, f"Wave {wave} exceeds safety cap {self.max_wave}"
        return True, f"Tier {meta['tier']} Wave {wave}"

    def _confirm_guard(self, fresh: np.ndarray, hit: detectors.ButtonHit) -> tuple[bool, str]:
        """Fail-closed guard on the confirm-surrender frame: label, dialog rect, then fresh wave and tier."""
        if hit.label.upper() not in ("SURRENDER", "YES"):
            return False, f"unexpected confirm label {hit.label!r}"
        dx, dy, dw, dh = detectors.scale_rect(detectors.REF_CONFIRM_DIALOG, fresh.shape)
        x, y, w, h = hit.rect
        if x < dx or y < dy or x + w > dx + dw or y + h > dy + dh:
            return False, "confirm button is outside the confirmation dialog"
        return self._check_wave_and_tourney_guard(fresh)

    def step(self, frame: np.ndarray, now: float, *, known_wave: int | None = None) -> bool:
        """Execute at most one verified setup-test step; returns True when owning control. A step that raises counts
        as a failure, so a step that keeps raising aborts instead of owning every tick."""
        with self._lock:
            try:
                return self._step_phase(frame, now, known_wave=known_wave)
            except Exception as exc:
                if not self.active:
                    return False
                self._failures += 1
                self._log(
                    f"Setup test step failed ({self._failures}/{_MAX_FAILURES}): {exc}",
                    event="setup_test_step_error",
                    phase=str(self.phase),
                    error=str(exc),
                )
                if self._failures >= _MAX_FAILURES:
                    return self._abort(f"step kept failing: {exc}")
                self._next_step_at = now + self._cooldown_sec
                return True

    def _step_phase(self, frame: np.ndarray, now: float, *, known_wave: int | None = None) -> bool:
        with self._lock:
            if not self.active:
                return False
            if now < self._next_step_at:
                return True

            in_battle = detectors.menu_toggle_visible(frame)

            if self.phase == SetupPhase.ENTER_BATTLE:
                if in_battle:
                    self.phase = SetupPhase.WAIT_BATTLE
                    self.detail = "Battle started; verifying wave"
                    self._next_step_at = now + self._cooldown_sec
                    return True
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, input_display = grabbed
                scr = screens.identify(fresh)
                if scr.name == "battle":
                    self.phase = SetupPhase.WAIT_BATTLE
                    self._next_step_at = now + self._cooldown_sec
                    return True
                if scr.name == "home" and "battle" in scr.targets:
                    target = scr.targets["battle"]
                    if not screens.validate_target("home", target, fresh.shape):
                        return self._abort("battle target failed safety validation")
                    pt = detectors.sample_interior_point(target.rect, inset_px=target.inset_px)
                    res = self._tap(pt, fresh, reason="setup_test:enter_battle", input_display=input_display)
                    if res is not None:
                        self.phase = SetupPhase.WAIT_BATTLE
                        self.detail = "Tapped BATTLE; waiting for wave"
                        self._failures = 0
                        self._next_step_at = now + 2.0
                    return True
                if scr.name == "game_stats" and "home" in scr.targets:
                    if not self._charge_stats_home_tap():
                        return False
                    target = scr.targets["home"]
                    pt = detectors.sample_interior_point(target.rect, inset_px=target.inset_px)
                    self._tap(pt, fresh, reason="setup_test:clear_stats", input_display=input_display)
                    self._next_step_at = now + 1.5
                    return True
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort(f"expected home screen to start battle, saw {scr.name}")
                self._next_step_at = now + self._cooldown_sec
                return True

            if self.phase == SetupPhase.WAIT_BATTLE:
                if not in_battle:
                    self._failures += 1
                    if self._failures >= _MAX_FAILURES:
                        return self._abort("battle HUD did not appear after tapping BATTLE")
                    self._next_step_at = now + self._cooldown_sec
                    return True
                ok, info = self._check_wave_and_tourney_guard(frame, known_wave=known_wave)
                if not ok:
                    return self._abort(info)
                self.phase = SetupPhase.OPEN_MENU
                self.detail = f"Verified {info}; opening side menu"
                self._failures = 0
                self._stats_home_taps = 0  # a verified battle: the GAME STATS after its surrender gets its own budget
                self._next_step_at = now + 0.5
                return True

            if self.phase == SetupPhase.OPEN_MENU:
                if not in_battle:
                    # Already left battle (confirm dialog or stats)
                    self.phase = SetupPhase.CONFIRM_SURRENDER
                    self._next_step_at = now + 0.5
                    return True
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, input_display = grabbed
                ok, info = self._check_wave_and_tourney_guard(fresh, known_wave=known_wave)
                if not ok:
                    return self._abort(info)
                mstate = detectors.side_menu_state(fresh)
                if mstate == "open":
                    self.phase = SetupPhase.TAP_EXIT
                    self.detail = "Side menu open; locating EXIT BATTLE"
                    self._failures = 0
                    self._next_step_at = now + 0.4
                    return True
                if mstate == "closed":
                    # A menu seen closed again in TAP_EXIT comes back here, and a sent tap resets _failures, so every
                    # toggle attempt is counted: a menu that never opens ends the test.
                    if self._toggle_taps >= _MAX_FAILURES:
                        return self._abort(f"side menu did not open after {self._toggle_taps} toggle attempts")
                    self._toggle_taps += 1
                    rect = detectors.scale_rect(detectors.REF_SIDE_MENU_TOGGLE, fresh.shape)
                    pt = detectors.sample_interior_point(rect, inset_px=12)
                    res = self._tap(pt, fresh, reason="setup_test:open_side_menu", input_display=input_display)
                    if res is not None:
                        self.phase = SetupPhase.TAP_EXIT
                        self.detail = "Opening side menu"
                        self._failures = 0
                        self._next_step_at = now + 1.0
                    return True
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("side menu toggle obscured")
                self._next_step_at = now + self._cooldown_sec
                return True

            if self.phase == SetupPhase.TAP_EXIT:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, input_display = grabbed
                if not detectors.menu_toggle_visible(fresh):
                    self.phase = SetupPhase.CONFIRM_SURRENDER
                    self._next_step_at = now + 0.5
                    return True
                ok, info = self._check_wave_and_tourney_guard(fresh, known_wave=known_wave)
                if not ok:
                    return self._abort(info)
                if detectors.side_menu_state(fresh) == "closed":
                    self.phase = SetupPhase.OPEN_MENU
                    self._next_step_at = now + 0.5
                    return True
                hit = detectors.detect_exit_battle_button(fresh)
                if hit is not None:
                    pt = detectors.sample_interior_point(hit.rect, inset_px=10)
                    res = self._tap(pt, fresh, reason=f"setup_test:{hit.label.lower()}", input_display=input_display)
                    if res is not None:
                        self.phase = SetupPhase.CONFIRM_SURRENDER
                        self.detail = f"Tapped {hit.label}; waiting for confirmation"
                        self._failures = 0
                        self._next_step_at = now + 1.2
                    return True
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("EXIT BATTLE / END ROUND button not found")
                self._next_step_at = now + self._cooldown_sec
                return True

            if self.phase == SetupPhase.CONFIRM_SURRENDER:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, input_display = grabbed
                # Check if GAME STATS already appeared
                if detectors.detect_end_stats_home(fresh) is not None:
                    self.phase = SetupPhase.TAP_HOME
                    self.detail = "GAME STATS up; tapping HOME"
                    self._failures = 0
                    self._next_step_at = now + 0.6
                    return True
                hit = detectors.detect_surrender_confirm(fresh)
                if hit is not None:
                    ok, info = self._confirm_guard(fresh, hit)
                    if not ok:
                        # Back out of the dialog through its verified NO / CANCEL so the run is not left paused behind
                        # it; never the confirm button. The point keeps the whole dispatched press (jitter + drift)
                        # inside the label area, or there is no tap.
                        reason = f"confirm-surrender guard refused: {info}"
                        pt = None
                        if hit.decline_rect is not None:
                            pt = detectors.sample_strict_interior_point(
                                hit.decline_rect, margin_px=TAP_JITTER_PX + TAP_DRIFT_PX
                            )
                        if pt is not None:
                            # Verify on fresh frames whatever the dispatch reported: a send whose reply was lost
                            # still reached the device. Never a second decline tap.
                            self._tap(pt, fresh, reason="setup_test:decline", input_display=input_display)
                            self.phase = SetupPhase.VERIFY_DECLINE
                            self.detail = "Guard refused; tried the decline tap, verifying the dialog closed"
                            self._decline_reason = reason
                            self._failures = 0
                            self._next_step_at = now + 1.0
                            return True
                        return self._abort(reason)
                    pt = detectors.sample_interior_point(hit.rect, inset_px=12)
                    res = self._tap(pt, fresh, reason=f"setup_test:confirm_{hit.label.lower()}", input_display=input_display)
                    if res is not None:
                        self.phase = SetupPhase.TAP_HOME
                        self.detail = f"Confirmed {hit.label}; waiting for GAME STATS"
                        self._failures = 0
                        self._log(
                            f"Setup test surrendered ({hit.label})",
                            event="setup_test_surrendered",
                            label=hit.label,
                            max_wave=self.max_wave,
                        )
                        self._next_step_at = now + 1.5
                    return True
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort("Surrender confirmation dialog not found")
                self._next_step_at = now + self._cooldown_sec
                return True

            if self.phase == SetupPhase.VERIFY_DECLINE:
                # One decline tap per refusal: only check on a fresh frame that the battle HUD came back
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, _ = grabbed
                if detectors.menu_toggle_visible(fresh):
                    return self._abort(f"{self._decline_reason}; battle HUD visible after the decline attempt")
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort(
                        f"{self._decline_reason}; could not verify the dialog closed after the decline tap "
                        "(no battle HUD on fresh frames)"
                    )
                self._next_step_at = now + self._cooldown_sec
                return True

            if self.phase == SetupPhase.TAP_HOME:
                grabbed = self._verified_grab_and_fg()
                if grabbed is None:
                    return True
                fresh, input_display = grabbed
                scr = screens.identify(fresh)
                if scr.name == "home":
                    self.active = False
                    self.mode = "idle"
                    self.phase = SetupPhase.DONE
                    self.iterations_completed += 1
                    self.detail = f"Returned to Home (iteration #{self.iterations_completed})"
                    self._log(
                        self.detail,
                        event="setup_test_completed",
                        iterations_completed=self.iterations_completed,
                    )
                    return False
                if scr.name == "game_stats" and "home" in scr.targets:
                    # A sent HOME tap resets _failures, so the taps themselves are counted
                    if not self._charge_stats_home_tap():
                        return False
                    target = scr.targets["home"]
                    pt = detectors.sample_interior_point(target.rect, inset_px=target.inset_px)
                    res = self._tap(pt, fresh, reason="setup_test:stats_home", input_display=input_display)
                    if res is not None:
                        self.detail = "Tapped HOME; verifying Home screen"
                        self._failures = 0
                        self._next_step_at = now + 1.5
                    return True
                # One confirm tap per Setup Test: a dialog still showing after it only counts toward the abort.
                self._failures += 1
                if self._failures >= _MAX_FAILURES:
                    return self._abort(f"did not return to Home after surrender (saw {scr.name})")
                self._next_step_at = now + self._cooldown_sec
                return True

            return False
