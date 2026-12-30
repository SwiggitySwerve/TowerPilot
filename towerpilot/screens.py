"""Stateless screen classifier, safety fence, and declarative menu navigation graph.

Zero-template OCR + HSV screen identification for off-battle menu screens
(`game_stats`, `home`, `cards`, `modules`) plus live `battle` detection and
fail-closed `unknown` handling for promo/unrecognized overlays.
"""
from __future__ import annotations

import re
import unicodedata
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from towerpilot import detectors, ocr

REF_W = detectors.REF_W
REF_H = detectors.REF_H

# Reference 1080x2560 layout regions (x, y, w, h)
REF_SCREEN_HEADER = (10, 85, 620, 110)
# End-of-tournament "TOURNAMENT STATS" dialog (shown over the battle after the run is over): its title and OK button
REF_TOURNEY_STATS_TITLE = (140, 650, 800, 100)
REF_TOURNEY_STATS_OK = (384, 1719, 312, 154)
_TOURNEY_STATS_TITLE_RE = re.compile(r"^\s*TOURNAMENT\s+STATS\s*$", re.IGNORECASE)
_TOURNEY_STATS_OK_RE = re.compile(r"^\s*[O0]K\s*$", re.IGNORECASE)
# The Tournament leaderboard opened from Home (an entered tournament) or after TOURNAMENT STATS. Its BATTLE (a further
# ticket) is read only to refuse an offer over it, never a target.
_TOURNEY_BOARD_HDR_RE = re.compile(r"^\s*TOURNAMENT\s*$", re.IGNORECASE)
REF_TOURNEY_BOARD_BODY = (0, 200, 1080, 2180)  # everything between the header and the return bar
REF_TOURNEY_BOARD_LIST = (0, 200, 1080, 1660)  # the rank list, above the prize panel (whose "Gems 230" is a prize)
REF_TOURNEY_BOARD_FOOT = (0, 2090, 1080, 290)  # below the prize panel: the ticket BATTLE button and "Time left to join"
REF_TOURNEY_BOARD_BATTLE = (290, 2109, 510, 140)
# Entering from Home (live 2026-12-05): the trophy may first show a free ticket reveal (SKIP / 1 TICKET / CLAIM), then
# the pre-join screen (THE TOURNAMENT, a First Prize panel, BATTLE, "Time left to join"; no rank list, no Tournament
# ID). Its BATTLE opens the TOURNAMENT HEAT dialog, whose own BATTLE spends the ticket and starts the run.
REF_TOURNEY_TICKET_SKIP = (780, 330, 236, 86)  # the reveal's SKIP button (never a target)
REF_TOURNEY_TICKET_PRIZE = (60, 1370, 960, 180)  # "1 TICKET", below the ticket icon
REF_TOURNEY_TICKET_CLAIM = (265, 1882, 550, 166)  # the CLAIM button (the tap rect)
REF_TOURNEY_TICKET_CLAIM_LABEL = (300, 1910, 480, 110)  # its label, read inside the button
_TOURNEY_TICKET_PRIZE_RE = re.compile(r"^\s*1\s+TICKET\s*$", re.IGNORECASE)
_TOURNEY_TICKET_WORDS = ["1", "CLAIM", "SKIP", "TICKET"]  # the whole frame reads these and nothing else
REF_TOURNEY_JOIN_TITLE = (150, 225, 780, 110)  # "THE TOURNAMENT", right of the side icons
REF_TOURNEY_JOIN_PRIZE = (230, 1180, 620, 445)  # the First Prize panel
REF_TOURNEY_JOIN_BATTLE = (292, 2102, 499, 179)
_TOURNEY_JOIN_TITLE_RE = re.compile(r"^\s*THE\s+TOURNAMENT\s*$", re.IGNORECASE)
_TOURNEY_JOIN_TEXT_RE = re.compile(r"\bJOIN\s+A\s+TOURNAMENT\b", re.IGNORECASE)
_TOURNEY_JOIN_PRIZE_RE = re.compile(r"^FIRST PRIZE GEMS \d+ STONES \d+ VIEW A[A-Z]{2} (?:P?R)?IZES$")
_TOURNEY_LEADERBOARD_TEXT_RE = re.compile(r"\bRANK\b|\bWAVE\b|\bTOURNAMENT\s+ID\b|\bCURRENT\s+PRIZE\b", re.IGNORECASE)
REF_TOURNEY_HEAT_TITLE = (150, 465, 780, 90)  # "TOURNAMENT HEAT", between the dialog's info icon and its X
REF_TOURNEY_HEAT_TABS = (80, 715, 980, 145)  # the Heat and Overheat tabs
REF_TOURNEY_HEAT_BATTLE = (292, 2010, 499, 181)  # below the dialog
_TOURNEY_HEAT_TITLE_RE = re.compile(r"^\s*TOURNAMENT\s+HEAT\s*$", re.IGNORECASE)
_TOURNEY_JOIN_TIMER_RE = re.compile(r"\bTIME\s+LEFT\s+TO\s+JOIN\b", re.IGNORECASE)
# The board's footer, live: "BATTLE Time left to join: 16h 29m Tournament ID: FEEHFIEUCHVTSFDR"
_TOURNEY_JOIN_LEFT_RE = re.compile(
    r"\bTIME\s+LEFT\s+TO\s+JOIN\s*:?\s*(?:(\d+)\s*d)?\s*(?:(\d+)\s*h)?\s*(?:(\d+)\s*m)?", re.IGNORECASE
)
_TOURNEY_ID_RE = re.compile(r"\bTOURNAMENT\s+ID\s*:?\s*([A-Z0-9]{8,})\b", re.IGNORECASE)


def tournament_join_facts(foot: str) -> dict[str, Any]:
    """The board footer's tournament id and seconds left to join, each None when not read."""
    m_id = _TOURNEY_ID_RE.search(foot or "")
    m_left = _TOURNEY_JOIN_LEFT_RE.search(foot or "")
    left = None
    if m_left and any(m_left.groups()):
        d, h, mins = (int(g) if g else 0 for g in m_left.groups())
        left = (d * 24 + h) * 3600 + mins * 60
    return {"tournament_id": m_id.group(1).upper() if m_id else None, "join_left_sec": left}
_TOURNEY_NEXT_TIMER_RE = re.compile(r"\bNEXT\s+IN\b", re.IGNORECASE)
# The prize panel, read column by column (OCR runs adjacent columns together): each must read exactly as itself
REF_TOURNEY_PRIZE_CURRENT = (40, 1860, 380, 230)
REF_TOURNEY_PRIZE_NEXT = (420, 1860, 370, 230)
REF_TOURNEY_PRIZE_BUTTON = (790, 1860, 290, 230)  # "View all prizes"
_TOURNEY_PRIZE_COLUMN_RE = r"^{} PRIZE RANK \d+(?: ?- ?\d+)? GEMS \d+ STONES \d+$"
_TOURNEY_PRIZE_PATTERNS = (
    re.compile(_TOURNEY_PRIZE_COLUMN_RE.format("CURRENT")),
    re.compile(_TOURNEY_PRIZE_COLUMN_RE.format("NEXT")),
    # The button's text wraps, so "prizes" may lose its first letters; "all" may read "att" or "ali" (letters only)
    re.compile(r"^VIEW A[A-Z]{2} (?:P?R)?IZES$"),
)
_TOURNEY_PRIZE_REGIONS = (REF_TOURNEY_PRIZE_CURRENT, REF_TOURNEY_PRIZE_NEXT, REF_TOURNEY_PRIZE_BUTTON)
_TOURNEY_TOP_PRIZE_RE = re.compile(r"^CURRENT PRIZE RANK 1 GEMS \d+ STONES \d+$")  # rank 1: no Next Prize column
# ...and in the raw read "Rank 1" right before "Gems": a split "Rank 1 l" (10 / 11) is not rank 1
_TOURNEY_TOP_RANK_RAW_RE = re.compile(r"\bRANK\s+1\s+GEMS\b", re.IGNORECASE)
# A finished tournament's prize screen (Rule 2 carve-out): its free CLAIM button, where the ticket BATTLE sits on the
# open board (frame measured on the 2026-12-02 reference: x 285-794, y 2085-2249 with its glow). Its label is read in
# the REF_TOURNEY_BOARD_BATTLE crop, which lies on the button.
REF_TOURNEY_PRIZE_CLAIM = (290, 2090, 500, 155)
_TOURNEY_CLAIM_RE = re.compile(r"\bC[LI1]A[IL1]M\b", re.IGNORECASE)
_TOURNEY_CLAIM_LABEL_RE = re.compile(r"^\s*C[LI1]A[IL1]M\s*$", re.IGNORECASE)
_TOURNEY_FINISHED_RANK_RE = re.compile(r"\bYOU\s+FINISHED\s+RANK\s+(\d{1,3})\b", re.IGNORECASE)
# The prize screen's foot: its CLAIM and the "Tournament ID: <id>" line, nothing else (punctuation and stray marks
# dropped first: OCR read the colon as "\x07.")
_TOURNEY_PRIZE_FOOT_RE = re.compile(r"^C[LI1]A[IL1]M TOURNAMENT [I1L]D ([A-Z0-9]{6,})$")
# Never on a prize screen: the open board's entry controls (read in the body), or a price in any currency (read in
# any crop): a currency sign (Unicode category Sc), a currency code beside an amount, or an amount with two decimals
_TOURNEY_PRIZE_REFUSED_RE = re.compile(r"\bBATTLE\b|\bTIME\s+LEFT\b", re.IGNORECASE)
# ISO 4217 codes, as a price shows them: upper case, a space from its whole amount ("AED 5", "5 KWD"). A mixed-case
# player name ("Bob 450", "Try2Win") is no price; an all-caps one that is a code ("BOB 450") only means hold.
_CURRENCY_CODES = (
    "AED AFN ALL AMD ANG AOA ARS AUD AWG AZN BAM BBD BDT BGN BHD BIF BMD BND BOB BRL BSD BTN BWP BYN BZD CAD CDF CHF "
    "CLP CNY COP CRC CUP CVE CZK DJF DKK DOP DZD EGP ERN ETB EUR FJD FKP GBP GEL GHS GIP GMD GNF GTQ GYD HKD HNL HTG "
    "HUF IDR ILS INR IQD IRR ISK JMD JOD JPY KES KGS KHR KMF KPW KRW KWD KYD KZT LAK LBP LKR LRD LSL LYD MAD MDL MGA "
    "MKD MMK MNT MOP MRU MUR MVR MWK MXN MYR MZN NAD NGN NIO NOK NPR NZD OMR PAB PEN PGK PHP PKR PLN PYG QAR RON RSD "
    "RUB RWF SAR SBD SCR SDG SEK SGD SHP SLE SOS SRD SSP STN SVC SYP SZL THB TJS TMT TND TOP TRY TTD TWD TZS UAH UGX "
    "USD UYU UZS VES VND VUV WST XAF XCD XCG XOF XPF YER ZAR ZMW ZWG ZWL"
).split()
_AMOUNT = r"\d+(?:[.,]\d+)?"
_CODE = "(?:" + "|".join(_CURRENCY_CODES) + ")"
_CURRENCY_AMOUNT_RE = re.compile(
    rf"(?<![A-Za-z0-9]){_CODE}\s+{_AMOUNT}(?![A-Za-z0-9])|(?<![A-Za-z0-9.,]){_AMOUNT}\s+{_CODE}(?![A-Za-z0-9])"
)


def has_currency_price(text: str) -> bool:
    """A currency symbol or an amount with its currency code. Bare decimals also occur in run statistics."""
    return any(unicodedata.category(ch) == "Sc" for ch in text or "") or bool(_CURRENCY_AMOUNT_RE.search(text or ""))


def _has_price(text: str) -> bool:
    return has_currency_price(text) or bool(re.search(r"\d[.,]\d{2}\b", text or ""))
# Text the leaderboard never shows: a dialog over it, even read partly ("T1CKET", "CANCEL 50 Gems")
_TOURNEY_BOARD_OBSTRUCTED_RE = re.compile(
    r"T[I1l|!]CKET|\bGET\s+ANOTHER\b|\bCANCEL\b|\bBUY\b|\bOFFER\b|\bPURCHASE\b|\bPRICE\b|\$\s*\d", re.IGNORECASE
)
_TOURNEY_NUM_GEMS_RE = re.compile(r"\b\d[\d,.]*\s*GEMS?\b", re.IGNORECASE)  # "50 Gems" is always a price, never a prize
_GEMS_WORD_RE = re.compile(r"\bGEMS?\b", re.IGNORECASE)
_TOURNEY_GEM_PRICE_PHRASE_RE = re.compile(r"\bGEMS?\s+\d[\d,.]*", re.IGNORECASE)  # a prize column's "Gems 230"
# Bottom "Tap To Return To Game" bar shown only on in-battle side-menu overlays (Cards, Modules, ...)
REF_BATTLE_RETURN_BAR = (170, 2390, 740, 120)
_RETURN_TO_GAME_RE = re.compile(r"\bRETURN\b|\bTO\s+GAME\b", re.IGNORECASE)  # partial reads count
REF_HOME_DIFFICULTY_PANEL = (240, 1240, 600, 300)
REF_HOME_TIER_PREV = (365, 1367, 51, 66)
REF_HOME_TIER_NEXT = (664, 1367, 51, 66)
REF_HOME_LEFT_RAIL = (10, 215, 230, 1285)
REF_HOME_MISSIONS_ROI = (860, 140, 220, 190)  # top-right "MISSIONS n/8" button (opens Daily Missions)
# Home right-rail bottom icon (clock-with-list, opens Battle History; live 2026-12-08: white frame x 984-1061,
# y 774-850, pitch 97px below Mail at y 676-755). Slot crop adds 5px margin on each side so +-4px UI shift keeps
# the white border inside the glyph matcher while staying clear of Mail above.
REF_HOME_HISTORY = (983, 773, 79, 79)
REF_HOME_HISTORY_SLOT = (978, 768, 89, 89)
REF_HOME_DEFAULT_TROPHY = (48, 344, 149, 149)

REF_NAV_HOME = (15, 2420, 140, 100)
REF_NAV_CARDS = (378, 2420, 140, 100)
REF_NAV_MODULES = (560, 2420, 140, 100)

REF_CARDS_ACTIVE_HDR = (300, 475, 480, 100)
REF_CARDS_INVENTORY_HDR = (300, 940, 480, 100)
REF_CARDS_PRESET_BAND = (0, 360, 1080, 115)
REF_CARDS_DEFAULT_PILLS: tuple[tuple[int, int, int, int], ...] = (
    (21, 382, 194, 77), (235, 385, 188, 72), (446, 385, 188, 72), (657, 385, 188, 72), (868, 385, 188, 72),
)

REF_MODULES_SUBTABS = (20, 985, 1040, 100)
REF_MODULES_PRESET_BAND = (0, 190, 1080, 110)
REF_MODULES_DEFAULT_PILLS: tuple[tuple[int, int, int, int], ...] = (
    (41, 209, 490, 77), (551, 212, 485, 72),
)

REF_STATS_DEFAULT_RETRY = (77, 1663, 447, 148)
REF_STATS_DEFAULT_HOME = (556, 1663, 448, 148)

# Hard denylist patterns: no menu target may ever carry these labels (Rule 2).
DENYLIST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\$\s*\d"),
    re.compile(r"\b\d+\s*gems?\b", re.IGNORECASE),
    re.compile(r"\bBUY\b", re.IGNORECASE),
    re.compile(r"\bMERGE\b", re.IGNORECASE),
    re.compile(r"\bSHATTER\b", re.IGNORECASE),
    re.compile(r"\bCLAIM\b", re.IGNORECASE),
    re.compile(r"\bDISSONANT\b", re.IGNORECASE),
    re.compile(r"\bEXIT\s+BATTLE\b", re.IGNORECASE),
    re.compile(r"\bEND\s+ROUND\b", re.IGNORECASE),
    re.compile(r"\bSURRENDER\b", re.IGNORECASE),
    re.compile(r"\bQUIT\b", re.IGNORECASE),
)

_PROMO_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(EVENT\s+BOOST|SPECIAL\s+OFFER|LIMITED\s+OFFER|GET\s+ANOTHER\s+TICKET)\b", re.IGNORECASE),
    re.compile(r"\$\s*\d"),
)
# Wording only a promo or offer dialog carries, never an Event / Guild / Daily Missions screen's own panel (which
# legitimately shows "EVENT BOOST", a "$14.99" price and CLAIM buttons): a modal over that screen
_MODAL_OFFER_RE = re.compile(r"\b(SPECIAL\s+OFFER|LIMITED\s+OFFER|SUPERCHARGE|GET\s+ANOTHER\s+TICKET)\b", re.IGNORECASE)
_HIGHEST_WAVE_RE = re.compile(r"HIGHEST\s+WAVE\s*[:#-]?\s*([\d,]+)", re.IGNORECASE)
_PRESET_NUM_RE = re.compile(r"\bPRESET\s*(\d{1,2})\b", re.IGNORECASE)


@dataclass(frozen=True)
class Target:
    """Allowlisted, safety-fenced tap target on an identified off-battle screen."""

    name: str
    rect: tuple[int, int, int, int]
    label: str
    expects: tuple[str, ...]
    inset_px: int = 16
    label_box: tuple[int, int, int, int] | None = None  # where `label` was read, when it must sit on the target

    @property
    def center(self) -> tuple[int, int]:
        x, y, w, h = self.rect
        return (x + w // 2, y + h // 2)


@dataclass(frozen=True)
class Screen:
    """Identified screen state, extracted facts, and validated tap targets."""

    name: str
    facts: dict[str, Any] = field(default_factory=dict)
    targets: dict[str, Target] = field(default_factory=dict)


@dataclass(frozen=True)
class NavEdge:
    """Directed transition between screens via an allowlisted target name."""

    src: str
    dst: str
    target_name: str


# Declarative navigation graph: `battle` intentionally has ZERO outgoing edges. Tournament entry is not in it: only
# nav's own entry episode taps the trophy and the screens it opens.
NAV_EDGES: tuple[NavEdge, ...] = (
    NavEdge("game_stats", "home", "home"),
    NavEdge("game_stats", "battle", "retry"),
    NavEdge("home", "cards", "nav_cards"),
    NavEdge("home", "modules", "nav_modules"),
    NavEdge("home", "battle", "battle"),
    NavEdge("cards", "home", "nav_home"),
    NavEdge("cards", "modules", "nav_modules"),
    NavEdge("modules", "home", "nav_home"),
    NavEdge("modules", "cards", "nav_cards"),
)


def is_forbidden_label(text: str) -> bool:
    """Return True if `text` matches any spend, surrender, or danger-zone pattern."""
    return bool(text) and any(pat.search(text) is not None for pat in DENYLIST_PATTERNS)


_GEM_PRICE_EITHER_RE = re.compile(r"\bGEMS?\s+\d|\b\d[\d,.]*\s*GEMS?\b", re.IGNORECASE)  # "Gems 50" or "50 Gems"


def has_gem_price(text: str) -> bool:
    return bool(_GEM_PRICE_EITHER_RE.search(text or ""))


def _is_offer_text(text: str) -> bool:
    """Promo, offer or gem-price (either word order) wording."""
    return bool(text) and (
        _MODAL_OFFER_RE.search(text) is not None or _has_promo_text(text) or has_gem_price(text)
    )


def is_refusal_text(text: str) -> bool:
    """Offer, promo, gem price (either word order) or denylisted text: a screen showing it is never tapped by layout."""
    return bool(text) and (is_forbidden_label(text) or _is_offer_text(text))


def stats_dialog_refused(lines: Sequence[tuple[int, int, str]], *, home_y: int, sy: float) -> bool:
    """Check the framed GAME STATS text, including both buttons. Coordinates are relative to the OCR crop."""
    # A record caption sits about 175 px above HOME with its Wave and Boost row underneath.
    # Exempt only that caption's DISSONANT token. A second occurrence, even on a button, still refuses.
    details = " ".join(t for y, _, t in lines if 35 * sy <= home_y - y <= 125 * sy)
    record = bool(re.search(r"\bWAVE\s+\d+\b", details, re.IGNORECASE) and re.search(r"\bBOOST\b", details, re.IGNORECASE))
    checked = []
    for y, _, text in lines:
        if (record and 140 * sy <= home_y - y <= 215 * sy
                and re.fullmatch(r"Best [A-Za-z]+ Dissonant Run!", text.strip(), re.IGNORECASE)):
            text = re.sub(r"\bDissonant\b", "", text, count=1, flags=re.IGNORECASE)
            record = False
        checked.append(text)
    dialog = " ".join(checked)
    return "TOURNAMENT" in dialog.upper() or is_refusal_text(dialog)


def has_modal_offer_text(texts: Sequence[str]) -> bool:
    """True when any text reads like a promo or offer dialog (not an Event / Guild / Daily screen's own panel)."""
    return any(_MODAL_OFFER_RE.search(t or "") is not None for t in texts)


def _has_promo_text(text: str) -> bool:
    return bool(text) and any(pat.search(text) is not None for pat in _PROMO_PATTERNS)


def parse_highest_wave(text: str) -> int | None:
    """Extract the Highest Wave integer from OCR text like 'Highest Wave: 9020'."""
    m = _HIGHEST_WAVE_RE.search(text or "")
    digits = m.group(1).replace(",", "") if m else ""
    return int(digits) if digits.isdigit() else None


# Rule 2 carve-out: the Home rail Ad Gem reads "CLAIM", optionally after its gem count. Any other glyph refuses.
_HOME_AD_GEM_LABEL_RE = re.compile(r"^\s*(?:\d{1,3}\s*)?CLAIM\s*$", re.IGNORECASE)


def validate_home_ad_gem(text: str, rect: tuple[int, int, int, int], frame_shape: tuple[int, ...]) -> bool:
    """The only CLAIM a Home menu tap may hit: an exact label inside the rail's Ad Gem band."""
    if not _HOME_AD_GEM_LABEL_RE.match(text or "") or len(frame_shape) < 2:
        return False
    bx, by, bw, bh = detectors.scale_rect(detectors.REF_HOME_AD_GEM_ROI, frame_shape)
    x, y, w, h = rect
    return w > 0 and h > 0 and bx < x and by < y and x + w < bx + bw and y + h < by + bh


# Home left rail, top to bottom: Tournament, Event, Guild. Each sits above a timer pill; Event and Guild
# both read "Ends in", the Tournament reads "Next in" (or "Ends in" / "Join" while one is open).
_HOME_RAIL_ORDER = ("tournament", "event", "guild")
# Rail pill labels; the Tournament's reads "OPEN" (no timer) while a tournament is open (live 2026-12-02)
_RAIL_TIMER_RE = re.compile(r"^\s*(NEXT\s*IN|ENDS\s*IN|JOIN|OPEN)\b", re.IGNORECASE)
_RAIL_ENDS_IN_RE = re.compile(r"^\s*ENDS\s*IN\b", re.IGNORECASE)
_RAIL_PITCH_PX = 231  # Home rail entry spacing, label to label (live: 375 -> 606 -> 834)
_RAIL_SLOT_TOLERANCE_PX = 60


def home_rail_target(
    lines: Sequence[tuple[int, int, str]],
    entry: str,
    frame_shape: tuple[int, ...],
    trophy_rect: tuple[int, int, int, int] | None,
) -> Target | None:
    """The Home rail Event / Guild entry from OCR lines `(y_top, x_left, text)` in frame coordinates.

    Anchored to the detected Tournament trophy: exactly one timer label under it (the Tournament's), then
    "Ends in" labels below, each in its own slot: Event, then Guild, then any further rail entry (a limited-time
    offer such as the gem x2, live 2026-12-04). Anything else (a missed Tournament label, no Event running, a
    label out of its slot or not "Ends in") is ambiguous and returns None. Never by fixed y: the Home Ad Gem
    pushes the rail down when present. The rect covers the label's pill; callers still `validate_target`.
    """
    idx = _HOME_RAIL_ORDER.index(entry)
    if idx == 0:
        raise ValueError("the Tournament entry is not a rail claim target")
    if trophy_rect is None:
        return None
    rx, ry, rw, rh = detectors.scale_rect(REF_HOME_LEFT_RAIL, frame_shape)
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H
    labels: list[tuple[int, int, str]] = []
    for y, x, t in sorted((int(y), int(x), str(t).strip()) for y, x, t in lines):
        if rx <= x <= rx + rw and ry <= y <= ry + rh and _RAIL_TIMER_RE.match(t):
            if labels and y - labels[-1][0] < int(round(30 * sy)):
                continue  # one pill read as two lines
            labels.append((y, x, t))
    tx, ty, tw, th = trophy_rect
    anchor = [
        lab for lab in labels
        if ty + th - int(round(20 * sy)) <= lab[0] <= ty + th + int(round(140 * sy))
        and tx - int(round(40 * sx)) <= lab[1] <= tx + tw + int(round(40 * sx))
    ]
    if len(anchor) != 1:
        return None
    below = [lab for lab in labels if lab[0] > anchor[0][0]]
    if len(below) < 2 or not all(_RAIL_ENDS_IN_RE.match(t) for _y, _x, t in below):
        return None
    # Each entry in its own slot below the anchor (live: +231 Event, +459 Guild): a missed label never shifts the
    # next one, or a lower rail entry, into its place
    for slot, (ly, _lx, _t) in enumerate(below, start=1):
        if abs(ly - anchor[0][0] - slot * _RAIL_PITCH_PX * sy) > _RAIL_SLOT_TOLERANCE_PX * sy:
            return None
    ly, lx, text = below[idx - 1]
    x = max(rx, lx - int(round(30 * sx)))
    rect = (x, ly - int(round(12 * sy)), int(round(152 * sx)), int(round(74 * sy)))
    return Target(f"rail_{entry}", rect, text, (entry,))


# OCR reads the button's I / O as 1 / 0 at some scales ("Miss10Ns")
_MISSIONS_LABEL_RE = re.compile(r"^\s*M[I1L]SS[I1L][O0]NS\b", re.IGNORECASE)


def home_missions_target(lines: Sequence[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> Target | None:
    """The Home top-right MISSIONS button from OCR lines `(y_top, x_left, text)` in frame coordinates.

    Exactly one "MISSIONS" label inside the button's region, else None. The rect is the button around the
    label (live: label top-left (930, 210), button (913, 195)-(1060, 269)); callers still `validate_target`.
    """
    rx, ry, rw, rh = detectors.scale_rect(REF_HOME_MISSIONS_ROI, frame_shape)
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H
    hits = [
        (int(y), int(x), str(t).strip())
        for y, x, t in lines
        if rx <= int(x) <= rx + rw and ry <= int(y) <= ry + rh and _MISSIONS_LABEL_RE.match(str(t))
    ]
    if len(hits) != 1:
        return None
    ly, lx, text = hits[0]
    rect = (lx - int(round(17 * sx)), ly - int(round(15 * sy)), int(round(147 * sx)), int(round(74 * sy)))
    return Target("home_missions", rect, text, ("daily",))


# Overlays opened from Home (Event / Guild from the left rail, Daily Missions from the MISSIONS button, Battle History
# from the right-rail History icon): the header names the screen, the bottom bar reads exactly "Tap To Return To Game".
# The Store opened from the battle side menu carries the same bar (header "STORE USD"); from Home it is a bottom-bar
# tab with no bar (identify_store_screen).
RAIL_OVERLAY_HEADERS: dict[str, str] = {
    "event": "EVENT",
    "guild": "GUILD",
    "daily": r"DAILY\s+MISSIONS",
    "history": r"BATTLE\s+HISTORY",
    "store": "STORE",
}
# The Cards / Modules routines' in-battle screens (live 2026-12-10 headers "CARDS" / "MODULES"): only their return bar
# is ever a target. Named apart from nav's Home Cards / Modules tabs, which screens.identify and validate_target own.
BATTLE_OVERLAY_HEADERS: dict[str, str] = {
    "battle_cards": "CARDS",
    "battle_modules": "MODULES",
}
_DAILY_CLAIM_LABEL_RE = re.compile(r"^\s*CLAIM\s*$", re.IGNORECASE)
_DAILY_CHEST_LABELS = frozenset({"5", "10", "15", "20", "25", "30", "35"})
_REF_DAILY_CHEST_ROW_Y = (390, 500)  # milestone number band (battle_menu.detect_daily_missions_claimables)


def daily_chest_row_clean(lines: Sequence[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> bool:
    """True when every OCR line in the Weekly Challenge number band reads only milestone numbers: any other
    text there (BUY, a price, a gem count) refuses a Home chest claim."""
    sy = frame_shape[0] / REF_H
    lo, hi = int(round(_REF_DAILY_CHEST_ROW_Y[0] * sy)), int(round(_REF_DAILY_CHEST_ROW_Y[1] * sy))
    return all(
        set(str(t).split()) <= _DAILY_CHEST_LABELS for y, _x, t in lines if lo <= int(y) <= hi and str(t).strip()
    )


def text_in_rect(lines: Sequence[tuple[int, int, str]], rect: tuple[int, int, int, int], frame_shape: tuple[int, ...]) -> bool:
    """True when any OCR line's estimated box overlaps `rect` (a chest box carries no text of its own)."""
    rx, ry, rw, rh = rect
    for y, x, t in lines:
        if not str(t).strip():
            continue
        bx, by, bw, bh = ocr_label_box(int(y), int(x), str(t).strip(), frame_shape)
        if bx < rx + rw and rx < bx + bw and by < ry + rh and ry < by + bh:
            return True
    return False
_RETURN_BAR_LABEL_RE = re.compile(r"^\s*TAP\s+TO\s+RETURN\s+TO\s+GAME\s*$", re.IGNORECASE)
# "CLAIM 10" + medal icon, which OCR reads as nothing, a symbol, an extra 0 ("CLAIM 100"), or a letter ("CLAIM 20 a")
EVENT_CLAIM_LABEL_RE = re.compile(r"^\s*CLAIM(?:\s*\d{1,4}(?:\s+[A-Z]{1,2}|\s*\W{1,2})?)?\s*$", re.IGNORECASE)
_GUILD_CHEST_LABELS = frozenset({"100", "250", "500", "750"})

# The Event screen's FREE RELICS track (ref px, live 2026-12-10): a claimable free relic's small CLAIM box in its row
# (label read at (374, 458), box x 352-486, y 439-499), left of nothing but relic art; the relic info box's OK button
# (label read at (510, 1543), "0K"), the box's one button
REF_EVT_RELIC_ROW_Y = (400, 560)
REF_EVT_RELIC_CLAIM_X = (300, 900)
REF_EVT_RELIC_OK = (370, 1500, 340, 110)
EVENT_RELIC_OK_RE = re.compile(r"^\s*[O0]K\s*$", re.IGNORECASE)


def event_relic_claim_rect(ly: int, lx: int, frame_shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    """The free relic's CLAIM box around its label read at (lx, ly): 20 px left of it, 18 above, 130 x 58."""
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H
    return (int(round(lx - 20 * sx)), int(round(ly - 18 * sy)), int(round(130 * sx)), int(round(58 * sy)))


def ocr_label_box(ly: int, lx: int, text: str, frame_shape: tuple[int, ...]) -> tuple[int, int, int, int]:
    """Box of a positioned OCR line: OCR gives its top-left; width and height are estimated from the text.

    ~26px per glyph and ~40px cap height at 1080x2560 (live "CLAIM 20" + medal icon spans ~250px).
    """
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H
    return (int(lx), int(ly), int(round(len((text or "").strip()) * 26 * sx)), int(round(40 * sy)))


def box_inside(box: tuple[int, int, int, int] | None, rect: tuple[int, int, int, int]) -> bool:
    if box is None:
        return False
    bx, by, bw, bh = box
    x, y, w, h = rect
    return x <= bx and y <= by and bx + bw <= x + w and by + bh <= y + h


def event_claim_tap_rect(
    button: tuple[int, int, int, int], lane: tuple[int, int, int, int]
) -> tuple[int, int, int, int] | None:
    """Home-entry Event claim tap area: the detected CLAIM button (with its border) within the lane's columns,
    so the tap stays on the button and left of the Event Boost price column. None when they do not meet."""
    x0, x1 = max(button[0], lane[0]), min(button[0] + button[2], lane[0] + lane[2])
    return (x0, button[1], x1 - x0, button[3]) if x1 > x0 else None


def only_label_on(
    lines: Sequence[tuple[int, int, str]],
    label_line: tuple[int, int, str],
    rect: tuple[int, int, int, int],
    frame_shape: tuple[int, ...],
) -> bool:
    """True when no OCR line but the CLAIM label itself overlaps `rect` (the detected button): any other text
    there (BUY, a price, an amount, a split-off piece) refuses the claim."""
    ly, lx, _text = label_line
    return not text_in_rect([ln for ln in lines if (int(ln[0]), int(ln[1])) != (int(ly), int(lx))], rect, frame_shape)


def is_return_bar_label(text: str) -> bool:
    return bool(_RETURN_BAR_LABEL_RE.match(text or ""))


def identify_rail_overlay(header_text: str, bar_text: str) -> str | None:
    """'event' / 'guild' / 'daily' / 'history' / 'store' / 'battle_cards' / 'battle_modules' when the header names exactly
    one and the bar reads the full return label."""
    if not is_return_bar_label(bar_text) or is_forbidden_label(header_text) or _has_promo_text(header_text):
        return None
    headers = {**RAIL_OVERLAY_HEADERS, **BATTLE_OVERLAY_HEADERS}
    hits = [name for name, tok in headers.items() if re.search(rf"\b{tok}\b", header_text or "", re.IGNORECASE)]
    return hits[0] if len(hits) == 1 else None


# --- Store: the free daily gem gift (Rule 2 carve-out; the only Store taps) -------------------------------------
# The Store Gift routine's detectors live in routines/store.py; these are the validators its taps must pass.
# Live 1080x2560 (2026-12-01): the gift's CLAIM REWARDS button spans x 205-445, y 1663-1786 (it moves only vertically
# with its tile); the reveal's CLAIM button about x 265-815, y 1882-2048.
REF_NAV_STORE = (935, 2420, 140, 100)  # Home bottom-bar Store (cart) tab, the mirror of REF_NAV_HOME
REF_STORE_GIFT_BUTTON = (205, 1663, 240, 123)
REF_STORE_REVEAL_CLAIM = (265, 1882, 550, 166)
REF_STORE_CONTENT_Y = (300, 2390)  # below the STORE header, above the bottom bar
_STORE_HEADER_RE = re.compile(r"^\s*STORE\b", re.IGNORECASE)
STORE_CLAIM_RE = re.compile(r"^\s*CLAIM\s*$", re.IGNORECASE)
STORE_CLAIM_REWARDS_RE = re.compile(r"^\s*CLAIM\s+REWARDS\s*$", re.IGNORECASE)


# OCR gives a line's top-left only and ocr_label_box assumes a 40px line, so text taller than that could reach the
# bar from above unseen: the bar is checked this much higher too, i.e. any line topping within 80px of it counts
# (live Store: the nearest text above the bar, '$4.99', tops at y 2293, 97px above the bar's 2390)
_REF_BAR_TEXT_REACH = 40


def return_bar_clear(lines: Sequence[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> bool:
    """True when the only full-frame OCR text touching the battle return bar is its exact label: a price or BUY read
    across the bar (a pack or dialog over it) refuses the Store's way back, though the bar crop alone reads clean."""
    bx, by, bw, bh = detectors.scale_rect(REF_BATTLE_RETURN_BAR, frame_shape)
    reach = int(round(_REF_BAR_TEXT_REACH * frame_shape[0] / REF_H))
    bar = (bx, by - reach, bw, bh + reach)
    return all(is_return_bar_label(str(t)) for y, x, t in lines if str(t).strip() and text_in_rect([(y, x, t)], bar, frame_shape))


def identify_store_screen(header_text: str, bar_text: str, *, battle: bool) -> bool:
    """The Store, by its header crop ("STORE USD"). From the battle it is a rail-style overlay (the full return bar);
    from Home it is a bottom-bar tab with no return bar."""
    if battle:
        return identify_rail_overlay(header_text, bar_text) == "store"
    head = header_text or ""
    if not _STORE_HEADER_RE.match(head) or is_forbidden_label(head) or _has_promo_text(head):
        return False
    return not _RETURN_TO_GAME_RE.search(bar_text or "")


def _validate_store_target(screen_name: str, target: Target, frame_shape: tuple[int, ...]) -> bool:
    """The only Store taps: the gift's CLAIM REWARDS, the reveal's CLAIM, and the way back (the battle Store's return
    bar, the Home Store's Battle tab)."""
    sy = frame_shape[0] / REF_H
    x, y, w, h = target.rect
    label = (target.label or "").strip()
    if screen_name == "store" and target.name == "store_gift":
        bx, _by, bw, bh = detectors.scale_rect(REF_STORE_GIFT_BUTTON, frame_shape)
        return (
            bool(STORE_CLAIM_REWARDS_RE.match(label))
            and box_inside(target.label_box, target.rect)
            and (x, w, h) == (bx, bw, bh)
            and int(round(REF_STORE_CONTENT_Y[0] * sy)) <= y
            and y + h <= int(round(REF_STORE_CONTENT_Y[1] * sy))
        )
    if screen_name == "store" and target.name == "store_return":
        return target.rect == detectors.scale_rect(REF_BATTLE_RETURN_BAR, frame_shape) and is_return_bar_label(label)
    if screen_name == "store" and target.name == "store_nav_battle":
        return target.rect == detectors.scale_rect(REF_NAV_HOME, frame_shape) and label.upper() == "BATTLE"
    if screen_name == "store_reveal" and target.name == "store_reveal_claim":
        return (
            bool(STORE_CLAIM_RE.match(label))
            and target.rect == detectors.scale_rect(REF_STORE_REVEAL_CLAIM, frame_shape)
            and box_inside(target.label_box, target.rect)
        )
    return False


# The paid "Supercharge your rewards!" / EVENT BOOST offer the game opens over Home (live 2026-12-05: it held Run Flow
# until closed by hand). Its one target is the dialog's X, top right; never its price button or anything else on it.
# Home's dimmed "BATTLE" header behind it reads only after a contrast stretch.
REF_EVENT_BOOST_TITLE = (100, 900, 880, 110)  # "Supercharge your rewards!"
REF_EVENT_BOOST_PANEL = (110, 1130, 520, 90)  # the panel heading "EVENT BOOST", left of its relic icons
REF_EVENT_BOOST_X = (911, 828, 80, 80)  # the X button (the tap rect); its glyph spans about 925-978 x 842-893
_EVENT_BOOST_X_CENTRE = (951, 867)
_EVENT_BOOST_X_ARM_PX = 18  # centre to each arm's sample, along the diagonals
_EVENT_BOOST_X_GAP_PX = 20  # centre to the empty gap between two arms, straight up / down / left / right
_EVENT_BOOST_FRAME_TOP = (150, 806, 750, 11)  # the dialog's white top border, above the title
_EVENT_BOOST_FRAME_RIGHT = (998, 900, 13, 750)  # its right border, below the X
_EVENT_BOOST_TITLE_RE = re.compile(r"^\s*SUPERCHARGE\s+YOUR\s+REWARDS\s*!?\s*$", re.IGNORECASE)
_EVENT_BOOST_PANEL_RE = re.compile(r"^\s*EVENT\s+BOOST\s*$", re.IGNORECASE)
_HOME_HEADER_RE = re.compile(r"^\s*BATTLE\s*$", re.IGNORECASE)


def event_boost_layout(frame: np.ndarray) -> bool:
    """The offer's frame by pixels alone: a white X (four arms, empty between them) at the dialog's top right, under
    its white top border and beside its right border. Cheap: it gates the offer's OCR on every Home read."""
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
        return False
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    white = frame.min(axis=2) > 200
    r = max(2, int(round(4 * min(sx, sy))))

    def share(dx: int, dy: int) -> float:
        x = int(round((_EVENT_BOOST_X_CENTRE[0] + dx) * sx))
        y = int(round((_EVENT_BOOST_X_CENTRE[1] + dy) * sy))
        return float(white[max(0, y - r) : y + r + 1, max(0, x - r) : x + r + 1].mean())

    arm, gap = _EVENT_BOOST_X_ARM_PX, _EVENT_BOOST_X_GAP_PX
    arms = [share(0, 0)] + [share(dx, dy) for dx in (-arm, arm) for dy in (-arm, arm)]
    gaps = [share(0, -gap), share(0, gap), share(-gap, 0), share(gap, 0)]
    if min(arms) < 0.6 or max(gaps) > 0.15:
        return False
    tx, ty, tw, th = detectors.scale_rect(_EVENT_BOOST_FRAME_TOP, frame.shape)
    rx, ry, rw, rh = detectors.scale_rect(_EVENT_BOOST_FRAME_RIGHT, frame.shape)
    top = white[ty : ty + th, tx : tx + tw].any(axis=0)
    right = white[ry : ry + rh, rx : rx + rw].any(axis=1)
    return top.size > 0 and right.size > 0 and float(top.mean()) >= 0.9 and float(right.mean()) >= 0.9


def _identify_event_boost_offer(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The EVENT BOOST offer over Home: its layout, then exactly its title and panel heading and Home's "BATTLE" header
    behind the dim, all read on this frame. Its one target is the X; any other dialog stays unknown."""
    if not event_boost_layout(frame):
        return None
    sr = detectors.scale_rect
    hdr = _stretched(_crop(frame, sr(REF_SCREEN_HEADER, frame.shape)))
    texts = reader([hdr, _crop(frame, sr(REF_EVENT_BOOST_TITLE, frame.shape)), _crop(frame, sr(REF_EVENT_BOOST_PANEL, frame.shape))])
    if len(texts) < 3:
        return None
    header, title, panel = (" ".join(str(t or "").split()) for t in texts[:3])
    if not (_HOME_HEADER_RE.match(header) and _EVENT_BOOST_TITLE_RE.match(title) and _EVENT_BOOST_PANEL_RE.match(panel)):
        return None
    close = Target("close", sr(REF_EVENT_BOOST_X, frame.shape), "X", ("home",))
    if not validate_target("event_boost_offer", close, frame.shape):
        return None
    return Screen("event_boost_offer", {"title": title, "panel": panel}, {"close": close})


# The "UPDATE AVAILABLE" dialog the game opens over Home (live 2026-12-07: it held Run Flow after End Stats -> HOME
# until closed by hand). Its one target is the dialog's white X, top right; never PLAY STORE (which leaves the game)
# or anything else on it. Home's dimmed "BATTLE" header behind it reads only after a contrast stretch.
REF_UPDATE_AVAILABLE_TITLE = (140, 1030, 725, 90)  # "UPDATE AVAILABLE", left of the X
REF_UPDATE_AVAILABLE_BODY = (140, 1125, 800, 155)  # "A new version of the game is available!"
REF_UPDATE_AVAILABLE_BUTTON = (352, 1355, 376, 131)  # the cyan "PLAY STORE" button (never a target)
REF_UPDATE_AVAILABLE_DIALOG = (125, 1005, 830, 550)  # dialog interior, inside its white frame (excludes dimmed Home)
REF_UPDATE_AVAILABLE_X = (866, 1007, 80, 80)  # the X button (the tap rect); its glyph spans 878-933 x 1019-1074
_UPDATE_AVAILABLE_X_CENTRE = (906, 1047)
_DIALOG_X_ARM_PX = 18  # centre to each arm's sample, along the diagonals
_DIALOG_X_GAP_PX = 22  # centre to the empty gap between two arms, straight up / down / left / right
_UPDATE_AVAILABLE_FRAME_TOP = (180, 989, 720, 12)  # the dialog's white top border (y 993-996)
_UPDATE_AVAILABLE_FRAME_BOTTOM = (180, 1559, 720, 12)  # its white bottom border (y 1563-1566)
_UPDATE_AVAILABLE_FRAME_LEFT = (112, 1060, 13, 440)  # its white left border (x 117-119)
_UPDATE_AVAILABLE_FRAME_RIGHT = (955, 1085, 13, 415)  # its white right border, below the X (x 960-962)
_UPDATE_AVAILABLE_TITLE_RE = re.compile(r"^\s*UPDATE\s+AVAILABLE\s*$", re.IGNORECASE)
_UPDATE_AVAILABLE_BODY_RE = re.compile(r"^\s*A\s+NEW\s+VERSION\s+OF\s+THE\s+GAME\s+IS\s+AVAILABLE\s*!?\s*$", re.IGNORECASE)
_UPDATE_AVAILABLE_BUTTON_RE = re.compile(r"^\s*PLAY\s+STORE\s*$", re.IGNORECASE)
_UPDATE_AVAILABLE_DIALOG_RE = re.compile(
    r"^\s*(?:X\s+)?UPDATE\s+AVAILABLE(?:\s+X)?\s+A\s+NEW\s+VERSION\s+OF\s+THE\s+GAME\s+IS\s+AVAILABLE\s*!?\s+PLAY\s+STORE(?:\s+X)?\s*$",
    re.IGNORECASE,
)
_UPDATE_AVAILABLE_REFUSED_RE = re.compile(r"\b(?:BUY|OFFER|PURCHASES?|PRICE|TICKET|GEMS?)\b", re.IGNORECASE)


def _stretched(crop: np.ndarray) -> np.ndarray:
    """A dimmed crop with its contrast stretched, so its text reads."""
    gray = cv2.normalize(cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY), None, 0, 255, cv2.NORM_MINMAX)
    return cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)


def update_available_layout(frame: np.ndarray) -> bool:
    """The update dialog's frame by pixels alone: a white X (four arms, empty between them) at the dialog's top right,
    inside its white four-sided frame. A forced-update variant without an X fails here and stays unknown."""
    return _framed_dialog_layout(
        frame, _UPDATE_AVAILABLE_X_CENTRE,
        rows=(_UPDATE_AVAILABLE_FRAME_TOP, _UPDATE_AVAILABLE_FRAME_BOTTOM),
        cols=(_UPDATE_AVAILABLE_FRAME_LEFT, _UPDATE_AVAILABLE_FRAME_RIGHT),
    )


def _framed_dialog_layout(
    frame: np.ndarray, x_centre: tuple[int, int] | None, *,
    rows: Sequence[tuple[int, int, int, int]], cols: Sequence[tuple[int, int, int, int]],
) -> bool:
    """A white X (four arms, empty between them) centred on `x_centre` (None: a dialog without one), and an unbroken
    white line in each border strip."""
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
        return False
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    r = max(2, int(round(4 * min(sx, sy))))

    def white(x: int, y: int, w: int, h: int) -> np.ndarray:
        # Only the sampled patches: nav checks this on every off-battle tick with Run Flow off
        return frame[max(0, y) : y + h, max(0, x) : x + w].min(axis=2) > 200

    def share(dx: int, dy: int) -> float:
        x = int(round((x_centre[0] + dx) * sx))
        y = int(round((x_centre[1] + dy) * sy))
        return float(white(x - r, y - r, 2 * r + 1, 2 * r + 1).mean())

    if x_centre is not None:
        arm, gap = _DIALOG_X_ARM_PX, _DIALOG_X_GAP_PX
        arms = [share(0, 0)] + [share(dx, dy) for dx in (-arm, arm) for dy in (-arm, arm)]
        gaps = [share(0, -gap), share(0, gap), share(-gap, 0), share(gap, 0)]
        if min(arms) < 0.6 or max(gaps) > 0.15:
            return False
    sr = detectors.scale_rect
    borders = [white(*sr(b, frame.shape)).any(axis=0) for b in rows] + [white(*sr(b, frame.shape)).any(axis=1) for b in cols]
    return all(b.size > 0 and float(b.mean()) >= 0.9 for b in borders)


def _identify_update_popup(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The UPDATE AVAILABLE dialog over Home: its layout (white X + dialog borders), exact title, exact body, PLAY STORE
    inside its own button rect, Home's dimmed BATTLE header (contrast-stretched), and no price/BUY/offer text anywhere in
    the dialog crops (restricted to the dialog so dimmed Home Ad Gem CLAIM behind it never interferes). Its one target is
    the X; any other dialog stays unknown."""
    if not update_available_layout(frame):
        return None
    sr = detectors.scale_rect
    hdr = _stretched(_crop(frame, sr(REF_SCREEN_HEADER, frame.shape)))
    crops = [
        hdr,
        _crop(frame, sr(REF_UPDATE_AVAILABLE_TITLE, frame.shape)),
        _crop(frame, sr(REF_UPDATE_AVAILABLE_BODY, frame.shape)),
        _crop(frame, sr(REF_UPDATE_AVAILABLE_BUTTON, frame.shape)),
        _crop(frame, sr(REF_UPDATE_AVAILABLE_DIALOG, frame.shape)),
        _stretched(_crop(frame, sr(detectors.REF_HOME_BATTLE_BTN, frame.shape))),  # Home's main button, below it
    ]
    texts = reader(crops)
    if len(texts) < 5:
        return None
    header, title, body, button, dialog = (" ".join(str(t or "").split()) for t in texts[:5])
    if any(_has_price(t) or is_refusal_text(t) or _UPDATE_AVAILABLE_REFUSED_RE.search(t) for t in (header, title, body, button, dialog)):
        return None
    if not (
        _HOME_HEADER_RE.match(header)
        and _UPDATE_AVAILABLE_TITLE_RE.match(title)
        and _UPDATE_AVAILABLE_BODY_RE.match(body)
        and _UPDATE_AVAILABLE_BUTTON_RE.match(button)
        and _UPDATE_AVAILABLE_DIALOG_RE.match(dialog)
    ):
        return None
    close = Target("close", sr(REF_UPDATE_AVAILABLE_X, frame.shape), "X", ("home",))
    if not validate_target("update_available", close, frame.shape):
        return None
    # BATTLE: no run is saved behind the dialog. RESUME BATTLE, or unread: the game update never starts
    home_button = " ".join(str(texts[5] or "").split()).upper() if len(texts) > 5 else ""
    return Screen(
        "update_available", {"title": title, "body": body, "button": button, "home_button": home_button}, {"close": close}
    )


# The "Holiday Login Calendar" the game opens over Home (live 2026-12-21: it held Run Flow for 8.5 hours). Rule 2
# carve-out: its free daily CLAIM, then its white X. The EVENT BOOST offer may be waiting under it.
REF_CALENDAR_TITLE = (150, 500, 690, 140)  # "Holiday Login Calendar" on two lines, left of the X
REF_CALENDAR_BODY = (140, 695, 800, 70)  # "Enjoy 7 days of holiday rewards!"
REF_CALENDAR_CLAIM = (376, 1834, 328, 146)  # the green CLAIM button (the tap rect); its border spans 368-711 x 1823-1987
REF_CALENDAR_DIALOG = (125, 495, 830, 1565)  # dialog interior, inside its white frame (excludes dimmed Home)
REF_CALENDAR_X = (850, 520, 80, 80)  # the X button (the tap rect); its glyph spans 863-918 x 533-588
_CALENDAR_X_CENTRE = (890, 560)
_CALENDAR_FRAME_ROWS = ((180, 483, 720, 12), (180, 2064, 720, 12))  # white top (y 488-490) and bottom (y 2069-2071)
_CALENDAR_FRAME_COLS = ((111, 640, 13, 1360), (956, 640, 13, 1360))  # white left (x 116-118) and right (x 961-963)
_CALENDAR_TITLE_RE = re.compile(r"^HOLIDAY LOGIN CALENDAR$", re.IGNORECASE)
_CALENDAR_BODY_RE = re.compile(r"^ENJOY \d+ DAYS OF HOLIDAY REWARDS ?!?$", re.IGNORECASE)
_CALENDAR_REFUSED_RE = re.compile(r"\b(?:BUY|OFFER|PURCHASES?|PRICE|COST|SPEND|UNLOCK)\b", re.IGNORECASE)
CALENDAR_LEAVES_TO = ("home", "event_boost_offer", "update_available", "welcome_back", "free_ticket")


def _identify_holiday_calendar(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The Holiday Login Calendar over Home: its layout, exact title and body, Home's dimmed BATTLE header, and nothing
    priced, offered or denylisted in the dialog. Its targets are the X and, while its button reads exactly CLAIM, that."""
    if not _framed_dialog_layout(frame, _CALENDAR_X_CENTRE, rows=_CALENDAR_FRAME_ROWS, cols=_CALENDAR_FRAME_COLS):
        return None
    sr = detectors.scale_rect
    hdr = _stretched(_crop(frame, sr(REF_SCREEN_HEADER, frame.shape)))
    refs = (REF_CALENDAR_TITLE, REF_CALENDAR_BODY, REF_CALENDAR_CLAIM, REF_CALENDAR_DIALOG)
    texts = reader([hdr, *(_crop(frame, sr(r, frame.shape)) for r in refs)])
    if len(texts) < 5:
        return None
    header, title, body, button, dialog = (" ".join(str(t or "").split()) for t in texts[:5])
    if not (_HOME_HEADER_RE.match(header) and _CALENDAR_TITLE_RE.match(title) and _CALENDAR_BODY_RE.match(body)):
        return None
    # Its own CLAIM and "Claim N more days" are the only denylisted words it may show
    rest = re.sub(r"\bCLAIM(?:ED)?\b", " ", f"{button} {dialog}", flags=re.IGNORECASE)
    if _has_price(rest) or is_refusal_text(rest) or _CALENDAR_REFUSED_RE.search(rest):
        return None
    raw = {"close": Target("close", sr(REF_CALENDAR_X, frame.shape), "X", CALENDAR_LEAVES_TO)}
    if button.upper() == "CLAIM":
        raw["claim"] = Target("claim", sr(REF_CALENDAR_CLAIM, frame.shape), "CLAIM",
                              ("holiday_calendar", "calendar_reveal", *CALENDAR_LEAVES_TO))
    return Screen("holiday_calendar", {"title": title}, _filter_targets("holiday_calendar", raw, frame.shape))


# The "WELCOME BACK" dialog over Home when the game starts again on a run it saved (live 2026-12-22, after an emulator
# crash). Its one target is Resume (Crash Auto-Resume); never End run, which ends that run, nor its X.
REF_WELCOME_TITLE = (160, 850, 670, 95)  # "WELCOME BACK", left of the X
REF_WELCOME_BODY = (160, 965, 760, 165)  # "Resume previous round?" over "Resumes Remaining: 25"
REF_WELCOME_RUN = (160, 1190, 520, 160)  # "Tier 11" over "Wave 5586", left of the info icon
REF_WELCOME_END = (230, 1450, 258, 100)  # inside the red "End run" button (never a target)
REF_WELCOME_RESUME = (604, 1450, 236, 100)  # inside the blue "Resume" button (the tap rect); its border is 590-853 x 1435-1564
REF_WELCOME_DIALOG = (155, 820, 770, 820)  # dialog interior, inside its white frame (excludes dimmed Home)
_WELCOME_X_CENTRE = (878, 867)
_WELCOME_FRAME_ROWS = ((180, 803, 720, 12), (180, 1643, 720, 12))  # white top (y 809-810) and bottom (y 1649)
_WELCOME_FRAME_COLS = ((141, 950, 13, 650), (926, 950, 13, 650))  # white left (x 146-148) and right (x 931-933)
_WELCOME_BODY_RE = re.compile(r"^RESUME PREVIOUS ROUND ?\? RESUMES REMAINING ?: ?([1-9]\d*)$", re.IGNORECASE)
_WELCOME_RUN_RE = re.compile(r"^TIER (\d{1,2}) WAVE (\d[\d,]*)$", re.IGNORECASE)
_WELCOME_REFUSED_RE = re.compile(r"\b(?:BUY|OFFER|PURCHASES?|PRICE|COST|SPEND|TICKETS?|GEMS?|STONES?|ADS?)\b", re.IGNORECASE)


def _identify_welcome_back(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The saved run's WELCOME BACK dialog over Home: its layout, exact title, its question with at least one resume
    left, the run it names, each button reading exactly itself in its own place, Home's dimmed BATTLE header, and
    nothing priced, offered or denylisted in the dialog."""
    if not _framed_dialog_layout(frame, _WELCOME_X_CENTRE, rows=_WELCOME_FRAME_ROWS, cols=_WELCOME_FRAME_COLS):
        return None
    sr = detectors.scale_rect
    hdr = _stretched(_crop(frame, sr(REF_SCREEN_HEADER, frame.shape)))
    refs = (REF_WELCOME_TITLE, REF_WELCOME_BODY, REF_WELCOME_RUN, REF_WELCOME_END, REF_WELCOME_RESUME, REF_WELCOME_DIALOG)
    texts = reader([hdr, *(_crop(frame, sr(r, frame.shape)) for r in refs)])
    if len(texts) < 7:
        return None
    header, title, body, run, end, resume, dialog = (" ".join(str(t or "").split()) for t in texts[:7])
    left, saved = _WELCOME_BODY_RE.match(body), _WELCOME_RUN_RE.match(run)
    if not (_HOME_HEADER_RE.match(header) and title.upper() == "WELCOME BACK" and left and saved
            and end.upper() == "END RUN" and resume.upper() == "RESUME"):
        return None
    if _has_price(dialog) or is_refusal_text(dialog) or _WELCOME_REFUSED_RE.search(dialog):
        return None
    target = Target("resume", sr(REF_WELCOME_RESUME, frame.shape), "Resume", ("battle",))
    facts = {"tier": int(saved[1]), "wave": int(saved[2].replace(",", "")), "resumes_left": int(left[1])}
    return Screen("welcome_back", facts, _filter_targets("welcome_back", {"resume": target}, frame.shape))


# The "Free Ticket" dialog the game opens over Home when a new tournament is open (live 2026-12-22: it held Run Flow
# after End Stats -> HOME). It has no X; its one target is CLAIM. The ticket is free, and claiming enters nothing.
REF_FREE_TICKET_DIALOG = (130, 875, 820, 810)  # dialog interior, inside its white frame (excludes dimmed Home)
REF_FREE_TICKET_CLAIM = (370, 1500, 340, 104)  # inside the cyan CLAIM button (the tap rect); it spans 353-726 x 1487-1616
_FREE_TICKET_FRAME_ROWS = ((180, 857, 720, 12), (180, 1691, 720, 12))  # white top (y 861-864) and bottom (y 1695-1698)
_FREE_TICKET_FRAME_COLS = ((112, 900, 13, 750), (955, 900, 13, 750))  # white left (x 117-119) and right (x 960-962)
_FREE_TICKET_DIALOG_RE = re.compile(
    r"^FREE TICKET A NEW TOURNAMENT IS OPEN ?[,.]? TAKE A FREE TICKET TO COMPETE FOR GREAT PRIZES ?[.!]? CLAIM$", re.IGNORECASE
)


def _identify_free_ticket(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The Free Ticket dialog over Home: its white frame, the whole dialog reading exactly its own words (so nothing
    priced, offered or added), exactly CLAIM in its button, and Home's dimmed BATTLE header."""
    if not _framed_dialog_layout(frame, None, rows=_FREE_TICKET_FRAME_ROWS, cols=_FREE_TICKET_FRAME_COLS):
        return None
    sr = detectors.scale_rect
    hdr = _stretched(_crop(frame, sr(REF_SCREEN_HEADER, frame.shape)))
    texts = reader([hdr, *(_crop(frame, sr(r, frame.shape)) for r in (REF_FREE_TICKET_CLAIM, REF_FREE_TICKET_DIALOG))])
    if len(texts) < 3:
        return None
    header, button, dialog = (" ".join(str(t or "").split()) for t in texts[:3])
    if not (_HOME_HEADER_RE.match(header) and button.upper() == "CLAIM" and _FREE_TICKET_DIALOG_RE.match(dialog)):
        return None
    # The reveal the trophy used to open for this ticket may follow, then Home or another popup waiting over it
    claim = Target("claim", sr(REF_FREE_TICKET_CLAIM, frame.shape), "CLAIM",
                   ("tournament_ticket", "holiday_calendar", *(s for s in CALENDAR_LEAVES_TO if s != "free_ticket")))
    return Screen("free_ticket", {}, _filter_targets("free_ticket", {"claim": claim}, frame.shape))


# Info popups the game opens over a live battle when a stray tap lands on its HUD: the coin multiplier opens
# "All Coins Bonuses", an Ultimate Weapon card opens that weapon's info. They carry no price, reward or button,
# and one tap on empty battlefield above the dialog closes either (live, 2026-11-30). Never their X: the open
# side menu's EXIT BATTLE sits right behind the coin popup's X.
BATTLE_INFO_POPUPS = ("coin_bonuses", "uw_info")
REF_INFO_POPUP_FIELD = (220, 380, 160, 120)  # empty battlefield above every known dialog, below the HUD counters
REF_BATTLE_TOP_HUD = (0, 0, 420, 260)  # cash / coins / gems counters, readable through the dim ("$ 125.51B")
_INFO_POPUP_MIN_TITLE_Y = 560  # a dialog title this low leaves the battlefield spot uncovered
_INFO_POPUP_CENTRE_TOL = 120  # a dialog's title and section header are centred on the screen
_COIN_BONUSES_TITLE = "ALL COINS BONUSES"
_COIN_BONUSES_INFO_ROWS = frozenset({"DISSONANT COIN BONUS"})  # info rows the denylist would otherwise flag
# Row labels of All Coins Bonuses (live); at least three must sit under its title in the left column
_COIN_BONUSES_ROWS = frozenset({
    "DISABLE ADS", "STARTER PACK", "EPIC PACK", "ACTIVE CARDS", "MODULES", "DIFFICULTY TIER", "THEMES BONUS",
    "RELICS BONUS", "ENHANCEMENT BONUS", "DISSONANT COIN BONUS", "TOTAL BONUS",
})
_COIN_BONUSES_MIN_ROWS = 3
# The open side menu shows through on the right; only its own captions there count as background
_SIDE_MENU_CAPTIONS = frozenset({"EXIT BATTLE", "END ROUND", "TLE", "TTLE", "ATTLE"})
# Words of another screen or modal: any of them outside the HUD and the side menu means this is not an info popup
_COMPETING_SCREEN_RE = re.compile(
    r"\b(GAME\s+STATS|TOURNAMENT|DAILY\s+MISSIONS|WEEKLY\s+CHALLENGE|GUILD|RETURN\s+TO\s+GAME|HIGHEST\s+WAVE)\b",
    re.IGNORECASE,
)
# ...and a button of another modal or screen, read as a line of its own
_COMPETING_BUTTONS = frozenset({"HOME", "BATTLE", "RETRY", "RESUME", "CANCEL", "CONFIRM", "OK", "YES", "NO", "CLOSE"})
_UW_TITLES = frozenset({
    "DEATH WAVE", "GOLDEN TOWER", "BLACK HOLE", "CHAIN LIGHTNING", "SMART MISSILES",
    "INNER LAND MINES", "POISON SWAMP", "CHRONO FIELD", "SPOTLIGHT",
})


def identify_battle_info_popup(lines: Sequence[tuple[int, int, str]], frame_shape: tuple[int, ...]) -> Screen:
    """A known info popup over the battle with its one close target, from full-frame OCR lines `(y_top, x_left,
    text)`; anything else is "unknown".

    Positive evidence: a centred title (All Coins Bonuses with at least three of its row labels under it in the
    left column, or one Ultimate Weapon name above a centred "Enhancements"). Fails closed on spend, surrender or
    promo text, or another screen's words, anywhere but the HUD counters and the side menu's own captions, and on
    any text in the battlefield spot. `facts["title_box"]` is where the title was read, for a recheck before the tap.
    """
    if len(frame_shape) < 2:
        return Screen("unknown", {}, {})
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H
    hx, hy, hw, hh = detectors.scale_rect(REF_BATTLE_TOP_HUD, frame_shape)
    mx, my, mw, mh = detectors.scale_rect(detectors.REF_SIDE_MENU_COLUMN, frame_shape)
    norm = [(int(y), int(x), " ".join(str(t).split())) for y, x, t in lines if str(t).strip()]
    body = []
    for y, x, t in norm:
        up = t.upper()
        if up in _SIDE_MENU_CAPTIONS:
            if mx <= x < mx + mw and my <= y < my + mh:
                continue  # the open side menu's caption behind the dialog
            return Screen("unknown", {}, {})  # an exit caption (or a piece of one) anywhere else, the HUD included
        if hx <= x < hx + hw and hy <= y < hy + hh:
            continue  # HUD counters through the dim
        if up not in _COIN_BONUSES_INFO_ROWS and (is_forbidden_label(t) or _has_promo_text(t)):
            return Screen("unknown", {}, {})
        if _COMPETING_SCREEN_RE.search(t) or up in _COMPETING_BUTTONS:
            return Screen("unknown", {}, {})
        body.append((y, x, t))
    field_rect = detectors.scale_rect(REF_INFO_POPUP_FIELD, frame_shape)
    if text_in_rect(norm, field_rect, frame_shape):
        return Screen("unknown", {}, {})
    min_title_y = int(round(_INFO_POPUP_MIN_TITLE_Y * sy))
    centre_x, tol = frame_shape[1] / 2.0, _INFO_POPUP_CENTRE_TOL * sx

    def centred(line: tuple[int, int, str]) -> bool:
        bx, _by, bw, _bh = ocr_label_box(line[0], line[1], line[2], frame_shape)
        return abs(bx + bw / 2.0 - centre_x) <= tol

    coin = [ln for ln in body if ln[2].upper() == _COIN_BONUSES_TITLE]
    enh = [ln for ln in body if ln[2].upper() == "ENHANCEMENTS"]
    uw = [ln for ln in body if ln[2].upper() in _UW_TITLES and enh and min_title_y <= ln[0] < enh[0][0]]
    if len(coin) == 1 and not enh and coin[0][0] >= min_title_y and centred(coin[0]):
        title_line = coin[0]
        rows = {t.upper() for y, x, t in body if y > title_line[0] and x < frame_shape[1] / 2.0}
        if len(rows & _COIN_BONUSES_ROWS) < _COIN_BONUSES_MIN_ROWS:
            return Screen("unknown", {}, {})
        name = "coin_bonuses"
    elif len(enh) == 1 and not coin and len(uw) == 1 and centred(uw[0]) and centred(enh[0]):
        title_line, name = uw[0], "uw_info"
    else:
        return Screen("unknown", {}, {})
    title_box = ocr_label_box(title_line[0], title_line[1], title_line[2], frame_shape)
    target = Target("battlefield", field_rect, "battlefield", ("battle",))
    return Screen(name, {"title": title_line[2], "title_box": title_box}, {"close": target})


def _validate_rail_overlay_target(overlay: str, target: Target, frame_shape: tuple[int, ...]) -> bool:
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    sx, sy = fw / REF_W, fh / REF_H
    x, y, w, h = target.rect
    name, label = target.name, (target.label or "").strip()
    if name == "return":
        bx, by, bw, bh = detectors.scale_rect(REF_BATTLE_RETURN_BAR, frame_shape)
        return is_return_bar_label(label) and bx <= x and by <= y and x + w <= bx + bw and y + h <= by + bh
    if overlay == "event" and name == "event_claim":
        # Rule 2 carve-out: an OCR-verified mission CLAIM inside the list, left of the Event Boost price button,
        # whose own label box sits on the button being tapped
        return (
            bool(EVENT_CLAIM_LABEL_RE.match(label))
            and box_inside(target.label_box, target.rect)
            and "$" not in label
            and "GEM" not in label.upper()
            and int(round(380 * sy)) <= y
            and y + h <= int(round(2360 * sy))
            and int(round(150 * sx)) <= x
            and x + w <= int(round(790 * sx))
        )
    if overlay == "event" and name == "relic_claim":
        # Rule 2 carve-out: a FREE RELICS track CLAIM (event.free_relic_claim re-reads its row, labels and the Event
        # Boost heading below it on the tap frame), its box inside the row's columns
        row_lo, row_hi = REF_EVT_RELIC_ROW_Y
        col_lo, col_hi = REF_EVT_RELIC_CLAIM_X
        return (
            label.upper() == "CLAIM"
            and int(round((col_lo - 20) * sx)) <= x
            and x + w <= int(round((col_hi + 110) * sx))
            and int(round((row_lo - 18) * sy)) <= y
            and y + h <= int(round((row_hi + 40) * sy))
        )
    if overlay == "event" and name == "relic_ok":
        # A relic info box's one OK at its fixed place (event.relic_dialog re-reads the box on the tap frame)
        return bool(EVENT_RELIC_OK_RE.match(label)) and target.rect == detectors.scale_rect(REF_EVT_RELIC_OK, frame_shape)
    if overlay == "daily" and name == "daily_claim":
        # Rule 2 carve-out: an OCR-verified Daily Mission CLAIM on its mission card, left of the reroll icons
        return (
            bool(_DAILY_CLAIM_LABEL_RE.match(label))
            and box_inside(target.label_box, target.rect)
            and int(round(120 * sx)) <= x
            and x + w <= int(round(860 * sx))
            and int(round(560 * sy)) <= y
            and y + h <= int(round(2280 * sy))
        )
    if is_forbidden_label(label) or is_forbidden_label(name):
        return False
    if overlay == "daily" and name == "daily_chest":
        # Weekly Challenge milestone chest row, below the header and above the mission cards
        return label in _DAILY_CHEST_LABELS and int(round(280 * sy)) <= y and y + h <= int(round(520 * sy))
    if overlay == "event" and name == "missions_tab":
        return label.upper() == "MISSIONS" and x + w <= int(round(330 * sx)) and int(round(230 * sy)) <= y and y + h <= int(round(400 * sy))
    if overlay == "guild" and name == "members_tab":
        # The tab whose page holds the chests (Guild reopens on the tab it was left on: Chat, live 2026-12-09), far
        # left of the Store tab's fence
        return label.upper() == "MEMBERS" and x + w <= int(round(330 * sx)) and int(round(230 * sy)) <= y and y + h <= int(round(400 * sy))
    if overlay == "guild" and name == "guild_chest":
        # Milestone chest row: below the Leave button and the Members / Guardian / Store tabs
        return label in _GUILD_CHEST_LABELS and int(round(600 * sy)) <= y and y + h <= int(round(880 * sy))
    return False


def validate_target(
    screen_name: str,
    target: Target,
    frame_shape: tuple[int, ...] = (REF_H, REF_W, 3),
) -> bool:
    """Enforce hard label denylist and scaled coordinate safety fences."""
    if screen_name in ("battle", "unknown") or len(frame_shape) < 2:
        return False
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    x, y, w, h = target.rect
    if fh <= 0 or fw <= 0 or w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > fw or y + h > fh:
        return False
    if target.inset_px < 0:
        return False
    if screen_name == "store_reveal" or target.name.startswith("store_"):
        return _validate_store_target(screen_name, target, frame_shape)
    if screen_name in RAIL_OVERLAY_HEADERS or screen_name in BATTLE_OVERLAY_HEADERS:
        return _validate_rail_overlay_target(screen_name, target, frame_shape)
    if screen_name in BATTLE_INFO_POPUPS:
        # The one close target: exactly the empty-battlefield spot above the dialog
        return target.name == "battlefield" and target.rect == detectors.scale_rect(REF_INFO_POPUP_FIELD, frame_shape)
    if screen_name == "tournament_heat_info":
        return target.name == "close" and target.rect == detectors.scale_rect(REF_HEAT_BOX_X, frame_shape)
    if screen_name == "tournament_ticket":
        # Rule 2 carve-out: the free ticket reveal's CLAIM button, its exact label read inside it by identify
        return (
            target.name == "claim" and target.label == "CLAIM"
            and target.rect == detectors.scale_rect(REF_TOURNEY_TICKET_CLAIM, frame_shape)
        )
    if screen_name == "tournament_prize":
        # Rule 2 carve-out: the finished tournament's free prize CLAIM at its fixed place; identify re-reads its label
        # and the whole prize layout around it on the tap frame (_prize_claim_ready)
        return (
            target.name == "claim"
            and bool(_TOURNEY_CLAIM_LABEL_RE.match(target.label or ""))
            and target.rect == detectors.scale_rect(REF_TOURNEY_PRIZE_CLAIM, frame_shape)
            and target.inset_px == 16
            and target.expects == ("tournament_board", "home")
            and min(w, h) >= 4 * target.inset_px
        )
    if screen_name == "event_boost_offer":
        # Rule 2/3 exception: the EVENT BOOST offer's X at its fixed place, nothing else on that dialog
        return (
            target.name == "close" and target.label == "X" and target.expects == ("home",) and target.inset_px == 16
            and target.rect == detectors.scale_rect(REF_EVENT_BOOST_X, frame_shape)
        )
    if screen_name == "update_available":
        # Rule 2/3 exception: the UPDATE AVAILABLE dialog's X at its fixed place, never PLAY STORE or anything else
        return (
            target.name == "close" and target.label == "X" and target.expects == ("home",) and target.inset_px == 16
            and target.rect == detectors.scale_rect(REF_UPDATE_AVAILABLE_X, frame_shape)
        )
    if screen_name == "holiday_calendar":
        # Rule 2 carve-out: the login calendar's free CLAIM and its X, each at its fixed place
        rect = {("claim", "CLAIM"): REF_CALENDAR_CLAIM, ("close", "X"): REF_CALENDAR_X}.get((target.name, target.label))
        return rect is not None and target.inset_px == 16 and target.rect == detectors.scale_rect(rect, frame_shape)
    if screen_name == "welcome_back":
        # The saved run's Resume at its fixed place, never End run or the X
        return (
            target.name == "resume" and target.label == "Resume" and target.expects == ("battle",)
            and target.inset_px == 16 and target.rect == detectors.scale_rect(REF_WELCOME_RESUME, frame_shape)
        )
    if screen_name == "free_ticket":
        # Rule 2 carve-out: the Free Ticket dialog's CLAIM at its fixed place, nothing else on it
        return (
            target.name == "claim" and target.label == "CLAIM" and target.inset_px == 16
            and target.rect == detectors.scale_rect(REF_FREE_TICKET_CLAIM, frame_shape)
        )
    if screen_name == "calendar_reveal":
        # The reveal that CLAIM opened: CLAIM on its button, or the OK / SKIP geometry.reveal_dismiss read
        if target.name != "dismiss" or target.inset_px != 16:
            return False
        if target.label == "CLAIM":
            return target.rect == detectors.scale_rect(REF_STORE_REVEAL_CLAIM, frame_shape)
        return target.label.strip().upper() in ("OK", "0K", "SKIP")
    if is_forbidden_label(target.label) or is_forbidden_label(target.name):
        return False

    sx, sy = fw / REF_W, fh / REF_H
    if screen_name == "home":
        if target.name in ("battle", "resume"):
            return y + h <= int(round(2145 * sy))
        if target.name in ("tier_prev", "tier_next"):
            return int(round(1240 * sy)) <= y and y + h <= int(round(1540 * sy))
        if target.name in ("tournament", "rail_event", "rail_guild"):
            return x + w <= int(round(260 * sx)) and int(round(200 * sy)) <= y and y + h <= int(round(1520 * sy))
        if target.name == "home_missions":
            return (
                bool(_MISSIONS_LABEL_RE.match(target.label or ""))
                and x >= int(round(860 * sx))
                and int(round(140 * sy)) <= y
                and y + h <= int(round(330 * sy))
            )
        if target.name == "home_history":
            return (
                (target.label or "").strip().upper() == "HISTORY"
                and target.rect == detectors.scale_rect(REF_HOME_HISTORY, frame_shape)
                and target.expects == ("history",)
                and target.inset_px == 16
            )
        if target.name == "nav_store":
            # Store Gift entry only (never in the Home screen's own targets, so nav cannot route to the Store)
            return target.rect == detectors.scale_rect(REF_NAV_STORE, frame_shape)
        return target.name in ("nav_cards", "nav_modules") and y >= int(round(2400 * sy))
    if screen_name == "modules":
        if target.name.startswith("preset_"):
            return y >= int(round(190 * sy)) and y + h <= int(round(300 * sy))
        return target.name in ("nav_home", "nav_cards") and y >= int(round(2400 * sy))
    if screen_name == "cards":
        if target.name.startswith("preset_"):
            return y >= int(round(360 * sy)) and y + h <= int(round(475 * sy))
        return target.name in ("nav_home", "nav_modules") and y >= int(round(2400 * sy))
    if screen_name == "game_stats":
        return target.name in ("home", "retry") and y >= int(round(1500 * sy)) and y + h <= int(round(2050 * sy))
    if screen_name == "tournament_stats":
        # The dialog's one button, at its fixed place; its label is re-read on the tap frame by identify
        return target.name == "ok" and target.rect == detectors.scale_rect(REF_TOURNEY_STATS_OK, frame_shape)
    if screen_name in ("tournament_board", "tournament_join") and target.name == "return":
        return target.rect == detectors.scale_rect(REF_BATTLE_RETURN_BAR, frame_shape)
    if (screen_name, target.name) in (("tournament_join", "battle"), ("tournament_heat", "battle")):
        rect, expects = (
            (REF_TOURNEY_JOIN_BATTLE, ("tournament_heat",)) if screen_name == "tournament_join"
            else (REF_TOURNEY_HEAT_BATTLE, ("battle",))
        )
        return (
            target.label == "BATTLE"
            and target.rect == detectors.scale_rect(rect, frame_shape)
            and target.inset_px == 16
            and target.expects == expects
            and min(w, h) >= 4 * target.inset_px
        )
    return False


def _filter_targets(screen_name: str, raw: dict[str, Target], shape: tuple[int, ...]) -> dict[str, Target]:
    return {k: v for k, v in raw.items() if validate_target(screen_name, v, shape)}


def _crop(frame: np.ndarray, rect: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = rect
    return frame[y : y + h, x : x + w]


def _parse_tournament_pill(timer_text: str) -> tuple[bool, str | None]:
    cleaned = " ".join(timer_text.split()).strip()
    if not cleaned:
        return False, None
    upper = cleaned.upper()
    if _TOURNEY_NEXT_TIMER_RE.search(cleaned):
        return False, cleaned
    # Live 2026-12-02: a tournament open for joining reads just "OPEN" (no timer); "ENDS IN" / "JOIN" also mean open
    return upper == "OPEN" or bool(re.search(r"\b(ENDS\s+IN|JOIN)\b", upper)), cleaned


def _build_home_screen(
    frame_shape: tuple[int, ...],
    *,
    btn_label: str,
    btn_rect: tuple[int, int, int, int],
    tier: int | None,
    highest_wave: int | None,
    tournament_open: bool,
    tournament_timer: str | None,
    trophy_rect: tuple[int, int, int, int] | None,
) -> Screen:
    sr = detectors.scale_rect
    btn_key = btn_label.lower()
    raw: dict[str, Target] = {
        btn_key: Target(btn_key, btn_rect, btn_label, ("battle",)),
        "tier_prev": Target("tier_prev", sr(REF_HOME_TIER_PREV, frame_shape), "<", ("home",)),
        "tier_next": Target("tier_next", sr(REF_HOME_TIER_NEXT, frame_shape), ">", ("home",)),
        "nav_cards": Target("nav_cards", sr(REF_NAV_CARDS, frame_shape), "CARDS", ("cards",)),
        "nav_modules": Target("nav_modules", sr(REF_NAV_MODULES, frame_shape), "MODULES", ("modules",)),
    }
    if tournament_open and trophy_rect is not None:
        # the free ticket reveal, the pre-join screen, (already entered) the leaderboard, or a finished one's prize
        raw["tournament"] = Target(
            "tournament", trophy_rect, "TOURNAMENT",
            ("tournament_ticket", "tournament_join", "tournament_board", "tournament_prize"),
        )
    facts = {
        "tier": tier,
        "highest_wave": highest_wave,
        "has_resume": btn_label == "RESUME",
        "tournament_open": tournament_open,
        "tournament_closed": bool(_TOURNEY_NEXT_TIMER_RE.search(tournament_timer or "")),
        "tournament_timer": tournament_timer,
        "trophy_rect": trophy_rect,  # rail anchor for the Event / Guild entries below it
    }
    return Screen("home", facts, _filter_targets("home", raw, frame_shape))


def _build_loadout_screen(
    screen_name: str,
    pills: list[tuple[tuple[int, int, int, int], bool, str]],
    frame_shape: tuple[int, ...],
    *,
    fallback_active: str | None = None,
) -> Screen:
    sr = detectors.scale_rect
    raw: dict[str, Target] = {}
    active_preset: str | None = None
    labels: list[str] = []
    for rect, is_active, raw_label in pills:
        if is_forbidden_label(raw_label):
            continue
        m = _PRESET_NUM_RE.search(raw_label)
        if not m:
            continue
        slot_num = int(m.group(1))
        clean_label = f"Preset {slot_num}"
        tgt = Target(f"preset_{slot_num}", rect, clean_label, (screen_name,))
        if validate_target(screen_name, tgt, frame_shape):
            raw[tgt.name] = tgt
            labels.append(clean_label)
            if is_active and active_preset is None:
                active_preset = clean_label
    raw["nav_home"] = Target("nav_home", sr(REF_NAV_HOME, frame_shape), "HOME", ("home",))
    if screen_name == "cards":
        raw["nav_modules"] = Target("nav_modules", sr(REF_NAV_MODULES, frame_shape), "MODULES", ("modules",))
    else:
        raw["nav_cards"] = Target("nav_cards", sr(REF_NAV_CARDS, frame_shape), "CARDS", ("cards",))
    safe_fallback = fallback_active if fallback_active in labels else None
    facts = {"active_preset": active_preset or safe_fallback, "presets": labels}
    return Screen(screen_name, facts, _filter_targets(screen_name, raw, frame_shape))


def _detect_preset_pills(
    frame: np.ndarray,
    band_ref: tuple[int, int, int, int],
    *,
    min_w_ref: int,
    max_w_ref: int,
    min_h_ref: int = 45,
    max_h_ref: int = 105,
) -> list[tuple[tuple[int, int, int, int], bool]]:
    """Detect green-active / cyan-inactive preset pills inside `band_ref`."""
    bx, by, bw, bh = detectors.scale_rect(band_ref, frame.shape)
    band = frame[by : by + bh, bx : bx + bw]
    if band.size == 0:
        return []
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    min_w, max_w = max(10, int(round(min_w_ref * sx))), int(round(max_w_ref * sx))
    min_h, max_h = max(10, int(round(min_h_ref * sy))), int(round(max_h_ref * sy))
    pad = max(4, int(round(14 * min(sx, sy))))

    hsv = cv2.cvtColor(band, cv2.COLOR_BGR2HSV)
    green = cv2.inRange(hsv, (38, 70, 100), (60, 255, 255))
    cyan = cv2.inRange(hsv, (85, 70, 100), (112, 255, 255))
    border = cv2.bitwise_or(green, cyan)
    contours, hierarchy = cv2.findContours(border, cv2.RETR_CCOMP, cv2.CHAIN_APPROX_SIMPLE)
    if hierarchy is None:
        return []

    candidates: list[tuple[int, int, int, int, bool]] = []
    for idx, contour in enumerate(contours):
        x, y, w, h = cv2.boundingRect(contour)
        if not (min_w <= w <= max_w and min_h <= h <= max_h):
            continue
        is_hole, has_child = hierarchy[0][idx][3] != -1, hierarchy[0][idx][2] != -1
        if not is_hole and has_child:
            continue
        rx0, ry0, rx1, ry1 = max(0, x - pad), max(0, y - pad), min(bw, x + w + pad), min(bh, y + h + pad)
        if is_hole:
            ring = np.full((ry1 - ry0, rx1 - rx0), 255, dtype=np.uint8)
            ring[y - ry0 : y + h - ry0, x - rx0 : x + w - rx0] = 0
            g_cnt = int(np.count_nonzero(green[ry0:ry1, rx0:rx1] & ring))
            c_cnt = int(np.count_nonzero(cyan[ry0:ry1, rx0:rx1] & ring))
        else:
            g_cnt = int(np.count_nonzero(green[ry0:ry1, rx0:rx1]))
            c_cnt = int(np.count_nonzero(cyan[ry0:ry1, rx0:rx1]))
        if g_cnt or c_cnt:
            candidates.append((bx + x, by + y, w, h, g_cnt > c_cnt))

    # Deduplicate nested glow/stroke rings by keeping tightest interior box first.
    candidates.sort(key=lambda item: item[2] * item[3])
    kept: list[tuple[tuple[int, int, int, int], bool]] = []
    for x, y, w, h, is_active in candidates:
        cx, cy = x + w // 2, y + h // 2
        if any(
            (kx <= cx <= kx + kw and ky <= cy <= ky + kh)
            or (x <= kx + kw // 2 <= x + w and y <= ky + kh // 2 <= y + h)
            for (kx, ky, kw, kh), _ in kept
        ):
            continue
        kept.append(((x, y, w, h), is_active))
    kept.sort(key=lambda item: item[0][0])
    return kept


def _detect_home_trophy(
    frame: np.ndarray,
    reader: Callable[[list[np.ndarray]], list[str]],
) -> tuple[tuple[int, int, int, int] | None, bool, str | None]:
    """Locate the left-rail yellow tournament trophy and OCR its timer pill below."""
    rx, ry, rw, rh = detectors.scale_rect(REF_HOME_LEFT_RAIL, frame.shape)
    rail = frame[ry : ry + rh, rx : rx + rw]
    if rail.size == 0:
        return None, False, None
    sx, sy = frame.shape[1] / REF_W, frame.shape[0] / REF_H
    min_w, max_w = int(round(80 * sx)), int(round(210 * sx))
    min_h, max_h = int(round(80 * sy)), int(round(210 * sy))

    hsv = cv2.cvtColor(rail, cv2.COLOR_BGR2HSV)
    yellow = cv2.inRange(hsv, (18, 80, 140), (38, 255, 255))
    k = max(3, int(round(9 * min(sx, sy))) | 1)
    closed = cv2.morphologyEx(yellow, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (k, k)))
    contours, _ = cv2.findContours(closed, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)

    best: tuple[float, tuple[int, int, int, int]] | None = None
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if min_w <= w <= max_w and min_h <= h <= max_h and 0.65 <= w / h <= 1.55:
            area = float(cv2.contourArea(contour))
            if best is None or area > best[0]:
                best = (area, (rx + x, ry + y, w, h))
    if best is None:
        return None, False, None

    tx, ty, tw, th = best[1]
    fh, fw = frame.shape[:2]
    pill = frame[
        min(fh, ty + th + int(round(5 * sy))) : min(fh, ty + th + int(round(125 * sy))),
        max(0, tx - int(round(40 * sx))) : min(fw, tx + tw + int(round(40 * sx))),
    ]
    texts = reader([pill]) if pill.size > 0 else []
    t_open, t_timer = _parse_tournament_pill(texts[0] if texts else "")
    return (tx, ty, tw, th), t_open, t_timer


def identify_from_ocr(
    header_text: str,
    lines: Sequence[Sequence[Any]],
    *,
    frame_shape: tuple[int, int, int] = (REF_H, REF_W, 3),
    active_preset: str | None = None,
    menu_visible: bool = False,
    buttons: dict[str, tuple[int, int, int, int]] | None = None,
) -> Screen:
    """Pure offline screen classifier from scrubbed OCR lines + layout coords."""
    if menu_visible:
        return Screen("battle", {"menu_state": "closed"}, targets={})

    norm = [(int(it[0]), int(it[1]), str(it[2]).strip()) for it in lines if len(it) >= 3 and str(it[2]).strip()]
    btns = buttons or {}
    sr = detectors.scale_rect
    sx, sy = frame_shape[1] / REF_W, frame_shape[0] / REF_H

    # In-battle side-menu overlays (Cards, Modules, ...) share base-screen text; their return bar tells them apart.
    if any(_RETURN_TO_GAME_RE.search(t) for y, _, t in norm if y >= int(round((REF_BATTLE_RETURN_BAR[1] - 20) * sy))):
        return Screen("unknown", {"battle_overlay": True}, {})

    # Overlays first: reject promo/purchase modals before checking base screens.
    mid = [t for y, _, t in norm if int(round(450 * sy)) <= y <= int(round(2050 * sy))]
    if _has_promo_text(header_text) or any(_has_promo_text(t) for t in mid):
        return Screen("unknown", {}, {})

    # End-of-run GAME STATS overlay.
    stats_hdr = f"{header_text} {' '.join(t for y, _, t in norm if int(round(600 * sy)) <= y <= int(round(950 * sy)))}".upper()
    if "GAME STATS" in stats_hdr and "TOURNAMENT" not in stats_hdr:
        band_txt = " ".join(t for y, _, t in norm if y >= int(round(1500 * sy))).upper()
        if ("home" in btns or re.search(r"\bHOME\b", band_txt)) and ("retry" in btns or re.search(r"\bRETRY\b", band_txt)):
            home_rect = tuple(btns["home"]) if "home" in btns else sr(REF_STATS_DEFAULT_HOME, frame_shape)
            retry_rect = tuple(btns["retry"]) if "retry" in btns else sr(REF_STATS_DEFAULT_RETRY, frame_shape)
            full_text = " ".join(t for _, _, t in norm)
            raw = {
                "home": Target("home", home_rect, "HOME", ("home",)),
                "retry": Target("retry", retry_rect, "RETRY", ("battle",)),
            }
            facts = {
                "has_retry": True,
                "tier": detectors.parse_tier_from_text(full_text),
                "highest_wave": parse_highest_wave(full_text),
            }
            return Screen("game_stats", facts, _filter_targets("game_stats", raw, frame_shape))
        return Screen("unknown", {}, {})

    hdr = header_text.strip().upper()
    if not hdr:
        hdr = " ".join(
            t for y, x, t in norm if int(round(80 * sy)) <= y <= int(round(200 * sy)) and x <= int(round(620 * sx))
        ).upper()
    if not hdr or "TOURNAMENT" in hdr:
        return Screen("unknown", {}, {})

    if re.search(r"\bBATTLE\b", hdr):
        diff_txt = " ".join(t for y, _, t in norm if int(round(1200 * sy)) <= y <= int(round(1580 * sy)))
        btn_txt = " ".join(t for y, _, t in norm if int(round(1920 * sy)) <= y <= int(round(2145 * sy))).upper()
        is_resume = bool(re.search(r"\bRESUME\b", btn_txt))
        is_battle = bool(re.search(r"\bBATTLE\b", btn_txt))
        if not re.search(r"\b(DIFFICULTY|TIER)\b", diff_txt, re.IGNORECASE) or not (is_resume or is_battle):
            return Screen("unknown", {}, {})
        trophy_rect = tuple(btns["tournament"]) if "tournament" in btns else sr(REF_HOME_DEFAULT_TROPHY, frame_shape)
        tx, ty, tw, th = trophy_rect
        pill_txt = " ".join(
            t for y, x, t in norm if ty + th <= y <= ty + th + int(round(140 * sy)) and x <= tx + tw + int(round(80 * sx))
        )
        t_open, t_timer = _parse_tournament_pill(pill_txt)
        btn_label = "RESUME" if is_resume else "BATTLE"
        btn_rect = tuple(btns[btn_label.lower()]) if btn_label.lower() in btns else sr(detectors.REF_HOME_BATTLE_BTN, frame_shape)
        return _build_home_screen(
            frame_shape,
            btn_label=btn_label,
            btn_rect=btn_rect,
            tier=detectors.parse_tier_from_text(diff_txt),
            highest_wave=parse_highest_wave(diff_txt),
            tournament_open=t_open,
            tournament_timer=t_timer,
            trophy_rect=trophy_rect,
        )

    for screen_name, hdr_tok, body_y, body_re, default_pills in (
        ("cards", r"\bCARDS\b", 450, r"\b(ACTIVE|INVENTORY)\b", REF_CARDS_DEFAULT_PILLS),
        ("modules", r"\bMODULES\b", 900, r"\b(INVENTORY|MERGE|SHATTER)\b", REF_MODULES_DEFAULT_PILLS),
    ):
        if not re.search(hdr_tok, hdr):
            continue
        body = " ".join(t for y, _, t in norm if y >= int(round(body_y * sy)))
        if not re.search(body_re, body, re.IGNORECASE):
            return Screen("unknown", {}, {})
        pills: list[tuple[tuple[int, int, int, int], bool, str]] = []
        for idx, ref_rect in enumerate(default_pills, start=1):
            rect = tuple(btns[f"preset_{idx}"]) if f"preset_{idx}" in btns else sr(ref_rect, frame_shape)
            rx, ry, rw, rh = rect
            inside = " ".join(t for ly, lx, t in norm if rx <= lx <= rx + rw and ry <= ly <= ry + rh)
            is_act = active_preset is not None and inside.lower() == active_preset.strip().lower()
            pills.append((rect, is_act, inside))
        return _build_loadout_screen(screen_name, pills, frame_shape, fallback_active=active_preset)

    return Screen("unknown", {}, {})


def _identify_tournament_stats(frame: np.ndarray, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The end-of-tournament dialog: exactly "TOURNAMENT STATS" in its title and exactly "OK" on its button."""
    ok_rect = detectors.scale_rect(REF_TOURNEY_STATS_OK, frame.shape)
    texts = reader([_crop(frame, detectors.scale_rect(REF_TOURNEY_STATS_TITLE, frame.shape)), _crop(frame, ok_rect)])
    if len(texts) < 2 or not _TOURNEY_STATS_TITLE_RE.match(texts[0] or "") or not _TOURNEY_STATS_OK_RE.match(texts[1] or ""):
        return None
    raw = {"ok": Target("ok", ok_rect, "OK", ("home", "tournament_board", "tournament_prize"))}
    return Screen("tournament_stats", {}, _filter_targets("tournament_stats", raw, frame.shape))


def _is_prize_panel(columns: Sequence[str]) -> bool:
    """The leaderboard's prize panel and nothing over it: the Current and Next Prize columns each read exactly
    "<CURRENT|NEXT> Prize Rank N[-M] Gems N Stones N" and the button "View all prizes". The top prize (Current Prize
    Rank 1) has no Next Prize column: then, and only then, that column reads empty. One-letter reads of the gem and
    stone icons are dropped first; anything else, such as a "50 Gems" price over a column, fails the match."""
    if len(columns) != len(_TOURNEY_PRIZE_PATTERNS):
        return False
    reads = [" ".join(w for w in (t or "").upper().split() if len(w) > 1 or w.isdigit() or w == "-") for t in columns]
    # The missing column must read nothing at all: no icon letters are dropped for that test (a close X, a "$")
    top_prize = (
        not (columns[1] or "").strip()
        and bool(_TOURNEY_TOP_PRIZE_RE.match(reads[0]))
        and bool(_TOURNEY_TOP_RANK_RAW_RE.search(columns[0] or ""))
    )
    return all(
        (top_prize and i == 1) or pattern.match(read)
        for i, (read, pattern) in enumerate(zip(reads, _TOURNEY_PRIZE_PATTERNS))
    )


def _unexplained_gems(body: str, prizes: list[str]) -> bool:
    """Whether the full-board read shows "Gems" beyond the prize columns' own "Gems N" phrases (a price over it)."""
    rest = body or ""
    for prize in prizes:
        for phrase in _TOURNEY_GEM_PRICE_PHRASE_RE.findall(prize or ""):
            rest = re.sub(re.escape(phrase) + r"(?![\w,.])", " ", rest, count=1)  # never inside "Gems 2450" / "Gems 245O"
    return bool(_GEMS_WORD_RE.search(rest))


def _finished_prize_gem_amount(prizes: Sequence[str]) -> tuple[str, str, int, int, int] | None:
    """Strictly verify the finished-tournament 2-column prize panel; return (rank_gems_stones_row, gem_amount,
    banner_rank, row_low, row_high) or None.

    Requires col 0 to read the finished-prize banner, col 1 to read only header words (Rank/Gems/Stones, zero digits),
    and col 2 to read a single 'N[-M] <gems> <stones>' row with no extra words (so an injected 'Gems 50' in any crop fails).
    """
    if len(prizes) != 3:
        return None
    col0, col1, col2 = ((c or "").strip() for c in prizes)
    banner = re.match(r"^\s*YOUR\s+PRIZE\s+FOR\s+[A-Z]+\s+RANK\s+(\d{1,3})\s+IN\s+THE\s+TOURNAMENT\s*$", col0, re.IGNORECASE)
    if not banner:
        return None
    if re.search(r"\d", col1):
        return None
    hdr_words = [w for w in col1.upper().split() if len(w) > 1]
    if not {"RANK", "GEMS", "STONES"}.issubset(set(hdr_words)):
        return None
    allowed_hdr = {"PRIZE", "RANK", "GEMS", "STONES", "LING", "ING"}
    if not all(w in allowed_hdr for w in hdr_words):
        return None
    m = re.match(r"^\s*((\d{1,3})(?:\s*-\s*(\d{1,3}))?\s+(\d{1,5})\s+\d{1,5})\s*$", col2)
    if not m:
        return None
    return m.group(1), m.group(4), int(banner.group(1)), int(m.group(2)), int(m.group(3) or m.group(2))


def _is_tournament_prize_screen(
    bar: str, body: str, rank_list: str, foot: str, button: str, prizes: Sequence[str]
) -> bool:
    """Finished-tournament rank prize screen ('You finished rank N' + CLAIM, verified prize gems only, zero offers/prices)."""
    if not re.search(r"\b(?:YOU\s+FINISHED\s+RANK|YOUR\s+PRIZE\s+FOR\s+REACHING\s+RANK)\b", body or "", re.IGNORECASE):
        return False
    if not _TOURNEY_CLAIM_RE.search(f"{foot or ''} {button or ''}"):
        return False
    for text in (bar, rank_list, foot, button):
        if _GEMS_WORD_RE.search(text or ""):
            return False
        stripped = _TOURNEY_CLAIM_RE.sub(" ", text or "")
        if is_forbidden_label(stripped):
            return False
    # Number-before-Gems ('50 Gems') is always a price, never the prize table's 'Gems 230' or 'Rank Gems Stones'
    if _TOURNEY_NUM_GEMS_RE.search(body or ""):
        return False
    verified = _finished_prize_gem_amount(prizes)
    if verified is None:
        return False
    row_text, gem_amount, *_ = verified
    rest = body or ""
    # Account for at most ONE verified prize 'Gems' mention: either 'Gems <N>' (column-wise OCR) or the
    # table header 'Rank Gems Stones' when the verified '<rank> <gems> <stones>' row also appears in body.
    gem_phrase = re.compile(rf"(?<!\d\s)(?<!\d)\bGems\s+{re.escape(gem_amount)}(?![\w,.])", re.IGNORECASE)
    if gem_phrase.search(rest):
        rest = gem_phrase.sub(" ", rest, count=1)
    elif re.search(re.escape(row_text) + r"(?![\w,.])", rest):
        rest = re.sub(r"\b(RANK)\s+GEMS\s+(STONES)\b", r"\1 \2", rest, count=1, flags=re.IGNORECASE)
    return not _GEMS_WORD_RE.search(rest)


def _prize_claim_ready(
    bar: str, body: str, rank_list: str, foot: str, button: str, prizes: Sequence[str]
) -> str | None:
    """On a verified prize screen (_is_tournament_prize_screen), its Tournament ID when its CLAIM may be tapped (else
    None): the bar reads exactly
    "Tap To Return To Game", the button exactly CLAIM, the foot only CLAIM and its Tournament ID, and the rank line
    ("You finished rank N"), the prize banner ("...rank N in the tournament") and the prize row ("lo - hi ...") agree,
    with no price or entry control (BATTLE, Time left to join) anywhere on the board."""
    if not is_return_bar_label(bar) or not _TOURNEY_CLAIM_LABEL_RE.match(button or ""):
        return None
    foot_id = _TOURNEY_PRIZE_FOOT_RE.match(" ".join(re.sub(r"[^A-Z0-9]+", " ", (foot or "").upper()).split()))
    if foot_id is None:
        return None
    if _TOURNEY_PRIZE_REFUSED_RE.search(body or "") or any(_has_price(t) for t in (bar, body, rank_list, foot, button, *prizes)):
        return None
    finished = set(_TOURNEY_FINISHED_RANK_RE.findall(body or ""))
    panel = _finished_prize_gem_amount(prizes)
    if len(finished) != 1 or panel is None:
        return None
    rank = int(next(iter(finished)))
    _row, _gems, banner_rank, low, high = panel
    return foot_id.group(1) if banner_rank == rank and low <= rank <= high else None


def _identify_tournament_board(frame: np.ndarray, hdr: str, reader: Callable[[list[np.ndarray]], list[str]]) -> Screen | None:
    """The Tournament leaderboard: header exactly "TOURNAMENT", its bottom bar exactly "Tap To Return To Game", and
    its own text readable top to bottom (the rank list's RANK and WAVE titles; Current Prize, Next Prize unless at the
    top prize, and Time left)
    with nothing over it. A ticket, offer or price over it means hold with no tap: the screen is unknown with the
    `tournament_offer` fact set. A clean finished-tournament prize screen is `tournament_prize`, with its free CLAIM as
    the one target and its `tournament_id` fact when `_prize_claim_ready` (neither otherwise: nav holds).
    The prize panel's own "Gems 230" values are prizes, so each of its columns must read exactly as itself (`_is_prize_panel`)."""
    if not _TOURNEY_BOARD_HDR_RE.match(hdr or ""):
        return None
    bar_rect = detectors.scale_rect(REF_BATTLE_RETURN_BAR, frame.shape)
    sr = detectors.scale_rect
    regions = (REF_TOURNEY_BOARD_BODY, REF_TOURNEY_BOARD_LIST, REF_TOURNEY_BOARD_FOOT, *_TOURNEY_PRIZE_REGIONS,
               REF_TOURNEY_BOARD_BATTLE)
    texts = reader([_crop(frame, bar_rect), *(_crop(frame, sr(r, frame.shape)) for r in regions)])
    if len(texts) < 1 + len(regions):
        return None
    bar, body, rank_list, foot = ((t or "").strip() for t in texts[:4])
    *prizes, button = texts[4:]
    # Offer/promo/price checks run strictly BEFORE prize recognition so a purchase dialog over the prize screen still alerts as an offer.
    board_text = (bar, body, rank_list, foot, *prizes, button)
    if (
        has_modal_offer_text(board_text)
        or any(_has_promo_text(text or "") or _TOURNEY_BOARD_OBSTRUCTED_RE.search(text or "") for text in board_text)
        or any(has_gem_price(text) for text in (bar, rank_list, foot, button))
    ):
        return Screen("unknown", {"tournament_offer": True}, {})
    if _is_tournament_prize_screen(bar, body, rank_list, foot, button, prizes):
        raw, facts = {}, {}
        tournament_id = _prize_claim_ready(bar, body, rank_list, foot, button, prizes)
        if tournament_id is not None:
            claim_rect = sr(REF_TOURNEY_PRIZE_CLAIM, frame.shape)
            raw["claim"] = Target("claim", claim_rect, (button or "").strip(), ("tournament_board", "home"))
            facts["tournament_id"] = tournament_id
        return Screen("tournament_prize", facts, _filter_targets("tournament_prize", raw, frame.shape))
    if (
        any(has_currency_price(text) for text in board_text)
        or any(is_forbidden_label(text) for text in (bar, rank_list, foot, button))
        or _unexplained_gems(body, prizes)
    ):
        return Screen("unknown", {"tournament_offer": True}, {})
    if not is_return_bar_label(bar) or not _is_prize_panel(prizes):  # anything else over the panel: no target
        return None
    anchors = ((rank_list, r"\bRANK\b"), (rank_list, r"\bWAVE\b"), (foot, r"\bTIME\s+LEFT\b"))
    if not all(re.search(pat, txt, re.IGNORECASE) for txt, pat in anchors):
        return None
    raw = {"return": Target("return", bar_rect, "Tap To Return To Game", ("home",))}
    return Screen("tournament_board", tournament_join_facts(foot), _filter_targets("tournament_board", raw, frame.shape))


def _tourney_overlay_text(texts: Sequence[str], *, gems: bool = True) -> bool:
    """A ticket, purchase, offer or denylisted word in any of these reads (a dialog over a tournament screen), or with
    a gem price: "50 Gems" anywhere, and with `gems` "Gems 50" too (reads where no prize amount belongs)."""
    price = _GEM_PRICE_EITHER_RE if gems else _TOURNEY_NUM_GEMS_RE
    return has_modal_offer_text(texts) or any(
        has_currency_price(t) or _has_promo_text(t or "") or _TOURNEY_BOARD_OBSTRUCTED_RE.search(t or "")
        or is_forbidden_label(t or "")
        or price.search(t or "")
        for t in texts
    )


def _identify_tournament_join(
    frame: np.ndarray, hdr: str, title: str, reader: Callable[[list[np.ndarray]], list[str]]
) -> Screen | None:
    """The pre-join Tournament screen: header exactly "TOURNAMENT", title exactly "THE TOURNAMENT", its "Join a
    tournament" text, the First Prize panel reading exactly as itself, the "Time left to join" line and the exact return
    bar, and none of the leaderboard's text. Anything priced or offered over it means hold (`tournament_offer`). BATTLE
    is a target only when read exactly inside its button."""
    if not _TOURNEY_BOARD_HDR_RE.match(hdr or "") or not _TOURNEY_JOIN_TITLE_RE.match(title or ""):
        return None
    sr = detectors.scale_rect
    bar_rect = sr(REF_BATTLE_RETURN_BAR, frame.shape)
    regions = (REF_TOURNEY_BOARD_BODY, REF_TOURNEY_JOIN_PRIZE, REF_TOURNEY_BOARD_FOOT, REF_TOURNEY_JOIN_BATTLE)
    texts = reader([_crop(frame, bar_rect), *(_crop(frame, sr(r, frame.shape)) for r in regions)])
    if len(texts) < 1 + len(regions):
        return None
    bar, body, prize, foot, button = ((t or "").strip() for t in texts[:5])
    if (_tourney_overlay_text((bar, foot, button)) or _tourney_overlay_text((body, prize), gems=False)
            or _unexplained_gems(body, [prize])):
        return Screen("unknown", {"tournament_offer": True}, {})
    prize_words = " ".join(w for w in prize.upper().split() if len(w) > 1 or w.isdigit())
    if (
        not is_return_bar_label(bar)
        or not _TOURNEY_JOIN_PRIZE_RE.match(prize_words)
        or not _TOURNEY_JOIN_TEXT_RE.search(body)
        or _TOURNEY_LEADERBOARD_TEXT_RE.search(body)
        or not _TOURNEY_JOIN_TIMER_RE.search(foot)
    ):
        return None
    facts = tournament_join_facts(foot)
    raw = {"return": Target("return", bar_rect, "Tap To Return To Game", ("home",))}
    if button.upper() == "BATTLE" and facts["join_left_sec"] is not None:
        raw["battle"] = Target("battle", sr(REF_TOURNEY_JOIN_BATTLE, frame.shape), "BATTLE", ("tournament_heat",))
    return Screen("tournament_join", facts, _filter_targets("tournament_join", raw, frame.shape))


def _identify_tournament_heat(
    frame: np.ndarray, title: str, reader: Callable[[list[np.ndarray]], list[str]]
) -> Screen | None:
    """The TOURNAMENT HEAT dialog the pre-join BATTLE opens: its exact title, its Heat and Overheat tabs, nothing
    priced, offered or denylisted anywhere on the frame, and exact BATTLE read inside its button below the dialog."""
    if not _TOURNEY_HEAT_TITLE_RE.match(title or ""):
        return None
    sr = detectors.scale_rect
    texts = reader([_crop(frame, sr(REF_TOURNEY_HEAT_TABS, frame.shape)), _crop(frame, sr(REF_TOURNEY_HEAT_BATTLE, frame.shape)), frame])
    if len(texts) < 3:
        return None
    tabs, button, whole = ((t or "").strip() for t in texts[:3])
    if not whole:
        return None  # the whole frame unread: nothing shows it is free of a price
    # The dialog itself shows no gems and no Store: any such word is a dialog or offer over it
    if _tourney_overlay_text((whole, button)) or _GEMS_WORD_RE.search(whole) or re.search(r"\bSTORE\b", whole, re.I):
        return Screen("unknown", {"tournament_offer": True}, {})
    if sorted(tabs.upper().split()) != ["HEAT", "OVERHEAT"] or button.upper() != "BATTLE":
        return None
    raw = {"battle": Target("battle", sr(REF_TOURNEY_HEAT_BATTLE, frame.shape), "BATTLE", ("battle",))}
    return Screen("tournament_heat", {}, _filter_targets("tournament_heat", raw, frame.shape))


# The same TOURNAMENT HEAT box opened over a tournament battle from the side menu's Heat icon (live 2026-12-30: a Guild
# tap landed on that icon, and the box has no return bar). It only lists the heat levels. Its one target is its X: no
# BATTLE sits below it there, unlike the entry dialog above.
REF_HEAT_BOX_X = (940, 460, 80, 80)  # the X button (the tap rect); its glyph spans 952-1007 x 472-527
_HEAT_BOX_X_CENTRE = (980, 500)
_HEAT_BOX_FRAME_ROWS = ((100, 430, 850, 12), (100, 1967, 850, 12))  # white top (y 435-437) and bottom (y 1972-1974)
_HEAT_BOX_FRAME_COLS = ((28, 700, 13, 1200), (1039, 700, 13, 1200))  # white left (x 34-35) and right (x 1044-1045)
_HEAT_BOX = (34, 435, 1012, 1540)
_HEAT_BOX_REFUSED_RE = re.compile(r"\b(?:BUY|OFFER|PURCHASE|PRICE|TICKETS?|GEMS?|STONES?|CLAIM|STORE)\b", re.IGNORECASE)


def identify_battle_heat_box(
    frame: np.ndarray, lines: Sequence[tuple[int, int, str]], reader: Callable[[list[np.ndarray]], list[str]]
) -> Screen | None:
    """The TOURNAMENT HEAT box over a battle: its white frame and X at their fixed places, exactly its title and its
    Heat and Overheat tabs, nothing priced or offered in it, and no BATTLE read below it."""
    if not _framed_dialog_layout(frame, _HEAT_BOX_X_CENTRE, rows=_HEAT_BOX_FRAME_ROWS, cols=_HEAT_BOX_FRAME_COLS):
        return None
    sr = detectors.scale_rect
    texts = reader([_crop(frame, sr(r, frame.shape)) for r in (REF_TOURNEY_HEAT_TITLE, REF_TOURNEY_HEAT_TABS, REF_TOURNEY_HEAT_BATTLE)])
    if len(texts) < 3:
        return None
    title, tabs, below = (" ".join(str(t or "").split()) for t in texts[:3])
    if not _TOURNEY_HEAT_TITLE_RE.match(title) or sorted(tabs.upper().split()) != ["HEAT", "OVERHEAT"]:
        return None
    x, y, w, h = sr(_HEAT_BOX, frame.shape)
    if "BATTL" in below.upper() or any("BATTL" in t.upper() and ly >= y + h for ly, _lx, t in lines):
        return None
    if any(
        x <= lx < x + w and y <= ly < y + h and (_has_price(t) or is_refusal_text(t) or _HEAT_BOX_REFUSED_RE.search(t))
        for ly, lx, t in lines
    ):
        return None
    close = Target("close", sr(REF_HEAT_BOX_X, frame.shape), "X", ("battle",))
    facts = {"title": title, "title_box": sr(REF_TOURNEY_HEAT_TITLE, frame.shape)}
    return Screen("tournament_heat_info", facts, {"close": close})


def _identify_tournament_ticket(
    frame: np.ndarray, skip: str, claim: str, reader: Callable[[list[np.ndarray]], list[str]]
) -> Screen | None:
    """The free ticket reveal the trophy may open: SKIP in its button, exactly "1 TICKET" under the icon, CLAIM read
    inside its button, and the whole frame reading those words and nothing else (no price, no other prize)."""
    if (skip or "").strip().upper() != "SKIP" or (claim or "").strip().upper() != "CLAIM":
        return None
    texts = reader([_crop(frame, detectors.scale_rect(REF_TOURNEY_TICKET_PRIZE, frame.shape)), frame])
    if len(texts) < 2 or not _TOURNEY_TICKET_PRIZE_RE.match(texts[0] or ""):
        return None
    if sorted((texts[1] or "").upper().split()) != _TOURNEY_TICKET_WORDS:
        return None
    raw = {"claim": Target("claim", detectors.scale_rect(REF_TOURNEY_TICKET_CLAIM, frame.shape), "CLAIM",
                           ("tournament_join", "tournament_board", *CALENDAR_LEAVES_TO))}  # Home after the dialog's CLAIM
    return Screen("tournament_ticket", {}, _filter_targets("tournament_ticket", raw, frame.shape))


def _identify_tournament_entry(
    frame: np.ndarray, hdr: str, reader: Callable[[list[np.ndarray]], list[str]]
) -> Screen | None:
    """The entry flow's screens (Heat dialog, pre-join screen, free ticket reveal), from one read of their anchors."""
    sr = detectors.scale_rect
    anchors = (REF_TOURNEY_HEAT_TITLE, REF_TOURNEY_JOIN_TITLE, REF_TOURNEY_TICKET_SKIP, REF_TOURNEY_TICKET_CLAIM_LABEL)
    texts = reader([_crop(frame, sr(r, frame.shape)) for r in anchors])
    if len(texts) < len(anchors):
        return None
    heat_title, join_title, skip, claim = ((t or "").strip() for t in texts[:4])
    return (
        _identify_tournament_heat(frame, heat_title, reader)
        or _identify_tournament_join(frame, hdr, join_title, reader)
        or (_identify_tournament_ticket(frame, skip, claim, reader) if not hdr else None)
    )


def identify(
    frame: np.ndarray,
    *,
    ocr_fn: Callable[[list[np.ndarray]], list[str]] | None = None,
    lines_fn: Callable[[list[np.ndarray]], list[list[tuple[int, int, str]]]] | None = None,
    timeout: float = 2.5,
) -> Screen:
    """Identify the current game screen (overlays-first) and return allowlisted targets."""
    if frame is None or frame.ndim != 3 or frame.shape[2] != 3:
        return Screen("unknown", {}, {})

    menu_state = detectors.side_menu_state(frame)
    if menu_state in ("closed", "open"):
        return Screen("battle", {"menu_state": menu_state}, targets={})

    if lines_fn is not None and ocr_fn is None:
        batches = lines_fn([frame])
        lines = batches[0] if batches else []
        hx, hy, hw, hh = detectors.scale_rect(REF_SCREEN_HEADER, frame.shape)
        hdr_text = " ".join(t for y, x, t in lines if hx <= x <= hx + hw and hy <= y <= hy + hh)
        return identify_from_ocr(hdr_text, lines, frame_shape=frame.shape)

    reader = ocr_fn if ocr_fn is not None else (lambda items: ocr.read_texts(items, scale=2.0, timeout=timeout))
    pill_reader = ocr_fn if ocr_fn is not None else (lambda items: ocr.read_texts(items, scale=2.5, timeout=timeout))
    sr = detectors.scale_rect

    end_hit = detectors.detect_end_stats_home(frame, ocr_fn=ocr_fn, timeout=timeout)
    if end_hit is not None:
        raw = {"home": Target("home", end_hit.rect, "HOME", ("home",))}
        if end_hit.retry_rect is not None:
            raw["retry"] = Target("retry", end_hit.retry_rect, "RETRY", ("battle",))
        return Screen("game_stats", {"has_retry": end_hit.retry_rect is not None}, _filter_targets("game_stats", raw, frame.shape))

    hdr_texts = reader([_crop(frame, sr(REF_SCREEN_HEADER, frame.shape))])
    hdr = (hdr_texts[0] if hdr_texts else "").strip().upper()
    offer = _identify_event_boost_offer(frame, reader)
    if offer is not None:
        return offer
    update = _identify_update_popup(frame, reader)
    if update is not None:
        return update
    calendar = _identify_holiday_calendar(frame, reader)
    if calendar is not None:
        return calendar
    welcome = _identify_welcome_back(frame, reader)
    if welcome is not None:
        return welcome
    ticket = _identify_free_ticket(frame, reader)
    if ticket is not None:
        return ticket
    if _is_offer_text(hdr):
        return Screen("unknown", {"promo": True}, {})  # an explicit refusal, kept with the read that saw it
    if not hdr or "TOURNAMENT" in hdr:
        return (
            _identify_tournament_entry(frame, hdr, reader)
            or _identify_tournament_board(frame, hdr, reader)
            or _identify_tournament_stats(frame, reader)
            or Screen("unknown", {}, {})
        )

    if re.search(r"\bBATTLE\b", hdr):
        home_hit = detectors.detect_home_battle(frame, allow_resume=True, ocr_fn=ocr_fn, timeout=timeout)
        if home_hit is None:
            return Screen("unknown", {}, {})
        diff_texts = reader([_crop(frame, sr(REF_HOME_DIFFICULTY_PANEL, frame.shape))])
        diff_txt = diff_texts[0] if diff_texts else ""
        if _has_promo_text(diff_txt):
            return Screen("unknown", {"promo": True}, {})
        tier = detectors.parse_tier_from_text(diff_txt)
        trophy_rect, t_open, t_timer = _detect_home_trophy(frame, reader)
        return _build_home_screen(
            frame.shape,
            btn_label=home_hit.label,
            btn_rect=home_hit.rect,
            tier=tier if tier is not None else home_hit.tier,
            highest_wave=parse_highest_wave(diff_txt),
            tournament_open=t_open,
            tournament_timer=t_timer,
            trophy_rect=trophy_rect,
        )

    for screen_name, hdr_tok, body_refs, body_re, band_ref, min_w, max_w, default_pills in (
        ("cards", r"\bCARDS\b", (REF_CARDS_ACTIVE_HDR, REF_CARDS_INVENTORY_HDR), r"\b(ACTIVE|INVENTORY)\b", REF_CARDS_PRESET_BAND, 130, 240, REF_CARDS_DEFAULT_PILLS),
        ("modules", r"\bMODULES\b", (REF_MODULES_SUBTABS,), r"\b(INVENTORY|MERGE|SHATTER)\b", REF_MODULES_PRESET_BAND, 350, 560, REF_MODULES_DEFAULT_PILLS),
    ):
        if not re.search(hdr_tok, hdr):
            continue
        body_txt = " ".join(reader([_crop(frame, sr(r, frame.shape)) for r in body_refs]))
        if _has_promo_text(body_txt):
            return Screen("unknown", {"promo": True}, {})
        if not re.search(body_re, body_txt, re.IGNORECASE):
            return Screen("unknown", {}, {})
        # The in-battle side-menu Cards/Modules overlay shares this text; only it has the return bar
        bar_txt = " ".join(reader([_crop(frame, sr(REF_BATTLE_RETURN_BAR, frame.shape))]))
        if re.search(r"\b(RETURN|TO\s+GAME|TAP\s+TO)\b", bar_txt, re.IGNORECASE):
            return Screen("unknown", {"battle_overlay": True}, {})
        detected = _detect_preset_pills(frame, band_ref, min_w_ref=min_w, max_w_ref=max_w)
        if not detected:
            detected = [(sr(r, frame.shape), False) for r in default_pills]
        pill_texts = pill_reader([_crop(frame, rect) for rect, _ in detected])
        pills = [(rect, is_act, txt) for (rect, is_act), txt in zip(detected, pill_texts)]
        return _build_loadout_screen(screen_name, pills, frame.shape)

    return _identify_tournament_stats(frame, reader) or Screen("unknown", {}, {})


def plan_path(src: str, dst: str) -> list[NavEdge] | None:
    """Return the shortest declarative path from `src` to `dst`, or None if unreachable."""
    if src == dst:
        return []
    if src == "battle":
        return None
    queue: deque[tuple[str, list[NavEdge]]] = deque([(src, [])])
    visited: set[str] = {src}
    while queue:
        node, path = queue.popleft()
        for edge in NAV_EDGES:
            if edge.src != node:
                continue
            if is_forbidden_label(edge.target_name):
                continue
            next_path = path + [edge]
            if edge.dst == dst:
                return next_path
            if edge.dst not in visited:
                visited.add(edge.dst)
                queue.append((edge.dst, next_path))
    return None
