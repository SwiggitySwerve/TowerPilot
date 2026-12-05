"""Store Gift: the Store's free daily gem gift, claimed from Home (bottom-bar cart tab) or the battle side menu.

The only Store taps are the gift tile's CLAIM REWARDS and the gem reveal's CLAIM (plus, from Home, the Battle tab back),
each re-read on its tap frame. OCR lines below are the live reads of the saved 1080x2560 frames (2026-12-01).
"""
from __future__ import annotations

import threading

import numpy as np
import pytest

from towerpilot import battle_menu, detectors, loadouts, screens
from towerpilot.input import TapRefused
from towerpilot.routines import store
from towerpilot.routines.constants import _MAX_REWARD_TAPS
from towerpilot.routines.geometry import REF_FORBIDDEN_EXIT, REF_MENU_STORE

_SHAPE = (2560, 1080, 3)
_MARGIN = battle_menu._HOME_TAP_MARGIN_PX
_BAR = "Tap To Return To Game"

# st1_store.png: the gift claimable (prices, the website tile and the packs around it)
_STORE_CLAIMABLE = [
    (28, 29, "@ 84.37T 18775"), (32, 667, "A 280"), (114, 31, "STORE USD"), (227, 201, "POWER STONES PACKS"),
    (341, 346, "Nov 27 - Dec 10"), (443, 264, "Only One Pack May Be Purchased"), (488, 418, "Time Left:"),
    (591, 118, "STONE PACK 1"), (591, 636, "STONE PACK 2"), (757, 238, "O"), (872, 174, "300 A"),
    (872, 699, "750 A"), (974, 175, "200"), (974, 698, "450"), (1103, 203, "$29.99"), (1103, 726, "$59.99"),
    (1444, 302, "x 20"), (1535, 575, "VISIT OUR WEBSITE"), (1572, 271, "FREE"), (1583, 601, "FOR A FREE GIFT!"),
    (1691, 268, "CLAIM"), (1713, 699, "2d 7h"), (1737, 235, "REWARDS"), (1878, 863, "+13%"), (1917, 864, "More"),
    (2129, 286, "x 110"), (2129, 719, "x 248"), (2293, 262, "$4.99"), (2294, 695, "$9.99"),
]
# sd1_store_after.png: claimed, a countdown where the button was
_STORE_COOLDOWN = [ln for ln in _STORE_CLAIMABLE if ln[2] not in ("CLAIM", "REWARDS")] + [(1714, 256, "7h 19m")]
# sd0_reveal.png: the gem reveal the claim opened
_REVEAL = [(358, 850, "SKIP"), (1439, 358, "20 GEMS"), (1945, 435, "CLAIM")]
_BUTTON = screens.REF_STORE_GIFT_BUTTON


def _without(lines, *texts):
    return [ln for ln in lines if ln[2] not in texts]


# --- the gift tile (pure) --------------------------------------------------------------------------------------


def test_live_store_gift_tile_is_claimable_with_free_and_claim_rewards():
    state, target = store.store_gift_tile(_STORE_CLAIMABLE, _SHAPE)
    assert state == "claimable" and target is not None
    assert target.name == "store_gift" and target.rect == _BUTTON
    assert screens.validate_target("store", target, _SHAPE)


def test_a_countdown_on_the_gift_tile_is_nothing_to_claim():
    assert store.store_gift_tile(_STORE_COOLDOWN, _SHAPE) == ("cooldown", None)
    assert store.store_gift_tile(_without(_STORE_COOLDOWN, "7h 19m") + [(1714, 270, "45m")], _SHAPE) == ("cooldown", None)


@pytest.mark.parametrize(
    ("lines", "state"),
    [
        pytest.param(_STORE_CLAIMABLE + [(1500, 300, "$4.99")], "foreign", id="price-in-tile"),
        pytest.param(_STORE_CLAIMABLE + [(1700, 250, "BUY")], "foreign", id="buy-on-button"),
        pytest.param(_STORE_CLAIMABLE + [(1535, 140, "VISIT OUR WEBSITE")], "foreign", id="website-text-in-tile"),
        pytest.param(_without(_STORE_CLAIMABLE, "FREE"), "unknown", id="no-free"),
        pytest.param(_without(_STORE_CLAIMABLE, "REWARDS"), "partial", id="no-rewards"),
        pytest.param(_without(_STORE_CLAIMABLE, "CLAIM"), "partial", id="no-claim"),
        pytest.param(_STORE_CLAIMABLE + [(1714, 256, "7h 19m")], "unknown", id="claim-and-countdown"),
        pytest.param(_STORE_CLAIMABLE + [(1700, 300, "CLAIM")], "unknown", id="two-claim-labels"),
        pytest.param(_STORE_CLAIMABLE + [(1572, 300, "FREE")], "unknown", id="two-free-labels"),
        pytest.param([(y, x + 440, t) for y, x, t in _STORE_CLAIMABLE], "unknown", id="free-in-the-website-column"),
    ],
)
def test_the_gift_tile_is_refused_unless_it_holds_only_its_own_text(lines, state):
    assert store.store_gift_tile(lines, _SHAPE) == (state, None)


def test_the_website_tile_alone_never_reads_as_the_gift():
    website = [(1535, 575, "VISIT OUR WEBSITE"), (1583, 601, "FOR A FREE GIFT!"), (1713, 699, "2d 7h")]
    assert store.store_gift_tile(website, _SHAPE) == ("unknown", None)
    assert store.store_gift_tile(website + [(1691, 680, "CLAIM"), (1737, 650, "REWARDS")], _SHAPE) == ("unknown", None)


def test_the_tile_moves_with_its_free_label_and_stays_inside_the_store():
    up = [(y - 400, x, t) for y, x, t in _STORE_CLAIMABLE if 1258 <= y <= 1824]
    state, target = store.store_gift_tile(up, _SHAPE)
    assert state == "claimable" and target.rect == (_BUTTON[0], _BUTTON[1] - 400, _BUTTON[2], _BUTTON[3])
    low = [(y + 700, x, t) for y, x, t in _STORE_CLAIMABLE if 1258 <= y <= 1824]
    assert store.store_gift_tile(low, _SHAPE) == ("unknown", None)  # would run under the bottom bar


def test_gift_target_fences():
    _state, ok = store.store_gift_tile(_STORE_CLAIMABLE, _SHAPE)
    assert screens.validate_target("store", ok, _SHAPE)
    for bad in (
        screens.Target("store_gift", ok.rect, "CLAIM", ("store_reveal",), label_box=ok.label_box),
        screens.Target("store_gift", (600, ok.rect[1], ok.rect[2], ok.rect[3]), ok.label, ("store_reveal",), label_box=ok.label_box),
        screens.Target("store_gift", ok.rect, ok.label, ("store_reveal",), label_box=None),
        screens.Target("store_gift", (ok.rect[0], 2400, ok.rect[2], ok.rect[3]), ok.label, ("store_reveal",), label_box=ok.label_box),
    ):
        assert not screens.validate_target("store", bad, _SHAPE)
    # Never on any other screen, and no other name is a Store target
    assert not screens.validate_target("home", ok, _SHAPE)
    assert not screens.validate_target("event", ok, _SHAPE)
    assert not screens.validate_target("store", screens.Target("store_buy", ok.rect, "$4.99", ("store",)), _SHAPE)


# --- the reveal (pure) -----------------------------------------------------------------------------------------


def test_live_reveal_gives_its_claim_button():
    target = store.store_reveal_target(_REVEAL, _SHAPE)
    assert target is not None and target.rect == screens.REF_STORE_REVEAL_CLAIM
    assert screens.validate_target("store_reveal", target, _SHAPE)


@pytest.mark.parametrize(
    "lines",
    [
        pytest.param(_without(_REVEAL, "SKIP"), id="no-skip"),
        pytest.param(_without(_REVEAL, "20 GEMS"), id="no-gems"),
        pytest.param(_without(_REVEAL, "CLAIM"), id="no-claim"),
        pytest.param(_REVEAL + [(1600, 300, "BUY $4.99")], id="spend-text"),
        pytest.param([(358, 850, "SKIP"), (1439, 358, "5 TOKENS"), (1945, 435, "CLAIM")], id="not-gems"),
        pytest.param([(358, 850, "SKIP"), (1439, 400, "5 TOKENS"), (1945, 451, "NEXT")], id="chest-reveal"),
        pytest.param([(358, 100, "SKIP"), (1439, 358, "20 GEMS"), (1945, 435, "CLAIM")], id="skip-off-its-button"),
    ],
)
def test_reveal_claim_is_refused_without_skip_gems_and_claim_alone(lines):
    assert store.store_reveal_target(lines, _SHAPE) is None


def test_the_store_is_identified_by_header_and_entry():
    assert screens.identify_store_screen("STORE USD", _BAR, battle=True)
    assert not screens.identify_store_screen("STORE USD", "", battle=True)
    assert screens.identify_store_screen("STORE USD", "", battle=False)
    assert not screens.identify_store_screen("STORE USD", _BAR, battle=False)
    assert not screens.identify_store_screen("BATTLE", "", battle=False)
    assert not screens.identify_store_screen("GUILD STORE", _BAR, battle=True)  # two names: ambiguous
    # The battle Store is an overlay the left-overlay recovery can return from by its bar only
    assert screens.identify_rail_overlay("STORE USD", _BAR) == "store"
    bar = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, _SHAPE)
    assert screens.validate_target("store", screens.Target("return", bar, _BAR, ("battle",)), _SHAPE)


# --- the routine (fakes) ---------------------------------------------------------------------------------------


def _store_routine(monkeypatch, tmp_path, *, battle: bool, gift: str = "claimable", store_lines=None, reveal=None,
                   cart: bool = True, reveal_sticks: bool = False, return_lag: int = 0, drop_returns: int = 0):
    """A fake game: Home or the battle HUD, the Store, the gem reveal. `gift` is the tile's state on first open
    ('settling': one partial read, then claimable; 'price_once': one read with a price in the tile, then claimable;
    'ocr_fails': two failed reads, one partial, then claimable; 'price_no_free_once': one read with a price in the
    tile and FREE missed, then claimable; 'countdown_once': one read with a countdown beside CLAIM REWARDS, then
    claimable). After a return tap the Store keeps showing, still moving, for
    `return_lag` grabs; the first `drop_returns` return taps never reach the game."""
    frame = np.full(_SHAPE, (40, 20, 20), dtype=np.uint8)
    if cart:
        x, y, w, h = REF_MENU_STORE
        frame[y : y + h, x : x + w] = (0, 200, 255)  # the gold cart icon
    state = {"screen": "hud_closed" if battle else "home", "gift": gift, "lag": 0, "drop": drop_returns}
    claimable = list(_STORE_CLAIMABLE if store_lines is None else store_lines)
    revealed = list(_REVEAL if reveal is None else reveal)
    hdr_w = detectors.scale_rect(battle_menu.REF_OVERLAY_HEADER, _SHAPE)[2]
    bar_w = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, _SHAPE)[2]
    taps: list[tuple[tuple[int, int], str]] = []

    def fake_lines(imgs):
        w, scr = imgs[0].shape[1], state["screen"]
        if scr == "other":  # an unrelated screen: `state["other"]` = (header, bar, full-frame lines)
            hdr, bar, page = state["other"]
            return [[(30, 31, hdr)]] if w == hdr_w else [[(10, 10, bar)]] if w == bar_w else [page]
        if w == hdr_w:
            return [[(30, 31, "STORE USD")]] if scr == "store" else [[(30, 31, "BATTLE")]] if scr == "home" else [[]]
        if w == bar_w:
            return [[(10, 10, _BAR)]] if scr == "store" and battle else [[]]
        if scr == "store":
            if state["gift"] == "ocr_fails":
                state["fails"] = state.get("fails", 0) + 1
                if state["fails"] <= 2:
                    raise OSError("ocr down")
                state["gift"] = "settling"
            if state["gift"] == "settling":  # the tile half read while the Store settles
                state["gift"] = "claimable"
                return [_without(claimable, "REWARDS")]
            if state["gift"] == "price_no_free_once":  # FREE missed once with the price; later reads miss the price
                state["gift"] = "claimable"
                return [_without(claimable, "FREE") + [(1500, 300, "$4.99")]]
            if state["gift"] == "countdown_once":  # later reads miss the countdown
                state["gift"] = "claimable"
                return [claimable + [(1714, 256, "7h 19m")]]
            if state["gift"] == "price_once":  # later reads miss the price
                state["gift"] = "claimable"
                return [claimable + [(1500, 300, "$4.99")]]
            return [claimable if state["gift"] == "claimable" else _STORE_COOLDOWN]
        if scr == "reveal":
            return [revealed]
        if scr == "hud_open":
            col_y = detectors.scale_rect(detectors.REF_SIDE_MENU_COLUMN, _SHAPE)[1]
            return [[(786 - col_y, 20, "EXIT BATTLE")]]
        return [[]]

    def tap(pt, f, **kw):
        reason = kw.get("reason", "")
        taps.append((pt, reason))
        scr = state["screen"]
        if reason == "battle_menu:open":
            state["screen"] = "hud_open"
        elif reason == "battle_menu:close":
            state["screen"] = "hud_closed"
        elif reason in ("battle_menu:open_store_gift", "battle_menu:home_open_store_gift"):
            state["screen"] = "store"
        elif reason == "battle_menu:claim_store_gift" and scr == "store":
            state["screen"] = "reveal"
        elif reason.endswith("collect_store_gift") and scr == "reveal" and not reveal_sticks:
            state["screen"], state["gift"] = "store", "cooldown"
        elif reason == "battle_menu:return_store_gift" and scr == "store":
            if state["drop"]:
                state["drop"] -= 1
            elif return_lag:
                state["lag"] = return_lag
            else:
                state["screen"] = "hud_open" if battle else "home"
        return {"x": pt[0], "y": pt[1]}

    def grab():
        if not state["lag"]:
            return frame, None
        state["lag"] -= 1
        if not state["lag"]:
            state["screen"] = "hud_open" if battle else "home"
        moving = frame.copy()
        moving[: _SHAPE[0] // 2] += np.uint8(40 * (state["lag"] + 1))  # the Store sliding away
        return moving, None

    monkeypatch.setattr(
        detectors, "side_menu_state",
        lambda f: {"hud_closed": "closed", "hud_open": "open"}.get(state["screen"], "obscured"),
    )
    monkeypatch.setattr(
        screens, "identify",
        lambda f, *a, **k: screens.Screen("home") if state["screen"] == "home" else screens.Screen("unknown"),
    )
    logs: list[dict] = []
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=grab,
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=lambda *a, **k: {"ok": True},
        log=lambda msg, **kw: logs.append({"msg": msg, **kw}),
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    if battle:
        ctrl.start("store_gift", battle_live=True)
    else:
        ctrl.start("store_gift", battle_live=False, entry="home")
    return ctrl, state, taps, logs, frame


def _run(ctrl, frame, steps: int = 60) -> None:
    now = 100.0
    for _ in range(steps):
        now += 2.0
        if not ctrl.step(frame, now):
            break


def _inside(pt, rect, margin=_MARGIN) -> bool:
    x, y, w, h = rect
    return x + margin <= pt[0] <= x + w - 1 - margin and y + margin <= pt[1] <= y + h - 1 - margin


def test_home_path_claims_the_gift_collects_the_reveal_and_returns_home(monkeypatch, tmp_path):
    ctrl, state, taps, logs, frame = _store_routine(monkeypatch, tmp_path, battle=False)
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result == {"task": "store_gift", "summary": "Store Gift checked (1 claimed)", "claimed": 1}
    assert [r for _pt, r in taps] == [
        "battle_menu:home_open_store_gift",
        "battle_menu:claim_store_gift",
        "battle_menu:collect_store_gift",
        "battle_menu:return_store_gift",
    ]
    assert _inside(taps[0][0], screens.REF_NAV_STORE)
    assert _inside(taps[1][0], _BUTTON)
    assert _inside(taps[2][0], screens.REF_STORE_REVEAL_CLAIM)
    assert _inside(taps[3][0], screens.REF_NAV_HOME)
    assert state["screen"] == "home"
    assert any(e.get("event") == "store_gift_claimed" for e in logs)


def test_battle_path_claims_the_gift_and_returns_to_the_battle_with_the_menu_closed(monkeypatch, tmp_path):
    ctrl, state, taps, logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert ctrl.last_result["claimed"] == 1
    assert [r for _pt, r in taps] == [
        "battle_menu:open",
        "battle_menu:open_store_gift",
        "battle_menu:claim_store_gift",
        "battle_menu:collect_store_gift",
        "battle_menu:return_store_gift",
        "battle_menu:close",
    ]
    assert _pt_in(taps[1][0], REF_MENU_STORE)
    assert _inside(taps[2][0], _BUTTON)
    assert _inside(taps[3][0], screens.REF_STORE_REVEAL_CLAIM)
    assert _pt_in(taps[4][0], screens.REF_BATTLE_RETURN_BAR)
    assert state["screen"] == "hud_closed" and ctrl.left_overlay is None
    assert any(e.get("event") == "store_gift_claimed" for e in logs)


def _pt_in(pt, rect) -> bool:
    x, y, w, h = rect
    return x <= pt[0] <= x + w and y <= pt[1] <= y + h


@pytest.mark.parametrize("battle", [False, True])
def test_a_countdown_means_nothing_to_claim_and_no_store_tap(monkeypatch, tmp_path, battle):
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="cooldown")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None and ctrl.last_result["claimed"] == 0
    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_store_gift" not in reasons and not any("collect" in r for r in reasons)
    assert reasons[-1] == ("battle_menu:close" if battle else "battle_menu:return_store_gift")


@pytest.mark.parametrize("battle", [False, True])
def test_a_price_in_the_tile_gets_no_gift_tap_and_the_routine_leaves(monkeypatch, tmp_path, battle):
    lines = _STORE_CLAIMABLE + [(1500, 300, "$4.99")]
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, store_lines=lines)
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert "battle_menu:claim_store_gift" not in reasons
    assert ctrl.active is False and "free gift tile not verified" in (ctrl.error or "")
    assert "$4.99" in ctrl.error  # what the tile read, for the log
    assert state["screen"] == ("hud_closed" if battle else "home")  # left through the verified way back


@pytest.mark.parametrize("battle", [False, True])
def test_a_tile_half_read_while_the_store_settles_is_read_again(monkeypatch, tmp_path, battle):
    """Live 2026-12-01 12:41 and 15:41: one read of the tile on opening, not verified, and the routine left."""
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="settling")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None and ctrl.last_result["claimed"] == 1
    assert [r for _pt, r in taps].count("battle_menu:claim_store_gift") == 1


@pytest.mark.parametrize("battle", [False, True])
@pytest.mark.parametrize("gift", ["price_once", "price_no_free_once", "countdown_once"])
def test_a_tile_read_once_with_a_price_or_a_countdown_leaves_at_once_even_if_later_reads_miss_it(monkeypatch, tmp_path, battle, gift):
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift=gift)
    _run(ctrl, frame)

    assert "battle_menu:claim_store_gift" not in [r for _pt, r in taps]
    assert "free gift tile not verified" in (ctrl.error or "")


@pytest.mark.parametrize("battle", [False, True])
def test_failed_ocr_reads_do_not_use_up_the_tile_rereads(monkeypatch, tmp_path, battle):
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="ocr_fails")
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None and ctrl.last_result["claimed"] == 1
    assert [r for _pt, r in taps].count("battle_menu:claim_store_gift") == 1


@pytest.mark.parametrize("battle", [False, True])
def test_the_store_still_closing_after_the_return_tap_gets_no_second_tap(monkeypatch, tmp_path, battle):
    """Live 2026-12-01 14:41, 16:23, 16:28: two return taps 1-2 s apart; the second could land on the battle."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="cooldown", return_lag=3)
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert [r for _pt, r in taps].count("battle_menu:return_store_gift") == 1
    assert state["screen"] == ("hud_closed" if battle else "home")


@pytest.mark.parametrize("battle", [False, True])
def test_a_return_tap_the_game_missed_is_sent_again_once_the_store_holds_still(monkeypatch, tmp_path, battle):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="cooldown", drop_returns=1)
    _run(ctrl, frame)

    assert ctrl.active is False and ctrl.error is None
    assert [r for _pt, r in taps].count("battle_menu:return_store_gift") == 2
    assert state["screen"] == ("hud_closed" if battle else "home")


@pytest.mark.parametrize("battle", [False, True])
def test_a_reveal_without_skip_and_gems_gets_no_claim_tap(monkeypatch, tmp_path, battle):
    ctrl, _state, taps, _logs, frame = _store_routine(
        monkeypatch, tmp_path, battle=battle, reveal=[(1945, 435, "CLAIM"), (1439, 358, "SPIN THE WHEEL")]
    )
    _run(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons[-1] == "battle_menu:claim_store_gift"  # nothing after the gift tap on an unverified screen
    assert ctrl.active is False and ctrl.phase == "aborted"


@pytest.mark.parametrize("battle", [False, True])
def test_a_reveal_that_survives_its_claim_taps_is_capped(monkeypatch, tmp_path, battle):
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, reveal_sticks=True)
    _run(ctrl, frame)

    collects = [r for _pt, r in taps if "collect" in r]
    assert len(collects) == _MAX_REWARD_TAPS
    assert ctrl.active is False and "still showing" in (ctrl.error or "")


def test_battle_abort_on_the_store_names_it_for_the_left_overlay_recovery(monkeypatch, tmp_path):
    ctrl, state, _taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    state["screen"], ctrl.phase = "store", "work"
    ctrl._abort("boom")
    assert ctrl.left_overlay == "store"


def test_no_gold_cart_no_cart_tap(monkeypatch, tmp_path):
    ctrl, _state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True, cart=False)
    _run(ctrl, frame)
    assert [r for _pt, r in taps] == ["battle_menu:open"]
    assert "Store icon not identified" in (ctrl.error or "")


def test_the_cart_icon_measures_like_the_live_frames():
    frame = np.zeros(_SHAPE, dtype=np.uint8)
    assert not store.cart_icon_visible(frame)
    x, y, w, h = REF_MENU_STORE
    frame[y : y + 30, x : x + 40] = (0, 200, 255)  # 1200 gold pixels, live 1446-1460
    assert store.cart_icon_visible(frame)


# --- the cart stays forbidden for everyone else ---------------------------------------------------------------


def _cart_point():
    x, y, w, h = REF_MENU_STORE
    return (x + w // 2, y + h // 2)


@pytest.mark.parametrize("task", ["daily_quests", "guild_rewards", "event_missions", "history", "cards", "modules"])
def test_the_cart_icon_is_still_forbidden_for_every_other_routine(monkeypatch, tmp_path, task):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    ctrl.cancel(hard=True)
    state["screen"] = "hud_open"
    # Neither its own open reason nor borrowing the Store Gift's reason gets another routine past the fence
    for reason in (f"battle_menu:open_{task}", "battle_menu:open_store_gift"):
        ctrl.start(task, battle_live=True)
        assert ctrl._safe_tap(_cart_point(), frame, reason=reason, input_display=None, allow_store_icon=True) is None
        assert taps == [] and "forbidden zone" in (ctrl.error or "")


def test_the_store_gift_may_tap_the_cart_only_as_its_open_tap(monkeypatch, tmp_path):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    state["screen"] = "hud_open"
    assert ctrl._safe_tap(_cart_point(), frame, reason="battle_menu:open_store_gift", input_display=None) is None
    assert "forbidden zone" in (ctrl.error or "")  # without the explicit exemption
    ctrl.start("store_gift", battle_live=True)
    assert ctrl._safe_tap(_cart_point(), frame, reason="battle_menu:close", input_display=None, allow_store_icon=True) is None
    ctrl.start("store_gift", battle_live=True)
    ex = REF_FORBIDDEN_EXIT
    exit_pt = (ex[0] + ex[2] // 2, ex[1] + ex[3] // 2)
    assert ctrl._safe_tap(exit_pt, frame, reason="battle_menu:open_store_gift", input_display=None, allow_store_icon=True) is None
    assert taps == [] and "forbidden zone" in (ctrl.error or "")


# --- the tap-frame gate ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("battle", [False, True])
def test_the_gift_tap_is_re_read_on_its_frame(monkeypatch, tmp_path, battle):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    _st, target = store.store_gift_tile(_STORE_CLAIMABLE, _SHAPE)
    pt = store.menu_tap_point(target.rect)
    ctrl.phase = "work"
    # The tap frame shows the countdown, not the button the target was read from
    state["screen"], state["gift"] = "store", "cooldown"
    assert ctrl._safe_tap(pt, frame, reason="battle_menu:claim_store_gift", input_display=None, target=target) is None
    assert taps == [] and "not verified on the tap frame" in (ctrl.error or ctrl.detail)


@pytest.mark.parametrize("battle", [False, True])
def test_a_store_gift_tap_without_a_store_target_is_refused(monkeypatch, tmp_path, battle):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    state["screen"], ctrl.phase = "store", "work"
    assert ctrl._safe_tap((324, 1714), frame, reason="battle_menu:claim_store_gift", input_display=None) is None
    assert taps == []


@pytest.mark.parametrize("battle", [False, True])
def test_an_offer_dialog_anywhere_refuses_the_gift_tap(monkeypatch, tmp_path, battle):
    offer = _STORE_CLAIMABLE + [(600, 300, "SPECIAL OFFER")]
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, store_lines=offer)
    _st, target = store.store_gift_tile(offer, _SHAPE)
    assert target is not None  # the tile alone still reads as claimable
    state["screen"], ctrl.phase = "store", "work"
    pt = store.menu_tap_point(target.rect)
    assert ctrl._safe_tap(pt, frame, reason="battle_menu:claim_store_gift", input_display=None, target=target) is None
    assert taps == [] and "offer dialog" in (ctrl.error or ctrl.detail)


def test_text_over_the_battle_tab_refuses_the_home_way_back(monkeypatch, tmp_path):
    covered = _STORE_COOLDOWN + [(2450, 40, "BUY")]
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=False, gift="cooldown", store_lines=covered)
    state["screen"], state["gift"] = "store", "claimable"  # the fake serves `covered` for the Store
    ctrl.phase = "return_to_game"
    _run(ctrl, frame)
    assert taps == [] and "Battle tab" in (ctrl.error or "")


def test_battle_leave_never_taps_a_bar_that_is_not_the_store_return_bar(monkeypatch, tmp_path):
    """Sol S1: the generic return step tapped any bottom crop reading RETURN; the Store's way back is verified."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    state["screen"], state["other"] = "other", ("SETTINGS", "RETURN POLICY", [(2438, 300, "RETURN POLICY")])
    ctrl.phase = "return_to_game"
    _run(ctrl, frame)
    assert taps == [] and ctrl.active is False and "could not leave the Store" in (ctrl.error or "")


@pytest.mark.parametrize("battle", [False, True])
def test_an_offer_dialog_over_the_store_refuses_the_way_back_too(monkeypatch, tmp_path, battle):
    offer = _STORE_COOLDOWN + [(600, 300, "SPECIAL OFFER")]
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, gift="cooldown")
    hdr, bar = "STORE USD", (_BAR if battle else "")
    state["screen"], state["other"] = "other", (hdr, bar, offer)
    ctrl.phase = "return_to_game"
    _run(ctrl, frame)
    assert taps == [] and ctrl.active is False and "offer dialog" in (ctrl.error or "")


@pytest.mark.parametrize("battle", [False, True])
def test_a_reveal_this_run_did_not_open_is_never_claimed(monkeypatch, tmp_path, battle):
    """Sol S2: a reveal already on screen before any gift tap gets no CLAIM, from the worker or the leave step."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    state["screen"], ctrl.phase = "reveal", "work"
    _run(ctrl, frame)
    assert not any("collect" in r for _pt, r in taps) and taps == []
    assert ctrl.active is False


@pytest.mark.parametrize("battle", [False, True])
def test_a_refused_gift_tap_keeps_the_gate_reason(monkeypatch, tmp_path, battle):
    """Sol S4: the gate's refusal (an offer dialog) is what the routine leaves with, not a generic 'not sent'."""
    offer = _STORE_CLAIMABLE + [(600, 300, "SPECIAL OFFER")]
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle, store_lines=offer)
    state["screen"], ctrl.phase = "store", "work"
    ctrl.step(frame, 100.0)  # one gift attempt, checked before the way back runs
    assert taps == [] and ctrl.phase == "return_to_game"
    assert "offer dialog" in (ctrl._abort_reason_after_return or "")


@pytest.mark.parametrize("battle", [False, True])
def test_a_store_gift_return_tap_needs_a_verified_store_target(monkeypatch, tmp_path, battle):
    """Sol r2 S1: the return reason is no longer exempt from the Store gate."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    state["screen"], state["other"] = "other", ("SETTINGS", _BAR, [])
    ctrl.phase = "return_to_game"
    bar = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, _SHAPE)
    assert ctrl._safe_tap(store.menu_tap_point(bar), frame, reason="battle_menu:return_store_gift", input_display=None) is None
    assert taps == []


def test_battle_leave_refuses_a_price_across_the_return_bar(monkeypatch, tmp_path):
    """Sol r2 S6: the bar crop reads the exact label, but the full-frame read has BUY $4.99 across the bar."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True, gift="cooldown")
    page = _STORE_COOLDOWN + [(2349, 300, "BUY $4.99")]  # tops 41px above the bar: taller glyphs reach into it
    state["screen"], state["other"] = "other", ("STORE USD", _BAR, page)
    ctrl.phase = "return_to_game"
    _run(ctrl, frame)
    assert taps == [] and "other text across the return bar" in (ctrl.error or "")


def test_the_reveal_claim_is_re_read_on_its_frame(monkeypatch, tmp_path):
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=True)
    target = store.store_reveal_target(_REVEAL, _SHAPE)
    ctrl.phase = "work"
    state["screen"] = "store"  # the reveal is gone on the tap frame
    pt = store.menu_tap_point(target.rect)
    assert ctrl._safe_tap(pt, frame, reason="battle_menu:collect_store_gift", input_display=None, target=target) is None
    assert taps == []


def _lose_reply(ctrl, reason: str, *, sent: bool = True) -> None:
    """The first tap for `reason` fails past the gate: with `sent`, it reached the game and only its ADB reply was lost
    (TapRefused, sent, as for AdbCommandUnconfirmed); without, it never reached the game and changes nothing."""
    real, done = ctrl._tap, []

    def tap(pt, f, **kw):
        if done or kw.get("reason") != reason:
            return real(pt, f, **kw)
        done.append(reason)
        if not sent:
            raise TapRefused("ADB tap failed: adb server down", sent=False)
        real(pt, f, **kw)
        raise TapRefused("ADB tap failed: reply timed out", sent=True)

    ctrl._tap = tap


@pytest.mark.parametrize("battle", [False, True])
def test_a_store_open_tap_whose_reply_was_lost_goes_on_to_the_gift(monkeypatch, tmp_path, battle):
    """Independent check of #115 (P2): the open tap (the side menu's cart icon, or Home's cart tab) reached the game but
    its reply was lost. Counted as never sent, the battle entry saw the opened Store as 'battle HUD obscured' and
    aborted still in its open phase, so nothing was named for the escape; from Home it looked for Home to tap again."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    _lose_reply(ctrl, "battle_menu:open_store_gift" if battle else "battle_menu:home_open_store_gift")
    _run(ctrl, frame)

    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    reasons = [r for _pt, r in taps]
    assert reasons.count("battle_menu:claim_store_gift") == 1 and reasons.count("battle_menu:collect_store_gift") == 1
    assert state["screen"] == ("hud_closed" if battle else "home")


@pytest.mark.parametrize("battle", [False, True])
def test_a_gift_tap_whose_reply_was_lost_still_collects_its_reveal(monkeypatch, tmp_path, battle):
    """P2: the gift tap opened the gem reveal but its reply was lost. Counted as never sent, the routine left at once
    and its leave step, which collects only a reveal after this run's own gift tap, waited on the reveal and gave up
    with it open over the Store. That tap is this run's own gift tap: its reveal is collected."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    _lose_reply(ctrl, "battle_menu:claim_store_gift")
    _run(ctrl, frame)

    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    reasons = [r for _pt, r in taps]
    assert reasons.count("battle_menu:claim_store_gift") == 1 and reasons.count("battle_menu:collect_store_gift") == 1
    assert state["screen"] == ("hud_closed" if battle else "home")


@pytest.mark.parametrize("battle", [False, True])
def test_a_gift_tap_that_never_reached_the_game_still_claims_nothing(monkeypatch, tmp_path, battle):
    """The other side of P2: a gift tap refused past the gate but never written (TapRefused, not sent) still means
    no gift tap this run, so the routine leaves with no Store tap but the way back."""
    ctrl, state, taps, _logs, frame = _store_routine(monkeypatch, tmp_path, battle=battle)
    _lose_reply(ctrl, "battle_menu:claim_store_gift", sent=False)
    _run(ctrl, frame)

    assert "gift tap was not sent" in (ctrl.error or "")
    assert not any("collect" in r for _pt, r in taps) and state["screen"] == ("hud_closed" if battle else "home")
