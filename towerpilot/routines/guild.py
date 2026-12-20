"""Guild contribution chest claim detection."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import REF_FORBIDDEN_GUILD_LEAVE, REF_FORBIDDEN_GUILD_STORE, ScrollDrag, _pt_in_rect
from towerpilot.routines.vision import _green_checkmark_ratio

# Live 2026-12-01/02: a tapped chest read unclaimed for ~6 s before its reward reveal opened; retapped about once a
# second, chests took 5 to 14 taps. Seconds from the last claim tap to wait for the reveal before settling the claim.
_REVEAL_WAIT_SEC = 15.0
# Live 2026-12-07: a busy battle drops taps (a chest opened on its third tap, 15 s apart; two runs gave up after three).
# While its claim is pending, a chest that still reads claimable is tapped again this often, up to this many taps; a
# tap that did land only opens the same chest, whose one reveal counts the claim once.
_RETAP_SEC = 2.0
_MAX_CHEST_TAPS = 5


# Pixel-verified 1080px horizontal chest centers on Guild screen (measured from live_guild.png)
_GUILD_CHEST_X_BY_THRESHOLD: dict[int, int] = {
    100: 181,
    250: 375,
    500: 695,
    750: 1015,
}

_CONTRIB_RE = re.compile(r"Total\s+Contribution\s*[:#-]?\s*([\d,]*\d|[Oo]\b)", re.IGNORECASE)  # "O": a 0 read as a letter

# The Members / Guardian / Store / Chat tab row (ref px). The screen reopens on the tab it was left on (live 2026-12-09:
# Chat, where no contribution or chest shows); the chests are on Members, whose label starts at x 57. The row's top
# keeps the tab's tap rect (15 px above the label) inside the members_tab target's y >= 230 fence.
_REF_TAB_ROW_Y = (246, 340)
_REF_MEMBERS_TAB_MAX_X = 330


@dataclass
class GuildCursor:
    """Guild Rewards state; engine.start() gives each run a fresh one."""

    tab_taps: int = 0
    contribution_seen: bool = False  # read once this run: the page is Members, so a later miss is OCR, not the tab


def new_cursor() -> GuildCursor:
    return GuildCursor()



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
            raw = m.group(1).replace(",", "")
            total_contribution = 0 if raw in ("O", "o") else int(raw)
            break

    forbidden_leave = detectors.scale_rect(REF_FORBIDDEN_GUILD_LEAVE, frame.shape)
    forbidden_store = detectors.scale_rect(REF_FORBIDDEN_GUILD_STORE, frame.shape)
    chest_claims: list[tuple[int, tuple[int, int, int, int]]] = []
    chest_claimed: list[int] = []  # reached, label read and checkmarked: positive proof a chest was claimed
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
                    chest_claimed.append(thr)
                    continue
                chest_claims.append((thr, rect))

    return {
        "total_contribution": total_contribution,
        "chest_claims": chest_claims,
        "chest_claimed": chest_claimed,
    }


def _tap_chest(rt: WorkerContext, fresh: np.ndarray, disp: int | None, thr: int, rect: tuple[int, int, int, int]) -> bool:
    """One gated tap on a chest; True when it may have reached the game (sent, or its reply lost)."""
    pt = rt._tap_point(rect, 12)
    if pt is None:
        rt._abort_via_return(f"Guild chest ({thr}) too small for an inset tap")
        return False
    rt._safe_tap(
        pt,
        fresh,
        reason=f"battle_menu:claim_guild_{thr}",
        input_display=disp,
        guild_guard=True,
        allow_guild_750_chest=(thr == 750),
        target=screens.Target("guild_chest", rect, str(thr), ("guild",)),
    )
    return rt._tap_maybe_sent


def _open_members_tab(rt: WorkerContext, fresh: np.ndarray, disp: int | None, lines: list[tuple[int, int, str]], now: float) -> bool:
    """No contribution on the page: switch to the Members tab once, by its label re-read on this frame in the tab
    row. A page that still shows none leaves with an error rather than a "0 claimed" that checked nothing."""
    sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
    tab = next(
        (
            ly
            for ly, lx, t in lines
            if t.strip().upper() == "MEMBERS"
            and lx < _REF_MEMBERS_TAB_MAX_X * sx
            and _REF_TAB_ROW_Y[0] * sy <= ly <= _REF_TAB_ROW_Y[1] * sy
        ),
        None,
    )
    if tab is not None and rt.cursor.tab_taps < 1:
        rt.cursor.tab_taps += 1
        tab_rect = (int(round(60 * sx)), int(tab - round(15 * sy)), int(round(180 * sx)), int(round(70 * sy)))
        pt = rt._tap_point(tab_rect, 16)
        if pt is None:
            return rt._abort_via_return("Guild Members tab too small for an inset tap")
        target = screens.Target("members_tab", tab_rect, "MEMBERS", ("guild",))
        rt._safe_tap(pt, fresh, reason="battle_menu:guild_members_tab", input_display=disp, guild_guard=True, target=target)
        if not rt._tap_maybe_sent:  # refused before ADB (a gate refusal has already left)
            return rt.active
        # Sent, or its reply lost (tapping Members again is harmless): the new tab gets the full read budget
        rt._failures = 0
        rt.detail = "Opening Guild Members tab"
        rt._next_step_at = now + rt._step_delay_sec
        return True
    rt._failures += 1
    if rt._failures >= _MAX_FAILURES:
        return rt._abort_via_return("Guild contribution not found")
    rt._next_step_at = now + rt._step_delay_sec
    return True


def restore_drag(frame: np.ndarray, lines: list[tuple[int, int, str]]) -> ScrollDrag | None:
    # The Members tab label also appears on Chat. Require the contribution bar, the separate list heading
    # and a role in the roster. Keep the whole drag inside the list, below the chests and Leave control.
    sx, sy = frame.shape[1] / detectors.REF_W, frame.shape[0] / detectors.REF_H
    if not any(800 * sy <= y <= 875 * sy and _CONTRIB_RE.search(t) for y, _, t in lines):
        return None
    if not any(890 * sy <= y <= 960 * sy and x < 150 * sx and t.strip().upper() == "MEMBERS" for y, x, t in lines):
        return None
    roles = {"MEMBER", "LEADER", "OFFICER"}
    if not any(990 * sy <= y <= 1400 * sy and 150 * sx <= x < 350 * sx and t.strip().upper() in roles for y, x, t in lines):
        return None
    lane = round(630 * sx)
    return ScrollDrag("guild", (lane, round(1100 * sy)), (lane, round(2200 * sy)), 550, 5)


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    hdr = rt._read_header(fresh)
    if "GUILD" not in hdr:
        return rt._abort_wrong_screen("GUILD", hdr)

    lines = rt._read_lines(fresh, scale=1.5)
    found = detect_guild_claimables(fresh, lines)
    if found["total_contribution"] is not None:
        rt.cursor.contribution_seen = True

    if rt._pending_claim is not None and rt._pending_claim.get("kind") == "guild_chest":
        pending = rt._pending_claim
        thr = pending.get("key")
        rect = next((r for t, r in found["chest_claims"] if t == thr), None)
        if rect is not None and now >= pending["retap_at"] and pending["taps"] < _MAX_CHEST_TAPS:
            pending["retap_at"] = now + _RETAP_SEC  # a refused retap waits its turn too
            sent = _tap_chest(rt, fresh, disp, thr, rect)
            if rt._pending_claim is not pending:
                # The retap was refused into leaving: an earlier tap's reveal may still open, so the return phase
                # waits it out and SKIPs it (as at the failure cap)
                if rt.active and pending.get("reveal_proves"):
                    rt._unrevealed_claim = dict(pending)
                return rt.active
            if sent:
                pending["taps"] += 1
                pending["reveal_due"] = now + _REVEAL_WAIT_SEC
                pending["rechecked"] = False
                rt._waiting_dismiss = True
                rt._failures = 0
                rt._next_step_at = now + rt._step_delay_sec
                return True
            # Refused before ADB: nothing new reached the game, so the wait for the earlier taps' reveal goes on below
        # Count the claim only on proof, never on a chest gone from one read (a dropped label or a total misread low):
        # its reward reveal (the game handing over the chest's reward, whatever the chest still looks like; the engine
        # counts it once its SKIP passes the tap gate, ending this pending claim), or, once the wait is out with no
        # reveal, the chest read claimed with its checkmark
        waited = now >= pending["reveal_due"]
        past_wait = waited and bool(pending.get("rechecked"))
        proven = thr in found["chest_claimed"]
        claimable = any(t == thr for t, _ in found["chest_claims"])
        if past_wait and not (proven or claimable):
            pending["unread"] = int(pending.get("unread", 0)) + 1  # neither claimable nor claimed: no answer
        if not (past_wait and (proven or claimable or pending["unread"] >= _MAX_FAILURES)):
            # Wait the whole time for the reveal with no retap and no other chest; every tick checks for it first
            # (_waiting_dismiss). The tick the wait runs out keeps the claim pending for one more look, and past it a
            # checkmark counts it, while a read of it still claimable (or _MAX_FAILURES with no answer) settles it
            # unverified.
            pending["rechecked"] = waited
            rt._waiting_dismiss = True
            rt._failures = 0  # this tick's reads succeeded
            rt.detail = f"Waiting for Guild chest ({thr}) to open"
            rt._next_step_at = now + rt._step_delay_sec
            return True
        # Counted or not, its reveal may still open: owed to this chest, so no other chest is tapped before it comes
        rt._unrevealed_claim = dict(pending)
        if rt._confirm_pending_claim(kind="guild_chest", still_present=not proven, frame=fresh):
            return True

    if (
        found["total_contribution"] is None
        and not rt.cursor.contribution_seen
        and rt._pending_claim is None
        and rt._unrevealed_claim is None
    ):
        # Never on Members yet; once it was read, a miss is OCR (a chest claim may still owe its reveal) and ends below
        return _open_members_tab(rt, fresh, disp, lines, now)

    claims = [c for c in found["chest_claims"] if ("guild_chest", c[0]) not in rt._seen_keys]
    if rt._unrevealed_claim is not None:
        # Only the chest still owed its reveal may be tapped again, so that reveal can never be counted as another's
        claims = [c for c in claims if c[0] == rt._unrevealed_claim.get("key")]
    if rt._claim_attempts < _MAX_CLAIMS_PER_RUN and claims:
        thr, rect = claims[0]
        if _tap_chest(rt, fresh, disp, thr, rect):
            # A tap whose reply was lost may still have opened the chest: wait for its reveal like any sent claim
            rt._claim_attempts += 1
            rt._pending_claim = {
                "kind": "guild_chest",
                "key": thr,
                "total_contribution": found["total_contribution"],
                "reveal_due": now + _REVEAL_WAIT_SEC,  # the wait for its reveal, here and in the return phase (engine)
                "reveal_proves": True,
                "taps": 1,
                "retap_at": now + _RETAP_SEC,
            }
            rt._unrevealed_claim = None  # the same chest: this pending claim's reveal now stands for both taps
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
