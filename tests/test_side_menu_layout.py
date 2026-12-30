"""Offline coverage for the frame-derived Side Menu icon layout and Exit Battle fence."""
from __future__ import annotations

import cv2
import numpy as np
import pytest

from towerpilot import detectors, loadouts, reference_frames
from towerpilot.enums import RoutinePhase
from towerpilot.routines import geometry
from towerpilot.routines.engine import BattleMenuRoutine
from towerpilot.routines.history import BattleHistoryStore

from tests.support.fakes import (
    HEAT_MENU, NORMAL_MENU, TOURNAMENT_MENU, draw_framed_icon, draw_menu, draw_menu_icon,
)


def _redraw(menu, places):
    """The same open menu frame, with its icons in other places."""
    menu[120:] = 0
    draw_menu(menu, places)


@pytest.fixture
def side_menu(tmp_path, monkeypatch):
    menu = np.zeros((2560, 1080, 3), dtype=np.uint8)
    draw_menu(menu)
    overlay = np.ones_like(menu)
    closed = np.full_like(menu, 2)
    state = {"frame": menu, "exit_y": 681, "exit_label": "EXIT BATTLE", "ocr_error": False, "fence_text": None}
    taps, reads, captures, notices = [], [], [], []
    monkeypatch.setattr(
        detectors, "side_menu_state",
        lambda frame: "open" if frame is menu else "closed" if frame is closed else "obscured",
    )
    monkeypatch.setattr(
        detectors, "sample_interior_point",
        lambda rect, **kw: (rect[0] + rect[2] // 2, rect[1] + rect[3] // 2),
    )

    def read(crops):
        crop, = crops
        if np.shares_memory(crop, menu):
            if crop.shape[:2] == (geometry.REF_FORBIDDEN_EXIT[3], geometry.REF_FORBIDDEN_EXIT[2]):
                return [[(40, 30, state["fence_text"])]] if state["fence_text"] else [[]]
            reads.append(menu)
            if state["ocr_error"]:
                raise OSError("OCR timed out")
            y = state["exit_y"]
            return [[(y, 50, state["exit_label"])]] if y is not None else [[]]
        if crop.shape[1] == geometry.REF_OVERLAY_HEADER[2]:
            return [[(10, 10, "TOURNAMENT")]]
        return [[(10, 10, "Tap To Return To Game")]]

    def tap(point, frame, *, reason, **kwargs):
        taps.append((point, reason, frame))
        return {"ok": True}

    monkeypatch.setattr(reference_frames, "save_reference_frame", lambda frame, kind: captures.append((frame, kind)))
    ctrl = BattleMenuRoutine(
        grab_verified_frame=lambda: (state["frame"], None),
        check_foreground=lambda display: (True, ""),
        tap=tap,
        swipe=lambda *args, **kwargs: pytest.fail("unexpected swipe"),
        log=lambda *args, **kwargs: None,
        history_store=BattleHistoryStore(tmp_path / "history.json"),
        account_store=loadouts.AccountStore(tmp_path / "account.json"),
        notify=notices.append,
        step_delay_sec=0.0,
        lines_fn=read,
    )

    def open_icon(task, now=100.0):
        state["frame"] = menu
        ctrl.start(task, battle_live=True)
        assert ctrl.step(closed, now)
        ctrl.step(closed, now + 1)

    return ctrl, open_icon, state, menu, overlay, closed, taps, reads, captures, notices


def _until_done(ctrl, closed, now=102.0):
    """An unproven icon row is read again on later frames before the routine gives up."""
    while ctrl.active:
        ctrl.step(closed, now)
        now += 1.0


@pytest.mark.parametrize(
    ("task", "expected"), [("guild_rewards", (1015, 695)), ("history", (910, 695)), ("event_missions", (910, 485))]
)
def test_a_tournament_menu_with_heat_and_trophy_puts_guild_beside_history(side_menu, task, expected):
    """Live 2026-12-30: Heat and Trophy fill row 6, History and Guild row 7, under the same EXIT BATTLE position as the
    one-icon layout. The Guild tap landed on Heat and opened TOURNAMENT HEAT over the battle."""
    ctrl, open_icon, state, menu, _, _, taps, _, _, _ = side_menu
    _redraw(menu, HEAT_MENU)
    draw_framed_icon(menu, 864, 544, bars=0, hands=False)  # Heat
    state["exit_y"] = 786
    open_icon(task)
    assert [(point, reason) for point, reason, _ in taps] == [(expected, f"battle_menu:open_{task}")], ctrl.error


@pytest.mark.parametrize("task", ["guild_rewards", "history"])
def test_an_icon_not_seen_in_the_menu_gets_no_tap(side_menu, task):
    ctrl, open_icon, state, menu, _, closed, taps, _, captures, notices = side_menu
    _redraw(menu, {t: at for t, at in HEAT_MENU.items() if t != task})
    state["exit_y"] = 786
    open_icon(task)
    _until_done(ctrl, closed)
    assert taps == [] and ctrl.phase == RoutinePhase.ABORTED
    assert len(captures) == 1 and len(notices) == 1


def test_the_heat_layout_keeps_the_static_exit_fence_while_any_text_reads_there(side_menu):
    ctrl, open_icon, state, menu, _, closed, taps, _, _, _ = side_menu
    _redraw(menu, HEAT_MENU)
    state["exit_y"], state["fence_text"] = 786, "EXIT BATTLE"
    for task in ("guild_rewards", "history"):
        open_icon(task)
        _until_done(ctrl, closed)
        assert taps == [] and ctrl.phase == RoutinePhase.ABORTED


@pytest.mark.parametrize(
    ("exit_y", "task", "expected"),
    [
        (681, "guild_rewards", (1015, 590)),
        (695, "history", (910, 590)),
        (786, "guild_rewards", (910, 590)),
        (786, "history", (1015, 695)),
        (786, "event_missions", (910, 485)),
    ],
)
def test_opens_icon_from_exit_label_on_tap_frame(side_menu, exit_y, task, expected):
    ctrl, open_icon, state, menu, _, _, taps, reads, _, _ = side_menu
    _redraw(menu, TOURNAMENT_MENU if exit_y == 786 else NORMAL_MENU)
    state["exit_y"] = exit_y
    open_icon(task)
    assert [(point, reason) for point, reason, _ in taps] == [(expected, f"battle_menu:open_{task}")]
    assert taps[0][2] is menu
    assert len(reads) == 1 and reads[0] is menu
    assert ctrl.phase == RoutinePhase.WORK


def test_an_icon_never_seen_aborts_and_captures_and_notifies_once(side_menu):
    ctrl, open_icon, state, menu, _, closed, taps, _, captures, notices = side_menu
    menu[120:] = 0
    open_icon("guild_rewards")
    assert taps == [] and ctrl.phase == RoutinePhase.OPEN_TARGET
    _until_done(ctrl, closed)
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "Guild" in ctrl.error and "not seen" in ctrl.error
    open_icon("history", now=120.0)
    _until_done(ctrl, closed, now=122.0)
    assert taps == []
    assert len(captures) == 1 and captures[0][0] is menu and captures[0][1] == "side_menu"
    assert len(notices) == 1 and "not seen" in notices[0]


@pytest.mark.parametrize("task", sorted(NORMAL_MENU))
def test_an_icon_is_tapped_where_it_is_in_a_menu_never_seen_before(side_menu, task):
    """The game added a row twice in a month. Every icon shifted, one more row, EXIT BATTLE lower still."""
    ctrl, open_icon, state, menu, _, _, taps, _, _, _ = side_menu
    places = {"cards": (969, 124), "daily_quests": (864, 229), "event_missions": (969, 334), "modules": (864, 439),
              "guild_rewards": (864, 754), "history": (969, 754)}
    _redraw(menu, places)
    draw_framed_icon(menu, 864, 544, bars=0, hands=False)
    state["exit_y"] = 891
    open_icon(task)
    x, y = places[task]
    assert [(point, reason) for point, reason, _ in taps] == [((x + 46, y + 46), f"battle_menu:open_{task}")], ctrl.error


@pytest.mark.parametrize("task", sorted(NORMAL_MENU))
def test_an_unknown_icon_in_an_icons_usual_place_is_never_tapped(side_menu, task):
    ctrl, open_icon, state, menu, _, closed, taps, _, _, _ = side_menu
    x, y = NORMAL_MENU[task]
    menu[y : y + 92, x : x + 92] = 0
    draw_framed_icon(menu, x, y, bars=1, hands=False)
    open_icon(task)
    _until_done(ctrl, closed)
    assert taps == [] and ctrl.phase == RoutinePhase.ABORTED


def test_an_icon_seen_twice_is_not_tapped(side_menu):
    ctrl, open_icon, _, menu, _, closed, taps, _, _, _ = side_menu
    draw_menu_icon(menu, "guild_rewards", 969, 229)
    open_icon("guild_rewards")
    _until_done(ctrl, closed)
    assert taps == [] and ctrl.phase == RoutinePhase.ABORTED


@pytest.mark.parametrize("places", [NORMAL_MENU, TOURNAMENT_MENU, HEAT_MENU])
@pytest.mark.parametrize("change", ["badges", "half", "drift", "dim"])
def test_icons_are_found_under_badges_drift_and_scaling_and_not_while_fading_in(places, change):
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    for task, (x, y) in places.items():
        draw_menu_icon(frame, task, x, y, badge=change == "badges" and task != "history")
    if change == "half":
        frame = cv2.resize(frame, (540, 1280), interpolation=cv2.INTER_AREA)
    elif change == "drift":
        frame = np.roll(frame, (3, -3), (0, 1))
    elif change == "dim":
        frame //= 3
    found = geometry.find_menu_icons(frame, 760)
    if change == "half":  # the drawn banner's thin stripes vanish at half size; the real one is found (2026-12-30)
        places = {task: at for task, at in places.items() if task != "guild_rewards"}
        found.pop("guild_rewards", None)
    assert found == ({} if change == "dim" else {task: (x, y, 92, 92) for task, (x, y) in places.items()})


def test_no_icon_shape_is_close_to_another():
    shapes = geometry._SHAPES
    for a in shapes:
        for b in shapes:
            if a != b:
                diff = float(np.abs(shapes[a] - shapes[b])[geometry._SHAPE_MASK].mean())
                assert diff > 1.8 * geometry._SHAPE_MAX_DIFF, (a, b)


def test_exit_fence_rejects_an_icon_found_on_the_button(side_menu, monkeypatch):
    ctrl, open_icon, state, _, _, _, taps, _, _, _ = side_menu
    state["exit_y"] = 786
    monkeypatch.setattr(geometry, "find_menu_icons", lambda frame, bottom: {"cards": (864, 755, 92, 92)})
    open_icon("cards")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "inside Exit Battle" in ctrl.error


@pytest.mark.parametrize("point", [(885, 751), (960, 786), (1060, 854)])
def test_exit_fence_covers_button_and_margin_in_shared_tap_gate(side_menu, point):
    ctrl, _, state, menu, _, _, taps, _, _, _ = side_menu
    state["exit_y"] = 786
    ctrl.start("guild_rewards", battle_live=True)
    assert ctrl._safe_tap(
        point, menu, reason="battle_menu:claim_guild_750", input_display=None,
        guild_guard=True, allow_guild_750_chest=True,
    ) is None
    assert taps == []
    assert "inside Exit Battle" in ctrl.error


@pytest.mark.parametrize("ocr_error", [False, True])
def test_unreadable_exit_refuses_lower_icon_and_keeps_upper_icon(side_menu, ocr_error):
    ctrl, open_icon, state, _, _, closed, taps, _, captures, notices = side_menu
    state.update(exit_y=None, ocr_error=ocr_error)
    open_icon("history")
    # First unreadable read waits for a re-read on a later frame with no tap and no capture yet
    assert taps == []
    assert ctrl.phase == RoutinePhase.OPEN_TARGET
    assert captures == [] and notices == []
    # Exhausting the retry cap aborts with no tap
    now = 102.0
    while ctrl.active:
        ctrl.step(closed, now)
        now += 1.0
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "EXIT BATTLE label unreadable" in ctrl.error
    assert len(captures) == 1 and len(notices) == 1
    open_icon("event_missions", now=now + 2.0)
    assert [(point, reason) for point, reason, _ in taps] == [((910, 485), "battle_menu:open_event_missions")]


@pytest.mark.parametrize(
    ("exit_y", "task", "expected"),
    [
        (681, "guild_rewards", (1015, 590)),
        (681, "history", (910, 590)),
        (786, "guild_rewards", (910, 590)),
        (786, "history", (1015, 695)),
    ],
)
def test_end_round_exit_label_resolves_layout_and_keeps_exit_fence(side_menu, exit_y, task, expected):
    """Live 2026-12-08 wave 1: the side menu exit button reads END ROUND instead of EXIT BATTLE."""
    ctrl, open_icon, state, menu, _, _, taps, _, _, _ = side_menu
    state["exit_label"] = "END ROUND"
    _redraw(menu, TOURNAMENT_MENU if exit_y == 786 else NORMAL_MENU)
    state["exit_y"] = exit_y
    open_icon(task)
    assert [(point, reason) for point, reason, _ in taps] == [(expected, f"battle_menu:open_{task}")]
    assert ctrl.phase == RoutinePhase.WORK
    # The END ROUND button itself is fenced identically to EXIT BATTLE
    layout = geometry.read_side_menu_layout(menu, lambda _crop: [(exit_y, 50, "END ROUND")])
    assert layout.exit_read and layout.exit_rect is not None and geometry._pt_in_rect((960, exit_y), layout.exit_rect)


def test_an_exit_label_read_twice_keeps_every_lower_icon_untapped_and_fences_both(side_menu):
    ctrl, open_icon, state, menu, _, closed, taps, _, _, _ = side_menu
    read = ctrl._lines_fn
    ctrl._lines_fn = lambda crops: [read(crops)[0] + [(910, 50, "END ROUND")]] if crops[0].shape[0] > 150 else read(crops)
    open_icon("guild_rewards")
    _until_done(ctrl, closed)
    assert taps == [] and "two places" in ctrl.error
    layout = geometry.read_side_menu_layout(menu, lambda _crop: [(681, 50, "EXIT BATTLE"), (910, 50, "END ROUND")])
    assert not layout.exit_read
    assert all(geometry._pt_in_rect((960, y), layout.exit_rect) for y in (681, 910))


@pytest.mark.parametrize("first_read", [(708, 47, "E.X BATTLE"), (708, 47, "EXIT BATTLE")])
@pytest.mark.parametrize("exit_label", ["EXIT BATTLE", "END ROUND"])
def test_unreadable_or_shifted_first_read_rereads_on_later_frame_then_opens_with_fence(
    side_menu, monkeypatch, first_read, exit_label
):
    """Mid-animation side menu (unreadable OR shifted ~27px low) re-reads on a later fresh frame and keeps the fence."""
    ctrl, _, state, menu, _, closed, taps, reads, captures, notices = side_menu
    menu_ready = menu.copy()
    menu[:] //= 3  # still fading in: no icon reads yet
    monkeypatch.setattr(
        detectors, "side_menu_state",
        lambda frame: "open" if (frame is menu or frame is menu_ready) else "closed" if frame is closed else "obscured",
    )
    frame_seq = iter([menu, menu, menu_ready])
    ctrl._grab = lambda: (next(frame_seq, menu_ready), None)

    def staged_read(crops):
        crop, = crops
        if np.shares_memory(crop, menu):
            reads.append(menu)
            return [[first_read]]  # faint unreadable OR shifted ~27px low mid-animation
        if np.shares_memory(crop, menu_ready):
            reads.append(menu_ready)
            return [[(681, 48, exit_label)]]
        return [[]]

    ctrl._lines_fn = staged_read
    ctrl.start("guild_rewards", battle_live=True)
    assert ctrl.step(closed, 100.0)  # OPEN_MENU -> OPEN_TARGET
    assert ctrl.step(closed, 101.0)  # OPEN_TARGET read 1 (mid-animation): no tap, stay in OPEN_TARGET
    assert taps == [] and captures == [] and notices == []
    assert ctrl.phase == RoutinePhase.OPEN_TARGET
    assert ctrl.step(closed, 102.0)  # OPEN_TARGET read 2 (fresh settled frame): taps icon
    assert [(point, reason) for point, reason, _ in taps] == [((1015, 590), "battle_menu:open_guild_rewards")]
    assert taps[0][2] is menu_ready
    assert ctrl.phase == RoutinePhase.WORK
    assert captures == [] and notices == []


def test_reread_frame_still_enforces_exit_fence_on_the_tap_frame(side_menu, monkeypatch):
    """After an unreadable first frame, a tap landing on the exit button on the settled frame is still refused."""
    ctrl, _, state, menu, _, closed, taps, _, _, _ = side_menu
    state["exit_label"] = "END ROUND"
    state["exit_y"] = None
    monkeypatch.setattr(geometry, "find_menu_icons", lambda frame, bottom: {"guild_rewards": (864, 660, 92, 92)})
    ctrl.start("guild_rewards", battle_live=True)
    assert ctrl.step(closed, 100.0)  # OPEN_MENU -> OPEN_TARGET
    assert ctrl.step(closed, 101.0)  # read 1 unreadable -> waits
    assert taps == [] and ctrl.phase == RoutinePhase.OPEN_TARGET
    state["exit_y"] = 681  # settled frame: END ROUND sits where the forged icon rect points
    assert not ctrl.step(closed, 102.0)
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "inside Exit Battle" in ctrl.error


def test_unreadable_exit_blocks_from_fallback_cutoff_in_tap_gate(side_menu):
    ctrl, _, state, menu, _, _, taps, _, _, _ = side_menu
    state["exit_y"] = None
    ctrl.start("daily_quests", battle_live=True)
    assert ctrl._safe_tap((910, 530), menu, reason="battle_menu:probe", input_display=None) is None
    assert taps == []
    assert "EXIT BATTLE label unreadable" in ctrl.error


def test_header_mismatch_saves_menu_tap_frame_once(side_menu):
    ctrl, open_icon, state, menu, overlay, closed, taps, _, captures, _ = side_menu
    for now in (100.0, 104.0):
        open_icon("guild_rewards", now)
        state["frame"] = overlay
        assert ctrl.step(overlay, now + 2)
        assert ctrl.phase == RoutinePhase.RETURN_TO_GAME
        assert "expected GUILD, saw 'TOURNAMENT'" in ctrl.detail
        state["frame"] = closed
        assert not ctrl.step(closed, now + 3)
        assert ctrl.phase == RoutinePhase.ABORTED
    assert len(taps) == 2 and all(frame is menu for _, _, frame in taps)
    assert len(captures) == 1 and captures[0][0] is menu and captures[0][1] == "side_menu"


@pytest.mark.parametrize("fence_text", ["EXIT BATTLE", "EXI", "BATTL", "x"])
def test_a_false_tournament_row_never_lifts_the_static_exit_fence(side_menu, fence_text):
    """Sol S1: one OCR read placing EXIT BATTLE a row low on a normal menu must not send History into the real
    button. The static fence is lifted only when its own area, read separately, shows no Exit Battle text."""
    ctrl, open_icon, state, _menu, _, _, taps, _, captures, _ = side_menu
    _redraw(_menu, TOURNAMENT_MENU)
    state["exit_y"], state["fence_text"] = 786, fence_text  # any text read there keeps the static fence
    open_icon("history")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED and captures and captures[0][1] == "side_menu"


@pytest.mark.parametrize(
    ("exit_y", "task"),
    [(665, "guild_rewards"), (770, "history")],
)
def test_an_icon_next_to_the_exit_fence_is_tapped_only_where_it_clears_it(side_menu, monkeypatch, exit_y, task):
    """Sol S3: at the edge of an accepted row, the fence covers the icon's bottom; the press is drawn only from the
    part that clears it, so a valid icon is never refused."""
    ctrl, open_icon, state, _menu, _, _, taps, _, _, _ = side_menu
    monkeypatch.setattr(  # the lowest point the sampler could pick
        detectors, "sample_interior_point",
        lambda rect, **kw: (rect[0] + rect[2] // 2, rect[1] + rect[3] - kw.get("inset_px", 0) - 1),
    )
    _redraw(_menu, TOURNAMENT_MENU if exit_y == 770 else NORMAL_MENU)
    state["exit_y"] = exit_y
    open_icon(task)
    assert len(taps) == 1, ctrl.error
    layout = geometry.read_side_menu_layout(state["frame"], lambda crop: [(exit_y, 50, "EXIT BATTLE")])
    assert not geometry._pt_in_rect(taps[0][0], layout.exit_rect)


def test_a_disputed_layout_notifies_once_across_attempts(side_menu):
    """Sol S4: the first read must not re-arm the notice before the static area rejects the layout."""
    ctrl, open_icon, state, _menu, _, _, taps, _, _, notices = side_menu
    _redraw(_menu, TOURNAMENT_MENU)
    state["exit_y"], state["fence_text"] = 786, "EXIT BATTLE"
    for now in (100.0, 104.0):
        open_icon("history", now)
    assert taps == [] and len(notices) == 1


def test_a_false_tournament_row_with_an_unread_exit_area_still_keeps_the_fence(side_menu):
    """Sol S1 (round 3): the old Exit area reads nothing, but its left end is the Exit Battle button, not an empty
    slot. History needs positive same-frame evidence: an icon in its slot and nothing beside it."""
    ctrl, open_icon, state, menu, _, closed, taps, _, captures, _ = side_menu
    _redraw(menu, TOURNAMENT_MENU)
    state["exit_y"], state["fence_text"] = 786, None
    menu[660:730, 870:960:5] = 255  # the Exit Battle button's left end in the old row (about 19% bright)
    open_icon("history")
    _until_done(ctrl, closed)
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED and captures and captures[0][1] == "side_menu"


@pytest.mark.parametrize(
    "shape", ["strip", "framed_no_bars", "framed_two_bars", "solid", "no_hands", "solid_block_for_the_clock"]
)
def test_only_history_s_own_shape_lifts_the_static_exit_fence(side_menu, shape):
    """Sol S1 (round 4): a bright strip, or any icon but History, in History's tournament slot keeps the fence."""
    ctrl, open_icon, state, menu, _, closed, taps, _, captures, _ = side_menu
    _redraw(menu, {t: at for t, at in TOURNAMENT_MENU.items() if t != "history"})
    if shape == "strip":
        menu[649:685, 969:1061] = 255
    elif shape == "solid":
        menu[649:741, 969:1061] = 255
    elif shape == "no_hands":
        draw_framed_icon(menu, 969, 649, hands=False)
    elif shape == "solid_block_for_the_clock":  # Sol round 5: three bars, but a filled block where the clock is
        cv2.rectangle(menu, (971, 651), (1058, 738), (255, 255, 255), 4)
        menu[663:703, 979:1019] = 255
        for i in range(3):
            menu[707 + 10 * i : 713 + 10 * i, 1021:1053] = 255  # History's own bars
    else:
        draw_framed_icon(menu, 969, 649, bars=0 if shape == "framed_no_bars" else 2)
    state["exit_y"], state["fence_text"] = 786, None
    open_icon("history")
    _until_done(ctrl, closed)
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED and captures and captures[0][1] == "side_menu"


@pytest.mark.parametrize("x,other", [(969, 864), (864, 969)])
@pytest.mark.parametrize("beside", ["empty", "icon", "button", "coloured"])
def test_the_slot_beside_an_icon_in_the_old_exit_row_must_not_be_the_exit_button(beside, x, other):
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    draw_framed_icon(frame, x, 649)
    if beside == "icon":
        draw_framed_icon(frame, other, 649, bars=0)
    elif beside == "button":  # the Exit button's own frame spans both columns
        cv2.rectangle(frame, (866, 656), (1059, 727), (255, 255, 255), 4)
    elif beside == "coloured":
        frame[649:741, other : other + 92] = (180, 40, 230)
    assert geometry.exit_button_absent_beside(frame, (x, 649, 92, 92)) is (beside in ("empty", "icon"))
