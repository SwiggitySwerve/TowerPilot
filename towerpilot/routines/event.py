"""Event Missions claim detection."""
from __future__ import annotations

import re
from typing import Any

import cv2
import numpy as np

from towerpilot import detectors, screens
from towerpilot.routines.vision import _has_dangerous_overlay_text



# Event Missions list geometry (1080x2560 reference)
_REF_EVT_LIST_Y = (380, 2360)       # below the Missions / Event Shop / Bots tab row, above the return bar

_REF_EVT_CLAIM_LX = (150, 700)      # OCR left edge of a "CLAIM n" button label

_REF_EVT_MEDALS_BOX = (760, 60, 320, 100)  # top-right medal counter (x, y, w, h)

_REF_EVT_BUY_GUARD_PX = 200         # never tap within this many px (vertically) of purchase text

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
    for ly, lx, up in sorted(raw_claims):
        if any(abs(ly - py) < guard for py in purchase_ys):
            continue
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
