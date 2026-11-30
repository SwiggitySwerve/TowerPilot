"""Guild contribution chest claim detection."""
from __future__ import annotations

import re
from typing import Any

import numpy as np

from towerpilot import detectors
from towerpilot.routines.geometry import REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE, _pt_in_rect
from towerpilot.routines.vision import _green_checkmark_ratio



# Pixel-verified 1080px horizontal chest centers on Guild screen (measured from live_guild.png)
_GUILD_CHEST_X_BY_THRESHOLD: dict[int, int] = {
    100: 181,
    250: 375,
    500: 695,
    750: 1015,
}

_CONTRIB_RE = re.compile(r"Total\s+Contribution\s*[:#-]?\s*([\d,]+)", re.IGNORECASE)



def detect_guild_claimables(
    frame: np.ndarray,
    lines: list[tuple[int, int, str]],
) -> dict[str, Any]:
    """Identify unlocked, unclaimed weekly Guild contribution chests (100/250/500/750).

    Maps each threshold to its verified horizontal chest slot (immune to merged OCR lines)
    and strictly excludes the Guild `Leave` button and `Store` tab.
    """
    h, w = frame.shape[:2]
    sx, sy = w / float(detectors.REF_W), h / float(detectors.REF_H)

    total_contribution: int | None = None
    for _y, _x, text in lines:
        m = _CONTRIB_RE.search(text)
        if m:
            total_contribution = int(m.group(1).replace(",", ""))
            break

    forbidden_leave = detectors.scale_rect(REF_FORBIDDEN_GUILD_LEAVE, frame.shape)
    forbidden_store = detectors.scale_rect(REF_FORBIDDEN_GUILD_STORE, frame.shape)
    chest_claims: list[tuple[int, tuple[int, int, int, int]]] = []
    if total_contribution is not None and total_contribution >= 100:
        num_y_lo, num_y_hi = int(round(710 * sy)), int(round(820 * sy))
        chest_w = int(round(105 * sx))
        chest_h = int(round(98 * sy))
        seen_thresholds: set[int] = set()
        for ly, lx, text in lines:
            if not (num_y_lo <= ly <= num_y_hi):
                continue
            matches = list(re.finditer(r"\b(100|250|500|750)\b", text))
            for m in matches:
                thr = int(m.group(1))
                if thr > total_contribution or thr in seen_thresholds:
                    continue
                seen_thresholds.add(thr)
                # Every matched threshold (100/250/500/750) has a verified horizontal slot
                cx = int(round(_GUILD_CHEST_X_BY_THRESHOLD[thr] * sx))
                cx = max(chest_w // 2, min(w - chest_w // 2, cx))
                cy = max(int(round(650 * sy)), ly - int(round(49 * sy)))
                rect = (cx - chest_w // 2, cy - chest_h // 2, chest_w, chest_h)
                center = (rect[0] + rect[2] // 2, rect[1] + rect[3] // 2)
                if _pt_in_rect(center, forbidden_leave) or _pt_in_rect(center, forbidden_store):
                    continue
                crop = frame[rect[1] : rect[1] + rect[3], rect[0] : rect[0] + rect[2]]
                if _green_checkmark_ratio(crop) >= 0.035:
                    continue
                chest_claims.append((thr, rect))

    return {
        "total_contribution": total_contribution,
        "chest_claims": chest_claims,
    }
