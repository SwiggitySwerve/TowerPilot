"""Shared pre-tap sequence: stop check, one paired grab, foreground check.

Pure sequence only. It never taps, logs, counts failures or aborts: strike counts and
abort-vs-hold policy stay with the callers. There is no way to skip the foreground check
or to pair a frame with a display id from a different grab.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Literal


@dataclass(frozen=True)
class VerifiedFrame:
    frame: Any
    input_display: int | None


@dataclass(frozen=True)
class FrameRefusal:
    kind: Literal["stopped", "capture_failed", "foreground_blocked", "after_capture"]
    detail: str = ""
    error: BaseException | None = None


def verified_frame(
    grab: Callable[[], tuple[Any, int | None]],
    check_foreground: Callable[[int | None], tuple[bool, str]],
    stop_event: Any,
    after_capture: Callable[[Any], str | None] | None = None,
) -> VerifiedFrame | FrameRefusal:
    if stop_event.is_set():
        return FrameRefusal("stopped")
    try:
        frame, input_display = grab()
    except Exception as exc:
        return FrameRefusal("capture_failed", detail=str(exc), error=exc)
    if after_capture is not None:
        refusal = after_capture(frame)
        if refusal is not None:
            return FrameRefusal("after_capture", detail=refusal)
    ok, why = check_foreground(input_display)
    if not ok:
        return FrameRefusal("foreground_blocked", detail=why)
    return VerifiedFrame(frame, input_display)
