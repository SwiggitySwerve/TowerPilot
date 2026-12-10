"""Collector-level tap gates: verified frame, foreground and safety checks and the three Tapper dispatchers.

Moved verbatim from towerpilot/collector.py; every method keeps `self` and its attribute names.
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from towerpilot import adb, detectors
from towerpilot.capture import CaptureError
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX, TapRefused

# Built-in humanization & geometry defaults (kept out of config bloat)
_TAP_JITTER_PX = TAP_JITTER_PX

_TAP_PRESS_MS = (65, 130)

# Verified grabs or foreground checks failing this many times in a row, over at least this long, mean no tap can reach
# the game (the MuMu preview may still show a live battle): reported once, until one succeeds again
_TAP_PATH_FAILS = 5
_TAP_PATH_SEC = 120.0


class TapGatesMixin:
    """Collector-level tap gates: verified frame, foreground and safety checks and the three Tapper dispatchers."""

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

    def _grab_verified_frame(self) -> tuple[np.ndarray, int | None]:
        """Capture a fresh ADB frame atomically paired with its logical input display."""
        try:
            grab_paired = getattr(self._frames, "grab_adb_with_display", None)
            if callable(grab_paired):
                result = grab_paired()
            else:
                result = self._frames.grab_adb(), self._frames.input_display
        except Exception as exc:
            self._note_tap_path(f"ADB capture failing: {exc}")
            raise
        return result

    def _reset_tap_path(self) -> None:
        self._tap_path_failing_since: float | None = None
        self._tap_path_failures = 0
        self._tap_path_notified = False

    def _note_tap_path(self, failure: str | None) -> None:
        """Count consecutive failures of the verified tap path (ADB capture, the foreground check). Every tap needs
        both, so a run of them means harvesting and every routine are blind: report it once (`tap_path_failing`)
        and again when it recovers. `failure` None is a success."""
        if failure is None:
            if self._tap_path_notified:
                self.log("Tap path recovered", event="tap_path_recovered", failures=self._tap_path_failures)
            self._reset_tap_path()
            return
        now = time.monotonic()
        if self._tap_path_failing_since is None:
            self._tap_path_failing_since = now
        self._tap_path_failures += 1
        if (
            self._tap_path_notified
            or self._tap_path_failures < _TAP_PATH_FAILS
            or now - self._tap_path_failing_since < _TAP_PATH_SEC
        ):
            return
        self._tap_path_notified = True
        held = int(now - self._tap_path_failing_since)
        self.log(
            f"No tap can reach the game: {failure} ({self._tap_path_failures} times in {held}s)",
            event="tap_path_failing",
            failure=failure,
            failures=self._tap_path_failures,
            seconds=held,
        )
        self._notify(f"Tower Pilot cannot tap the game: {failure} (for {held // 60} min)")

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
            self._note_tap_path(f"window list unreadable ({type(exc).__name__})")
            return False, self.foreground_blocker
        self.foreground_blocker = blocker
        if blocker is not None:
            self._note_tap_path(f"game not in front ({blocker})")
            return False, blocker
        self._note_tap_path(None)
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

        # Read even when the HUD is hidden (an app over the game hides it too), so the tap path watch counts it while
        # the MuMu preview still shows the battle; the HUD refusal takes precedence
        fg_ok, fg_why = self._check_foreground(input_display) if check_foreground else (True, "ok")
        if self.menu_state == "obscured":
            self.battle_live = False
            return False, "hud_obscured"
        if not fg_ok:
            self.battle_live = False
            return False, fg_why

        self.battle_live = True
        return True, "ok"

    def _user_refuses(self, reason: str) -> bool:
        """The person touched the game (runtime/user_hold.py): no input, also from a tick that began before it."""
        if not self._user_touch_blocks_tap():
            return False
        self.log(f"Skipped {reason}: you are using the game", event="tap_skipped", reason=reason, why="user_active")
        return True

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
        if self._stop_event.is_set() or self._user_refuses(reason):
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
        if self._stop_event.is_set() or self._user_refuses(reason):  # a touch while the input display was read
            return None
        try:
            res = self._tapper.tap(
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
            self._log_unconfirmed_send(exc, reason, "battle", pt)
            return None
        self._log_tap_sent(res, reason, "battle")
        return res

    def _dispatch_menu_tap(
        self,
        pt: tuple[int, int],
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None = None,
        jitter_px: int | None = None,
        drift_px: int | None = None,
        raise_if_sent: bool = False,
    ) -> dict[str, Any] | None:
        """Dispatch a MenuNavigator-validated off-battle tap through Tapper. None means the tap was refused;
        with `raise_if_sent`, re-raise a refusal that may have reached the game, including an unconfirmed send
        or a transport error.

        `jitter_px` caps this tap's jitter (a small verified target) and `drift_px` the press's move between down
        and up; neither ever raises the default.
        """
        if self._stop_event.is_set() or self._user_refuses(reason):
            return None
        tap_cfg = self._tap_cfg()
        if jitter_px is not None:
            tap_cfg["safety"]["jitter_px"] = max(0, min(int(tap_cfg["safety"]["jitter_px"]), int(jitter_px)))
        if drift_px is not None:
            tap_cfg["safety"]["drift_px"] = max(0, min(TAP_DRIFT_PX, int(drift_px)))
        try:
            res = self._tapper.tap(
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
            self._log_unconfirmed_send(exc, reason, "menu", pt)
            if raise_if_sent and (exc.sent or exc.__cause__ is not None):
                raise
            return None
        self._log_tap_sent(res, reason, "menu")
        return res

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
        if self._stop_event.is_set() or self._user_refuses(reason):
            return None
        try:
            res = self._tapper.swipe(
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
            self._log_unconfirmed_send(exc, reason, "menu", start, end=end)
            return None
        self._log_tap_sent(res, reason, "menu", kind="swipe")
        return res

    def _log_unconfirmed_send(
        self, exc: TapRefused, reason: str, gate: str, pt: tuple[int, int], *, end: tuple[int, int] | None = None
    ) -> None:
        """A refusal after the input command reached the device (`exc.sent`): the input may have landed. Log it as
        sent, unconfirmed, at the requested point (the jittered one never came back)."""
        if exc.sent:
            self._log_send(reason, gate, pt, end, unconfirmed=str(exc))

    def _log_tap_sent(self, res: dict[str, Any] | None, reason: str, gate: str, *, kind: str = "tap") -> None:
        """One line per tap or swipe that reached ADB: who sent it (the reason's prefix), where it actually landed
        (after jitter), which gate. A refused, undispatched or dry-run result logs nothing."""
        if res is None or not res.get("dispatched", True) or res.get("dry_run"):
            return
        if kind == "swipe":
            self._log_send(reason, gate, (res.get("x1"), res.get("y1")), (res.get("x2"), res.get("y2")))
        else:
            press = {k: res[k] for k in ("duration_ms", "drift") if k in res}
            self._log_send(reason, gate, (res.get("x"), res.get("y")), press=press)

    def _log_send(
        self, reason: str, gate: str, start: tuple, end: tuple | None = None, *, unconfirmed: str = "",
        press: dict[str, Any] | None = None,
    ) -> None:
        """The one `tap_sent` line: `[tap|swipe][reason] (x,y)[->(x,y)] -> sent`, plus the error when unconfirmed.
        A tap's fields carry its press (`duration_ms`, `drift`) when the Tapper reported it."""
        kind = "swipe" if end is not None else "tap"
        where = f"({start[0]},{start[1]})" + (f"->({end[0]},{end[1]})" if end is not None else "")
        fields: dict[str, Any] = {"start": list(start), "end": list(end)} if end is not None else {"x": start[0], "y": start[1]}
        fields.update(press or {})
        if unconfirmed:
            fields["delivery"] = "unconfirmed"
        note = f" (unconfirmed: {unconfirmed})" if unconfirmed else ""
        self.log(f"[{kind}][{reason}] {where} -> sent{note}", event="tap_sent", kind=kind, gate=gate, reason=reason, **fields)
