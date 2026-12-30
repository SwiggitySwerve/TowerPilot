"""Event Missions claim detection."""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, NamedTuple

import cv2
import numpy as np

from towerpilot import detectors, frame_compare, screens
from towerpilot.routines.constants import _MAX_CLAIMS_PER_RUN, _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import ScrollDrag
from towerpilot.routines.vision import _has_dangerous_overlay_text, _home_tap_fit



# Event Missions list geometry (1080x2560 reference)
_REF_EVT_LIST_Y = (380, 2360)       # below the Missions / Event Shop / Bots tab row, above the return bar

_REF_EVT_CLAIM_LX = (150, 700)      # OCR left edge of a "CLAIM n" button label

_REF_EVT_MEDALS_BOX = (760, 60, 320, 100)  # top-right medal counter (x, y, w, h)
# A tighter read keeps the title and the currency row above it out. OCR sometimes reads the medal icon as a letter.
_REF_EVT_MEDAL_CROP = (840, 89, 240, 86)
_MEDAL_COUNT = re.compile(r"(?:[A-Z]\s+)?([0-9]+|[0-9]{1,3}(?:,[0-9]{3})+)", re.IGNORECASE)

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

# A CLAIM is tapped only once it holds still: the list glides on after a scroll and reflows after a claim (live from
# 2026-12-12: 25 of 26 claims tapped just after a scroll missed, the button found ~500 px further on by the retry)
_EVT_STILL_SEC = 0.5
_EVT_STILL_CHECKS = 6
_REF_EVT_STILL_PX = 8    # how far the label may read from where it did and still be in the same place
_REF_EVT_STILL_BOX = (142, -13, 776, 90)  # a mission button with its border: x, y from the label's top, w, h

_EVT_PURCHASE_RE = re.compile(r"(\$\s*\d|\bEVENT\s+BOOST\b|\bPURCHASE)", re.IGNORECASE)

_EVT_STAGE_RE = re.compile(r"^\s*\d\s*/\s*\d\s*$")

# The relic track at the top of the Missions tab (live 2026-12-10, ref px): FREE / RELICS labels at x 46 beside the free
# relics, each claimable one with a small CLAIM box in that row; the EVENT BOOST relics (bought) below, their heading at
# least ~230 px under it. Relic names sit above the free icons and under the Event Boost ones.
_REF_RELIC_LABEL_MAX_X = 150
_REF_RELIC_RELICS_BELOW_FREE = (20, 90)
_REF_RELIC_CLAIM_ROW_DY = 40         # the CLAIM label's y within this of the FREE label's
_REF_RELIC_KEY_DX = 60               # a tapped CLAIM read again this close (x) is the same relic's (relics ~380 apart)
_REF_RELIC_BOOST_BELOW_CLAIM = 150   # the EVENT BOOST heading, when read, at least this far below the CLAIM
_REF_RELIC_NAME_BANDS = ((360, 440), (790, 860))
# Tapping a relic icon (or, maybe, a claim) opens its info box over the tab: its name as the title, a line of what it
# does and one OK button (live 2026-12-10: "Polar Village", "Increase lab speed by 4%", "0K" read for OK)
_REF_RELIC_TITLE_Y = (860, 990)
_REF_RELIC_TITLE_MAX_OFF_CENTRE = 200
_REF_RELIC_DIALOG = (100, 840, 880, 820)  # the box's own area: nothing in it may spend
_MAX_RELIC_OK_TAPS = 3
# Text touching the box that an info box never shows: another button, a currency, a question (a confirmation)
_RELIC_BOX_REFUSE_RE = re.compile(
    r"(MEDAL|CONFIRM|CANCEL|\bYES\b|\bNO\b|\bBUY\b|PURCHASE|COST|PRICE|\bGEMS?\b|STONES?\b|\bSHOP\b|\bSPEND|\?)",
    re.IGNORECASE,
)
_BARE_NUMBER_RE = re.compile(r"^\s*[\d.,]+\s*[KMBT]?\s*$", re.IGNORECASE)



def _medal_count(text: str) -> int | None:
    match = _MEDAL_COUNT.fullmatch(text.strip())
    return int(match[1].replace(",", "")) if match else None


def read_medal_counter(rt: WorkerContext, fresh: np.ndarray) -> int | None:
    """Read the counter alone when full-screen OCR joined it to the Event title."""
    x, y, w, h = detectors.scale_rect(_REF_EVT_MEDAL_CROP, fresh.shape)
    lines = rt._read_lines(fresh[y : y + h, x : x + w], scale=1.5)
    return _medal_count(lines[0][2]) if len(lines) == 1 else None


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
    mx, my, _mw, mh = _REF_EVT_MEDALS_BOX
    m_x0, m_y0, m_y1 = int(round(mx * sx)), int(round(my * sy)), int(round((my + mh) * sy))

    medal_reads: list[int] = []
    purchase_ys: list[int] = []
    relic_ys: list[int] = []  # the relic track's row labels
    raw_claims: list[tuple[int, int, str]] = []
    stage_seen = completed_seen = end_seen = at_top = False
    for ly, lx, text in lines:
        up = " ".join((text or "").upper().split())
        if not up:
            continue
        if m_y0 <= ly <= m_y1 and lx >= m_x0:
            count = _medal_count(up)
            if count is not None:
                medal_reads.append(count)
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
        "medals": medal_reads[0] if len(medal_reads) == 1 else None,
        "on_missions": stage_seen or completed_seen or bool(raw_claims),
        "at_top": at_top,
        "completed_seen": completed_seen,
        "end_seen": end_seen,
    }


def _norm(text: str) -> str:
    return " ".join((text or "").upper().split())


def _free_relics_row(lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> int | None:
    """The FREE RELICS row's y: one FREE label at the left in the row's band with RELICS just under it, or None."""
    sx, sy = frame_shape[1] / float(detectors.REF_W), frame_shape[0] / float(detectors.REF_H)
    row_lo, row_hi = screens.REF_EVT_RELIC_ROW_Y
    left = _REF_RELIC_LABEL_MAX_X * sx
    free = [ly for ly, lx, t in lines if _norm(t) == "FREE" and lx < left and row_lo * sy <= ly <= row_hi * sy]
    if len(free) != 1:
        return None
    fy = free[0]
    lo, hi = _REF_RELIC_RELICS_BELOW_FREE
    if not any(_norm(t) == "RELICS" and lx < left and lo * sy <= ly - fy <= hi * sy for ly, lx, t in lines):
        return None
    return fy


def free_relic_claim(
    lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]
) -> tuple[tuple[int, int, str], tuple[int, int, int, int]] | None:
    """The FREE RELICS track's leftmost CLAIM as (its OCR line, the tap rect on its box), or None.

    Only exactly `CLAIM`, in the FREE RELICS row: one FREE label at the left with RELICS just under it, the CLAIM
    level with FREE inside the row's columns, any EVENT BOOST heading well below it (those relics are bought, never
    claimed), and no price or purchase text within the buy guard."""
    sx, sy = frame_shape[1] / float(detectors.REF_W), frame_shape[0] / float(detectors.REF_H)
    left = _REF_RELIC_LABEL_MAX_X * sx
    fy = _free_relics_row(lines, frame_shape)
    if fy is None:
        return None
    cx_lo, cx_hi = screens.REF_EVT_RELIC_CLAIM_X
    claims = sorted(
        (lx, ly, t)
        for ly, lx, t in lines
        if _norm(t) == "CLAIM" and cx_lo * sx <= lx <= cx_hi * sx and abs(ly - fy) <= _REF_RELIC_CLAIM_ROW_DY * sy
    )
    if not claims:
        return None
    lx, ly, text = claims[0]
    boost = [y for y, x, t in lines if _norm(t) in ("EVENT", "BOOST") and x < left]
    if any(y - ly < _REF_RELIC_BOOST_BELOW_CLAIM * sy for y in boost):
        return None
    guard = _REF_EVT_BUY_GUARD_PX * sy
    if any(_EVT_PURCHASE_RE.search(t) and abs(y - ly) < guard for y, _x, t in lines):
        return None
    rect = screens.event_relic_claim_rect(ly, lx, frame_shape)
    return (ly, lx, text), rect


class RelicDialog(NamedTuple):
    """A relic info box read on one frame."""

    ok_rect: tuple[int, int, int, int]
    ok_label: str
    title: str
    title_box: tuple[int, int, int, int]  # the box's own title, not the same name on the track behind it


def _overlaps(box: tuple[int, int, int, int], rect: tuple[int, int, int, int]) -> bool:
    bx, by, bw, bh = box
    x, y, w, h = rect
    return bx < x + w and x < bx + bw and by < y + h and y < by + bh


def relic_dialog(lines: list[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> RelicDialog | None:
    """An Event relic's info box over the Missions tab, or None.

    The Missions tab's FREE RELICS track must read behind the dim (so the box is over that tab, never the Event Shop's
    priced dialogs); its title must read as one of the relic names on the track, centred; one OK label inside the OK
    button; no offer text anywhere on the frame; and nothing touching the box that spends, offers, is denylisted,
    names a currency or another button, or is a bare number (a price); and the Event return bar read under it in these
    same lines, with nothing else across it. The header does not read through the box's dim, and a crop of the dimmed
    bar misreads (live 2026-12-10 21:11: "Tap To neturn To Game") where this full-frame read does not."""
    sx, sy = frame_shape[1] / float(detectors.REF_W), frame_shape[0] / float(detectors.REF_H)
    if _free_relics_row(lines, frame_shape) is None:
        return None
    # Exactly one line starts inside the bar and it is the bar's label (the mission text just above it may run into
    # the bar's estimated reach, so the Store's return_bar_clear would refuse a clean Event bar)
    bx, by, bw, bh = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, frame_shape)
    in_bar = [t for ly, lx, t in lines if t.strip() and bx <= lx <= bx + bw and by <= ly <= by + bh]
    if len(in_bar) != 1 or not screens.is_return_bar_label(in_bar[0]):
        return None
    if screens.has_modal_offer_text([t for _y, _x, t in lines]):
        return None
    names = {
        _norm(t)
        for ly, _lx, t in lines
        if any(lo * sy <= ly <= hi * sy for lo, hi in _REF_RELIC_NAME_BANDS) and len(_norm(t)) >= 4
    }
    t_lo, t_hi = _REF_RELIC_TITLE_Y
    titles = [(ly, lx, t) for ly, lx, t in lines if t_lo * sy <= ly <= t_hi * sy and _norm(t) in names]
    if len(titles) != 1:
        return None
    ty, tx, title = titles[0]
    tb = screens.ocr_label_box(ty, tx, title.strip(), frame_shape)
    if abs(tb[0] + tb[2] / 2 - frame_shape[1] / 2) > _REF_RELIC_TITLE_MAX_OFF_CENTRE * sx:
        return None
    ok_rect = detectors.scale_rect(screens.REF_EVT_RELIC_OK, frame_shape)
    oks = [
        (ly, lx, t)
        for ly, lx, t in lines
        if screens.EVENT_RELIC_OK_RE.match(t or "") and screens.box_inside(screens.ocr_label_box(ly, lx, t.strip(), frame_shape), ok_rect)
    ]
    if len(oks) != 1:
        return None
    box = detectors.scale_rect(_REF_RELIC_DIALOG, frame_shape)
    for ly, lx, t in lines:
        if (ly, lx, t) in (titles[0], oks[0]) or not _overlaps(screens.ocr_label_box(ly, lx, t.strip(), frame_shape), box):
            continue
        if (
            screens.is_forbidden_label(t)
            or _has_dangerous_overlay_text(t)
            or _EVT_PURCHASE_RE.search(t or "")
            or _RELIC_BOX_REFUSE_RE.search(t or "")
            or _BARE_NUMBER_RE.match(t or "")
        ):
            return None
    return RelicDialog(ok_rect, oks[0][2].strip(), title.strip(), tb)


def relic_dialog_over_event(rt: WorkerContext, frame: np.ndarray) -> RelicDialog | None:
    """A relic info box over the Event screen, read on this frame: the box itself and the Event return bar under it."""
    return relic_dialog(rt._read_lines(frame, scale=1.0), frame.shape)


def close_relic_dialog(rt: WorkerContext, frame: np.ndarray, disp: int | None, now: float, dialog: RelicDialog) -> bool:
    """Close a relic info box over the Event screen by its OK alone, at most `_MAX_RELIC_OK_TAPS` per run, so the
    routine never leaves the screen held under it (live 2026-12-10)."""
    ok_rect, label, title = dialog.ok_rect, dialog.ok_label, dialog.title
    if not rt.cursor.reserve_relic_ok():
        # The box's OK budget is spent: not handed to the popup escape for more OK taps (the person's Unstick can)
        return rt._abort(
            f"relic info box ({title}) still open after {rt.cursor.relic_ok_taps} OK taps — refusing more", hand_off=False
        )
    pt = rt._tap_point(ok_rect, 16)
    if pt is None:
        return rt._abort("relic info box OK too small for an inset tap", hand_off=False)
    target = screens.Target("relic_ok", ok_rect, label, ("event",))
    rt._safe_tap(pt, frame, reason="battle_menu:event_relic_ok", input_display=disp, target=target)
    if rt._tap_gate_passed is False and rt.active:
        # The gate refused the OK and planned a return, but the box dims the return bar: end here with the gate's
        # reason, no OK retried and nothing handed to the popup escape (the person's Unstick can)
        why = rt._abort_reason_after_return or "relic info box OK refused"
        return rt._abort(why, hand_off=False)
    if rt.active:  # a refused tap that aborted keeps its reason
        rt.detail = f"Closing the {title} relic box"
        rt._next_step_at = now + rt._step_delay_sec
    return rt.active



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
    relic_taps: int = 0      # FREE RELICS CLAIM taps this run (one)
    relic_ok_taps: int = 0   # relic info box OK taps this run
    # The CLAIM last read: (which, label y, label x, rect, its pixels)
    still_read: tuple[tuple[str, ...], int, int, tuple[int, int, int, int], np.ndarray] | None = None
    still_waits: int = 0

    def forget_claim_read(self) -> None:
        """A scroll, tab change or claim: what was read says nothing about where the next CLAIM is."""
        self.still_read, self.still_waits = None, 0

    def reserve_relic_ok(self) -> bool:
        """The routine and automatic recovery share one limit, including attempts with a lost reply."""
        if self.relic_ok_taps >= _MAX_RELIC_OK_TAPS:
            return False
        self.relic_ok_taps += 1
        return True


def new_cursor() -> EventCursor:
    return EventCursor()


def _top_drag(frame: np.ndarray, desc: list[tuple[int, str]], *, allow_fallback: bool) -> ScrollDrag | None:
    sx, sy = frame.shape[1] / detectors.REF_W, frame.shape[0] / detectors.REF_H
    lane = round(_REF_EVT_SWIPE_X * sx)
    upper = [y for y, _ in desc if 400 * sy <= y <= (1400 if allow_fallback else 1800) * sy]
    if not upper and not allow_fallback:
        return None
    y0 = upper[0] + round(12 * sy) if upper else round(1300 * sy)
    return ScrollDrag("event", (lane, y0), (lane, min(y0 + round(900 * sy), round(2300 * sy))), 480, _MAX_EVT_PAGES)


def completed_cards_at_top(
    y: int, x: int, label: str, lines: list[tuple[int, int, str]], sx: float, sy: float,
) -> bool:
    # WinRT read the first description at y=376, just above the list, with COMPLETED at (369, 475).
    # Only restore may disregard this line. It is never a drag or claim target.
    return (
        370 * sy <= y < _REF_EVT_LIST_Y[0] * sy and 30 * sx <= x <= 60 * sx
        and re.fullmatch(r"BUY\s+[0-9]+\s+CARDS", label) is not None
        and any(
            90 * sy <= cy - y <= 110 * sy and 350 * sx <= cx <= 390 * sx and _norm(text) == "COMPLETED"
            for cy, cx, text in lines
        )
    )


def restore_drag(frame: np.ndarray, lines: list[tuple[int, int, str]]) -> ScrollDrag | None:
    # A partially visible Boost track also says RELICS. Only the FREE row marks the beginning.
    if _free_relics_row(lines, frame.shape) is not None:
        return None
    found = detect_event_mission_claims(lines, frame.shape)
    if not found["on_missions"]:
        return None
    safe_desc = [(y, t) for y, t in found["desc"] if not _has_dangerous_overlay_text(t)]
    return _top_drag(frame, safe_desc, allow_fallback=False)


def _compare_claim_read(
    rt: WorkerContext, fresh: np.ndarray, kind: str, line: tuple[int, int, str], rect: tuple[int, int, int, int]
) -> tuple[bool, bool]:
    """Remember this CLAIM read; (same label in the same place as the last one, with the same pixels there)."""
    ly, lx, text = line
    which = (kind, *re.findall(r"\d+", text))  # the reward, not the medal icon OCR reads as a changing letter
    x, y, w, h = rect
    prev = rt.cursor.still_read
    rt.cursor.still_read = (which, ly, lx, rect, fresh[y : y + h, x : x + w].copy())
    if prev is None or prev[0] != which:
        return False, False
    tol = _REF_EVT_STILL_PX * fresh.shape[0] / float(detectors.REF_H)
    if abs(ly - prev[1]) > tol or abs(lx - prev[2]) > tol:
        return False, False
    px, py, pw, ph = prev[3]
    return True, frame_compare.same_region(prev[4], fresh[py : py + ph, px : px + pw], (0, 0, pw, ph))


def _wait_for_still_claim(rt: WorkerContext, placed: bool, pixels: bool, now: float) -> bool | None:
    """None: the CLAIM held still, tap it. Otherwise the step's result: look again shortly, or give up.

    Once the waits are spent, a button that stays in place with changing pixels (a shine) is tapped, so an animation
    cannot stop claiming for good; one still changing place is never tapped, and the routine returns."""
    if placed and (pixels or rt.cursor.still_waits >= _EVT_STILL_CHECKS):
        rt.cursor.still_waits = 0
        return None
    if rt.cursor.still_waits >= _EVT_STILL_CHECKS:
        return rt._abort_via_return("Event CLAIM never held still; not tapping")
    rt.cursor.still_waits += 1
    rt.detail = "Waiting for the Event CLAIM to hold still"
    rt._next_step_at = now + _EVT_STILL_SEC
    return True


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    """Claim completed Event Missions top-down; stop at the first COMPLETED card or the list footer.

    One action per tick: a CLAIM tap is counted only when the medal counter rises on the
    next frame. Claimed cards advance in place to their next stage (which may already be
    met), so the same page is re-read after every claim before scrolling on.
    """
    hdr = rt._read_header(fresh)
    if "EVENT" not in hdr:
        # A relic info box dims the header out of reading (live 2026-12-10): close it by its OK, never leave it up
        dialog = relic_dialog_over_event(rt, fresh)
        if dialog is not None:
            return close_relic_dialog(rt, fresh, disp, now, dialog)
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_wrong_screen("EVENT screen", hdr)
        rt._next_step_at = now + rt._step_delay_sec
        return True

    lines = rt._read_lines(fresh, scale=1.0)
    dialog = relic_dialog(lines, fresh.shape)
    if dialog is not None:
        # "EVENT" can read through the box's dim: the box is still up, and its OK comes before anything under it
        return close_relic_dialog(rt, fresh, disp, now, dialog)
    found = detect_event_mission_claims(lines, fresh.shape)
    sx = fresh.shape[1] / float(detectors.REF_W)
    sy = fresh.shape[0] / float(detectors.REF_H)

    if rt._pending_claim is not None and rt._pending_claim.get("kind") == "event_relic":
        # Claimed once the FREE RELICS row (read: its FREE / RELICS labels) shows no CLAIM where it was tapped (it reads
        # "Claimed"); another relic's CLAIM beside it is not this one, and a track not read proves nothing
        ky, kx = rt._pending_claim["key"]
        near_y, near_x = _REF_RELIC_CLAIM_ROW_DY * sy, _REF_RELIC_KEY_DX * sx
        at_key = any(_norm(t) == "CLAIM" and abs(y - ky) <= near_y and abs(x - kx) <= near_x for y, x, t in lines)
        still = at_key or _free_relics_row(lines, fresh.shape) is None
        checks = int(rt._pending_claim.get("checks", 0))
        if still and checks < _EVT_VERIFY_CHECKS:
            rt._pending_claim["checks"] = checks + 1
            rt._next_step_at = now + 0.8
            return True
        if rt._confirm_pending_claim(kind="event_relic", still_present=still, frame=fresh):
            return True

    medals = found["medals"]
    pending = rt._pending_claim
    if medals is None and (found["claims"] or (pending and pending.get("kind") == "event_mission")):
        medals = read_medal_counter(rt, fresh)
    prev_medals, rt.cursor.prev_medals = rt.cursor.prev_medals, medals
    if pending is not None and pending.get("kind") == "event_mission":
        before = pending.get("medals_before")
        rose = before is not None and medals is not None and medals > before
        checks = int(pending.get("checks", 0))
        if not rose and checks < _EVT_VERIFY_CHECKS:
            # The medal counter counts up for ~2s after a claim: re-read before judging
            pending["checks"] = checks + 1
            rt._next_step_at = now + 0.8
            return True
        pending["medals_after"] = medals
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
            rt.cursor.forget_claim_read()
            rt.detail = "Opening Event Missions tab"
            rt._next_step_at = now + rt._step_delay_sec
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return("Event Missions list not found")
        rt._next_step_at = now + rt._step_delay_sec
        return True
    rt._failures = 0
    relic = free_relic_claim(lines, fresh.shape)
    if (
        relic is not None
        and rt._pending_claim is None
        and rt.cursor.relic_taps < 1
        and rt._claim_attempts < _MAX_CLAIMS_PER_RUN
    ):
        # A free relic earned on the track (Rule 2 carve-out): its CLAIM box, once per run, verified by the row
        (ly, lx, text), rect = relic
        waiting = _wait_for_still_claim(rt, *_compare_claim_read(rt, fresh, "relic", relic[0], rect), now)
        if waiting is not None:
            return waiting
        rt.cursor.relic_taps += 1
        pt = rt._tap_point(rect, 12)
        if pt is None:
            return rt._abort_via_return("free relic CLAIM too small for an inset tap")
        target = screens.Target("relic_claim", rect, text.strip(), ("event",))
        rt._safe_tap(pt, fresh, reason="battle_menu:claim_event_relic", input_display=disp, target=target)
        if rt._tap_maybe_sent:
            rt.cursor.forget_claim_read()
            rt._claim_attempts += 1
            rt._pending_claim = {"kind": "event_relic", "key": (ly, lx)}
            rt._waiting_dismiss = True  # its result (a relic box, a reveal) is owned by the post-claim step
            rt.detail = "Claiming the free relic"
            rt._next_step_at = now + max(rt._step_delay_sec, 1.2)
        return rt.active
    lane = int(round(_REF_EVT_SWIPE_X * sx))
    grab_dy = int(round(12 * sy))
    drag_px = int(round(900 * sy))

    if rt.cursor.substate == "top":
        if found["at_top"] or rt.cursor.top_swipes >= _MAX_EVT_TOP_SWIPES:
            rt.cursor.substate = "scan"
        else:
            rt.cursor.top_swipes += 1
            drag = _top_drag(fresh, found["desc"], allow_fallback=True)
            assert drag is not None
            rt.cursor.forget_claim_read()
            rt._swipe(
                drag.start, drag.end, fresh, duration_ms=drag.duration_ms,
                reason=f"battle_menu:scroll_event_top_{rt.cursor.top_swipes}",
                input_display=disp,
            )
            rt.detail = "Scrolling Event Missions to top"
            rt._next_step_at = now + 0.8
            return True

    if found["claims"] and rt._claim_attempts < _MAX_CLAIMS_PER_RUN:
        ly, lx, text = found["claim_labels"][0]
        claim_lane = found["claims"][0]
        label_box = screens.ocr_label_box(ly, lx, text, fresh.shape)
        list_lo, list_hi = int(round(_REF_EVT_LIST_Y[0] * sy)), int(round(_REF_EVT_LIST_Y[1] * sy))
        tap_rect = None
        in_view = ly + int(round(_REF_EVT_BTN_BELOW_LABEL * sy)) <= int(round(_REF_EVT_LIST_VIEW_BOTTOM * sy))
        # Read on every step, the count-up's included, so the two waits overlap
        placed = pixels = False
        if in_view:
            bx, by, bw, bh = _REF_EVT_STILL_BOX
            box = (round(bx * sx), max(0, ly + round(by * sy)), round(bw * sx), round(bh * sy))
            placed, pixels = _compare_claim_read(rt, fresh, "mission", (ly, lx, text), box)
        # Let the previous claim's count-up finish, so it cannot verify this claim
        moving = medals is not None and prev_medals is not None and medals != prev_medals
        if moving and rt.cursor.settle_waits < _EVT_SETTLE_CHECKS:
            rt.cursor.settle_waits += 1
            rt._next_step_at = now + 0.6
            return True
        rt.cursor.settle_waits = 0
        if in_view:
            # Before the button check, so a read taken mid-glide cannot abort the routine either
            waiting = _wait_for_still_claim(rt, placed, pixels, now)
            if waiting is not None:
                return waiting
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
                rt.cursor.forget_claim_read()
                rt._claim_attempts += 1
                rt._pending_claim = {"kind": "event_mission", "medals_before": medals}
                rt._waiting_dismiss = True
                rt.detail = f"Claiming event mission ({rt._claim_attempts})"
                rt._next_step_at = now + max(rt._step_delay_sec, 1.2)
            return rt.active

    if rt.cursor.still_read is not None and not found["claims"] and rt.cursor.still_waits < _EVT_STILL_CHECKS:
        # The CLAIM waited on dropped out of this read: look again before scrolling past it or finishing (same bound)
        rt.cursor.still_read = None
        rt.cursor.still_waits += 1
        rt._next_step_at = now + _EVT_STILL_SEC
        return True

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
    rt.cursor.forget_claim_read()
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
