"""Offline coverage for the frame-derived Side Menu icon layout and Exit Battle fence."""
from __future__ import annotations

import numpy as np
import pytest

from towerpilot import detectors, loadouts, reference_frames
from towerpilot.enums import RoutinePhase
from towerpilot.routines import geometry
from towerpilot.routines.engine import BattleMenuRoutine
from towerpilot.routines.history import BattleHistoryStore


@pytest.fixture
def side_menu(tmp_path, monkeypatch):
    menu = np.zeros((2560, 1080, 3), dtype=np.uint8)
    menu[649:741, 969:1061] = 255  # an icon in the tournament History slot (its left neighbour stays empty)
    menu[675:715, 995:1035] = 0
    overlay = np.ones_like(menu)
    closed = np.full_like(menu, 2)
    state = {"frame": menu, "exit_y": 681, "ocr_error": False, "fence_text": None}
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
            return [[(y, 50, "EXIT BATTLE")]] if y is not None else [[]]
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
    state["exit_y"] = exit_y
    open_icon(task)
    assert [(point, reason) for point, reason, _ in taps] == [(expected, f"battle_menu:open_{task}")]
    assert taps[0][2] is menu
    assert len(reads) == 1 and reads[0] is menu
    assert ctrl.phase == RoutinePhase.WORK


def test_unknown_exit_row_aborts_and_captures_and_notifies_once(side_menu):
    ctrl, open_icon, state, menu, _, _, taps, _, captures, notices = side_menu
    state["exit_y"] = 910
    open_icon("guild_rewards")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "unrecognized" in ctrl.error and "EXIT BATTLE" in ctrl.error
    open_icon("history", now=102.0)
    assert taps == []
    assert len(captures) == 1 and captures[0][0] is menu and captures[0][1] == "side_menu"
    assert len(notices) == 1 and "EXIT BATTLE" in notices[0]


def test_exit_fence_rejects_an_icon_table_point_on_the_button(side_menu, monkeypatch):
    ctrl, open_icon, state, _, _, _, taps, _, _, _ = side_menu
    state["exit_y"] = 786
    monkeypatch.setitem(geometry._TASK_ICON_RECTS, "cards", (864, 755, 92, 92))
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
    ctrl, open_icon, state, _, _, _, taps, _, _, _ = side_menu
    state.update(exit_y=None, ocr_error=ocr_error)
    open_icon("history")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED
    assert "EXIT BATTLE label unreadable" in ctrl.error
    open_icon("event_missions", now=102.0)
    assert [(point, reason) for point, reason, _ in taps] == [((910, 485), "battle_menu:open_event_missions")]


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
    state["exit_y"], state["fence_text"] = 786, fence_text  # any text read there keeps the static fence
    open_icon("history")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED and captures and captures[0][1] == "side_menu"


@pytest.mark.parametrize(
    ("exit_y", "task"),
    [(geometry._EXIT_NORMAL_Y - geometry._EXIT_ROW_TOLERANCE_PX, "guild_rewards"),
     (geometry._EXIT_TOURNAMENT_Y - geometry._EXIT_ROW_TOLERANCE_PX, "history")],
)
def test_an_icon_next_to_the_exit_fence_is_tapped_only_where_it_clears_it(side_menu, monkeypatch, exit_y, task):
    """Sol S3: at the edge of an accepted row, the fence covers the icon's bottom; the press is drawn only from the
    part that clears it, so a valid icon is never refused."""
    ctrl, open_icon, state, _menu, _, _, taps, _, _, _ = side_menu
    monkeypatch.setattr(  # the lowest point the sampler could pick
        detectors, "sample_interior_point",
        lambda rect, **kw: (rect[0] + rect[2] // 2, rect[1] + rect[3] - kw.get("inset_px", 0) - 1),
    )
    state["exit_y"] = exit_y
    open_icon(task)
    assert len(taps) == 1, ctrl.error
    layout = geometry.read_side_menu_layout(state["frame"], lambda crop: [(exit_y, 50, "EXIT BATTLE")])
    assert not geometry._pt_in_rect(taps[0][0], layout.exit_rect)


def test_a_disputed_layout_notifies_once_across_attempts(side_menu):
    """Sol S4: the first read must not re-arm the notice before the static area rejects the layout."""
    ctrl, open_icon, state, _menu, _, _, taps, _, _, notices = side_menu
    state["exit_y"], state["fence_text"] = 786, "EXIT BATTLE"
    for now in (100.0, 104.0):
        open_icon("history", now)
    assert taps == [] and len(notices) == 1


def test_a_false_tournament_row_with_an_unread_exit_area_still_keeps_the_fence(side_menu):
    """Sol S1 (round 3): the old Exit area reads nothing, but its left end is the Exit Battle button, not an empty
    slot. History needs positive same-frame evidence: an icon in its slot and nothing beside it."""
    ctrl, open_icon, state, menu, _, _, taps, _, captures, _ = side_menu
    state["exit_y"], state["fence_text"] = 786, None
    menu[660:730, 870:960:5] = 255  # the Exit Battle button's left end in the old row (about 19% bright)
    open_icon("history")
    assert taps == []
    assert ctrl.phase == RoutinePhase.ABORTED and captures and captures[0][1] == "side_menu"


def test_the_history_slot_check_matches_the_real_frame_measurements():
    """Measured on a real tournament frame: empty slot 0.000 bright, Exit button part 0.189, History icon 0.394."""
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    frame[649 : 649 + round(92 * 0.394), 969:1061] = 255  # History: 39% of its slot bright
    assert geometry.tournament_history_slot_seen(frame)
    exit_end = frame.copy()
    exit_end[649 : 649 + round(92 * 0.189), 864:956] = 255  # the Exit button's left end: 19% bright
    assert not geometry.tournament_history_slot_seen(exit_end)
    no_icon = np.zeros_like(frame)
    assert not geometry.tournament_history_slot_seen(no_icon)
