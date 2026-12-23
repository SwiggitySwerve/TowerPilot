"""Emulator frame capture: an emulator's own fast preview where it has one, and the reliable ADB socket screencap."""
from __future__ import annotations

import struct
import threading
import time
from typing import Any

import cv2
import numpy as np

from towerpilot import adb, emulators
from towerpilot.emulators import CaptureError, PreviewStream


def decode_raw_screencap(raw: bytes) -> np.ndarray:
    """Decode raw Android RGBA screencap bytes into a BGR ndarray."""
    for _ in range(4):
        if len(raw) >= 12:
            width, height, pixel_format = struct.unpack_from("<III", raw)
            header = len(raw) - width * height * 4
            if 0 < width <= 10000 and 0 < height <= 10000 and header in (12, 16):
                if pixel_format not in (1, 2):
                    raise CaptureError(f"Unsupported screencap pixel format: {pixel_format}")
                rgba = np.frombuffer(raw, np.uint8, offset=header).reshape(height, width, 4)
                return cv2.cvtColor(rgba, cv2.COLOR_RGBA2BGR)
        if not raw.startswith(b"[Warning]"):
            break
        nl = raw.find(b"\n", 0, 512)
        if nl < 0:
            break
        raw = raw[nl + 1 :]
    raise CaptureError(f"Invalid raw screencap payload ({len(raw)} bytes)")


def _check_display_pair(physical: str | None, logical: int | None) -> None:
    if physical is not None and logical is None:
        raise CaptureError(f"Secondary display {physical} has no matching logical input display")


class FrameSource:
    """Unified emulator frame source for both the live web stream and the collector.

    - Preview stream uses the emulator's native capture (`Emulator.open_preview`, up to 30 FPS) when it has one,
      falling back cleanly to ADB raw screencap (capped at 4 FPS).
    - Verified safety captures (`grab_adb`) ALWAYS use the ADB socket screencap
      on the resolved game display so a minimized or covered app is never
      mistaken for a foreground game.
    """

    def __init__(self, cfg: dict[str, Any]) -> None:
        self._lock = threading.RLock()
        self._cfg = cfg
        self._preview: PreviewStream | None = None
        self._preview_failed_until = 0.0
        self._display_serial: str | None = None
        self._physical_display: str | None = None
        self._input_display: int | None = None
        self.active_backend: str = "none"
        self.last_error: str | None = None
        self.last_frame: np.ndarray | None = None
        self.last_frame_at: float = 0.0
        self._adb_taken = threading.local()  # per thread: the stream may grab over ADB beside the collector
        self.last_frame_size: tuple[int, int] | None = None

    def reconfigure(self, cfg: dict[str, Any]) -> None:
        with self._lock:
            old_serial = self._cfg["adb"]["serial"]
            old_stream = self._cfg["stream"]
            self._cfg = cfg
            if (
                cfg["adb"]["serial"] != old_serial
                or cfg["stream"]["backend"] != old_stream["backend"]
                or cfg["stream"]["mumu_install_dir"] != old_stream["mumu_install_dir"]
                or cfg["stream"]["mumu_index"] != old_stream["mumu_index"]
            ):
                self._close_preview_locked()
                self._preview_failed_until = 0.0
                self._display_serial = None
                self._physical_display = None
                self._input_display = None

    def _close_preview_locked(self) -> None:
        if self._preview is not None:
            self._preview.close()
            self._preview = None

    def close(self) -> None:
        with self._lock:
            self._close_preview_locked()

    @property
    def serial(self) -> str:
        return self._cfg["adb"]["serial"]

    @property
    def input_display(self) -> int | None:
        with self._lock:
            _, logical = self._resolve_display_pair_locked()
            return logical

    def _resolve_display_pair_locked(self, force: bool = False) -> tuple[str | None, int | None]:
        """Resolve and validate the (physical, logical) display pair, failing closed on error."""
        serial = self._cfg["adb"]["serial"]
        if not serial:
            raise CaptureError("No ADB serial configured")
        if force or self._display_serial != serial or (
            self._physical_display is not None and self._input_display is None
        ):
            try:
                physical, logical = adb.resolve_game_display(serial)
            except (OSError, adb.AdbError) as exc:
                self._physical_display, self._input_display = None, None
                self._display_serial = None
                raise CaptureError(f"Display lookup failed: {exc}") from exc
            try:
                _check_display_pair(physical, logical)
            except CaptureError:
                self._physical_display, self._input_display = physical, None
                self._display_serial = None
                raise
            self._physical_display, self._input_display = physical, logical
            self._display_serial = serial
        return self._physical_display, self._input_display

    def _adb_target_locked(self) -> tuple[str, str, str]:
        """The ADB link to recover: (serial, adb exe, emulator folder), read together."""
        return self._cfg["adb"]["serial"], self._cfg["adb"].get("exe", ""), self._cfg["stream"].get("mumu_install_dir", "")

    def recover_adb(self, target: tuple[str, str, str] | None = None, *, wait: bool = True) -> str:
        """Bring a dropped ADB link back (`adb.recover`, serialized there); the state after. `target` is a caller's
        `_adb_target_locked()` snapshot, so a capture's retries stay on the serial it started with."""
        if target is None:
            with self._lock:
                target = self._adb_target_locked()
        serial, adb_exe, install_dir = target
        return adb.recover(serial, adb_exe=adb_exe, install_dir=install_dir, wait=wait)

    def probe_display(self) -> int | None:
        """Read-only: the game's input display read fresh now, validated like a tap's, and the same one taps will use.

        Raises CaptureError when the pair is unpaired or differs from the cached pair. Never writes the cache, so a
        probe before the secondary display appears cannot leave taps on the default display."""
        serial = self._cfg["adb"]["serial"]
        if not serial:
            raise CaptureError("No ADB serial configured")
        try:
            physical, logical = adb.resolve_game_display(serial)
        except (OSError, adb.AdbError) as exc:
            raise CaptureError(f"Display lookup failed: {exc}") from exc
        _check_display_pair(physical, logical)
        with self._lock:
            cached = (self._physical_display, self._input_display) if self._display_serial == serial else None
        if cached is not None and cached != (physical, logical):
            raise CaptureError(
                f"game display moved (taps use {cached[0]}/{cached[1]}, now {physical}/{logical})"
            )
        return logical

    @property
    def adb_frame_taken_at(self) -> float | None:
        """When this thread's last ADB frame was taken (monotonic): the picture's first byte. Its transfer after that
        takes 0.3 s, and over 2 s on a loaded machine."""
        return getattr(self._adb_taken, "at", None)

    def _screencap(self, serial: str, cmd: str) -> bytes:
        def taken() -> None:
            self._adb_taken.at = time.monotonic()

        self._adb_taken.at = None
        return adb.exec_out(serial, cmd, timeout=12.0, on_output=taken)

    def grab_adb_with_display(self) -> tuple[np.ndarray, int | None]:
        """Capture a fresh ADB frame paired atomically with its verified logical input display."""
        with self._lock:
            target = self._adb_target_locked()
            exp_w = self._cfg["screen"]["width"]
            exp_h = self._cfg["screen"]["height"]
        serial = target[0]
        if not serial:
            raise CaptureError("No ADB serial configured")

        try:
            with self._lock:
                display, input_disp = self._resolve_display_pair_locked()
        except CaptureError:
            self.recover_adb(target, wait=False)
            with self._lock:
                display, input_disp = self._resolve_display_pair_locked(force=True)

        cmd = "screencap" + (f" -d {display}" if display else "")
        raw = b""
        for attempt in (1, 2):
            try:
                raw = self._screencap(serial, cmd)
                if len(raw) >= 1000:
                    break
            except (OSError, adb.AdbError) as exc:
                if attempt == 2:
                    raise CaptureError(f"ADB screencap failed: {exc}") from exc
                self.recover_adb(target, wait=False)
                with self._lock:
                    display, input_disp = self._resolve_display_pair_locked(force=True)
                cmd = "screencap" + (f" -d {display}" if display else "")

        if len(raw) < 1000:
            with self._lock:
                new_display, new_input = self._resolve_display_pair_locked(force=True)
            if new_display != display:
                display, input_disp = new_display, new_input
                cmd = "screencap" + (f" -d {display}" if display else "")
                raw = self._screencap(serial, cmd)

        frame = decode_raw_screencap(raw)
        h, w = frame.shape[:2]
        if (w, h) != (exp_w, exp_h) and display is None:
            # First capture on a multi-display emulator might have hit landscape launcher.
            with self._lock:
                new_display, new_input = self._resolve_display_pair_locked(force=True)
            if new_display is not None:
                display, input_disp = new_display, new_input
                raw = self._screencap(serial, f"screencap -d {display}")
                frame = decode_raw_screencap(raw)
        return frame, input_disp

    def grab_adb(self) -> np.ndarray:
        """Capture a fresh frame over ADB socket screencap (with display auto-refresh)."""
        frame, _ = self.grab_adb_with_display()
        return frame

    def _try_preview(self, backend: str, timeout: float = 2.0) -> tuple[np.ndarray, str]:
        """A frame from the emulator's native preview and that preview's backend id."""
        with self._lock:
            if self._preview is None:
                self._preview = emulators.open_preview(
                    backend,
                    self._cfg["adb"]["serial"],
                    adb_exe=self._cfg["adb"].get("exe", ""),
                    install_dir=self._cfg["stream"].get("mumu_install_dir", ""),
                    index=self._cfg["stream"].get("mumu_index", -1),
                    package=adb.GAME_PKG,
                )
            preview = self._preview
        try:
            return preview.read(timeout=timeout), preview.backend
        except Exception:
            with self._lock:
                self._close_preview_locked()
            raise

    def read_frame(self, *, prefer_preview: bool = True) -> tuple[np.ndarray, str]:
        """Read one frame using configured backend (auto: the emulator's native preview, else ADB)."""
        backend_pref = self._cfg["stream"]["backend"]
        now = time.monotonic()

        if prefer_preview and backend_pref != "adb" and now >= self._preview_failed_until:
            try:
                frame, backend = self._try_preview(backend_pref)
                self._record_frame(frame, backend)
                return frame, backend
            except Exception as exc:
                self.last_error = f"Preview fallback: {exc}"
                self._preview_failed_until = time.monotonic() + 10.0
                if backend_pref != "auto":
                    self.active_backend = "none"
                    self.last_error = str(exc)
                    raise CaptureError(str(exc)) from exc

        try:
            frame = self.grab_adb()
        except Exception as exc:
            self.active_backend = "none"
            self.last_error = str(exc)
            raise
        self._record_frame(frame, "adb")
        return frame, "adb"

    def _record_frame(self, frame: np.ndarray, backend: str) -> None:
        self.active_backend = backend
        self.last_error = None
        self.last_frame = frame
        self.last_frame_at = time.monotonic()
        self.last_frame_size = (int(frame.shape[1]), int(frame.shape[0]))

    def latest_or_grab(self, max_age_sec: float = 1.2) -> tuple[np.ndarray, str]:
        """Reuse a fresh stream frame if available, otherwise capture now."""
        frame = self.last_frame
        if frame is not None and (time.monotonic() - self.last_frame_at) <= max_age_sec:
            return frame.copy(), self.active_backend
        return self.read_frame(prefer_preview=True)

    def effective_fps(self) -> float:
        requested = float(self._cfg["stream"]["fps"])
        if self.active_backend == "adb":
            return min(requested, 4.0)
        return requested
