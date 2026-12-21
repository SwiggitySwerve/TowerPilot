"""Update the game from the Play Store when its UPDATE AVAILABLE dialog shows over Home, then bring the game back.

The owner, 2026-12-21: a waiting update can block a tournament entry, so update at every update popup, never during a
run. Nav starts this only after re-reading that dialog over Home on a fresh frame. It then owns the screen until the
game is back in front:

1. finding: open the game's own Play Store page (an intent, never the dialog's PLAY STORE button) and tap its Update
   button once. The button is read from Android's own view tree, not by OCR: the store in front, the page naming the
   game, and exactly one button labelled "Update" and nothing else.
2. installing: wait until Android reports another version of the game.
3. launching: start the game through its launcher entry until it is in front.

Every phase has a deadline. A failed update still brings the game back; nav then closes the dialog by its X, and no
update is tried again for RETRY_SEC. An install still downloading then may land later and close the game, in a run too:
until LATE_SEC the installed version is checked now and then, and the game reopened when it changes. The person's touch
ends an update at once and holds a late reopening until they are done; Harvesting OFF ends both. Only a game on the default display is updated.
"""
from __future__ import annotations

import re
import time
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

from towerpilot import adb, detectors, screens
from towerpilot.capture import CaptureError
from towerpilot.input import TapRefused

STORE_PKG = "com.android.vending"
RETRY_SEC = 6 * 3600.0
_STEP_SEC = 5.0
_PHASE_SEC = {"finding": 60.0, "installing": 360.0, "launching": 90.0}  # together well inside the stuck watch's 10 min
LATE_SEC = 2 * 3600.0
_LATE_CHECK_SEC = 60.0
_OPEN_STORE_CMD = f"am start -a android.intent.action.VIEW -d 'market://details?id={adb.GAME_PKG}' {STORE_PKG}"
_LAUNCH_CMD = f"monkey -p {adb.GAME_PKG} -c android.intent.category.LAUNCHER 1"
_TITLE_RE = re.compile(r"The Tower\b.*")
_BOUNDS_RE = re.compile(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]")


def installed_version(serial: str) -> int | None:
    """The installed game's versionCode, or None when Android does not report one (mid-install)."""
    out = adb.exec_out(serial, f"dumpsys package {adb.GAME_PKG}", timeout=8.0).decode("utf-8", errors="replace")
    m = re.search(r"\bversionCode=(\d+)", out)
    return int(m.group(1)) if m else None


def _labels(node: ET.Element) -> set[str]:
    return {s for n in node.iter("node") for s in (n.get("text", "").strip(), n.get("content-desc", "").strip()) if s}


def update_button(dump: str, frame_shape: tuple[int, ...]) -> screens.Target | None:
    """The game page's Update button in a `uiautomator dump`, or None: only the Play Store on the screen, the page
    naming the game, and exactly one enabled button whose every label is "Update"."""
    start, end = dump.find("<hierarchy"), dump.rfind("</hierarchy>")
    if start < 0 or end < 0:
        return None
    try:
        root = ET.fromstring(dump[start : end + len("</hierarchy>")])
    except ET.ParseError:
        return None
    nodes = list(root.iter("node"))
    if not nodes or any(n.get("package") != STORE_PKG for n in nodes):
        return None
    if not any(_TITLE_RE.fullmatch(label) for label in _labels(root)):
        return None
    rects = set()
    for node in nodes:
        m = _BOUNDS_RE.fullmatch(node.get("bounds", ""))
        if m and node.get("clickable") == "true" and node.get("enabled") == "true" and _labels(node) == {"Update"}:
            x0, y0, x1, y1 = map(int, m.groups())
            rects.add((x0, y0, x1 - x0, y1 - y0))
    if len(rects) != 1:
        return None
    rect = rects.pop()
    x, y, w, h = rect
    if w < 96 or h < 64 or x + w > frame_shape[1] or y + h > frame_shape[0]:
        return None
    return screens.Target("update", rect, "Update", ())


class AppUpdater:
    """Screen owner for one update; see the module docstring."""

    name = "updater"

    def __init__(
        self, *, serial: Callable[[], str], grab_frame: Callable[[], tuple[Any, int | None]],
        tap: Callable[..., dict[str, Any] | None], log: Callable[..., Any], notify: Callable[[str, str], None],
        halted: Callable[[], bool],
    ) -> None:
        self._serial, self._grab_frame, self._tap, self._log, self._notify = serial, grab_frame, tap, log, notify
        self._halted = halted  # Harvesting OFF or the person's touch: no further input
        self._late_until = float("-inf")  # an install given up on may still land until then
        self.phase: str | None = None
        self._phase_since = self._next_step_at = 0.0
        self._retry_at = float("-inf")
        self._from_version: int | None = None
        self._failure: str | None = None

    def owns_screen(self) -> bool:
        return self.phase is not None

    @property
    def status(self) -> str:
        return f"updating the game ({self.phase})"

    def start(self, confirm: Callable[[], bool]) -> bool:
        """Open the game's Play Store page, once `confirm` has re-read the dialog on a fresh frame. False when an update
        was tried lately, the dialog is gone or the store could not be opened."""
        now = time.monotonic()
        if self.phase is not None or now < self._retry_at or not confirm():
            return False
        self._retry_at = now + RETRY_SEC
        try:
            self._from_version = installed_version(self._serial())
            if self._from_version is None or self._grab_frame()[1] is not None or self._halted():
                return False
            try:
                adb.exec_out(self._serial(), _OPEN_STORE_CMD, timeout=10.0)
            except adb.AdbCommandUnconfirmed:
                pass  # the store may have opened: carry on, so the game is brought back either way
        except (OSError, CaptureError, adb.AdbError) as exc:
            self._log(f"Game update not started: {exc}", event="app_update_failed", error=str(exc))
            return False
        self._failure, self._late_until = None, float("-inf")
        self._enter("finding")
        self._log("Game update available: opening its Play Store page", event="app_update_started",
                  version=self._from_version)
        return True

    def cancel(self, why: str) -> None:
        if self.phase is not None:
            self._log(f"Game update stopped ({why}) while {self.phase}", event="app_update_cancelled", phase=self.phase)
            self.phase = None
        self._late_until = float("-inf")

    def step(self) -> None:
        """One bounded look at the current phase, or for an install that landed late; nothing between looks."""
        now = time.monotonic()
        if now < self._next_step_at or (self.phase is None and now >= self._late_until):
            return
        if self.phase is None:
            self._next_step_at = now + _LATE_CHECK_SEC
            try:
                self._step_installing()
            except (OSError, adb.AdbError):
                pass
            return
        try:
            getattr(self, f"_step_{self.phase}")()
        except (OSError, ValueError, CaptureError, adb.AdbError):
            pass  # the device or the store is busy: the next look, or the phase's deadline, settles it
        if self.phase is not None and time.monotonic() - self._phase_since >= _PHASE_SEC[self.phase]:
            self._phase_timed_out()
        self._next_step_at = time.monotonic() + _STEP_SEC

    def _enter(self, phase: str) -> None:
        self.phase, self._phase_since, self._next_step_at = phase, time.monotonic(), 0.0

    def _phase_timed_out(self) -> None:
        if self.phase == "launching":
            self.phase = None
            self._log("The game did not come back to the front", event="app_update_failed", error="game not in front")
            self._notify("Tower Pilot updated or tried to update the game but could not reopen it. Please open it.",
                         "Tower Pilot")
            return
        if self.phase == "finding":
            self._failure = "no Update button found"
        else:
            self._failure, self._late_until = "the install did not finish", time.monotonic() + LATE_SEC
        self._enter("launching")

    def _step_finding(self) -> None:
        serial = self._serial()
        frame, input_display = self._grab_frame()
        dump = adb.exec_out(serial, "uiautomator dump /dev/tty", timeout=15.0).decode("utf-8", errors="replace")
        button = update_button(dump, frame.shape)
        if button is None or input_display is not None:
            return
        if adb.foreground_blocker(adb.visible_windows(serial, timeout=5.0), game_pkg=STORE_PKG) is not None:
            return
        pt = detectors.sample_interior_point(button.rect, inset_px=button.inset_px)
        try:
            sent = self._tap(pt, frame, reason="app_update:update", input_display=input_display) is not None
        except TapRefused:
            sent = True  # it may have landed: wait for the install, never a second tap
        if sent:
            self._enter("installing")

    def _step_installing(self) -> None:
        version = installed_version(self._serial())
        if version is not None and version != self._from_version:
            self._log(f"Game updated ({self._from_version} -> {version})", event="app_updated",
                      from_version=self._from_version, version=version)
            self._failure, self._late_until = None, float("-inf")
            self._enter("launching")

    def _step_launching(self) -> None:
        serial = self._serial()
        if adb.foreground_blocker(adb.visible_windows(serial, timeout=5.0)) is not None:
            if not self._halted():
                adb.exec_out(serial, _LAUNCH_CMD, timeout=10.0)
            return
        self.phase = None
        if self._failure is not None:
            self._log(f"Game update failed: {self._failure}; back in the game", event="app_update_failed",
                      error=self._failure)
            self._notify(f"The game has an update Tower Pilot could not install ({self._failure}).", "Tower Pilot")
