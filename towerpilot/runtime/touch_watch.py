"""The person's own touches on the game: a background reader of the emulator's touchscreen input device.

MuMu delivers the person's mouse clicks and drags to Android through a virtual touchscreen (an evdev device with
multi-touch axes). Tower Pilot's own taps are injected with `input swipe` (InputManager) and never reach that device
(clock-mapped capture, 2026-12-08: 4 Tower Pilot taps, 0 touchscreen events). So any event on it is the person.

`getevent` runs over the ADB socket (CLAUDE.md rule 1). This module never taps; the collector reads `last_touch_at`.
"""
from __future__ import annotations

import re
import threading
import time
from typing import Callable, Iterator

from towerpilot import adb

_RETRY_SEC = (2.0, 60.0)  # reconnect backoff: first wait, cap
_ADD_DEVICE_RE = re.compile(r"^add device \d+:\s*(\S+)")


def touch_devices(getevent_pl: str) -> frozenset[str]:
    """Device paths in `getevent -pl` output that report multi-touch positions (a touchscreen)."""
    found: set[str] = set()
    current: str | None = None
    for line in getevent_pl.splitlines():
        m = _ADD_DEVICE_RE.match(line.strip())
        if m:
            current = m.group(1)
        elif current is not None and "ABS_MT_POSITION_X" in line:
            found.add(current)
    return frozenset(found)


def touch_event_device(line: str, devices: frozenset[str]) -> bool:
    """A `getevent -l` line (all devices: "/dev/input/eventN: EV_ABS ABS_MT_POSITION_X 000003e8") from a touchscreen."""
    dev, sep, rest = line.partition(":")
    return bool(sep) and dev.strip() in devices and bool(rest.split())


class TouchWatch:
    """Keeps `last_touch_at` (time.monotonic) at the latest touchscreen event: a press, a drag or a release."""

    def __init__(
        self,
        serial_fn: Callable[[], str],
        log: Callable[..., None],
        *,
        shell: Callable[..., bytes] = adb.shell,
        stream: Callable[..., Iterator[str]] = adb.stream_lines,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._serial_fn = serial_fn
        self._log = log
        self._shell = shell
        self._stream = stream
        self._clock = clock
        self.last_touch_at: float | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._error_logged: str | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(self._stop,), name="touch-watch", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()  # the reader checks it at least every second and closes its socket

    def _run(self, stop: threading.Event) -> None:
        wait = _RETRY_SEC[0]
        while not stop.is_set():
            try:
                serial = self._serial_fn()
                devices = touch_devices(self._shell(serial, "getevent -pl", timeout=10.0).decode("utf-8", "replace"))
                if not devices:
                    self._note_error("no touchscreen input device found")
                else:
                    if self._error_logged is not None or wait == _RETRY_SEC[0]:
                        self._log(
                            f"Watching your touches on the game ({', '.join(sorted(devices))})",
                            event="touch_watch_ready", devices=sorted(devices),
                        )
                    self._error_logged = None
                    wait = _RETRY_SEC[0]
                    for line in self._stream(serial, "getevent -l", stop):
                        if touch_event_device(line, devices):
                            self.last_touch_at = self._clock()
                    if stop.is_set():
                        return
                    self._note_error("touch stream ended")
            except Exception as exc:  # the emulator restarting, ADB down: retry with backoff, never crash the app
                self._note_error(f"{type(exc).__name__}: {exc}")
            stop.wait(wait)
            wait = min(wait * 2, _RETRY_SEC[1])

    def _note_error(self, why: str) -> None:
        if why != self._error_logged:
            self._error_logged = why
            self._log(f"Touch watch unavailable ({why}); retrying", event="touch_watch_error", error=why)
