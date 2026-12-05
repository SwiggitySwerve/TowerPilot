"""Guild contribution chest claim detection."""
from __future__ import annotations

import re
from typing import Any

import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _REWARD_WAIT_TICKS
from towerpilot.routines.context import WorkerContext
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


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    hdr = rt._read_header(fresh)
    if "GUILD" not in hdr:
        return rt._abort_wrong_screen("GUILD", hdr)

    lines = rt._read_lines(fresh, scale=1.5)
    found = detect_guild_claimables(fresh, lines)

    if rt._pending_claim is not None and rt._pending_claim.get("kind") == "guild_chest":
        thr = rt._pending_claim.get("key")
        # An unreadable contribution total proves nothing: keep the claim pending, not counted
        still = found["total_contribution"] is None or any(t == thr for t, _ in found["chest_claims"])
        waits = int(rt._pending_claim.get("waits", 0))
        if still and waits < _REWARD_WAIT_TICKS:
            # Live 2026-12-01/02: the chest reads unclaimed for ~6 s after its tap before the reveal opens. Wait for
            # it with no retap; every tick checks for the reveal first (_waiting_dismiss) and the wait is bounded.
            rt._pending_claim["waits"] = waits + 1
            rt._waiting_dismiss = True
            rt.detail = f"Waiting for Guild chest ({thr}) to open"
            rt._next_step_at = now + rt._step_delay_sec
            return True
        if rt._confirm_pending_claim(kind="guild_chest", still_present=still, frame=fresh):
            return True

    if rt._claim_attempts < _MAX_CLAIMS_PER_RUN and found["chest_claims"]:
        thr, rect = found["chest_claims"][0]
        pt = rt._tap_point(rect, 12)
        if pt is None:
            return rt._abort_via_return(f"Guild chest ({thr}) too small for an inset tap")
        res = rt._safe_tap(
            pt,
            fresh,
            reason=f"battle_menu:claim_guild_{thr}",
            input_display=disp,
            guild_guard=True,
            allow_guild_750_chest=(thr == 750),
            target=screens.Target("guild_chest", rect, str(thr), ("guild",)),
        )
        if res is not None:
            rt._claim_attempts += 1
            rt._pending_claim = {
                "kind": "guild_chest",
                "key": thr,
                "total_contribution": found["total_contribution"],
            }
            rt._waiting_dismiss = True
            rt._failures = 0
            rt.detail = f"Claiming Guild chest ({thr})"
            rt._next_step_at = now + rt._step_delay_sec
        return rt.active
    # What the check read, so a "0 claimed" can be checked against the thresholds afterwards
    rt._log(
        f"Guild contribution read: {found['total_contribution']}",
        event="guild_rewards_read",
        total_contribution=found["total_contribution"],
    )
    rt.phase = "return_to_game"
    rt._failures = 0
    rt._next_step_at = now + 0.4
    return True
