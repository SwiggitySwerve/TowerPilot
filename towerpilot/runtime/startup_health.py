"""Startup health: after the tray starts, check each link a run needs until all are ready.

Logs each link once with its time since startup, then one summary line, and says once which link is still missing after
STUCK_AFTER_SEC. Read-only: an ADB screencap and the window list, never a tap.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from towerpilot import adb

STUCK_AFTER_SEC = 300.0
POLL_SEC = 5.0

# Checked in this order; the first one not ready is what startup is waiting for
LINKS = (
    ("adb", "ADB"),
    ("game", "game in front"),
    ("harvesting", "Harvesting"),
    ("screen", "screen read"),
)
_HARVEST_LINKS = ("harvesting", "screen")  # only expected while Harvesting is saved ON


def check_adb(frames: Any) -> tuple[bool, str | None, int | None]:
    """A fresh ADB screencap, as every tap takes it (this also restarts a missing ADB server)."""
    try:
        _frame, display = frames.grab_adb_with_display()
    except Exception as exc:  # noqa: BLE001 - any failure means not ready yet
        return False, str(exc)[:160] or type(exc).__name__, None
    return True, None, display


def check_game(serial: str, display: int | None) -> tuple[bool, str | None]:
    """The tap gate's own foreground check: The Tower unobstructed in front."""
    try:
        wins = adb.visible_windows(serial, timeout=4.0, display_id=display)
        blocker = adb.foreground_blocker(wins)
    except Exception as exc:  # noqa: BLE001
        return False, f"window list unreadable ({type(exc).__name__})"
    return blocker is None, blocker


class StartupHealth:
    def __init__(
        self,
        collector: Any,
        frames: Any,
        *,
        harvest_wanted: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
        adb_check: Callable[[Any], tuple[bool, str | None, int | None]] = check_adb,
        game_check: Callable[[str, int | None], tuple[bool, str | None]] = check_game,
    ) -> None:
        self._collector = collector
        self._frames = frames
        self._harvest_wanted = harvest_wanted
        self._clock = clock
        self._adb_check = adb_check
        self._game_check = game_check
        self._lock = threading.Lock()
        self._started = clock()
        self._ready: dict[str, float] = {}  # link -> seconds after startup
        self._detail: dict[str, str] = {}
        self._display: int | None = None
        self._done_sec: float | None = None
        self._stuck_reported = False
        self.notify: Callable[[str], None] | None = None

    def _wanted(self) -> tuple[str, ...]:
        harvest = bool(self._harvest_wanted())
        return tuple(key for key, _ in LINKS if harvest or key not in _HARVEST_LINKS)

    def _check(self, key: str) -> tuple[bool, str | None]:
        if key == "adb":
            ok, detail, display = self._adb_check(self._frames)
            if ok:
                self._display = display
            return ok, detail
        if key == "game":
            if "adb" not in self._ready:
                return False, "waiting for ADB"
            return self._game_check(self._frames.serial, self._display)
        if key == "harvesting":
            return bool(self._collector.running), None if self._collector.running else "Harvesting is not running"
        beat = self._collector.heartbeat()  # lock-free: a blocked tick never stalls this check
        screen = beat.get("screen")
        ok = bool(self._collector.running) and screen not in (None, "unknown")
        return ok, None if ok else "no screen identified yet"

    def poll(self) -> bool:
        """Check every link not ready yet; True once all wanted links are ready."""
        if self._done_sec is not None:
            return True
        for key in self._wanted():
            if key in self._ready:
                continue
            ok, detail = self._check(key)
            after = round(self._clock() - self._started, 1)
            with self._lock:
                if ok:
                    self._ready[key] = after
                    self._detail.pop(key, None)
                else:
                    self._detail[key] = detail or "not ready"
            if ok:
                self._collector.log(
                    f"Startup: {dict(LINKS)[key]} ready after {after:g}s", event="startup_link_ready", link=key, after_sec=after,
                )
        wanted = self._wanted()
        elapsed = self._clock() - self._started
        if all(key in self._ready for key in wanted):
            with self._lock:
                self._done_sec = round(elapsed, 1)
            parts = ", ".join(f"{label} {self._ready[key]:g}s" for key, label in LINKS if key in wanted)
            off = "" if "harvesting" in wanted else " (Harvesting off)"
            self._collector.log(
                f"Startup ready in {self._done_sec:g}s: {parts}{off}", event="startup_ready",
                total_sec=self._done_sec, links={key: self._ready[key] for key in wanted},
            )
            return True
        if elapsed >= STUCK_AFTER_SEC and not self._stuck_reported:
            self._stuck_reported = True
            key = next(k for k in wanted if k not in self._ready)
            label, detail = dict(LINKS)[key], self._detail.get(key, "not ready")
            message = f"Startup stuck: {label} not ready after {int(elapsed // 60)} min ({detail})"
            self._collector.log(message, event="startup_stuck", severity="WARN", link=key, detail=detail)
            if self.notify is not None:
                try:
                    self.notify(message)
                except Exception:  # noqa: BLE001 - the notice is best effort
                    pass
        return False

    def run(self, stop: threading.Event) -> None:
        while not stop.is_set():
            try:
                if self.poll():
                    return
            except Exception as exc:  # noqa: BLE001 - never let the watch die silently
                self._collector.log(f"Startup check error: {exc}", event="startup_check_error", error=str(exc))
            stop.wait(POLL_SEC)

    def start(self, stop: threading.Event) -> threading.Thread:
        thread = threading.Thread(target=self.run, args=(stop,), name="towerpilot-startup-health", daemon=True)
        thread.start()
        return thread

    def snapshot(self) -> dict[str, Any]:
        wanted = self._wanted()
        with self._lock:
            elapsed = round(self._clock() - self._started, 1)
            waiting = next((k for k in wanted if k not in self._ready), None)
            return {
                "done": self._done_sec is not None,
                "total_sec": self._done_sec,
                "elapsed_sec": elapsed,
                "waiting_for": dict(LINKS)[waiting] if waiting else None,
                "detail": self._detail.get(waiting) if waiting else None,
                "stuck": waiting is not None and elapsed >= STUCK_AFTER_SEC,
                "links": [
                    {
                        "key": key,
                        "label": label,
                        "state": "ready" if key in self._ready else ("waiting" if key in wanted else "off"),
                        "after_sec": self._ready.get(key),
                    }
                    for key, label in LINKS
                ],
            }
