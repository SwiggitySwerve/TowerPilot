"""Zero-template battle HUD guard, Ad Gem OCR detector, and Floating Gem vision detector.

Reference geometry is 1080x2560 portrait; all regions scale automatically to the
actual captured frame size. No game artwork templates are required.
"""
from __future__ import annotations

import math
import random
import re
from dataclasses import dataclass
from typing import Callable, NamedTuple

import cv2
import numpy as np

from towerpilot import ocr
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX

REF_W = 1080
REF_H = 2560

# Reference 1080x2560 layout boxes (x, y, w, h)
REF_SIDE_MENU_TOGGLE = (965, 18, 95, 92)
REF_SIDE_MENU_COLUMN = (840, 0, 240, 1100)
REF_AD_GEM_RAIL = (0, 200, 320, 2200)
_AD_TAP_INSET_PX = 12
# Home shows its Ad Gem CLAIM at the top of the left rail, above Tournament/Event/Guild; scanning
# only this band keeps any other rail control out of the candidate set.
REF_HOME_AD_GEM_ROI = (0, 180, 320, 300)
REF_HUD_DIAMOND = (25, 190, 55, 54)
REF_FIELD = (0, 300, 1080, 1330)
REF_ABILITY_ROW = (10, 1495, 420, 120)
REF_ABILITY_ROW_CLOSED_SHIFT = 679
REF_WAVE_BOX = (690, 1678, 170, 45)
# Ends left of the HUD's right-hand attack/HP column (from x~838 on 1080-wide frames): a wider crop read that column's
# values into the wave text ('Tier 10 325 Wave 33 4'), which the strict surrender guard rightly refuses.
REF_WAVE_PANEL = (540, 1630, 290, 100)
REF_HUD_COINS = (0, 80, 420, 120)
REF_EXIT_MENU_BAND = (820, 540, 260, 280)
REF_CONFIRM_DIALOG = (100, 760, 880, 1040)

# Reference 1080x2560 end-of-run GAME STATS and Home screen ROIs
REF_STATS_HEADER = (108, 665, 864, 230)
REF_STATS_UPPER = (108, 700, 864, 560)
REF_STATS_COINS = (80, 1450, 920, 180)
REF_STATS_BUTTON_BAND = (0, 1536, 1080, 460)
REF_HOME_HEADER = (20, 105, 590, 65)
REF_HOME_DIFFICULTY = (300, 1200, 560, 160)
REF_HOME_BATTLE_BTN = (300, 1970, 510, 160)


@dataclass(frozen=True)
class AdGemHit:
    rect: tuple[int, int, int, int]
    center: tuple[int, int]
    text: str


@dataclass(frozen=True)
class FloatingGemHit:
    rect: tuple[int, int, int, int]
    center: tuple[int, int]
    score: float


@dataclass(frozen=True)
class ButtonHit:
    rect: tuple[int, int, int, int]
    center: tuple[int, int]
    label: str
    screen: str
    tier: int | None = None
    retry_rect: tuple[int, int, int, int] | None = None
    decline_rect: tuple[int, int, int, int] | None = None  # surrender confirm: its verified NO / CANCEL partner


def scale_rect(rect: tuple[int, int, int, int], frame_shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    """Scale a 1080x2560 reference (x, y, w, h) rectangle to `frame_shape`."""
    fh, fw = frame_shape[:2]
    sx, sy = fw / REF_W, fh / REF_H
    x, y, w, h = rect
    rx = max(0, min(fw - 1, int(round(x * sx))))
    ry = max(0, min(fh - 1, int(round(y * sy))))
    rw = max(1, min(fw - rx, int(round(w * sx))))
    rh = max(1, min(fh - ry, int(round(h * sy))))
    return rx, ry, rw, rh


def scale_point(pt: tuple[float, float], frame_shape: tuple[int, ...]) -> tuple[float, float]:
    fh, fw = frame_shape[:2]
    return pt[0] * (fw / REF_W), pt[1] * (fh / REF_H)


def _text_reader(
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None,
    *,
    scale: float = 2.0,
    timeout: float = 2.0,
) -> Callable[[list[np.ndarray]], list[str]]:
    return ocr_fn if ocr_fn is not None else (lambda items: ocr.read_texts(items, scale=scale, timeout=timeout))


# --- Battle HUD safety guard (side-menu toggle: 3 bars or close-X) -------

def _three_bars(crop: np.ndarray) -> bool:
    """Closed side-menu hamburger: three bright white horizontal bars inside a box."""
    hsv = cv2.cvtColor(crop, cv2.COLOR_BGR2HSV)
    lit = (hsv[..., 1] < 70) & (hsv[..., 2] > 190)
    frac = lit.mean(axis=1)
    rows = (frac > 0.35) & (frac < 0.90)
    bands: list[tuple[int, int]] = []
    start: int | None = None
    for i, active in enumerate(list(rows) + [False]):
        if active and start is None:
            start = i
        elif not active and start is not None:
            bands.append((start, i))
            start = None
    bands = [(a, b) for a, b in bands if b - a >= 5 and a >= 8 and b <= len(rows) - 8]
    if len(bands) != 3:
        return False
    heights = [b - a for a, b in bands]
    return max(heights) <= 2.5 * min(heights)


def _close_cross(crop: np.ndarray) -> bool:
    """Open side-menu close-X: bright white diagonals, dark off-diagonals."""
    hh, ww = crop.shape[:2]
    inner = crop[int(hh * 0.2) : int(hh * 0.8), int(ww * 0.2) : int(ww * 0.8)]
    if inner.size == 0:
        return False
    white = inner.min(axis=2) > 210
    yy, xx = np.indices(white.shape)
    diagonal = (abs(xx / white.shape[1] - yy / white.shape[0]) < 0.18) | (
        abs(xx / white.shape[1] + yy / white.shape[0] - 1) < 0.18
    )
    return bool(white[diagonal].mean() > 0.55 and white[~diagonal].mean() < 0.35)


def side_menu_state(frame: np.ndarray) -> str:
    """Return 'closed' (bars), 'open' (close-X), or 'obscured' (not an undimmed battle HUD)."""
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
        return "obscured"
    x, y, w, h = scale_rect(REF_SIDE_MENU_TOGGLE, frame.shape)
    crop = frame[y : y + h, x : x + w]
    if crop.size == 0:
        return "obscured"
    _, _, rw, rh = REF_SIDE_MENU_TOGGLE
    if (w, h) != (rw, rh):
        crop = cv2.resize(crop, (rw, rh), interpolation=cv2.INTER_NEAREST)
    if _three_bars(crop):
        return "closed"
    if _close_cross(crop):
        return "open"
    return "obscured"


def menu_toggle_visible(frame: np.ndarray) -> bool:
    """True when the battle side-menu toggle is visibly undimmed (open or closed)."""
    return side_menu_state(frame) in ("closed", "open")


# --- Tap safety exclusion zones ------------------------------------------

def _ability_row_bands(frame_shape: tuple[int, ...], margin: int) -> list[tuple[int, int, int, int]]:
    """The guarded ability-row areas as inclusive (x0, y0, x1, y1), panel-open and panel-closed positions."""
    bands = []
    for shift in (0, REF_ABILITY_ROW_CLOSED_SHIFT):
        rx, ry, rw, rh = scale_rect(
            (REF_ABILITY_ROW[0], REF_ABILITY_ROW[1] + shift, REF_ABILITY_ROW[2], REF_ABILITY_ROW[3]),
            frame_shape,
        )
        bands.append((rx - margin, ry - margin, rx + rw + margin, ry + rh + margin))
    return bands


def in_ability_row(pt: tuple[int, int], frame_shape: tuple[int, ...], margin: int = 25) -> bool:
    """Never tap on Nuke / Demon Mode buttons (either panel-open or panel-closed position)."""
    px, py = pt
    return any(x0 <= px <= x1 and y0 <= py <= y1 for x0, y0, x1, y1 in _ability_row_bands(frame_shape, margin))


def clear_of_ability_row(
    rect: tuple[int, int, int, int], frame_shape: tuple[int, ...], margin: int = 25
) -> tuple[int, int, int, int] | None:
    """The part of `rect` in_ability_row never refuses: cut above or below each band it overlaps, keeping the taller
    side, or None when nothing is left. A button that runs into a band (the Ad Gem's box ends ~70 px inside it) is
    then tapped where it can be, not refused at random and retried."""
    x, top, w, h = rect
    if w <= 0 or h <= 0:
        return None
    bot = top + h  # exclusive
    for x0, y0, x1, y1 in _ability_row_bands(frame_shape, margin):
        if x + w - 1 < x0 or x > x1 or bot - 1 < y0 or top > y1:
            continue
        if y0 - top >= bot - (y1 + 1):
            bot = min(bot, y0)
        else:
            top = max(top, y1 + 1)
    return (x, top, w, bot - top) if bot > top else None


def sample_ad_gem_point(
    rect: tuple[int, int, int, int], frame_shape: tuple[int, ...], *, rng: random.Random,
) -> tuple[int, int] | None:
    """Keep the aim 12 px inside CLAIM and the entire press outside both guarded ability rows."""
    # The button may have just 21 px above the guard. Only the button edge needs the full
    # inset. Reserve the press travel on both edges after clipping, counting it only once.
    reach = TAP_JITTER_PX + TAP_DRIFT_PX
    pad = max(0, _AD_TAP_INSET_PX - reach)
    x, y, w, h = rect
    clear = clear_of_ability_row((x + pad, y + pad, w - 2 * pad, h - 2 * pad), frame_shape)
    return sample_strict_interior_point(clear, margin_px=reach, rng=rng) if clear else None


def in_open_side_menu(pt: tuple[int, int], frame: np.ndarray, pad: int = 10) -> bool:
    """True if `pt` lands inside the side-menu column while the menu is not confirmed closed."""
    rx, ry, rw, rh = scale_rect(REF_SIDE_MENU_COLUMN, frame.shape)
    px, py = pt
    inside = (rx - pad <= px < rx + rw + pad) and (ry - pad <= py < ry + rh + pad)
    return inside and side_menu_state(frame) != "closed"


# --- Ad Gem detector (left HUD cyan/white offer box + WinRT OCR) ---------

def detect_ad_gem(
    frame: np.ndarray,
    *,
    search_roi: tuple[int, int, int, int] | list[int] | None = None,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.0,
) -> AdGemHit | None:
    """Find the Ad Gem CLAIM button in the left HUD rail using color + OCR.

    Returns AdGemHit(rect, center, text) when OCR confirms `CLAIM` inside a
    valid offer box, or None when absent.
    """
    if frame is None or frame.ndim != 3:
        return None
    base_roi = tuple(search_roi) if search_roi is not None else REF_AD_GEM_RAIL
    rx, ry, rw, rh = scale_rect(base_roi, frame.shape)
    rail = frame[ry : ry + rh, rx : rx + rw]
    if rail.size == 0:
        return None

    sx = frame.shape[1] / REF_W
    sy = frame.shape[0] / REF_H
    min_w, max_w = int(round(100 * sx)), int(round(300 * sx))
    min_h, max_h = int(round(55 * sy)), int(round(180 * sy))

    hsv = cv2.cvtColor(rail, cv2.COLOR_BGR2HSV)
    cyan_mask = cv2.inRange(hsv, (75, 60, 150), (110, 255, 255))
    white_mask = cv2.inRange(rail, (180, 180, 180), (255, 255, 255))

    candidates: set[tuple[int, int, int, int]] = set()
    for idx, mask in enumerate((cyan_mask, white_mask)):
        contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        for contour in contours:
            x, y, w, h = cv2.boundingRect(contour)
            if not (min_w <= w <= max_w and min_h <= h <= max_h):
                continue
            if idx == 1 and cv2.contourArea(contour) < 0.85 * w * h:
                continue
            candidates.add((x, y, w, h))

    if not candidates:
        return None

    ordered = sorted(candidates, key=lambda r: (r[1], r[0]))
    crops = [rail[y : y + h, x : x + w] for x, y, w, h in ordered]
    texts = _text_reader(ocr_fn, scale=2.0, timeout=timeout)(crops)

    for (x, y, w, h), raw_text in zip(ordered, texts):
        upper = raw_text.upper()
        if re.search(r"\bCLAIM\b", upper):
            rect = (rx + x, ry + y, w, h)
            center = (rect[0] + w // 2, rect[1] + h // 2)
            return AdGemHit(rect=rect, center=center, text=raw_text.strip())
    return None


def sample_interior_point(
    rect: tuple[int, int, int, int],
    *,
    inset_px: int = 12,
    rng: random.Random | None = None,
) -> tuple[int, int]:
    """Pick a safe interior tap point inside a detected button rect."""
    gen = rng or random
    x, y, w, h = rect
    margin_x = min(inset_px, max(0, w // 4))
    margin_y = min(inset_px, max(0, h // 4))
    return (
        gen.randint(x + margin_x, x + w - 1 - margin_x),
        gen.randint(y + margin_y, y + h - 1 - margin_y),
    )


def sample_strict_interior_point(
    rect: tuple[int, int, int, int],
    *,
    margin_px: int,
    rng: random.Random | None = None,
) -> tuple[int, int] | None:
    """A point at least `margin_px` inside every edge of `rect`, or None when the rect is too small (no clamping)."""
    x, y, w, h = rect
    if w < 2 * margin_px + 1 or h < 2 * margin_px + 1:
        return None
    gen = rng or random
    return (gen.randint(x + margin_px, x + w - 1 - margin_px), gen.randint(y + margin_px, y + h - 1 - margin_px))


# --- Floating / Orbit Gem detector (zero-template HUD glyph match) -------

def _hud_diamond_glyph(frame: np.ndarray) -> np.ndarray | None:
    x, y, w, h = scale_rect(REF_HUD_DIAMOND, frame.shape)
    crop = frame[y : y + h, x : x + w]
    if crop.size == 0:
        return None
    mask = cv2.inRange(crop, (200, 200, 200), (255, 255, 255))
    contours, hierarchy = cv2.findContours(mask, cv2.RETR_TREE, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return None
    outer = [i for i, row in enumerate(hierarchy[0]) if row[3] == -1]
    if len(outer) != 1:
        return None
    index = outer[0]
    contour = contours[index]
    gx, gy, gw, gh = cv2.boundingRect(contour)
    if not (0 < gx and 0 < gy and gx + gw < w and gy + gh < h and 0.6 * w <= gw and 0.55 * h <= gh):
        return None
    polygon = cv2.approxPolyDP(contour, 0.025 * cv2.arcLength(contour, True), True)
    holes = [
        i
        for i, row in enumerate(hierarchy[0])
        if row[3] == index and cv2.contourArea(contours[i]) >= 0.03 * gw * gh
    ]
    if len(polygon) != 5 or len(holes) != 5:
        return None
    return mask[gy : gy + gh, gx : gx + gw]


def _glyph_scores(inner: np.ndarray, glyph: np.ndarray) -> list[float] | None:
    if min(inner.shape) < 35 or not np.any(inner):
        return None
    scores: list[float] = []
    for rotation in range(4):
        template = np.rot90(glyph, rotation).copy()
        best = -1.0
        for width in range(35, inner.shape[1] + 1, 2):
            height = round(width * template.shape[0] / template.shape[1])
            if not 35 <= height <= inner.shape[0]:
                continue
            scaled = cv2.resize(template, (width, height))
            score = float(cv2.matchTemplate(inner, scaled, cv2.TM_CCOEFF_NORMED).max())
            best = max(best, score)
        scores.append(best)
    return sorted(scores, reverse=True)


def detect_floating_gem(frame: np.ndarray) -> FloatingGemHit | None:
    """Detect the orbiting pink-square floating diamond on the battlefield."""
    if frame is None or frame.ndim != 3:
        return None
    glyph = _hud_diamond_glyph(frame)
    if glyph is None:
        return None

    # Search full possible battlefield (extended down for closed upgrade panel)
    fx, fy, fw, fh = scale_rect(
        (REF_FIELD[0], REF_FIELD[1], REF_FIELD[2], min(REF_H - REF_FIELD[1], REF_FIELD[3] + REF_ABILITY_ROW_CLOSED_SHIFT)),
        frame.shape,
    )
    field = frame[fy : fy + fh, fx : fx + fw]
    white = cv2.inRange(field, (180, 180, 180), (255, 255, 255))
    contours, _ = cv2.findContours(white, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    glyph_w = glyph.shape[1]
    same_square = 0.3 * glyph_w

    found: list[FloatingGemHit] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if not (1.1 * glyph_w <= w <= 3.3 * glyph_w and 1.1 * glyph_w <= h <= 3.3 * glyph_w and 0.65 <= w / h <= 1.55):
            continue
        quad = cv2.approxPolyDP(contour, 0.025 * cv2.arcLength(contour, True), True)
        if len(quad) != 4 or not cv2.isContourConvex(quad):
            continue
        points = quad.reshape(4, 2).astype(np.float32)
        vectors = np.roll(points, -1, axis=0) - points
        sides = np.linalg.norm(vectors, axis=1)
        if sides.min() == 0 or sides.max() / sides.min() > 1.15 or sides.mean() > 2.4 * glyph_w:
            continue
        cosines = np.sum(vectors * np.roll(vectors, -1, axis=0), axis=1) / (sides * np.roll(sides, -1))
        if np.max(np.abs(cosines)) > 0.18:
            continue

        transform = cv2.getPerspectiveTransform(points, np.float32([[0, 0], [99, 0], [99, 99], [0, 99]]))
        warped = cv2.warpPerspective(white, transform, (100, 100), flags=cv2.INTER_NEAREST)
        color = cv2.warpPerspective(field, transform, (100, 100)).astype(np.int16)
        b, g, r = cv2.split(color)
        pink = (b - g > 15) & (r - g > 15) & (r > 180) & (b > 180)
        interior = slice(8, 92)
        border = np.ones((100, 100), bool)
        border[interior, interior] = False
        if np.count_nonzero(pink & border) < 40:
            continue

        scores = _glyph_scores(warped[interior, interior], glyph)
        if scores is None or scores[0] < 0.80 or scores[0] - scores[1] < 0.10:
            continue

        center_f = points.mean(axis=0) + np.array([fx, fy])
        hit = FloatingGemHit(
            rect=(x + fx, y + fy, w, h),
            center=(int(round(center_f[0])), int(round(center_f[1]))),
            score=round(scores[0], 3),
        )
        dup = next(
            (old for old in found if math.hypot(hit.center[0] - old.center[0], hit.center[1] - old.center[1]) < same_square),
            None,
        )
        if dup is None:
            found.append(hit)
        elif hit.score > dup.score:
            found[found.index(dup)] = hit

    return found[0] if len(found) == 1 else None


def orbit_tap_points(
    center: tuple[float, float],
    radius: float,
    angle_deg: float,
    taps: int,
    spread_deg: float,
    jitter: float = 0.03,
    rng: random.Random | None = None,
) -> list[tuple[int, int]]:
    """Generate `taps` points along the orbiting-gem arc around `center`."""
    gen = rng or random
    cx, cy = center
    pts: list[tuple[int, int]] = []
    for k in range(taps):
        wobble = gen.uniform(-2.0, 2.0) if jitter else 0.0
        angle = angle_deg + spread_deg * (k - (taps - 1) / 2.0) + wobble
        rad = radius * (1.0 + (gen.uniform(-jitter, jitter) if jitter else 0.0))
        px = cx + rad * math.cos(math.radians(angle))
        py = cy - rad * math.sin(math.radians(angle))
        pts.append((int(round(px)), int(round(py))))
    return pts


_PANEL_AMOUNT_RE = re.compile(r"(?<![\w.])\d+(?:\.\d+[A-Za-z]?|[KMBTQSOND])(?![A-Za-z\d.])", re.IGNORECASE)
_DECIMAL_AMOUNT_RE = re.compile(r"\d+\.\d+[A-Za-z]?", re.IGNORECASE)
_WAVE_WORD_RE = re.compile(r"\bWAVE", re.IGNORECASE)
_WAVE_LABEL_RE = re.compile(r"\bWAVE\s*[:#-]?\s*(\d{1,6})_*(?=\s|$)(?:\s+([\d.]\S*))?", re.IGNORECASE)


def _parse_labelled_wave(raw: str, *, allow_amount: bool) -> int | None:
    """The whole integer token right after WAVE (progress underscores allowed), or None.

    A numeric token after it ('Wave 5 758', 'Wave 5 758T', 'Wave 64 .34T') is a split or garbled wave and fails
    closed. With `allow_amount`, a well-formed decimal panel amount after it ('Wave 7951 31.47S') is tolerated; the
    fail-closed surrender guard never allows it, since 'Wave 5 758.31T' could be a split 5758. The text must hold
    exactly one WAVE word and the label must parse right there: a second, cleaner label never stands in for a
    malformed first one ('Wave 5758___31.47S Wave 64').
    """
    words = list(_WAVE_WORD_RE.finditer(raw))
    if len(words) != 1:
        return None
    m_wave = _WAVE_LABEL_RE.match(raw, words[0].start())
    if not m_wave:
        return None
    nxt = m_wave.group(2)
    if nxt is None or (allow_amount and _DECIMAL_AMOUNT_RE.fullmatch(nxt)):
        return int(m_wave.group(1))
    return None


def _parse_wave_from_text(text: str, *, strict: bool = False) -> int | None:
    """Extract wave integer from OCR text, tolerating progress-bar underscores like '5750___'.

    When `strict=True`, requires an explicit `WAVE <n>` label with no number after it and rejects bare numbers,
    so fail-closed safety guards never misread noise.
    """
    if not text:
        return None
    raw = text.replace(",", "")
    if _WAVE_WORD_RE.search(raw):  # labelled text: a malformed label ('Wave 5758___31.47S') fails closed
        return _parse_labelled_wave(raw, allow_amount=not strict)
    if strict:
        return None
    # Drop the attack / regen amounts printed beside the wave ('64.34T', '31.47S'): never a wave number
    cleaned = _PANEL_AMOUNT_RE.sub(" ", raw)
    # Strip any 'Tier <n>' token so a partial read never reports Tier as Wave.
    cleaned_no_tier = re.sub(r"\bTIER\s*[:#-]?\s*\d{1,3}\+?(?!\d)", "", cleaned, flags=re.IGNORECASE)
    m_num = re.search(r"(?<!\d)(\d{1,6})(?!\d)", cleaned_no_tier)
    return int(m_num.group(1)) if m_num else None


def read_wave_ocr(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 1.5,
    strict: bool = False,
) -> int | None:
    """Zero-template wave number read via WinRT OCR (immune to progress-bar underscores)."""
    return read_wave_reading(frame, ocr_fn=ocr_fn, timeout=timeout, strict=strict)[0]


_DIM_PEAK = 128  # a HUD crop peaking below this sits behind a dimming modal (live END ROUND dialog: ~45/255)


def _stretch_dim(crop: np.ndarray) -> np.ndarray:
    """Stretch a dimmed crop back to full range: a modal dims the HUD behind it (live END ROUND dialog: wave text peaks
    near 45/255), which OCR reads as nothing. Crops already near full brightness, or too dark to hold text, pass
    through unchanged."""
    peak = int(crop.max()) if crop.size else 0
    if 40 <= peak < _DIM_PEAK:
        return cv2.convertScaleAbs(crop, alpha=255.0 / peak)
    return crop


def _wave_panel_crops(frame: np.ndarray) -> list[np.ndarray]:
    """The two wave-panel crops (upgrade panel open, then closed), raw."""
    crops = []
    for shift in (0, REF_ABILITY_ROW_CLOSED_SHIFT):
        x, y, w, h = scale_rect(
            (REF_WAVE_PANEL[0], REF_WAVE_PANEL[1] + shift, REF_WAVE_PANEL[2], REF_WAVE_PANEL[3]),
            frame.shape,
        )
        crops.append(frame[y : y + h, x : x + w])
    return crops


def read_wave_reading(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 1.5,
    strict: bool = False,
) -> tuple[int | None, bool]:
    """`read_wave_ocr` plus whether the value came from an explicit `WAVE <n>` label (False: bare-number fallback)."""
    if frame is None or frame.ndim != 3:
        return None, False
    crops = _wave_panel_crops(frame)
    if not any(int(c.max()) >= 40 for c in crops if c.size > 0):
        return None, False
    crops = [_stretch_dim(c) for c in crops]
    try:
        texts = _text_reader(ocr_fn, scale=2.5, timeout=timeout)(crops)
    except Exception:
        return None, False
    if strict:
        # Fail closed: every crop that shows a WAVE label must pass and all must agree; a rejected label in one crop
        # never lets another crop's reading through (the surrender guard trusts no fallback).
        raws = [(text or "").replace(",", "") for text in texts]
        labelled = [raw for raw in raws if _WAVE_WORD_RE.search(raw)]
        vals = {_parse_labelled_wave(raw, allow_amount=False) for raw in labelled}
        if len(vals) == 1 and None not in vals:
            return vals.pop(), True
        return None, False
    for text in texts:
        val = _parse_labelled_wave((text or "").replace(",", ""), allow_amount=True)
        if val is not None:
            return val, True
    for text in texts:
        val = _parse_wave_from_text(text, strict=False)
        if val is not None:
            return val, False
    return None, False


def read_wave_strict(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 1.5,
) -> int | None:
    """Fail-closed wave reader requiring an explicit `WAVE <n>` label (no bare-number fallback)."""
    return read_wave_ocr(frame, ocr_fn=ocr_fn, timeout=timeout, strict=True)


def read_battle_hud_meta(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.0,
) -> dict[str, object]:
    """Passively read battle Tier and top-left HUD Coins balance in one WinRT batch."""
    out: dict[str, object] = {
        "tier": None,
        "coins": None,
        "coins_raw": None,
        "tournament": False,
        "readable": False,
    }
    if frame is None or frame.ndim != 3:
        return out
    cx, cy, cw, ch = scale_rect(REF_HUD_COINS, frame.shape)
    crops = [*_wave_panel_crops(frame), frame[cy : cy + ch, cx : cx + cw]]
    if not any(int(c.max()) >= 40 for c in crops if c.size > 0):
        return out
    crops = [_stretch_dim(c) for c in crops[:2]] + crops[2:]  # the two wave-panel crops
    try:
        texts = _text_reader(ocr_fn, scale=2.5, timeout=timeout)(crops)
    except Exception:
        return out
    if len(texts) < 3:
        return out

    from towerpilot import run_rules

    out["readable"] = True
    for txt in texts[:2]:
        up = txt.upper()
        if any(tok in up for tok in ("TOURNAMENT", "TOURNEY", "LEAGUE", "CHAMPION", "LEGENDS", "PLATINUM")) or re.search(
            r"\bTIER\s*[:#-]?\s*\d{1,3}\s*\+", up
        ):
            out["tournament"] = True
        if out["tier"] is None:
            out["tier"] = parse_tier_from_text(txt)

    coins_txt = texts[2]
    # Reject currency/cash ($), Tier/Wave labels, split suffixes, or suffixes followed by decimal/digit (e.g. '25O.3T')
    cleaned_coins = re.sub(r"\$\s*[\d,.]+[kKmMbBtTqQsSoOnNdD]?", "", coins_txt)
    cleaned_coins = re.sub(r"\b(?:TIER|WAVE)\s*[:#-]?\s*[\d,]+", "", cleaned_coins, flags=re.IGNORECASE)
    m = re.search(r"(?<![A-Za-z0-9.])(\d[\d,]*(?:\.\d+)?)([kKmMbBtTqQsSoOnNdD])?(?![A-Za-z0-9.])", cleaned_coins)
    if m:
        num_str = m.group(1).replace(",", "")
        suffix = m.group(2) or ""
        try:
            mantissa = float(num_str)
        except ValueError:
            mantissa = -1.0
        # Reject structurally impossible decimal-drop OCR glitches (e.g. '73096T' instead of '73.96T'):
        # the game rolls over to the next suffix at 1000. A balance under 1000 is a whole number, so a decimal
        # always carries a suffix: '66.19' is 66.19T with its suffix dropped, never 66.19 coins.
        if mantissa >= 0 and not (suffix and mantissa >= 1000.0) and (suffix or "." not in num_str):
            raw = f"{num_str}{suffix}"
            val = run_rules.parse_coins(raw)
            if val is not None:
                out["coins"] = val
                out["coins_raw"] = raw
    return out


def detect_exit_battle_button(
    frame: np.ndarray,
    *,
    lines_fn: Callable[[list[np.ndarray]], list[list[tuple[int, int, str]]]] | None = None,
    timeout: float = 2.0,
) -> ButtonHit | None:
    """Locate EXIT BATTLE or END ROUND inside an OPEN battle side menu (OCR-only)."""
    if frame is None or frame.ndim != 3 or side_menu_state(frame) != "open":
        return None
    bx, by, bw, bh = scale_rect(REF_EXIT_MENU_BAND, frame.shape)
    crop = frame[by : by + bh, bx : bx + bw]
    if crop.size == 0 or int(crop.max()) < 40:
        return None
    reader = lines_fn if lines_fn is not None else (lambda items: ocr.read_lines(items, scale=2.0, timeout=timeout))
    try:
        batches = reader([crop])
    except Exception:
        return None
    lines = batches[0] if batches else []
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    for ly, lx, text in lines:
        up = " ".join(text.upper().split())
        if "EXIT BATTLE" in up or "END ROUND" in up:
            # Build a tight safe button box around the OCR line inside the side-menu panel
            rw = int(round(190 * sx))
            rh = int(round(68 * sy))
            cx = min(frame.shape[1] - rw // 2 - 4, max(bx + rw // 2, bx + lx + int(round(65 * sx))))
            cy = by + ly + int(round(14 * sy))
            rect = (cx - rw // 2, cy - rh // 2, rw, rh)
            label = "END ROUND" if "END ROUND" in up else "EXIT BATTLE"
            return ButtonHit(rect=rect, center=(cx, cy), label=label, screen="battle_menu")
    return None


_CONFIRM_DECLINE_LABELS = ("NO", "CANCEL", "GO HOME")
_CONFIRM_ROW_TOL_PX = 40  # reference px: a button row's labels share a baseline within this
# Tier / Wave text only; the wave number may trail progress-bar underscores ("WAVE 3___", read_wave_ocr's form)
_HUD_TIER_WAVE_RE = re.compile(r"(?:TIER\s*\d+|WAVE\s*[\d,]+_*)(?:\s+(?:TIER\s*\d+|WAVE\s*[\d,]+_*))*")


def detect_surrender_confirm(
    frame: np.ndarray,
    *,
    lines_fn: Callable[[list[np.ndarray]], list[list[tuple[int, int, str]]]] | None = None,
    timeout: float = 2.0,
) -> ButtonHit | None:
    """Locate SURRENDER (preferred) or YES on the exit-battle confirmation modal (OCR-only)."""
    if frame is None or frame.ndim != 3:
        return None
    bx, by, bw, bh = scale_rect(REF_CONFIRM_DIALOG, frame.shape)
    crop = frame[by : by + bh, bx : bx + bw]
    if crop.size == 0 or int(crop.max()) < 40:
        return None
    reader = lines_fn if lines_fn is not None else (lambda items: ocr.read_lines(items, scale=2.0, timeout=timeout))
    try:
        batches = reader([crop])
    except Exception:
        return None
    lines = batches[0] if batches else []
    joined = " ".join(t.upper() for _, _, t in lines)
    # Reject any spend/purchase dialog (on the full read, dimmed HUD included)
    if "$" in joined or "BUY" in joined or "GEM" in joined or "SHATTER" in joined:
        return None

    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    # A confirm button counts only on the dialog's action row: a bare SURRENDER / YES label whose decline partner
    # (NO, CANCEL or GO HOME) shares its row on the other half of the dialog, with dialog text above the row, nothing
    # read below it (the action row closes the dialog) and nothing but button labels inside the row band. Exactly one
    # confirm label may sit on such a row; none or several (an ambiguous read) means no button, so the Setup Test
    # fails closed. The battle wave HUD shows through inside the crop: a line that starts inside the wave panel and
    # reads only as Tier / Wave text is exempt from the nothing-below rule and never counts as dialog text above.
    # When everything in the crop from the HUD row down is dimmed (the modal's own text is bright; live peak ~45 vs
    # 255), every line starting there is HUD behind the modal and is dropped: it is never a button, a partner, dialog
    # text or a veto.
    row_tol = max(1, int(round(_CONFIRM_ROW_TOL_PX * sy)))
    half = bw / 2
    wx, wy, ww, wh = scale_rect(REF_WAVE_PANEL, frame.shape)
    hx, hy = wx - bx, wy - by  # the wave panel in crop coordinates
    labelled = [(ly, lx, " ".join(text.upper().split())) for ly, lx, text in lines]
    below_hud_top = crop[max(0, hy) :]
    if hy >= 0 and below_hud_top.size > 0 and int(below_hud_top.max()) < _DIM_PEAK:
        labelled = [line for line in labelled if line[0] < hy]
    # Require explicit exit/surrender dialog context from the dialog's own lines
    dialog_text = " ".join(up for _, _, up in labelled)
    if not any(tok in dialog_text for tok in ("SURRENDER", "END ROUND", "EXIT BATTLE", "LEAVE")):
        return None

    def _wave_hud(oy: int, ox: int, up: str) -> bool:
        return hx <= ox < hx + ww and hy <= oy < hy + wh and _HUD_TIER_WAVE_RE.fullmatch(up) is not None
    declines = [(ly, lx) for ly, lx, up in labelled if up in _CONFIRM_DECLINE_LABELS]
    candidates = [
        (ly, lx, up)
        for ly, lx, up in labelled
        if up in ("SURRENDER", "YES")
        and any(abs(dy - ly) <= row_tol and (dx < half) != (lx < half) for dy, dx in declines)
        and any(oy < ly - row_tol and not _wave_hud(oy, ox, up) for oy, ox, up in labelled)
    ]
    if len(candidates) != 1:
        return None
    ly, lx, label = candidates[0]
    if any(oy > ly + row_tol and not _wave_hud(oy, ox, up) for oy, ox, up in labelled):
        return None
    row = [(oy, ox, up) for oy, ox, up in labelled if abs(oy - ly) <= row_tol]
    if sum(1 for _, _, up in row if up in ("SURRENDER", "YES")) != 1 or any(
        up not in ("SURRENDER", "YES") + _CONFIRM_DECLINE_LABELS for _, _, up in row
    ):
        return None
    rw = int(round(260 * sx))
    rh = int(round(90 * sy))
    cx = bx + lx + int(round(70 * sx))
    cy = by + ly + int(round(16 * sy))
    cx = max(bx + rw // 2, min(bx + bw - rw // 2, cx))
    cy = max(by + rh // 2, min(by + bh - rh // 2, cy))
    confirm_rect = (cx - rw // 2, cy - rh // 2, rw, rh)
    return ButtonHit(
        rect=confirm_rect,
        center=(cx, cy),
        label=label,
        screen="surrender_confirm",
        decline_rect=_confirm_decline_rect(row, (bx, by, bw, bh), half, sx, sy),
    )


_DECLINE_PRESS_REF = (34, 28)  # reference px from the label's top-left: inside the glyphs of a NO / CANCEL label


def _confirm_decline_rect(
    row: list[tuple[int, int, str]],
    crop_rect: tuple[int, int, int, int],
    half: float,
    sx: float,
    sy: float,
) -> tuple[int, int, int, int] | None:
    """The action row's lone NO / CANCEL partner (`row` in crop coordinates), for a Setup Test that aborts on the
    dialog to back out without ending the run. GO HOME is never offered: it may leave the battle. The rect starts at
    the label's OCR top-left and stays within its first glyphs, which are drawn on the button itself (live 'No':
    label at (324, 1405), glyphs to x~380, y~1440); sampled 12 px in, every press with jitter and drift lands on the
    label. None unless that press reach also stays on the partner's half of the dialog and inside the OCR crop."""
    partners = [(oy, ox, up) for oy, ox, up in row if up in _CONFIRM_DECLINE_LABELS]
    if len(partners) != 1 or partners[0][2] not in ("NO", "CANCEL"):
        return None
    oy, ox, _ = partners[0]
    bx, by, bw, bh = crop_rect
    x, y = bx + ox, by + oy
    w, h = int(round(_DECLINE_PRESS_REF[0] * sx)), int(round(_DECLINE_PRESS_REF[1] * sy))
    reach = TAP_JITTER_PX + TAP_DRIFT_PX
    centre = bx + half
    on_own_half = x + w + reach <= centre if ox < half else x - reach >= centre
    in_crop = bx <= x - reach and x + w + reach <= bx + bw and by <= y - reach and y + h + reach <= by + bh
    return (x, y, w, h) if on_own_half and in_crop else None


# --- End-of-run GAME STATS -> HOME and Home -> BATTLE detectors ----------

def detect_end_stats_home(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.5,
) -> ButtonHit | None:
    """Detect the green HOME button on the normal GAME STATS modal via OCR.

    Rejects tournament stats screens and live battle screens.
    """
    if frame is None or frame.ndim != 3:
        return None
    if menu_toggle_visible(frame):
        return None

    hx, hy, hw, hh = scale_rect(REF_STATS_HEADER, frame.shape)
    header_crop = frame[hy : hy + hh, hx : hx + hw]

    bx, by, bw, bh = scale_rect(REF_STATS_BUTTON_BAND, frame.shape)
    band = frame[by : by + bh, bx : bx + bw]
    if header_crop.size == 0 or band.size == 0:
        return None

    sx = frame.shape[1] / REF_W
    sy = frame.shape[0] / REF_H
    min_w, max_w = int(round(200 * sx)), int(round(560 * sx))
    min_h, max_h = int(round(80 * sy)), int(round(240 * sy))

    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (35, 60, 120), (95, 255, 255))
    contours, _ = cv2.findContours(green, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    candidates: list[tuple[int, int, int, int]] = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if min_w <= w <= max_w and min_h <= h <= max_h:
            candidates.append((bx + x, by + y, w, h))

    if not candidates:
        return None
    candidates.sort(key=lambda r: (r[0], r[1]))

    # Record rows (including Dissonant results) grow the dialog in both directions. Read its title
    # relative to the white frame, and the labels inside the glow that can turn HOME into H0ME.
    # The original OCR route also handles layouts without the MORE STATS / PERKS pair.
    layout = game_stats_layout(frame) if len(candidates) == 2 else None
    if layout is not None:
        top = layout.dialog[1]
        header_crop = frame[top : top + round(120 * sy), hx : hx + hw]
        pad_x, pad_y = round(30 * sx), round(30 * sy)
    else:
        pad_x = pad_y = 0
    crops = [header_crop] + [
        frame[y + pad_y : y + h - pad_y, x + pad_x : x + w - pad_x] for x, y, w, h in candidates
    ]
    texts = _text_reader(ocr_fn, scale=2.0, timeout=timeout)(crops)
    if len(texts) != len(crops):
        return None

    header_text = texts[0].upper()
    if "GAME STATS" not in header_text or "TOURNAMENT" in header_text:
        return None
    if layout is not None and [text.strip().upper() for text in texts[1:]] != ["RETRY", "HOME"]:
        return None

    home_rect: tuple[int, int, int, int] | None = None
    retry_rect: tuple[int, int, int, int] | None = None
    for (x, y, w, h), raw in zip(candidates, texts[1:]):
        upper = raw.upper()
        if re.search(r"\bRETRY\b", upper) and "HOME" not in upper:
            retry_rect = (x, y, w, h)
        elif re.search(r"\bHOME\b", upper) and "RETRY" not in upper:
            home_rect = (x, y, w, h)

    if home_rect is not None and retry_rect is not None:
        x, y, w, h = home_rect
        return ButtonHit(
            rect=(x, y, w, h),
            center=(x + w // 2, y + h // 2),
            label="HOME",
            screen="game_stats",
            retry_rect=retry_rect,
        )
    return None


# GAME STATS by layout alone, for the HOME tap when OCR cannot read the screen (CLAUDE.md rule 3). Measured on a live
# 1080x2560 frame (2026-12-04, the dialog over the Daily Missions screen): a white-framed dialog (49,723 982x1113);
# MORE STATS (green, 191,1289 339x130) beside PERKS (purple, 549,1288 341x133); RETRY (green, 83,1664 446x147)
# beside HOME (green, 549,1664 449x147). Positions are checked against each other, not fixed, so a taller or shorter
# dialog still matches; anything else green or purple in the dialog, or a battle HUD, is no match.
_STATS_GREEN_HSV = ((35, 60, 120), (95, 255, 255))
_STATS_PURPLE_HSV = ((125, 60, 120), (165, 255, 255))
_STATS_FRAME_HSV = ((0, 0, 200), (180, 60, 255))


def _hsv_boxes(hsv: np.ndarray, lo: tuple[int, int, int], hi: tuple[int, int, int], min_w: int, min_h: int) -> list[tuple[int, int, int, int]]:
    mask = cv2.inRange(hsv, lo, hi)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    boxes = [cv2.boundingRect(c) for c in contours]
    return [b for b in boxes if b[2] >= min_w and b[3] >= min_h]


class StatsLayout(NamedTuple):
    home: tuple[int, int, int, int]
    retry: tuple[int, int, int, int]
    dialog: tuple[int, int, int, int]  # the white frame's box


def game_stats_layout(frame: np.ndarray) -> StatsLayout | None:
    """HOME, RETRY and the dialog box when the frame shows the GAME STATS dialog's exact layout, from pixels only.

    Anchors the OCR crops, guards overlays, and supplies nav's delayed HOME-only fallback if OCR fails.
    """
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3 or menu_toggle_visible(frame):
        return None
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    hsv = cv2.cvtColor(frame, cv2.COLOR_BGR2HSV)
    bx, by, bw, bh = scale_rect(REF_STATS_BUTTON_BAND, frame.shape)
    band = hsv[by : by + bh, bx : bx + bw]
    buttons = [
        (bx + x, by + y, w, h)
        for x, y, w, h in _hsv_boxes(band, *_STATS_GREEN_HSV, int(200 * sx), int(80 * sy))
        if w <= 560 * sx and h <= 240 * sy
    ]
    if len(buttons) != 2:
        return None
    retry, home = sorted(buttons)
    if (
        abs(retry[1] - home[1]) > 20 * sy
        or abs(retry[3] - home[3]) > 20 * sy
        or abs(retry[2] - home[2]) > 0.1 * max(retry[2], home[2])
        or not 0 <= home[0] - (retry[0] + retry[2]) <= 60 * sx  # side by side, a narrow gap
        or retry[0] > 200 * sx
        or home[0] + home[2] < 880 * sx  # together they span the dialog
    ):
        return None
    # MORE STATS (green) beside PERKS (purple), one row, 150-600 px above RETRY / HOME
    top, bottom = max(0, int(home[1] - 600 * sy)), max(0, int(home[1] - 150 * sy))
    upper = hsv[top:bottom]
    greens = [(x, top + y, w, h) for x, y, w, h in _hsv_boxes(upper, *_STATS_GREEN_HSV, int(250 * sx), int(90 * sy))]
    purples = [(x, top + y, w, h) for x, y, w, h in _hsv_boxes(upper, *_STATS_PURPLE_HSV, int(250 * sx), int(90 * sy))]
    if len(greens) != 1 or len(purples) != 1:
        return None
    more, perks = greens[0], purples[0]
    if (
        abs(more[1] - perks[1]) > 20 * sy
        or abs(more[3] - perks[3]) > 20 * sy
        or not 0 <= perks[0] - (more[0] + more[2]) <= 60 * sx
        or max(more[2], perks[2]) > 450 * sx
        or max(more[3], perks[3]) > 180 * sy
    ):
        return None
    # One white-framed dialog around both rows, its frame closed on all four sides (not a box around open edges)
    white = cv2.inRange(hsv, *_STATS_FRAME_HSV) > 0
    frames = _hsv_boxes(hsv, *_STATS_FRAME_HSV, int(850 * sx), int(800 * sy))
    inside = [
        (x, y, w, h) for x, y, w, h in frames
        if x <= retry[0] and x + w >= home[0] + home[2] and y <= more[1] and y + h >= home[1] + home[3]
    ]
    if len(inside) != 1 or not _closed_frame(white, inside[0], max(2, int(14 * min(sx, sy)))):
        return None
    return StatsLayout(home, retry, inside[0])


def _closed_frame(white: np.ndarray, box: tuple[int, int, int, int], band: int) -> bool:
    """Each side of `box` has white along at least 90% of its length within `band` px of the edge."""
    x, y, w, h = box
    sides = (
        white[y : y + band, x : x + w].any(axis=0),  # top
        white[y + h - band : y + h, x : x + w].any(axis=0),  # bottom
        white[y : y + h, x : x + band].any(axis=1),  # left
        white[y : y + h, x + w - band : x + w].any(axis=1),  # right
    )
    return all(side.size and side.mean() >= 0.9 for side in sides)


def parse_tier_from_text(text: str) -> int | None:
    """Extract a tier integer from OCR text like 'DIFFICULTY Tier 11' or 'TIER 9'."""
    if not text:
        return None
    m = re.search(r"\bTIER\s*[:#-]?\s*(\d{1,3})\b", text, flags=re.IGNORECASE)
    return int(m.group(1)) if m else None


def read_end_stats(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.5,
) -> dict[str, object] | None:
    """Scrape Tier, Wave, Highest Wave, Killed By, and Coins from a GAME STATS modal."""
    if frame is None or frame.ndim != 3:
        return None
    ux, uy, uw, uh = scale_rect(REF_STATS_UPPER, frame.shape)
    cx, cy, cw, ch = scale_rect(REF_STATS_COINS, frame.shape)
    upper_crop = frame[uy : uy + uh, ux : ux + uw]
    coins_crop = frame[cy : cy + ch, cx : cx + cw]
    if upper_crop.size == 0 or coins_crop.size == 0:
        return None
    if int(upper_crop.max()) < 40 and int(coins_crop.max()) < 40:
        return None

    texts = _text_reader(ocr_fn, scale=2.0, timeout=timeout)([upper_crop, coins_crop])
    if len(texts) != 2:
        return None

    from towerpilot import run_rules

    parsed = run_rules.parse_end_stats(texts[0], texts[1])
    if (
        parsed["wave"] is None
        and parsed["tier"] is None
        and parsed["killed_by"] is None
        and parsed["total_coins_raw"] is None
    ):
        return None
    return parsed


def detect_end_stats_retry(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.5,
) -> ButtonHit | None:
    """Detect the green RETRY button on a normal GAME STATS modal (requires HOME sibling too)."""
    home_hit = detect_end_stats_home(frame, ocr_fn=ocr_fn, timeout=timeout)
    if home_hit is None or home_hit.retry_rect is None:
        return None
    x, y, w, h = home_hit.retry_rect
    return ButtonHit(
        rect=(x, y, w, h),
        center=(x + w // 2, y + h // 2),
        label="RETRY",
        screen="game_stats",
        retry_rect=home_hit.retry_rect,
    )


def detect_home_battle(
    frame: np.ndarray,
    *,
    allow_resume: bool = False,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    timeout: float = 2.5,
) -> ButtonHit | None:
    """Detect the Home screen BATTLE (or optionally RESUME) button via triple-anchored OCR.

    Requires:
    - Not in an active battle (side-menu toggle not visible)
    - Top header reads BATTLE (not TOURNAMENT)
    - Center difficulty region reads DIFFICULTY or TIER
    - Lower button region reads BATTLE (or RESUME when `allow_resume=True`), never TOURNAMENT
    """
    if frame is None or frame.ndim != 3:
        return None
    if menu_toggle_visible(frame):
        return None

    hdr_rect = scale_rect(REF_HOME_HEADER, frame.shape)
    diff_rect = scale_rect(REF_HOME_DIFFICULTY, frame.shape)
    btn_rect = scale_rect(REF_HOME_BATTLE_BTN, frame.shape)
    crops = [frame[y : y + h, x : x + w] for x, y, w, h in (hdr_rect, diff_rect, btn_rect)]
    if any(c.size == 0 for c in crops):
        return None

    texts = _text_reader(ocr_fn, scale=2.0, timeout=timeout)(crops)
    if len(texts) != 3:
        return None

    hdr_text, diff_text, btn_text = (t.upper() for t in texts)
    if "TOURNAMENT" in hdr_text or "TOURNAMENT" in btn_text:
        return None
    if not re.search(r"\bBATTLE\b", hdr_text):
        return None
    if not (re.search(r"\bDIFFICULTY\b", diff_text) or re.search(r"\bTIER\b", diff_text)):
        return None

    is_resume = bool(re.search(r"\bRESUME\b", btn_text))
    is_battle = bool(re.search(r"\bBATTLE\b", btn_text))
    if is_resume:
        if not allow_resume:
            return None
        label = "RESUME"
    elif is_battle:
        label = "BATTLE"
    else:
        return None

    bx, by, bw, bh = btn_rect
    return ButtonHit(
        rect=btn_rect,
        center=(bx + bw // 2, by + bh // 2),
        label=label,
        screen="home",
        tier=parse_tier_from_text(texts[1]),
    )
