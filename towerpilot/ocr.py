"""Text recognition through one warm worker process. Which recognizer it runs is `towerpilot.ocr_engines`'s choice."""
from __future__ import annotations

import contextlib
import json
import os
import queue
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable, Iterable

import cv2
import numpy as np

from towerpilot import ocr_engines, platforms
from towerpilot.ocr_engines import OcrEngine

# The worker lifecycle: the engine's choice and its script copy, a worker's launch and publication, and shutdown. Never
# held during a read.
_lifecycle_lock = threading.Lock()
_shut_down = False  # set by shutdown(), under _lifecycle_lock: no worker launches after it
_engine: OcrEngine | None = None


def engine() -> OcrEngine:
    """This process's text recognition engine, chosen on first use. Raises OcrUnavailable (an OSError) without one."""
    global _engine
    if _engine is None:
        _engine = ocr_engines.select()
    return _engine


_NONBLOCKING_LOCK = threading.local()
# Consecutive failed reads (timeouts and lock refusals excluded) before OCR counts as failing for callers that hold
# off while it is (auto routines, Claim all) and for the OCR-down notice.
FAILING_AFTER = 3
_health_lock = threading.Lock()
_health: dict[str, float | int | str | None] = {"fails": 0, "fail_since": None, "last_error": None, "ok_at": None}


def _note_ok() -> None:
    with _health_lock:
        _health.update(fails=0, fail_since=None, last_error=None, ok_at=time.time())


def _note_failure(exc: BaseException) -> None:
    with _health_lock:
        if not _health["fails"]:
            _health["fail_since"] = time.time()
        _health["fails"] = int(_health["fails"] or 0) + 1
        _health["last_error"] = str(exc)[:200]


def health() -> dict[str, float | int | str | None]:
    """One consistent copy of the OCR health record: consecutive failed reads (`fails`), when they started
    (`fail_since`), the last error, the last success, and `failing` (FAILING_AFTER or more in a row)."""
    with _health_lock:
        snap = dict(_health)
    snap["failing"] = int(snap["fails"] or 0) >= FAILING_AFTER
    return snap


def failing() -> bool:
    """True while the last FAILING_AFTER or more reads in a row have failed."""
    return bool(health()["failing"])


_PROBE_TEXT = "TOWER 4821"


def probe() -> None:
    """One read of known text, so a failing record can clear when nothing else reads the screen; only reading that
    text back counts as a success (an empty reply does not). Never raises."""
    img = np.zeros((64, 300, 3), dtype=np.uint8)
    cv2.putText(img, _PROBE_TEXT, (10, 46), cv2.FONT_HERSHEY_SIMPLEX, 1.2, (255, 255, 255), 2, cv2.LINE_AA)
    try:
        read_lines([img], scale=2.0, timeout=5.0, expect="4821")
    except Exception:
        pass


def _decode(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", "replace")


class WarmOCR:
    """One persistent hidden engine worker for low-latency OCR (protocol: ocr_engines/base.py)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str | None] | None = None
        self._next_id = 0

    def _start(self) -> None:
        with _lifecycle_lock:  # the script copy cannot be removed between writing it and launching the worker on it
            if _shut_down:
                raise subprocess.SubprocessError("OCR is shut down")
            proc = subprocess.Popen(
                engine().command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                **platforms.current().hidden_process_kwargs(responsive=True),
            )
            lines: queue.Queue[str | None] = queue.Queue()

            def drain() -> None:
                assert proc.stdout is not None
                for raw in iter(proc.stdout.readline, b""):
                    lines.put(_decode(raw).rstrip("\r\n"))
                lines.put(None)

            threading.Thread(target=drain, name="ocr-warm", daemon=True).start()
            self._proc, self._lines = proc, lines  # published under the lock: shutdown sees it and ends it

    def close(self) -> None:
        proc, self._proc, self._lines = self._proc, None, None
        if proc is None:
            return
        # Terminate first: a recognize() blocked writing to stdin holds its buffer, and closing stdin would wait on it.
        # With the worker gone that write fails and lets go.
        try:
            proc.terminate()
            proc.wait(timeout=1.0)
        except Exception:
            try:
                proc.kill()
            except OSError:
                pass
        if proc.stdin is not None:
            try:
                proc.stdin.close()
            except (OSError, ValueError):
                pass

    def _wait_ready(self, startup_timeout: float) -> None:
        assert self._lines is not None
        ready_deadline = time.monotonic() + startup_timeout
        while True:
            remaining = ready_deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired("ocr-warm (startup)", round(startup_timeout, 2))
            try:
                line = self._lines.get(timeout=remaining)
            except queue.Empty:
                raise subprocess.TimeoutExpired("ocr-warm (startup)", round(startup_timeout, 2)) from None
            if line is None:
                raise subprocess.SubprocessError("ocr-warm exited during startup")
            if line == "TP_OCR_READY":
                return

    def recognize(
        self, entries: list[dict], deadline: float, validate: Callable[[list[str]], Any] | None = None
    ) -> Any:
        """The worker's reply lines for `entries`, or `validate(lines)` when given. A read's outcome is recorded in
        the health record here, under the worker lock, only once the reply is complete and valid."""
        budget = max(0.0, deadline - time.monotonic())
        reported = round(budget, 2)
        nonblocking = bool(getattr(_NONBLOCKING_LOCK, "active", False))
        acquired = self._lock.acquire(blocking=False) if nonblocking else self._lock.acquire(timeout=budget)
        if not acquired:
            raise subprocess.TimeoutExpired("ocr-warm (lock_wait)", reported)  # busy, not broken: no health change
        try:
            try:
                if self._proc is None or self._proc.poll() is not None:
                    self.close()
                    self._start()
                    self._wait_ready(engine().startup_timeout_sec)
                    # Start the caller's read budget only after the worker signals readiness.
                    deadline = time.monotonic() + budget
                assert self._proc is not None and self._proc.stdin is not None and self._lines is not None
                self._next_id += 1
                req_id = str(self._next_id)
                payload = json.dumps({"id": req_id, "images": entries}) + "\n"
                self._proc.stdin.write(payload.encode("utf-8"))
                self._proc.stdin.flush()

                reply: list[str] = []
                begun = False
                while True:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise subprocess.TimeoutExpired("ocr-warm (read)", reported)
                    try:
                        line = self._lines.get(timeout=remaining)
                    except queue.Empty:
                        raise subprocess.TimeoutExpired("ocr-warm (read)", reported) from None
                    if line is None:
                        raise subprocess.SubprocessError("ocr-warm exited")
                    if line == f"TP_OCR_BEGIN\t{req_id}" and not begun:
                        begun = True
                    elif line == f"TP_OCR_DONE\t{req_id}" and begun:
                        result = validate(reply) if validate is not None else reply
                        _note_ok()
                        return result
                    elif begun and not line.startswith(("TP_OCR_BEGIN", "TP_OCR_DONE", "TP_OCR_ERROR")):
                        reply.append(line)
                    elif not begun and not line.startswith(("TP_OCR_BEGIN", "TP_OCR_DONE", "TP_OCR_ERROR")):
                        continue  # a stray line before this reply (a late READY, a library's warning): not a reply
                    else:
                        raise subprocess.SubprocessError(f"ocr-warm unexpected line: {line!r}")
            except BaseException as exc:
                self.close()
                if not isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    _note_failure(exc)
                raise
        finally:
            self._lock.release()


_WARM = WarmOCR()


class OCRReplyError(ValueError):
    """The OCR worker's batch reply was malformed or incomplete."""


def _parse_batch_rows(lines: list[str], count: int) -> list[list[tuple[int, int, str]]]:
    rows: list[list[tuple[int, int, str]]] = [[] for _ in range(count)]
    active: int | None = None
    seen = 0
    for line in lines:
        if line.startswith("TP_OCR_IMAGE\t"):
            try:
                active = int(line.split("\t", 1)[1])
            except ValueError:
                raise OCRReplyError("Invalid OCR image index") from None
            if active != seen or active >= count:
                raise OCRReplyError("Invalid OCR image index")
            seen += 1
            continue
        parts = line.split("\t", 2)
        if active is not None and len(parts) == 3:
            try:
                rows[active].append((int(parts[0]), int(parts[1]), parts[2].strip()))
            except ValueError:
                pass
    if seen != count:
        raise OCRReplyError("Incomplete OCR batch response")
    return rows


# What read_lines / read_texts raise when recognition itself fails (timeout, worker exit, temp file, garbled
# reply); callers that retry on OCR trouble catch these without importing subprocess themselves.
ERRORS: tuple[type[BaseException], ...] = (subprocess.SubprocessError, OSError, OCRReplyError)


@contextlib.contextmanager
def nonblocking_lock():
    """Make OCR calls on this thread fail fast if the warm worker lock is held (no waiting or contention)."""
    prev = getattr(_NONBLOCKING_LOCK, "active", False)
    _NONBLOCKING_LOCK.active = True
    try:
        yield
    finally:
        _NONBLOCKING_LOCK.active = prev


def read_lines(
    crops: Iterable[np.ndarray],
    *,
    scale: float = 2.0,
    timeout: float = 3.0,
    expect: str | None = None,
) -> list[list[tuple[int, int, str]]]:
    """Recognize positioned OCR lines (y, x, text) for each BGR crop in one warm round-trip. With `expect`, a reply
    that does not contain that text is a failed read (the health probe)."""
    crop_list = list(crops)
    if not crop_list:
        return []
    try:
        active = engine()
    except ocr_engines.OcrUnavailable as exc:
        _note_failure(exc)
        raise
    scale = active.crop_scale(scale)
    temp_paths: list[str] = []
    try:
        entries: list[dict] = []
        slot_map: list[int | None] = []
        for crop in crop_list:
            if crop is None or crop.size == 0:
                slot_map.append(None)
                continue
            img = crop
            if scale != 1.0:
                img = cv2.resize(crop, None, fx=scale, fy=scale, interpolation=cv2.INTER_CUBIC)
            fd, path = tempfile.mkstemp(prefix="tp_ocr_", suffix=active.image_suffix)
            os.close(fd)
            temp_paths.append(path)
            if not cv2.imwrite(path, img):
                raise OSError("Failed to write temporary OCR crop")
            slot_map.append(len(entries))
            entries.append({"index": len(entries), "path": path})

        if not entries:
            return [[] for _ in crop_list]

        deadline = time.monotonic() + timeout * active.time_factor
        def validate(lines: list[str]) -> list[list[tuple[int, int, str]]]:
            rows = _parse_batch_rows(lines, len(entries))
            if not active.reading_order:
                for bucket in rows:
                    bucket.sort()
            if expect is not None and expect not in " ".join(text for bucket in rows for _y, _x, text in bucket):
                raise OCRReplyError(f"expected text {expect!r} not read")
            return rows

        parsed = _WARM.recognize(entries, deadline, validate=validate)
        inv = (1.0 / scale) if scale and scale != 1.0 else 1.0
        out: list[list[tuple[int, int, str]]] = []
        for slot in slot_map:
            if slot is None:
                out.append([])
            else:
                out.append(
                    [
                        (int(round(y * inv)), int(round(x * inv)), text)
                        for y, x, text in parsed[slot]
                        if text
                    ]
                )
        return out
    finally:
        for path in temp_paths:
            try:
                os.remove(path)
            except OSError:
                pass


def read_texts(
    crops: Iterable[np.ndarray],
    *,
    scale: float = 2.0,
    timeout: float = 3.0,
) -> list[str]:
    """Recognize text for each BGR crop in a single warm round-trip."""
    batches = read_lines(crops, scale=scale, timeout=timeout)
    return [" ".join(text for _, _, text in rows).strip() for rows in batches]


def shutdown() -> None:
    # One lifecycle step: a worker still starting is either published before this (and ended here) or starts after it
    # with a fresh copy; never a worker left running on a removed script.
    global _shut_down
    with _lifecycle_lock:
        _shut_down = True
        _WARM.close()
        if _engine is not None:
            _engine.release()
