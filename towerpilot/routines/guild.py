"""Guild contribution chest claim detection."""
from __future__ import annotations

import re
from typing import Any

import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _MAX_FAILURES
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
    if rt._waiting_dismiss and rt.entry == "home":
        # From Home there is no fixed-point dismiss: wait until the Guild screen is identified again
        if screens.identify_rail_overlay(rt._read_header(fresh), rt._read_return_bar(fresh)) != "guild":
            rt._failures += 1
            if rt._failures >= _MAX_FAILURES:
                return rt._abort("Guild reward popup did not clear; not tapping an unidentified popup")
            rt._next_step_at = now + rt._step_delay_sec
            return True
        rt._waiting_dismiss = False
        rt._failures = 0
    if rt._waiting_dismiss:
        rt._waiting_dismiss = False
        rt._tap_verified_reward_dismiss(fresh, disp, reason="battle_menu:dismiss_guild_reward")
        if not rt.active:
            return False
        rt._next_step_at = now + rt._step_delay_sec
        return True
    hdr = rt._read_header(fresh)
    if "GUILD" not in hdr:
        return rt._abort_via_return(f"expected GUILD, saw '{hdr[:32]}'")

    lines = rt._read_lines(fresh, scale=1.5)
    found = detect_guild_claimables(fresh, lines)

    if rt._pending_claim is not None and rt._pending_claim.get("kind") == "guild_chest":
        thr = rt._pending_claim.get("key")
        still = any(t == thr for t, _ in found["chest_claims"])
        rt._confirm_pending_claim(kind="guild_chest", still_present=still)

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
    rt.phase = "return_to_game"
    rt._failures = 0
    rt._next_step_at = now + 0.4
    return True
