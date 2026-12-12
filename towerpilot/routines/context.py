"""The only surface a routine worker may touch on the routine controller.

Workers take `rt: WorkerContext`. The raw tap callback, the frame / foreground callbacks, the lock, the stop
event, the notifier and the history store are deliberately absent: a worker reaches the screen only through
the gated inputs below. Leaf module: imports nothing from the routines package.
"""
from __future__ import annotations

from typing import Any, Callable, Protocol

import numpy as np


class WorkerContext(Protocol):
    # state
    active: bool
    phase: str
    detail: str
    entry: str
    cursor: Any
    _failures: int
    _next_step_at: float
    _page: int
    _step_delay_sec: float
    _claims_done: int
    _claim_attempts: int
    _pending_claim: dict[str, Any] | None
    _unrevealed_claim: dict[str, Any] | None
    _waiting_dismiss: bool
    _tap_maybe_sent: bool
    _tap_gate_passed: bool | None
    _abort_reason_after_return: str | None
    _reward_waits: int
    _reward_taps: int
    _return_attempts: int
    _cancelling: bool
    _seen_items: set[str]
    _seen_keys: set[tuple[Any, ...]]
    _accumulated_runs: list[dict[str, Any]]

    # injected parsers
    _button_ocr_fn: Callable[[list[np.ndarray]], list[str]] | None
    _parse_modules_fn: Callable[[np.ndarray], dict[str, Any]] | None
    _parse_detail_fn: Callable[[np.ndarray], dict[str, Any] | None] | None
    _detect_mod_inv_fn: Callable[[np.ndarray], dict[str, Any]] | None

    # stores and logging
    _account_store: Any
    _log: Callable[..., Any]

    # reads
    def _read_header(self, frame: np.ndarray) -> str: ...

    def _read_lines(self, img: np.ndarray, *, scale: float = 1.0) -> list[tuple[int, int, str]]: ...

    def _read_return_bar(self, frame: np.ndarray) -> str: ...

    # gated inputs only
    def _safe_tap(
        self,
        pt: tuple[int, int],
        frame: np.ndarray,
        *,
        reason: str,
        input_display: int | None,
        allow_close_toggle: bool = False,
        guild_guard: bool = False,
        allow_guild_750_chest: bool = False,
        target: Any = None,
    ) -> dict[str, Any] | None: ...

    def _swipe(self, *args: Any, **kwargs: Any) -> Any: ...

    def _tap_point(self, rect: tuple[int, int, int, int], battle_inset: int) -> tuple[int, int] | None: ...

    def _confirm_pending_claim(self, *, kind: str, still_present: bool, frame: np.ndarray) -> bool: ...

    def _abort(self, reason: str, *, hand_off: bool = True) -> bool: ...

    def _abort_via_return(self, reason: str) -> bool: ...

    def _abort_wrong_screen(self, expected: str, header: str) -> bool: ...

    def _return_tap_ready(self, fresh: np.ndarray) -> bool: ...

    def _arm_return_tap(self) -> None: ...
