"""Event Missions and Guild Rewards opened from the Home rail (off-battle), not only the battle side menu.

Same goal, different entry: on a confirmed Home the routine taps the rail's Event / Guild "Ends in" label
(re-read on a fresh frame, chosen by rail order below the Tournament label), verifies the opened screen's
header, reuses the battle side-menu claim logic unchanged, then returns via the verified bar to Home.
"""
from __future__ import annotations

import copy
import threading
import time
from pathlib import Path

import cv2
import numpy as np
import pytest

from towerpilot import adb, battle_menu, detectors, loadouts, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.routines import geometry
from towerpilot.routines.constants import _MAX_REWARD_TAPS
from towerpilot.routines.overlay_prompt import prompt_over

from tests.support.fakes import _CARD_BGR, _draw_event_claim_button, lose_tap_reply
from tests.test_battle_menu import _EVENT_TOP_LINES
from tests.test_collector import FakeFrames, _battle_frame

_SHAPE = (2560, 1080, 3)

# Live Home rail OCR (frame coords, y = line top), captured 2026-11-29 on the real game
_RAIL_LINES = [
    (366, 70, "Next in"),
    (398, 66, "2d 13h"),
    (606, 66, "Ends in"),
    (639, 66, "8d 13h"),
    (834, 66, "Ends in"),
    (867, 62, "35d 13h"),
    (1050, 50, "STONES"),
    (1078, 46, "REFRESHED"),
    (1165, 70, "Black"),
    (1195, 66, "Friday"),
]
_AD_GEM_SHIFT = 156
_TROPHY = (51, 211, 124, 122)  # detected rail trophy; its "Next in" pill starts just below
_TROPHY_SHIFTED = (51, 211 + _AD_GEM_SHIFT, 124, 122)
_MARGIN = battle_menu._HOME_TAP_MARGIN_PX  # 16px inset + tapper jitter + press drift


def _rail_with_ad_gem() -> list[tuple[int, int, str]]:
    """The Home Ad Gem CLAIM sits above the trophy and pushes the whole rail down ~156px."""
    return [(265, 80, "CLAIM")] + [(y + _AD_GEM_SHIFT, x, t) for y, x, t in _RAIL_LINES]


def _label_y(lines, nth_ends_in: int) -> int:
    return [y for y, _x, t in lines if t == "Ends in"][nth_ends_in]


# --- Rail target selection (pure) -----------------------------------------


def test_rail_order_picks_event_then_guild_below_the_tournament_label():
    event = screens.home_rail_target(_RAIL_LINES, "event", _SHAPE, _TROPHY)
    guild = screens.home_rail_target(_RAIL_LINES, "guild", _SHAPE, _TROPHY)
    assert event is not None and guild is not None
    for tgt, y in ((event, 606), (guild, 834)):
        x0, y0, w, h = tgt.rect
        assert y0 <= y <= y0 + h and x0 <= 66 <= x0 + w
        assert tgt.label.upper().startswith("ENDS IN")
        assert screens.validate_target("home", tgt, _SHAPE)
    assert event.name == "rail_event" and guild.name == "rail_guild"


def test_ad_gem_shifted_rail_still_picks_the_right_labels():
    lines = _rail_with_ad_gem()
    event = screens.home_rail_target(lines, "event", _SHAPE, _TROPHY_SHIFTED)
    guild = screens.home_rail_target(lines, "guild", _SHAPE, _TROPHY_SHIFTED)
    assert event is not None and guild is not None
    assert event.rect[1] <= _label_y(lines, 0) <= event.rect[1] + event.rect[3]
    assert guild.rect[1] <= _label_y(lines, 1) <= guild.rect[1] + guild.rect[3]
    assert screens.validate_target("home", guild, _SHAPE)


def test_an_open_tournament_reading_ends_in_is_still_skipped_by_rail_order():
    lines = [(366, 70, "Ends in 1d 2h")] + _RAIL_LINES[2:]
    event = screens.home_rail_target(lines, "event", _SHAPE, _TROPHY)
    assert event is not None and event.rect[1] <= 606 <= event.rect[1] + event.rect[3]


def test_a_tournament_open_for_joining_reads_open_and_still_anchors_the_rail():
    """Live 2026-12-02 04:43: with a tournament open, the pill under the trophy reads "OPEN" (no timer). The rail
    is still anchored on it, so Event and Guild keep their labels (real OCR: OPEN at y 375, Ends in at 606 / 834)."""
    lines = [(375, 56, "OPEN")] + [line for line in _RAIL_LINES if line[2] not in ("Next in", "2d 13h")]
    event = screens.home_rail_target(lines, "event", _SHAPE, _TROPHY)
    guild = screens.home_rail_target(lines, "guild", _SHAPE, _TROPHY)
    assert event is not None and event.rect[1] <= 606 <= event.rect[1] + event.rect[3]
    assert guild is not None and guild.rect[1] <= 834 <= guild.rect[1] + guild.rect[3]
    # "OPEN" only anchors: below the trophy it is not an "Ends in" label, so an extra one, even in its slot, is
    # still ambiguous
    assert screens.home_rail_target(lines + [(1068, 60, "OPEN")], "guild", _SHAPE, _TROPHY) is None


@pytest.mark.parametrize(
    ("pill", "is_open"),
    [
        ("OPEN", True), ("open", True), ("Ends in 1d 2h", True), ("JOIN", True),
        ("Next in lh 52m", False), ("", False), ("NOT OPEN", False), ("OPEN SOON", False),
    ],
)
def test_the_trophy_pill_reading_open_means_the_tournament_is_open(pill, is_open):
    """Live 2026-12-02: a tournament open for joining reads "OPEN" (no timer) under the Home trophy (#102)."""
    assert screens._parse_tournament_pill(pill)[0] is is_open


def test_the_board_footer_gives_the_tournament_id_and_time_left_to_join():
    facts = screens.tournament_join_facts("BATTLE Time left to join: 16h 29m Tournament ID: FEEHFIEUCHVTSFDR")
    assert facts == {"tournament_id": "FEEHFIEUCHVTSFDR", "join_left_sec": 16 * 3600 + 29 * 60}
    assert screens.tournament_join_facts("Time left to join: 1d 2h")["join_left_sec"] == 26 * 3600
    assert screens.tournament_join_facts("BATTLE") == {"tournament_id": None, "join_left_sec": None}


def test_a_further_rail_entry_below_guild_keeps_event_and_guild():
    """Live 2026-12-04 15:07: a gem x2 offer adds a third "Ends in" pill in the slot below Guild (real OCR)."""
    lines = [
        (366, 68, "Next in"), (399, 68, "lh 52m"), (606, 64, "Ends in"), (834, 64, "Ends in"), (867, 73, "30d lh"),
        (1033, 37, "Ends in 2d lh"), (1147, 98, "O"), (1220, 70, "STONES"), (1247, 48, "REFRESHED"),
    ]
    event = screens.home_rail_target(lines, "event", _SHAPE, _TROPHY)
    guild = screens.home_rail_target(lines, "guild", _SHAPE, _TROPHY)
    assert event is not None and event.rect[1] <= 606 <= event.rect[1] + event.rect[3]
    assert guild is not None and guild.rect[1] <= 834 <= guild.rect[1] + guild.rect[3]
    # A further pill out of its slot is still ambiguous
    shifted = [line if line[0] != 1033 else (1160, 37, "Ends in 2d lh") for line in lines]
    assert screens.home_rail_target(shifted, "guild", _SHAPE, _TROPHY) is None


def test_a_missed_event_label_never_hands_guild_or_a_lower_entry_the_tap():
    """Sol S1: OPEN read, Event's label missed, Guild's read and another "Ends in" lower on the rail. Order alone
    would tap Guild for Event and the lower entry for Guild; each entry must sit in its own slot below the anchor."""
    lines = [(375, 56, "OPEN"), (834, 66, "Ends in"), (867, 62, "32d 12h"), (1363, 66, "Ends in")]
    assert screens.home_rail_target(lines, "event", _SHAPE, _TROPHY) is None
    assert screens.home_rail_target(lines, "guild", _SHAPE, _TROPHY) is None


def test_missing_labels_give_no_target():
    assert screens.home_rail_target(_RAIL_LINES[:4], "guild", _SHAPE, _TROPHY) is None
    assert screens.home_rail_target([], "event", _SHAPE, _TROPHY) is None
    # Labels outside the left rail never count
    far = [(y, x + 600, t) for y, x, t in _RAIL_LINES]
    assert screens.home_rail_target(far, "event", _SHAPE, _TROPHY) is None
    # No trophy detected: no anchor, no target
    assert screens.home_rail_target(_RAIL_LINES, "event", _SHAPE, None) is None


def test_s3_a_missed_tournament_label_never_shifts_event_onto_guild():
    """Sol S3: without the Tournament timer read, the old rail order handed back the Guild label as Event."""
    no_tournament = [line for line in _RAIL_LINES if line[2] != "Next in"]
    assert screens.home_rail_target(no_tournament, "event", _SHAPE, _TROPHY) is None
    assert screens.home_rail_target(no_tournament, "guild", _SHAPE, _TROPHY) is None


def test_s3_no_event_running_or_an_extra_timer_is_ambiguous_and_refused():
    no_event = [line for line in _RAIL_LINES if line[0] not in (606, 639)]  # Tournament + Guild only
    assert screens.home_rail_target(no_event, "event", _SHAPE, _TROPHY) is None
    assert screens.home_rail_target(no_event, "guild", _SHAPE, _TROPHY) is None
    extra = _RAIL_LINES + [(1230, 66, "Ends in 2d 1h")]  # a third timer below Guild
    assert screens.home_rail_target(extra, "guild", _SHAPE, _TROPHY) is None


def test_rail_targets_are_fenced_to_the_left_rail():
    ok = screens.Target("rail_event", (42, 598, 140, 66), "Ends in", ("event",))
    assert screens.validate_target("home", ok, _SHAPE)
    for rect in ((700, 598, 140, 66), (42, 1600, 140, 66), (42, 100, 140, 66)):
        assert not screens.validate_target("home", screens.Target("rail_event", rect, "Ends in", ("event",)), _SHAPE)
    assert not screens.validate_target("home", screens.Target("rail_guild", (42, 598, 140, 66), "CLAIM", ("guild",)), _SHAPE)


# --- Home-entry routine (BattleMenuRoutine, fakes) -------------------------

_EVENT_PAGE = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1604, 399, "CLAIM 20 a")]
_EVENT_DONE = [
    (y, x, ("a 2015" if t == "a 1995" else t)) for y, x, t in _EVENT_TOP_LINES
] + [(1500, 987, "3/3"), (2243, 268, "New missions in 15h")]

_GUILD_PAGE = [
    (114, 33, "GUILD"),
    (290, 57, "Members"),
    (755, 113, "100"),
    (755, 306, "250"),
    (755, 625, "500"),
    (755, 947, "750"),
    (834, 727, "Total Contribution: 180"),
]

# Live 2026-12-09: the Guild screen reopens on the tab it was left on; on Chat there are no chests or contribution
_GUILD_TABS = [(290, 57, "Members"), (290, 377, "Guardian"), (290, 735, "Store")]
_GUILD_CHAT = [
    (114, 33, "GUILD"),
    (750, 157, "Korinth"),
    (820, 157, "yeah looks like im finally going up to"),
    (2330, 40, "Type a message..."),
]

# Live Daily Missions page opened from the Home MISSIONS button (d1_missions capture, 2026-11-30)
_MISSIONS_LINES = [(210, 930, "MISSIONS")]
_DAILY_PAGE = [
    (196, 782, "completed 35/35"),
    (523, 30, "4/8 Missions"),
    (1185, 43, "Buy 1 workshop upgrades"),
    (1210, 807, "@ 107 3"),
    (1286, 456, "CLAIM"),
]
_DAILY_DONE = [line for line in _DAILY_PAGE if line[2] != "CLAIM"]
_DAILY_CHEST_PAGE = [(196, 782, "completed 5/35"), (447, 130, "5"), (523, 30, "0/8 Missions")]
_DAILY_CHEST_DONE = [(196, 782, "completed 5/35"), (523, 30, "0/8 Missions")]


# What covers the overlay after a claim tap (live 2026-11-30, 1080x2560): the chest opening with no text yet, then
# the multi-item reveal (SKIP top right in its button, the item, NEXT, "1/3" bottom right). One SKIP tap skipped
# all three items and went straight back to the overlay.
_REVEAL = [(358, 850, "SKIP"), (1439, 400, "5 TOKENS"), (1945, 451, "NEXT"), (2420, 960, "1/3")]
_POPUP_LINES = {
    "anim": [],
    "reveal": _REVEAL,
    "reveal_stuck": _REVEAL,  # a reveal that a SKIP tap does not clear
    "reveal_buy": _REVEAL + [(1600, 300, "BUY $4.99")],
    "reveal_gems": [(358, 850, "SKIP"), (1439, 400, "50 GEMS"), (1945, 451, "NEXT"), (2420, 960, "1/3")],
    "reveal_buy_gems": [(358, 850, "SKIP"), (1439, 300, "BUY 50 GEMS"), (1945, 451, "NEXT")],
    "reveal_gems_on_skip_row": [(358, 850, "SKIP"), (360, 100, "50 GEMS"), (1945, 451, "NEXT")],
    "reveal_gems_by_skip": [(358, 850, "SKIP"), (430, 820, "50 GEMS"), (1945, 451, "NEXT")],  # just below SKIP
    "unknown": [(900, 300, "LUCKY WHEEL"), (1200, 300, "SPIN NOW")],
    "rewards_popup": [(1200, 400, "250K COINS")],
}
_POPUP_HEADERS = {"rewards_popup": "GUILD REWARDS"}
_LIVE_REVEAL = ["anim", "anim", "reveal"]




# A reached, unclaimed Weekly Challenge chest glows bright magenta (live 2026-11-30: 0.385 of its box)
_UNLOCKED_CHEST_BGR = (230, 60, 230)


def _draw_unlocked_chest(frame: np.ndarray, cx: int, cy: int, k: float = 1.0) -> None:
    r = round(45 * k)
    frame[cy - r : cy + r, cx - r : cx + r] = _UNLOCKED_CHEST_BGR


def _draw_home_history_icon(
    frame: np.ndarray,
    *,
    rect: tuple[int, int, int, int] = screens.REF_HOME_HISTORY,
    bars: int = 3,
    hands: bool = True,
    bright: int = 255,
) -> None:
    """Synthetic white-framed clock-with-list glyph (no game art) drawn into `rect` (scaled to `frame.shape`)."""
    icon = np.zeros((92, 92, 3), dtype=np.uint8)
    col = (bright, bright, bright)
    cv2.rectangle(icon, (2, 2), (89, 89), col, 4)
    cx, cy = 48, 44
    cv2.ellipse(icon, (cx, cy), (33, 33), 0, 100, 360, col, 5)
    if hands:
        cv2.line(icon, (cx, cy - 20), (cx, cy), col, 5)
        cv2.line(icon, (cx - 16, cy), (cx, cy), col, 5)
    for i in range(bars):
        icon[58 + 10 * i : 64 + 10 * i, 52:84] = bright
    x, y, w, h = detectors.scale_rect(rect, frame.shape)
    frame[y : y + h, x : x + w] = cv2.resize(icon, (w, h), interpolation=cv2.INTER_AREA)


_HISTORY_PAGE = [
    (327, 184, "Tier 10"),
    (328, 809, "12/8/2026"),
    (329, 477, "Wave 8139"),
    (401, 185, "Coins: 17.72T"),
    (401, 477, "Coins/Hour: 1.64T"),
    (401, 909, "Cells: 211.97K"),
]


def _home_routine(
    tmp_path: Path,
    monkeypatch,
    *,
    rail_lines=None,
    opens: dict[str, str] | None = None,
    trophy=_TROPHY,
    bar: str = "Tap To Return To Game",
    refuse_open: bool = False,
    shape: tuple[int, int, int] = _SHAPE,
    header: str | None = None,
    event_pages=None,
    daily_pages=None,
    missions_lines=None,
    history_icon: bool = False,
    history_slot_lines=(),
    history_pages=None,
    chest_checkmark: bool = True,
    chest_art: bool = True,
    popups: list[str] | None = None,
    battle: bool = False,
    guild_page=None,
    members_tab_works: bool = True,
    guild_after_claim=None,
):
    """A routine whose fake game is Home until a rail tap opens a screen, and Home again after a return tap.

    `opens` maps the task's rail entry to the screen the tap really opens (to fake a wrong pick); `bar` is what
    the overlay's bottom bar reads; `header` overrides the overlay header; `refuse_open` makes the tapper refuse
    the rail tap. Event / Guild page lines are given at 1080x2560 and scaled to `shape`. Each tap's keyword
    arguments are kept in `state["tap_kw"]`. `popups` names the screens (keys of `_POPUP_LINES`) shown over the
    overlay on the frames after each claim tap, one per frame, the last one staying until a SKIP tap ("overlay":
    nothing covers it on that frame). `battle`
    fakes the battle HUD instead of Home once the overlay is left. `guild_page` is the Guild tab it opens on, until a
    Members tab tap shows the Members page (`members_tab_works=False`: the tap changes nothing);
    `guild_after_claim` is the Guild page read after the first chest tap.
    """
    rail = list(_RAIL_LINES if rail_lines is None else rail_lines)
    k = shape[1] / 1080

    def _scaled(lines):
        return [(round(y * k), round(x * k), t) for y, x, t in lines]

    evt_pages = [_scaled(p) for p in (event_pages or [_EVENT_PAGE, _EVENT_DONE])]
    members_page = _scaled(_GUILD_PAGE)  # a claimed chest keeps its label and gains a checkmark (drawn on its tap)
    opened_page = members_page if guild_page is None else _scaled(guild_page)
    after_claim = None if guild_after_claim is None else _scaled(guild_after_claim)
    daily = [_scaled(p) for p in (daily_pages or [_DAILY_PAGE, _DAILY_DONE])]
    hist_pages = [_scaled(p) for p in (history_pages or [_HISTORY_PAGE])]
    missions = list(_MISSIONS_LINES if missions_lines is None else missions_lines)
    mx, my, mw, _mh = detectors.scale_rect(screens.REF_HOME_MISSIONS_ROI, shape)
    hx, hy, hw, _hh = detectors.scale_rect(screens.REF_HOME_HISTORY_SLOT, shape)
    rx, ry, rw, _rh = detectors.scale_rect(screens.REF_HOME_LEFT_RAIL, shape)
    bar_w = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, shape)[2]
    hdr_w = detectors.scale_rect(battle_menu.REF_OVERLAY_HEADER, shape)[2]
    frame = np.full(shape, _CARD_BGR, dtype=np.uint8)
    if history_icon:
        _draw_home_history_icon(frame)
    for y, x, t in evt_pages[0]:
        if screens.EVENT_CLAIM_LABEL_RE.match(t):
            _draw_event_claim_button(frame, y, k)
    for y, x, t in daily[0]:
        if t == "CLAIM":
            _draw_event_claim_button(frame, y, k)  # the Daily CLAIM is the same dark, magenta-bordered button
        if chest_art and t in screens._DAILY_CHEST_LABELS:
            _draw_unlocked_chest(frame, x + round(22 * k), y - round(78 * k), k)  # the detector's chest box centre
    state = {"screen": "home", "event_page": 0, "daily_page": 0, "tap_kw": [], "popup": None, "popup_queue": []}
    taps: list[tuple[tuple[int, int], str]] = []
    opens = opens or {}

    def fake_lines(imgs):
        w = imgs[0].shape[1]
        scr = state["screen"]
        if state["popup"] is not None:
            # A reward screen covers the overlay: no return bar, only its own text (and a header, if it has one)
            if w == hdr_w and state["popup"] in _POPUP_HEADERS:
                return [[(30, 33, _POPUP_HEADERS[state["popup"]])]]
            return [_scaled(_POPUP_LINES[state["popup"]])] if w == shape[1] else [[]]
        if w == rw:  # left rail crop
            return [[(y - ry, x - rx, t) for y, x, t in rail]] if scr == "home" else [[]]
        if w == mw:  # top-right MISSIONS button crop
            return [[(round(y * k) - my, round(x * k) - mx, t) for y, x, t in missions]] if scr == "home" else [[]]
        if w == hw:  # right-rail Battle History slot crop
            return [[(round(y * k) - hy, round(x * k) - hx, t) for y, x, t in history_slot_lines]] if scr == "home" else [[]]
        if w == bar_w:  # return bar crop
            return [[(10, 10, bar)]] if scr != "home" else [[]]
        if w == hdr_w:  # header crop
            hdr = {
                "home": "BATTLE",
                "event": "EVENT - HOWLING WOLF",
                "guild": "GUILD",
                "daily": "DAILY MISSIONS",
                "history": "BATTLE HISTORY",
            }[scr]
            if scr != "home" and header is not None:
                hdr = header
            return [[(30, 33, hdr)]] if hdr else [[]]
        if scr == "event":
            return [evt_pages[min(state["event_page"], len(evt_pages) - 1)]]
        if scr == "guild":
            if after_claim is not None and state.get("guild_claimed"):
                return [after_claim]
            return [members_page if state.get("members_tab") else opened_page]
        if scr == "daily":
            return [daily[min(state["daily_page"], len(daily) - 1)]]
        if scr == "history":
            return [hist_pages[min(state.get("history_page", 0), len(hist_pages) - 1)]]
        return [[]]

    def tap(pt, f, **kw):
        reason = kw.get("reason", "")
        taps.append((pt, reason))
        state["tap_kw"].append((reason, kw))
        if popups and reason.startswith("battle_menu:claim_"):
            state["popup_queue"] = list(popups)
        if reason.startswith(("battle_menu:skip_reward_", "battle_menu:dismiss_")):
            if state["popup"] != "reveal_stuck":
                state["popup"], state["popup_queue"] = None, []
            return {"x": pt[0], "y": pt[1]}
        if reason.startswith("battle_menu:home_open_"):
            if refuse_open:
                return None  # TapRefused inside the collector's dispatcher
            entry = {
                "event_missions": "event",
                "guild_rewards": "guild",
                "daily_quests": "daily",
                "history": "history",
            }[reason.removeprefix("battle_menu:home_open_")]
            state["screen"] = opens.get(entry, entry)
        elif reason == "battle_menu:claim_event_mission":
            state["event_page"] += 1
        elif reason == "battle_menu:guild_members_tab":
            state["members_tab"] = members_tab_works
        elif reason.startswith("battle_menu:claim_guild_"):
            state["guild_claimed"] = True
            f[max(0, pt[1] - 30) : pt[1] + 30, max(0, pt[0] - 30) : pt[0] + 30] = (0, 255, 0)  # claimed checkmark
        elif reason == "battle_menu:claim_daily_quest" or reason.startswith("battle_menu:claim_weekly_"):
            state["daily_page"] += 1
            if chest_checkmark and reason.startswith("battle_menu:claim_weekly_"):
                f[max(0, pt[1] - 30) : pt[1] + 30, max(0, pt[0] - 30) : pt[0] + 30] = (0, 255, 0)  # claimed checkmark
        elif reason.startswith("battle_menu:return_"):
            state["screen"] = "home"
        return {"x": pt[0], "y": pt[1]}

    monkeypatch.setattr(
        detectors, "side_menu_state", lambda f: "closed" if battle and state["screen"] == "home" else "obscured"
    )
    def fake_identify(f, *a, **kw):
        if state["screen"] == "home":
            return screens.Screen("home", {"trophy_rect": trophy})
        return screens.Screen("unknown")

    def grab():
        if state["popup_queue"]:
            name = state["popup_queue"].pop(0) if len(state["popup_queue"]) > 1 else state["popup_queue"][0]
            state["popup"] = None if name == "overlay" else name
        return frame, None

    monkeypatch.setattr(screens, "identify", fake_identify)
    logs: list[dict] = []
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=grab,
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=lambda *a, **kw: {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    return ctrl, state, taps, logs, frame


def _run(ctrl, frame, steps: int = 40) -> None:
    now = 100.0
    for _ in range(steps):
        now += 2.0
        if not ctrl.step(frame, now):
            break


def test_home_event_opens_via_rail_label_claims_and_returns_home(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result["task"] == "event_missions"
    assert ctrl.last_result["claimed"] == 1
    reasons = [r for _pt, r in taps]
    assert reasons[0] == "battle_menu:home_open_event_missions"
    assert reasons.count("battle_menu:claim_event_mission") == 1
    assert reasons[-1] == "battle_menu:return_event_missions"
    (ox, oy), _r = taps[0]
    assert 606 - 12 + _MARGIN <= oy <= 606 - 12 + 74 - 1 - _MARGIN and ox <= 200, "inset inside the Event label"
    assert state["screen"] == "home"
    started = [e for e in logs if e.get("event") == "battle_menu_started"]
    assert started and started[0]["entry"] == "home"
    assert any(e.get("event") == "event_mission_claimed" for e in logs)


def test_home_guild_opens_via_rail_label_claims_chest_and_returns_home(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, rail_lines=_rail_with_ad_gem(), trophy=_TROPHY_SHIFTED
    )
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result["claimed"] == 1
    (ox, oy), reason = taps[0]
    assert reason == "battle_menu:home_open_guild_rewards"
    gy = 834 + _AD_GEM_SHIFT
    assert gy - 12 + _MARGIN <= oy <= gy - 12 + 74 - 1 - _MARGIN, "the Ad Gem-shifted Guild label, not the Event one"
    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_guild_100" in reasons
    assert reasons[-1] == "battle_menu:return_guild_rewards"
    assert state["screen"] == "home"
    assert any(e.get("event") == "guild_reward_claimed" for e in logs)


def test_home_guild_opened_on_its_chat_tab_switches_to_members_then_claims(tmp_path, monkeypatch):
    # Live 2026-12-09: Guild reopened on Chat; every check read no contribution and finished "0 claimed"
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, guild_page=_GUILD_TABS + _GUILD_CHAT)
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    reasons = [r for _pt, r in taps]
    assert reasons == [
        "battle_menu:home_open_guild_rewards",
        "battle_menu:guild_members_tab",
        "battle_menu:claim_guild_100",
        "battle_menu:return_guild_rewards",
    ]
    (tx, ty), _r = taps[1]
    store_x = detectors.scale_rect(battle_menu.REF_FORBIDDEN_GUILD_STORE, frame.shape)[0]
    assert tx < 330 and tx < store_x and 275 + _MARGIN <= ty <= 345 - _MARGIN, "inside the Members tab, clear of Store"
    assert ctrl.last_result["claimed"] == 1



def test_guild_chest_taps_alone_are_stationary_presses(tmp_path, monkeypatch):
    # Fable (12/9): the chest dims on the press but rarely opens; its taps press and lift on one pixel
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, guild_page=_GUILD_TABS + _GUILD_CHAT)
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    drift = {reason: kw.get("drift_px") for reason, kw in state["tap_kw"]}
    assert drift["battle_menu:claim_guild_100"] == 0
    for other in ("battle_menu:home_open_guild_rewards", "battle_menu:guild_members_tab", "battle_menu:return_guild_rewards"):
        assert drift[other] is None

def test_home_guild_with_no_members_tab_to_read_stops_with_an_error_not_zero_claimed(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, guild_page=_GUILD_CHAT)
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False
    assert "Guild contribution not found" in (ctrl.error or "")
    assert [r for _pt, r in taps] == ["battle_menu:home_open_guild_rewards", "battle_menu:return_guild_rewards"]
    assert state["screen"] == "home"


def test_home_guild_taps_the_members_tab_once_when_the_page_does_not_change(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, guild_page=_GUILD_TABS + _GUILD_CHAT, members_tab_works=False
    )
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert "Guild contribution not found" in (ctrl.error or "")
    assert [r for _pt, r in taps] == [
        "battle_menu:home_open_guild_rewards",
        "battle_menu:guild_members_tab",
        "battle_menu:return_guild_rewards",
    ]


def test_home_guild_never_taps_the_tab_once_its_contribution_was_read(tmp_path, monkeypatch):
    # Neon r1 (PR #146): after a chest tap the contribution line drops out of OCR while Members still reads; that is
    # OCR, not the tab, and the chest may still owe its reveal, so no tab tap and the old "read: None" ending
    ctrl, state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, guild_after_claim=_GUILD_TABS + [(114, 33, "GUILD")]
    )
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame, steps=80)

    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_guild_100" in reasons
    assert "battle_menu:guild_members_tab" not in reasons
    assert reasons[-1] == "battle_menu:return_guild_rewards"
    assert "Guild contribution not found" not in (ctrl.error or "")


def test_home_daily_opens_via_missions_button_claims_and_returns_home(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result == {"task": "daily_quests", "summary": "Daily Quests checked (1 claimed)", "claimed": 1}
    reasons = [r for _pt, r in taps]
    assert reasons == [
        "battle_menu:home_open_daily_quests",
        "battle_menu:claim_daily_quest",
        "battle_menu:return_daily_quests",
    ]
    (ox, oy), _r = taps[0]
    assert 913 + _MARGIN <= ox <= 913 + 147 - 1 - _MARGIN and 195 + _MARGIN <= oy <= 195 + 74 - 1 - _MARGIN, "inside MISSIONS"
    (cx, cy), _r = taps[1]
    assert 166 <= cx <= 860 - _MARGIN and 1286 <= cy <= 1350, "on the CLAIM button, left of the reroll icons"
    assert state["screen"] == "home"
    assert any(e.get("event") == "daily_quest_claimed" for e in logs)


def test_home_daily_claims_a_weekly_chest_without_a_blind_dismiss_tap(tmp_path, monkeypatch):
    ctrl, _state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[_DAILY_CHEST_PAGE, _DAILY_CHEST_DONE]
    )
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons == [
        "battle_menu:home_open_daily_quests",
        "battle_menu:claim_weekly_5",
        "battle_menu:return_daily_quests",
    ]
    assert ctrl.last_result["claimed"] == 1
    assert any(e.get("event") == "daily_reward_claimed" for e in logs)


# --- Post-claim reward screen: wait out the chest opening, SKIP a verified reveal, carry on -----------------

_OVERLAY = {"daily_quests": "daily", "guild_rewards": "guild", "event_missions": "event"}
_CLAIM_CASES = {
    # case: (task, daily pages, claim tap reason)
    "weekly": ("daily_quests", [_DAILY_CHEST_PAGE, _DAILY_CHEST_DONE], "battle_menu:claim_weekly_5"),
    "guild": ("guild_rewards", None, "battle_menu:claim_guild_100"),
    "mission": ("daily_quests", None, "battle_menu:claim_daily_quest"),
    "event": ("event_missions", None, "battle_menu:claim_event_mission"),
}


def _show_reveal(ctrl) -> None:
    """Put the reveal over the fake overlay now (the fake game shows it until its SKIP)."""
    if not any(r.startswith("battle_menu:skip_reward_") for r, _kw in ctrl.fake_state["tap_kw"]):
        ctrl.fake_state["popup"] = "reveal"


def _claim_routine(tmp_path, monkeypatch, case: str, *, battle: bool, popups=None, events=None, **kw):
    """A routine already on the overlay with one claim showing, opened from Home or from the battle side menu.
    `events` collects the logged event names."""
    task, pages, claim = _CLAIM_CASES[case]
    kw.setdefault("daily_pages", pages)
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, popups=popups, battle=battle, **kw)
    ctrl.fake_state = state
    if events is not None:
        ctrl._log = lambda msg, **entry: events.append(entry.get("event"))
    if battle:
        ctrl.start(task, battle_live=True)
    else:
        ctrl.start(task, battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = _OVERLAY[task], "work"
    return ctrl, taps, frame, task, claim


@pytest.mark.parametrize(
    "case,battle",
    [("weekly", False), ("weekly", True), ("guild", False), ("guild", True), ("mission", False), ("event", False), ("event", True)],
)
def test_a_reward_reveal_after_a_claim_is_skipped_once_and_the_run_carries_on(tmp_path, monkeypatch, case, battle):
    """Live 2026-11-30: claim_weekly_5, then the chest opening (no text) for a while, then the reveal; one SKIP
    tap went straight back to Daily Missions. The old one-shot dismiss gave up on the opening frame."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, case, battle=battle, popups=_LIVE_REVEAL)
    _run(ctrl, frame)

    assert ctrl.error is None and ctrl.active is False
    assert ctrl.last_result["claimed"] == 1
    assert [r for _pt, r in taps] == [claim, f"battle_menu:skip_reward_{task}", f"battle_menu:return_{task}"]
    (x, y), _r = taps[1]
    sx, sy, sw, sh = battle_menu.REF_REWARD_SKIP_BUTTON
    assert sx + _MARGIN <= x <= sx + sw - _MARGIN and sy + _MARGIN <= y <= sy + sh - _MARGIN


# --- Weekly chest: its reveal can open after the overlay still read on the first post-claim frames -----------

_SKIPPED = ["battle_menu:claim_weekly_5", "battle_menu:skip_reward_daily_quests", "battle_menu:return_daily_quests"]
_NOT_SKIPPED = ["battle_menu:claim_weekly_5", "battle_menu:return_daily_quests"]


def _weekly(tmp_path, monkeypatch, *, battle, popups=None, checkmark=False):
    """The chest keeps reading claimable after its tap unless its checkmark is drawn, so a retap would show."""
    events: list[str] = []
    ctrl, taps, frame, _task, _claim = _claim_routine(
        tmp_path, monkeypatch, "weekly", battle=battle, popups=popups, events=events,
        chest_checkmark=checkmark, daily_pages=[_DAILY_CHEST_PAGE, _DAILY_CHEST_PAGE],
    )
    return ctrl, taps, frame, events


def _assert_weekly(ctrl, taps, events, reasons, *, claimed: int, unverified: int) -> None:
    assert ctrl.error is None and ctrl.active is False
    assert [r for _pt, r in taps] == reasons
    assert ctrl.last_result["claimed"] == claimed
    assert events.count("daily_reward_claimed") == claimed
    assert events.count("battle_menu_claim_unverified") == unverified


def _until_claim_tap(ctrl, taps, frame) -> float:
    now = 100.0
    while not taps:
        now += 2.0
        assert ctrl.step(frame, now)
    return now


def _finish_run(ctrl, frame, now: float) -> None:
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break


@pytest.mark.parametrize("battle", [False, True])
def test_a_weekly_chest_reveal_that_opens_after_the_overlay_still_read_is_skipped_and_counted(tmp_path, monkeypatch, battle):
    """Live, from 2026-12-14: 0.9 s after claim_weekly_N the overlay still read, so the claim was dropped as
    unverified and the routine left; the reveal then opened over it and the return bar could not be read."""
    ctrl, taps, frame, events = _weekly(
        tmp_path, monkeypatch, battle=battle, popups=["overlay", "overlay", "anim", "anim", "reveal"]
    )
    _run(ctrl, frame)
    _assert_weekly(ctrl, taps, events, _SKIPPED, claimed=1, unverified=0)


@pytest.mark.parametrize("battle", [False, True])
def test_a_weekly_chest_reveal_that_opens_during_the_return_is_skipped_and_counted(tmp_path, monkeypatch, battle):
    """The wait ran out (15 s) and leaving began: the reveal is still SKIPped and credited."""
    ctrl, taps, frame, events = _weekly(tmp_path, monkeypatch, battle=battle)
    now = _until_claim_tap(ctrl, taps, frame)
    while ctrl.phase == "work":
        now += 2.0
        assert ctrl.step(frame, now)
    assert events.count("battle_menu_claim_unverified") == 1 and len(taps) == 1
    real = ctrl._grab
    ctrl._grab = lambda: (_show_reveal(ctrl), real())[1]
    _finish_run(ctrl, frame, now)
    _assert_weekly(ctrl, taps, events, _SKIPPED, claimed=1, unverified=1)


@pytest.mark.parametrize("battle", [False, True])
def test_a_cancel_while_a_weekly_chest_reveal_is_owed_still_skips_it(tmp_path, monkeypatch, battle):
    ctrl, taps, frame, events = _weekly(tmp_path, monkeypatch, battle=battle, popups=["overlay"] * 3 + ["reveal"])
    now = _until_claim_tap(ctrl, taps, frame)
    ctrl.cancel()
    _finish_run(ctrl, frame, now)
    assert [r for _pt, r in taps] == _SKIPPED
    assert ctrl.active is False and events.count("daily_reward_claimed") == 1


@pytest.mark.parametrize("popups", [None, ["overlay"] * 3 + ["reveal"]], ids=["no-reveal", "late-reveal"])
@pytest.mark.parametrize("battle", [False, True])
def test_a_weekly_chest_checkmark_counts_once_with_or_without_a_later_reveal(tmp_path, monkeypatch, battle, popups):
    ctrl, taps, frame, events = _weekly(tmp_path, monkeypatch, battle=battle, popups=popups, checkmark=True)
    _run(ctrl, frame)
    _assert_weekly(ctrl, taps, events, _SKIPPED if popups else _NOT_SKIPPED, claimed=1, unverified=0)


@pytest.mark.parametrize("battle", [False, True])
def test_a_weekly_chest_with_no_checkmark_and_no_reveal_ends_unverified_without_a_retap(tmp_path, monkeypatch, battle):
    ctrl, taps, frame, events = _weekly(tmp_path, monkeypatch, battle=battle)
    now = _until_claim_tap(ctrl, taps, frame)
    progress = ctrl.work_progress
    for _ in range(6):  # 12 s: still waiting, nothing else tapped, nothing settled
        now += 2.0
        assert ctrl.step(frame, now)
    assert ctrl.phase == "work" and len(taps) == 1 and "battle_menu_claim_unverified" not in events
    assert ctrl.work_progress == progress  # a bounded wait, not progress: the stall watch (60 s) outlasts it
    _finish_run(ctrl, frame, now)
    _assert_weekly(ctrl, taps, events, _NOT_SKIPPED, claimed=0, unverified=1)


@pytest.mark.parametrize("battle", [False, True])
def test_no_quest_is_claimed_while_a_checked_chest_may_still_open(tmp_path, monkeypatch, battle):
    with_quest = [*_DAILY_CHEST_PAGE, *_DAILY_PAGE[2:]]
    ctrl, taps, frame, _task, _claim = _claim_routine(
        tmp_path, monkeypatch, "weekly", battle=battle, popups=["overlay"] * 3 + ["reveal"],
        chest_checkmark=True, daily_pages=[_DAILY_CHEST_PAGE, with_quest, _DAILY_CHEST_DONE],
    )
    _draw_event_claim_button(frame, 1286, 1.0)  # the fake draws only its first page's button
    _run(ctrl, frame, steps=80)
    assert [r for _pt, r in taps][:3] == [*_SKIPPED[:2], "battle_menu:claim_daily_quest"]


@pytest.mark.parametrize("popups", [None, ["overlay"] * 2 + ["reveal"]], ids=["no-proof", "late-reveals"])
def test_a_second_weekly_chest_is_tapped_only_after_the_first_proved_itself(tmp_path, monkeypatch, popups):
    page = [(196, 803, "completed 10/35"), (448, 137, "5"), (447, 323, "10"), (523, 30, "0/8 Missions")]
    events: list[str] = []
    ctrl, taps, frame, _task, _claim = _claim_routine(
        tmp_path, monkeypatch, "weekly", battle=False, popups=popups, events=events,
        chest_checkmark=False, daily_pages=[page, page],
    )
    _run(ctrl, frame, steps=80)

    skip = ["battle_menu:skip_reward_daily_quests"]
    first, second = "battle_menu:claim_weekly_5", "battle_menu:claim_weekly_10"
    expected = [first, *skip, second, *skip] if popups else [first]
    assert [r for _pt, r in taps] == [*expected, "battle_menu:return_daily_quests"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == (2 if popups else 0)
    assert events.count("daily_reward_claimed") == ctrl.last_result["claimed"]


@pytest.mark.parametrize("battle", [False, True])
def test_an_unknown_screen_after_a_claim_gets_no_tap_and_aborts_naming_what_it_saw(tmp_path, monkeypatch, battle):
    ctrl, taps, frame, _task, claim = _claim_routine(
        tmp_path, monkeypatch, "weekly", battle=battle, popups=["anim", "unknown"]
    )
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == [claim]
    assert ctrl.active is False and ctrl.phase == "aborted"
    assert "LUCKY WHEEL" in (ctrl.error or "")


def test_the_chest_opening_is_waited_out_for_several_seconds_before_giving_up(tmp_path, monkeypatch):
    ctrl, taps, frame, _task, _claim = _claim_routine(tmp_path, monkeypatch, "weekly", battle=False, popups=["anim"])
    ctrl._step_delay_sec = 1.0
    now = 100.0
    ctrl.step(frame, now)  # the chest's settle read
    now += 1.0
    ctrl.step(frame, now)  # the claim tap
    assert len(taps) == 1
    for _ in range(6):
        now += 1.0
        ctrl.step(frame, now)
    assert ctrl.active is True and len(taps) == 1  # ~6 s of opening animation is still waited out
    _run(ctrl, frame)
    assert ctrl.phase == "aborted" and len(taps) == 1


@pytest.mark.parametrize("battle", [False, True])
def test_spend_text_on_a_reward_reveal_gets_no_tap(tmp_path, monkeypatch, battle):
    ctrl, taps, frame, _task, claim = _claim_routine(
        tmp_path, monkeypatch, "guild", battle=battle, popups=["anim", "reveal_buy"]
    )
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == [claim]
    assert ctrl.active is False and ctrl.phase == "aborted"


@pytest.mark.parametrize("battle", [False, True])
def test_a_gem_prize_on_a_reveal_is_skipped_but_gem_text_anywhere_else_is_not(tmp_path, monkeypatch, battle):
    """A chest can award gems: "50 GEMS" as the item between SKIP and NEXT is a prize, not a price. The same words
    with BUY, or outside the item band, still refuse the tap."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["anim", "reveal_gems"])
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim, f"battle_menu:skip_reward_{task}", f"battle_menu:return_{task}"]
    for bad in ("reveal_buy_gems", "reveal_gems_on_skip_row", "reveal_gems_by_skip"):
        ctrl, taps, frame, _task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["anim", bad])
        _run(ctrl, frame)
        assert [r for _pt, r in taps] == [claim], bad
        assert ctrl.phase == "aborted", bad


@pytest.mark.parametrize("battle", [False, True])
def test_a_reveal_that_survives_its_skip_taps_aborts(tmp_path, monkeypatch, battle):
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["reveal_stuck"])
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons == [claim] + [f"battle_menu:skip_reward_{task}"] * _MAX_REWARD_TAPS
    assert ctrl.phase == "aborted" and "SKIP" in (ctrl.error or "")


@pytest.mark.parametrize("case", ["weekly", "guild"])
def test_no_fixed_point_dismiss_when_the_overlay_itself_is_back(tmp_path, monkeypatch, case):
    """The old battle dismiss tapped (540,2220) on the overlay's own header; with the overlay closed that spot
    is the battle HUD's Ultimate Weapon panel. The overlay being back now just ends the wait."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, case, battle=True)
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == [claim, f"battle_menu:return_{task}"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


@pytest.mark.parametrize("battle", [False, True])
def test_a_reward_popup_that_is_not_the_reveal_gets_no_tap_from_either_entry(tmp_path, monkeypatch, battle):
    """Sol r1 S1 on PR #78: only the live-seen reveal is tapped (on SKIP); a "GUILD REWARDS" popup is waited on, then
    the routine aborts naming it. No fixed-point dismiss anywhere."""
    ctrl, taps, frame, _task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["rewards_popup"])
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim]
    assert ctrl.phase == "aborted" and "250K COINS" in (ctrl.error or "")


@pytest.mark.parametrize("battle", [False, True])
def test_a_reveal_wins_over_a_readable_overlay_header(tmp_path, monkeypatch, battle):
    """Sol r1 S2: the overlay's header read through the reveal must not end the wait before SKIP."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["reveal"])
    monkeypatch.setitem(_POPUP_HEADERS, "reveal", "GUILD")
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim, f"battle_menu:skip_reward_{task}", f"battle_menu:return_{task}"]


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("read", ["_read_header", "_read_return_bar"])
def test_header_or_bar_ocr_timeouts_after_a_claim_count_as_waits_and_end_in_an_abort(tmp_path, monkeypatch, battle, read):
    """Sol r2 S4 on PR #78: the header / bar safety read timing out after a claim must stay inside the bounded wait."""
    from towerpilot import ocr

    ctrl, taps, frame, _task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=battle, popups=["anim"])
    real = getattr(ctrl, read)

    def flaky(f):
        if ctrl._waiting_dismiss:
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return real(f)

    monkeypatch.setattr(ctrl, read, flaky)
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim]
    assert ctrl.active is False and ctrl.phase == "aborted" and "OCR failed" in (ctrl.error or "")


def test_a_spend_header_aborts_before_the_bar_is_read():
    """Sol r3 S6 on PR #78: the shared safety check judges the header first, as before."""
    from towerpilot import ocr

    class _Rt:
        _forbidden_overlay_text = staticmethod(battle_menu.BattleMenuRoutine._forbidden_overlay_text)

        def _read_header(self, f):
            return "BUY 500 GEMS"

        def _read_return_bar(self, f):
            raise ocr.OCRReplyError("Incomplete OCR batch response")

    assert "forbidden" in battle_menu.BattleMenuRoutine._frame_has_forbidden_overlay(_Rt(), None)


def test_every_skip_attempt_counts_against_the_cap_even_when_the_send_fails(tmp_path, monkeypatch):
    """Sol r1 S3: a send that failed after reaching ADB returns None; it still counts."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False, popups=["reveal_stuck"])
    real = ctrl._safe_tap

    def failing(pt, f, **kw):
        res = real(pt, f, **kw)
        return None if kw.get("reason", "").startswith("battle_menu:skip_reward_") else res

    ctrl._safe_tap = failing
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim] + [f"battle_menu:skip_reward_{task}"] * _MAX_REWARD_TAPS
    assert ctrl.phase == "aborted"


@pytest.mark.parametrize("popups", [None, _LIVE_REVEAL], ids=["overlay-back", "reveal"])
@pytest.mark.parametrize(
    "case,battle", [("weekly", False), ("weekly", True), ("mission", False), ("event", False), ("event", True)]
)
def test_a_claim_tap_whose_reply_was_lost_is_treated_as_sent(tmp_path, monkeypatch, case, battle, popups):
    """Independent check of #115 (P2): only the Guild chest read _tap_maybe_sent. A Daily / Event CLAIM or a weekly chest
    whose ADB reply was lost recorded no pending claim and no reveal wait, so the claim was never counted and its reveal
    reached the worker as a wrong screen (aborted, reveal left open), or a CLAIM still reading claimable was retapped."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, case, battle=battle, popups=popups)
    lost = lose_tap_reply(ctrl, claim)
    _run(ctrl, frame)

    assert lost == [claim]
    skip = [f"battle_menu:skip_reward_{task}"] if popups else []
    assert [r for _pt, r in taps] == [claim, *skip, f"battle_menu:return_{task}"]
    assert ctrl.error is None and ctrl.active is False
    assert ctrl.last_result["claimed"] == 1


@pytest.mark.parametrize("task", ["event_missions", "guild_rewards", "daily_quests"])
def test_a_home_open_tap_whose_reply_was_lost_goes_on_to_verify_the_opened_screen(tmp_path, monkeypatch, task):
    """P2: the Home entry tap reached the game but its reply was lost. Counted as never sent, the next ticks looked for
    Home to tap again, found the opened screen instead and aborted with it unverified, so no escape left it either."""
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start(task, battle_live=False, trigger="manual", entry="home")
    lost = lose_tap_reply(ctrl, f"battle_menu:home_open_{task}")
    _run(ctrl, frame)

    assert lost == [f"battle_menu:home_open_{task}"]
    reasons = [r for _pt, r in taps]
    assert reasons.count(f"battle_menu:home_open_{task}") == 1
    assert reasons[-1] == f"battle_menu:return_{task}"
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    assert state["screen"] == "home"


def _second_reveal_read(ctrl, frame, edit):
    """From now on, the second full-frame read of a reveal (the Home SKIP gate's re-read of the first reveal frame)
    comes back through `edit`."""
    lines_fn, reads = ctrl._lines_fn, {"n": 0}

    def flaky(imgs):
        out = lines_fn(imgs)
        if imgs[0].shape[1] == frame.shape[1] and any(t == "NEXT" for _y, _x, t in out[0]):
            reads["n"] += 1
            if reads["n"] == 2:
                return [edit(out[0])]
        return out

    ctrl._lines_fn = flaky


def test_a_guild_reveal_counts_even_when_the_skip_re_read_misses_next(tmp_path, monkeypatch):
    """Sol rounds 3-4 S7 on #113: the Home SKIP gate's own re-read missed NEXT once, refused the tap and aborted,
    dropping the pending claim. An unreadable re-read is no refusal: no tap, look again on the next frame."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False, popups=["anim", "reveal"])
    _second_reveal_read(ctrl, frame, lambda lines: [line for line in lines if line[2] != "NEXT"])
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim, f"battle_menu:skip_reward_{task}", f"battle_menu:return_{task}"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


def test_spend_text_found_by_the_skip_re_read_counts_no_claim(tmp_path, monkeypatch):
    """Sol round 4 S11 on #113: the first read of a reveal missed BUY and the SKIP gate's re-read found it; the claim
    was counted before the gate refused the tap. Only a reveal the gate passes counts."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False, popups=["anim", "reveal"])
    _second_reveal_read(ctrl, frame, lambda lines: [*lines, (1600, 300, "BUY $4.99")])
    _run(ctrl, frame)
    # The refused SKIP sends the routine back; a later clean read of the reveal is SKIPped on the way out, uncounted
    assert [r for _pt, r in taps] == [claim, f"battle_menu:skip_reward_{task}", f"battle_menu:return_{task}"]
    assert ctrl._claims_done == 0 and "forbidden or purchase text" in (ctrl.error or "")


def test_spend_text_on_a_skip_re_read_that_also_missed_next_aborts(tmp_path, monkeypatch):
    """Sol round 5 S7 on #113: a re-read that missed NEXT but read BUY took the unreadable-retry path, so a later SKIP
    counted the claim. Spend text seen is terminal, whatever else the read missed."""
    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False, popups=["anim", "reveal"])
    _second_reveal_read(ctrl, frame, lambda lines: [*(line for line in lines if line[2] != "NEXT"), (1600, 300, "BUY $4.99")])
    _run(ctrl, frame)
    assert ctrl._claims_done == 0 and "forbidden or purchase text" in (ctrl.error or "")


def test_a_skip_refused_on_spend_text_leaves_its_settled_claim_unprovable(tmp_path, monkeypatch):
    """Sol round 6 S7 on #113: the SKIP gate's re-read saw BUY (and missed NEXT) and refused; a later clean read of the
    reveal passed the gate and counted the settled claim. A reveal refused on what it showed proves nothing after."""
    ctrl, taps, frame, task, _claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False)
    lines_fn, reads = ctrl._lines_fn, {"n": 0}
    clean = _POPUP_LINES["reveal"]
    bought = [line for line in clean if line[2] != "NEXT"] + [(1600, 300, "BUY $4.99")]

    def reads_fn(imgs):
        if imgs[0].shape[1] != frame.shape[1]:
            return lines_fn(imgs)
        reads["n"] += 1
        return [bought if reads["n"] == 1 else clean]

    ctrl._lines_fn = reads_fn
    ctrl.phase, ctrl._claim_attempts = "return_to_game", 1
    ctrl._unrevealed_claim = {"kind": "guild_chest", "key": 100, "tapped_at": 0.0}
    ctrl._tap_reward_skip(frame, None, 100.0, "guild")  # refused: BUY on the gate's re-read
    ctrl._tap_reward_skip(frame, None, 101.0, "guild")  # a clean read: sent, but proves nothing now
    assert [r for _pt, r in taps] == [f"battle_menu:skip_reward_{task}"]
    assert ctrl._claims_done == 0 and "forbidden or purchase text" in (ctrl._abort_reason_after_return or "")


def test_a_refused_skip_never_counts_a_claim_even_when_the_abort_reason_repeats(tmp_path, monkeypatch):
    """Sol round 5 S11 on #113: a second SKIP refusal identical to the first left the deferred abort reason as it was,
    which read as a passed gate and counted a settled claim with no SKIP sent."""
    ctrl, taps, frame, task, _claim = _claim_routine(tmp_path, monkeypatch, "guild", battle=False)
    lines_fn = ctrl._lines_fn
    ctrl._lines_fn = lambda imgs: [_POPUP_LINES["reveal_buy"]] if imgs[0].shape[1] == frame.shape[1] else lines_fn(imgs)
    reason = f"refused Home tap (battle_menu:skip_reward_{task}): forbidden or purchase text on the reward reveal"
    ctrl.phase, ctrl._claim_attempts, ctrl._abort_reason_after_return = "return_to_game", 1, reason
    ctrl._unrevealed_claim = {"kind": "guild_chest", "key": 100, "tapped_at": 0.0}
    ctrl._tap_reward_skip(frame, None, 100.0, "guild")
    assert [r for _pt, r in taps] == [] and ctrl._abort_reason_after_return == reason
    assert ctrl._claims_done == 0


def test_an_event_return_needs_no_full_frame_read(tmp_path, monkeypatch):
    """Sol round 4 S12 on #113: the late-reveal step in the return phase is the Guild's; an Event run's return must
    not hang on full-frame OCR once its overlay is back."""
    from towerpilot import ocr

    ctrl, taps, frame, task, claim = _claim_routine(tmp_path, monkeypatch, "event", battle=True)
    lines_fn = ctrl._lines_fn

    def flaky(imgs):
        if ctrl.phase == "return_to_game" and imgs[0].shape[1] == frame.shape[1]:
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return lines_fn(imgs)

    ctrl._lines_fn = flaky
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == [claim, f"battle_menu:return_{task}"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


def test_home_daily_does_not_tap_without_an_unambiguous_missions_label(tmp_path, monkeypatch):
    for lines in ([], [(210, 930, "MISSIONS"), (300, 930, "MISSIONS")], [(210, 400, "MISSIONS")]):
        ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, missions_lines=lines)
        ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
        _run(ctrl, frame)
        assert taps == [], lines
        assert ctrl.active is False and ctrl.phase == "aborted"


def test_home_daily_wrong_screen_after_the_missions_tap_returns_with_no_claim(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, opens={"daily": "guild"})
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == ["battle_menu:home_open_daily_quests", "battle_menu:return_daily_quests"]
    assert ctrl.phase == "aborted" and "DAILY" in (ctrl.error or "")
    assert state["screen"] == "home"


def test_home_daily_target_fences():
    ok = screens.Target("home_missions", (913, 195, 147, 74), "MISSIONS", ("daily",))
    assert screens.validate_target("home", ok, _SHAPE)
    misread = screens.Target("home_missions", (913, 195, 147, 74), "Miss10Ns", ("daily",))
    assert screens.validate_target("home", misread, _SHAPE)
    for rect, label in (((400, 195, 147, 74), "MISSIONS"), ((913, 600, 147, 74), "MISSIONS"), ((913, 195, 147, 74), "CLAIM")):
        assert not screens.validate_target("home", screens.Target("home_missions", rect, label, ("daily",)), _SHAPE)
    box = (456, 1286, 130, 40)
    claim = screens.Target("daily_claim", (143, 1264, 717, 91), "CLAIM", ("daily",), label_box=box)
    assert screens.validate_target("daily", claim, _SHAPE)
    # Past the reroll column, above the cards, a priced label, or a label off the tapped button: refused
    for rect, label, lb in (
        ((143, 1264, 900, 91), "CLAIM", box),
        ((143, 300, 717, 91), "CLAIM", (456, 320, 130, 40)),
        ((143, 1264, 717, 91), "CLAIM 5", box),
        ((143, 1264, 717, 91), "CLAIM", (456, 1500, 130, 40)),
    ):
        tgt = screens.Target("daily_claim", rect, label, ("daily",), label_box=lb)
        assert not screens.validate_target("daily", tgt, _SHAPE), (rect, label, lb)
    assert screens.validate_target("daily", screens.Target("daily_chest", (110, 309, 120, 120), "5", ("daily",)), _SHAPE)
    assert not screens.validate_target("daily", screens.Target("daily_chest", (110, 600, 120, 120), "5", ("daily",)), _SHAPE)
    assert screens.identify_rail_overlay("DAILY MISSIONS RESET IN 4H 3M", "Tap To Return To Game") == "daily"


def test_r1_s1_text_other_than_milestones_in_the_chest_row_refuses_a_home_chest_tap(tmp_path, monkeypatch):
    """Sol S1: "BUY 5 GEMS" in the chest-number band used to pass as milestone 5."""
    page = [(196, 782, "completed 5/35"), (447, 130, "BUY 5 GEMS"), (523, 30, "0/8 Missions")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, daily_pages=[page])
    _draw_unlocked_chest(frame, 130 + 22, 447 - 78)  # a glowing box behind the bad label: only the row fence stops it
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert not any("claim" in r for r in reasons)
    assert reasons == ["battle_menu:home_open_daily_quests", "battle_menu:return_daily_quests"]
    assert state["screen"] == "home"  # the line is no milestone at all (r1 S3 on PR #77): no chest, no swipe
    assert screens.daily_chest_row_clean([(447, 130, "15 20 25 30 35")], _SHAPE)


def test_r1_s2_only_the_full_daily_missions_title_identifies_the_overlay():
    bar = "Tap To Return To Game"
    assert screens.identify_rail_overlay("DAILY MISSIONS", bar) == "daily"
    assert screens.identify_rail_overlay("DAILY REWARDS", bar) is None
    assert screens.identify_rail_overlay("DAILY", bar) is None


def test_r1_s3_an_unread_chest_row_after_a_chest_tap_is_not_counted(tmp_path, monkeypatch):
    unread = [(523, 30, "0/8 Missions")]  # the completed line was not read
    ctrl, _state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[_DAILY_CHEST_PAGE, unread], chest_checkmark=False
    )
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert "battle_menu:claim_weekly_5" in [r for _pt, r in taps]
    assert ctrl.last_result["claimed"] == 0
    assert not any(e.get("event") == "daily_reward_claimed" for e in logs)
    assert any(e.get("event") == "battle_menu_claim_unverified" for e in logs)


def test_r2_s3_a_chest_counts_only_when_its_box_shows_the_claimed_checkmark(tmp_path, monkeypatch):
    """Sol r2 S3: the milestone number dropping out of OCR, pixels unchanged, used to count as a claim."""
    ctrl, _state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[_DAILY_CHEST_PAGE, _DAILY_CHEST_DONE], chest_checkmark=False
    )
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert "battle_menu:claim_weekly_5" in [r for _pt, r in taps]
    assert ctrl.last_result["claimed"] == 0
    assert not any(e.get("event") == "daily_reward_claimed" for e in logs)


def test_r2_s1_text_inside_the_chest_box_refuses_a_home_chest_tap(tmp_path, monkeypatch):
    page = _DAILY_CHEST_PAGE + [(340, 100, "BUY 5 GEMS")]  # inside the estimated box of chest 5
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, daily_pages=[page])
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert not any("claim" in r or "return" in r for _pt, r in taps)
    assert ctrl.phase == "aborted" and state["screen"] == "daily"  # purchase text over the screen: left to the person


def test_r3_s1_a_chest_tap_needs_the_unlocked_glow_in_the_box(tmp_path, monkeypatch):
    """Sol r3 S1: a clean milestone row over a blank box used to give a chest tap. Now positive evidence is required:
    the reached chest's magenta glow."""
    ctrl, state, taps, _logs, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[_DAILY_CHEST_PAGE, _DAILY_CHEST_DONE], chest_art=False
    )
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert state["screen"] == "home"


def test_the_glow_threshold_sits_between_the_live_locked_and_unlocked_chests_and_a_blank_box_reads_zero():
    """Live 2026-11-30 (1080x2560, 120px boxes): locked chests 0.108-0.111, the unlocked chest 0.385. Game images
    stay out of git, so the bounds are hard-coded."""
    assert 0.111 < battle_menu._CHEST_UNLOCKED_GLOW_MIN < 0.385
    blank = np.full((120, 120, 3), _CARD_BGR, dtype=np.uint8)
    assert battle_menu._unlocked_glow_ratio(blank) == 0.0
    box = np.full((120, 120, 3), _CARD_BGR, dtype=np.uint8)
    _draw_unlocked_chest(box, 60, 60)
    assert battle_menu._unlocked_glow_ratio(box) > battle_menu._CHEST_UNLOCKED_GLOW_MIN


def test_r2_s5_the_chest_row_accepts_only_whole_milestone_tokens():
    assert screens.daily_chest_row_clean([(447, 130, "5"), (447, 324, "15 20 25")], _SHAPE)
    for bad in ("55", "510", "5 GEMS", "BUY 5"):
        assert not screens.daily_chest_row_clean([(447, 130, bad)], _SHAPE), bad


def test_r1_s4_a_non_exact_claim_label_does_not_block_a_home_chest_claim(tmp_path, monkeypatch):
    page = _DAILY_CHEST_PAGE + [(1286, 456, "CLAIM 2")]
    done = _DAILY_CHEST_DONE + [(1286, 456, "CLAIM 2")]
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, daily_pages=[page, done])
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_daily_quest" not in reasons
    assert "battle_menu:claim_weekly_5" in reasons
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


def test_wrong_header_after_the_rail_tap_returns_and_aborts_with_no_claim(tmp_path, monkeypatch):
    ctrl, state, taps, logs, frame = _home_routine(tmp_path, monkeypatch, opens={"event": "guild"})
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.active is False
    assert ctrl.phase == "aborted"
    assert "EVENT" in (ctrl.error or "")
    reasons = [r for _pt, r in taps]
    assert not any("claim" in r for r in reasons)
    assert reasons == ["battle_menu:home_open_event_missions", "battle_menu:return_event_missions"]
    assert state["screen"] == "home"


def test_a_rail_tap_that_opens_nothing_is_not_repeated(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, opens={"guild": "home"})
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == ["battle_menu:home_open_guild_rewards"]
    assert ctrl.active is False and ctrl.phase == "aborted"
    assert state["screen"] == "home"


def test_no_tap_unless_home_is_confirmed(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch)
    state["screen"] = "game_stats"
    ctrl.start("event_missions", battle_live=False, trigger="auto", entry="home")
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_no_tap_when_the_rail_label_is_missing(tmp_path, monkeypatch):
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, rail_lines=_RAIL_LINES[:4])
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_home_entry_is_only_for_mapped_home_menu_tasks():
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (np.zeros(_SHAPE, dtype=np.uint8), None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda *a, **k: None,
        swipe=lambda *a, **k: None,
        log=lambda *a, **k: None,
        account_store=loadouts.AccountStore(Path("__unused_a.json")),
        history_store=battle_menu.BattleHistoryStore(Path("__unused_h.json")),
    )
    for task in ("cards", "modules"):
        with pytest.raises(ValueError):
            ctrl.start(task, battle_live=False, entry="home")
    with pytest.raises(RuntimeError):
        ctrl.start("event_missions", battle_live=False)  # the battle entry still needs a live battle
    assert set(battle_menu.HOME_ENTRY_TASKS) == {"event_missions", "guild_rewards", "daily_quests", "store_gift", "history"}


# --- Sol round 1 regressions ------------------------------------------------


def test_s1_home_claim_needs_an_identified_overlay_on_the_tap_frame(tmp_path, monkeypatch):
    """Sol S1: with the return bar unreadable the screen is not identified, so no CLAIM may be tapped."""
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, bar="")
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"  # already on the Event screen, claim visible
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_s1_home_guild_never_taps_the_fixed_dismiss_point(tmp_path, monkeypatch):
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start("guild_rewards", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_guild_100" in reasons
    assert not any("dismiss" in r for r in reasons)
    assert ctrl.last_result["claimed"] == 1


def test_s2_home_return_needs_the_full_return_label(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, bar="NO RETURN")
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_s2_a_battle_hud_is_not_a_successful_return_home(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch)
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed")
    _run(ctrl, frame)

    assert ctrl.phase == "aborted" and ctrl.last_result is None
    assert taps == []


def test_s4_rail_tap_keeps_the_inset_after_jitter_on_a_small_frame(tmp_path, monkeypatch):
    """Sol S4: at 720px wide the old sampler clamped the inset to a quarter of the pill height (~12px)."""
    shape = (1707, 720, 3)
    k = 720 / 1080
    rail = [(round(y * k), round(x * k), t) for y, x, t in _RAIL_LINES]
    trophy = tuple(round(v * k) for v in _TROPHY)
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, rail_lines=rail, trophy=trophy, shape=shape)
    target = screens.home_rail_target(rail, "event", shape, trophy)
    assert target is not None
    x, y, w, h = target.rect
    for i in range(40):
        ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
        ctrl.step(frame, 100.0 + i)
        ctrl.cancel(hard=True)
        state["screen"] = "home"
    assert len(taps) == 40
    for (px, py), _r in taps:
        assert x + _MARGIN <= px <= x + w - 1 - _MARGIN and y + _MARGIN <= py <= y + h - 1 - _MARGIN
    assert detectors.sample_strict_interior_point((0, 0, 40, 40), margin_px=_MARGIN) is None


def test_s6_refused_rail_taps_count_against_the_retry_limit_with_a_delay(tmp_path, monkeypatch):
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, refuse_open=True)
    ctrl._step_delay_sec = 1.0
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    ctrl.step(frame, 100.0)
    ctrl.step(frame, 100.5)  # inside the retry delay: no second tap
    assert len(taps) == 1
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.phase == "aborted"
    assert len(taps) == battle_menu._MAX_FAILURES


# --- Sol round 2 regressions ------------------------------------------------


def test_r2_s1a_return_tap_needs_the_overlay_identified_not_just_the_bar(tmp_path, monkeypatch):
    """An unread header plus a full return label is not an identified Event / Guild screen: no return tap."""
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, header="")
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    _run(ctrl, frame)

    assert taps == []
    assert ctrl.active is False and ctrl.phase == "aborted"


def test_r2_s1b_claim_label_must_sit_inside_the_tapped_button(tmp_path, monkeypatch):
    """A CLAIM line read at x=160 does not authorize a tap in the x=360..720 button rect."""
    stray = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1604, 160, "CLAIM 20 a")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[stray])
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.phase == "aborted"


def test_r2_small_frame_claims_with_jitter_capped_to_the_button(tmp_path, monkeypatch):
    """At 720x1707 a small Event CLAIM still claims: 16px + drift always, jitter capped to the room left."""
    shape = (1707, 720, 3)
    k = 720 / 1080
    rail = [(round(y * k), round(x * k), t) for y, x, t in _RAIL_LINES]
    trophy = tuple(round(v * k) for v in _TROPHY)
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, rail_lines=rail, trophy=trophy, shape=shape)
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    claim_kw = [kw for reason, kw in state["tap_kw"] if reason == "battle_menu:claim_event_mission"]
    assert len(claim_kw) == 1
    jitter = claim_kw[0]["jitter_px"]
    (px, py), _r = next(t for t in taps if t[1] == "battle_menu:claim_event_mission")
    found = battle_menu.detect_event_mission_claims([(round(y * k), round(x * k), t) for y, x, t in _EVENT_PAGE], shape)
    ly, lx, text = found["claim_labels"][0]
    outer, _fill = battle_menu.detect_event_claim_button(frame, screens.ocr_label_box(ly, lx, text, shape), found["claims"][0])
    x, y, w, h = screens.event_claim_tap_rect(outer, found["claims"][0])
    assert battle_menu._home_tap_fit((x, y, w, h)) == (16 + battle_menu.TAP_DRIFT_PX + jitter, jitter)
    edge = 16 + battle_menu.TAP_DRIFT_PX + jitter
    assert x + edge <= px <= x + w - 1 - edge and y + edge <= py <= y + h - 1 - edge
    # The cap itself: a 40px-tall target keeps 16px + 2px drift and allows 1px of jitter; 35px allows none
    assert battle_menu._home_tap_fit((0, 0, 200, 40)) == (19, 1)
    assert battle_menu._home_tap_fit((0, 0, 200, 35)) is None


# --- Sol round 3 regressions ------------------------------------------------


def test_r3_s1b_other_text_on_the_claim_row_refuses_the_claim(tmp_path, monkeypatch):
    """Sol: OCR read BUY at x=404 and CLAIM at x=583 on one row; the old lane-wide sample landed on BUY."""
    row = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1617, 404, "BUY"), (1617, 583, "CLAIM")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[row])
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.phase == "aborted"


# --- Sol round 4 regressions ------------------------------------------------


def test_r4_s1b_price_text_on_the_claim_button_refuses(tmp_path, monkeypatch):
    """Sol: "$" and "100" beside CLAIM were accepted as split reward text and the tap landed on "100"."""
    row = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1604, 399, "CLAIM"), (1604, 540, "$"), (1604, 562, "100")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[row])
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.phase == "aborted"


def test_r4_s1b_live_h1_button_is_detected_and_validated():
    """Built from the h1_event measurements: lane (360,1939,360,60), label (395,1944,260,40), fill (166,1955,728,42)."""
    frame = np.full(_SHAPE, _CARD_BGR, dtype=np.uint8)
    _draw_event_claim_button(frame, 1944)
    lane = (360, 1939, 360, 60)
    label = (1944, 395, "CLAIM 20 A")
    box = screens.ocr_label_box(*label, _SHAPE)
    assert box == (395, 1944, 260, 40)

    found = battle_menu.detect_event_claim_button(frame, box, lane)
    assert found is not None
    outer, inner = found
    assert inner == (166, 1955, 728, 42)
    neighbours = [
        (1843, 41, "Have a total lab research time of 89d 19h"),
        (1890, 41, "(rushed labs count)"),
        (1827, 985, "3/3"),
        label,
    ]
    assert screens.only_label_on(neighbours, label, inner, _SHAPE)
    tap_rect = screens.event_claim_tap_rect(outer, lane)
    target = screens.Target("event_claim", tap_rect, label[2], ("event",), label_box=box)
    assert screens.validate_target("event", target, _SHAPE)
    assert battle_menu._home_tap_fit(tap_rect) == (23, 5)  # full inset + drift + jitter fit


def test_r4_s1b_no_button_or_two_candidates_means_no_target():
    lane, box = (360, 1939, 360, 60), (395, 1944, 260, 40)
    plain = np.full(_SHAPE, _CARD_BGR, dtype=np.uint8)
    assert battle_menu.detect_event_claim_button(plain, box, lane) is None
    split = plain.copy()
    _draw_event_claim_button(split, 1944)
    split[1955:1997, 500:560] = _CARD_BGR  # a 60px gap under the label: two fill regions, too wide to bridge
    assert battle_menu.detect_event_claim_button(split, box, lane) is None
    stacked = plain.copy()  # two button-sized fills both under the label: ambiguous
    stacked[1900:1950, 166:894] = (19, 6, 6)
    stacked[1962:2004, 166:894] = (19, 6, 6)
    assert battle_menu.detect_event_claim_button(stacked, box, lane) is None
    bar = plain.copy()  # one fill region, but progress-bar sized (under 600px wide)
    bar[1955:1997, 300:800] = (19, 6, 6)
    assert battle_menu.detect_event_claim_button(bar, box, lane) is None


# --- Sol round 5 regressions ------------------------------------------------


def test_r5_s1a_text_on_the_button_border_refuses(tmp_path, monkeypatch):
    """Sol: BUY read just below the fill, inside the button's border, still let the claim through."""
    row = _EVENT_TOP_LINES + [(1500, 987, "3/3"), (1604, 399, "CLAIM 20 a"), (1660, 450, "BUY")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[row])
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.phase == "aborted"


def test_r5_s1b_a_button_must_be_a_solid_fill_with_the_magenta_border():
    lane, box = (360, 1939, 360, 60), (395, 1944, 260, 40)
    glow = (169, 39, 113)
    l_shape = np.full(_SHAPE, _CARD_BGR, dtype=np.uint8)  # bordered, but an L, not a filled button
    l_shape[1931:1955, 142:918] = glow
    l_shape[1997:2021, 142:918] = glow
    l_shape[1955:1970, 166:894] = (19, 6, 6)
    l_shape[1970:2000, 166:400] = (19, 6, 6)
    assert battle_menu.detect_event_claim_button(l_shape, box, lane) is None
    bare = np.full(_SHAPE, _CARD_BGR, dtype=np.uint8)  # a solid button-sized fill with no border
    bare[1955:1997, 166:894] = (19, 6, 6)
    assert battle_menu.detect_event_claim_button(bare, box, lane) is None
    real = np.full(_SHAPE, _CARD_BGR, dtype=np.uint8)  # the calibrated button still detects
    _draw_event_claim_button(real, 1944)
    assert battle_menu.detect_event_claim_button(real, box, lane) == ((142, 1931, 776, 90), (166, 1955, 728, 42))


def test_r5_s2_a_claim_near_the_list_bottom_taps_inside_the_list(tmp_path, monkeypatch):
    """Sol: a claim at y=2300 grew a tap area past the list cutoff (y 2360) and the routine aborted."""
    low = _EVENT_TOP_LINES + [(2250, 987, "3/3"), (2300, 399, "CLAIM 20 a")]
    done = [(y, x, ("a 2015" if t == "a 1995" else t)) for y, x, t in _EVENT_TOP_LINES] + [(2243, 268, "New missions in 15h")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[low, done])
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    (_px, py), _r = next(t for t in taps if t[1] == "battle_menu:claim_event_mission")
    assert py <= 2360 - 16


def test_r5_s2_a_claim_too_low_to_tap_safely_scrolls_instead_of_aborting(tmp_path, monkeypatch):
    low = _EVENT_TOP_LINES + [(2290, 987, "3/3"), (2340, 399, "CLAIM 20 a")]
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, event_pages=[low])
    swipes: list = []
    ctrl._swipe = lambda *a, **kw: swipes.append(kw.get("reason")) or {"ok": True}
    ctrl.start("event_missions", battle_live=False, trigger="manual", entry="home")
    state["screen"], ctrl.phase = "event", "work"
    _run(ctrl, frame)

    assert not any("claim" in r for _pt, r in taps)
    assert ctrl.error is None and ctrl.phase == "done"
    assert any(r and r.startswith("battle_menu:scroll_event_") for r in swipes)


# --- Auto routines on an idle Home (collector) -----------------------------


def _home_collector(monkeypatch, tmp_path, *, screen_name="home"):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    cfg["mode"] = "ocr"
    cfg["floating_gems"]["enabled"] = False
    cfg["routines"]["auto_claim_event"] = True
    cfg["routines"]["auto_claim_guild"] = True
    state = {"screen": screen_name}
    monkeypatch.setattr(detectors, "detect_ad_gem", lambda *a, **kw: None)
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen(state["screen"]))
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    monkeypatch.setattr(adb, "shell", lambda *a, **kw: b"")
    collector = GemCollector(
        FakeFrames(np.zeros(_SHAPE, dtype=np.uint8)), cfg, max_taps_per_sec=100.0, event_log_path=tmp_path / "e.jsonl"
    )
    collector.running = True
    for task in collector._auto_routine_next_at:
        collector._auto_routine_next_at[task] = 0.0
    return collector, state


def test_auto_event_fires_on_an_idle_confirmed_home(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))

    collector.step_once()

    assert len(started) == 1
    task, kw = started[0]
    assert task == "guild_rewards"  # schedule order: guild before event, one start per tick
    assert kw["entry"] == "home" and kw["trigger"] == "auto" and kw["battle_live"] is False
    assert collector._auto_routine_next_at[task] >= time.monotonic() + 59 * 60, "same interval as in battle"
    assert collector.battle_menu_status()["next_auto_sec"]["event_missions"] == 0.0


def test_auto_does_not_fire_while_a_scan_is_queued(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path, screen_name="home")
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    monkeypatch.setattr(screens, "identify", lambda frame, *a, **kw: screens.Screen("home", {"has_resume": True}))
    collector._scanner.request_scan(scope="cards", battle_live=True, queue_if_battle=True)  # waits: paused run
    assert collector._scanner.queued

    collector.step_once()

    assert started == []


def test_auto_does_not_fire_on_game_stats_or_unknown(monkeypatch, tmp_path):
    for name in ("game_stats", "unknown", "cards", "modules"):
        collector, _state = _home_collector(monkeypatch, tmp_path, screen_name=name)
        started: list = []
        monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
        collector.step_once()
        assert started == [], name
        assert collector._auto_routine_next_at["event_missions"] == 0.0, "an off-Home tick keeps the routine due"


def test_s5_auto_waits_while_nav_verifies_its_last_tap(monkeypatch, tmp_path):
    """Sol S5: nav clears pending_action when it taps, then verifies the post-condition later."""
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    collector._cfg["run_flow"]["auto_home"] = True  # nav is on
    collector._nav._expected_next = ("home",)  # it just tapped GAME STATS -> HOME ...
    collector._nav.cooldown_until = time.monotonic() + 60.0  # ... and verifies once its cooldown ends
    assert collector._nav.pending_action is None

    collector.step_once()

    assert started == []


def test_r2_s5_nav_expectation_never_sticks_with_run_flow_off(monkeypatch, tmp_path):
    """A GAME STATS -> HOME expectation left behind (the scan took Home, then released it) must not block Home auto."""
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    collector._nav._expected_next, collector._nav._expected_from = ("home",), "game_stats"
    assert collector._nav.owns_screen()

    collector.step_once()  # run flow off, nothing queued
    collector._home_auto_check_at = 0.0
    collector.step_once()

    assert not collector._nav.owns_screen()
    assert started, "Home auto runs once nav has nothing outstanding"


def test_r2_s5_nav_verifies_the_home_frame_before_a_scan_takes_it(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._cfg["routines"].update(auto_claim_event=False, auto_claim_guild=False)
    collector._nav._expected_next, collector._nav._expected_from = ("home",), "game_stats"
    collector._scanner.request_scan(scope="cards", battle_live=True, queue_if_battle=True)
    assert collector._scanner.queued

    collector.step_once()  # Home confirmed: the scan starts on this frame

    assert collector._scanner.running or not collector._scanner.queued
    assert collector._nav._expected_next is None, "nav settled its GAME STATS -> HOME tap on the Home frame"
    assert collector._nav.step_failures == 0


def test_r3_s5_scan_handoff_verifies_nav_on_the_scanners_screen_not_a_second_read(monkeypatch, tmp_path):
    """Sol: the scanner read `home`, a second OCR read said `unknown`, and nav counted a verify failure."""
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._cfg["routines"].update(auto_claim_event=False, auto_claim_guild=False)
    reads = iter(["home"])
    monkeypatch.setattr(screens, "identify", lambda f, *a, **kw: screens.Screen(next(reads, "unknown")))
    collector._nav._expected_next, collector._nav._expected_from = ("home",), "game_stats"
    collector._scanner.request_scan(scope="cards", battle_live=True, queue_if_battle=True)

    collector.step_once()

    assert collector._nav._expected_next is None
    assert collector._nav.step_failures == 0


def test_auto_waits_while_the_home_ad_gem_is_mid_tap(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    started: list = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append(task))
    collector._home_ad_verify_at = 10**9

    collector.step_once()

    assert started == []


def test_auto_history_fires_from_an_idle_confirmed_home(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._cfg["routines"].update(auto_claim_event=False, auto_claim_guild=False, auto_sync_history=True)
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))

    collector.step_once()

    assert [(t, kw["entry"], kw["trigger"]) for t, kw in started] == [("history", "home", "auto")]


# --- Home right-rail Battle History ----------------------------------------


@pytest.mark.parametrize("shift", [(0, 0), (-4, -4), (4, 4), (-4, 4), (4, -4)])
def test_home_history_icon_seen_matches_clock_glyph_with_drift_and_at_half_res(shift):
    dx, dy = shift
    frame = np.zeros(_SHAPE, dtype=np.uint8)
    bx, by, bw, bh = screens.REF_HOME_HISTORY
    _draw_home_history_icon(frame, rect=(bx + dx, by + dy, bw, bh))
    assert geometry.home_history_icon_seen(frame)
    if shift == (0, 0):
        half = cv2.resize(frame, (540, 1280), interpolation=cv2.INTER_AREA)
        assert geometry.home_history_icon_seen(half)


@pytest.mark.parametrize("case", ["blank", "dimmed", "no_hands", "two_bars"])
def test_home_history_icon_seen_fails_closed_when_glyph_missing_dimmed_or_wrong(case):
    frame = np.zeros(_SHAPE, dtype=np.uint8)
    if case == "dimmed":
        _draw_home_history_icon(frame, bright=100)  # popup dim over Home
    elif case == "no_hands":
        _draw_home_history_icon(frame, hands=False)
    elif case == "two_bars":
        _draw_home_history_icon(frame, bars=2)
    assert not geometry.home_history_icon_seen(frame)


def test_home_history_target_and_overlay_fences():
    ok = screens.Target("home_history", screens.REF_HOME_HISTORY, "HISTORY", ("history",))
    assert screens.validate_target("home", ok, _SHAPE)
    for rect, label, expects in (
        ((983, 676, 79, 79), "HISTORY", ("history",)),  # Mail slot above
        ((400, 773, 79, 79), "HISTORY", ("history",)),
        (screens.REF_HOME_HISTORY, "CLAIM", ("history",)),
        (screens.REF_HOME_HISTORY, "HISTORY", ("guild",)),
    ):
        assert not screens.validate_target("home", screens.Target("home_history", rect, label, expects), _SHAPE)
    bar = "Tap To Return To Game"
    assert screens.identify_rail_overlay("BATTLE HISTORY", bar) == "history"
    assert screens.identify_rail_overlay("HISTORY", bar) is None
    assert screens.identify_rail_overlay("BATTLE HISTORY", "CLOSE") is None
    assert screens.validate_target("history", screens.Target("return", screens.REF_BATTLE_RETURN_BAR, bar, ("home",)), _SHAPE)
    assert not screens.validate_target("history", screens.Target("event_claim", (200, 700, 300, 100), "CLAIM", ("history",)), _SHAPE)


def test_home_history_opens_reads_stores_and_returns_to_home(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, history_icon=True)
    ctrl.start("history", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons == ["battle_menu:home_open_history", "battle_menu:return_history"]
    open_pt = taps[0][0]
    hx, hy, hw, hh = screens.REF_HOME_HISTORY
    assert hx + _MARGIN <= open_pt[0] <= hx + hw - 1 - _MARGIN
    assert hy + _MARGIN <= open_pt[1] <= hy + hh - 1 - _MARGIN
    assert state["screen"] == "home"
    assert ctrl.error is None and ctrl.phase == "done"
    runs = ctrl._history_store.snapshot()["runs"]
    assert len(runs) == 1 and runs[0]["tier"] == 10 and runs[0]["wave"] == 8139


def test_home_history_refuses_tap_without_icon_or_with_text_in_slot(tmp_path, monkeypatch):
    for icon, slot_lines in ((False, ()), (True, [(800, 990, "BUY")])):
        ctrl, _state, taps, _logs, frame = _home_routine(
            tmp_path, monkeypatch, history_icon=icon, history_slot_lines=slot_lines
        )
        ctrl.start("history", battle_live=False, trigger="manual", entry="home")
        _run(ctrl, frame)
        assert taps == [], (icon, slot_lines)
        assert ctrl.active is False and ctrl.phase == "aborted"


def test_home_history_wrong_screen_after_open_returns_with_no_runs_stored(tmp_path, monkeypatch):
    ctrl, state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, history_icon=True, opens={"history": "guild"})
    ctrl.start("history", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    assert [r for _pt, r in taps] == ["battle_menu:home_open_history", "battle_menu:return_history"]
    assert ctrl.phase == "aborted" and "HISTORY" in (ctrl.error or "")
    assert state["screen"] == "home"
    assert ctrl._history_store.snapshot()["runs"] == []


def test_home_history_safe_tap_gate_rechecks_icon_on_the_tap_frame(tmp_path, monkeypatch):
    ctrl, _state, taps, _logs, frame = _home_routine(tmp_path, monkeypatch, history_icon=False)
    ctrl.start("history", battle_live=False, trigger="manual", entry="home")
    tgt = screens.Target("home_history", screens.REF_HOME_HISTORY, "HISTORY", ("history",))
    pt = (screens.REF_HOME_HISTORY[0] + 40, screens.REF_HOME_HISTORY[1] + 40)
    assert ctrl._home_tap_refusal(pt, frame, tgt) == "Battle History icon not confirmed on this frame"
    assert ctrl._safe_tap(pt, frame, reason="battle_menu:home_open_history", input_display=None, target=tgt) is None
    assert taps == [] and ctrl.phase == "aborted"


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize(("hdr", "bar"), [("HISTORY", "Tap To Return To Game"), ("BATTLE HISTORY", "")])
def test_history_swipes_require_verified_battle_history_overlay(tmp_path, monkeypatch, entry, hdr, bar):
    """Fable item 9: History swipes are gated by identify_rail_overlay(hdr, bar) == 'history' for both entries."""
    ctrl, state, _taps, _logs, frame = _home_routine(
        tmp_path, monkeypatch, history_icon=True, header=hdr, bar=bar
    )
    swipes: list[str] = []
    ctrl._swipe = lambda *a, **kw: swipes.append(kw.get("reason", "")) or {"ok": True}
    ctrl.start("history", battle_live=(entry == "battle"), trigger="manual", entry=entry)
    state["screen"], ctrl.phase = "history", "work"
    _run(ctrl, frame)
    assert swipes == []
    assert ctrl.phase == "aborted"


def test_auto_daily_fires_from_an_idle_confirmed_home(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._cfg["routines"].update(auto_claim_event=False, auto_claim_guild=False, auto_claim_daily=True)
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))

    collector.step_once()

    assert [(t, kw["entry"], kw["trigger"]) for t, kw in started] == [("daily_quests", "home", "auto")]


def test_battle_auto_routines_still_use_the_side_menu(monkeypatch, tmp_path):
    collector, _state = _home_collector(monkeypatch, tmp_path)
    collector._frames.frame = _battle_frame()
    started: list[tuple] = []
    monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw)))
    collector.battle_live = True

    collector._step_auto_routines(1000.0)

    assert len(started) == 1
    task, kw = started[0]
    assert kw.get("battle_live") is True and kw.get("entry", "battle") == "battle"


_ROW_AT_RIGHT_END = [(196, 803, "completed 7/35"), (447, 130, "15"), (447, 324, "20"), (447, 521, "25"), (447, 718, "30"), (447, 917, "35"), (523, 30, "0/8 Missions")]
_ROW_AT_LEFT_END = [(196, 803, "completed 7/35"), (448, 137, "5"), (447, 323, "10"), (447, 521, "15"), (447, 714, "20"), (447, 912, "25"), (523, 30, "0/8 Missions")]
_ROW_LEFT_DONE = [line for line in _ROW_AT_LEFT_END if line[2] != "5"]


def test_r1_s5_the_routine_swipes_to_an_off_screen_chest_claims_it_and_a_new_run_swipes_again(tmp_path, monkeypatch):
    """Sol r1 S5: the row sits at its right end; one swipe brings chest 5 in, it is claimed, the run returns. The
    glow is drawn at the left-end positions, where chest 5's box sits after the swipe."""
    ctrl, state, taps, _logs, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[_ROW_AT_RIGHT_END, _ROW_AT_LEFT_END, _ROW_LEFT_DONE], chest_art=False
    )
    _draw_unlocked_chest(frame, 137 + 22, 448 - 78)
    swipes: list[str] = []

    def swipe(start, end, f, **kw):
        swipes.append(kw.get("reason", ""))
        if kw.get("reason", "").startswith("battle_menu:scroll_weekly_"):
            state["daily_page"] = 1
        return {"x1": start[0], "y1": start[1], "x2": end[0], "y2": end[1]}

    ctrl._swipe = swipe
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert swipes == ["battle_menu:scroll_weekly_1"]
    assert reasons == ["battle_menu:home_open_daily_quests", "battle_menu:claim_weekly_5", "battle_menu:return_daily_quests"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1

    # A second run starts from a fresh cursor: the row is back at its right end and it swipes again
    state["daily_page"] = 0
    ctrl.start("daily_quests", battle_live=False, trigger="manual", entry="home")
    _run(ctrl, frame)
    assert swipes == ["battle_menu:scroll_weekly_1", "battle_menu:scroll_weekly_1"]


def test_daily_restores_weekly_row_then_missions_without_reclaiming(tmp_path, monkeypatch):
    left, right = [
        [(196, 803, "completed 35/35"), *row[1:-1], _DAILY_DONE[1], (1185, 43, "Reach wave 50")]
        for row in (_ROW_AT_LEFT_END, _ROW_AT_RIGHT_END)
    ]
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[left, right, left], chest_art=False
    )
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append((start, end))
        if start[1] == end[1]:
            state["daily_page"] += 1
        return {"ok": True}

    ctrl._swipe = swipe
    ctrl.start("daily_quests", battle_live=False, entry="home")
    _run(ctrl, frame)
    assert state["daily_page"] == 2
    assert swipes[:2] == [((850, 465), (200, 465)), ((200, 465), (850, 465))]
    assert len(swipes) == 3 and swipes[2][0][1] < swipes[2][1][1]
    assert [r for _, r in taps] == ["battle_menu:home_open_daily_quests", "battle_menu:return_daily_quests"]
    assert ctrl.last_result["claimed"] == 0


_MEMBERS_LIST = [
    (834, 727, "Total Contribution: 0"), (915, 45, "MEMBERS"), (915, 925, "30/30"),
    (1015, 190, "Player one"), (1075, 190, "Member"), (1168, 190, "Player two"), (1225, 190, "Leader"),
]


def test_guild_restores_only_inside_members_list_and_stops_when_still(tmp_path, monkeypatch):
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, guild_page=_MEMBERS_LIST)
    swipes = []

    def swipe(start, end, f, **kw):
        assert ctrl.phase == "return_to_game" and ctrl._return_attempts == 0
        swipes.append((start, end))
        return {"ok": True}

    ctrl._swipe = swipe
    ctrl.start("guild_rewards", battle_live=False, entry="home")
    _run(ctrl, frame)
    (start, end), = swipes
    assert 980 < start[1] < end[1] < 2380 and start[0] == end[0] < 800
    assert state["screen"] == "home" and ctrl.last_result["claimed"] == 0
    assert len(taps) == 2


_DAILY_SCROLLED = [(196, 803, "completed 0/35"), *_ROW_AT_LEFT_END[1:], (1185, 43, "Reach wave 50")]
_EVENT_SCROLLED = [(970, 950, "1/3"), (1010, 43, "Reach wave 60")]


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("swipe_result", ["lands", "list_does_not_move", "refused", "raises"])
@pytest.mark.parametrize("task", ["history", "daily_quests", "guild_rewards", "event_missions"])
def test_a_finished_routine_leaves_whatever_its_restore_scroll_does(tmp_path, monkeypatch, task, swipe_result, entry):
    """The scroll back is optional: its failure never claims again, loses the result or keeps the screen open."""
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, battle=entry == "battle", chest_art=False, guild_page=_MEMBERS_LIST,
        daily_pages=[_DAILY_SCROLLED], event_pages=[_EVENT_SCROLLED, _EVENT_PAGE],
    )
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append(kw["reason"])
        if swipe_result == "raises":
            raise OSError("adb socket closed")
        if swipe_result == "refused":
            return None
        if swipe_result == "lands":
            state["event_page"] = 1
        return {"ok": True}

    ctrl._swipe_fn = swipe
    ctrl.start(task, battle_live=entry == "battle", entry=entry)
    ctrl.phase, ctrl._page = "return_to_game", 2
    ctrl._claims_done = 2
    section = {"history": "history", "daily_quests": "daily", "guild_rewards": "guild", "event_missions": "event"}[task]
    state["screen"] = section
    _run(ctrl, frame, steps=60)

    assert swipes and all(r.startswith(f"battle_menu:restore_{section}_") for r in swipes)
    assert len(swipes) <= (1 if swipe_result == "refused" else 2)
    assert [r for _, r in taps if "claim" in r] == []
    assert ctrl.phase == "done" and ctrl.error is None
    assert task == "history" or ctrl.last_result["claimed"] == 2
    assert state["screen"] == "home"  # the harness's name for the screen the return bar leads to, the battle included
    assert ctrl.left_overlay is None


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("unreadable", [1, 2, 3, None])
def test_an_unreadable_return_bar_gets_more_looks_before_the_routine_gives_up(tmp_path, monkeypatch, entry, unreadable):
    """From the battle one bad frame ended the routine with its screen left open; from Home it looked again."""
    ctrl, state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, battle=entry == "battle", guild_page=_GUILD_CHAT
    )
    ctrl.start("guild_rewards", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified = "return_to_game", "guild", True
    looks = []
    grab, read = ctrl._grab, ctrl._read_return_bar

    def new_look(*a, **kw):
        looks.append(1)
        return grab(*a, **kw)

    ctrl._grab = new_look
    ctrl._read_return_bar = lambda f: "" if unreadable is None or len(looks) <= unreadable else read(f)
    _run(ctrl, frame)

    returns = [r for _, r in taps if r == "battle_menu:return_guild_rewards"]
    if unreadable is None:
        assert returns == [] and ctrl.phase == "aborted" and ctrl.left_overlay == "guild"
        assert 4 <= len(looks) <= 6
    else:
        assert len(returns) == 1 and ctrl.phase == "done" and ctrl.error is None


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("before", ["unreadable_bar", "cancel", "sent_tap", "aborting"])
@pytest.mark.parametrize("label", ["$4.99", "BUY 10 GEMS", "CONFIRM", "Special offer"])
def test_a_prompt_on_any_look_blocks_the_return_tap(tmp_path, monkeypatch, entry, before, label):
    """The bar reads through a dialog's dim, so every look that could end in a tap checks the whole frame, not the first."""
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, battle=entry == "battle", guild_page=_GUILD_CHAT
    )
    ctrl.start("guild_rewards", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified = "return_to_game", "guild", True
    if before == "unreadable_bar":
        read = ctrl._read_return_bar
        ctrl._read_return_bar = lambda f: ""
        assert ctrl.step(frame, 100.0) and not taps
        ctrl._read_return_bar = read
    elif before == "cancel":
        ctrl.cancel()
    elif before == "sent_tap":
        ctrl._arm_return_tap()
    else:
        ctrl._abort_via_return("failed")
    lines = ctrl._read_lines
    ctrl._read_lines = lambda img, **kw: [*lines(img, **kw), *([(1090, 580, label)] if img.shape == frame.shape else [])]
    for i in range(12):
        ctrl.step(frame, 105.0 + 5 * i)
    assert not taps and ctrl.phase == "aborted" and ctrl.left_overlay is None


_RELIC_REVEAL = [(358, 850, "SKIP"), (1439, 224, "New Rare Relic"), (1629, 334, "Hot Chocolate"), (1945, 495, "0K")]


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("how", ["cancel", "abort", "normal"])
@pytest.mark.parametrize("prompt_first", [False, True])
def test_a_relic_reveal_while_leaving_goes_to_the_popup_escape(tmp_path, monkeypatch, entry, how, prompt_first):
    """Its SKIP and OK are no prompt: left to the person, it would hold harvesting."""
    pages = [[*_EVENT_PAGE, (1090, 580, "SKIP")], _EVENT_PAGE]
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=entry == "battle", event_pages=pages)
    monkeypatch.setitem(_POPUP_LINES, "relic_reveal", _RELIC_REVEAL)
    ctrl.start("event_missions", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified, ctrl._claim_attempts = "return_to_game", "event", True, 1
    if how == "cancel":
        ctrl.cancel()
    elif how == "abort":
        ctrl._abort_via_return("x")
    if prompt_first:  # the reveal's SKIP drawn before the rest of it
        assert ctrl.step(frame, 95.0)
    state["popup"] = "relic_reveal"
    _run(ctrl, frame)
    assert not taps and ctrl.phase == "aborted" and ctrl.left_overlay == "event"


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("task,actual", [
    ("guild_rewards", "event"), ("guild_rewards", "daily"), ("history", "event"), ("history", "daily"), ("daily_quests", "event"),
])
def test_a_wrong_screen_is_left_by_its_own_text_rules(tmp_path, monkeypatch, entry, task, actual):
    """Event Boost's price and "Buy 1 workshop upgrades" are those screens' own text, whichever one the task meant."""
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, battle=entry == "battle", event_pages=[[*_EVENT_DONE, (700, 850, "$4.99")]], daily_pages=[_DAILY_PAGE]
    )
    ctrl.start(task, battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified = "work", actual, True
    _run(ctrl, frame)
    assert state["screen"] == "home" and [r for _, r in taps] == [f"battle_menu:return_{task}"]


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("message", ["ok", "No", "anyone gonna buy the pack?", "that costs $5"])
@pytest.mark.parametrize("how", ["cancel", "tab_fails"])
def test_guild_chat_is_no_prompt(tmp_path, monkeypatch, entry, message, how):
    chat = [*_GUILD_CHAT, (290, 57, "Members"), (900, 157, message)]
    ctrl, state, _, _, frame = _home_routine(
        tmp_path, monkeypatch, battle=entry == "battle", guild_page=chat, members_tab_works=False
    )
    ctrl.start("guild_rewards", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified = "work", "guild", True
    if how == "cancel":
        ctrl.cancel()
    _run(ctrl, frame)
    assert state["screen"] == "home"


@pytest.mark.parametrize("line", [(1090, 580, "$4.99"), (1500, 300, "OK"), (900, 157, "SPECIAL OFFER"), (2360, 157, "BUY"),
                                  (1500, 157, "CANCEL CONFIRM"), (1500, 157, "CANCEL")])
def test_a_dialog_over_guild_chat_is_still_a_prompt(line):
    assert prompt_over("guild", [*_GUILD_CHAT, line], (2560, 1080, 3)) is not None
    assert prompt_over("guild", [*_GUILD_CHAT[:3], (900, 157, "OK")], (2560, 1080, 3)) is not None  # no composer: not Chat


@pytest.mark.parametrize("name", ["OK", "$hadow", "$5 man", "No", "Buy low"])
@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize("cancel", [False, True])
def test_a_guild_members_name_is_no_prompt(tmp_path, monkeypatch, name, entry, cancel):
    page = [ln if ln[2] != "Player one" else (ln[0], ln[1], name) for ln in _MEMBERS_LIST]
    ctrl, state, _, _, frame = _home_routine(tmp_path, monkeypatch, battle=entry == "battle", guild_page=page)
    ctrl._swipe = lambda *a, **kw: None
    ctrl.start("guild_rewards", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"], ctrl._home_overlay_verified = "return_to_game", "guild", True
    if cancel:
        ctrl.cancel()
    _run(ctrl, frame)
    assert state["screen"] == "home" and ctrl.phase != "aborted"


@pytest.mark.parametrize("line", [(1090, 580, "OK"), (1300, 190, "OK"), (1015, 580, "$4.99"), (1100, 190, "Confirm")])
def test_a_dialog_over_the_members_list_is_still_a_prompt(line):
    assert prompt_over("guild", [*_MEMBERS_LIST, line], (2560, 1080, 3)) is not None


@pytest.mark.parametrize("case", ["cancel", "abort", "sent", "chat", "wrong", "bar", "owed", "refused"])
def test_guild_restore_skips_unsafe_frames_and_never_retries_refusal(tmp_path, monkeypatch, case):
    page = _GUILD_CHAT if case == "chat" else _MEMBERS_LIST
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, guild_page=page, header="EVENT" if case == "wrong" else None,
        bar="" if case == "bar" else "Tap To Return To Game",
    )
    swipes = []
    ctrl._swipe = lambda *a, **kw: swipes.append(kw["reason"])
    ctrl.start("guild_rewards", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "guild", "return_to_game"
    ctrl.cursor.contribution_seen = True
    if case == "cancel":
        ctrl.cancel()
    if case == "abort":
        ctrl._abort_via_return("failed")
    if case == "sent":
        ctrl._arm_return_tap()
    if case == "owed":
        ctrl._unrevealed_claim = {"reveal_due": 0}
    _run(ctrl, frame)
    assert len(swipes) == int(case == "refused")
    assert not ctrl.active
    if case == "refused":
        assert state["screen"] == "home"


@pytest.mark.parametrize("entry", ["home", "battle"])
@pytest.mark.parametrize(("partial", "start_y"), [
    ([(400, 43, "RELICS"), (970, 950, "1/3"), (1010, 43, "Reach wave 60")], 1022),
    ([
        (376, 43, "Buy 80 cards"), (475, 369, "COMPLETED"),
        (640, 43, "Kill 150.00K fast enemies"), (740, 369, "COMPLETED"), (2243, 265, "New missions in 15h 23m"),
    ], 652),
])
def test_event_restore_rechecks_each_frame_and_stops_at_the_free_row(tmp_path, monkeypatch, entry, partial, start_y):
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, event_pages=[partial, _EVENT_PAGE])
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append((start, end))
        state["event_page"] += 1
        return {"ok": True}

    ctrl._swipe = swipe
    ctrl.start("event_missions", battle_live=entry == "battle", entry=entry)
    ctrl.phase, state["screen"] = "return_to_game", "event"
    ctrl.step(frame, 100.0)
    assert swipes == [((540, start_y), (540, start_y + 900))] and not taps
    ctrl.step(frame, 102.0)
    assert [reason for _, reason in taps] == ["battle_menu:return_event_missions"]
    assert len(swipes) == 1


@pytest.mark.parametrize(("label", "marker"), [
    ("BUY", (475, 369, "COMPLETED")),
    ("Buy 80 gems", (475, 369, "COMPLETED")),
    ("Buy 80 cards now", (475, 369, "COMPLETED")),
    ("Buy 80 cards", (475, 369, "CLAIM")),
    ("Buy 80 cards", (740, 369, "COMPLETED")),
    ("Buy 80 cards", (475, 43, "COMPLETED")),
])
def test_event_restore_refuses_unverified_buy_at_top(label, marker):
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    assert prompt_over("event", [(376, 43, label), marker], frame.shape)


def test_daily_restore_after_weekly_reset_stops_on_a_dirty_number_band(tmp_path, monkeypatch):
    low = [(196, 803, "completed 0/35"), *_ROW_AT_RIGHT_END[1:]]
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, daily_pages=[low, low + [(450, 200, "BUY 10 GEMS")]], chest_art=False
    )
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append((start, end))
        state["daily_page"] += 1
        return {"ok": True}

    ctrl._swipe = swipe
    ctrl.start("daily_quests", battle_live=False, entry="home")
    _run(ctrl, frame)
    assert swipes == [((200, 465), (850, 465))]
    assert state["screen"] == "home" and ctrl.last_result["claimed"] == 0


@pytest.mark.parametrize("label", [
    "Special offer", "$4.99", "EUR 4.99", "BUY 10 GEMS", "50 GEMS", "Gems 50", "Confirm purchase?", "CANCEL",
])
def test_restore_on_a_dialog_never_swipes_or_taps_the_bar_underneath(tmp_path, monkeypatch, label):
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, guild_page=_MEMBERS_LIST + [(1090, 580, label)]
    )
    swipes = []
    ctrl._swipe = lambda *a, **kw: swipes.append(kw["reason"])
    ctrl.start("guild_rewards", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "guild", "return_to_game"
    ctrl._home_overlay_verified = True
    _run(ctrl, frame)
    assert not swipes and not taps
    assert ctrl.phase == "aborted" and ctrl.left_overlay is None


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("bad_reads", [1, 3])
def test_a_prompt_read_that_does_not_last_is_checked_again_not_an_abort(tmp_path, monkeypatch, battle, bad_reads):
    """Live 2026-12-30: one read of the settling Event list looked like a purchase prompt. The frames saved 1, 12 and 60 s
    later were clear, but the routine had aborted and the Event screen held the game for over five hours."""
    ctrl, state, taps, logs, frame = _home_routine(
        tmp_path, monkeypatch, battle=battle, event_pages=[[*_EVENT_PAGE, (1090, 580, "50 GEMS")], _EVENT_PAGE]
    )
    ctrl.start("event_missions", battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase = "event", "return_to_game"
    for i in range(bad_reads):
        assert ctrl.step(frame, 100.0 + 5 * i) and not taps
    state["event_page"] = 1
    _run(ctrl, frame)
    assert ctrl.error is None and [r for _pt, r in taps][-1] == "battle_menu:return_event_missions"
    assert [e.get("text") for e in logs if e.get("event") == "battle_menu_restore_blocked"] == ["50 GEMS"] * bad_reads


def test_a_prompt_read_only_now_and_then_gets_no_tap(tmp_path, monkeypatch):
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, event_pages=[[*_EVENT_PAGE, (1090, 580, "50 GEMS")], _EVENT_PAGE]
    )
    ctrl.start("event_missions", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    for i in range(12):
        state["event_page"] = i % 2
        ctrl.step(frame, 100.0 + 5 * i)
    assert not taps and ctrl.phase == "aborted" and "50 GEMS" in ctrl.error


@pytest.mark.parametrize("how", ["ocr_error", "header"])
def test_an_unread_look_right_after_a_prompt_is_no_clear_look(tmp_path, monkeypatch, how):
    from towerpilot import ocr

    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, event_pages=[[*_EVENT_PAGE, (1090, 580, "50 GEMS")], _EVENT_PAGE]
    )
    ctrl.start("event_missions", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    assert ctrl.step(frame, 100.0)
    state["event_page"] = 1
    real = ctrl._read_header

    def unread(f):
        if how == "ocr_error":
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return ""

    assert ctrl.step(frame, 105.0) and not taps  # one clear look
    ctrl._read_header = unread
    assert ctrl.step(frame, 110.0) and not taps
    ctrl._read_header = real
    assert ctrl.step(frame, 115.0) and not taps  # the count starts again
    _run(ctrl, frame)
    assert ctrl.error is None and [r for _pt, r in taps] == ["battle_menu:return_event_missions"]


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("bad", ["ocr_error", "empty"])
@pytest.mark.parametrize("clear_first", [0, 1])
@pytest.mark.parametrize("task", ["event_missions", "guild_rewards"])
def test_a_failed_full_read_after_a_prompt_is_never_one_of_the_two_clear_looks(
    tmp_path, monkeypatch, task, clear_first, bad, battle
):
    from towerpilot import ocr

    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=battle)
    swipes = []
    ctrl._swipe_fn = lambda *a, **kw: swipes.append(kw["reason"])
    ctrl.start(task, battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase = _OVERLAY[task], "return_to_game"
    real, script = ctrl._read_lines, ["prompt", *["clear"] * clear_first, bad, bad]
    now = {"kind": "clear"}

    def read(img, **kw):
        if img.shape != frame.shape or now["kind"] == "clear":
            return real(img, **kw)
        if now["kind"] == "ocr_error":
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return [] if now["kind"] == "empty" else [*real(img, **kw), (1090, 580, "50 GEMS")]

    ctrl._read_lines = read
    for i, now["kind"] in enumerate(script):
        assert ctrl.step(frame, 100.0 + 5 * i)
        assert not taps and not swipes, (i, now["kind"])
    now["kind"] = "clear"
    assert ctrl.step(frame, 150.0) and not taps and not swipes  # the first clear look of two


@pytest.mark.parametrize("battle", [False, True])
def test_a_cancel_after_a_prompt_still_waits_for_two_clear_looks(tmp_path, monkeypatch, battle):
    prompt = [*_EVENT_PAGE, (1090, 580, "50 GEMS")]
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=battle, event_pages=[prompt, _EVENT_PAGE])
    ctrl.start("event_missions", battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase = "event", "return_to_game"
    assert ctrl.step(frame, 100.0)
    ctrl.cancel()
    assert ctrl.step(frame, 105.0) and not taps  # the prompt is still up
    state["event_page"] = 1
    assert ctrl.step(frame, 110.0) and not taps  # one clear look
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == ["battle_menu:return_event_missions"] and ctrl.active is False


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("how", ["reward_ocr_error", "relic_box", "capture"])
def test_a_step_that_ends_before_the_check_restarts_the_two_clear_looks(tmp_path, monkeypatch, how, battle):
    from towerpilot import ocr

    task = "guild_rewards" if how == "reward_ocr_error" else "event_missions"
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=battle)
    swipes = []
    ctrl._swipe_fn = lambda *a, **kw: swipes.append(kw["reason"])
    ctrl.start(task, battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase = _OVERLAY[task], "return_to_game"
    ctrl._claim_attempts = 1  # a Guild run that claimed checks for a late reveal first
    real, now = ctrl._read_lines, {"kind": "prompt"}

    def read(img, **kw):
        if img.shape == frame.shape and now["kind"] == "prompt":
            return [*real(img, **kw), (1090, 580, "50 GEMS")]
        if img.shape == frame.shape and now["kind"] == "bad" and how == "reward_ocr_error":
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return real(img, **kw)

    def closes(rt, *a):
        rt._next_step_at = 0.0
        return True

    ctrl._read_lines = read
    monkeypatch.setattr("towerpilot.routines.event.relic_dialog", lambda *a: "box" if how == "relic_box" and now["kind"] == "bad" else None)
    monkeypatch.setattr("towerpilot.routines.event.close_relic_dialog", closes)
    grab = ctrl._verified_grab_and_fg
    ctrl._verified_grab_and_fg = lambda: None if how == "capture" and now["kind"] == "bad" else grab()
    for i, now["kind"] in enumerate(["prompt", "clear", "bad", "clear"]):
        assert ctrl.step(frame, 100.0 + 5 * i)
        assert not taps and not swipes, (i, now["kind"])
    assert ctrl.step(frame, 130.0) and (taps or swipes)


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("how", ["abort", "hard_cancel"])
@pytest.mark.parametrize("prompt", [False, True])
def test_an_abort_while_clear_looks_are_owed_leaves_the_overlay_to_the_person(tmp_path, monkeypatch, prompt, how, battle):
    # The popup escape checks less than the restore does: it would tap the return bar with the prompt still up
    page = [*_EVENT_PAGE, (1090, 580, "50 GEMS")] if prompt else _EVENT_PAGE
    ctrl, state, _taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=battle, event_pages=[page])
    ctrl.start("event_missions", battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase, ctrl._home_overlay_verified = "event", "return_to_game", True
    if prompt:
        assert ctrl.step(frame, 100.0)
    if how == "abort":
        ctrl._abort("game out of front")
    else:
        ctrl.cancel(hard=True, stall_reason="stuck")
    assert ctrl.active is False and ctrl.left_overlay == (None if prompt else "event")


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("failed_reads", [1, 3, 99])
@pytest.mark.parametrize("task", ["event_missions", "guild_rewards"])
def test_a_failed_full_read_gets_more_looks_before_the_return_tap(tmp_path, monkeypatch, task, failed_reads, battle):
    from towerpilot import ocr

    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=battle)
    ctrl.start(task, battle_live=battle, **({} if battle else {"entry": "home"}))
    state["screen"], ctrl.phase = _OVERLAY[task], "return_to_game"
    real, left = ctrl._read_lines, [failed_reads]

    def read(img, **kw):
        if img.shape == frame.shape and left[0]:
            left[0] -= 1
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return real(img, **kw)

    ctrl._read_lines = read
    for i in range(min(failed_reads, 3)):
        assert ctrl.step(frame, 90.0 + 3 * i) and not taps
    _run(ctrl, frame)  # reads that never recover do not strand the routine: the bar's own read still gates the tap
    assert [r for _pt, r in taps] == [f"battle_menu:return_{task}"] and ctrl.error is None


def test_a_prompt_behind_a_failed_full_read_blocks_the_return_tap(tmp_path, monkeypatch):
    from towerpilot import ocr

    page = [*_EVENT_PAGE, (1090, 580, "50 GEMS")]
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, battle=True, event_pages=[page])
    ctrl.start("event_missions", battle_live=True)
    state["screen"], ctrl.phase = "event", "return_to_game"
    real, left = ctrl._read_lines, [1]

    def read(img, **kw):
        if img.shape == frame.shape and left[0]:
            left[0] -= 1
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return real(img, **kw)

    ctrl._read_lines = read
    _run(ctrl, frame)
    assert not taps and ctrl.phase == "aborted" and "50 GEMS" in ctrl.error


def test_looks_that_never_settle_after_a_prompt_are_bounded(tmp_path, monkeypatch):
    ctrl, state, taps, _, frame = _home_routine(
        tmp_path, monkeypatch, event_pages=[[*_EVENT_PAGE, (1090, 580, "50 GEMS")], _EVENT_PAGE]
    )
    ctrl.start("event_missions", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    assert ctrl.step(frame, 100.0)
    state["event_page"], grab = 1, ctrl._verified_grab_and_fg
    for i in range(60):
        ctrl._verified_grab_and_fg = (lambda: None) if i % 2 else grab
        if not ctrl.step(frame, 105.0 + 5 * i):
            break
    assert not taps and ctrl.phase == "aborted" and "50 GEMS" in ctrl.error


def test_a_prompt_that_stays_is_named_and_its_frame_saved(tmp_path, monkeypatch):
    saved = []
    monkeypatch.setattr("towerpilot.reference_frames.save_reference_frame", lambda f, kind, **kw: saved.append(kind))
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, event_pages=[[*_EVENT_PAGE, (1090, 580, "50 GEMS")]])
    ctrl.start("event_missions", battle_live=False, entry="home")
    state["screen"], ctrl.phase = "event", "return_to_game"
    _run(ctrl, frame)
    assert not taps and ctrl.phase == "aborted" and ctrl.left_overlay is None
    assert "dialog or purchase prompt" in ctrl.error and "50 GEMS" in ctrl.error
    assert saved == ["restore_blocked"]


@pytest.mark.parametrize(("text", "x", "blocked"), [
    ("Buy 10 battle upgrades", 43, False),
    ("Buy IO battle upgrades", 43, False),  # live 2026-12-24: how WinRT read that mission; the screen was never left
    ("Buy S workshop upgrades", 43, False),
    ("Buy IO battle upgrades", 400, True),  # not where a mission's description sits
    ("Buy IO gems", 43, True),
    ("Buy Starter Pack", 43, True),
    ("Buy", 43, True),
])
def test_a_buy_mission_is_no_purchase_prompt_however_its_count_is_read(text, x, blocked):
    assert (prompt_over("daily", [(1185, x, text)], (2560, 1080, 3)) is not None) is blocked


@pytest.mark.parametrize("settles", [True, False])
def test_event_restore_waits_after_the_drag_before_checking_the_offer(tmp_path, monkeypatch, settles):
    # The normal Boost price bounced down past y=1200 on the way back to the top, then settled at y=1118.
    mid = [(970, 950, "1/3"), (1010, 43, "Reach wave 60")]
    bouncing = [(1405 if t == "$14.99" else y, x, t) for y, x, t in _EVENT_PAGE]
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, event_pages=[mid, bouncing, _EVENT_PAGE])
    ctrl._step_delay_sec = 1.0
    clock = [100.0]
    monkeypatch.setattr("towerpilot.routines.engine.time.monotonic", lambda: clock[0])
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append(kw["reason"])
        clock[0] += 1.1  # by the time the input completes, a deadline based on tick start has expired
        state["event_page"] = 1
        return {"ok": True}

    ctrl._swipe = swipe
    ctrl.start("event_missions", battle_live=False, entry="home")
    ctrl.phase, state["screen"] = "return_to_game", "event"
    ctrl.step(frame, clock[0])
    assert ctrl.next_step_at == pytest.approx(102.1)
    clock[0] = 101.3
    ctrl.step(frame, clock[0])
    assert ctrl.active and not taps and ctrl._return_attempts == 0
    if settles:
        state["event_page"] = 2
    clock[0] = 102.2
    ctrl.step(frame, clock[0])
    assert swipes == ["battle_menu:restore_event_1"]
    if settles:
        assert [reason for _, reason in taps] == ["battle_menu:return_event_missions"]
    else:
        for i in range(1, 6):  # a price that stays is a prompt, once it was read again
            ctrl.step(frame, clock[0] + 5 * i)
        assert ctrl.phase == "aborted" and not taps and ctrl.left_overlay is None


def test_a_work_scroll_starts_its_settle_delay_when_the_swipe_ends(tmp_path, monkeypatch):
    # Live 2026-12-12/28: capture, OCR and the blocking swipe used up a delay counted from the tick's start, so the
    # next read came mid-glide and 25 of 26 Event claims right after a scroll missed
    mid = [(970, 950, "1/3"), (1010, 43, "Reach wave 60")]
    ctrl, state, taps, _, frame = _home_routine(tmp_path, monkeypatch, event_pages=[mid, _EVENT_PAGE])
    clock = [100.0]
    monkeypatch.setattr("towerpilot.routines.engine.time.monotonic", lambda: clock[0])
    swipes = []

    def swipe(start, end, f, **kw):
        swipes.append(kw["reason"])
        clock[0] += 1.1
        return {"ok": True}

    ctrl._swipe_fn = swipe
    ctrl.start("event_missions", battle_live=False, entry="home")
    ctrl.phase, state["screen"] = "work", "event"
    ctrl.step(frame, 100.0)
    assert swipes == ["battle_menu:scroll_event_top_1"]
    assert ctrl.next_step_at == pytest.approx(101.1 + 0.8)
