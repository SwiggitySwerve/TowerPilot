"""Offline unit tests for towerpilot.screens classifier, safety fences, and BFS nav graph."""
from __future__ import annotations

import json
from pathlib import Path

import cv2
import numpy as np
import pytest

from towerpilot import detectors, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines import geometry

FIXTURE_PATH = Path(__file__).resolve().parent / "fixtures" / "screens_ocr.json"


def _load_fixtures() -> dict:
    return json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))


def _blank_frame(w: int = 1080, h: int = 2560) -> np.ndarray:
    return np.zeros((h, w, 3), dtype=np.uint8)


def _draw_three_bars(frame: np.ndarray) -> None:
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)


def test_scrubbed_ocr_fixtures_replay():
    data = _load_fixtures()
    shape = tuple(data["frame_shape"])
    fx = data["screens"]

    # 1. Home screen (tournament closed despite lower event "Ends in" tiles)
    home = screens.identify_from_ocr(
        fx["home"]["header_text"],
        fx["home"]["lines"],
        frame_shape=shape,
        buttons=fx["home"]["buttons"],
    )
    assert home.name == "home"
    assert home.facts["tier"] == 10
    assert home.facts["highest_wave"] == 1200
    assert home.facts["has_resume"] is False
    assert home.facts["tournament_open"] is False
    assert home.facts["tournament_timer"] == "Next in 12h 00m"
    assert set(home.targets) == {"battle", "tier_prev", "tier_next", "nav_cards", "nav_modules"}
    assert "tournament" not in home.targets
    assert home.targets["battle"].rect[1] + home.targets["battle"].rect[3] <= 2145

    # 2. Home promo popup ($14.99 / EVENT BOOST) fails closed to unknown with ZERO targets
    promo = screens.identify_from_ocr(
        fx["home_promo"]["header_text"],
        fx["home_promo"]["lines"],
        frame_shape=shape,
        buttons=fx["home_promo"]["buttons"],
    )
    assert promo.name == "unknown"
    assert promo.targets == {}

    # Even if header still reads BATTLE behind an EVENT BOOST popup, overlays-first fails closed
    promo_with_hdr = screens.identify_from_ocr(
        "BATTLE",
        fx["home_promo"]["lines"],
        frame_shape=shape,
    )
    assert promo_with_hdr.name == "unknown"
    assert promo_with_hdr.targets == {}

    # 3. Cards screen
    cards = screens.identify_from_ocr(
        fx["cards"]["header_text"],
        fx["cards"]["lines"],
        frame_shape=shape,
        active_preset=fx["cards"]["active_preset"],
        buttons=fx["cards"]["buttons"],
    )
    assert cards.name == "cards"
    assert cards.facts["active_preset"] == "Preset 1"
    assert {"preset_1", "preset_2", "preset_3", "preset_4", "preset_5", "nav_home", "nav_modules"} == set(
        cards.targets
    )
    for idx in range(1, 6):
        _, y, _, h = cards.targets[f"preset_{idx}"].rect
        assert y >= 360 and y + h <= 475

    # 4. Modules screen
    mods = screens.identify_from_ocr(
        fx["modules"]["header_text"],
        fx["modules"]["lines"],
        frame_shape=shape,
        active_preset=fx["modules"]["active_preset"],
        buttons=fx["modules"]["buttons"],
    )
    assert mods.name == "modules"
    assert mods.facts["active_preset"] == "Preset 1"
    assert set(mods.targets) == {"preset_1", "preset_2", "nav_home", "nav_cards"}
    for idx in (1, 2):
        _, y, _, h = mods.targets[f"preset_{idx}"].rect
        assert y >= 190 and y + h <= 300

    # 5. Game stats screen (EXIT BATTLE present in background must never become a target)
    stats = screens.identify_from_ocr(
        fx["game_stats"]["header_text"],
        fx["game_stats"]["lines"],
        frame_shape=shape,
        buttons=fx["game_stats"]["buttons"],
    )
    assert stats.name == "game_stats"
    assert set(stats.targets) == {"home", "retry"}
    assert stats.targets["home"].expects == ("home",)
    assert stats.targets["retry"].expects == ("battle",)

    # 6. Live battle always yields ZERO targets
    battle = screens.identify_from_ocr("BATTLE", fx["home"]["lines"], frame_shape=shape, menu_visible=True)
    assert battle.name == "battle"
    assert battle.targets == {}


def test_home_tournament_open_emits_tournament_target():
    data = _load_fixtures()
    shape = tuple(data["frame_shape"])
    lines = [
        (115, 33, "BATTLE"),
        (532, 76, "Ends in 14h 10m"),
        (1273, 416, "Difficulty"),
        (1385, 479, "Tier 10"),
        (1476, 325, "Highest Wave: 1200"),
        (2049, 452, "BATTLE"),
    ]
    scr = screens.identify_from_ocr(
        "BATTLE",
        lines,
        frame_shape=shape,
        buttons={"tournament": (48, 344, 149, 149)},
    )
    assert scr.name == "home"
    assert scr.facts["tournament_open"] is True
    assert "tournament" in scr.targets
    # the free ticket reveal, the pre-join screen, (already entered) the leaderboard, or a finished one's prize
    assert scr.targets["tournament"].expects == (
        "tournament_ticket", "tournament_join", "tournament_board", "tournament_prize",
    )


@pytest.mark.parametrize(
    "label",
    [
        "BUY",
        "Buy Module",
        "MERGE",
        "Shatter",
        "Dissonant Run",
        "$14.99",
        "$ 4.99",
        "200 gems",
        "20 Gem",
        "EXIT BATTLE",
        "END ROUND",
        "Surrender",
        "QUIT",
        "CLAIM",
    ],
)
def test_denylist_rejects_all_forbidden_labels(label: str):
    assert screens.is_forbidden_label(label) is True
    bad = screens.Target(name="battle", rect=(300, 1970, 510, 160), label=label, expects=("battle",))
    assert screens.validate_target("home", bad) is False


def test_loadout_preset_rejects_forbidden_raw_label_before_rewrite():
    # Forbidden tokens paired with "Preset N" must be rejected BEFORE rewriting to "Preset N"
    lines = [
        (115, 32, "CARDS"),
        (410, 60, "Buy Preset 1"),
        (410, 280, "$4.99 Preset 2"),
        (410, 490, "Preset 3"),
        (495, 437, "ACTIVE"),
    ]
    scr = screens.identify_from_ocr("CARDS", lines)
    assert scr.name == "cards"
    assert "preset_1" not in scr.targets
    assert "preset_2" not in scr.targets
    assert "preset_3" in scr.targets
    assert scr.targets["preset_3"].label == "Preset 3"

    # Same protection on live identify() pill OCR
    cards_frame = _blank_frame()
    for x, y, w, h in screens.REF_CARDS_DEFAULT_PILLS[:3]:
        cv2.rectangle(cards_frame, (x, y), (x + w, y + h), (230, 220, 20), 6)

    def poisoned_ocr(crops: list[np.ndarray]) -> list[str]:
        if len(crops) == 1:
            return ["CARDS"]
        if len(crops) == 2:
            return ["ACTIVE", "INVENTORY"]
        return ["Buy Preset 1", "$4.99 Preset 2", "Preset 3"]

    live_scr = screens.identify(cards_frame, ocr_fn=poisoned_ocr)
    assert live_scr.name == "cards"
    assert "preset_1" not in live_scr.targets
    assert "preset_2" not in live_scr.targets
    assert "preset_3" in live_scr.targets


def test_loadout_never_invents_presets_from_position_on_unreadable_or_numeric_pills():
    # 1) Detected pills with green active border on "500" and empty "" must be dropped
    #    with NO invented preset_1/preset_2 targets and NO false active_preset.
    cards_frame = _blank_frame()
    for idx, (x, y, w, h) in enumerate(screens.REF_CARDS_DEFAULT_PILLS[:3], start=1):
        color = (0, 220, 40) if idx == 1 else (230, 220, 20)  # pill 1 green ("500")
        cv2.rectangle(cards_frame, (x, y), (x + w, y + h), color, 6)

    def numeric_or_empty_ocr(crops: list[np.ndarray]) -> list[str]:
        if len(crops) == 1:
            return ["CARDS"]
        if len(crops) == 2:
            return ["ACTIVE", "INVENTORY"]
        return ["500", "", "Preset 3"]

    scr = screens.identify(cards_frame, ocr_fn=numeric_or_empty_ocr)
    assert scr.name == "cards"
    assert scr.facts["active_preset"] is None
    assert scr.facts["presets"] == ["Preset 3"]
    assert "preset_1" not in scr.targets
    assert "preset_2" not in scr.targets
    assert "preset_3" in scr.targets

    # 2) Default-pill fallback (blank frame, no HSV borders) with "" and "500" produces ZERO preset targets
    blank_mods = _blank_frame()

    def empty_mods_ocr(crops: list[np.ndarray]) -> list[str]:
        if len(crops) == 1:
            return ["MODULES"] if crops[0].shape[1] < 700 else ["Inventory Merge Shatter"]
        return ["500", ""]

    m_scr = screens.identify(blank_mods, ocr_fn=empty_mods_ocr)
    assert m_scr.name == "modules"
    assert m_scr.facts["active_preset"] is None
    assert m_scr.facts["presets"] == []
    assert [k for k in m_scr.targets if k.startswith("preset_")] == []

    # 3) identify_from_ocr never invents presets for empty or numeric pills either
    ocr_scr = screens.identify_from_ocr(
        "MODULES",
        [(114, 33, "MODULES"), (240, 200, "500"), (1013, 63, "Inventory")],
        active_preset="Preset 1",
    )
    assert ocr_scr.name == "modules"
    assert ocr_scr.facts["active_preset"] is None
    assert ocr_scr.facts["presets"] == []
    assert [k for k in ocr_scr.targets if k.startswith("preset_")] == []


def test_coordinate_safety_fences_and_nav_edge_invariants():
    # Home: Dissonant Run sits at y=2159..2239 -> rejected by y+h <= 2145 fence
    dissonant = screens.Target("battle", (281, 2159, 518, 80), "BATTLE", ("battle",))
    assert screens.validate_target("home", dissonant) is False
    safe_battle = screens.Target("battle", (300, 1970, 510, 160), "BATTLE", ("battle",))
    assert screens.validate_target("home", safe_battle) is True

    # Modules: Buy Module at y=316..411 and Merge/Shatter at y=990..1080 -> rejected
    buy_mod = screens.Target("preset_1", (315, 316, 468, 95), "Preset 1", ("modules",))
    merge_btn = screens.Target("preset_2", (400, 990, 200, 90), "Preset 2", ("modules",))
    assert screens.validate_target("modules", buy_mod) is False
    assert screens.validate_target("modules", merge_btn) is False
    assert screens.validate_target("modules", screens.Target("preset_1", (41, 209, 490, 77), "Preset 1", ("modules",)))

    # Cards: gem buys above y=360 and card tiles below y=475 -> rejected
    gem_buy = screens.Target("preset_1", (400, 220, 200, 90), "Preset 1", ("cards",))
    card_tile = screens.Target("preset_1", (50, 580, 180, 180), "Preset 1", ("cards",))
    assert screens.validate_target("cards", gem_buy) is False
    assert screens.validate_target("cards", card_tile) is False
    assert screens.validate_target("cards", screens.Target("preset_1", (21, 382, 194, 77), "Preset 1", ("cards",)))

    # Battle and unknown screens may NEVER validate any target
    assert screens.validate_target("battle", safe_battle) is False
    assert screens.validate_target("unknown", safe_battle) is False

    # Every edge in NAV_EDGES must have a non-forbidden target name and never exit battle
    for edge in screens.NAV_EDGES:
        assert edge.src != "battle"
        assert not screens.is_forbidden_label(edge.target_name)

    # Every target emitted across all scrubbed fixtures must pass validate_target & denylist
    data = _load_fixtures()
    shape = tuple(data["frame_shape"])
    for entry in data["screens"].values():
        scr = screens.identify_from_ocr(
            entry["header_text"],
            entry["lines"],
            frame_shape=shape,
            active_preset=entry.get("active_preset"),
            buttons=entry.get("buttons"),
        )
        for tgt in scr.targets.values():
            assert not screens.is_forbidden_label(tgt.label)
            assert screens.validate_target(scr.name, tgt, shape)


def test_plan_path_bfs_and_battle_no_exit():
    # Shortest paths across menu graph
    p_stats_cards = screens.plan_path("game_stats", "cards")
    assert p_stats_cards is not None
    assert [(e.src, e.dst, e.target_name) for e in p_stats_cards] == [
        ("game_stats", "home", "home"),
        ("home", "cards", "nav_cards"),
    ]

    p_cards_mods = screens.plan_path("cards", "modules")
    assert p_cards_mods is not None
    assert [(e.src, e.dst, e.target_name) for e in p_cards_mods] == [
        ("cards", "modules", "nav_modules"),
    ]

    p_mods_battle = screens.plan_path("modules", "battle")
    assert p_mods_battle is not None
    assert [(e.src, e.dst, e.target_name) for e in p_mods_battle] == [
        ("modules", "home", "nav_home"),
        ("home", "battle", "battle"),
    ]

    assert screens.plan_path("home", "home") == []

    # Structurally impossible to leave battle!
    assert screens.plan_path("battle", "home") is None
    assert screens.plan_path("battle", "cards") is None
    assert screens.plan_path("battle", "game_stats") is None

    # Tournament entry is never a planner route: only nav's own entry episode taps the trophy and its screens
    # (Sol round 1 S3)
    tournament_screens = ("tournament_ticket", "tournament_join", "tournament_heat", "tournament_board")
    assert not [e for e in screens.NAV_EDGES if e.src in tournament_screens or e.dst in tournament_screens]
    assert not hasattr(screens, "TOURNAMENT_ENTRY_POLICY")


def test_identify_synthetic_frames_battle_cards_modules_home():
    # 1. Synthetic battle frame (hamburger visible -> battle, zero targets, zero OCR needed)
    battle_frame = _blank_frame()
    _draw_three_bars(battle_frame)
    b_scr = screens.identify(battle_frame, ocr_fn=lambda crops: (_ for _ in ()).throw(AssertionError("no OCR")))
    assert b_scr.name == "battle"
    assert b_scr.facts["menu_state"] == "closed"
    assert b_scr.targets == {}

    # 2. Synthetic Cards frame with green Preset 2 border and cyan borders on 1,3,4,5
    cards_frame = _blank_frame()
    for idx, (x, y, w, h) in enumerate(screens.REF_CARDS_DEFAULT_PILLS, start=1):
        # BGR green (0, 220, 40) -> HSV H~54; BGR cyan (230, 220, 20) -> HSV H~92
        color = (0, 220, 40) if idx == 2 else (230, 220, 20)
        cv2.rectangle(cards_frame, (x, y), (x + w, y + h), color, 6)

    def fake_cards_ocr(crops: list[np.ndarray]) -> list[str]:
        if len(crops) == 1:
            return ["CARDS"]
        if len(crops) == 2:
            return ["ACTIVE", "INVENTORY"]
        return [f"Preset {i}" for i in range(1, len(crops) + 1)]

    c_scr = screens.identify(cards_frame, ocr_fn=fake_cards_ocr)
    assert c_scr.name == "cards"
    assert c_scr.facts["active_preset"] == "Preset 2"
    assert len([k for k in c_scr.targets if k.startswith("preset_")]) == 5

    # 3. Synthetic Home frame with yellow left-rail trophy + "Ends in 2h"
    home_frame = _blank_frame()
    # BGR yellow (20, 220, 240) -> HSV H~27
    cv2.rectangle(home_frame, (50, 350), (195, 495), (20, 220, 240), -1)
    call_idx = {"n": 0}

    def fake_home_ocr(crops: list[np.ndarray]) -> list[str]:
        call_idx["n"] += 1
        if call_idx["n"] == 1:
            return ["BATTLE"]
        if call_idx["n"] == 2:
            return ["BATTLE", "Difficulty Tier 11", "BATTLE"]
        if call_idx["n"] == 3:
            return ["Difficulty Tier 11 Highest Wave: 4321"]
        return ["Ends in 2h 15m"]

    h_scr = screens.identify(home_frame, ocr_fn=fake_home_ocr)
    assert h_scr.name == "home"
    assert h_scr.facts["tier"] == 11
    assert h_scr.facts["highest_wave"] == 4321
    assert h_scr.facts["tournament_open"] is True
    assert "tournament" in h_scr.targets


def _tourney_stats_ocr(title: str, ok: str):
    """OCR fake keyed by crop size: the dialog's title and OK crops read as given, everything else empty."""
    sizes = {
        (screens.REF_TOURNEY_STATS_TITLE[3], screens.REF_TOURNEY_STATS_TITLE[2]): title,
        (screens.REF_TOURNEY_STATS_OK[3], screens.REF_TOURNEY_STATS_OK[2]): ok,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_tournament_stats_dialog_offers_only_its_ok_button():
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_stats_ocr("TOURNAMENT STATS", "0K"))
    assert scr.name == "tournament_stats"
    assert list(scr.targets) == ["ok"]
    assert scr.targets["ok"].rect == screens.REF_TOURNEY_STATS_OK
    # Only nav's dedicated handlers leave these screens: the shared graph (scanner, nav routing) has no edge out
    assert screens.plan_path("tournament_stats", "home") is None


@pytest.mark.parametrize(
    ("title", "ok"),
    [("TOURNAMENT STATS", "BUY"), ("TOURNAMENT STATS", "OK 5 GEMS"), ("TOURNAMENT", "OK"), ("TOURNAMENT STATS SPECIAL OFFER", "OK"), ("", "OK")],
)
def test_tournament_stats_needs_its_exact_title_and_ok(title, ok):
    assert screens.identify(_blank_frame(), ocr_fn=_tourney_stats_ocr(title, ok)).name == "unknown"


def test_tournament_stats_refuses_any_other_target():
    stray = screens.Target("ok", (384, 1500, 312, 154), "OK", ("home",))
    assert not screens.validate_target("tournament_stats", stray)
    assert not screens.validate_target("tournament_stats", screens.Target("more_stats", screens.REF_TOURNEY_STATS_OK, "OK", ("home",)))


_BOARD_LIST = "Platinum League Rank Name Wave 2 Diedeldei 2303 11 Swiggity 1664"
_BOARD_FOOT = "BATTLE Time left to join: 16h 29m Tournament ID: FEEHFIEUCHVTSFDR"
_BOARD_BODY = _BOARD_LIST + " Current Prize Next Prize Rank 11 - 12 Gems 230 Gems 245 Stones 56 View all prizes " + _BOARD_FOOT


# Real OCR of the captured leaderboard's prize columns ("A": the stone icon)
_BOARD_PRIZES = ("Current Prize Rank 11 - 12 Gems 230 A Stones 56", "Next Prize Rank 9-10 Gems 245 A Stones 60", "View all rizes")


def _tourney_board_ocr(
    hdr: str, bar: str, body: str = _BOARD_BODY, rank_list: str = _BOARD_LIST, foot: str = _BOARD_FOOT,
    prizes: tuple[str, str, str] = _BOARD_PRIZES, button: str = "BATTLE",
):
    sizes = {
        **{(r[3], r[2]): text for r, text in zip(screens._TOURNEY_PRIZE_REGIONS, prizes)},
        (screens.REF_SCREEN_HEADER[3], screens.REF_SCREEN_HEADER[2]): hdr,
        (screens.REF_BATTLE_RETURN_BAR[3], screens.REF_BATTLE_RETURN_BAR[2]): bar,
        (screens.REF_TOURNEY_BOARD_BODY[3], screens.REF_TOURNEY_BOARD_BODY[2]): body,
        (screens.REF_TOURNEY_BOARD_LIST[3], screens.REF_TOURNEY_BOARD_LIST[2]): rank_list,
        (screens.REF_TOURNEY_BOARD_FOOT[3], screens.REF_TOURNEY_BOARD_FOOT[2]): foot,
        (140, 510): button,  # the tournament BATTLE button, independently of the full footer read
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_tournament_board_offers_only_its_return_bar():
    """The leaderboard is an entered tournament: its BATTLE (a further ticket) is never a target, even read cleanly
    with the join timer, and validate_target refuses one."""
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game"))
    assert scr.name == "tournament_board"
    assert set(scr.targets) == {"return"}
    assert scr.targets["return"].rect == screens.REF_BATTLE_RETURN_BAR
    assert scr.facts["tournament_id"] == "FEEHFIEUCHVTSFDR"
    battle = screens.Target("battle", screens.REF_TOURNEY_BOARD_BATTLE, "BATTLE", ("battle",))
    assert not screens.validate_target("tournament_board", battle)


def test_offer_read_only_in_the_tournament_button_crop_removes_all_targets():
    scr = screens.identify(
        _blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", button="BATTLE 50 Gems")
    )
    assert (scr.name, scr.targets, scr.facts.get("tournament_offer")) == ("unknown", {}, True)


@pytest.mark.parametrize(
    ("hdr", "bar", "body"),
    [
        ("TOURNAMENT", "BATTLE", _BOARD_BODY),
        ("TOURNAMENT 8", "Tap To Return To Game", _BOARD_BODY),
        ("TOURNAMENT", "", _BOARD_BODY),
    ],
)
def test_tournament_board_needs_its_exact_header_and_bar(hdr, bar, body):
    assert screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr(hdr, bar, body)).name == "unknown"


@pytest.mark.parametrize(
    ("body", "rank_list", "foot"),
    [
        (_BOARD_BODY + " GET ANOTHER TICKET", _BOARD_LIST, _BOARD_FOOT),  # a ticket offer over it
        (_BOARD_BODY + " GET ANOTHER T1CKET", _BOARD_LIST, _BOARD_FOOT),  # ...read partly
        (_BOARD_BODY + " CANCEL", _BOARD_LIST + " 50 Gems", _BOARD_FOOT),  # a gem price over the rank list
        (_BOARD_BODY, _BOARD_LIST + " 50 Gems", _BOARD_FOOT),
        (_BOARD_BODY, _BOARD_LIST + " Gems 50", _BOARD_FOOT),
        (_BOARD_BODY + " 50 Gems", _BOARD_LIST, _BOARD_FOOT + " 50 Gems"),  # ...or over the lower half
        (_BOARD_BODY + " 50 Gems", _BOARD_LIST, _BOARD_FOOT),  # a price only the full-board read sees (Sol S3)
        (_BOARD_BODY.replace("Gems 245", "50 Gems"), _BOARD_LIST, _BOARD_FOOT),  # ...in place of a prize it hides
        (_BOARD_BODY.replace("Gems 245", "Gems 2450"), _BOARD_LIST, _BOARD_FOOT),  # a longer amount is not the prize
        (_BOARD_BODY.replace("Gems 245", "Gems 245O"), _BOARD_LIST, _BOARD_FOOT),  # ...nor one OCR read with a letter
        ("Platinum League SPECIAL OFFER $4.99", _BOARD_LIST, _BOARD_FOOT),
        (_BOARD_BODY + " BUY", _BOARD_LIST, _BOARD_FOOT),
        (_BOARD_BODY + " €4.99", _BOARD_LIST, _BOARD_FOOT),
    ],
)
def test_a_dialog_over_the_tournament_board_holds_with_no_target(body, rank_list, foot):
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", body, rank_list, foot))
    assert (scr.name, scr.targets, scr.facts.get("tournament_offer")) == ("unknown", {}, True)


@pytest.mark.parametrize(
    ("body", "rank_list", "foot"),
    [
        (_BOARD_BODY, "", _BOARD_FOOT),  # the rank list unread
        (_BOARD_BODY, "Platinum League Diedeldei 2303", _BOARD_FOOT),  # its column titles hidden
        (_BOARD_BODY, _BOARD_LIST, "BATTLE"),  # the time line hidden
    ],
)
def test_tournament_board_needs_its_own_text_readable_top_to_bottom(body, rank_list, foot):
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", body, rank_list, foot))
    assert scr.name == "unknown" and not scr.facts.get("tournament_offer")


@pytest.mark.parametrize(
    "prizes",
    [
        # Real OCR of "50 Gems" overlays: over the middle of the panel, and over the Next Prize label
        ("Current Prize Rank 11 -12 Gems 23t A Stones 5E", "Next Prize Gems", "View all rizes"),
        (_BOARD_PRIZES[0], "50 Gems Gems 245 A Stones 60", _BOARD_PRIZES[2]),
        (_BOARD_PRIZES[0], "50 Gems 245 A Stones 60", _BOARD_PRIZES[2]),  # the label hidden, its amount left (Sol S2)
        (_BOARD_PRIZES[0], "Next Prize Rank 9-10 Gems 245 A Stones 60 50 Gems", _BOARD_PRIZES[2]),
        (_BOARD_PRIZES[0], _BOARD_PRIZES[1], "View all prizes 50 Gems"),
        ("", _BOARD_PRIZES[1], _BOARD_PRIZES[2]),  # unread
    ],
)
def test_anything_over_the_prize_panel_leaves_no_target(prizes):
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", prizes=prizes))
    assert (scr.name, scr.targets) == ("unknown", {})


def test_an_offer_is_reported_even_when_it_also_hides_the_return_bar():
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "", _BOARD_BODY + " GET ANOTHER TICKET"))
    assert (scr.name, scr.facts.get("tournament_offer")) == ("unknown", True)


@pytest.mark.parametrize("button", ["View all rizes", "View att rizes", "View all prizes", "VIEW ALI IZES"])
def test_the_view_all_prizes_button_tolerates_ocr_letter_slips(button):
    scr = screens.identify(
        _blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", prizes=(*_BOARD_PRIZES[:2], button))
    )
    assert scr.name == "tournament_board"


# Real OCR of the 2026-12-08 board after a finished run at rank 1 (logs/evidence/tournament-2026-12-08): the top prize
# has no Next Prize column, so that crop reads nothing
_TOP_LIST = (
    "6 Platinum League Try again to improve your position and win better prizes Rank Name Wave 1750 2 Recure Basti 3 "
    "1740 To be promoted to Champion League 8 DARKKNIGHT 1610 15 Shubinternet 1470"
)
_TOP_FOOT = "BATTLE Time left to join: 17h 32m Tournament ID\x07. RSUFSEVRWVUVSCRS"
_TOP_BODY = _TOP_LIST + " Current Prize Rank 1 View all Gems 425 rizes A Stones 180 " + _TOP_FOOT
_TOP_PRIZES = ("Current Prize Rank 1 Gems 425 A Stones 180", "", "View all rizes")


def _top_board_ocr(body: str = _TOP_BODY, rank_list: str = _TOP_LIST, foot: str = _TOP_FOOT, prizes=_TOP_PRIZES, button="BATTLE"):
    return _tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", body, rank_list, foot, prizes, button)


def test_the_board_at_the_top_prize_has_no_next_prize_and_offers_only_its_return_bar():
    """Live 2026-12-08 23:26: after TOURNAMENT STATS -> OK the board at rank 1 shows only its Current Prize; it is
    still the leaderboard, left only by its return bar, never BATTLE, View all prizes or a prize CLAIM."""
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr())
    assert scr.name == "tournament_board"
    assert set(scr.targets) == {"return"} and scr.targets["return"].rect == screens.REF_BATTLE_RETURN_BAR
    for name, rect, label in (
        ("battle", screens.REF_TOURNEY_BOARD_BATTLE, "BATTLE"),
        ("view_all", screens.REF_TOURNEY_PRIZE_BUTTON, "View all prizes"),
        ("claim", screens.REF_TOURNEY_PRIZE_CLAIM, "CLAIM"),
    ):
        assert not screens.validate_target("tournament_board", screens.Target(name, rect, label, ("home",)))


def test_only_the_top_prize_may_have_no_next_prize():
    prizes = ("Current Prize Rank 11 - 12 Gems 230 A Stones 56", "", "View all rizes")
    scr = screens.identify(_blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", prizes=prizes))
    assert (scr.name, scr.targets) == ("unknown", {})


@pytest.mark.parametrize("current", [
    # Rank 1 lookalikes: a split 10 / 11, or a letter read for a digit (Neon, PR #135)
    "Current Prize Rank 1 l Gems 425 A Stones 180",
    "Current Prize Rank 1 I Gems 425 A Stones 180",
    "Current Prize Rank 1 O Gems 425 A Stones 180",
    "Current Prize Rank l Gems 425 A Stones 180",
    "Current Prize Rank 11 Gems 425 A Stones 180",
    "Current Prize Rank 01 Gems 425 A Stones 180",
    "Current Prize Rank 2 Gems 425 A Stones 180",
])
def test_a_rank_1_lookalike_never_counts_as_the_top_prize(current):
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr(
        _TOP_BODY, _TOP_LIST, _TOP_FOOT, (current, "", _TOP_PRIZES[2]),
    ))
    assert (scr.name, scr.targets) == ("unknown", {})


@pytest.mark.parametrize("stray", ["X", "$", "\u20ac", "?", "A B", "X $"])
def test_the_top_prize_boards_empty_column_must_read_nothing_at_all(stray):
    """One-letter icon reads are dropped for the prize columns' match, never for the emptiness of the missing one: a
    close X or a currency sign there is something over the board (Neon, PR #135)."""
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr(
        _TOP_BODY, _TOP_LIST, _TOP_FOOT, (_TOP_PRIZES[0], stray, _TOP_PRIZES[2]),
    ))
    assert (scr.name, scr.targets) == ("unknown", {})


@pytest.mark.parametrize(
    ("body", "rank_list", "foot", "prizes"),
    [
        (_TOP_BODY + " GET ANOTHER TICKET", _TOP_LIST, _TOP_FOOT, _TOP_PRIZES),  # a ticket offer over it
        (_TOP_BODY + " 50 Gems", _TOP_LIST + " 50 Gems", _TOP_FOOT, _TOP_PRIZES),  # a gem price over the rank list
        (_TOP_BODY + " 50 Gems", _TOP_LIST, _TOP_FOOT, _TOP_PRIZES),  # a price only the full-board read sees
        (_TOP_BODY + " Gems 50", _TOP_LIST, _TOP_FOOT, (_TOP_PRIZES[0], "Gems 50", _TOP_PRIZES[2])),  # in the empty slot
        (_TOP_BODY + " $4.99", _TOP_LIST, _TOP_FOOT, (_TOP_PRIZES[0], "$4.99", _TOP_PRIZES[2])),
        (_TOP_BODY + " BUY", _TOP_LIST, _TOP_FOOT, _TOP_PRIZES),
    ],
)
def test_a_dialog_over_the_top_prize_board_still_holds(body, rank_list, foot, prizes):
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr(body, rank_list, foot, prizes))
    assert (scr.name, scr.targets) == ("unknown", {})


@pytest.mark.parametrize("prizes", [(_TOP_PRIZES[0], "Next Prize", _TOP_PRIZES[2]), (_TOP_PRIZES[0], "", "")])
def test_the_top_prize_board_still_needs_the_rest_of_its_panel_exact(prizes):
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr(prizes=prizes))
    assert (scr.name, scr.targets) == ("unknown", {})


def test_the_top_prize_board_is_not_a_prize_screen_even_with_a_claim_read():
    """Its "Current Prize" panel is informational: without "You finished rank N" and the finished-prize panel it is
    never `tournament_prize`, so no CLAIM target, even if CLAIM were read on its button."""
    scr = screens.identify(_blank_frame(), ocr_fn=_top_board_ocr(button="CLAIM"))
    assert scr.name != "tournament_prize" and "claim" not in scr.targets


@pytest.mark.parametrize("button", ["View a50 rizes", "View all rizes 50", "View all"])
def test_the_view_all_prizes_button_still_refuses_numbers_or_extra_text(button):
    scr = screens.identify(
        _blank_frame(), ocr_fn=_tourney_board_ocr("TOURNAMENT", "Tap To Return To Game", prizes=(*_BOARD_PRIZES[:2], button))
    )
    assert (scr.name, scr.targets) == ("unknown", {})


# --- Tournament entry from Home (live 2026-12-05): free ticket reveal, pre-join screen, TOURNAMENT HEAT dialog ------
# Fake OCR keyed by crop size, modelled on the real reads of the live frames (never committed: CLAUDE.md rule 5)


def _size(rect: tuple[int, int, int, int]) -> tuple[int, int]:
    return (rect[3], rect[2])


_JOIN_BODY = (
    "6 THE TOURNAMENT Platinum League Join a tournament and compete against up to 30 other players for prizes First "
    "Prize Gems 425 A Stones 180 View All Prizes User Name: Swiggity BATTLE Time left to join: 15h 3m"
)
_JOIN_PRIZE = "First Prize Gems 425 A Stones 180 View All Prizes"
_JOIN_FOOT = "BATTLE Time left to join: 15h 3m"


def _join_ocr(
    *, hdr: str = "TOURNAMENT", title: str = "THE TOURNAMENT", body: str = _JOIN_BODY, prize: str = _JOIN_PRIZE,
    foot: str = _JOIN_FOOT, button: str = "BATTLE", bar: str = "Tap To Return To Game",
):
    sizes = {
        _size(screens.REF_SCREEN_HEADER): hdr,
        _size(screens.REF_TOURNEY_JOIN_TITLE): title,
        _size(screens.REF_BATTLE_RETURN_BAR): bar,
        _size(screens.REF_TOURNEY_BOARD_BODY): body,
        _size(screens.REF_TOURNEY_JOIN_PRIZE): prize,
        _size(screens.REF_TOURNEY_BOARD_FOOT): foot,
        _size(screens.REF_TOURNEY_JOIN_BATTLE): button,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_pre_join_screen_offers_its_battle_and_return():
    """On f40d8527 this screen read as an offer over the leaderboard (`unknown`, tournament_offer): no way to enter."""
    scr = screens.identify(_blank_frame(), ocr_fn=_join_ocr())
    assert scr.name == "tournament_join"
    assert set(scr.targets) == {"battle", "return"}
    battle = scr.targets["battle"]
    assert (battle.rect, battle.label, battle.expects, battle.inset_px) == (
        screens.REF_TOURNEY_JOIN_BATTLE, "BATTLE", ("tournament_heat",), 16)
    assert scr.targets["return"].rect == screens.REF_BATTLE_RETURN_BAR
    assert scr.facts["join_left_sec"] == 15 * 3600 + 3 * 60 and scr.facts["tournament_id"] is None
    shifted = screens.Target("battle", (292, 2103, 499, 179), "BATTLE", ("tournament_heat",))
    assert not screens.validate_target("tournament_join", shifted)
    assert not screens.validate_target(
        "tournament_join", screens.Target("battle", screens.REF_TOURNEY_JOIN_BATTLE, "BATTLE", ("battle",)))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": _JOIN_BODY + " GET ANOTHER TICKET"},
        {"body": _JOIN_BODY + " GET ANOTHER T1CKET"},
        {"body": _JOIN_BODY + " SPECIAL OFFER $4.99"},
        {"body": _JOIN_BODY + " 50 Gems"},
        {"body": _JOIN_BODY + " Gems 50"},  # a gem price beyond the prize panel's own "Gems 425"
        {"body": _JOIN_BODY.replace("Gems 425", "50. Gems 425")},  # a number-first price in front of it (Sol r2 S4)
        {"body": _JOIN_BODY + " BUY"},
        {"button": "BATTLE 50 Gems"},
        {"foot": _JOIN_FOOT + " CANCEL"},
        {"foot": _JOIN_FOOT + " Gems 50"},  # a gem price in the footer alone, either word order (Sol round 1 S2)
        {"button": "BATTLE Gems 50"},
        {"prize": _JOIN_PRIZE + " $4.99"},
        {"bar": "Tap To Return To Game 50 Gems"},
    ],
)
def test_anything_priced_or_offered_over_the_pre_join_screen_holds(kwargs):
    scr = screens.identify(_blank_frame(), ocr_fn=_join_ocr(**kwargs))
    assert (scr.name, scr.targets, scr.facts.get("tournament_offer")) == ("unknown", {}, True)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"body": _JOIN_BODY + " RANK NAME WAVE"},  # the leaderboard's text: not the pre-join screen
        {"body": _JOIN_BODY + " Tournament ID: FEEHFIEUCHVTSFDR"},
        {"prize": "First Prize Gems 425 A Stones"},  # the prize panel not read whole
        {"prize": "Current Prize Rank 11 - 12 Gems 425 A Stones 180 View All Prizes"},
        {"title": "THE TOURNAMENT 2"},
        {"hdr": "TOURNAMENT 8"},
        {"body": _JOIN_BODY.replace("Join a tournament", "Enter a tournament")},
        {"bar": ""},
        {"foot": "BATTLE"},  # no join timer
    ],
)
def test_the_pre_join_screen_needs_its_own_text_and_nothing_of_the_leaderboard(kwargs):
    scr = screens.identify(_blank_frame(), ocr_fn=_join_ocr(**kwargs))
    assert scr.name != "tournament_join" and "battle" not in scr.targets


@pytest.mark.parametrize("button", ["BATTIE", "BATTLE NOW", "", "User Name: Swiggity"])
def test_a_misread_pre_join_battle_leaves_only_the_return_bar(button):
    scr = screens.identify(_blank_frame(), ocr_fn=_join_ocr(button=button))
    assert scr.name == "tournament_join" and set(scr.targets) == {"return"}


def test_a_pre_join_timer_without_a_time_leaves_only_the_return_bar():
    scr = screens.identify(_blank_frame(), ocr_fn=_join_ocr(foot="BATTLE Time left to join:"))
    assert scr.name == "tournament_join" and set(scr.targets) == {"return"}


_HEAT_WHOLE = (
    "TOURNAMENT HEAT - Increasing Heat - Overheat Heat Thorns Resistance Level 5 Thorns deal 95.0% of normal damage "
    "Knockback Resistance Level 5 Knockback force applied to enemies is reduced to 95.0% Enemy Attack Speed Level 1 "
    "Enemy attack speed is increased by 5.0% Energy Shields Down Level 1 Energy Shield recharge time is increased by "
    "1.0% BATTLE"
)


def _heat_ocr(*, title: str = "TOURNAMENT HEAT", tabs: str = "Overheat Heat", button: str = "BATTLE",
              whole: str = _HEAT_WHOLE, hdr: str = ""):
    sizes = {
        _size(screens.REF_SCREEN_HEADER): hdr,
        _size(screens.REF_TOURNEY_HEAT_TITLE): title,
        _size(screens.REF_TOURNEY_HEAT_TABS): tabs,
        _size(screens.REF_TOURNEY_HEAT_BATTLE): button,
        (2560, 1080): whole,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


@pytest.mark.parametrize("hdr", ["", "TOURNAMENT"])  # the dimmed header behind the dialog may or may not read
def test_the_heat_dialog_offers_only_its_battle(hdr):
    scr = screens.identify(_blank_frame(), ocr_fn=_heat_ocr(hdr=hdr))
    assert scr.name == "tournament_heat" and set(scr.targets) == {"battle"}
    battle = scr.targets["battle"]
    assert (battle.rect, battle.label, battle.expects, battle.inset_px) == (
        screens.REF_TOURNEY_HEAT_BATTLE, "BATTLE", ("battle",), 16)
    assert not screens.validate_target(
        "tournament_heat", screens.Target("battle", screens.REF_TOURNEY_JOIN_BATTLE, "BATTLE", ("battle",)))
    assert not screens.validate_target(
        "tournament_heat", screens.Target("close", screens.REF_TOURNEY_HEAT_BATTLE, "BATTLE", ("battle",)))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"whole": _HEAT_WHOLE + " GET ANOTHER TICKET"},
        {"whole": _HEAT_WHOLE + " $4.99"},
        {"whole": _HEAT_WHOLE + " 50 Gems"},
        {"whole": _HEAT_WHOLE + " Gems 50"},  # either word order (Sol round 1 S2)
        {"whole": _HEAT_WHOLE + " Not enough Gems"},  # any gem or Store wording on the dialog (spend audit)
        {"whole": _HEAT_WHOLE + " 1.5K Gems"},
        {"whole": _HEAT_WHOLE + " Go to Store"},
        {"button": "BATTLE Gems 50"},
        {"whole": _HEAT_WHOLE + " BUY"},
        *({"whole": _HEAT_WHOLE + " " + price} for price in ("$€9.99", "€9.99", "4.999 USD", "USD 59.99", "£ 5")),
        {"button": "BATTLE 1 TICKET"},
    ],
)
def test_anything_priced_on_the_heat_dialog_holds(kwargs):
    scr = screens.identify(_blank_frame(), ocr_fn=_heat_ocr(**kwargs))
    assert (scr.name, scr.targets, scr.facts.get("tournament_offer")) == ("unknown", {}, True)


@pytest.mark.parametrize(
    "kwargs",
    [{"tabs": "Heat"}, {"tabs": "Overheat Heat Extreme"}, {"button": "BATTIE"}, {"button": ""},
     {"whole": ""},  # the whole frame unread: nothing proves no price on it (Sol round 1 S2)
     {"title": "TOURNAMENT HEAT 2"}],
)
def test_the_heat_dialog_needs_its_title_tabs_and_exact_battle(kwargs):
    scr = screens.identify(_blank_frame(), ocr_fn=_heat_ocr(**kwargs))
    assert scr.name != "tournament_heat" and not scr.targets


def _ticket_ocr(*, skip: str = "SKIP", prize: str = "1 TICKET", claim: str = "CLAIM",
                whole: str = "SKIP 1 TICKET CLAIM", hdr: str = ""):
    sizes = {
        _size(screens.REF_SCREEN_HEADER): hdr,
        _size(screens.REF_TOURNEY_TICKET_SKIP): skip,
        _size(screens.REF_TOURNEY_TICKET_PRIZE): prize,
        _size(screens.REF_TOURNEY_TICKET_CLAIM_LABEL): claim,
        (2560, 1080): whole,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_free_ticket_reveal_offers_only_its_claim():
    scr = screens.identify(_blank_frame(), ocr_fn=_ticket_ocr())
    assert scr.name == "tournament_ticket" and set(scr.targets) == {"claim"}
    claim = scr.targets["claim"]
    assert (claim.rect, claim.label, claim.expects) == (
        screens.REF_TOURNEY_TICKET_CLAIM, "CLAIM", ("tournament_join", "tournament_board", *screens.CALENDAR_LEAVES_TO))
    # validate_target: only this CLAIM, at this rect; never SKIP, never CLAIM elsewhere or on another screen
    assert screens.validate_target("tournament_ticket", claim)
    assert not screens.validate_target(
        "tournament_ticket", screens.Target("claim", (265, 1883, 550, 166), "CLAIM", ("tournament_join",)))
    assert not screens.validate_target(
        "tournament_ticket", screens.Target("skip", screens.REF_TOURNEY_TICKET_SKIP, "SKIP", ("tournament_join",)))
    assert not screens.validate_target("tournament_join", claim)
    assert not screens.validate_target("home", claim)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"prize": "20 GEMS", "whole": "SKIP 20 GEMS CLAIM"},  # the Store gift's gem reveal, or any other prize
        {"prize": "2 TICKETS", "whole": "SKIP 2 TICKETS CLAIM"},
        {"prize": "1 TICKET $0.99", "whole": "SKIP 1 TICKET $0.99 CLAIM"},
        {"whole": "SKIP 1 TICKET CLAIM $0.99"},  # a price anywhere else on the frame
        {"whole": "SKIP 1 TICKET CLAIM BUY"},
        {"whole": "SKIP 1 TICKET NEXT CLAIM"},
        {"claim": "CLAIM 50 Gems"},
        {"claim": "BUY"},
        {"claim": ""},  # CLAIM not read inside its button
        {"skip": ""},
        {"hdr": "TOURNAMENT"},  # a header over it: another screen
    ],
)
def test_the_free_ticket_reveal_needs_exactly_its_three_texts(kwargs):
    scr = screens.identify(_blank_frame(), ocr_fn=_ticket_ocr(**kwargs))
    assert scr.name != "tournament_ticket" and not scr.targets


def _event_boost_frame(*, x: str = "x", border: bool = True) -> np.ndarray:
    """A synthetic EVENT BOOST offer: the dialog's white frame and its X (or a filled square, or nothing) top right."""
    frame = _blank_frame()
    if border:
        cv2.rectangle(frame, (76, 811), (1004, 1711), (255, 255, 255), 4)
    if x == "x":
        cv2.line(frame, (927, 844), (975, 890), (255, 255, 255), 12)
        cv2.line(frame, (975, 844), (927, 890), (255, 255, 255), 12)
    elif x == "square":
        cv2.rectangle(frame, (925, 842), (978, 893), (255, 255, 255), -1)
    return frame


def _event_boost_ocr(hdr: str = "BATTLE", title: str = "Supercharge your rewards!", panel: str = "EVENT BOOST"):
    """OCR fake keyed by crop size: Home's header, the offer's title and its panel heading read as given."""
    sizes = {
        (screens.REF_SCREEN_HEADER[3], screens.REF_SCREEN_HEADER[2]): hdr,
        (screens.REF_EVENT_BOOST_TITLE[3], screens.REF_EVENT_BOOST_TITLE[2]): title,
        (screens.REF_EVENT_BOOST_PANEL[3], screens.REF_EVENT_BOOST_PANEL[2]): panel,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_event_boost_offer_over_home_offers_only_its_x():
    scr = screens.identify(_event_boost_frame(), ocr_fn=_event_boost_ocr())
    assert scr.name == "event_boost_offer"
    assert list(scr.targets) == ["close"]
    close = scr.targets["close"]
    assert close.rect == screens.REF_EVENT_BOOST_X and close.expects == ("home",) and close.inset_px == 16
    # The 16px inset plus the tap's jitter and drift stays on the X, far from the price button (about 825, 1570)
    x, y, w, h = close.rect
    assert x + 16 - 7 >= 911 and y + h - 16 + 7 <= 900
    # Only nav's own handler leaves it: the shared graph has no edge out
    assert screens.plan_path("event_boost_offer", "home") is None


@pytest.mark.parametrize(
    "ocr",
    [
        {"title": "Special Offer"},
        {"title": "Supercharge your rewards! $14.99"},
        {"title": ""},
        {"panel": "STARTER PACK"},
        {"panel": "EVENT BOOST $14.99"},
        {"panel": ""},
        {"hdr": ""},  # Home not read behind the dialog
        {"hdr": "TOURNAMENT"},
        {"hdr": "CARDS"},
    ],
)
def test_the_event_boost_offer_needs_its_exact_title_panel_and_home_behind(ocr):
    assert screens.identify(_event_boost_frame(), ocr_fn=_event_boost_ocr(**ocr)).name != "event_boost_offer"


@pytest.mark.parametrize("frame_kw", [{"x": "none"}, {"x": "square"}, {"border": False}])
def test_the_event_boost_offer_needs_its_x_and_frame_by_pixels(frame_kw):
    frame = _event_boost_frame(**frame_kw)
    assert not screens.event_boost_layout(frame)
    assert screens.identify(frame, ocr_fn=_event_boost_ocr()).name != "event_boost_offer"


@pytest.mark.parametrize(
    "target",
    [
        screens.Target("close", (700, 1500, 260, 130), "X", ("home",)),  # the price button
        screens.Target("close", (911, 900, 80, 80), "X", ("home",)),
        screens.Target("price", screens.REF_EVENT_BOOST_X, "X", ("home",)),
        screens.Target("close", screens.REF_EVENT_BOOST_X, "$14.99", ("home",)),
        screens.Target("close", screens.REF_EVENT_BOOST_X, "X", ("battle",)),
        screens.Target("close", screens.REF_EVENT_BOOST_X, "X", ("home",), inset_px=0),
    ],
)
def test_the_event_boost_offer_refuses_any_other_target(target):
    assert not screens.validate_target("event_boost_offer", target)


def _update_popup_frame(*, x: str = "x", missing_border: str | None = None) -> np.ndarray:
    """A synthetic UPDATE AVAILABLE dialog: its white frame and X (or filled square, or no X for forced-update)."""
    frame = _blank_frame()
    if missing_border != "all":
        if missing_border != "top":
            cv2.line(frame, (118, 995), (961, 995), (255, 255, 255), 4)
        if missing_border != "bottom":
            cv2.line(frame, (118, 1565), (961, 1565), (255, 255, 255), 4)
        if missing_border != "left":
            cv2.line(frame, (118, 995), (118, 1565), (255, 255, 255), 4)
        if missing_border != "right":
            cv2.line(frame, (961, 995), (961, 1565), (255, 255, 255), 4)
    if x == "x":
        cv2.line(frame, (880, 1021), (932, 1073), (255, 255, 255), 12)
        cv2.line(frame, (932, 1021), (880, 1073), (255, 255, 255), 12)
    elif x == "square":
        cv2.rectangle(frame, (878, 1019), (933, 1074), (255, 255, 255), -1)
    return frame


def _update_popup_ocr(
    hdr: str = "BATTLE",
    title: str = "UPDATE AVAILABLE",
    body: str = "A new version of the game is available!",
    button: str = "PLAY STORE",
    dialog: str | None = None,
):
    """OCR fake keyed by crop size: contrast-stretched Home header and the dialog's four interior crops."""
    full_dialog = f"{title} {body} {button}" if dialog is None else dialog
    sizes = {
        (screens.REF_SCREEN_HEADER[3], screens.REF_SCREEN_HEADER[2]): hdr,
        (screens.REF_UPDATE_AVAILABLE_TITLE[3], screens.REF_UPDATE_AVAILABLE_TITLE[2]): title,
        (screens.REF_UPDATE_AVAILABLE_BODY[3], screens.REF_UPDATE_AVAILABLE_BODY[2]): body,
        (screens.REF_UPDATE_AVAILABLE_BUTTON[3], screens.REF_UPDATE_AVAILABLE_BUTTON[2]): button,
        (screens.REF_UPDATE_AVAILABLE_DIALOG[3], screens.REF_UPDATE_AVAILABLE_DIALOG[2]): full_dialog,
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_update_popup_over_home_offers_only_its_x():
    scr = screens.identify(_update_popup_frame(), ocr_fn=_update_popup_ocr())
    assert scr.name == "update_available"
    assert list(scr.targets) == ["close"]
    close = scr.targets["close"]
    assert close.rect == screens.REF_UPDATE_AVAILABLE_X and close.label == "X"
    assert close.expects == ("home",) and close.inset_px == 16
    # The X rect even grown by jitter + drift cannot reach the PLAY STORE button
    reach = TAP_JITTER_PX + TAP_DRIFT_PX
    xx, xy, xw, xh = close.rect
    bx, by, bw, bh = screens.REF_UPDATE_AVAILABLE_BUTTON
    assert xx - reach > bx + bw and xy + xh + reach < by
    # Only nav's own handler leaves it: the shared graph has no edge out
    assert screens.plan_path("update_available", "home") is None


@pytest.mark.parametrize(
    "ocr",
    [
        {"title": "SPECIAL OFFER"},
        {"title": "UPDATE AVAILABLE!"},
        {"title": "UPDATE AVAILABLE $4.99"},
        {"title": ""},
        {"body": "Buy a starter pack!"},
        {"body": "A new version is available for $4.99"},
        {"body": ""},
        {"button": ""},
        {"button": "UPDATE"},
        {"button": "BUY"},
        {"button": "PLAY STORE $0.99"},
        {"hdr": ""},  # Home not read behind the dialog
        {"hdr": "TOURNAMENT"},
        {"hdr": "CARDS"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE $4.99"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE EUR 5"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE 0.99"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE BUY"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE SPECIAL OFFER"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE 50 GEMS"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE CLAIM"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! .99 PLAY STORE"},
        {"dialog": "UPDATE AVAILABLE A new version of the game is available! PLAY STORE LATER"},
        {"dialog": ""},
    ],
)
def test_update_popup_refuses_wrong_text_missing_play_store_or_prices(ocr):
    assert screens.identify(_update_popup_frame(), ocr_fn=_update_popup_ocr(**ocr)).name != "update_available"


@pytest.mark.parametrize(
    "frame_kw",
    [
        {"x": "none"},  # forced-update variant without an X stays unknown
        {"x": "square"},
        {"missing_border": "all"},
        {"missing_border": "top"},
        {"missing_border": "bottom"},
        {"missing_border": "left"},
        {"missing_border": "right"},
    ],
)
def test_update_popup_needs_its_x_and_frame_by_pixels(frame_kw):
    frame = _update_popup_frame(**frame_kw)
    assert not screens.update_available_layout(frame)
    assert screens.identify(frame, ocr_fn=_update_popup_ocr()).name == "unknown"


@pytest.mark.parametrize(
    "target",
    [
        screens.Target("close", screens.REF_UPDATE_AVAILABLE_BUTTON, "X", ("home",)),  # PLAY STORE button
        screens.Target("close", (866, 1080, 80, 80), "X", ("home",)),
        screens.Target("play_store", screens.REF_UPDATE_AVAILABLE_X, "X", ("home",)),
        screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "PLAY STORE", ("home",)),
        screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "$4.99", ("home",)),
        screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "X", ("battle",)),
        screens.Target("close", screens.REF_UPDATE_AVAILABLE_X, "X", ("home",), inset_px=0),
    ],
)
def test_update_popup_refuses_any_other_target(target):
    assert not screens.validate_target("update_available", target)


_WELCOME_DIALOG_TEXT = "x WELCOME BACK Resume previous round? Resumes Remaining: 25 Tier 11 Wave 5586 6 End run Resume"


def _welcome_frame(*, x: bool = True, border: bool = True) -> np.ndarray:
    """A synthetic WELCOME BACK dialog: its white frame and X, as measured on 2026-12-22."""
    frame = _blank_frame()
    if border:
        cv2.rectangle(frame, (147, 810), (932, 1649), (255, 255, 255), 3)
    if x:
        cv2.line(frame, (854, 843), (902, 891), (255, 255, 255), 12)
        cv2.line(frame, (902, 843), (854, 891), (255, 255, 255), 12)
    return frame


def _welcome_ocr(hdr="BATTLE", title="WELCOME BACK", body="Resume previous round? Resumes Remaining: 25",
                 run="Tier 11 Wave 5586", end="End run", resume="Resume", dialog=_WELCOME_DIALOG_TEXT):
    sizes = {
        (ref[3], ref[2]): text for ref, text in (
            (screens.REF_SCREEN_HEADER, hdr), (screens.REF_WELCOME_TITLE, title), (screens.REF_WELCOME_BODY, body),
            (screens.REF_WELCOME_RUN, run), (screens.REF_WELCOME_END, end), (screens.REF_WELCOME_RESUME, resume),
            (screens.REF_WELCOME_DIALOG, dialog),
        )
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_welcome_back_dialog_offers_only_its_resume():
    scr = screens.identify(_welcome_frame(), ocr_fn=_welcome_ocr())
    assert scr.name == "welcome_back" and scr.facts == {"tier": 11, "wave": 5586, "resumes_left": 25}
    assert set(scr.targets) == {"resume"} and scr.targets["resume"].rect == screens.REF_WELCOME_RESUME
    x, _y, _w, _h = screens.REF_WELCOME_RESUME
    ex, _ey, ew, _eh = screens.REF_WELCOME_END
    assert x - (ex + ew) > 100  # clear of End run
    assert screens.plan_path("welcome_back", "battle") is None  # only nav's own handler leaves it


@pytest.mark.parametrize(
    "ocr",
    [
        {"hdr": "CARDS"}, {"title": "WELCOME"}, {"body": "End previous round? Resumes Remaining: 25"},
        {"body": "Resume previous round? Resumes Remaining: 0"}, {"body": "Resume previous round?"}, {"run": "Tier 11"},
        {"end": "Resume", "resume": "End run"}, {"end": ""}, {"resume": ""}, {"resume": "Resume 50"},
        {"dialog": _WELCOME_DIALOG_TEXT + " 50 Gems"}, {"dialog": _WELCOME_DIALOG_TEXT + " $4.99"},
        {"dialog": _WELCOME_DIALOG_TEXT + " SPECIAL OFFER"}, {"dialog": _WELCOME_DIALOG_TEXT + " BUY"},
    ],
)
def test_the_welcome_back_dialog_refuses_swapped_unread_or_priced_text(ocr):
    scr = screens.identify(_welcome_frame(), ocr_fn=_welcome_ocr(**ocr))
    assert scr.name != "welcome_back" and not scr.targets


@pytest.mark.parametrize("frame_kw", [{"x": False}, {"border": False}])
def test_the_welcome_back_dialog_needs_its_x_and_frame_by_pixels(frame_kw):
    assert screens.identify(_welcome_frame(**frame_kw), ocr_fn=_welcome_ocr()).name != "welcome_back"


@pytest.mark.parametrize(
    "target",
    [
        screens.Target("resume", screens.REF_WELCOME_END, "Resume", ("battle",)),
        screens.Target("resume", screens.REF_WELCOME_RESUME, "End run", ("battle",)),
        screens.Target("end", screens.REF_WELCOME_RESUME, "Resume", ("battle",)),
        screens.Target("resume", screens.REF_WELCOME_RESUME, "Resume", ("home",)),
        screens.Target("resume", screens.REF_WELCOME_RESUME, "Resume", ("battle",), inset_px=0),
    ],
)
def test_the_welcome_back_dialog_refuses_any_other_target(target):
    assert not screens.validate_target("welcome_back", target)


_FREE_TICKET_TEXT = "Free Ticket A new tournament is open, take a free ticket to compete for great prizes CLAIM"


def _free_ticket_frame(missing: str = "") -> np.ndarray:
    """A synthetic Free Ticket dialog: its white frame, as measured on 2026-12-22."""
    frame = _blank_frame()
    for side, (p1, p2) in {
        "top": ((117, 861), (962, 864)), "bottom": ((117, 1695), (962, 1698)),
        "left": ((117, 861), (119, 1698)), "right": ((960, 861), (962, 1698)),
    }.items():
        if side != missing:
            cv2.rectangle(frame, p1, p2, (255, 255, 255), -1)
    return frame


def _free_ticket_ocr(hdr="BATTLE", claim="CLAIM", dialog=_FREE_TICKET_TEXT):
    sizes = {
        (ref[3], ref[2]): text for ref, text in (
            (screens.REF_SCREEN_HEADER, hdr), (screens.REF_FREE_TICKET_CLAIM, claim),
            (screens.REF_FREE_TICKET_DIALOG, dialog),
        )
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_free_ticket_dialog_offers_only_its_claim():
    scr = screens.identify(_free_ticket_frame(), ocr_fn=_free_ticket_ocr())
    assert scr.name == "free_ticket" and set(scr.targets) == {"claim"}
    assert scr.targets["claim"].rect == screens.REF_FREE_TICKET_CLAIM
    x, y, w, h = screens.REF_FREE_TICKET_CLAIM
    assert 353 <= x and x + w <= 727 and 1487 <= y and y + h <= 1617  # inside the button as measured
    assert screens.plan_path("free_ticket", "home") is None  # only nav's own handler leaves it


@pytest.mark.parametrize(
    "ocr",
    [
        {"hdr": "CARDS"}, {"hdr": ""}, {"claim": ""}, {"claim": "BUY"}, {"claim": "CLAIM 50"}, {"dialog": ""},
        {"dialog": _FREE_TICKET_TEXT.replace("Free Ticket", "Ticket")},
        {"dialog": _FREE_TICKET_TEXT.replace("take a free ticket", "buy a ticket")},
        {"dialog": _FREE_TICKET_TEXT + " 50 Gems"}, {"dialog": _FREE_TICKET_TEXT + " $4.99"},
        {"dialog": _FREE_TICKET_TEXT + " BUY"}, {"dialog": _FREE_TICKET_TEXT + " 100"},
    ],
)
def test_the_free_ticket_dialog_refuses_any_other_text(ocr):
    scr = screens.identify(_free_ticket_frame(), ocr_fn=_free_ticket_ocr(**ocr))
    assert scr.name != "free_ticket" and not scr.targets


@pytest.mark.parametrize("missing", ["top", "bottom", "left", "right"])
def test_the_free_ticket_dialog_needs_its_whole_frame_by_pixels(missing):
    assert screens.identify(_free_ticket_frame(missing), ocr_fn=_free_ticket_ocr()).name != "free_ticket"


@pytest.mark.parametrize(
    "target",
    [
        screens.Target("claim", (290, 1985, 506, 155), "CLAIM", ("home",)),  # Home's BATTLE behind the dialog
        screens.Target("claim", screens.REF_FREE_TICKET_CLAIM, "BUY", ("home",)),
        screens.Target("battle", screens.REF_FREE_TICKET_CLAIM, "CLAIM", ("home",)),
        screens.Target("claim", screens.REF_FREE_TICKET_CLAIM, "CLAIM", ("home",), inset_px=0),
    ],
)
def test_the_free_ticket_dialog_refuses_any_other_target(target):
    assert not screens.validate_target("free_ticket", target)


_CALENDAR_DIALOG_TEXT = (
    "Holiday Login X Calendar Enjoy 7 days of holiday rewards! Da 4 O Relic 150 100 25 O 150 25 150 BONUS "
    "Claim 7 more days to earn the bonus prize CLAIM Event Ends In: 13d 14h 51m"
)  # as read on the live frame, 2026-12-21


def _calendar_frame(*, x: bool = True, border: bool = True) -> np.ndarray:
    """A synthetic Holiday Login Calendar: its white frame and X."""
    frame = _blank_frame()
    if border:
        cv2.rectangle(frame, (117, 489), (962, 2070), (255, 255, 255), 3)
    if x:
        cv2.line(frame, (866, 536), (914, 584), (255, 255, 255), 12)
        cv2.line(frame, (914, 536), (866, 584), (255, 255, 255), 12)
    return frame


def _calendar_ocr(hdr="BATTLE", title="Holiday Login Calendar", body="Enjoy 7 days of holiday rewards!", button="CLAIM",
                  dialog=_CALENDAR_DIALOG_TEXT):
    sizes = {
        (ref[3], ref[2]): text for ref, text in (
            (screens.REF_SCREEN_HEADER, hdr), (screens.REF_CALENDAR_TITLE, title), (screens.REF_CALENDAR_BODY, body),
            (screens.REF_CALENDAR_CLAIM, button), (screens.REF_CALENDAR_DIALOG, dialog),
        )
    }
    return lambda crops: [sizes.get(c.shape[:2], "") for c in crops]


def test_the_login_calendar_over_home_offers_its_claim_and_its_x():
    scr = screens.identify(_calendar_frame(), ocr_fn=_calendar_ocr())
    assert scr.name == "holiday_calendar" and set(scr.targets) == {"claim", "close"}
    assert scr.targets["claim"].rect == screens.REF_CALENDAR_CLAIM
    assert scr.targets["close"].rect == screens.REF_CALENDAR_X
    assert screens.plan_path("holiday_calendar", "home") is None  # only nav's own handler leaves it


@pytest.mark.parametrize("button", ["", "CLAIMED", "CLAIM 50", "COME BACK TOMORROW"])
def test_the_login_calendar_without_an_exact_claim_offers_only_its_x(button):
    assert set(screens.identify(_calendar_frame(), ocr_fn=_calendar_ocr(button=button)).targets) == {"close"}


@pytest.mark.parametrize(
    "ocr",
    [
        {"title": "Holiday Sale"},
        {"title": ""},
        {"body": "Enjoy 7 days of holiday rewards for $4.99"},
        {"body": ""},
        {"hdr": ""},  # Home not read behind the dialog
        {"hdr": "CARDS"},
        {"button": "BUY"},
        {"button": "50 GEMS"},
        {"dialog": _CALENDAR_DIALOG_TEXT + " $4.99"},
        {"dialog": _CALENDAR_DIALOG_TEXT + " EUR 5"},
        {"dialog": _CALENDAR_DIALOG_TEXT + " Unlock all days"},
        {"dialog": _CALENDAR_DIALOG_TEXT + " SPECIAL OFFER"},
    ],
)
def test_the_login_calendar_refuses_wrong_text_and_anything_priced(ocr):
    scr = screens.identify(_calendar_frame(), ocr_fn=_calendar_ocr(**ocr))
    assert scr.name != "holiday_calendar" and not scr.targets


@pytest.mark.parametrize("frame_kw", [{"x": False}, {"border": False}])
def test_the_login_calendar_needs_its_x_and_frame_by_pixels(frame_kw):
    assert screens.identify(_calendar_frame(**frame_kw), ocr_fn=_calendar_ocr()).name != "holiday_calendar"


@pytest.mark.parametrize(
    "target",
    [
        screens.Target("claim", screens.REF_CALENDAR_X, "CLAIM", ("home",)),
        screens.Target("claim", screens.REF_CALENDAR_CLAIM, "BUY", ("home",)),
        screens.Target("close", screens.REF_CALENDAR_CLAIM, "X", ("home",)),
        screens.Target("close", screens.REF_CALENDAR_X, "X", ("home",), inset_px=0),
    ],
)
def test_the_login_calendar_refuses_any_other_target(target):
    assert not screens.validate_target("holiday_calendar", target)


_SKIP_LINE = (358, 850, "SKIP")
_REVEAL_CLAIM_LINE = (1943, 470, "CLAIM")


@pytest.mark.parametrize("prize", ["150 GEMS", "100 MEDALS", "25 POWER STONES"])
def test_the_calendars_reveal_is_left_by_its_claim(prize):
    scr = geometry.calendar_reveal([_SKIP_LINE, (1439, 380, prize), _REVEAL_CLAIM_LINE], (2560, 1080, 3))
    assert scr.name == "calendar_reveal" and scr.facts["prize"] == prize
    assert scr.targets["dismiss"].rect == screens.REF_STORE_REVEAL_CLAIM


def test_the_calendars_relic_reveal_is_left_by_its_ok():
    lines = [_SKIP_LINE, (700, 380, "New Rare Relic"), (1439, 380, "Candy Cane"), (1940, 505, "OK")]
    assert geometry.calendar_reveal(lines, (2560, 1080, 3)).targets["dismiss"].label == "OK"


@pytest.mark.parametrize(
    "lines",
    [
        [],
        [_REVEAL_CLAIM_LINE, (1439, 380, "150 GEMS")],  # no SKIP
        [_SKIP_LINE, _REVEAL_CLAIM_LINE],  # no prize
        [_SKIP_LINE, (1439, 380, "USD 5"), _REVEAL_CLAIM_LINE],
        [_SKIP_LINE, (1439, 380, "5 USD"), _REVEAL_CLAIM_LINE],
        [_SKIP_LINE, (1439, 380, "150 GEMS"), (1700, 380, "Get double for $1.99"), _REVEAL_CLAIM_LINE],
        [_SKIP_LINE, (1439, 380, "150 GEMS"), (700, 470, "CLAIM")],  # not on its button
    ],
)
def test_anything_else_is_not_the_calendars_reveal(lines):
    assert geometry.calendar_reveal(lines, (2560, 1080, 3)) is None
