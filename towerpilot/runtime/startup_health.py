"""Startup health: after the tray starts, check each link a run needs until all are ready in the same check.

Logs each link the first time it is ready, with its time since startup, then one summary line, and says once which
link is still missing after STUCK_AFTER_SEC. Read-only: the ADB device state and the window list, never a tap and never
an ADB recovery (the collector's own capture path owns that).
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
    ("harvesting", "Harvesting"),  # only expected while Harvesting is saved ON
)


def check_adb(frames: Any) -> tuple[bool, str | None, int | None]:
    """The emulator answers over ADB, and the game display read fresh now is the one the tap gate uses.

    The gate's display comes from the capture (`frames.input_display`, which also validates the pair); a fresh read
    that disagrees means taps would go to a stale display, so startup keeps waiting. Neither recover() nor its offline
    timer is touched."""
    state = adb.get_state(frames.serial, track=False)
    if state != "device":
        return False, state, None
    try:
        gate = frames.input_display
        _physical, fresh = adb.resolve_game_display(frames.serial)
    except Exception as exc:  # noqa: BLE001 - any failure means not ready yet
        return False, f"display lookup failed ({exc})"[:160], None
    if fresh != gate:
        return False, f"game display moved (taps use {gate}, now {fresh})", None
    return True, None, gate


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
        harvest_on: bool,
        clock: Callable[[], float] = time.monotonic,
        adb_check: Callable[[Any], tuple[bool, str | None, int | None]] = check_adb,
        game_check: Callable[[str, int | None], tuple[bool, str | None]] = check_game,
    ) -> None:
        self._collector = collector
        self._frames = frames
        self._wanted = tuple(key for key, _ in LINKS if harvest_on or key != "harvesting")
        self._clock = clock
        self._adb_check = adb_check
        self._game_check = game_check
        self._lock = threading.Lock()
        self._started = clock()
        self._first_ok: dict[str, float] = {}  # link -> seconds after startup, for the log
        self._waiting: str | None = self._wanted[0]
        self._detail: str | None = None
        self._done = False
        self._stuck_reported = False
        self.notify: Callable[[str], None] | None = None

    def _harvesting(self) -> tuple[bool, str | None]:
        # One lock-free snapshot: running, the live loop and its last finished tick read together (a loop start clears
        # the tick record before its thread exists, so an earlier loop's tick never pairs with a live new loop)
        beat = self._collector.heartbeat()
        if not (beat.get("running") and beat.get("thread_alive")):
            return False, "Harvesting is not running"
        if beat.get("stuck"):
            return False, str(beat["stuck"])
        if beat.get("last_tick_sec_ago") is None:
            return False, "no collector tick yet"
        return True, None

    def poll(self) -> bool:
        """Check every link afresh; True once all are ready in this one check (then never again)."""
        if self._done:
            return True
        results: dict[str, tuple[bool, str | None]] = {}
        display: int | None = None
        for key in self._wanted:
            if key == "adb":
                ok, detail, display = self._adb_check(self._frames)
            elif key == "game":
                ok, detail = self._game_check(self._frames.serial, display) if results["adb"][0] else (False, "waiting for ADB")
            else:
                ok, detail = self._harvesting()
            results[key] = (ok, detail)
            if ok and key not in self._first_ok:
                after = round(self._clock() - self._started, 1)
                self._first_ok[key] = after
                self._collector.log(
                    f"Startup: {dict(LINKS)[key]} ready after {after:g}s", event="startup_link_ready", link=key, after_sec=after,
                )
        elapsed = self._clock() - self._started
        waiting = next((key for key in self._wanted if not results[key][0]), None)
        with self._lock:
            self._waiting = waiting
            self._detail = (results[waiting][1] or "not ready") if waiting else None
            self._done = waiting is None
        if waiting is None:
            parts = ", ".join(f"{label} {self._first_ok[key]:g}s" for key, label in LINKS if key in self._wanted)
            off = "" if "harvesting" in self._wanted else " (Harvesting off)"
            self._collector.log(
                f"Startup ready in {round(elapsed, 1):g}s: {parts}{off}", event="startup_ready",
                total_sec=round(elapsed, 1), links=dict(self._first_ok),
            )
            return True
        if elapsed >= STUCK_AFTER_SEC and not self._stuck_reported:
            self._stuck_reported = True
            message = f"Startup stuck: {dict(LINKS)[waiting]} not ready after {int(elapsed // 60)} min ({self._detail})"
            self._collector.log(message, event="startup_stuck", severity="WARN", link=waiting, detail=self._detail)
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
        """Only what the dashboard banner reads; link timings are in the startup log lines."""
        with self._lock:
            elapsed = round(self._clock() - self._started, 1)
            waiting = None if self._done else self._waiting
            return {
                "done": self._done,
                "elapsed_sec": elapsed,
                "waiting_for": dict(LINKS)[waiting] if waiting else None,
                "detail": self._detail if waiting else None,
                "stuck": waiting is not None and elapsed >= STUCK_AFTER_SEC,
            }
