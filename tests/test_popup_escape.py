"""Info popups a stray tap opens over the battle: identified on a fresh frame and closed with one battlefield tap.

The OCR lines are the live reads of the two popups seen on 2026-11-30 (All Coins Bonuses, Black Hole info).
"""
from __future__ import annotations

import time

import cv2
import pytest

from tests.support.fakes import SpyTapper, battle_frame, blank_frame, make_collector, record_adb_taps
from towerpilot import detectors, ocr, screens
from towerpilot.routines import event
from towerpilot.routines.geometry import reveal_dismiss
from towerpilot.runtime import popup_escape

SHAPE = (2560, 1080, 3)

COIN_LINES = [
    (39, 36, "$ 125.51B"), (114, 27, "@ 55.61T"), (200, 95, "18379"), (683, 996, "TLE"), (699, 886, "x"),
    (910, 310, "All Coins Bonuses"), (1043, 250, "Disable ads"), (1118, 734, "x2.oo"), (1119, 249, "Starter pack"),
    (1193, 250, "Epic pack"), (1193, 733, "x3.oo"), (1268, 248, "Active cards"), (1344, 250, "Modules"),
    (1418, 250, "Difficulty Tier"), (1494, 248, "Themes Bonus"), (1568, 250, "Relics Bonus"),
    (1644, 250, "Enhancement Bonus"), (1719, 250, "Dissonant Coin Bonus"), (1794, 248, "Total bonus"),
    (2163, 677, "+1 Health Regen"), (2320, 37, "'2 459.15B F"), (2320, 250, "1.21 T/ s @ xgzo.ag"),
    (2362, 574, "Wave 4977"), (2369, 850, "223.72Q V"),
]
UW_LINES = [
    (48, 459, "964 / 1016"), (113, 27, "@ 47.91T"), (200, 95, "18331"), (272, 25, "(0"), (521, 786, "o"),
    (534, 493, "O"), (649, 395, "Black Hole"), (902, 176, "Create a Black Hole for 28s. Pulls Enemies"),
    (948, 350, "within 58.00m Range."), (1041, 244, "Size"), (1042, 724, "58.00m"), (1085, 245, "Duration"),
    (1128, 244, "Cooldown"), (1248, 389, "Enhancements"), (1481, 145, "On Kill in Black Hole: Grants Bonus Coins."),
    (1879, 146, "Black Hole - Size Module Effect"), (2080, 58, "Golden Tower"), (2080, 576, "Poison Swamp"),
    (2289, 575, "Spotlight"), (2290, 59, "Black Hole"), (2317, 383, "53.00m"),
]
FIELD = detectors.scale_rect(screens.REF_INFO_POPUP_FIELD, SHAPE)


# ---- identification -------------------------------------------------------------------------------------------


@pytest.mark.parametrize("lines,name,title", [(COIN_LINES, "coin_bonuses", "All Coins Bonuses"), (UW_LINES, "uw_info", "Black Hole")])
def test_the_live_popups_are_identified_with_the_battlefield_close_target(lines, name, title):
    scr = screens.identify_battle_info_popup(lines, SHAPE)
    assert scr.name == name and scr.facts["title"] == title
    target = scr.targets["close"]
    assert target.name == "battlefield" and target.rect == FIELD
    assert screens.validate_target(scr.name, target, SHAPE)


def test_the_close_target_is_never_the_x_over_exit_battle():
    target = screens.identify_battle_info_popup(COIN_LINES, SHAPE).targets["close"]
    ex, ey, ew, eh = detectors.scale_rect((850, 640, 230, 110), SHAPE)  # REF_FORBIDDEN_EXIT
    x, y, w, h = target.rect
    assert x + w < ex or y + h < ey


@pytest.mark.parametrize(
    "extra",
    [
        (1300, 300, "BUY"),  # spend text inside the popup
        (1300, 300, "$4.99"),  # a price outside the HUD counters
        (1300, 300, "Surrender"),
        (1300, 300, "Special Offer"),
        (430, 260, "Wave 12"),  # text in the battlefield spot
    ],
)
def test_any_spend_promo_or_field_text_fails_closed(extra):
    for base in (COIN_LINES, UW_LINES):
        assert screens.identify_battle_info_popup(base + [extra], SHAPE).name == "unknown"


@pytest.mark.parametrize("extra", [(1500, 300, "GAME STATS"), (1500, 300, "TOURNAMENT"), (1950, 450, "HOME"), (1950, 450, "YES")])
def test_another_screens_words_refuse_the_popup(extra):
    for base in (COIN_LINES, UW_LINES):
        assert screens.identify_battle_info_popup(base + [extra], SHAPE).name == "unknown"


def test_the_side_menu_caption_behind_the_dialog_is_background_only():
    full = [ln for ln in COIN_LINES if ln[2] != "TLE"] + [(683, 880, "EXIT BATTLE")]
    assert screens.identify_battle_info_popup(full, SHAPE).name == "coin_bonuses"
    assert screens.identify_battle_info_popup(full + [(1300, 300, "EXIT BATTLE")], SHAPE).name == "unknown"
    assert screens.identify_battle_info_popup(UW_LINES + [(683, 880, "EXIT BATTLE")], SHAPE).name == "uw_info"


def test_the_title_must_be_centred_and_the_coin_rows_present():
    off_centre = [(y, 40 if t == "All Coins Bonuses" else x, t) for y, x, t in COIN_LINES]
    assert screens.identify_battle_info_popup(off_centre, SHAPE).name == "unknown"
    rows = {"Disable ads", "Starter pack", "Epic pack", "Active cards", "Modules", "Difficulty Tier", "Themes Bonus",
            "Relics Bonus", "Enhancement Bonus", "Dissonant Coin Bonus"}
    two_rows = [ln for ln in COIN_LINES if ln[2] not in rows or ln[2] in ("Modules",)]
    assert screens.identify_battle_info_popup(two_rows, SHAPE).name == "unknown"  # only Modules + Total bonus
    uw_off = [(y, 40 if t == "Black Hole" and y < 700 else x, t) for y, x, t in UW_LINES]
    assert screens.identify_battle_info_popup(uw_off, SHAPE).name == "unknown"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [(910, 310, "All Coins Bonuses"), (1000, 300, "All Coins Bonuses")],  # two titles
        [(400, 310, "All Coins Bonuses")],  # a dialog this high could cover the battlefield spot
        [(649, 395, "Black Hole"), (1248, 389, "Enhancements"), (1300, 389, "Enhancements")],
        [(649, 395, "Black Hole"), (700, 395, "Spotlight"), (1248, 389, "Enhancements")],  # two UW titles
        [(1248, 389, "Enhancements"), (2290, 59, "Black Hole")],  # UW name only below the dialog (the UW panel)
        [(910, 310, "All Coins Bonuses"), (1248, 389, "Enhancements"), (649, 395, "Black Hole")],  # both kinds
        [(900, 300, "GAME STATS"), (1700, 600, "HOME"), (1700, 150, "RETRY")],
    ],
)
def test_anything_but_one_known_popup_is_unknown(lines):
    assert screens.identify_battle_info_popup(lines, SHAPE).name == "unknown"


def test_validate_target_accepts_only_the_exact_battlefield_spot():
    good = screens.Target("battlefield", FIELD, "battlefield", ("battle",))
    assert screens.validate_target("coin_bonuses", good, SHAPE)
    x, y, w, h = FIELD
    assert not screens.validate_target("coin_bonuses", screens.Target("battlefield", (x, y + 300, w, h), "battlefield", ("battle",)), SHAPE)
    assert not screens.validate_target("uw_info", screens.Target("close", FIELD, "X", ("battle",)), SHAPE)
    assert not screens.validate_target("battle", good, SHAPE)
    assert not screens.validate_target("unknown", good, SHAPE)


# ---- the collector step ---------------------------------------------------------------------------------------


@pytest.fixture
def col(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, frames = make_collector(frame=battle_frame())
    collector.running = True
    collector._tapper = SpyTapper()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(collector, "log", lambda msg, **kw: events.append((msg, kw)))
    notes: list[str] = []
    monkeypatch.setattr(collector, "_notify", lambda msg, title="Tower Pilot": notes.append(msg))
    reads = {"lines": COIN_LINES}
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [list(reads["lines"])])
    collector._frames_obj = frames
    collector._events, collector._notes, collector._reads = events, notes, reads
    return collector


def _obscure(col, now=100.0):
    left = col._battle_menu.left_overlay
    col._track_popup_watch(True, now - 10.0)  # the battle HUD was on screen
    col._battle_menu.left_overlay = left  # (a routine started from that HUD may then have aborted over its overlay)
    col._frames_obj.set_frame(blank_frame())  # then dimmed by a popup
    col._track_popup_watch(False, now)
    col._nav.current_screen = "unknown"


def test_a_popup_after_the_battle_hud_gets_one_battlefield_tap(col):
    _obscure(col)
    assert col._tick_info_popup(blank_frame(), 101.0) is False  # still settling
    assert col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC) is True
    (tap,) = col._tapper.calls
    x, y, w, h = FIELD
    assert tap["reason"] == "popup_escape:coin_bonuses"
    assert x + 16 <= tap["x"] <= x + w - 16 and y + 16 <= tap["y"] <= y + h - 16
    kinds = [kw.get("event") for _m, kw in col._events]
    assert "tap_sent" in kinds and "info_popup_tap" in kinds and "info_popup_closed" not in kinds
    col._track_popup_watch(True, 200.0)  # the battle HUD came back: now it counts as closed
    assert [kw.get("event") for _m, kw in col._events][-1] == "info_popup_closed"


def test_taps_are_spaced_and_bounded_then_notify(col):
    _obscure(col)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(10):
        col._tick_info_popup(blank_frame(), now)
        now += 1.0
    assert len(col._tapper.calls) == 2  # one read per _POPUP_CHECK_SEC
    for _ in range(30):
        col._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert len(col._tapper.calls) == popup_escape._POPUP_MAX_TAPS
    assert len(col._notes) == 1


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c, "running", False),
        lambda c: setattr(c._nav, "current_screen", "game_stats"),  # the run ended: nav owns it
        lambda c: setattr(c._nav, "current_screen", "home"),
        lambda c: c._reads.update(lines=COIN_LINES + [(1300, 300, "BUY")]),
        lambda c: c._reads.update(lines=[(900, 300, "GAME STATS")]),
        lambda c: c._frames_obj.set_frame(battle_frame()),  # the HUD came back on the fresh frame
        lambda c: setattr(c, "_check_foreground", lambda disp: (False, "com.android.systemui")),
    ],
)
def test_no_tap_unless_a_known_popup_is_up_and_the_game_in_front(col, setup):
    _obscure(col)
    setup(col)
    for i in range(5):
        col._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert col._tapper.calls == []


def test_an_obscured_spell_from_off_battle_is_never_watched(col):
    col._track_popup_watch(False, 90.0)  # no battle HUD before: Home, GAME STATS, a scan...
    col._frames_obj.set_frame(blank_frame())
    col._nav.current_screen = "unknown"
    for i in range(5):
        col._tick_info_popup(blank_frame(), 100.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert col._tapper.calls == []


def test_the_hud_coming_back_ends_the_episode_and_resets_the_budget(col):
    _obscure(col)
    col._popup_taps = popup_escape._POPUP_MAX_TAPS
    col._track_popup_watch(True, 120.0)
    assert col._popup_watch_from is None and col._popup_taps == 0


def test_step_once_closes_the_popup_before_the_navigator_runs(col, monkeypatch):
    monkeypatch.setattr(screens, "identify", lambda frame, **kw: screens.Screen("unknown", {}, {}))
    nav_calls: list[int] = []
    monkeypatch.setattr(col, "_tick_navigator", lambda frame, now: nav_calls.append(1) or False)
    clock = {"t": 1000.0}
    monkeypatch.setattr(popup_escape, "_POPUP_SETTLE_SEC", 0.0)
    import towerpilot.collector as collector_mod

    monkeypatch.setattr(collector_mod.time, "monotonic", lambda: clock["t"])
    col.step_once()  # battle HUD on screen
    col._frames_obj.set_frame(blank_frame())
    clock["t"] += 1.0
    col.step_once()  # popup up: the escape taps and consumes the tick
    assert [c["reason"] for c in col._tapper.calls] == ["popup_escape:coin_bonuses"]
    assert nav_calls == []


# ---- every dispatched tap is logged ----------------------------------------------------------------------------


def test_every_dispatched_tap_gets_one_log_line(col):
    frame = battle_frame()
    col._dispatch_menu_tap((500, 600), frame, reason="nav:home")
    col._dispatch_tap((500, 1200), frame, "floating_gem:vision", input_display=None, display_resolved=True)
    sent = [(m, kw) for m, kw in col._events if kw.get("event") == "tap_sent"]
    assert [kw["reason"] for _m, kw in sent] == ["nav:home", "floating_gem:vision"]
    assert [kw["gate"] for _m, kw in sent] == ["menu", "battle"]
    assert sent[0][0].startswith("[tap][nav:home] (")


def test_a_refused_tap_is_not_logged_as_sent(col, monkeypatch):
    from towerpilot.input import TapRefused

    def refuse(*a, **kw):
        raise TapRefused("rate limit")

    monkeypatch.setattr(col._tapper, "tap", refuse)
    col._dispatch_tap((540, 1200), battle_frame(), "ad_gem:ocr", display_resolved=True)
    col._dispatch_menu_tap((540, 1200), battle_frame(), reason="nav:home")
    kinds = [kw.get("event") for _m, kw in col._events]
    assert "tap_sent" not in kinds and kinds.count("tap_refused") == 2


def test_a_frame_that_changes_during_ocr_gets_no_tap(col, monkeypatch):
    _obscure(col)
    changed = blank_frame()
    x, y, w, h = screens.identify_battle_info_popup(COIN_LINES, SHAPE).facts["title_box"]
    changed[y : y + h, x : x + w] = 255

    def ocr_then_change(crops, **kw):
        col._frames_obj.set_frame(changed)  # the popup closed (or changed) while OCR ran
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_change)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []


def test_the_game_leaving_the_front_during_ocr_gets_no_tap(col, monkeypatch):
    _obscure(col)
    front = {"ok": True}
    monkeypatch.setattr(col, "_check_foreground", lambda disp: (front["ok"], "ok" if front["ok"] else "systemui"))

    def ocr_then_leave(crops, **kw):
        front["ok"] = False
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_leave)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []


def test_failed_sends_count_against_the_budget(col, monkeypatch):
    sends: list[str] = []
    monkeypatch.setattr(col, "_dispatch_menu_tap", lambda pt, frame, **kw: sends.append(kw["reason"]) or None)
    _obscure(col)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(10):
        col._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert len(sends) == popup_escape._POPUP_MAX_TAPS
    assert len(col._notes) == 1


def test_no_failure_notice_when_the_last_tap_worked(col):
    _obscure(col)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(popup_escape._POPUP_MAX_TAPS):
        col._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert len(col._tapper.calls) == popup_escape._POPUP_MAX_TAPS
    col._track_popup_watch(True, now)  # the third tap closed it
    col._tick_info_popup(blank_frame(), now + popup_escape._POPUP_CHECK_SEC)
    assert col._notes == []


class _SwipeSpy:
    def __init__(self, dry_run=False):
        self.dry_run = dry_run

    def swipe(self, serial, x1, y1, x2, y2, *, duration_ms, cfg, input_display=None, reason="", frame_size=None, stop_event=None):
        return {"x1": x1 + 3, "y1": y1 - 2, "x2": x2 + 1, "y2": y2 + 4, "reason": reason, "dry_run": self.dry_run, "dispatched": not self.dry_run}


def test_swipes_log_the_endpoints_actually_sent_and_dry_runs_log_nothing(col):
    col._tapper = _SwipeSpy()
    col._dispatch_menu_swipe((900, 420), (250, 420), battle_frame(), reason="battle_menu:scroll_weekly_1")
    (msg, kw) = [(m, k) for m, k in col._events if k.get("event") == "tap_sent"][0]
    assert kw["start"] == [903, 418] and kw["end"] == [251, 424] and kw["kind"] == "swipe"
    assert msg == "[swipe][battle_menu:scroll_weekly_1] (903,418)->(251,424) -> sent"
    col._events.clear()
    col._tapper = _SwipeSpy(dry_run=True)
    col._dispatch_menu_swipe((900, 420), (250, 420), battle_frame(), reason="x")
    assert not any(k.get("event") == "tap_sent" for _m, k in col._events)



def test_a_change_in_the_battlefield_spot_during_ocr_gets_no_tap(col, monkeypatch):
    _obscure(col)
    changed = blank_frame()
    x, y, w, h = FIELD
    changed[y + 20 : y + h - 20, x + 20 : x + w - 20] = 255  # a BUY button slid into the spot

    def ocr_then_change(crops, **kw):
        col._frames_obj.set_frame(changed)
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_change)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []


@pytest.mark.parametrize("fragment", ["TLE", "TTLE", "ATTLE", "EXIT BATTLE", "END ROUND"])
def test_exit_caption_pieces_refuse_outside_the_side_menu_column(fragment):
    assert screens.identify_battle_info_popup(COIN_LINES + [(1300, 300, fragment)], SHAPE).name == "unknown"
    assert screens.identify_battle_info_popup(UW_LINES + [(1300, 300, fragment)], SHAPE).name == "unknown"


def test_no_stuck_notice_when_the_popup_closed_during_the_last_read(col, monkeypatch):
    _obscure(col)
    col._popup_taps = popup_escape._POPUP_MAX_TAPS

    def ocr_then_close(crops, **kw):
        col._frames_obj.set_frame(battle_frame())  # the HUD came back while OCR ran
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_close)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._notes == [] and col._popup_notified is False


def test_a_send_whose_reply_failed_is_logged_as_sent_unconfirmed(col, monkeypatch):
    from towerpilot.input import TapRefused

    def sent_then_failed(*a, **kw):
        try:
            raise TimeoutError("adb reply timed out")
        except TimeoutError as exc:
            raise TapRefused("ADB tap failed: adb reply timed out", sent=True) from exc

    def refused_before_send(*a, **kw):
        raise TapRefused("rate limit")

    monkeypatch.setattr(col._tapper, "tap", sent_then_failed)
    col._dispatch_menu_tap((540, 1200), battle_frame(), reason="nav:home")
    sent = [kw for _m, kw in col._events if kw.get("event") == "tap_sent"]
    assert len(sent) == 1 and sent[0]["delivery"] == "unconfirmed" and (sent[0]["x"], sent[0]["y"]) == (540, 1200)
    assert any(kw.get("event") == "tap_refused" for _m, kw in col._events)
    col._events.clear()
    monkeypatch.setattr(col._tapper, "tap", refused_before_send)
    col._dispatch_tap((540, 1200), battle_frame(), "ad_gem:ocr", display_resolved=True)
    assert not any(kw.get("event") == "tap_sent" for _m, kw in col._events)


def test_a_small_change_under_the_tap_point_during_ocr_gets_no_tap(col, monkeypatch):
    """Sol r3 S1: a 40x40 patch under the sampled point barely moves the whole spot's mean (here ~8 of 12)."""
    _obscure(col)
    x, y, w, h = FIELD
    pt = (x + w // 2, y + h // 2)
    monkeypatch.setattr(detectors, "sample_strict_interior_point", lambda rect, **kw: pt)
    changed = blank_frame()
    changed[pt[1] - 20 : pt[1] + 20, pt[0] - 20 : pt[0] + 20] = changed[pt[1], pt[0]].astype(int) + 100
    assert popup_escape._same_region(blank_frame(), changed, FIELD)  # the whole spot alone would pass

    def ocr_then_change(crops, **kw):
        col._frames_obj.set_frame(changed)
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_change)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []


@pytest.mark.parametrize("fragment", ["TLE", "TTLE", "ATTLE", "EXIT BATTLE", "END ROUND"])
def test_exit_caption_pieces_refuse_inside_the_hud_counters_too(fragment):
    assert screens.identify_battle_info_popup(COIN_LINES + [(50, 50, fragment)], SHAPE).name == "unknown"
    assert screens.identify_battle_info_popup(UW_LINES + [(50, 50, fragment)], SHAPE).name == "unknown"


class _FakeAdbSocket:
    """Scripted ADB server: replies in order; an Exception item is raised by recv."""

    def __init__(self, replies):
        self.replies, self.sent = list(replies), []

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def settimeout(self, t):
        pass

    def sendall(self, data):
        self.sent.append(data)

    def recv(self, n):
        if not self.replies:
            return b""
        item = self.replies[0]
        if isinstance(item, Exception):
            raise item
        out, rest = item[:n], item[n:]
        if rest:
            self.replies[0] = rest
        else:
            self.replies.pop(0)
        return out


def _adb_error(monkeypatch, sock_or_exc):
    from towerpilot import adb

    def connect(*a, **kw):
        if isinstance(sock_or_exc, Exception):
            raise sock_or_exc
        return sock_or_exc

    monkeypatch.setattr(adb.socket, "create_connection", connect)
    with pytest.raises(Exception) as ei:
        adb.exec_out("127.0.0.1:16384", "input swipe 1 2 3 4 90")
    return ei.value


def test_adb_marks_an_error_as_sent_only_once_the_command_was_written(monkeypatch):
    """Sol r3 S6: a refused connection never wrote the input; a lost reply after the exec write may have run."""
    from towerpilot.adb import AdbCommandUnconfirmed as Unconfirmed

    assert not isinstance(_adb_error(monkeypatch, ConnectionRefusedError("refused")), Unconfirmed)
    fail = b"FAIL" + b"%04x" % 14 + b"device offline"
    assert not isinstance(_adb_error(monkeypatch, _FakeAdbSocket([b"OKAY", fail])), Unconfirmed)
    assert isinstance(_adb_error(monkeypatch, _FakeAdbSocket([b"OKAY", TimeoutError("no reply")])), Unconfirmed)
    assert isinstance(_adb_error(monkeypatch, _FakeAdbSocket([b"OKAY"])), Unconfirmed)  # closed before the exec reply
    assert isinstance(_adb_error(monkeypatch, _FakeAdbSocket([b"OKAY", b"OKAY", TimeoutError("output")])), Unconfirmed)


@pytest.mark.parametrize(
    "shell_result,logged",
    [
        (ConnectionRefusedError("refused"), False),  # nothing reached the device
        (b"Error: bad display", True),  # the device ran the input command and answered with an error
        ("sent-timeout", True),  # the exec went out, its reply never came
    ],
)
def test_every_dispatcher_logs_tap_sent_exactly_when_the_input_reached_the_device(col, monkeypatch, shell_result, logged):
    from towerpilot import adb
    from towerpilot.input import Tapper

    def shell(serial, cmd, **kw):
        if shell_result == "sent-timeout":
            raise adb.AdbCommandUnconfirmed("no reply after the command was sent")
        if isinstance(shell_result, Exception):
            raise shell_result
        return shell_result

    monkeypatch.setattr(adb, "shell", shell)
    col._tapper = Tapper()
    col._max_taps_per_sec = 1000.0
    frame = battle_frame()
    col._dispatch_tap((540, 1200), frame, "floating_gem:vision", display_resolved=True)
    col._dispatch_menu_tap((540, 1200), frame, reason="nav:home")
    col._dispatch_menu_swipe((900, 420), (250, 420), frame, reason="scroll")
    sent = [kw for _m, kw in col._events if kw.get("event") == "tap_sent"]
    assert len(sent) == (3 if logged else 0)
    assert all(kw["delivery"] == "unconfirmed" for kw in sent)


def _change_around_sampled_point(col, monkeypatch, half, delta):
    """OCR returns the popup, then the frame changes by `delta` in a (2*half+1)^2 square on the sampled point."""
    x, y, w, h = FIELD
    pt = (x + w // 2, y + h // 2)
    monkeypatch.setattr(detectors, "sample_strict_interior_point", lambda rect, **kw: pt)
    changed = blank_frame()
    changed[pt[1] - half : pt[1] + half + 1, pt[0] - half : pt[0] + half + 1] = changed[pt[1], pt[0]].astype(int) + delta

    def ocr_then_change(crops, **kw):
        col._frames_obj.set_frame(changed)
        return [list(COIN_LINES)]

    monkeypatch.setattr(ocr, "read_lines", ocr_then_change)
    return pt, changed


def test_a_change_over_every_press_coordinate_gets_no_tap(col, monkeypatch):
    """Sol r4 S1: a 15x15 change exactly over the jitter-and-drift footprint passed the wider patch's mean."""
    _obscure(col)
    reach = popup_escape._TAP_REACH_PX
    pt, changed = _change_around_sampled_point(col, monkeypatch, reach, 100)
    r = reach + 16
    assert popup_escape._same_region(blank_frame(), changed, (pt[0] - r, pt[1] - r, 2 * r + 1, 2 * r + 1))
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []


def test_the_stuck_notice_comes_before_the_tap_point_checks(col, monkeypatch):
    """Sol r4 S9: changes under every sampled point kept the notice from ever firing after the last try."""
    _obscure(col)
    col._popup_taps = popup_escape._POPUP_MAX_TAPS
    _change_around_sampled_point(col, monkeypatch, popup_escape._TAP_REACH_PX, 100)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert len(col._notes) == 1 and col._tapper.calls == []


# ---- an Event / Guild / Daily Missions screen a routine left open over the battle ------------------------------

BAR = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, SHAPE)
LIVE_EVENT_HEADER = "EVENT - HOWLING WOLF"  # live OCR of the battle-opened Event screen's header crop (2026-11-30)
LIVE_BAR = "Tap To Return To Game"  # ...and of its return bar crop


@pytest.fixture
def ovl(col, monkeypatch):
    """The collector with no info popup on screen; the overlay's header and bar crops read from `_texts`."""
    col._reads["lines"] = []
    col._battle_menu.left_overlay = "event"  # a routine opened from the battle aborted over its Event overlay
    col._texts = {"header": LIVE_EVENT_HEADER, "bar": LIVE_BAR}
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: [col._texts["header"], col._texts["bar"]])
    return col


@pytest.mark.parametrize(
    "header,name", [(LIVE_EVENT_HEADER, "event"), ("GUILD", "guild"), ("DAILY MISSIONS", "daily"), ("STORE USD", "store")]
)
def test_an_overlay_left_over_the_battle_gets_one_return_bar_tap(ovl, header, name):
    ovl._texts["header"] = header
    ovl._battle_menu.left_overlay = name
    _obscure(ovl)
    assert ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC) is True
    (tap,) = ovl._tapper.calls
    x, y, w, h = BAR
    assert tap["reason"] == f"popup_escape:overlay_{name}"
    assert x + 16 <= tap["x"] <= x + w - 16 and y + 16 <= tap["y"] <= y + h - 16
    taps = [kw for _m, kw in ovl._events if kw.get("event") == "info_popup_tap"]
    assert len(taps) == 1 and taps[0]["popup"] == f"overlay_{name}"


@pytest.mark.parametrize(
    "header,bar",
    [
        ("EVENT BOOST $14.99", LIVE_BAR),  # the paid promo over the Event screen
        ("EVENT - HOWLING WOLF BUY", LIVE_BAR),  # spend text in the header
        ("SPECIAL OFFER", LIVE_BAR),
        ("EVENT GUILD", LIVE_BAR),  # two headers at once
        ("BATTLE HISTORY", LIVE_BAR),  # an overlay out of scope
        (LIVE_EVENT_HEADER, "Tap To Return"),  # partial bar label
        (LIVE_EVENT_HEADER, "RETURN TO GAME"),
        (LIVE_EVENT_HEADER, ""),  # no bar
        (LIVE_EVENT_HEADER, "Tap To Return To Game $4.99"),
    ],
)
def test_no_overlay_tap_without_one_allowlisted_header_and_the_full_bar_label(ovl, header, bar):
    ovl._texts.update(header=header, bar=bar)
    _obscure(ovl)
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert ovl._tapper.calls == []


@pytest.mark.parametrize("when", ["first_read", "dispatch_frame"])
def test_no_store_recovery_tap_with_a_price_across_its_bar(ovl, monkeypatch, when):
    """The bar crop reads clean, but the first or the dispatch frame's full read has a price 41px above the bar."""
    ovl._texts["header"], ovl._battle_menu.left_overlay = "STORE USD", "store"
    clean = [(114, 31, "STORE USD"), (2293, 262, "$4.99"), (2438, 235, LIVE_BAR)]
    reads = iter([clean] if when == "dispatch_frame" else [])  # then the price 41px above the bar
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [list(next(reads, clean + [(2349, 300, "BUY $4.99")]))])
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)  # the clean frame would tap here
    assert ovl._tapper.calls == []


def test_no_overlay_tap_while_the_battle_hud_shows(ovl):
    _obscure(ovl)
    ovl._frames_obj.set_frame(battle_frame())
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


@pytest.mark.parametrize("region", ["header", "bar"])
def test_an_overlay_that_changes_during_ocr_gets_no_tap(ovl, monkeypatch, region):
    from towerpilot.routines.geometry import REF_OVERLAY_HEADER

    _obscure(ovl)
    changed = blank_frame()
    x, y, w, h = detectors.scale_rect(REF_OVERLAY_HEADER, SHAPE) if region == "header" else BAR
    changed[y : y + h, x : x + w] = 255

    def ocr_then_change(crops, **kw):
        ovl._frames_obj.set_frame(changed)  # the screen changed while OCR ran
        return [ovl._texts["header"], ovl._texts["bar"]]

    monkeypatch.setattr(ocr, "read_texts", ocr_then_change)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


def test_an_overlay_that_stays_after_three_taps_is_reported_once(ovl):
    _obscure(ovl)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(10):
        ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert len(ovl._tapper.calls) == popup_escape._POPUP_MAX_TAPS
    assert len(ovl._notes) == 1
    assert [kw.get("event") for _m, kw in ovl._events].count("info_popup_stuck") == 1


def test_the_overlay_closing_ends_the_episode(ovl):
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    ovl._track_popup_watch(True, 120.0)  # battle HUD back: the post-condition
    assert [kw.get("event") for _m, kw in ovl._events][-1] == "info_popup_closed"
    assert ovl._popup_watch_from is None and ovl._popup_taps == 0


def test_a_bar_that_reads_differently_on_the_dispatch_frame_gets_no_tap(ovl, monkeypatch):
    reads = iter([[LIVE_EVENT_HEADER, LIVE_BAR], [LIVE_EVENT_HEADER, "BUY $4.99"]])
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: next(reads))
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


def test_an_offer_dialog_over_the_overlay_gets_no_tap(ovl):
    ovl._reads["lines"] = [(1200, 300, LIVE_EVENT_HEADER), (1250, 300, "SPECIAL OFFER"), (2450, 540, LIVE_BAR)]
    _obscure(ovl)
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert ovl._tapper.calls == []


def test_a_dialog_opening_during_the_bar_reread_gets_no_tap(ovl, monkeypatch):
    calls = {"n": 0}

    def reread_then_dialog(crops, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # while the dispatch-frame bar was re-read, a dialog opened mid-screen
            dialog = blank_frame()
            dialog[900:1600, 100:980] = 200
            ovl._frames_obj.set_frame(dialog)
        return [LIVE_EVENT_HEADER, LIVE_BAR]

    monkeypatch.setattr(ocr, "read_texts", reread_then_dialog)
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


@pytest.mark.parametrize("left", ["event", "store"])  # the Store's dispatch-frame read is the last OCR (Sol r4 S10)
def test_the_game_leaving_the_front_during_the_bar_reread_gets_no_tap(ovl, monkeypatch, left):
    front = {"ok": True, "texts": 0, "lines": 0}
    monkeypatch.setattr(ovl, "_check_foreground", lambda disp: (front["ok"], "ok" if front["ok"] else "systemui"))
    ovl._texts["header"], ovl._battle_menu.left_overlay = ("STORE USD" if left == "store" else LIVE_EVENT_HEADER), left
    leave_on = "lines" if left == "store" else "texts"  # the 2nd read of this kind: Store dispatch frame / bar re-read

    def read(kind, crops):
        front[kind] += 1
        front["ok"] = front["ok"] and (kind, front[kind]) != (leave_on, 2)
        return [ovl._texts["header"], LIVE_BAR] if kind == "texts" else [[]]

    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: read("texts", crops))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: read("lines", crops))
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


def test_every_press_keeps_the_16px_inset_after_jitter_and_drift(ovl):
    _obscure(ovl)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(popup_escape._POPUP_MAX_TAPS):
        ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    x, y, w, h = BAR
    m = 16 + popup_escape._TAP_REACH_PX
    for tap in ovl._tapper.calls:
        assert x + m <= tap["x"] <= x + w - 1 - m and y + m <= tap["y"] <= y + h - 1 - m


def test_a_target_too_small_for_the_inset_gets_no_tap(ovl, monkeypatch):
    monkeypatch.setattr(detectors, "sample_strict_interior_point", lambda rect, **kw: None)  # e.g. a half-size frame
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


def test_a_known_screen_ends_the_episode_and_its_notice(ovl):
    _obscure(ovl)
    ovl._popup_taps, ovl._popup_notified, ovl._popup_seen = 3, True, True
    ovl._nav.current_screen = "home"
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert (ovl._popup_watch_from, ovl._popup_taps, ovl._popup_notified, ovl._popup_seen) == (None, 0, False, False)


def test_no_overlay_tap_unless_a_battle_routine_aborted_over_it(ovl):
    """The same screen opened from Home, or by hand, or left by a stop: no routine evidence, no tap."""
    ovl._battle_menu.left_overlay = None
    _obscure(ovl)
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert ovl._tapper.calls == []


def test_no_tap_on_a_different_overlay_than_the_routine_opened(ovl):
    ovl._battle_menu.left_overlay = "daily"  # Daily Missions aborted; the screen shows Event (opened some other way)
    _obscure(ovl)
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert ovl._tapper.calls == []


@pytest.mark.parametrize(
    "entry,phase,left",
    [
        ("battle", "work", "event"),
        ("battle", "return_to_game", "event"),
        ("battle", "open_target", None),  # may abort before its opening tap is sent
        ("battle", "open_menu", None),
        ("home", "work", "event"),
        ("home", "return_to_game", "event"),
        ("home", "verify_home_target", None),  # its header not verified yet
        ("home", "open_home_target", None),
    ],
)
def test_only_a_routine_aborting_past_its_verified_open_leaves_that_overlay(col, monkeypatch, entry, phase, left):
    from towerpilot.enums import RoutinePhase

    eng = col._battle_menu
    if entry == "home" and phase in ("work", "return_to_game"):
        _open_from_home(eng, monkeypatch)
    else:
        eng.start("event_missions", battle_live=True, entry=entry)
    eng.phase = RoutinePhase(phase)
    eng._abort("return bar not verified (saw '')")
    assert eng.left_overlay == left
    eng.start("daily_quests", battle_live=True)  # the next routine starts clean
    assert eng.left_overlay is None


def _open_from_home(eng, monkeypatch, task="event_missions", header=LIVE_EVENT_HEADER, bar=LIVE_BAR):
    """Start a Home-entry routine and pass its real VERIFY_HOME_TARGET step on the opened screen's crops."""
    from towerpilot.enums import RoutinePhase

    eng.start(task, battle_live=False, entry="home")
    eng.phase = RoutinePhase.VERIFY_HOME_TARGET
    monkeypatch.setattr(eng, "_verified_grab_and_fg", lambda: (blank_frame(), None))
    monkeypatch.setattr(eng, "_read_header", lambda frame: header)
    monkeypatch.setattr(eng, "_read_return_bar", lambda frame: bar)
    assert eng._step_verify_home_target(100.0) is True
    assert eng.phase == RoutinePhase.WORK


@pytest.mark.parametrize("how", ["cancel", "wrong_header"])
def test_a_home_routine_leaving_an_unverified_screen_leaves_no_overlay(col, monkeypatch, how):
    """Cancel during VERIFY_HOME_TARGET, or a wrong header there, reaches RETURN_TO_GAME with nothing verified."""
    from towerpilot.enums import RoutinePhase

    eng = col._battle_menu
    eng.start("event_missions", battle_live=False, entry="home")
    eng.phase = RoutinePhase.VERIFY_HOME_TARGET
    if how == "cancel":
        eng.cancel()
    else:
        monkeypatch.setattr(eng, "_verified_grab_and_fg", lambda: (blank_frame(), None))
        monkeypatch.setattr(eng, "_read_header", lambda frame: "GUILD")
        monkeypatch.setattr(eng, "_read_return_bar", lambda frame: LIVE_BAR)
        eng._step_verify_home_target(100.0)
    assert eng.phase == RoutinePhase.RETURN_TO_GAME
    eng._abort("Home not confirmed after leaving the overlay")
    assert eng.left_overlay is None


def test_the_abort_handoff_starts_the_episode_without_a_sampled_hud(ovl):
    """A routine can see the HUD before the collector samples it: the abort itself starts the bounded episode."""
    ovl._popup_watch_from, ovl._popup_last_hud = None, False
    ovl._nav.current_screen = "unknown"
    ovl._frames_obj.set_frame(blank_frame())  # the overlay the routine left open
    ovl._tick_info_popup(blank_frame(), 100.0)  # arms from the handoff
    assert ovl._popup_watch_from == 100.0
    assert ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC) is True


_LATE = 100.0 + popup_escape._POPUP_WATCH_SEC + 1.0


def test_an_overlay_that_becomes_readable_after_the_fast_watch_is_still_left(ovl):
    """Live 2026-12-30: a menu screen held the game for hours, because nothing looked again after ten minutes."""
    _obscure(ovl)
    header, ovl._texts["header"] = ovl._texts["header"], ""
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    while now < _LATE + 3600.0:
        ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert ovl._tapper.calls == [] and ovl._battle_menu.left_overlay == "event"
    ovl._texts["header"] = header
    for _ in range(20):
        ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert ovl._tapper.calls and ovl._tapper.calls[0]["reason"] == "popup_escape:overlay_event"


def test_the_slow_watch_reads_once_a_minute_and_keeps_the_tap_budget(ovl, monkeypatch):
    _obscure(ovl)
    reads = []
    lines = ocr.read_lines
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: reads.append(1) or lines(crops, **kw))
    ovl._popup_taps = popup_escape._POPUP_MAX_TAPS
    for i in range(600):
        ovl._tick_info_popup(blank_frame(), _LATE + i)
    assert 9 <= len(reads) <= 30  # up to three reads a look until the spent budget is reported
    assert ovl._tapper.calls == [] and len(ovl._notes) == 1


@pytest.mark.parametrize("end", ["hud", "home", "stop"])
def test_the_slow_watch_ends_with_its_screen(ovl, end):
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), _LATE)
    if end == "hud":
        ovl._track_popup_watch(True, _LATE + 1.0)
    elif end == "home":
        ovl._nav.current_screen = "home"
        ovl._tick_info_popup(blank_frame(), _LATE + 1.0)
    else:
        ovl.stop()
    assert ovl._battle_menu.left_overlay is None
    taps = len(ovl._tapper.calls)
    ovl._nav.current_screen = "unknown"
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), _LATE + 100.0 * (i + 1))
    assert len(ovl._tapper.calls) == taps


def test_unstick_reaches_no_other_screen_after_the_fast_watch(ovl):
    """Unstick leaves whichever screen is up: that wider permission ends with its ten minutes."""
    ovl._battle_menu.left_overlay = None
    ovl._frames_obj.set_frame(blank_frame())
    assert ovl.arm_unstick_escape(100.0)
    ovl._tick_info_popup(blank_frame(), _LATE)
    assert ovl._unstick_escape is False and ovl._tapper.calls == []


@pytest.mark.parametrize("pressed_at", [100.0, _LATE + 60.0])
def test_unstick_leaves_the_screen_that_is_up_not_the_one_recorded(ovl, pressed_at):
    """The record is the screen a routine meant to open: a wrong one must not limit the person's Unstick."""
    ovl._battle_menu.left_overlay = "guild"  # the Event screen is showing
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), pressed_at - 1.0)
    assert ovl._tapper.calls == []
    assert ovl.arm_unstick_escape(pressed_at)
    assert ovl._tick_info_popup(blank_frame(), pressed_at + popup_escape._POPUP_SETTLE_SEC) is True
    assert ovl._tapper.calls[0]["reason"] == "popup_escape:overlay_event"


@pytest.mark.parametrize("header,name", [(LIVE_EVENT_HEADER, "event"), ("GUILD", "guild"), ("DAILY MISSIONS", "daily"),
                                         ("BATTLE HISTORY", "history")])
@pytest.mark.parametrize("label", ["$4.99", "BUY 10 GEMS", "50 GEMS", "CONFIRM", "Special offer"])
@pytest.mark.parametrize("unstick", [False, True])
def test_no_return_tap_behind_a_prompt(ovl, header, name, label, unstick):
    """The bar reads through a dialog's dim: the routines' own prompt check holds here too, however long it stays."""
    ovl._texts["header"], ovl._battle_menu.left_overlay = header, name
    ovl._reads["lines"] = [(130, 340, header), (1090, 580, label)]
    _obscure(ovl)
    if unstick:
        assert ovl.arm_unstick_escape(100.0)
    for t in (100.0 + popup_escape._POPUP_SETTLE_SEC, 300.0, _LATE, _LATE + 3600.0):
        ovl._tick_info_popup(blank_frame(), t)
    assert ovl._tapper.calls == []


def test_guild_chat_does_not_block_the_return(ovl):
    ovl._texts["header"], ovl._battle_menu.left_overlay = "GUILD", "guild"
    ovl._reads["lines"] = [(114, 33, "GUILD"), (750, 157, "Korinth"), (820, 157, "ok"), (2330, 40, "Type a message...")]
    _obscure(ovl)
    assert ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC) is True


def test_unstick_closes_a_battle_popup_whatever_was_recorded_from_home(col, monkeypatch):
    col._battle_menu.left_overlay, col._battle_menu.entry = "event", "home"
    _obscure(col)
    col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert col._tapper.calls == []
    assert col.arm_unstick_escape(200.0)
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: [""] * len(crops))
    assert col._tick_info_popup(blank_frame(), 200.0 + popup_escape._POPUP_SETTLE_SEC) is True
    assert col._tapper.calls[0]["reason"] == "popup_escape:coin_bonuses"


def test_nothing_taps_late_once_unstick_led_to_a_known_screen(ovl):
    _obscure(ovl)
    ovl._unstick_escape, ovl._popup_taps, ovl._popup_verify_only = True, 1, True
    for i in range(5):
        ovl._tick_info_popup(blank_frame(), _LATE + 100.0 * i)
    assert ovl._tapper.calls == [] and ovl._battle_menu.left_overlay is None


def test_recognition_continues_after_the_stuck_notice(ovl):
    _obscure(ovl)
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(popup_escape._POPUP_MAX_TAPS + 1):
        ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert ovl._popup_notified and ovl._popup_seen
    ovl._texts["header"] = "SOMETHING ELSE"  # the screen changed to one nothing recognises
    ovl._tick_info_popup(blank_frame(), now)
    assert ovl._popup_seen is False and len(ovl._tapper.calls) == popup_escape._POPUP_MAX_TAPS


def test_the_battle_hud_back_clears_the_left_overlay(ovl):
    _obscure(ovl)
    ovl._track_popup_watch(True, 120.0)
    assert ovl._battle_menu.left_overlay is None


@pytest.mark.parametrize("final_change", ["small_dialog", "corner_dialog", "battle_hud"])
def test_a_final_frame_with_a_local_dialog_or_the_hud_gets_no_tap(ovl, monkeypatch, final_change):
    calls = {"n": 0}
    final = battle_frame() if final_change == "battle_hud" else blank_frame()
    if final_change == "small_dialog":
        final[1100:1350, 380:700] = 200  # 320x250: too small to move the whole frame's mean past the limit
        assert popup_escape._same_region(blank_frame(), final, (0, 0, SHAPE[1], SHAPE[0]))
    if final_change == "corner_dialog":
        final[1155:1405, 110:430] = 200  # 320x250 centred on the corner of four 270x320 tiles

    def reread_then_change(crops, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            ovl._frames_obj.set_frame(final)
        return [LIVE_EVENT_HEADER, LIVE_BAR]

    monkeypatch.setattr(ocr, "read_texts", reread_then_change)
    _obscure(ovl)
    ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert ovl._tapper.calls == []


def test_the_event_screens_own_boost_panel_does_not_block_the_return(ovl):
    # Live full-frame OCR of the battle-opened Event screen: its panel shows the boost offer and its price
    ovl._reads["lines"] = [(130, 340, LIVE_EVENT_HEADER), (920, 380, "EVENT BOOST + GEMS + RELICS"), (1135, 908, "$14.99")]
    _obscure(ovl)
    assert ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC) is True
    assert [t["reason"] for t in ovl._tapper.calls] == ["popup_escape:overlay_event"]


# ---- the same screens opened from Home and left open by an abort -------------------------------------------------


@pytest.fixture
def home_ovl(ovl, monkeypatch):
    """A routine started from Home aborted in WORK over the Event screen it opened; `_screen` is what identify reads."""
    eng = ovl._battle_menu
    _open_from_home(eng, monkeypatch)
    eng._abort("return bar not verified (saw '')")
    assert eng.left_overlay == "event"
    ovl._screen = {"name": "unknown", "reads": 0}

    def identify(frame, **kw):
        ovl._screen["reads"] += 1
        return screens.Screen(ovl._screen["name"], {}, {})

    monkeypatch.setattr(screens, "identify", identify)
    ovl._popup_watch_from, ovl._popup_last_hud = None, False  # off the battle all along: only the abort arms it
    ovl._nav.current_screen = "home"  # nav's last read, from before the routine opened the overlay
    ovl._frames_obj.set_frame(blank_frame())
    ovl._tick_info_popup(blank_frame(), 100.0)  # the abort handoff arms the episode
    assert ovl._popup_watch_from == 100.0
    return ovl


def test_an_overlay_left_over_home_returns_via_the_bar_with_post_condition_home(home_ovl):
    t = 100.0 + popup_escape._POPUP_SETTLE_SEC
    assert home_ovl._tick_info_popup(blank_frame(), t) is True
    (tap,) = home_ovl._tapper.calls
    x, y, w, h = BAR
    assert tap["reason"] == "popup_escape:overlay_event"
    assert x + 16 <= tap["x"] <= x + w - 16 and y + 16 <= tap["y"] <= y + h - 16
    assert "info_popup_closed" not in [kw.get("event") for _m, kw in home_ovl._events]  # not until Home is seen
    home_ovl._screen["name"] = "home"  # the bar took the game back to Home
    assert home_ovl._tick_info_popup(blank_frame(), t + popup_escape._POPUP_CHECK_SEC) is False
    closed = [kw for _m, kw in home_ovl._events if kw.get("event") == "info_popup_closed"]
    assert len(closed) == 1 and closed[0]["where"] == "home"
    assert home_ovl._popup_watch_from is None and home_ovl._battle_menu.left_overlay is None
    assert len(home_ovl._tapper.calls) == 1


def test_an_overlay_still_over_home_after_a_tap_gets_another_bounded_try(home_ovl):
    now = 100.0 + popup_escape._POPUP_SETTLE_SEC
    for _ in range(10):
        home_ovl._tick_info_popup(blank_frame(), now)
        now += popup_escape._POPUP_CHECK_SEC
    assert len(home_ovl._tapper.calls) == popup_escape._POPUP_MAX_TAPS
    assert len(home_ovl._notes) == 1 and "Home" in home_ovl._notes[0]


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: c._reads.update(lines=[(1200, 300, LIVE_EVENT_HEADER), (1250, 300, "SPECIAL OFFER"), (2450, 540, LIVE_BAR)]),
        lambda c: c._texts.update(header="EVENT BOOST $14.99"),  # the paid promo over it
        lambda c: c._texts.update(header="SOMETHING ELSE"),  # a screen nothing recognises
        lambda c: c._texts.update(header="GUILD"),  # not the screen the routine opened
        lambda c: c._texts.update(bar="Tap To Return"),  # partial bar label
        lambda c: c._reads.update(lines=COIN_LINES) or c._texts.update(header="SOMETHING ELSE"),  # a battle popup
        lambda c: c._screen.update(name="game_stats"),  # a known screen: the episode is over
        lambda c: c._frames_obj.set_frame(battle_frame()),  # a battle HUD is not this episode's to act on
        lambda c: setattr(c, "running", False),
        lambda c: setattr(c, "_check_foreground", lambda disp: (False, "com.android.systemui")),
    ],
)
def test_no_tap_over_home_unless_the_left_overlay_is_verified(home_ovl, setup):
    setup(home_ovl)
    for i in range(5):
        home_ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert home_ovl._tapper.calls == []


def test_a_dialog_opening_before_the_final_frame_over_home_gets_no_tap(home_ovl, monkeypatch):
    calls = {"n": 0}

    def reread_then_dialog(crops, **kw):
        calls["n"] += 1
        if calls["n"] == 2:  # while the dispatch-frame bar was re-read, a dialog opened mid-screen
            dialog = blank_frame()
            dialog[900:1600, 100:980] = 200
            home_ovl._frames_obj.set_frame(dialog)
        return [LIVE_EVENT_HEADER, LIVE_BAR]

    monkeypatch.setattr(ocr, "read_texts", reread_then_dialog)
    home_ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert home_ovl._tapper.calls == []


def test_the_battle_hud_ending_a_home_episode_is_not_logged_as_its_return(home_ovl):
    home_ovl._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC)
    assert len(home_ovl._tapper.calls) == 1
    home_ovl._track_popup_watch(True, 120.0)
    assert "info_popup_closed" not in [kw.get("event") for _m, kw in home_ovl._events]
    assert home_ovl._popup_watch_from is None and home_ovl._battle_menu.left_overlay is None


def test_nav_seeing_a_known_screen_after_the_handoff_ends_a_home_episode_with_no_tap(home_ovl):
    """Closed by hand, and maybe reopened by hand before the next check: that screen is the user's."""
    assert home_ovl._nav.current_screen == "unknown"  # the handoff dropped nav's read from before the overlay
    home_ovl._nav.current_screen = "home"  # nav read Home after the handoff
    for i in range(5):
        home_ovl._tick_info_popup(blank_frame(), 110.0 + i * popup_escape._POPUP_CHECK_SEC)
    assert home_ovl._tapper.calls == [] and home_ovl._battle_menu.left_overlay is None
    assert "info_popup_closed" not in [kw.get("event") for _m, kw in home_ovl._events]  # no fresh ADB read of Home


@pytest.mark.parametrize("fresh_reads,logged", [("home", True), ("unknown", False)])
def test_nav_seeing_home_after_a_tap_ends_the_tapping_but_home_is_still_read_on_a_fresh_frame(home_ovl, fresh_reads, logged):
    t = 100.0 + popup_escape._POPUP_SETTLE_SEC
    assert home_ovl._tick_info_popup(blank_frame(), t) is True
    home_ovl._nav.current_screen = "home"  # nav saw Home on the preview right after the tap
    home_ovl._screen["name"] = fresh_reads  # what the fresh ADB frame shows (the overlay reopened by hand: unknown)
    reads = home_ovl._screen["reads"]
    assert home_ovl._tick_info_popup(blank_frame(), t + 1.0) is False  # at once, not at the next check
    closed = [kw for _m, kw in home_ovl._events if kw.get("event") == "info_popup_closed"]
    assert bool(closed) is logged
    assert len(home_ovl._tapper.calls) == 1 and home_ovl._battle_menu.left_overlay is None
    assert home_ovl._popup_watch_from is None and home_ovl._screen["reads"] == reads + 1  # one fresh-frame read


def test_nav_seeing_home_after_a_tap_ends_the_tapping_for_good_even_if_nav_then_reads_unknown(home_ovl, monkeypatch):
    """The fresh read is refused, nav's next scan reads the hand-reopened overlay as unknown: still no second tap."""
    t = 100.0 + popup_escape._POPUP_SETTLE_SEC
    assert home_ovl._tick_info_popup(blank_frame(), t) is True
    home_ovl._nav.current_screen = "home"
    front = {"ok": False}
    monkeypatch.setattr(home_ovl, "_check_foreground", lambda disp: (front["ok"], "ok" if front["ok"] else "systemui"))
    assert home_ovl._tick_info_popup(blank_frame(), t + 1.0) is False  # the fresh-frame check is refused
    home_ovl._nav.current_screen = "unknown"  # nav's next scan: the Event screen, reopened by hand
    front["ok"] = True
    now = t + 1.0
    for _ in range(5):
        now += popup_escape._POPUP_CHECK_SEC
        home_ovl._tick_info_popup(blank_frame(), now)
    assert len(home_ovl._tapper.calls) == 1 and home_ovl._battle_menu.left_overlay is None
    assert "info_popup_closed" not in [kw.get("event") for _m, kw in home_ovl._events]


def test_a_setup_test_tick_keeps_the_episode_and_its_tap_budget(col, monkeypatch):
    """Only a routine starts clean (start() clears left_overlay); the Setup Test leaves the same handoff armed."""
    col._battle_menu.left_overlay = "event"
    col._popup_watch_from, col._popup_taps, col._popup_notified = 50.0, popup_escape._POPUP_MAX_TAPS, True
    monkeypatch.setattr(col, "_tick_setup_test", lambda frame, now: True)
    col.step_once()
    assert (col._popup_watch_from, col._popup_taps, col._popup_notified) == (50.0, popup_escape._POPUP_MAX_TAPS, True)


def test_an_owned_tick_drops_an_earlier_episode_so_the_abort_handoff_starts_fresh(col, monkeypatch):
    col._popup_watch_from, col._popup_taps, col._popup_notified, col._popup_seen = 1.0, 3, True, True  # long expired
    monkeypatch.setattr(col, "_tick_routine", lambda frame, now: True)
    col.step_once()
    assert (col._popup_watch_from, col._popup_taps, col._popup_notified, col._popup_seen) == (None, 0, False, False)


def test_the_home_store_left_open_is_never_escaped(col, monkeypatch):
    """From Home the Store is a bottom-bar tab with no return bar: no left overlay, no tap."""
    eng = col._battle_menu
    _open_from_home(eng, monkeypatch, task="store_gift", header="STORE USD", bar="")  # Home Store: no bar
    eng._abort("gift tile not verified")
    assert eng.left_overlay is None


def test_a_home_routine_aborting_on_a_stop_leaves_no_overlay(col, monkeypatch):
    eng = col._battle_menu
    _open_from_home(eng, monkeypatch, task="guild_rewards", header="GUILD")
    col._stop_event.set()
    eng._abort("stopped")
    assert eng.left_overlay is None


# ---- a restart re-arms the watch --------------------------------------------------------------------------------


def test_start_rearms_the_popup_watch(col, monkeypatch):
    import towerpilot.collector as collector_mod

    class _NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

    monkeypatch.setattr(collector_mod.threading, "Thread", _NoThread)
    col.running = False
    # Stopped mid-routine: the routine's ticks left the last-HUD flag as the battle HUD before its overlay opened,
    # and the expired watch from before the stop must not keep the restart from arming
    col._popup_watch_from, col._popup_taps, col._popup_notified, col._popup_last_hud = 1.0, 3, True, True
    assert col.start()
    assert col._popup_watch_from is None and col._popup_taps == 0 and col._popup_notified is False
    col._track_popup_watch(False, 5000.0)  # the first HUD-less tick after the restart arms the watch
    assert col._popup_watch_from == 5000.0


def test_start_over_a_screen_not_left_from_the_battle_does_not_arm(col, monkeypatch):
    import towerpilot.collector as collector_mod

    class _NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

    monkeypatch.setattr(collector_mod.threading, "Thread", _NoThread)
    col.running = False
    col._popup_watch_from, col._popup_last_hud = None, False  # last seen off the battle (e.g. an overlay over Home)
    assert col.start()
    col._track_popup_watch(False, 5000.0)
    assert col._popup_watch_from is None


@pytest.mark.parametrize("routine_active", [True, False])
def test_a_restart_never_arms_the_watch_on_its_own(col, monkeypatch, routine_active):
    """After a stop the person may open the same screens from Home before restarting: those are never tapped."""
    import towerpilot.collector as collector_mod

    class _NoThread:
        def __init__(self, *a, **kw):
            pass

        def start(self):
            pass

    monkeypatch.setattr(collector_mod.threading, "Thread", _NoThread)
    col._track_popup_watch(True, 10.0)  # the battle HUD on screen
    col._battle_menu.active = routine_active
    assert col.stop()
    assert col.start()
    col._track_popup_watch(False, 5000.0)
    assert col._popup_watch_from is None


# ---- an unidentified screen while harvesting is on --------------------------------------------------------------


@pytest.fixture
def unid(monkeypatch):
    record_adb_taps(monkeypatch)
    collector, frames = make_collector({"run_flow": {"auto_home": True}}, frame=blank_frame())
    collector.running = True
    collector._frames_obj = frames
    collector._tapper = SpyTapper()
    events: list[tuple[str, dict]] = []
    monkeypatch.setattr(collector, "log", lambda msg, **kw: events.append((msg, kw)))
    notes: list[str] = []
    monkeypatch.setattr(collector, "_notify", lambda msg, title="Tower Pilot": notes.append(msg))
    collector._nav.current_screen = "unknown"
    collector._events, collector._notes = events, notes
    return collector


def _holds(c):
    return [kw for _m, kw in c._events if kw.get("event") == "screen_unidentified_hold"]


def test_an_unidentified_screen_for_a_minute_is_reported_once(unid):
    hold = popup_escape._UNIDENTIFIED_HOLD_SEC
    unid._track_unidentified_screen(False, 1000.0)
    unid._track_unidentified_screen(False, 1000.0 + hold - 1.0)
    assert _holds(unid) == [] and unid._notes == []
    unid._track_unidentified_screen(False, 1000.0 + hold)
    unid._track_unidentified_screen(False, 1000.0 + 10 * hold)
    assert len(_holds(unid)) == 1 and len(unid._notes) == 1
    assert unid._tapper.calls == []


def test_a_known_screen_nobody_left_open_is_named_with_its_way_out(unid, monkeypatch):
    """The person (or a stray tap) opened the Guild screen: Tower Pilot knows it, so the notice says what closes it."""
    saved = []
    monkeypatch.setattr(popup_escape, "save_reference_frame", lambda *a: saved.append(a))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[(100, 300, "GUILD")]])
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: ["GUILD", "Tap To Return To Game"])
    hold = popup_escape._UNIDENTIFIED_HOLD_SEC
    for t in (1000.0, 1000.0 + hold, 1000.0 + 5 * hold):
        unid._track_unidentified_screen(False, t, blank_frame())
    assert [h["screen"] for h in _holds(unid)] == ["guild"]
    assert len(unid._notes) == 1 and "The Guild screen" in unid._notes[0] and "Unstick" in unid._notes[0]
    assert saved == [] and unid._tapper.calls == []


@pytest.mark.parametrize("recorded", [None, "event"])
def test_unstick_does_what_the_notice_says(unid, monkeypatch, recorded):
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[(100, 300, "GUILD")]])
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: ["GUILD", "Tap To Return To Game"])
    unid._battle_menu.left_overlay = recorded
    unid._frames_obj.set_frame(blank_frame())
    for t in (1000.0, 1000.0 + popup_escape._UNIDENTIFIED_HOLD_SEC):
        unid._track_unidentified_screen(False, t, blank_frame())
    assert "Press Unstick" in unid._notes[0]
    assert unid.arm_unstick_escape(1100.0)
    assert unid._tick_info_popup(blank_frame(), 1100.0 + popup_escape._POPUP_SETTLE_SEC) is True
    assert [t["reason"] for t in unid._tapper.calls] == ["popup_escape:overlay_guild"]


def test_the_notice_never_offers_unstick_again_once_the_way_out_failed(unid, monkeypatch):
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[(100, 300, "GUILD")]])
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: ["GUILD", "Tap To Return To Game"])
    unid._popup_notified = True
    for t in (1000.0, 1000.0 + popup_escape._UNIDENTIFIED_HOLD_SEC):
        unid._track_unidentified_screen(False, t, blank_frame())
    assert "The Guild screen" in unid._notes[0] and "Unstick" not in unid._notes[0]


@pytest.mark.parametrize("lines", [[(100, 300, "SOMETHING NEW")], None])
def test_a_screen_the_list_does_not_have_is_still_reported_with_its_frame(unid, monkeypatch, lines):
    saved = []

    def read(crops, **kw):
        if lines is None:
            raise ocr.ERRORS[0]("down") if isinstance(ocr.ERRORS, tuple) else ocr.ERRORS("down")
        return [lines]

    monkeypatch.setattr(popup_escape, "save_reference_frame", lambda *a: saved.append(a))
    monkeypatch.setattr(ocr, "read_lines", read)
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: ["", ""][: len(crops)])
    for t in (1000.0, 1000.0 + popup_escape._UNIDENTIFIED_HOLD_SEC):
        unid._track_unidentified_screen(False, t, blank_frame())
    assert len(saved) == 1 and "does not recognise the screen" in unid._notes[0]


def test_no_unidentified_hold_on_a_tick_whose_recogniser_takes_the_screen(unid, monkeypatch):
    """The hold is judged after this tick's recognisers: one that taps the popup leaves nothing to report."""
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [list(COIN_LINES)])
    now = 5000.0
    unid._unidentified_since = now - 10 * popup_escape._UNIDENTIFIED_HOLD_SEC  # long past the hold
    unid._popup_watch_from, unid._popup_next_check_at, unid._popup_last_hud = now - 30.0, now - 1.0, False
    monkeypatch.setattr(time, "monotonic", lambda: now)
    unid.step_once()
    assert [t["reason"] for t in unid._tapper.calls] == ["popup_escape:coin_bonuses"]
    assert _holds(unid) == []


def test_an_identified_screen_resets_the_unidentified_hold(unid):
    hold = popup_escape._UNIDENTIFIED_HOLD_SEC
    unid._track_unidentified_screen(False, 1000.0)
    unid._track_unidentified_screen(False, 1000.0 + hold)
    unid._nav.current_screen = "home"
    unid._track_unidentified_screen(False, 1100.0)
    unid._nav.current_screen = "unknown"
    unid._track_unidentified_screen(False, 1101.0)
    unid._track_unidentified_screen(False, 1101.0 + hold - 1.0)
    assert len(_holds(unid)) == 1
    unid._track_unidentified_screen(False, 1101.0 + hold)
    assert len(_holds(unid)) == 2 and len(unid._notes) == 2


@pytest.mark.parametrize(
    "setup",
    [
        lambda c: setattr(c._scanner, "queued", True),  # a scan owns the way Home
        lambda c: c._claim_queue.append("guild_rewards"),  # Claim all still waits, and gives up by itself
        lambda c: setattr(c._nav, "pending_action", ("home_battle", None, 0.0)),  # nav owns the screen
        lambda c: c.__dict__.update(_popup_seen=True, _popup_watch_from=1000.0),  # the escape reports a recognised one
        lambda c: c._cfg.update(run_flow={}),  # nav is not identifying screens
        lambda c: setattr(c, "foreground_blocker", "com.android.systemui"),
    ],
)
def test_no_unidentified_hold_while_something_else_accounts_for_the_screen(unid, setup):
    setup(unid)
    for i in range(5):
        unid._track_unidentified_screen(False, 1000.0 + i * popup_escape._UNIDENTIFIED_HOLD_SEC)
    assert _holds(unid) == [] and unid._notes == []


def test_the_battle_hud_resets_the_unidentified_hold(unid):
    unid._track_unidentified_screen(False, 1000.0)
    unid._track_unidentified_screen(True, 1030.0)
    unid._track_unidentified_screen(False, 1031.0)
    unid._track_unidentified_screen(False, 1031.0 + popup_escape._UNIDENTIFIED_HOLD_SEC - 1.0)
    assert _holds(unid) == []


def test_step_once_reports_an_unidentified_screen_with_no_tap(unid, monkeypatch):
    import towerpilot.collector as collector_mod

    monkeypatch.setattr(screens, "identify", lambda frame, **kw: screens.Screen("unknown", {}, {}))
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [[] for _ in crops])
    clock = {"t": 1000.0}
    monkeypatch.setattr(collector_mod.time, "monotonic", lambda: clock["t"])
    for _ in range(int(popup_escape._UNIDENTIFIED_HOLD_SEC) + 10):
        unid.step_once()
        clock["t"] += 1.0
    assert len(_holds(unid)) == 1 and len(unid._notes) == 1
    assert unid._tapper.calls == []


def test_a_routine_owning_the_tick_resets_the_unidentified_hold(unid, monkeypatch):
    import towerpilot.collector as collector_mod

    unid._track_unidentified_screen(False, 1000.0)
    monkeypatch.setattr(unid, "_tick_routine", lambda frame, now: True)
    monkeypatch.setattr(collector_mod.time, "monotonic", lambda: 1030.0)
    unid.step_once()
    assert unid._unidentified_since is None


@pytest.fixture(autouse=True)
def _captures_in_tmp(tmp_path, monkeypatch):
    """No test here writes to the live capture folder."""
    from towerpilot import reference_frames

    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "captures")


def test_the_unidentified_hold_saves_the_frame_once(unid, tmp_path):
    """The screen the bot held on is kept, so an escape for it can be written from the real frame."""
    hold = popup_escape._UNIDENTIFIED_HOLD_SEC
    frame = blank_frame()
    for t in (1000.0, 1000.0 + hold, 1000.0 + 2 * hold):
        unid._track_unidentified_screen(False, t, frame)
    saved = list((tmp_path / "captures" / "unidentified").glob("*_unidentified.png"))
    assert len(saved) == 1
    assert _holds(unid)[0]["frame"] == str(saved[0])
    assert any(saved[0].name in msg for msg, kw in unid._events if kw.get("event") == "screen_unidentified_hold")
    assert unid._tapper.calls == []


# ---- a relic info box over the Event screen, and the person's Unstick -------------------------------------------

# Live 2026-12-10 20:10 (real OCR): the Polar Village relic's info box over the Event screen over the battle; its dim
# leaves the header unreadable, so the overlay alone is not recognised
RELIC_BOX_LINES = [
    (207, 767, "Ends in IOd 20h"), (387, 162, "Hot Chocolate"), (387, 539, "Polar Village"), (457, 46, "FREE"),
    (458, 374, "CLAIM"), (503, 46, "RELICS"), (689, 45, "EVENT"), (733, 45, "BOOST"), (776, 45, "RELICS"),
    (816, 225, "Knitted Socks"), (918, 364, "Polar Village"), (1345, 285, "Increase lab speed by 4%"),
    (1543, 510, "0K"), (2117, 43, "Participate in 2 tournaments"), (2439, 235, LIVE_BAR),
]


@pytest.fixture
def relic(ovl, monkeypatch):
    ovl._reads["lines"] = RELIC_BOX_LINES
    ovl._texts["header"] = ""  # dimmed out of reading under the box
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: [ovl._texts["header"], ovl._texts["bar"]][-len(crops):])
    return ovl


def _tick(col, i=0):
    return col._tick_info_popup(blank_frame(), 100.0 + popup_escape._POPUP_SETTLE_SEC + i * popup_escape._POPUP_CHECK_SEC)


@pytest.mark.parametrize("header", ["", LIVE_EVENT_HEADER])
def test_a_relic_box_over_the_event_screen_a_routine_left_is_closed_by_its_ok(relic, header):
    relic._texts["header"] = header
    _obscure(relic)
    assert _tick(relic) is True
    (tap,) = relic._tapper.calls
    x, y, w, h = screens.REF_EVT_RELIC_OK
    assert tap["reason"] == "popup_escape:relic_box"
    assert x + 16 <= tap["x"] <= x + w - 16 and y + 16 <= tap["y"] <= y + h - 16
    # the box gone, the Event screen's own header and bar read again: left by its return bar, same episode
    relic._reads["lines"], relic._texts["header"] = [], LIVE_EVENT_HEADER
    assert _tick(relic, 1) is True
    assert relic._tapper.calls[-1]["reason"] == "popup_escape:overlay_event"


@pytest.mark.parametrize("used", [1, 3])
def test_watchdog_handoff_does_not_renew_the_relic_ok_budget(relic, used):
    eng = relic._battle_menu
    eng.start("event_missions", battle_live=True)
    eng.phase = "work"
    dialog = event.relic_dialog(RELIC_BOX_LINES, _SHAPE)
    for i in range(used):
        assert event.close_relic_dialog(eng, blank_frame(), None, float(i), dialog)
    assert len(relic._tapper.calls) == used
    for now in (0.0, 60.0, 61.0, 121.0):
        relic._track_stuck(now)
    assert not eng.active
    _obscure(relic)
    for tick in range(5):
        _tick(relic, tick)
    assert len(relic._tapper.calls) == 3
    assert [t["reason"] for t in relic._tapper.calls[used:]] == ["popup_escape:relic_box"] * (3 - used)


@pytest.mark.parametrize("label", ["OK", "0K"])
@pytest.mark.parametrize("appears", [1, 2, 3], ids=["first", "reread", "dispatch"])
def test_rejected_relic_dialog_blocks_the_event_return_behind_it(ovl, monkeypatch, label, appears):
    # PP-OCR can read both the header and bar through the dim. Buy prevents verifying the dialog's OK.
    lines = [(y, x, {"Polar Village": "Lycan Essence", "0K": label}.get(t, t)) for y, x, t in RELIC_BOX_LINES]
    assert event.relic_dialog(lines, SHAPE) is not None
    lines.append((1200, 400, "Buy"))
    assert event.relic_dialog(lines, SHAPE) is None
    ovl._texts["header"] = "EVENT - HOWLING WOLF C D"
    assert screens.identify_rail_overlay(ovl._texts["header"], LIVE_BAR) == "event"
    reads = iter([[]] * (appears - 1) + [lines])
    monkeypatch.setattr(ocr, "read_lines", lambda crops, **kw: [next(reads, [])])
    _obscure(ovl)
    assert not _tick(ovl)
    assert ovl._tapper.calls == []


def test_no_relic_box_tap_with_spend_text_in_it_or_no_return_bar(relic):
    relic._reads["lines"] = RELIC_BOX_LINES + [(1200, 400, "BUY $4.99")]
    _obscure(relic)
    for i in range(4):
        _tick(relic, i)
    relic._reads["lines"] = [ln for ln in RELIC_BOX_LINES if ln[2] != LIVE_BAR]  # no return bar under the box
    for i in range(4, 8):
        _tick(relic, i)
    assert relic._tapper.calls == []


def test_nothing_is_left_unless_a_routine_left_it_or_the_person_pressed_unstick(relic):
    relic._battle_menu.left_overlay = None
    _obscure(relic)
    for i in range(4):
        _tick(relic, i)
    assert relic._tapper.calls == []


@pytest.mark.parametrize("header,name", [("", "relic_box"), (LIVE_EVENT_HEADER, "overlay_event"), ("BATTLE HISTORY", "overlay_history")])
def test_unstick_leaves_whichever_menu_screen_is_over_the_game(relic, header, name):
    # Live 2026-12-10: the screen sat under the relic box with nothing armed to leave it; Unstick is the person's lever
    relic._battle_menu.left_overlay = None
    relic._texts["header"] = header
    if header:
        relic._reads["lines"] = []
    relic._nav.current_screen = "unknown"
    res = relic.unstick()
    assert res["outcome"] == "done"
    relic._frames_obj.set_frame(blank_frame())
    relic._tick_info_popup(blank_frame(), time.monotonic() + popup_escape._POPUP_SETTLE_SEC)
    (tap,) = relic._tapper.calls
    assert tap["reason"] == f"popup_escape:{name}"


def test_unstick_never_arms_the_escape_over_a_routine_on_the_screen(relic):
    relic._battle_menu.left_overlay = None
    relic._battle_menu.active, relic._battle_menu.task = True, "event_missions"
    relic.unstick()
    assert relic._unstick_escape is False


def test_the_relic_box_title_box_is_the_box_title_not_the_track_name_behind_it():
    found = event.relic_dialog(RELIC_BOX_LINES, (detectors.REF_H, detectors.REF_W, 3))
    assert found is not None and found.title == "Polar Village"
    assert found.title_box[1] == 918  # the track's own "Polar Village" sits at y 387


@pytest.mark.parametrize(
    "lines",
    [
        # no FREE RELICS track behind the dim: not the Missions tab (the Event Shop's dialogs are priced in medals)
        [ln for ln in RELIC_BOX_LINES if ln[2] not in ("FREE", "RELICS")],
        # a confirmation: a bare price, a currency, another button, a question, an offer anywhere on the frame
        RELIC_BOX_LINES + [(1200, 480, "500")],
        RELIC_BOX_LINES + [(1200, 300, "Spend 500 medals")],
        RELIC_BOX_LINES + [(1543, 200, "CANCEL")],
        RELIC_BOX_LINES + [(1250, 300, "Are you sure?")],
        RELIC_BOX_LINES + [(2000, 300, "SPECIAL OFFER")],
        # a long line starting left of the box that runs into it (its top-left alone is outside)
        RELIC_BOX_LINES + [(1200, 20, "xxxxxxxxx BUY NOW")],
    ],
)
def test_no_relic_box_is_read_off_the_missions_track_or_with_anything_spending_in_it(lines):
    assert event.relic_dialog(lines, (detectors.REF_H, detectors.REF_W, 3)) is None


def test_unstick_leaves_the_relic_box_though_nav_last_read_home(relic):
    # Neon 2026-12-10: nav's stale "home" from before the box would end the episode at once
    relic._battle_menu.left_overlay = None
    relic._nav.current_screen = "home"
    relic.unstick()
    relic._frames_obj.set_frame(blank_frame())
    relic._tick_info_popup(blank_frame(), time.monotonic() + popup_escape._POPUP_SETTLE_SEC)
    (tap,) = relic._tapper.calls
    assert tap["reason"] == "popup_escape:relic_box"


def test_unstick_arms_nothing_with_harvesting_off(relic):
    relic._battle_menu.left_overlay = None
    relic.running = False
    assert relic.arm_unstick_escape(time.monotonic()) is False
    assert relic._unstick_escape is False


def test_an_unstick_over_the_battle_hud_ends_untapped(relic):
    relic._battle_menu.left_overlay = None
    relic._popup_last_hud = True  # stale from before a touch hold: must not block arming
    assert relic.arm_unstick_escape(time.monotonic()) is True
    relic._track_popup_watch(True, time.monotonic())
    assert relic._unstick_escape is False and relic._tapper.calls == []


def test_an_unstick_episode_ends_when_a_routine_or_a_restart_takes_over(relic):
    relic._battle_menu.left_overlay = None
    assert relic.arm_unstick_escape(time.monotonic()) is True
    relic._reset_popup_episode()  # what a routine tick and start() do
    assert relic._unstick_escape is False


def test_an_unstick_tap_from_an_overlay_over_home_ends_on_home_identified(relic, monkeypatch):
    relic._battle_menu.left_overlay = None
    relic._texts["header"], relic._reads["lines"] = LIVE_EVENT_HEADER, []
    relic.unstick()
    relic._frames_obj.set_frame(blank_frame())
    t0 = time.monotonic() + popup_escape._POPUP_SETTLE_SEC
    assert relic._tick_info_popup(blank_frame(), t0) is True
    monkeypatch.setattr(screens, "identify", lambda f: screens.Screen("home"))
    relic._tick_info_popup(blank_frame(), t0 + popup_escape._POPUP_CHECK_SEC)
    assert any(kw.get("event") == "info_popup_closed" and kw.get("where") == "home" for _m, kw in relic._events)
    assert relic._unstick_escape is False and len(relic._tapper.calls) == 1


def test_the_relic_box_is_left_though_a_crop_of_the_dimmed_bar_misreads(relic):
    # Live 2026-12-10 21:11: the bar crop read "Tap To neturn To Game" under the box's dim, so nothing was tapped;
    # the full-frame read of the same frame reads the bar exactly
    relic._texts["bar"] = "Tap To neturn To Game"
    _obscure(relic)
    assert _tick(relic) is True
    assert relic._tapper.calls[-1]["reason"] == "popup_escape:relic_box"


def test_no_relic_box_with_anything_else_starting_inside_the_return_bar():
    lines = RELIC_BOX_LINES + [(2470, 600, "$4.99")]
    assert event.relic_dialog(lines, (detectors.REF_H, detectors.REF_W, 3)) is None


# Live 2026-12-10 21:21 (real OCR): the free relic's reveal, left over the game when the routine aborted
RELIC_REVEAL_LINES = [(358, 850, "SKIP"), (1439, 224, "New Rare Relic"), (1629, 334, "Hot Chocolate"), (1945, 495, "0K")]


def test_a_reveal_a_routine_left_is_left_by_its_ok(relic):
    relic._reads["lines"], relic._texts["bar"] = RELIC_REVEAL_LINES, ""
    _obscure(relic)
    assert _tick(relic) is True
    (tap,) = relic._tapper.calls
    assert tap["reason"] == "popup_escape:reveal"
    assert 441 + 16 <= tap["x"] <= 441 + 160 - 16 and 1925 + 16 <= tap["y"] <= 1925 + 80 - 16
    # the Event screen back under it: its return bar, same episode
    relic._reads["lines"], relic._texts["header"], relic._texts["bar"] = [], LIVE_EVENT_HEADER, LIVE_BAR
    assert _tick(relic, 1) is True
    assert relic._tapper.calls[-1]["reason"] == "popup_escape:overlay_event"


def test_unstick_leaves_a_reveal(relic):
    relic._battle_menu.left_overlay = None
    relic._reads["lines"], relic._texts["bar"] = RELIC_REVEAL_LINES, ""
    relic.unstick()
    relic._frames_obj.set_frame(blank_frame())
    relic._tick_info_popup(blank_frame(), time.monotonic() + popup_escape._POPUP_SETTLE_SEC)
    (tap,) = relic._tapper.calls
    assert tap["reason"] == "popup_escape:reveal"


def test_no_reveal_is_tapped_unless_left_or_unstuck(relic):
    relic._battle_menu.left_overlay = None
    relic._reads["lines"], relic._texts["bar"] = RELIC_REVEAL_LINES, ""
    _obscure(relic)
    for i in range(4):
        _tick(relic, i)
    assert relic._tapper.calls == []


_SHAPE = (detectors.REF_H, detectors.REF_W, 3)


def test_a_skip_only_reveal_is_left_by_its_skip():
    found = reveal_dismiss([(358, 850, "SKIP"), (1439, 224, "New Rare Relic")], _SHAPE)
    assert found is not None and found.label == "SKIP"
    x, y, w, h = found.rect
    assert 780 <= x + 16 and x + w - 16 <= 1016 and 330 <= y + 16 and y + h - 16 <= 416  # every press on the SKIP button


def test_a_gem_prize_in_the_middle_does_not_block_a_reveal():
    assert reveal_dismiss(RELIC_REVEAL_LINES[:3] + [(1500, 400, "50 Gems"), RELIC_REVEAL_LINES[3]], _SHAPE) is not None


@pytest.mark.parametrize(
    "extra",
    [
        [(1800, 300, "CLAIM")],  # a prize to claim is not ours to dismiss here
        [(1800, 300, "$4.99")],
        [(1800, 300, "BUY")],
        [(1800, 300, "CANCEL")],
        [(1800, 300, "Are you sure?")],
        [(2439, 235, "Tap To Return To Game")],  # an overlay, not a reveal
        [(1800, 300, "RETRY"), (1900, 300, "HOME")],  # GAME STATS
        [(1800, 300, "SPECIAL OFFER")],
        [(1800, 300, "50 Gems")],  # gems outside the prize band: a price
        [(1990, 495, "OK")],  # two OKs: which one?
        [(100 + 40 * i, 300, f"line {i}") for i in range(6)],  # a busy screen
        # Neon r1 (PR #152): currencies, a shop, an end-of-run screen
        [(1800, 300, "€4.99")],
        [(1800, 300, "USD 9.99")],
        [(1700, 300, "150 Medals")],
        [(1700, 300, "500 Stones")],
        [(900, 300, "TOURNAMENT STATS")],
    ],
)
def test_no_reveal_with_anything_to_spend_claim_or_decide(extra):
    assert reveal_dismiss(RELIC_REVEAL_LINES + extra, _SHAPE) is None


@pytest.mark.parametrize(
    "lines",
    [
        RELIC_REVEAL_LINES[1:],  # an OK dialog with no SKIP: not a reveal (Neon r1)
        [(358, 300, "SKIP")] + RELIC_REVEAL_LINES[1:],  # SKIP away from the reveal's SKIP button
        [(358, 850, "SKIP"), (1945, 495, "0K")],  # only the bright buttons read: blind (Neon r1)
        [(358, 850, "SKIP")],
    ],
)
def test_no_reveal_without_its_skip_anchor_or_any_text_besides_the_buttons(lines):
    assert reveal_dismiss(lines, _SHAPE) is None


def test_the_home_gate_passes_only_the_reveals_ok_re_read_on_the_tap_frame(col, monkeypatch):
    # Neon r1 (PR #152): the Home-entry gate holds the routine's OK-only rule
    eng = col._battle_menu
    eng.start("event_missions", battle_live=False, entry="home")
    found = reveal_dismiss(RELIC_REVEAL_LINES, _SHAPE)
    ok = screens.Target("reveal_dismiss", found.rect, found.label, ("event",))
    x, y, w, h = found.rect
    pt = (x + w // 2, y + h // 2)
    frame = blank_frame()
    monkeypatch.setattr(eng, "_read_lines", lambda f, **kw: RELIC_REVEAL_LINES)
    assert eng._home_tap_refusal(pt, frame, ok) is None
    skip_only = [ln for ln in RELIC_REVEAL_LINES if ln[2] != "0K"]
    sk = reveal_dismiss(skip_only, _SHAPE)
    sx, sy, sw, shh = sk.rect
    monkeypatch.setattr(eng, "_read_lines", lambda f, **kw: skip_only)
    skip = screens.Target("reveal_dismiss", sk.rect, sk.label, ("event",))
    assert eng._home_tap_refusal((sx + sw // 2, sy + shh // 2), frame, skip) is not None
    monkeypatch.setattr(eng, "_read_lines", lambda f, **kw: RELIC_REVEAL_LINES + [(1800, 300, "CLAIM")])
    assert eng._home_tap_refusal(pt, frame, ok) is not None  # changed on the tap frame


@pytest.mark.parametrize("task", ["cards", "modules"])
def test_a_cards_or_modules_routine_aborting_on_its_screen_leaves_it_for_the_escape(col, task):
    from towerpilot.enums import RoutinePhase

    eng = col._battle_menu
    eng.start(task, battle_live=True)
    eng.phase = RoutinePhase.WORK
    eng._abort("return bar not verified (saw '')")
    assert eng.left_overlay == f"battle_{task}"


# Live 2026-12-10 21:5x (real OCR of the header and bar crops): the in-battle Cards and Modules screens
@pytest.mark.parametrize("header,name", [("CARDS", "overlay_battle_cards"), ("MODULES", "overlay_battle_modules")])
def test_unstick_leaves_the_cards_or_modules_screen_by_its_return_bar(relic, header, name):
    relic._battle_menu.left_overlay = None
    relic._texts["header"], relic._reads["lines"] = header, []
    relic.unstick()
    relic._frames_obj.set_frame(blank_frame())
    relic._tick_info_popup(blank_frame(), time.monotonic() + popup_escape._POPUP_SETTLE_SEC)
    (tap,) = relic._tapper.calls
    assert tap["reason"] == f"popup_escape:{name}"
    x, y, w, h = screens.REF_BATTLE_RETURN_BAR
    assert x <= tap["x"] <= x + w and y <= tap["y"] <= y + h


def test_the_modules_header_with_merge_or_shatter_read_into_it_is_never_identified():
    for header in ("MODULES MERGE SHATTER", "MODULES MERGE", "MODULES SHATTER"):
        assert screens.identify_rail_overlay(header, "Tap To Return To Game") is None


def test_a_refused_relic_ok_from_home_ends_the_routine_with_its_reason_and_no_retry(col, monkeypatch):
    # Neon r1 N1 (PR #153): a refused OK planned a return the box's dim blocks, then retried the OK to the cap
    from towerpilot.enums import RoutinePhase

    eng = col._battle_menu
    eng.start("event_missions", battle_live=False, entry="home")
    eng.phase = RoutinePhase.WORK
    monkeypatch.setattr(eng, "_home_tap_refusal", lambda pt, f, t: "relic info box not confirmed on this frame")
    dialog = event.relic_dialog(RELIC_BOX_LINES, _SHAPE)
    assert event.close_relic_dialog(eng, blank_frame(), None, 100.0, dialog) is False
    assert eng.active is False and eng.left_overlay is None
    assert "relic info box not confirmed on this frame" in (eng.error or "")
    assert eng.cursor.relic_ok_taps == 1 and col._tapper.calls == []


def test_the_home_gate_refuses_when_the_overlay_crops_cannot_be_read(col, monkeypatch):
    # Neon M4/L7 (#149): an OCR error reading the crops is a refusal, not an exception out of the gate
    eng = col._battle_menu
    eng.start("event_missions", battle_live=False, entry="home")

    def boom(frame):
        raise ocr.OCRReplyError("Incomplete OCR batch response")

    monkeypatch.setattr(eng, "_read_header", boom)
    x, y, w, h = screens.REF_BATTLE_RETURN_BAR
    target = screens.Target("return", screens.REF_BATTLE_RETURN_BAR, "Tap To Return To Game", ("event",))
    why = eng._home_tap_refusal((x + w // 2, y + h // 2), blank_frame(), target)
    assert why is not None and why.startswith("overlay unread")


# ---- the TOURNAMENT HEAT box over a tournament battle (live 2026-12-30) -----------------------------------------

HEAT_TEXTS = ["TOURNAMENT HEAT", "Heat Overheat", ""]  # its title, its tabs and the pre-join dialog's BATTLE place
HEAT_LINES = [
    (113, 27, "@ 139.43T"), (200, 95, "1094"), (463, 247, "& TOURNAMENT HEAT"), (472, 952, "x"),
    (613, 328, "- Increasing Heat -"), (897, 466, "380 / 400"), (1012, 101, "Orb Resistance"),
    (1014, 853, "Level 86"), (1069, 102, "Instead of destroying enemies, orbs deal 14.0%"), (2098, 60, "Package"),
    (2121, 575, "Attack Level"), (2330, 60, "Health Level"),
]


def _heat_frame():
    f = blank_frame()
    white = (255, 255, 255)
    cv2.rectangle(f, (34, 436), (1045, 1973), white, 3)
    for dx in (-1, 1):
        cv2.line(f, (980 - 24 * dx, 476), (980 + 24 * dx, 524), white, 11)
    return f


@pytest.fixture
def heat(col, monkeypatch):
    _obscure(col)
    col._frames_obj.set_frame(_heat_frame())
    col._reads["lines"], col._heat_texts = HEAT_LINES, list(HEAT_TEXTS)
    monkeypatch.setattr(ocr, "read_texts", lambda crops, **kw: (list(col._heat_texts) + [""] * len(crops))[: len(crops)])
    return col


def _ticks(col, n=5, start=110.0):
    for i in range(n):
        col._tick_info_popup(blank_frame(), start + i * popup_escape._POPUP_CHECK_SEC)


@pytest.mark.parametrize("unstick", [False, True])
def test_the_heat_box_is_closed_by_its_x_alone(heat, unstick):
    if unstick:  # the person's Unstick, long after the box opened
        heat._reset_popup_episode(clear_overlay=True)
        heat._popup_last_hud = False
        _ticks(heat, 1)
        assert heat._tapper.calls == []
        assert heat.arm_unstick_escape(100.0)
    _ticks(heat, 1)
    (tap,) = heat._tapper.calls
    x, y, w, h = screens.REF_HEAT_BOX_X
    assert tap["reason"] == "popup_escape:tournament_heat_info"
    assert x + 16 <= tap["x"] <= x + w - 16 and y + 16 <= tap["y"] <= y + h - 16
    _ticks(heat, 12, start=120.0)
    assert len(heat._tapper.calls) == popup_escape._POPUP_MAX_TAPS and len(heat._notes) == 1


@pytest.mark.parametrize(
    "texts",
    [
        ["TOURNAMENT HEAT", "Heat Overheat", "BATTLE"],  # the entry dialog: its BATTLE spends the ticket, nav's alone
        ["TOURNAMENT HEAT", "Heat Overheat", "BATTL"],
        ["TOURNAMENT", "Heat Overheat", ""],
        ["TOURNAMENT HEAT", "Heat", ""],
        ["TOURNAMENT HEAT", "", ""],
        [],
    ],
)
def test_no_tap_unless_the_heat_box_reads_exactly_and_offers_no_battle(heat, texts):
    heat._heat_texts = texts
    _ticks(heat)
    assert heat._tapper.calls == []


@pytest.mark.parametrize("extra", [(1300, 300, "BUY"), (1300, 300, "$4.99"), (1300, 300, "50 GEMS"), (1300, 300, "1 TICKET"), (2090, 400, "BATTLE")])
def test_no_tap_on_a_heat_box_with_an_offer_or_an_entry_button(heat, extra):
    heat._reads["lines"] = HEAT_LINES + [extra]
    _ticks(heat)
    assert heat._tapper.calls == []


def test_no_tap_without_the_heat_boxs_own_frame_and_x(heat):
    for hide in ((slice(470, 530), slice(945, 1015)), (slice(1960, 1985), slice(100, 950))):
        f = _heat_frame()
        f[hide] = 0
        heat._frames_obj.set_frame(f)
        _ticks(heat)
    assert heat._tapper.calls == []


def test_the_heat_box_has_no_other_target():
    good = screens.Target("close", screens.REF_HEAT_BOX_X, "X", ("battle",))
    assert screens.validate_target("tournament_heat_info", good, SHAPE)
    x, y, w, h = screens.REF_HEAT_BOX_X
    for bad in (screens.Target("close", (x - 200, y, w, h), "X", ("battle",)), screens.Target("battle", screens.REF_TOURNEY_HEAT_BATTLE, "BATTLE", ("battle",))):
        assert not screens.validate_target("tournament_heat_info", bad, SHAPE)
    assert not screens.validate_target("tournament_heat", good, SHAPE)
