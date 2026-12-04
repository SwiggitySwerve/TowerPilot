"""Throttle for a repeating error log line (an OCR outage fails every read, every tick)."""
from __future__ import annotations

import re


class ErrorLogThrottle:
    """Lets each distinct error through at most once per `every_sec`, counting the repeats in between. Digits are
    ignored when comparing errors, so a timing or request id in the text is still the same error."""

    def __init__(self, every_sec: float = 300.0, keys: int = 8) -> None:
        self._every_sec = every_sec
        self._keys = keys  # distinct errors remembered; the oldest is forgotten first
        self._seen: dict[str, list[float | int]] = {}  # error -> [logged at, repeats since]

    def admit(self, err: str, now: float) -> str | None:
        """None while this error is throttled; otherwise the suffix to log it with ("" or the repeat count)."""
        key = re.sub(r"\d+", "#", err)
        seen = self._seen.get(key)
        if seen is not None and now - float(seen[0]) < self._every_sec:
            seen[1] = int(seen[1]) + 1
            return None
        repeats = f" (repeated {int(seen[1])}x since last logged)" if seen is not None and seen[1] else ""
        self._seen.pop(key, None)
        while len(self._seen) >= self._keys:
            self._seen.pop(next(iter(self._seen)))
        self._seen[key] = [now, 0]
        return repeats

    def clear(self) -> None:
        self._seen.clear()
