"""Event Missions claim detection."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

import cv2
import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.vision import _has_dangerous_overlay_text, _home_tap_fit



# Event Missions list geometry (1080x2560 reference)
_REF_EVT_LIST_Y = (380, 2360)       # below the Missions / Event Shop / Bots tab row, above the return bar

_REF_EVT_CLAIM_LX = (150, 700)      # OCR left edge of a "CLAIM n" button label

_REF_EVT_MEDALS_BOX = (760, 60, 320, 100)  # top-right medal counter (x, y, w, h)

_REF_EVT_BUY_GUARD_PX = 200         # never tap within this many px (vertically) of purchase text

# The relic track above the mission list (FREE / RELICS / EVENT / BOOST row labels at its left) has CLAIMs of its own
# (live 2026-12-10: the FREE RELICS CLAIM, taken for a mission claim, opened the Polar Village relic's info box). No
# CLAIM above its lowest label (plus this margin) is a mission claim; the mission button check refuses the rest.
_REF_EVT_RELIC_LABEL_MAX_X = 150
_REF_EVT_RELIC_TRACK_MARGIN = 60

# Where the mission list's view ends: the return bar's black band starts here (live 2026-12-10)
_REF_EVT_LIST_VIEW_BOTTOM = 2389

_REF_EVT_SWIPE_X = 540              # scroll lane (same as other menus), left of the $ Event Boost button (x >= 790)

_MAX_EVT_PAGES = 6

_MAX_EVT_TOP_SWIPES = 4

_EVT_CLAIM_RE = screens.EVENT_CLAIM_LABEL_RE  # one definition: the Home-entry tap gate validates the same label

_EVT_VERIFY_CHECKS = 4   # extra 0.8s re-reads for the animated medal counter to rise after a claim

_EVT_SETTLE_CHECKS = 5   # max 0.6s waits for the counter to stop moving before the next claim

_EVT_PURCHASE_RE = re.compile(r"(\$\s*\d|\bEVENT\s+BOOST\b|\bPURCHASE)", re.IGNORECASE)

_EVT_STAGE_RE = re.compile(r"^\s*\d\s*/\s*\d\s*$")



def detect_event_mission_claims(
    lines: list[tuple[int, int, str]],
    frame_shape: tuple[int, ...],
) -> dict[str, Any]:
    """Read an Event screen Missions tab from full-frame OCR lines `(y, x, text)`.

    Returns the `CLAIM n` button rects (top to bottom), the medal counter, and where the
    list is: `at_top` (relic track / Event Boost card visible, so no missions hidden above),
    `completed_seen` (claimed-out cards sort last, so nothing below needs reading) and
    `end_seen` ("New missions in ..." footer). Claims within `_REF_EVT_BUY_GUARD_PX` of any
    price / Event Boost text are dropped; mission descriptions such as "Buy 80 cards" are not
    purchase controls and do not block a claim.
    """
    fh, fw = frame_shape[:2]
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
    list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
    lx_lo, lx_hi = int(round(_REF_EVT_CLAIM_LX[0] * sx)), int(round(_REF_EVT_CLAIM_LX[1] * sx))
    guard = int(round(_REF_EVT_BUY_GUARD_PX * sy))
    mx, my, mw, mh = _REF_EVT_MEDALS_BOX
    m_x0, m_y0, m_y1 = int(round(mx * sx)), int(round(my * sy)), int(round((my + mh) * sy))

    medals: int | None = None
    purchase_ys: list[int] = []
    relic_ys: list[int] = []  # the relic track's row labels
    raw_claims: list[tuple[int, int, str]] = []
    stage_seen = completed_seen = end_seen = at_top = False
    for ly, lx, text in lines:
        up = " ".join((text or "").upper().split())
        if not up:
            continue
        if m_y0 <= ly <= m_y1 and lx >= m_x0:
            m_med = re.search(r"(\d[\d,]*)\s*$", up)
            if m_med:
                medals = int(m_med.group(1).replace(",", ""))
        if _EVT_PURCHASE_RE.search(up):
            purchase_ys.append(ly)
        if "RELICS" in up:
            at_top = True
        if up in ("FREE", "RELICS", "EVENT", "BOOST") and lx < _REF_EVT_RELIC_LABEL_MAX_X * sx:
            relic_ys.append(ly)
        if not (list_lo <= ly <= list_hi):
            continue
        if up == "COMPLETED":
            completed_seen = True
        elif up.startswith("NEW MISSIONS IN"):
            end_seen = True
        elif _EVT_STAGE_RE.match(up):
            stage_seen = True
        elif (
            _EVT_CLAIM_RE.match(up)
            and lx_lo <= lx <= lx_hi
            and "$" not in up
            and "GEM" not in up
            and not _has_dangerous_overlay_text(up)
        ):
            raw_claims.append((ly, lx, up))

    claims: list[tuple[int, int, int, int]] = []
    claim_labels: list[tuple[int, int, str]] = []  # the OCR line (y, x, text) each claim rect came from
    rw, rh = int(round(360 * sx)), int(round(60 * sy))
    cx = int(round(540 * sx))
    track_bottom = max(relic_ys) + _REF_EVT_RELIC_TRACK_MARGIN * sy if relic_ys else None
    for ly, lx, up in sorted(raw_claims):
        if any(abs(ly - py) < guard for py in purchase_ys):
            continue
        if track_bottom is not None and ly <= track_bottom:
            continue  # the relic track's own CLAIM, never a mission's
        cy = ly + int(round(25 * sy))
        claims.append((cx - rw // 2, cy - rh // 2, rw, rh))
        claim_labels.append((ly, lx, up))

    # Mission description lines: safe places to start a scroll drag (a drag that starts on a
    # progress bar does not scroll the list), and a page signature for stall detection.
    desc: list[tuple[int, str]] = []
    for ly, lx, text in lines:
        up = " ".join((text or "").upper().split())
        if not (list_lo <= ly <= list_hi) or lx > 120 * sx or len(up) < 8 or "/" in up:
            continue
        if up == "COMPLETED" or up.startswith(("CLAIM", "NEW MISSIONS")) or not re.search(r"[A-Z]{3}", up):
            continue
        if any(abs(ly - py) < guard for py in purchase_ys):
            continue
        desc.append((ly, up))
    desc.sort()

    return {
        "claims": claims,
        "claim_labels": claim_labels,
        "desc": desc,
        "medals": medals,
        "on_missions": stage_seen or completed_seen or bool(raw_claims),
        "at_top": at_top,
        "completed_seen": completed_seen,
        "end_seen": end_seen,
    }



# Event CLAIM button, calibrated on a live 1080x2560 capture: a dark fill (19,6,6) striped with ~(35,7,25) rows,
# 728x42 at (166,1955) under a label read at (395,1944), inside a white-cored magenta border ~24px out.
# Mission cards (83,32,33) and the page (45,21,24) are outside the fill's colour range; progress bars share the
# fill colour but are under 560px wide.
_EVT_BTN_FILL_MAX_BGR = (45, 12, 30)

_EVT_BTN_W = (600, 820)

_EVT_BTN_H = (30, 60)

_EVT_BTN_BORDER_PX = 24

_EVT_BTN_MIN_SOLIDITY = 0.85  # live: 0.97 of the bounding box is fill

# Magenta border glow (live ~(169,39,113) / HSV ~(140,195,130+)) in the bands above and below the fill:
# live, every fill column has glow in both bands; progress bars have none.
_EVT_BTN_GLOW_HSV = ((125, 120, 90), (160, 255, 255))

_EVT_BTN_MIN_GLOW_COLS = 0.6

# A CLAIM button's bottom border below its label's top (fill 11 px down, 42 tall, then the 24 px border)
_REF_EVT_BTN_BELOW_LABEL = 11 + 42 + _EVT_BTN_BORDER_PX



def detect_event_claim_button(
    frame: np.ndarray, label_box: tuple[int, int, int, int], lane: tuple[int, int, int, int]
) -> tuple[tuple[int, int, int, int], tuple[int, int, int, int]] | None:
    """The real CLAIM button under a CLAIM label: (button with border, fill), or None when there is no
    button-sized, solid, magenta-bordered fill region under the label or more than one region meets the label."""
    fh, fw = frame.shape[:2]
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
    y0 = max(0, lane[1] - int(round(100 * sy)))
    y1 = min(fh, lane[1] + lane[3] + int(round(100 * sy)))
    mask = cv2.inRange(frame[y0:y1], (0, 0, 0), _EVT_BTN_FILL_MAX_BGR)
    # Bridge the label glyphs that cut the fill into pieces
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, int(round(31 * sx))), max(3, int(round(9 * sy)))))
    closed = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, kernel)
    n, _labels, stats, _ = cv2.connectedComponentsWithStats(closed, connectivity=4)
    lx, ly, lw, lh = label_box
    hits = []
    for i in range(1, n):
        x, y, w, h, area = (int(v) for v in stats[i])
        y += y0
        if x < lx + lw and lx < x + w and y < ly + lh and ly < y + h:
            hits.append((x, y, w, h, area))
    if len(hits) != 1:
        return None
    x, y, w, h, area = hits[0]
    if not (_EVT_BTN_W[0] * sx <= w <= _EVT_BTN_W[1] * sx and _EVT_BTN_H[0] * sy <= h <= _EVT_BTN_H[1] * sy):
        return None
    if area < _EVT_BTN_MIN_SOLIDITY * w * h:
        return None  # not a filled rectangle
    px, py = int(round(_EVT_BTN_BORDER_PX * sx)), int(round(_EVT_BTN_BORDER_PX * sy))
    glow = cv2.inRange(cv2.cvtColor(frame[max(0, y - py) : y + h + py, x : x + w], cv2.COLOR_BGR2HSV), *_EVT_BTN_GLOW_HSV)
    top = y - max(0, y - py)
    for band in (glow[:top], glow[top + h :]):
        if band.size == 0 or np.count_nonzero(band.any(axis=0)) < _EVT_BTN_MIN_GLOW_COLS * w:
            return None  # no magenta border above and below
    bx0, by0 = max(0, x - px), max(0, y - py)
    bx1, by1 = min(fw, x + w + px), min(fh, y + h + py)
    return (bx0, by0, bx1 - bx0, by1 - by0), (x, y, w, h)


def resolve_claim_button_rect(
    frame: np.ndarray,
    lines: list[tuple[int, int, str]],
    label_line: tuple[int, int, str],
    label_box: tuple[int, int, int, int],
    lane: tuple[int, int, int, int],
    kind: str,
) -> tuple[tuple[int, int, int, int] | None, str | None]:
    """Verify the real CLAIM button under `label_line` and clip it to `lane`, returning `(tap_rect, abort_reason)`."""
    button = detect_event_claim_button(frame, label_box, lane)
    if button is None:
        return None, f"{kind} CLAIM button not found unambiguously; not tapping"
    outer, _fill = button
    if not screens.box_inside(label_box, outer) or not screens.only_label_on(lines, label_line, outer, frame.shape):
        return None, f"other text on the {kind} CLAIM button; not tapping"
    tap_rect = screens.event_claim_tap_rect(outer, lane)
    if tap_rect is None or not screens.box_inside(label_box, tap_rect):
        return None, f"{kind} CLAIM label is off the claim lane; not tapping"
    return tap_rect, None


@dataclass
class EventCursor:
    """Event Missions scan position; engine.start() gives each run a fresh one."""

    substate: str = "top"
    top_swipes: int = 0
    tab_taps: int = 0
    last_sig: tuple[str, ...] | None = None
    prev_medals: int | None = None
    settle_waits: int = 0


def new_cursor() -> EventCursor:
    return EventCursor()


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    """Claim completed Event Missions top-down; stop at the first COMPLETED card or the list footer.

    One action per tick: a CLAIM tap is counted only when the medal counter rises on the
    next frame. Claimed cards advance in place to their next stage (which may already be
    met), so the same page is re-read after every claim before scrolling on.
    """
    hdr = rt._read_header(fresh)
    if "EVENT" not in hdr:
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_wrong_screen("EVENT screen", hdr)
        rt._next_step_at = now + rt._step_delay_sec
        return True

    lines = rt._read_lines(fresh, scale=1.0)
    found = detect_event_mission_claims(lines, fresh.shape)
    sx = fresh.shape[1] / float(detectors.REF_W)
    sy = fresh.shape[0] / float(detectors.REF_H)

    medals = found["medals"]
    prev_medals, rt.cursor.prev_medals = rt.cursor.prev_medals, medals
    if rt._pending_claim is not None and rt._pending_claim.get("kind") == "event_mission":
        before = rt._pending_claim.get("medals_before")
        rose = before is not None and medals is not None and medals > before
        checks = int(rt._pending_claim.get("checks", 0))
        if not rose and checks < _EVT_VERIFY_CHECKS:
            # The medal counter counts up for ~2s after a claim: re-read before judging
            rt._pending_claim["checks"] = checks + 1
            rt._next_step_at = now + 0.8
            return True
        rt._pending_claim["medals_after"] = medals
        if rt._confirm_pending_claim(kind="event_mission", still_present=not rose, frame=fresh):
            return True

    if not found["on_missions"]:
        # The Event screen may reopen on Event Shop / Bots: switch to Missions once, by its re-read label
        tab = next(
            (
                ly
                for ly, lx, t in lines
                if t.strip().upper() == "MISSIONS" and lx < 330 * sx and 240 * sy <= ly <= 340 * sy
            ),
            None,
        )
        if tab is not None and rt.cursor.tab_taps < 1:
            rt.cursor.tab_taps += 1
            pt = (int(round(170 * sx)), int(tab + round(20 * sy)))
            tab_rect = (int(round(90 * sx)), int(tab - round(15 * sy)), int(round(160 * sx)), int(round(70 * sy)))
            if rt.entry == "home":
                pt = rt._tap_point(tab_rect, 16)
                if pt is None:
                    return rt._abort_via_return("Missions tab too small for an inset tap")
            tab_target = screens.Target("missions_tab", tab_rect, "MISSIONS", ("event",))
            if rt._safe_tap(pt, fresh, reason="battle_menu:event_missions_tab", input_display=disp, target=tab_target) is None:
                return rt.active
            rt.detail = "Opening Event Missions tab"
            rt._next_step_at = now + rt._step_delay_sec
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return("Event Missions list not found")
        rt._next_step_at = now + rt._step_delay_sec
        return True
    rt._failures = 0
    lane = int(round(_REF_EVT_SWIPE_X * sx))
    grab_dy = int(round(12 * sy))
    drag_px = int(round(900 * sy))

    if rt.cursor.substate == "top":
        if found["at_top"] or rt.cursor.top_swipes >= _MAX_EVT_TOP_SWIPES:
            rt.cursor.substate = "scan"
        else:
            rt.cursor.top_swipes += 1
            upper = [y for y, _t in found["desc"] if 400 * sy <= y <= 1400 * sy]
            y0 = (upper[0] + grab_dy) if upper else int(round(1300 * sy))
            rt._swipe(
                (lane, y0),
                (lane, min(y0 + drag_px, int(round(2300 * sy)))),
                fresh,
                duration_ms=480,
                reason=f"battle_menu:scroll_event_top_{rt.cursor.top_swipes}",
                input_display=disp,
            )
            rt.detail = "Scrolling Event Missions to top"
            rt._next_step_at = now + 0.8
            return True

    if found["claims"] and rt._claim_attempts < _MAX_CLAIMS_PER_RUN:
        # Let the previous claim's count-up finish, so it cannot verify this claim
        moving = medals is not None and prev_medals is not None and medals != prev_medals
        if moving and rt.cursor.settle_waits < _EVT_SETTLE_CHECKS:
            rt.cursor.settle_waits += 1
            rt._next_step_at = now + 0.6
            return True
        rt.cursor.settle_waits = 0
        ly, lx, text = found["claim_labels"][0]
        claim_lane = found["claims"][0]
        label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
        list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
        tap_rect = None
        if ly + int(round(_REF_EVT_BTN_BELOW_LABEL * sy)) <= int(round(_REF_EVT_LIST_VIEW_BOTTOM * sy)):
            # From either entry, tap the real CLAIM button under this label, only when the label is its only text (in
            # battle it was a lane guessed from the label: live 2026-12-10 it hit the relic beside a non-mission
            # CLAIM). A button that would reach past the list's view is cut off there: scrolled into view below
            tap_rect, reason = resolve_claim_button_rect(fresh, lines, (ly, lx, text), label_box, claim_lane, "Event")
            if reason is not None:
                return rt._abort_via_return(reason)
            assert tap_rect is not None
            # Never past the mission list's top or bottom edge
            top, bottom = max(tap_rect[1], list_lo), min(tap_rect[1] + tap_rect[3], list_hi)
            tap_rect = (tap_rect[0], top, tap_rect[2], bottom - top) if bottom > top else None
            if (
                tap_rect is None
                or not screens.box_inside(label_box, tap_rect)
                or (rt.entry == "home" and _home_tap_fit(tap_rect) is None)
            ):
                tap_rect = None  # too near the list edge for a safe inset tap: scroll it into view below
        if tap_rect is not None:
            pt = rt._tap_point(tap_rect, 16)
            if pt is None:
                return rt._abort_via_return("Event claim button too small for an inset tap")
            claim_target = screens.Target("event_claim", tap_rect, text, ("event",), label_box=label_box)
            rt._safe_tap(pt, fresh, reason="battle_menu:claim_event_mission", input_display=disp, target=claim_target)
            if rt._tap_maybe_sent:  # sent, or its reply lost: either may have claimed, verified alike
                rt._claim_attempts += 1
                rt._pending_claim = {"kind": "event_mission", "medals_before": found["medals"]}
                rt._waiting_dismiss = True
                rt.detail = f"Claiming event mission ({rt._claim_attempts})"
                rt._next_step_at = now + max(rt._step_delay_sec, 1.2)
            return rt.active

    sig = tuple(t for _y, t in found["desc"])
    if (
        found["completed_seen"]
        or found["end_seen"]
        or rt._page >= _MAX_EVT_PAGES
        or rt._claim_attempts >= _MAX_CLAIMS_PER_RUN
        or sig == rt.cursor.last_sig  # last scroll did not move the list
    ):
        rt.detail = f"Event Missions done ({rt._claims_done} claimed)"
        rt.phase = "return_to_game"
        rt._next_step_at = now + 0.4
        return True

    rt.cursor.last_sig = sig
    lower = [y for y, _t in found["desc"] if 1500 * sy <= y <= 2300 * sy]
    y0 = (lower[-1] + grab_dy) if lower else int(round(2200 * sy))
    rt._swipe(
        (lane, y0),
        (lane, max(y0 - drag_px, int(round(400 * sy)))),
        fresh,
        duration_ms=520,
        reason=f"battle_menu:scroll_event_{rt._page + 1}",
        input_display=disp,
    )
    rt._page += 1
    rt.detail = f"Scrolling Event Missions (page {rt._page + 1})"
    rt._next_step_at = now + 0.8
    return True
