"""SCRATCH dry-run probe worker (P6-T5). Never merged. Finishes immediately without any tap."""
from __future__ import annotations

import numpy as np
from typing import Any


def step_work(rt: Any, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    rt.phase = "return_to_game"
    rt._next_step_at = now + 0.4
    return True
