"""Offline tests for Battle Menu routines, Battle History parser & ledger reconciliation, Daily Quests, and Guild Rewards."""
from __future__ import annotations

import copy
import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import cv2
import numpy as np
import pytest

from towerpilot.routines import daily, event

from app import create_app
from tests.support.fakes import _CARD_BGR, _draw_event_claim_button, draw_menu
from towerpilot import battle_menu, detectors, loadouts, run_rules, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.enums import RoutinePhase
from towerpilot.input import TapRefused
from towerpilot.routines import modules as routine_modules


def _battle_frame(*, menu_open: bool = False) -> np.ndarray:
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    if menu_open:
        cv2.rectangle(frame, (860, 15), (1065, 730), (220, 220, 220), 2)
        draw_menu(frame)
    return frame


class DummyFrames:
    def __init__(self, frame: np.ndarray) -> None:
        self.frame = frame
        self.last_frame = frame
        self.active_backend = "mumu"
        self.last_error = None
        self.last_frame_size = (frame.shape[1], frame.shape[0])
        self.input_display = None

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), "mumu"

    def grab_adb(self):
        return self.frame.copy()

    def read_frame(self, *, prefer_preview: bool = True):
        return self.frame.copy(), "mumu"

    def close(self) -> None:
        pass


# --- 1. Battle History OCR parser & Ledger timing reconciliation ---------


def test_parse_battle_history_page_real_ocr_fixture():
    lines = [
        (114, 33, "BATTLE HISTORY"),
        (323, 784, "11/27/2026"),
        (327, 184, "Tier 10 Wave 8186"),
        (400, 185, "Coins: 18.94T Coins/Hour: 1.74T"),
        (401, 789, "Cells: 210.45K"),
        (518, 791, "11/25/2026"),
        (522, 184, "Tier 8+ Wave 1661"),
        (595, 185, "Coins: 1.51M Coins/Hour: 4.61M Cells: 6.25K"),
        (713, 791, "11/24/2026"),
        (717, 184, "Tier IO Wave 141"),
        (790, 185, "Coins: 6.65B Coins/Hour: 29.17B"),
        (791, 855, "Cells: O"),
        (908, 794, "11/23/2026"),
        (911, 184, "TieriO Wave 2"),
        (985, 185, "Coins: 542.70K Coins/Hour: 151.25M Cells: O"),
        (2438, 235, "Tap To Return To Game"),
    ]
    rows = battle_menu.parse_battle_history_page(lines, frame_height=2560)
    assert len(rows) == 4

    r0 = rows[0]
    assert r0["tier"] == 10
    assert r0["tournament"] is False
    assert r0["wave"] == 8186
    assert r0["date"] == "11/27/2026"
    assert r0["total_coins_raw"] == "18.94T"
    assert r0["coins_per_hour_fmt"] == "1.74T"
    assert r0["cells_raw"] == "210.45K"
    assert r0["duration_exact"] is True
    # 18.94 / 1.74 * 3600 = 39186.2s (~10h 53m)
    assert r0["duration_sec"] == pytest.approx(39186.2, rel=1e-2)

    r1 = rows[1]
    assert r1["tier"] == 8
    assert r1["tournament"] is True
    assert r1["wave"] == 1661
    assert r1["profile"] == "Tournament"

    r2 = rows[2]
    assert r2["tier"] == 10
    assert r2["wave"] == 141
    assert r2["cells_raw"] == "0"


def test_reconcile_inexact_ledger_run_from_battle_history():
    live_runs = [
        {
            "event": "run_ended",
            "ts": datetime(2026, 11, 27, 4, 42).timestamp(),  # the day its Battle History row carries
            "tier": 10,
            "wave": 8186,
            "total_coins_raw": "18.94T",
            "total_coins": 18.94e12,
            "coins_verified": True,
            "duration_sec": 15622.4,  # clipped by mid-run tray restart!
            "duration_exact": False,
            "coins_per_hour": None,
            "coins_per_hour_fmt": None,
            "killed_by": "Fast",
            "profile": "Farming",
        }
    ]
    hist_runs = [
        {
            "source": "battle_history",
            "date": "11/27/2026",
            "tier": 10,
            "tournament": False,
            "wave": 8186,
            "total_coins_raw": "18.94T",
            "total_coins": 18.94e12,
            "coins_verified": True,
            "coins_per_hour": 1.74e12,
            "coins_per_hour_fmt": "1.74T",
            "cells_raw": "210.45K",
            "cells": 210450.0,
            "duration_sec": 39186.2,
            "duration_exact": True,
            "profile": "",
        },
        {
            "source": "battle_history",
            "date": "11/25/2026",
            "tier": 8,
            "tournament": True,
            "wave": 1661,
            "total_coins_raw": "1.51M",
            "total_coins": 1.51e6,
            "coins_verified": True,
            "coins_per_hour": 4.61e6,
            "coins_per_hour_fmt": "4.61M",
            "cells_raw": "6.25K",
            "cells": 6250.0,
            "duration_sec": 1179.2,
            "duration_exact": True,
            "profile": "Tournament",
        },
    ]

    # Before reconciliation, inexact duration must NOT pollute avg_duration_sec
    pre_summary = run_rules.summarize_by_tier(live_runs)
    assert pre_summary[0]["avg_duration_sec"] is None
    assert pre_summary[0]["coins_per_hour"] is None

    # After reconciliation, T10 W8186 is repaired in-place & T8+ tournament is kept separate
    merged = run_rules.merge_battle_history_runs(live_runs, hist_runs)
    assert len(merged) == 2
    assert merged[0]["duration_exact"] is True
    assert merged[0]["duration_sec"] == pytest.approx(39186.2)
    assert merged[0]["coins_per_hour_fmt"] == "1.74T"
    assert merged[0]["cells_raw"] == "210.45K"
    assert merged[0]["killed_by"] == "Fast"
    assert merged[0]["reconciled_from_history"] is True

    post_summary = run_rules.summarize_by_tier(merged)
    assert len(post_summary) == 2
    t10 = next(r for r in post_summary if r["tier"] == 10)
    assert t10["coins_per_hour_fmt"] == "1.74T"
    assert t10["avg_duration_sec"] == pytest.approx(39186.2)
    t8 = next(r for r in post_summary if r["tier"] == 8)
    assert t8["tournament"] is True


# --- 2. Daily Missions & Guild Rewards claimable detection ---------------


def test_detect_daily_missions_claimables_excludes_reroll_and_checked_chests():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    # Draw green checkmark inside chest 15 (claimed) at x~140, y~350; chest 20 glows magenta (reached, unclaimed)
    cv2.rectangle(frame, (110, 310), (190, 390), (40, 230, 50), -1)  # bright green BGR
    cv2.rectangle(frame, (287, 307), (377, 397), (230, 60, 230), -1)
    # Draw white padlock inside chest 25 at x~510 (locked: no glow)
    cv2.rectangle(frame, (485, 325), (535, 375), (250, 250, 250), -1)

    lines = [
        (180, 750, "completed 20/35"),
        (430, 128, "15"),
        (430, 310, "20"),
        (430, 492, "25"),
        (780, 420, "CLAIM"),       # safe mission claim
        (780, 960, "CLAIM 5 GEM"), # unsafe right-edge / gem text -> ignored
        (1080, 420, "BUY $4.99"),  # unsafe spend -> ignored
    ]
    res = battle_menu.detect_daily_missions_claimables(frame, lines)
    assert res["completed"] == 20
    assert len(res["mission_claims"]) == 1
    assert [ms for ms, _ in res["chest_claims"]] == [20]


def test_detect_guild_claimables_excludes_checked_and_leave_button():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    # Mark chest 100 (cx=181, cy=706) and chest 750 (cx=1015, cy=706) as claimed; leave 250 unclaimed
    cv2.rectangle(frame, (150, 680), (210, 730), (40, 230, 50), -1)
    cv2.rectangle(frame, (985, 680), (1045, 730), (40, 230, 50), -1)

    lines = [
        (755, 113, "100"),
        (755, 306, "250"),
        (755, 625, "500"),
        (755, 947, "750"),
        (834, 727, "Total Contribution: 845"),
    ]
    res = battle_menu.detect_guild_claimables(frame, lines)
    assert res["total_contribution"] == 845
    assert [thr for thr, _ in res["chest_claims"]] == [250, 500]


# --- 3. Full BattleMenuRoutine offline state machine ---------------------


def test_battle_menu_routine_history_sync_end_to_end(tmp_path: Path, monkeypatch):
    taps: list[str] = []
    swipes: list[str] = []
    stage = {"name": "battle_closed"}

    closed_f = _battle_frame(menu_open=False)
    open_f = _battle_frame(menu_open=True)
    hist_f = np.zeros((2560, 1080, 3), dtype=np.uint8)

    def current_f() -> np.ndarray:
        return {"battle_closed": closed_f, "battle_open": open_f, "history": hist_f}[stage["name"]]

    def fake_tap(pt, frame, *, reason="", input_display=None):
        taps.append(reason)
        if reason == "battle_menu:open":
            stage["name"] = "battle_open"
        elif reason == "battle_menu:open_history":
            stage["name"] = "history"
        elif reason == "battle_menu:return_history":
            stage["name"] = "battle_open"
        elif reason == "battle_menu:close":
            stage["name"] = "battle_closed"
        return {"x": pt[0], "y": pt[1]}

    def fake_swipe(start, end, frame, *, duration_ms=550, reason="", input_display=None):
        swipes.append(reason)
        return {"start": start, "end": end}

    monkeypatch.setattr(
        detectors,
        "side_menu_state",
        lambda f: "closed" if stage["name"] == "battle_closed" else ("open" if stage["name"] == "battle_open" else "obscured"),
    )

    page_lines = [
        (114, 33, "BATTLE HISTORY"),
        (323, 784, "11/27/2026"),
        (327, 184, "Tier 10 Wave 8186"),
        (400, 185, "Coins: 18.94T Coins/Hour: 1.74T"),
        (401, 789, "Cells: 210.45K"),
        (2438, 235, "Tap To Return To Game"),
    ]
    hstore = battle_menu.BattleHistoryStore(tmp_path / "battle_history.json")
    astore = loadouts.AccountStore(tmp_path / "account.json")

    def fake_lines(imgs):
        crop = imgs[0]
        if np.shares_memory(crop, open_f):
            return [[(681, 50, "EXIT BATTLE")]]
        if crop.shape[0] <= 150:
            return [[(10, 10, "BATTLE HISTORY")]] if crop.shape[1] > 760 else [[(10, 10, "Tap To Return To Game")]]
        return [page_lines]

    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (current_f(), None),
        check_foreground=lambda d: (True, "ok"),
        tap=fake_tap,
        swipe=fake_swipe,
        log=lambda *a, **kw: None,
        history_store=hstore,
        account_store=astore,
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )

    routine.start("history", battle_live=True, trigger="manual")
    now = 100.0
    for _ in range(15):
        if not routine.active:
            break
        routine.step(current_f(), now)
        now += 2.0

    assert routine.active is False
    assert routine.phase == "done"
    assert taps == [
        "battle_menu:open",
        "battle_menu:open_history",
        "battle_menu:return_history",
        "battle_menu:close",
    ]
    # No scrollbar on these frames: two swipes toward the top until the list holds still, then two more until the page
    # stops moving at the end of the list, then a bounded reset without a readable scrollbar.
    assert len(swipes) == 6
    assert swipes[-2:] == ["battle_menu:restore_history_1", "battle_menu:restore_history_2"]
    snap = hstore.snapshot()
    assert len(snap["runs"]) == 1
    assert snap["runs"][0]["wave"] == 8186
    assert snap["runs"][0]["coins_per_hour_fmt"] == "1.74T"


def _history_rows(rows: list[tuple[str, int, str]]) -> list[tuple[int, int, str]]:
    """OCR lines for a BATTLE HISTORY page listing (date, wave, coins) rows top to bottom."""
    lines = [(114, 33, "BATTLE HISTORY")]
    for i, (date, wave, coins) in enumerate(rows):
        y = 330 + 195 * i
        lines += [(y - 4, 784, date), (y, 184, f"Tier 10 Wave {wave}"), (y + 73, 185, f"Coins: {coins} Coins/Hour: 1.00T")]
    return lines + [(2438, 235, "Tap To Return To Game")]


_LIST_CANVAS = np.random.default_rng(7).integers(0, 256, (2160 + 4000, 1080, 3), dtype=np.uint8)


def _list_view(offset: int) -> np.ndarray:
    """A Battle History frame whose list area shows a textured list scrolled `offset` px down it."""
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    frame[230:2390] = _LIST_CANVAS[offset : offset + 2160]
    return frame


@dataclass
class _ByScale:
    """One read of a page whose OCR passes saw different text by scale (a re-sync reads a frame at more than one)."""

    base: list  # the 1.0 pass, and any scale not listed
    others: dict

    def at(self, scale: float) -> list:
        return self.others.get(scale, self.base)


def _with_scrollbar(frame: np.ndarray, thumb: tuple[float, float] | None) -> np.ndarray:
    """The frame with the list's scrollbar drawn as live (light track, dark thumb over `thumb`, track fractions)."""
    out = frame.copy()
    out[282:2380, 1068:1080] = 214
    if thumb is not None:
        t0, t1 = 282 + int(round(thumb[0] * 2098)), 282 + int(round(thumb[1] * 2098))
        out[t0:t1, 1068:1080] = 94
    return out


def _thumb_for(page: int, pages: int) -> tuple[float, float]:
    """Where the scrollbar thumb sits when `page` of `pages` is on screen: at the top for the first, the bottom for
    the last (a one-page list shows the top only)."""
    span = 0.4
    lo = 0.0 if pages < 2 else (1 - span) * page / (pages - 1)
    return lo, lo + span


def _history_routine(
    tmp_path: Path, monkeypatch, pages: list[list[tuple[int, int, str]]], *, refuse_swipes: bool = False, frames=None,
    start_page: int = 0, scrollbar: bool = True, exit_pages=None,
):
    """A routine over the side menu + a Battle History list of `pages` (top first) that opens on `start_page`; a swipe
    up shows the next page, a swipe down the one before. Each page has its own frame (`frames`, else list views at
    offsets no OCR move in these tests matches) with the scrollbar thumb where that page puts it: the pixels change on
    a swipe, not between reads of one page."""
    stage = {"name": "battle_closed", "page": start_page}
    taps: list[str] = []
    swipes: list[int] = []
    closed_f, open_f = _battle_frame(menu_open=False), _battle_frame(menu_open=True)
    hist_frames = [
        _with_scrollbar(f, _thumb_for(i, len(pages)) if scrollbar else None)
        for i, f in enumerate(frames or [_list_view((997 * i) % 3900) for i in range(len(pages))])
    ]

    def current_f():
        if stage["name"] == "history":
            return hist_frames[stage["page"]]
        return {"battle_closed": closed_f, "battle_open": open_f}[stage["name"]]

    def fake_tap(pt, frame, *, reason="", input_display=None):
        taps.append(reason)
        if reason == "battle_menu:return_history" and exit_pages is not None:
            exit_pages.append(stage["page"])
        stage["name"] = {
            "battle_menu:open": "battle_open", "battle_menu:open_history": "history",
            "battle_menu:return_history": "battle_open", "battle_menu:close": "battle_closed",
        }.get(reason, stage["name"])
        return {"x": pt[0], "y": pt[1]}

    def fake_swipe(start, end, frame, *, duration_ms=550, reason="", input_display=None):
        if refuse_swipes:
            return None
        step = -1 if end[1] > start[1] else 1  # a finger moving down scrolls toward the top
        stage["page"] = min(max(stage["page"] + step, 0), len(pages) - 1)
        swipes.append(step)
        return {"start": start, "end": end}

    monkeypatch.setattr(
        detectors, "side_menu_state",
        lambda f: "closed" if stage["name"] == "battle_closed" else ("open" if stage["name"] == "battle_open" else "obscured"),
    )

    def fake_lines(imgs):
        crop = imgs[0]
        if np.shares_memory(crop, open_f):
            return [[(681, 50, "EXIT BATTLE")]]
        if crop.shape[0] <= 150:
            return [[(10, 10, "BATTLE HISTORY")]] if crop.shape[1] > 760 else [[(10, 10, "Tap To Return To Game")]]
        return [list_read(1.0)]

    def list_read(scale: float) -> list:
        """The page's lines at an OCR scale. A read starts with its 1.0 pass, which takes the page's next queued read
        (successive reads of one page; the last repeats); other scales re-read that same read."""
        if scale == 1.0:
            page = pages[stage["page"]]
            stage["read"] = page[0] if isinstance(page, tuple) else page
            if isinstance(page, tuple) and len(page) > 1:
                pages[stage["page"]] = page[1:]
        read = stage["read"]
        lines = read.at(scale) if isinstance(read, _ByScale) else read
        if isinstance(lines, BaseException):
            raise lines
        return lines

    hstore = battle_menu.BattleHistoryStore(tmp_path / "battle_history.json")
    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (current_f(), None), check_foreground=lambda d: (True, "ok"),
        tap=fake_tap, swipe=fake_swipe, log=lambda *a, **kw: None, history_store=hstore,
        account_store=loadouts.AccountStore(tmp_path / "account.json"), step_delay_sec=0.0, lines_fn=fake_lines,
    )

    real_read_lines = routine._read_lines

    def read_lines(img, *, scale=1.0):
        if img.shape[0] <= 150 or np.shares_memory(img, open_f):
            return real_read_lines(img, scale=scale)
        return list_read(scale)

    routine._read_lines = read_lines

    def run(**start_kw):
        routine.start("history", battle_live=True, trigger="manual", **start_kw)
        now = 100.0
        for _ in range(40):
            if not routine.active:
                break
            routine.step(current_f(), now)
            now += 2.0
        return routine

    return run, hstore, taps


# The game lists oldest first; each swipe moves about six rows, so pages overlap
_PAGE_1 = _history_rows([("11/23/2026", 2, "1.00B"), ("11/23/2026", 8092, "17.45T"), ("11/24/2026", 141, "6.65B")])
_PAGE_2 = _history_rows([("11/24/2026", 141, "6.65B"), ("11/30/2026", 8100, "18.00T"), ("12/01/2026", 33, "2.00B")])


def test_history_reads_past_the_first_pages_to_the_newest_runs(tmp_path: Path, monkeypatch):
    # Five overlapping pages, oldest first: the newest run sits on the last page (the old reader stopped after three)
    rows = [(f"11/{20 + i}/2026", 100 + i, "1.00B") for i in range(11)]
    pages = [_history_rows(rows[2 * p : 2 * p + 3]) for p in range(5)]
    exit_pages = []
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, pages, exit_pages=exit_pages)
    routine = run()
    assert routine.phase == "done"
    assert exit_pages == [0]
    waves = [r["wave"] for r in hstore.snapshot()["runs"]]
    assert waves == [110, 109, 108, 107, 106, 105, 104, 103, 102, 101, 100]  # every row, newest first
    assert routine.last_result["read"] == "whole list"


def test_history_resync_replaces_the_store_with_the_game_list_and_keeps_a_backup(tmp_path: Path, monkeypatch):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2])
    stale = {"date": "11/30/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    aged_out = {"date": "11/19/2026", "tier": 10, "tournament": False, "wave": 8049, "total_coins": 1.0}
    hstore.merge_runs([stale, aged_out])
    routine = run(resync=True)
    runs = hstore.snapshot()["runs"]
    # The stale 11/30 row the game does not list is gone; the 11/19 run, older than anything the game still lists
    # (it keeps only its latest runs), stays
    assert [r["wave"] for r in runs] == [33, 8100, 141, 8092, 2, 8049]
    assert "re-synced from the game" in routine.last_result["summary"]
    backup = json.loads((tmp_path / "battle_history.json.bak").read_text(encoding="utf-8"))
    assert [r["wave"] for r in backup["runs"]] == [1, 8049]


def test_history_resync_with_a_gap_in_the_list_merges_instead(tmp_path: Path, monkeypatch):
    far = _history_rows([("11/30/2026", 8100, "18.00T"), ("12/01/2026", 33, "2.00B")])
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, far])  # no row in common: rows skipped
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]  # nothing dropped
    assert "re-sync skipped: gap in the list" in routine.last_result["summary"]
    assert not (tmp_path / "battle_history.json.bak").exists()


def test_history_resync_with_refused_swipes_merges_instead(tmp_path: Path, monkeypatch):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2], refuse_swipes=True)
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: a scroll was refused" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]
    assert not (tmp_path / "battle_history.json.bak").exists()


def _without_coins(lines, wave):
    """The page with one card's metrics line missing (OCR did not read it)."""
    y = next(ly for ly, _x, t in lines if t == f"Tier 10 Wave {wave}")
    return [ln for ln in lines if not (ln[0] == y + 73 and ln[2].startswith("Coins"))]


def test_a_row_that_never_reads_blocks_the_resync(tmp_path: Path, monkeypatch):
    bad_1 = _without_coins(_PAGE_1, 8092)  # an interior card on the first page
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [bad_1, _PAGE_2])
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_row_that_reads_on_a_reread_allows_the_resync(tmp_path: Path, monkeypatch):
    flaky_1 = (_without_coins(_PAGE_1, 8092), _PAGE_1)  # unreadable once, then whole
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [flaky_1, _PAGE_2])
    routine = run(resync=True)
    assert "re-synced from the game" in routine.last_result["summary"]
    assert 8092 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_clipped_bottom_card_is_not_counted_unreadable():
    from towerpilot.routines import history as history_mod

    rows = [(f"11/{20 + i}/2026", 100 + i, "1.00B") for i in range(11)]  # the 11th card sits at the list's bottom edge
    page = _history_rows(rows)
    def unreadable(lines):
        interior, bottom = history_mod.history_page_unreadable(lines)
        return interior, len(bottom)

    assert unreadable(page) == (0, 0)
    assert unreadable(_without_coins(page, 110)) == (0, 1)  # the bottom card, counted apart (clipped, or the list's last)
    assert unreadable(_without_coins(page, 103)) == (1, 0)  # an interior card
    date_only = _history_rows(rows[:3]) + [(330 + 195 * 3 - 4, 784, "11/30/2026")]  # a date with no Tier line beside it
    assert unreadable(date_only) == (1, 0)
    y103 = 330 + 195 * 3
    metrics_only = [ln for ln in page if ln[0] not in (y103 - 4, y103)]  # its date and Tier did not read; Coins did
    assert unreadable(metrics_only) == (1, 0)
    clipped_top = [(250, 185, "Coins: 1.00B Coins/Hour: 1.00T")] + _history_rows(rows[1:4])[1:]  # the card above, cut off
    assert unreadable(clipped_top) == (0, 0)


def test_a_failed_resync_write_aborts_the_routine_and_leaves_the_store(tmp_path: Path, monkeypatch):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2])
    path = tmp_path / "battle_history.json"
    original = b"\xef\xbb\xbf" + json.dumps({"version": 1, "runs": [{"date": "11/19/2026", "wave": 1, "total_coins": 1.0}]}).encode()
    path.write_bytes(original)
    monkeypatch.setattr("shutil.copy2", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    routine = run(resync=True)
    assert routine.phase == "aborted"
    result = routine.last_results["history"]
    assert result["ok"] is False and "re-sync aborted: backup failed" in result["summary"]
    assert path.read_bytes() == original

    monkeypatch.undo()
    run2, hstore2, _ = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2])
    from towerpilot import storage
    monkeypatch.setattr(storage, "atomic_write_json", lambda *a, **k: (_ for _ in ()).throw(OSError("read-only")))
    routine2 = run2(resync=True)
    assert routine2.phase == "aborted"
    assert "re-sync aborted: store write failed" in routine2.last_results["history"]["summary"]
    assert path.read_bytes() == original


def test_a_store_with_a_bom_reads_and_an_unreadable_store_is_never_written_over(tmp_path: Path, monkeypatch):
    path = tmp_path / "battle_history.json"
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps({"version": 1, "runs": [{"date": "11/19/2026", "wave": 1, "total_coins": 1.0}]}).encode())
    store = battle_menu.BattleHistoryStore(path)
    store.merge_runs([{"date": "12/01/2026", "tier": 10, "wave": 5, "total_coins": 2.0}])
    assert [r["wave"] for r in store.snapshot()["runs"]] == [5, 1]  # the BOM store's row survives the merge

    far = _history_rows([("11/30/2026", 8100, "18.00T"), ("12/01/2026", 33, "2.00B")])
    for broken in (
        b'{"version": 1, "runs": [{"date": "11/19/2026", "wave": 1',  # cut off mid-write
        b'{"version": 1, "runs": {"0": {"date": "11/19/2026", "wave": 1}}}',  # runs not a list
    ):
        path.write_bytes(broken)
        run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, far])  # a gap: the re-sync falls back
        routine = run(resync=True)
        assert routine.phase == "aborted"
        assert "sync aborted: store unreadable" in routine.last_results["history"]["summary"]
        assert path.read_bytes() == broken
        assert not (tmp_path / "battle_history.json.bak").exists()
        assert hstore.snapshot()["runs"] == []  # readers still get an empty store


def test_the_in_memory_history_store_takes_both_sync_writes():
    from towerpilot.runtime.memory_stores import _MemoryBattleHistoryStore

    store = _MemoryBattleHistoryStore()
    store.merge_runs([{"date": "12/02/2026", "tier": 10, "wave": 4, "total_coins": 1.0}])
    store.replace_runs([{"date": "12/01/2026", "tier": 10, "wave": 5, "total_coins": 2.0}])
    assert [r["wave"] for r in store.snapshot()["runs"]] == [5]  # 12/02 is newer than the listed day: not listed, gone


def test_a_resync_keeps_runs_the_game_has_aged_out(tmp_path: Path):
    # The game lists only its latest runs (live 2026-12-01: nothing before 11/23, though 11/19-11/22 runs were read
    # before). A re-sync replaces the days the game lists in full and keeps older ones; the oldest listed day, which
    # the game may list in part, is merged.
    store = battle_menu.BattleHistoryStore(tmp_path / "battle_history.json")
    row = lambda date, wave: {"date": date, "tier": 10, "tournament": False, "wave": wave, "total_coins_raw": "1.00B", "total_coins": 1e9}
    store.merge_runs([row("11/22/2026", 1), row("11/23/2026", 2), row("11/24/2026", 3)])
    stats = store.replace_runs([row("11/24/2026", 4), row("11/23/2026", 5)])
    assert [(r["date"], r["wave"]) for r in store.snapshot()["runs"]] == [
        ("11/24/2026", 4), ("11/23/2026", 5), ("11/23/2026", 2), ("11/22/2026", 1),
    ]
    assert stats["removed"] == 1  # 11/24 wave 3: a listed day, not in the list


def test_an_empty_read_after_an_unchanged_page_is_not_the_list_end(tmp_path: Path, monkeypatch):
    empty = [(114, 33, "BATTLE HISTORY"), (2438, 235, "Tap To Return To Game")]  # OCR read no row
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2, _PAGE_2, empty])
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert routine.last_result["read"] != "whole list"
    assert "re-sync skipped" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_the_lists_last_card_unreadable_blocks_the_resync(tmp_path: Path, monkeypatch):
    rows = [(f"11/{20 + i}/2026", 100 + i, "1.00B") for i in range(11)]
    last_bad = _without_coins(_history_rows(rows), 110)  # the list's end: its last card never shows on a later page
    y_last = 330 + 195 * 10
    last_gone = [ln for ln in last_bad if not y_last - 36 <= ln[0] <= y_last + 135]  # the final read missed it entirely
    y105 = 330 + 195 * 5
    # The same view read again with another row read differently (a new key) and the last card missed entirely
    variant_gone = [(y, x, "Coins: 1.01B Coins/Hour: 1.00T" if y == y105 + 73 else t) for y, x, t in last_gone]
    nudged_gone = [(y - 75, x, t) for y, x, t in last_gone]  # a short last scroll (75 px), the card missed after it
    for pages in (
        [last_bad, last_bad, last_gone],
        [last_bad, variant_gone, last_gone, last_gone],
        [last_bad, nudged_gone, nudged_gone],
    ):
        run, hstore, _taps = _history_routine(tmp_path, monkeypatch, pages)
        stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
        (tmp_path / "battle_history.json").unlink(missing_ok=True)
        hstore.merge_runs([stale])
        routine = run(resync=True)
        assert "re-sync skipped: a row did not read" in routine.last_result["summary"], len(pages)
        assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def _pages_with_unplaceable_miss(case: str) -> list:
    """Reads where a repeated run (same day, wave and coins) makes the scroll uncertain while a bottom miss is pending."""
    base = [(f"11/{10 + i}/2026", 100 + i, "1.00B") for i in range(11)]
    last = ("11/30/2026", 999, "1.00B")

    def without_card(lines, row):  # OCR missed the card in this row entirely
        y = 330 + 195 * row
        return [ln for ln in lines if not (y - 36 <= ln[0] <= y + 135)]

    if case == "copies_across_views":
        # Runs 11-16 repeat runs 0-5: matched to their copies they read the 1,170 px scroll up as +975 px
        rows = base + base[:6]
        first = _without_coins(_history_rows(rows[:11]), 110)
        second = _history_rows(rows[6:17])
        return [first, second, second, second]
    if case == "other_copy_on_a_still_view":
        # One still view with run 0 in rows 0 and 9; each frame's OCR sees a different copy: +1,755 px against 0 px
        view = _history_rows(base[:9] + [base[0], last])
        frame_1 = _without_coins(without_card(view, 9), 999)
        frame_2 = without_card(view, 0)
        return [frame_1, frame_2, frame_2, frame_2]
    # only_repeats_shared: after the swipe the reads share only runs the first read showed twice
    repeats = _without_coins(_history_rows(base[:5] + base[:5] + [last]), 999)
    swiped = _history_rows(base[:5] + [last] + [(f"12/0{i}/2026", 900 + i, "1.00B") for i in range(1, 6)])
    return [repeats, swiped, swiped]


def test_ocr_matching_copies_on_a_still_list_does_not_clear_the_last_cards_miss(tmp_path: Path, monkeypatch):
    # Sol r9: the list never moves, yet OCR reads runs A and B at rows 2-3 on one frame and their copies at rows 0-1 on
    # the next: both say -390 px, and a card at the shifted spot would clear the unread last card. The frame did not
    # change, so the list did not move: the miss stays at the bottom, where no whole card ever reads.
    a, b = ("11/10/2026", 100, "1.00B"), ("11/11/2026", 101, "1.00B")
    filler = [(f"11/{12 + i}/2026", 102 + i, "1.00B") for i in range(8)]
    view = _history_rows([a, b, a, b] + filler[:6] + [("11/30/2026", 999, "1.00B")])  # rows 0-3: A B A B; row 10: last

    def only(lines, rows_kept):
        bands = [(330 + 195 * r - 36, 330 + 195 * r + 135) for r in rows_kept]
        return [ln for ln in lines if ln[2] == "BATTLE HISTORY" or any(lo <= ln[0] <= hi for lo, hi in bands)]

    frame_1 = _without_coins(only(view, [2, 3, 10]), 999)  # A, B at rows 2-3; the last card did not read
    frame_2 = only(view, [0, 1, 8])  # the copies at rows 0-1, and row 8 sits where the -390 px shift puts the miss
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [(frame_1, frame_2, frame_2, frame_2)])  # one still page
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_scroll_the_pixels_missed_does_not_clear_the_last_cards_miss(tmp_path: Path, monkeypatch):
    # Sol r10: a six-row scroll where only card text changed passes the tile check as "still". OCR's four matching
    # -1,170 px moves conflict with it, so the miss is not placed (and not cleared by the card now at its old y).
    rows = [(f"11/{10 + i}/2026", 100 + i, "1.00B") for i in range(17)]
    first = _without_coins(_history_rows(rows[:11]), 110)
    y110 = 330 + 195 * 4  # wave 110 after the scroll: OCR missed that card entirely
    scrolled = [ln for ln in _history_rows(rows[6:17]) if not y110 - 36 <= ln[0] <= y110 + 135]
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [(first, scrolled, scrolled, scrolled)])  # same pixels
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


@pytest.mark.parametrize("case", ["copies_across_views", "other_copy_on_a_still_view", "only_repeats_shared"])
def test_a_pending_miss_that_cannot_be_placed_blocks_the_resync(tmp_path: Path, monkeypatch, case):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, _pages_with_unplaceable_miss(case))
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_last_card_missed_once_then_read_allows_the_resync(tmp_path: Path, monkeypatch):
    rows = [(f"11/{20 + i}/2026", 100 + i, "1.00B") for i in range(11)]
    whole = _history_rows(rows)
    bad = _without_coins(whole, 110)
    nudged = [(y - 75, x, t) for y, x, t in whole]  # read whole after a short scroll
    # The still list read again (one page, one frame), or a short scroll (a new frame)
    for pages, frames in (
        ([whole, (bad, whole, whole, whole)], None),
        ([whole, bad, (nudged, nudged)], [_list_view(0), _list_view(0), _list_view(75)]),
    ):
        (tmp_path / "battle_history.json").unlink(missing_ok=True)
        run, hstore, _taps = _history_routine(tmp_path, monkeypatch, pages, frames=frames)
        stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
        hstore.merge_runs([stale])
        routine = run(resync=True)
        assert "re-synced from the game" in routine.last_result["summary"]
        assert 1 not in [r["wave"] for r in hstore.snapshot()["runs"]]


def _card(row: int, date: str, wave: int, *, dy: int = 0, coins: bool = True) -> list[tuple[int, int, str]]:
    y = 330 + 195 * row + dy
    return [(y - 4, 784, date), (y, 184, f"Tier 10 Wave {wave}")] + ([(y + 73, 185, "Coins: 1.00B Coins/Hour: 1.00T")] if coins else [])


_HEADER = [(114, 33, "BATTLE HISTORY")]


def _resync_over_stale(tmp_path, monkeypatch, pages, frames=None):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, pages, frames=frames)
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    return run(resync=True), hstore


def test_a_scrolled_list_is_not_a_still_list(tmp_path: Path, monkeypatch):
    # Sol r11 S18: after a six-row scroll OCR matches repeated runs A and B at their old rows: a nil move. The list's
    # cards moved 1,170 px, so the nil move does not line them up: the miss is not placed.
    first = _HEADER + _card(1, "11/11/2026", 101) + _card(2, "11/12/2026", 102) + _card(10, "11/30/2026", 110, coins=False)
    later = _HEADER + _card(1, "11/11/2026", 101) + _card(2, "11/12/2026", 102) + _card(10, "12/02/2026", 214)
    f1, f2 = _list_view(0), _list_view(1170)
    routine, hstore = _resync_over_stale(tmp_path, monkeypatch, [first, (later, later, later)], frames=[f1, f2])
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_short_last_swipe_that_shows_the_clipped_card_allows_the_resync(tmp_path: Path, monkeypatch):
    # Sol r12 S20: the last swipe moves the list 45 px up and the clipped bottom card reads whole: that is a move
    # (the pixels changed), so the miss is placed on it and cleared
    rows = [(f"11/{20 + i}/2026", 100 + i, "1.00B") for i in range(11)]
    whole = _history_rows(rows)
    clipped = _without_coins(whole, 110)
    shown = [(y - 45, x, t) for y, x, t in whole]
    routine, hstore = _resync_over_stale(
        tmp_path, monkeypatch, [clipped, (shown, shown, shown)], frames=[_list_view(0), _list_view(45)]
    )
    assert "re-synced from the game" in routine.last_result["summary"]
    assert 110 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_an_ocr_move_the_pixels_do_not_show_never_places_a_miss(tmp_path: Path, monkeypatch):
    # Sol r13 S21: a real 1,200 px swipe up, yet repeated runs and a misread make two rows agree on a 30 px move up.
    # The list's pixels do not show a 30 px move, so the miss is not placed (nor cleared by the card at that spot).
    first = _HEADER + _card(3, "11/13/2026", 103) + _card(4, "11/14/2026", 104) + _card(10, "11/30/2026", 116, coins=False)
    later = _HEADER + _card(3, "11/13/2026", 103, dy=-30) + _card(4, "11/14/2026", 104, dy=-30) + _card(10, "12/02/2026", 122)
    routine, hstore = _resync_over_stale(
        tmp_path, monkeypatch, [first, (later, later, later)], frames=[_list_view(0), _list_view(1200)]
    )
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_a_move_down_never_places_a_miss(tmp_path: Path, monkeypatch):
    # Sol r11 S19: after a real 145 px scroll up, OCR matches two repeated runs that read as +50 px. The list never
    # scrolls down, so the miss is not placed (and not cleared by the card that now covers its +50 px spot).
    first = _HEADER + _card(3, "11/13/2026", 103) + _card(4, "11/14/2026", 104) + _card(10, "11/30/2026", 110, coins=False)
    later = _HEADER + _card(3, "11/13/2026", 103, dy=50) + _card(4, "11/14/2026", 104, dy=50) + _card(10, "12/01/2026", 111)
    routine, hstore = _resync_over_stale(tmp_path, monkeypatch, [first, (later, later, later)])
    assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


@pytest.mark.parametrize(
    "case",
    [
        "misread_once", "misread_every_read", "two_x_misreads_one_and_a_half_confirms", "one_and_a_half_misses_a_card",
        "two_x_fails_one_and_a_half_confirms",
    ],
)
def test_a_resync_needs_two_ocr_scales_to_agree(tmp_path: Path, monkeypatch, case):
    # Sol r15 S23: wave 516 shows on the middle page only; the 1.0 pass misreads it as 518. A re-sync must neither drop
    # the stored 516 nor store 518: the page is read again until another scale agrees, else the re-sync merges.
    # Sol r16 S24: a scale that misses a card on every read must not block a page another scale confirms.
    a = ("11/20/2026", 300, "1.00B")
    x = ("11/21/2026", 516, "1.00B")
    b = ("11/22/2026", 301, "1.00B")
    first = _history_rows([("11/19/2026", 299, "1.00B"), a])
    middle = _history_rows([a, x, b])
    misread = [(y, xx, t.replace("Wave 516", "Wave 518")) for y, xx, t in middle]
    y516 = 330 + 195
    no_516 = [ln for ln in middle if not y516 - 36 <= ln[0] <= y516 + 135]
    last = _history_rows([b, ("11/23/2026", 302, "1.00B")])
    misread_at_1 = _ByScale(misread, {2.0: middle, 1.5: middle})  # only the 1.0 pass misread
    reads = {
        "misread_once": (misread_at_1, middle),
        "misread_every_read": (misread_at_1,),
        "two_x_misreads_one_and_a_half_confirms": (_ByScale(middle, {2.0: misread}),),
        "one_and_a_half_misses_a_card": (_ByScale(middle, {1.5: no_516}),),
        # Sol r17 S26: on a large frame the 2.0 pass passes the OCR engine's image size limit and raises
        "two_x_fails_one_and_a_half_confirms": (_ByScale(middle, {2.0: OSError("image too large")}),),
    }[case]
    misread_reads = 3 if case == "misread_every_read" else 1
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [first, reads, last])
    hstore.merge_runs([
        {"date": "11/21/2026", "tier": 10, "tournament": False, "wave": 516, "total_coins_raw": "1.00B", "total_coins": 1e9},
        {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0},
    ])
    routine = run(resync=True)
    waves = [r["wave"] for r in hstore.snapshot()["runs"]]
    assert 516 in waves
    if misread_reads == 1:  # the re-read agrees: the re-sync goes through, without the misread
        assert "re-synced from the game" in routine.last_result["summary"]
        assert 518 not in waves and 1 not in waves
    else:  # the passes never agree: merge, nothing dropped
        assert "re-sync skipped: a row did not read" in routine.last_result["summary"]
        assert 1 in waves


def test_a_resync_of_a_list_left_at_its_bottom_reads_it_from_the_top(tmp_path: Path, monkeypatch):
    # Live 2026-12-01: Battle History opened at its bottom (the 11/23 runs, the oldest it lists); swiping on from there
    # never moved, and the old scan took two still pages for the whole list, replacing 28 stored runs with 10. The scan
    # now scrolls to the top first, then reads down to the bottom.
    newest_first = [(f"12/{d:02d}/2026" if d <= 1 else f"11/{d:02d}/2026", 100 + i, "1.00B")
                    for i, d in enumerate([1, 1, 30, 29, 28, 27, 26, 25, 24, 23, 23])]
    pages = [_history_rows(newest_first[0:5]), _history_rows(newest_first[3:8]), _history_rows(newest_first[6:11])]
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, pages, start_page=2)
    hstore.merge_runs([{"date": "11/19/2026", "tier": 10, "tournament": False, "wave": 8049, "total_coins": 1.0}])
    routine = run(resync=True)
    assert "re-synced from the game" in routine.last_result["summary"], routine.last_result["summary"]
    waves = [r["wave"] for r in hstore.snapshot()["runs"]]
    assert waves == [100 + i for i in range(11)] + [8049]  # newest first; the aged-out 11/19 run kept


def test_a_resync_without_a_scrollbar_to_read_merges(tmp_path: Path, monkeypatch):
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [_PAGE_1, _PAGE_2], scrollbar=False)
    stale = {"date": "11/25/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins": 0.0, "coins_per_hour": 0.0}
    hstore.merge_runs([stale])
    routine = run(resync=True)
    assert "re-sync skipped: list top not confirmed" in routine.last_result["summary"]
    assert 1 in [r["wave"] for r in hstore.snapshot()["runs"]]


def test_the_list_lines_up_through_its_animation_but_not_one_card_off():
    # Live 2026-12-01 the cards' art animates: even an unmoved list differs by a few grey levels, and the true shift
    # between two pages measured 0.6-3.9 while a shift one card (195 px) off measured 9-12
    from towerpilot.routines import history as history_mod

    noise = np.random.default_rng(3).integers(-6, 7, (2560, 1080, 3))
    moved = np.clip(_list_view(900).astype(np.int16) + noise, 0, 255).astype(np.uint8)  # 900 px on, art animating
    assert history_mod._list_moved_by(_list_view(0), moved, -900)
    assert not history_mod._list_moved_by(_list_view(0), moved, -900 - 195)
    assert not history_mod._list_moved_by(_list_view(0), moved, 0)


def test_a_card_read_without_its_date_is_never_a_run():
    # Sol r1 S2 (PR #87): a card at the top, its date under the list's edge, read as an undated copy of a dated run
    from towerpilot.routines import history as history_mod

    top_clipped = _HEADER + [(300, 184, "Tier 10 Wave 8116"), (373, 185, "Coins: 18.34T Coins/Hour: 1.70T")]
    top_clipped += _card(1, "11/26/2026", 8069, dy=-30) + _card(2, "11/25/2026", 8182, dy=-30)  # the dated cards below
    runs = battle_menu.parse_battle_history_page(top_clipped, frame_height=2560)
    assert [r["wave"] for r in runs] == [8069, 8182]  # no undated 8116
    assert history_mod.history_page_unreadable(top_clipped) == (0, [])  # cut off at the top: not a miss
    interior = [(y + 600, x, t) for y, x, t in top_clipped if t != "BATTLE HISTORY"]  # the same card lower down
    assert history_mod.history_page_unreadable(interior)[0] == 1  # its date did not read: a miss


def test_a_resync_keeps_a_stored_undated_run_even_if_a_listed_run_has_its_stats(tmp_path: Path):
    # Sol r2 S4 (PR #87): Tier 16, wave 1, zero coins happens more than once; matching stats are no proof that an
    # undated stored run is the listed one, so it stays (under the store's retention policy)
    store = battle_menu.BattleHistoryStore(tmp_path / "battle_history.json")
    row = {"date": "11/30/2026", "tier": 16, "tournament": False, "wave": 1, "total_coins_raw": "0", "total_coins": 0.0}
    store.merge_runs([{**row, "date": None}])
    store.replace_runs([dict(row)])
    assert sorted((r["date"] or "", r["wave"]) for r in store.snapshot()["runs"]) == [("", 1), ("11/30/2026", 1)]


def test_a_wave_read_with_a_letter_for_a_digit_still_parses():
    # Live 2026-12-01: the list's newest run, "Tier 10 Wave 1", read as "Tier IO Wavel"; the card counted as
    # unreadable and blocked the re-sync
    lines = [(114, 33, "BATTLE HISTORY"), (324, 817, "12/1/2026"), (327, 184, "Tier IO Wavel"),
             (401, 185, "Coins: 87.23K Coins/Hour: 90.15M")]
    runs = battle_menu.parse_battle_history_page(lines, frame_height=2560)
    assert [(r["date"], r["tier"], r["wave"], r["total_coins_raw"]) for r in runs] == [("12/1/2026", 10, 1, "87.23K")]


def test_the_scrollbar_thumb_tells_the_lists_ends():
    from towerpilot.routines import history as history_mod

    blank = np.zeros((2560, 1080, 3), dtype=np.uint8)
    assert history_mod.list_scroll_ends(_with_scrollbar(blank, (0.64, 1.0))) == (False, True)  # live: opened at its bottom
    assert history_mod.list_scroll_ends(_with_scrollbar(blank, (0.0, 0.36))) == (True, False)
    assert history_mod.list_scroll_ends(_with_scrollbar(blank, (0.3, 0.66))) == (False, False)
    assert history_mod.list_scroll_ends(_with_scrollbar(blank, None)) is None  # no thumb: nothing to tell


@pytest.mark.parametrize("newest_first", [True, False])
def test_runs_are_stored_newest_first_in_the_lists_own_order(tmp_path: Path, monkeypatch, newest_first):
    # The game lists newest first (live 2026-12-01: the oldest runs at the bottom); the dates decide the direction, and
    # same-day runs keep the list's order in it
    rows = [("12/02/2026", 1, "1.00B"), ("12/01/2026", 10, "1.00B"), ("12/01/2026", 20, "2.00B"), ("11/30/2026", 5, "3.00B")]
    page = _history_rows(rows if newest_first else rows[::-1])
    run, hstore, _taps = _history_routine(tmp_path, monkeypatch, [page])
    run()
    assert [r["wave"] for r in hstore.snapshot()["runs"]] == [1, 10, 20, 5]


def test_resync_backup_is_a_byte_copy_and_a_failed_copy_replaces_nothing(tmp_path: Path, monkeypatch):
    path = tmp_path / "battle_history.json"
    original = b"\xef\xbb\xbf" + json.dumps({"version": 1, "runs": [{"date": "11/19/2026", "wave": 1, "total_coins": 1.0}]}).encode()
    path.write_bytes(original)  # the backup holds the original bytes, BOM and all
    store = battle_menu.BattleHistoryStore(path)
    new = [{"date": "12/01/2026", "tier": 10, "wave": 5, "total_coins": 2.0}]
    store.replace_runs(new)
    assert (tmp_path / "battle_history.json.bak").read_bytes() == original

    path.write_bytes(original)
    monkeypatch.setattr("shutil.copy2", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        store.replace_runs(new)
    assert path.read_bytes() == original


def test_a_return_tap_whose_reply_was_lost_still_arms_the_hold_still_guard(tmp_path: Path, monkeypatch):
    taps: list[str] = []
    shown = [np.full((2560, 1080, 3), v, dtype=np.uint8) for v in (10, 60)]
    i = {"n": 0}

    def grab():
        f = shown[min(i["n"], len(shown) - 1)]
        i["n"] += 1
        return f, None

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=grab, check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, fr, *, reason="", input_display=None: taps.append(reason),  # sent, reply lost: None
        swipe=lambda *a, **k: None, log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "account.json"), step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(10, 10, "Tap To Return To Game")]],
    )
    routine.start("history", battle_live=True)
    routine.phase = RoutinePhase.RETURN_TO_GAME
    routine.step(shown[0], 100.0)  # the first return tap goes out; its reply is lost
    routine.step(shown[1], 101.0)  # the next frame differs (the battle coming back): no second tap
    assert taps == ["battle_menu:return_history"]


def test_a_second_return_tap_waits_for_the_overlay_to_hold_still(tmp_path: Path, monkeypatch):
    # Live 2026-12-01: right after a sent return tap a frame mid-transition still read the bar; a second tap then
    # landed on the battle coming back (its wave panel). A further tap needs the overlay unchanged on two fresh frames.
    taps: list[str] = []
    shown = [np.full((2560, 1080, 3), v, dtype=np.uint8) for v in (10, 60, 60)]
    i = {"n": 0}

    def grab():
        f = shown[min(i["n"], len(shown) - 1)]
        i["n"] += 1
        return f, None

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=grab, check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, fr, *, reason="", input_display=None: taps.append(reason) or {"x": pt[0], "y": pt[1]},
        swipe=lambda *a, **k: None, log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "account.json"), step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(10, 10, "Tap To Return To Game")]],
    )
    routine.start("history", battle_live=True)
    routine.phase = RoutinePhase.RETURN_TO_GAME
    routine._return_taps_sent = 1  # one return tap already sent
    routine.step(shown[0], 100.0)  # first fresh frame after it: remembered, no tap
    routine.step(shown[1], 101.0)  # changed since: still moving, no tap
    assert taps == []
    routine.step(shown[2], 102.0)  # unchanged across two fresh frames: the tap was missed, tap again
    assert taps == ["battle_menu:return_history"]


def test_routines_api_toggles_and_manual_trigger(tmp_path: Path):
    cfg_path = tmp_path / "config.yaml"
    frames = DummyFrames(_battle_frame(menu_open=False))
    app = create_app(config_path=cfg_path, frame_source=frames)
    client = app.test_client()
    collector = app.extensions["towerpilot"]["collector"]

    try:
        # GET defaults
        g = client.get("/api/routines")
        assert g.status_code == 200
        body = g.get_json()
        assert body["routines"]["auto_sync_history"] is False
        assert body["battle_menu"]["active"] is False

        # Toggle auto routines ON and persist to config.yaml
        p = client.post(
            "/api/routines",
            json={"auto_sync_history": True, "auto_claim_daily": True, "auto_claim_guild": True},
        )
        assert p.status_code == 200
        st = p.get_json()
        assert st["routines"]["auto_sync_history"] is True
        assert st["routines"]["auto_claim_daily"] is True
        assert st["routines"]["auto_claim_guild"] is True

        # Reject invalid routine key with 400
        assert client.post("/api/routines", json={"bogus": True}).status_code == 400
        assert client.post("/api/routines", json={"action": "run", "task": "store"}).status_code == 400

        # Manual run refused with 409 while harvesting is OFF
        assert client.post("/api/routines", json={"action": "run", "task": "history"}).status_code == 409

        # Armed when harvesting is ON and battle is live, then cancelled cleanly
        collector.running = True
        collector.battle_live = True
        ok = client.post("/api/routines", json={"action": "run", "task": "history"})
        assert ok.status_code == 200
        assert ok.get_json()["battle_menu"]["active"] is True
        assert ok.get_json()["battle_menu"]["task"] == "history"

        c = client.post("/api/routines", json={"action": "cancel"})
        assert c.status_code == 200
        assert c.get_json()["battle_menu"]["active"] is False
    finally:
        collector.running = False
        app.extensions["towerpilot"]["shutdown"]()


# --- 5. Fable Audit Regression Tests (P1-1, P2-1, P2-2, P2-5, P2-7) ------


def test_p1_1_zero_blind_taps_on_purchase_or_unidentified_overlay(tmp_path: Path, monkeypatch):
    """P1-1: Never tap dismiss/return on a purchase dialog, GAME STATS, or unidentified overlay."""
    taps: list[str] = []
    notified: list[str] = []
    promo_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (promo_frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, f, **kw: taps.append(kw.get("reason", "")) or {"x": pt[0], "y": pt[1]},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        notify=lambda msg: notified.append(msg),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(20, 20, "SPECIAL OFFER $4.99 BUY")]],
    )
    routine.start("guild_rewards", battle_live=True)
    routine.phase = "work"  # Simulate landing directly on a promo popup
    routine.step(promo_frame, 100.0)

    assert routine.active is False
    assert routine.phase == "aborted"
    assert taps == []  # ZERO blind taps!
    assert len(notified) == 1

    # Also refuses to enter work when open_target sees an unexpected obscured frame
    routine2 = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (promo_frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, f, **kw: taps.append(kw.get("reason", "")) or {"x": pt[0], "y": pt[1]},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h2.json"),
        account_store=loadouts.AccountStore(tmp_path / "a2.json"),
        step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(20, 20, "UNKNOWN")]],
    )
    routine2.start("history", battle_live=True)
    routine2.phase = "open_target"
    routine2.step(promo_frame, 100.0)
    assert routine2.active is False
    assert routine2.phase == "aborted"
    assert taps == []


def test_p2_2_in_battle_cards_and_modules_persist_to_account_store(tmp_path: Path, monkeypatch):
    """P2-2: In-battle Cards and Modules routines record into AccountStore via record_cards_scan/record_module_slot."""
    astore = loadouts.AccountStore(tmp_path / "account.json")
    hstore = battle_menu.BattleHistoryStore(tmp_path / "history.json")
    dummy_f = np.zeros((2560, 1080, 3), dtype=np.uint8)
    stage = {"s": "overlay"}

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if stage["s"] == "closed" else "obscured")
    monkeypatch.setattr(
        loadouts,
        "parse_cards_page",
        lambda f: {
            "active_preset": "Preset 1",
            "active_slots": "20/20",
            "cards": [{"slug": "card:damage", "name": "Damage", "equipped": True, "maxed": True}],
        },
    )
    monkeypatch.setattr(
        loadouts,
        "parse_modules_equipped",
        lambda f: {
            "active_preset": "Preset 1",
            "slots": {
                "cannon": {"slug": "module:death_penalty", "name": "Death Penalty", "level": 120, "rarity": "Ancestral"},
            },
        },
    )

    # The blank frame has no popup text; stub the detail read so real OCR never runs (it timed out on CI).
    monkeypatch.setattr(loadouts, "parse_module_detail", lambda f, **kw: None)

    def tap_close(pt, f, **kw):
        if "return_" in kw.get("reason", ""):
            stage["s"] = "closed"
        return {"x": pt[0], "y": pt[1]}

    # Cards scan
    r_cards = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (dummy_f, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap_close,
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=hstore,
        account_store=astore,
        step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(10, 10, "CARDS")] if imgs[0].shape[1] > 760 else [(10, 10, "Tap To Return To Game")]],
    )
    r_cards.start("cards", battle_live=True)
    r_cards.phase = "work"
    now = 100.0
    for _ in range(8):
        if not r_cards.active:
            break
        r_cards.step(dummy_f, now)
        now += 2.0
    snap = astore.snapshot()
    assert snap["total_items"] >= 1
    assert any(c["slug"] == "card:damage" for c in snap["cards"])
    assert snap["active_card_slots"] == "20/20"

    # Modules scan
    stage["s"] = "overlay"
    r_mods = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (dummy_f, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap_close,
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=hstore,
        account_store=astore,
        step_delay_sec=0.0,
        lines_fn=lambda imgs: [[(10, 10, "MODULES")] if imgs[0].shape[1] > 760 else [(10, 10, "Tap To Return To Game")]],
    )
    r_mods.start("modules", battle_live=True)
    r_mods.phase = "work"
    for _ in range(8):
        if not r_mods.active:
            break
        r_mods.step(dummy_f, now)
        now += 2.0
    snap2 = astore.snapshot()
    assert any(m["slug"] == "module:death_penalty" for m in snap2["modules"])


def test_p2_5_battle_history_skips_clipped_coinless_card_and_parses_zero_o():
    """P2-5: Clipped bottom card without Coins line is skipped; 'Coins: O' parses as 0."""
    lines = [
        (323, 784, "11/27/2026"),
        (327, 184, "Tier 10 Wave 8186"),
        (400, 185, "Coins: O Coins/Hour: O Cells: O"),
        (2291, 784, "11/26/2026"),
        (2295, 184, "Tier 10 Wave 9999"),  # Clipped at bottom — no Coins line!
    ]
    rows = battle_menu.parse_battle_history_page(lines, frame_height=2560)
    assert len(rows) == 1
    assert rows[0]["wave"] == 8186
    assert rows[0]["total_coins"] == 0.0


@pytest.mark.parametrize(
    "metrics",
    [
        "Coins/Hour: 455.02B Cells: 5.21K",  # live 12/4: Coins did not read; stored apart from the full read
        "Coins: 1817T Coins/Hour: 1.65T Cells: 207.33K",  # live 12/7: 18.17T without its point, 1101 h of play
        "Coins: 18.17T Cells: 207.33K",
        "Coins: 18.17 Coins/Hour: 1.65T Cells: 207.33K",  # its suffix dropped: a run of 40 ns
        "Coins: O Coins/Hour: 1.65T Cells: 207.33K",  # icon noise for a number missed
        "Coins: 18.17T Coins/Hour: 0 Cells: 207.33K",
    ],
)
def test_a_card_whose_coins_did_not_read_in_full_is_not_a_run(metrics: str):
    # The store keys a run by its coins: a partial read of a card is stored as a second run and shows in the ledger
    from towerpilot.routines import history as history_mod

    lines = _HEADER + _card(1, "12/7/2026", 8066, coins=False) + [(330 + 195 + 73, 185, metrics)]
    lines += _card(2, "12/7/2026", 8186)
    assert [r["wave"] for r in battle_menu.parse_battle_history_page(lines, frame_height=2560)] == [8186]
    assert history_mod.history_page_unreadable(lines)[0] == 1  # re-read, and a re-sync falls back to a merge


def test_short_and_coinless_runs_still_read():
    # Live 12/1: wave 1 in 3.5 s (87.23K at 90.15M/h); 11/23: a run with no coins at all
    lines = _HEADER + _card(0, "12/1/2026", 1, coins=False) + [(330 + 73, 185, "Coins: 87.23K Coins/Hour: 90.15M")]
    lines += _card(1, "11/23/2026", 60, coins=False) + [(330 + 195 + 73, 185, "Coins: 0 Coins/Hour: 0 Cells: 0")]
    rows = battle_menu.parse_battle_history_page(lines, frame_height=2560)
    assert [(r["wave"], r["total_coins"], r["coins_per_hour"]) for r in rows] == [(1, 87230.0, 90150000.0), (60, 0.0, 0.0)]


def test_p2_7_merged_chest_lines_map_distinct_rects_and_unverified_claims_not_counted(tmp_path: Path, monkeypatch):
    """P2-7: Merged '100 250 500 750' line maps to 4 distinct x rects, and persistent claim isn't counted."""
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    lines = [
        (760, 110, "100 250 500 750"),
        (840, 660, "Total Contribution: 800"),
    ]
    res = battle_menu.detect_guild_claimables(frame, lines)
    xs = [rect[0] for _, rect in res["chest_claims"]]
    assert len(xs) == 4
    assert len(set(xs)) == 4  # Four distinct chest positions!

    # Also verify merged description + CLAIM aims near CLAIM token, not description start
    daily_res = battle_menu.detect_daily_missions_claimables(
        frame,
        [(780, 60, "Destroy 5000 Enemies CLAIM")],
    )
    assert len(daily_res["mission_claims"]) == 1
    rx, _ry, rw, _rh = daily_res["mission_claims"][0]
    assert rx + rw // 2 > 300  # Aimed at CLAIM, NOT at 'Destroy' (x=60)


def test_p2_d_exit_and_store_fence_unconditional_except_verified_guild_750(tmp_path: Path):
    import threading

    obscured_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    taps: list[tuple[int, int]] = []
    store = loadouts.AccountStore(tmp_path / "account.json")
    hist = battle_menu.BattleHistoryStore(tmp_path / "history.json")
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (obscured_frame.copy(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda pt, frame, **k: (taps.append(pt) or {"ok": True}),
        swipe=lambda *a, **k: {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=store,
        history_store=hist,
    )
    ctrl.active = True
    ctrl.task = "daily_quests"
    ctrl.phase = "work"

    # Point inside REF_FORBIDDEN_EXIT (850..1080, 640..750) is blocked EVEN on obscured frames
    res_blocked = ctrl._safe_tap((960, 690), obscured_frame, reason="battle_menu:claim_daily", input_display=None)
    assert res_blocked is None
    assert taps == []

    # Only an explicit header-verified Guild 750 chest tap is exempted from EXIT rect overlap
    ctrl.active = True
    ctrl.task = "guild_rewards"
    ctrl.phase = "work"
    res_guild750 = ctrl._safe_tap(
        (1015, 690),
        obscured_frame,
        reason="battle_menu:claim_guild_750",
        input_display=None,
        guild_guard=True,
        allow_guild_750_chest=True,
    )
    assert res_guild750 is not None
    assert len(taps) == 1


def test_never_records_battle_perks_or_in_battle_workshop_as_base_unlocks(tmp_path: Path):
    import threading

    live_frame = _battle_frame(menu_open=False)
    store = loadouts.AccountStore(tmp_path / "account.json")
    hist = battle_menu.BattleHistoryStore(tmp_path / "history.json")
    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (live_frame.copy(), None),
        check_foreground=lambda disp: (True, ""),
        tap=lambda *a, **k: {"ok": True},
        swipe=lambda *a, **k: {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=store,
        history_store=hist,
    )
    # 1) BattleMenuRoutine rejects 'workshop' task (never scrapes live battle panel)
    with pytest.raises(ValueError):
        ctrl.start("workshop", battle_live=True)

    # 2) Live battle frame (menu toggle visible) is ignored by observe_frame()
    obs_battle = loadouts.observe_frame(
        live_frame,
        lines_fn=lambda crops: [[(1820, 40, "ULTIMATE WEAPONS"), (1950, 80, "Poison Swamp"), (2050, 80, "Inner Land Mines")]],
    )
    assert obs_battle["screen"] == "battle"
    assert obs_battle["items"] == []

    # 3) Off-battle Home Workshop & Home UWs screens record permanently unlocked items while skipping locked UNLOCK rows
    home_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    obs_ws = loadouts.observe_frame(
        home_frame,
        lines_fn=lambda crops: [[
            (1820, 40, "ATTACK UPGRADES"),
            (1940, 60, "Damage"),
            (1960, 260, "x1.35 250"),
            (2120, 60, "Rend Armor Chance"),
            (2140, 240, "UNLOCK 500B"),
        ]],
    )
    assert obs_ws["screen"] == "workshop"
    ws_by_slug = {it["slug"]: it for it in obs_ws["items"]}
    assert "workshop:damage" in ws_by_slug
    assert "Lv." not in ws_by_slug["workshop:damage"]["detail"]  # P3: x1.35 must not parse as Lv.35
    assert "workshop:rend_armor_chance" not in ws_by_slug

    obs_uw = loadouts.observe_frame(
        home_frame,
        lines_fn=lambda crops: [[
            (1820, 40, "ULTIMATE WEAPONS"),
            (1940, 60, "Golden Tower"),
            (2080, 60, "Golden Comb0"),  # P3: noisy UW+ must resolve to uw_plus:golden_combo, not base UW
            (2220, 60, "Unlock New Ultimate Weapon"),
        ]],
    )
    assert obs_uw["screen"] == "ultimate_weapons"
    uw_slugs = {it["slug"] for it in obs_uw["items"]}
    assert "uw:golden_tower" in uw_slugs
    assert "uw_plus:golden_combo" in uw_slugs
    snap = store.merge_observation(obs_uw)
    assert snap["counts"]["uws_owned"] == 1
    assert snap["counts"]["uw_plus_owned"] == 1


def test_p2_c_api_observe_refuses_workshop_when_collector_reports_battle_live(tmp_path: Path, monkeypatch):
    cfg_path = tmp_path / "config.yaml"
    dimmed_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    frames = DummyFrames(dimmed_frame)
    app = create_app(config_path=cfg_path, frame_source=frames)
    client = app.test_client()
    collector = app.extensions["towerpilot"]["collector"]
    collector.running = True
    collector.battle_live = True
    collector._last_battle_state = (True, "closed")

    monkeypatch.setattr(
        loadouts,
        "observe_frame",
        lambda frame: {
            "screen": "workshop",
            "observed_at": 123.0,
            "tier": None,
            "presets": [],
            "items": [{"slug": "workshop:damage", "name": "Damage", "category": "workshop", "detail": ""}],
            "line_count": 2,
        },
    )
    res = client.post("/api/account", json={"action": "observe"})
    assert res.status_code == 200
    body = res.get_json()
    assert body["observed"]["screen"] == "battle"
    assert body["observed"]["items"] == []
    assert body["account"]["counts"]["workshop_owned"] == 0


@pytest.mark.parametrize("lose", [None, "battle_menu:mod_slot_cannon", "battle_menu:mod_inv_0"])
def test_battle_menu_modules_sweep_reads_main_slots_and_epic_plus_inventory(tmp_path: Path, lose: str | None):
    """`lose`: that tap reaches the game but its ADB reply is lost (TapRefused, sent). Independent check of #115 (P2):
    counted as never sent, the next tick tapped a slot or tile again under the detail popup that tap had opened."""
    import threading

    mod_frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    battle_closed = _battle_frame(menu_open=False)
    state = {"popup": None, "frame": mod_frame}
    taps: list[tuple[int, int, str]] = []
    store = loadouts.AccountStore(tmp_path / "account.json")
    hist = battle_menu.BattleHistoryStore(tmp_path / "history.json")

    slot_details = {
        "cannon": {"slug": "module:death_penalty", "name": "Death Penalty", "slot": "cannon", "level": 137, "rarity": "Ancestral", "substats": ["+5% Attack Speed"], "close_center": (820, 260), "forbidden": False},
        "armor": {"slug": "module:anti_cube_portal", "name": "Anti-Cube Portal", "slot": "armor", "level": 100, "rarity": "Legendary", "substats": [], "close_center": (820, 260), "forbidden": False},
        "generator": {"slug": "module:galaxy_compressor", "name": "Galaxy Compressor", "slot": "generator", "level": 136, "rarity": "Mythic", "substats": [], "close_center": (820, 260), "forbidden": False},
        "core": {"slug": "module:dimension_core", "name": "Dimension Core", "slot": "core", "level": 100, "rarity": "Legendary", "substats": [], "close_center": (820, 260), "forbidden": False},
    }
    inv_details = [
        {"slug": "module:multiverse_nexus", "name": "Multiverse Nexus", "slot": "core", "level": 1, "rarity": "Epic+", "substats": [], "close_center": (820, 260), "forbidden": False},
        {"slug": None, "name": "", "slot": "", "level": 1, "rarity": "Legendary+", "substats": [], "close_center": (820, 260), "forbidden": False, "non_unique": True},
    ]

    under_popup: list[str] = []

    def fake_tap(pt, frame, *, reason="", input_display=None):
        taps.append((pt[0], pt[1], reason))
        opens = reason.startswith("battle_menu:mod_slot_") or (
            reason.startswith("battle_menu:mod_inv_") and not reason.startswith("battle_menu:mod_inv_close")
        )
        if opens and state["popup"] is not None:
            under_popup.append(reason)  # a slot / tile tap with a detail popup over it
        if reason.startswith("battle_menu:mod_slot_"):
            slot = reason.split("battle_menu:mod_slot_")[1]
            state["popup"] = slot_details[slot]
        elif reason.startswith("battle_menu:mod_inv_close") or reason.startswith("battle_menu:mod_close_"):
            state["popup"] = None
        elif reason.startswith("battle_menu:mod_inv_"):
            idx = int(reason.split("battle_menu:mod_inv_")[1])
            state["popup"] = inv_details[idx]
        elif reason.startswith("battle_menu:return_"):
            state["frame"] = battle_closed
        if reason == lose and state.get("lose_armed", True):
            state["lose_armed"] = False
            raise TapRefused("ADB tap failed: reply timed out", sent=True)
        return {"ok": True}

    def fake_lines(crops):
        if state["frame"] is battle_closed:
            return [[]]
        if len(crops) == 1 and crops[0].shape[0] <= 150:
            if crops[0].shape[1] == 820:
                return [[(100, 40, "MODULES")]]
            return [[(40, 200, "Tap To Return To Game")]]
        return [[]]

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (state["frame"].copy(), None),
        check_foreground=lambda disp: (True, ""),
        tap=fake_tap,
        swipe=lambda *a, **k: {"ok": True},
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=store,
        history_store=hist,
        step_delay_sec=0.0,
        lines_fn=fake_lines,
        parse_modules_fn=lambda f: {
            "active_preset": "Preset 1",
            "slots": {
                "cannon": {"center": (305, 530), "level": 137, "rarity": "Ancestral"},
                "armor": {"center": (305, 770), "level": 100, "rarity": "Legendary"},
                "generator": {"center": (770, 530), "level": 136, "rarity": "Mythic"},
                "core": {"center": (770, 770), "level": 100, "rarity": "Legendary"},
            },
        },
        parse_detail_fn=lambda f: state["popup"],
        detect_mod_inv_fn=lambda f: {
            "tiles": [
                {"center": (144, 1198), "rarity": "Epic", "sig": np.full((16, 16), 10.0, dtype=np.float32)},
                {"center": (343, 1198), "rarity": "Legendary", "sig": np.full((16, 16), 80.0, dtype=np.float32)},
                # Identical signature to tile 2 -> must be skipped without tapping
                {"center": (542, 1198), "rarity": "Legendary", "sig": np.full((16, 16), 80.0, dtype=np.float32)},
            ],
            "has_lower_tier": True,  # stops scrolling once lower-tier Rare/Common appears
            "total_tiles": 5,
        },
    )
    ctrl.active = True
    ctrl.task = "modules"
    ctrl.cursor = routine_modules.new_cursor()
    ctrl.phase = "work"

    now = 100.0
    for _ in range(40):
        now += 1.0
        if not ctrl.step(state["frame"], now):
            break

    assert ctrl.active is False
    assert ctrl.error is None
    snap = store.snapshot()
    # 4 main slots + 1 unique Epic+ inventory module (generic fodder ignored, duplicate fodder skipped)
    assert snap["counts"]["modules_owned"] == 5
    owned_slugs = {m["slug"] for m in snap["catalog"]["modules"] if m["owned"]}
    assert owned_slugs == {
        "module:death_penalty",
        "module:anti_cube_portal",
        "module:galaxy_compressor",
        "module:dimension_core",
        "module:multiverse_nexus",
    }
    # Only 2 inventory tiles tapped (3rd was visual duplicate)
    inv_taps = [r for _, _, r in taps if r.startswith("battle_menu:mod_inv_") and not r.startswith("battle_menu:mod_inv_close")]
    assert len(inv_taps) == 2
    assert under_popup == []
    assert lose is None or state.get("lose_armed") is False  # the lost reply happened


def test_battle_menu_modules_scrolls_inventory_to_top_when_opened_at_bottom(tmp_path: Path):
    """If the game opens Modules scrolled down to Rare/Common, sweep scrolls back to top before scanning Epic+."""
    import threading

    def page_frame(pg: int) -> np.ndarray:
        f = np.zeros((2560, 1080, 3), dtype=np.uint8)
        f[1100:2200, 50:1030] = (pg + 1) * 70
        return f

    battle_closed = _battle_frame(menu_open=False)
    state = {"page": 2, "popup": None, "returned": False}
    swipes: list[tuple[tuple[int, int], tuple[int, int], str]] = []
    store = loadouts.AccountStore(tmp_path / "account.json")
    hist = battle_menu.BattleHistoryStore(tmp_path / "history.json")

    def current_frame() -> np.ndarray:
        return battle_closed if state["returned"] else page_frame(state["page"])

    def fake_tap(pt, frame, *, reason="", input_display=None):
        if reason.startswith("battle_menu:mod_slot_"):
            state["popup"] = {"slug": "module:gilded_sniper", "name": "Gilded Sniper", "slot": "cannon", "level": 137, "rarity": "Ancestral", "substats": [], "close_center": (820, 260), "forbidden": False}
        elif reason.startswith("battle_menu:mod_inv_close") or reason.startswith("battle_menu:mod_close_"):
            state["popup"] = None
        elif reason.startswith("battle_menu:mod_inv_"):
            state["popup"] = {"slug": "module:infinity_threshold", "name": "Infinity Threshold", "slot": "generator", "level": 136, "rarity": "Mythic+", "substats": [], "close_center": (820, 260), "forbidden": False}
        elif reason.startswith("battle_menu:return_"):
            state["returned"] = True
        return {"ok": True}

    def fake_swipe(start, end, frame, *, duration_ms=500, reason="", input_display=None):
        swipes.append((start, end, reason))
        if start[1] < end[1]:  # finger drags down -> scroll content UP to top
            state["page"] = max(0, state["page"] - 1)
        else:
            state["page"] = min(2, state["page"] + 1)
        return {"ok": True}

    def fake_lines(crops):
        if state["returned"]:
            return [[]]
        if len(crops) == 1 and crops[0].shape[0] <= 150:
            if crops[0].shape[1] == 820:
                return [[(100, 40, "MODULES")]]
            return [[(40, 200, "Tap To Return To Game")]]
        return [[]]

    def fake_detect(frame):
        # Page 2 has only lower-tier Rare/Common; Page 0 has top Epic+ module
        if state["page"] == 0:
            return {
                "tiles": [{"center": (144, 1198), "rarity": "Mythic", "sig": np.full((16, 16), 25.0, dtype=np.float32)}],
                "has_lower_tier": True,
                "total_tiles": 4,
            }
        return {"tiles": [], "has_lower_tier": True, "total_tiles": 10}

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (current_frame().copy(), None),
        check_foreground=lambda disp: (True, ""),
        tap=fake_tap,
        swipe=fake_swipe,
        log=lambda *a, **k: None,
        notify=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=store,
        history_store=hist,
        step_delay_sec=0.0,
        lines_fn=fake_lines,
        parse_modules_fn=lambda f: {"active_preset": "Preset 1", "slots": {}},
        parse_detail_fn=lambda f: state["popup"],
        detect_mod_inv_fn=fake_detect,
    )
    ctrl.active = True
    ctrl.task = "modules"
    ctrl.cursor = routine_modules.new_cursor()
    ctrl.phase = "work"

    now = 100.0
    for _ in range(50):
        now += 1.0
        if not ctrl.step(current_frame(), now):
            break

    assert ctrl.active is False
    assert ctrl.error is None
    assert state["page"] == 0
    top_swipes = [r for _, _, r in swipes if r.startswith("battle_menu:scroll_mod_inv_top_")]
    assert len(top_swipes) >= 2
    owned_slugs = {m["slug"] for m in store.snapshot()["catalog"]["modules"] if m["owned"]}
    assert "module:gilded_sniper" in owned_slugs
    assert "module:infinity_threshold" in owned_slugs







# --- Event Missions (side-menu star icon) ---------------------------------

# Real OCR lines (y, x, text) from the live EVENT - HOWLING WOLF Missions tab (1080x2560)
_EVENT_TOP_LINES = [
    (28, 29, "@ 82.80T +17250 A 260 V"),
    (105, 866, "a 1995"),
    (114, 33, "EVENT - HOWLING WOLF"),
    (206, 793, "Ends in 9d 15h"),
    (289, 57, "Missions"),
    (290, 397, "Event Shop"),
    (290, 852, "Bots"),
    (454, 357, "Claimed"),
    (456, 45, "FREE"),
    (502, 45, "RELICS"),
    (906, 38, "EVENT BOOST + GEMS + RELICS"),
    (1118, 838, "$14.99"),
    (1163, 49, "If Event Boost purchased"),
    (1286, 987, "1/3"),
    (1320, 43, "Login for 7 days"),
    (2082, 986, "2/3"),
    (2116, 43, "Participate in 2 tournaments"),
    (2438, 235, "Tap To Return To Game"),
]

_EVENT_CLAIM_LINES = [
    (105, 866, "a 1995"),
    (114, 33, "EVENT - HOWLING WOLF"),
    (289, 57, "Missions"),
    (290, 397, "Event Shop"),
    (470, 987, "1/3"),
    (480, 42, "Reach wave 20 without any card equipped"),
    (1000, 987, "1/3"),
    (1035, 43, "Kill 750 enemies with workshop land mines"),
    (1127, 399, "CLAIM 100"),
    (1266, 987, "1/3"),
    (1300, 43, "Have 5 enemies in the same Black Hole"),
    (1393, 399, "CLAIM 100"),
    (1566, 43, "Buy 80 cards"),
    (1665, 369, "COMPLETED"),
    (2438, 235, "Tap To Return To Game"),
]


# Live 2026-12-10 20:08 (EVENT - TOWER'S WORKSHOP, Missions tab at its top): the FREE RELICS track's own small CLAIM
# under Hot Chocolate, with no mission card or stage around it (OCR lines at 1080x2560)
_EVENT_RELIC_LINES = [
    (105, 866, "a 2807"),
    (114, 33, "EVENT - TOWER'S WORKSHOP"),
    (206, 765, "Ends in 10d 20h"),
    (289, 57, "Missions"),
    (290, 395, "Event Shop"),
    (290, 850, "Bots"),
    (398, 160, "Hot Chocolate"),
    (398, 537, "Polar Village"),
    (455, 43, "FREE"),
    (455, 371, "CLAIM"),
    (452, 768, "700"),
    (502, 43, "RELICS"),
    (597, 604, "350"),
    (685, 43, "EVENT"),
    (690, 457, "550"),
    (690, 826, "1100"),
    (730, 43, "BOOST"),
    (775, 43, "RELICS"),
    (812, 224, "Knitted Socks"),
    (812, 655, "Warm Light"),
]


def test_the_relic_tracks_claim_is_not_a_mission_claim():
    # The routine took it for a mission CLAIM and, in battle, tapped a lane centred on the screen: the Polar Village
    # relic beside it, whose info box then held the Event screen open
    res = battle_menu.detect_event_mission_claims(_EVENT_RELIC_LINES, (2560, 1080, 3))
    assert res["claims"] == [] and res["at_top"] is True
    # An Event Boost relic's CLAIM, in the track's lower row, is not one either
    boost = _EVENT_RELIC_LINES + [(700, 380, "CLAIM")]
    assert battle_menu.detect_event_mission_claims(boost, (2560, 1080, 3))["claims"] == []
    # A mission card below the track is, even with its stage misread or dropped by OCR (Neon r1, PR #148)
    with_card = _EVENT_RELIC_LINES + [(1500, 987, "l/3"), (1604, 399, "CLAIM 20 a")]
    res = battle_menu.detect_event_mission_claims(with_card, (2560, 1080, 3))
    assert [lbl for _y, _x, lbl in res["claim_labels"]] == ["CLAIM 20 A"]



# Live 2026-12-10 20:10 (real OCR of the frame): the Polar Village relic's info box over the Missions tab, the header
# dimmed out of reading, OK read as "0K"
_EVENT_RELIC_BOX_LINES = [
    (207, 767, "Ends in IOd 20h"),
    (387, 162, "Hot Chocolate"),
    (387, 539, "Polar Village"),
    (455, 768, "700"),
    (457, 46, "FREE"),
    (458, 374, "CLAIM"),
    (503, 46, "RELICS"),
    (689, 45, "EVENT"),
    (695, 872, "1100"),
    (733, 45, "BOOST"),
    (776, 45, "RELICS"),
    (815, 655, "Warm Li2ht"),
    (816, 225, "Knitted Socks"),
    (918, 364, "Polar Village"),
    (1345, 285, "Increase lab speed by 4%"),
    (1543, 510, "0K"),
    (1828, 43, "Have a total lab research time of 89d 19h"),
    (1873, 42, "(rushed labs count)"),
    (2117, 43, "Participate in 2 tournaments"),
    (2359, 42, "Stun 50.00K enemies using land mine stun"),
    (2439, 235, "Tap To Return To Game"),
]
_SHAPE_1080 = (2560, 1080, 3)


def test_free_relic_claim_is_the_free_rows_claim_box_only():
    from towerpilot.routines import event

    (line, rect) = event.free_relic_claim(_EVENT_RELIC_LINES, _SHAPE_1080)
    assert line == (455, 371, "CLAIM")
    x, y, w, h = rect
    assert 340 <= x <= 371 and x + w <= 500 and 430 <= y <= 455 and y + h <= 510  # the box, left of Polar Village (x 544)
    assert screens.validate_target("event", screens.Target("relic_claim", rect, "CLAIM", ("event",)), _SHAPE_1080)
    assert not screens.validate_target("guild", screens.Target("relic_claim", rect, "CLAIM", ("event",)), _SHAPE_1080)

    claimed = [(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES]
    assert event.free_relic_claim(claimed, _SHAPE_1080) is None
    # an Event Boost relic (bought) is never claimed: a CLAIM in its row, by the EVENT BOOST heading
    boost_row = [ln for ln in _EVENT_RELIC_LINES if ln[2] != "CLAIM"] + [(690, 380, "CLAIM")]
    assert event.free_relic_claim(boost_row, _SHAPE_1080) is None
    # nor with price or purchase text near it
    assert event.free_relic_claim(_EVENT_RELIC_LINES + [(520, 700, "$4.99")], _SHAPE_1080) is None
    # nor with no FREE / RELICS labels beside it
    assert event.free_relic_claim([ln for ln in _EVENT_RELIC_LINES if ln[2] != "FREE"], _SHAPE_1080) is None


def test_the_live_relic_box_is_read_and_only_its_ok_is_its_target():
    from towerpilot.routines import event

    ok_rect, label, title, _box = event.relic_dialog(_EVENT_RELIC_BOX_LINES, _SHAPE_1080)
    assert (label, title) == ("0K", "Polar Village")
    assert ok_rect == detectors.scale_rect(screens.REF_EVT_RELIC_OK, _SHAPE_1080)
    assert screens.validate_target("event", screens.Target("relic_ok", ok_rect, label, ("event",)), _SHAPE_1080)
    moved = (ok_rect[0] + 40, *ok_rect[1:])
    assert not screens.validate_target("event", screens.Target("relic_ok", moved, label, ("event",)), _SHAPE_1080)
    # a title that is no relic on the track, or anything that spends inside the box, is not this box
    assert event.relic_dialog([ln for ln in _EVENT_RELIC_BOX_LINES if ln[0] != 387], _SHAPE_1080) is None
    for extra in ((1200, 400, "BUY"), (1250, 450, "$4.99"), (1400, 300, "Event Boost")):
        assert event.relic_dialog(_EVENT_RELIC_BOX_LINES + [extra], _SHAPE_1080) is None
    assert event.relic_dialog([ln for ln in _EVENT_RELIC_BOX_LINES if ln[2] != "0K"], _SHAPE_1080) is None

def test_detect_event_mission_claims_finds_claim_buttons_and_stop_markers():
    shape = (2560, 1080, 3)
    res = battle_menu.detect_event_mission_claims(_EVENT_CLAIM_LINES, shape)
    assert res["on_missions"] is True
    assert res["at_top"] is False
    assert res["completed_seen"] is True
    assert res["medals"] == 1995
    # Both CLAIM buttons, aimed at the button centre (x~540), top to bottom.
    # 'Buy 80 cards' is mission text, not a purchase control, so it never blocks the claim above it.
    assert len(res["claims"]) == 2
    (x1, y1, w1, h1), (_x2, y2, _w2, _h2) = res["claims"]
    assert x1 < 540 < x1 + w1 and y1 < 1127 + 25 < y1 + h1
    assert y2 > y1

    top = battle_menu.detect_event_mission_claims(_EVENT_TOP_LINES, shape)
    assert top["on_missions"] is True
    assert top["at_top"] is True
    assert top["claims"] == []
    assert top["completed_seen"] is False

    end = battle_menu.detect_event_mission_claims(_EVENT_TOP_LINES + [(2243, 268, "New missions in 15h 19m")], shape)
    assert end["end_seen"] is True


def test_detect_event_mission_claims_never_targets_purchase_area_or_tabs():
    shape = (2560, 1080, 3)
    lines = [
        (105, 866, "a 1995"),
        (114, 33, "EVENT - HOWLING WOLF"),
        (289, 57, "Missions"),
        (290, 397, "CLAIM 10"),            # in the tab row -> outside the mission list
        (1000, 987, "1/3"),
        (1100, 399, "CLAIM 100"),          # within 200px of the $14.99 Event Boost price -> refused
        (1118, 838, "$14.99"),
        (1700, 399, "CLAIM 50 GEMS"),      # gem/purchase wording -> refused
        (1900, 399, "CLAIM $1"),           # price inside the label -> refused
    ]
    res = battle_menu.detect_event_mission_claims(lines, shape)
    assert res["claims"] == []


def _event_routine(
    tmp_path: Path,
    pages: list[list[tuple[int, int, str]]],
    taps: list,
    swipes: list,
    *,
    auto_advance: frozenset[int] = frozenset(),
    buttons: bool = True,
    dimmed: frozenset[int] = frozenset(),
):
    """`auto_advance`: page indexes that move on to the next page after being read once (time passing). Every
    mission CLAIM label gets its real button drawn under it unless `buttons` is False. On `dimmed` pages a relic
    info box dims the header out of reading."""
    import threading

    frame = np.full((2560, 1080, 3), _CARD_BGR, dtype=np.uint8)
    for page in pages if buttons else ():  # a mission CLAIM sits on its real button (dark fill, magenta border)
        for y, x, t in page:
            if screens.EVENT_CLAIM_LABEL_RE.match(t) and x > 300:
                _draw_event_claim_button(frame, y)
    state = {"i": 0, "closed": False}

    def fake_lines(imgs):
        w = imgs[0].shape[1]
        if w == 740:  # return bar crop
            return [[(10, 10, "Tap To Return To Game")]]
        if w == 820:  # header crop
            return [[]] if min(state["i"], len(pages) - 1) in dimmed else [[(30, 33, "EVENT - HOWLING WOLF")]]
        idx = min(state["i"], len(pages) - 1)
        if idx in auto_advance:
            state["i"] += 1
        return [pages[idx]]

    def tap(pt, f, **kw):
        reason = kw.get("reason", "")
        taps.append((pt, reason))
        if reason.startswith(("battle_menu:claim_event", "battle_menu:dismiss_reveal_")) or reason == "battle_menu:event_relic_ok":
            state["i"] += 1
        if reason.startswith("battle_menu:return_"):
            state["closed"] = True
        return {"x": pt[0], "y": pt[1]}

    def swipe(start, end, f, **kw):
        swipes.append((start, end, kw.get("reason", "")))
        state["i"] += 1
        return {"ok": True}

    ctrl = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=tap,
        swipe=swipe,
        log=lambda *a, **k: None,
        stop_event=threading.Event(),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        step_delay_sec=0.0,
        lines_fn=fake_lines,
    )
    return ctrl, state, frame


def test_event_missions_routine_claims_verifies_by_medals_and_stops_at_completed(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    after_claim = [(y, x, ("a 2005" if t == "a 1995" else t)) for y, x, t in _EVENT_CLAIM_LINES if not (y == 1127)]
    after_second = [(y, x, ("a 2015" if t == "a 2005" else t)) for y, x, t in after_claim if t != "CLAIM 100"]
    pages = [
        _EVENT_TOP_LINES,      # opens at top: nothing claimable, no COMPLETED -> scroll down
        _EVENT_CLAIM_LINES,    # two claims visible
        after_claim,           # medals 1995 -> 2005 (verified), one claim left
        after_second,          # medals 2005 -> 2015 (verified), COMPLETED visible -> stop
        _EVENT_TOP_LINES + [(1555, 400, "CLAIM 100")],  # back at the top, no second claim pass
    ]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.active is False
    assert ctrl.error is None
    assert ctrl.last_result["task"] == "event_missions"
    assert ctrl.last_result["claimed"] == 2
    claim_taps = [pt for pt, r in taps if r.startswith("battle_menu:claim_event")]
    assert len(claim_taps) == 2
    assert all(150 < x < 911 for x, _y in claim_taps)
    assert [end[1] > start[1] for start, end, _ in swipes] == [False, True]
    assert swipes[-1][0] == (540, 492)  # first mission description on the return page
    assert any(r.startswith("battle_menu:return_event_missions") for _pt, r in taps)


def test_event_missions_in_battle_never_taps_the_relic_tracks_claim(tmp_path: Path, monkeypatch):
    # The relic page first, then the list scrolled to a claimable mission (Neon r1, PR #148): only that one is claimed
    taps: list = []
    swipes: list = []
    after = [(y, x, ("a 2005" if t == "a 1995" else t)) for y, x, t in _EVENT_CLAIM_LINES if y not in (1127, 1393)]
    relic_page = _EVENT_RELIC_LINES + [(1500, 987, "1/3"), (1540, 43, "Login for 7 days")]
    relic_claimed = [(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in relic_page]  # after its own claim
    pages = [relic_page, relic_claimed, _EVENT_CLAIM_LINES, after]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.error is None
    missions = [pt for pt, r in taps if r == "battle_menu:claim_event_mission"]
    assert missions and all(pt[1] > 1000 for pt in missions)  # mission buttons only, never the track (y < 840)
    # the relic's own claim goes on its CLAIM box (x 352-486), never on the Polar Village relic beside it (x 544+)
    assert all(352 <= pt[0] <= 486 for pt, r in taps if r == "battle_menu:claim_event_relic")



def _run_event(ctrl, frame, steps: int = 30) -> None:
    now = 100.0
    for _ in range(steps):
        now += 2.0
        if not ctrl.step(frame, now):
            break


def test_event_missions_claims_the_free_relic_and_closes_its_box(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    logs: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    claimed = [(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES] + end
    pages = [_EVENT_RELIC_LINES + end, _EVENT_RELIC_BOX_LINES, claimed]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes, dimmed=frozenset({1}))
    ctrl._log_fn = lambda msg, **kw: logs.append({"msg": msg, **kw})
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons[:2] == ["battle_menu:claim_event_relic", "battle_menu:event_relic_ok"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    (cx, cy), (ox, oy) = taps[0][0], taps[1][0]
    assert 352 <= cx <= 486 and 439 <= cy <= 499  # inside the live CLAIM box
    okx, oky, okw, okh = screens.REF_EVT_RELIC_OK
    assert okx <= ox <= okx + okw and oky <= oy <= oky + okh


# Live 2026-12-10 21:21 (real OCR): the free relic's claim opened this reveal, no header, no return bar
_RELIC_REVEAL_LINES = [(358, 850, "SKIP"), (1439, 224, "New Rare Relic"), (1629, 334, "Hot Chocolate"), (1945, 495, "0K")]


def test_the_free_relic_claims_reveal_is_left_by_its_ok(tmp_path: Path, monkeypatch):
    # The routine waited it out and aborted, leaving the reveal over the game (live 2026-12-10 21:21)
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    claimed = [(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES] + end
    pages = [_EVENT_RELIC_LINES + end, _RELIC_REVEAL_LINES, claimed]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes, dimmed=frozenset({1}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons[:2] == ["battle_menu:claim_event_relic", "battle_menu:dismiss_reveal_event_missions"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1
    ox, oy = taps[1][0]
    assert 441 + 16 <= ox <= 441 + 160 - 16 and 1925 + 16 <= oy <= 1925 + 80 - 16  # on the OK label, inside its button


def test_a_relic_box_found_over_the_event_screen_is_closed_by_its_ok(tmp_path: Path, monkeypatch):
    # Opened by a stray tap, or left from before the run: the box never holds the Event screen
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    no_claim = [ln for ln in _EVENT_RELIC_LINES if ln[2] != "CLAIM"] + end
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_RELIC_BOX_LINES, no_claim], taps, swipes, dimmed=frozenset({0}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons[0] == "battle_menu:event_relic_ok"
    assert reasons.count("battle_menu:event_relic_ok") == 1
    assert ctrl.error is None
    assert reasons[-1] == "battle_menu:return_event_missions"


def test_a_relic_box_that_stays_gets_three_ok_taps_then_the_routine_stops(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    box = _EVENT_RELIC_BOX_LINES
    ctrl, state, frame = _event_routine(tmp_path, [box, box, box, box, box], taps, swipes, dimmed=frozenset({0, 1, 2, 3, 4}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    assert [r for _pt, r in taps].count("battle_menu:event_relic_ok") == 3
    assert "still open after 3 OK taps" in (ctrl.error or "")
    assert ctrl.left_overlay is None  # its OK budget spent: not handed to the popup escape for 3 more (Neon M4, #149)


def test_a_relic_box_is_closed_though_event_reads_through_its_dim(tmp_path: Path, monkeypatch):
    # Neon M5 (#149): the header read "EVENT" through the box's dim, so the box check was skipped
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    no_claim = [ln for ln in _EVENT_RELIC_LINES if ln[2] != "CLAIM"] + end
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_RELIC_BOX_LINES, no_claim], taps, swipes)  # header reads
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    reasons = [r for _pt, r in taps]
    assert reasons[0] == "battle_menu:event_relic_ok" and ctrl.error is None


def test_a_relic_box_after_the_relic_claim_is_closed_though_event_reads_through_its_dim(tmp_path: Path, monkeypatch):
    # Neon N2 (PR #153): the post-claim step, header readable over the box
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    claimed = [(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES] + end
    pages = [_EVENT_RELIC_LINES + end, _EVENT_RELIC_BOX_LINES, claimed]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes)  # header reads on every page
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    assert [r for _pt, r in taps][:2] == ["battle_menu:claim_event_relic", "battle_menu:event_relic_ok"]
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


def test_a_relic_box_up_as_leaving_begins_is_closed_before_the_return_bar(tmp_path: Path, monkeypatch):
    # Neon M4 (#149): the return phase had no relic box branch
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    no_claim = [ln for ln in _EVENT_RELIC_LINES if ln[2] != "CLAIM"] + end
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_RELIC_BOX_LINES, no_claim], taps, swipes, dimmed=frozenset({0}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "return_to_game"
    _run_event(ctrl, frame)

    assert [r for _pt, r in taps] == ["battle_menu:event_relic_ok", "battle_menu:return_event_missions"]
    assert ctrl.error is None


@pytest.mark.parametrize(
    "after,claimed",
    [
        # the tapped CLAIM gone, another relic's CLAIM along the row: this one is claimed
        ([(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES] + [(455, 760, "CLAIM")], 1),
        # FREE dropped by OCR: the track was not read, so nothing proves the claim (Neon M6, #149)
        ([(y, x, "Claimed" if t == "CLAIM" else t) for y, x, t in _EVENT_RELIC_LINES if t != "FREE"], 0),
    ],
)
def test_the_free_relic_claim_is_verified_at_its_own_key_on_a_read_track(tmp_path: Path, monkeypatch, after, claimed):
    taps: list = []
    swipes: list = []
    end = [(1500, 987, "1/3"), (2243, 268, "New missions in 15h")]
    pages = [_EVENT_RELIC_LINES + end] + [after + end] * 8
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    _run_event(ctrl, frame)

    assert [r for _pt, r in taps].count("battle_menu:claim_event_relic") == 1
    assert ctrl.last_result["claimed"] == claimed

def test_event_missions_in_battle_never_tap_a_claim_label_with_no_button_under_it(tmp_path: Path, monkeypatch):
    # In battle the routine tapped a lane guessed from the label; now, as from Home, only the detected button
    taps: list = []
    swipes: list = []
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_CLAIM_LINES], taps, swipes, buttons=False)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    ctrl.cursor.substate = "scan"
    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert not [r for _pt, r in taps if r.startswith("battle_menu:claim_event")]
    assert "CLAIM button not found" in (ctrl.error or "")
    assert any(r.startswith("battle_menu:return_event_missions") for _pt, r in taps)



def test_a_claim_whose_button_runs_off_the_list_bottom_is_scrolled_into_view_not_aborted(tmp_path: Path, monkeypatch):
    # Neon r1 (PR #148): the list ends at y 2389 (the return bar's black band); a CLAIM read at 2340 has its button cut
    # there, so the button check would fail and abort; it is scrolled up instead
    taps: list = []
    swipes: list = []
    low = [(105, 866, "a 1995"), (114, 33, "EVENT - HOWLING WOLF"), (2210, 987, "1/3"), (2240, 43, "Kill 750 enemies"),
           (2340, 399, "CLAIM 100")]
    ctrl, state, frame = _event_routine(tmp_path, [low, low + [(2243, 268, "New missions in 15h")]], taps, swipes)
    frame[2389:, :] = (0, 0, 0)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    ctrl.cursor.substate = "scan"
    ctrl.step(frame, 102.0)

    assert ctrl.error is None
    assert not [r for _pt, r in taps if r.startswith("battle_menu:claim_event")]
    assert len(swipes) == 1

@pytest.mark.parametrize("entry", ["home", "battle"])
def test_event_missions_recovers_medals_joined_to_the_title_on_both_reads(tmp_path, monkeypatch, entry):
    # On the saved abort frames the medal icon joined the header, taking the counter out of its column.
    before = [(114, 33, "EVENT - TOWER'S WORKSHOP 2870"), *_EVENT_CLAIM_LINES[2:]]
    after = [(105, 33, "EVENT - TOWER'S WORKSHOP a 2880"), *(ln for ln in before[1:] if "CLAIM" not in ln[2])]
    taps: list = []
    ctrl, state, frame = _event_routine(tmp_path, [before, after], taps, [])
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    read = ctrl._lines_fn
    crops = []

    def with_medal_crop(imgs):
        if imgs[0].shape[:2] == (86, 240):
            assert np.shares_memory(imgs[0], frame[89:175, 840:])
            crops.append(state["i"])
            return [[(19, 17, "g 2,870" if state["i"] == 0 else "2880")]]
        return read(imgs)

    ctrl._lines_fn = with_medal_crop
    ctrl.start("event_missions", battle_live=entry == "battle", entry=entry)
    ctrl.phase, ctrl.cursor.substate = "work", "scan"
    ctrl.step(frame, 99.0)  # the confirming read: a CLAIM is tapped once it holds still
    ctrl.step(frame, 100.0)
    assert [r for _, r in taps] == ["battle_menu:claim_event_mission"]
    assert ctrl._pending_claim["medals_before"] == 2870
    ctrl.step(frame, 102.0)
    assert ctrl._claims_done == 1 and ctrl._pending_claim is None
    assert ctrl.phase == "return_to_game" and crops == [0, 0, 1]  # both reads before the tap, then the verify


@pytest.mark.parametrize("texts", [[], ["290B"], ["2026 2933"], ["100", "200"], ["2,93"], ["$2933"]])
def test_event_medal_crop_refuses_unclear_numbers(texts):
    from types import SimpleNamespace

    def read(img, *, scale):
        assert img.shape[:2] == (43, 120)
        return [(10, 4, text) for text in texts]

    frame = np.zeros((1280, 540, 3), dtype=np.uint8)
    assert event.read_medal_counter(SimpleNamespace(_read_lines=read), frame) is None


def test_event_missions_repeated_unsent_claims_release_the_overlay(tmp_path, monkeypatch):
    ctrl, _, frame = _event_routine(tmp_path, [_EVENT_CLAIM_LINES], [], [])
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    refused = []
    ctrl._tap = lambda pt, f, **kw: refused.append(kw["reason"])
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase, ctrl.cursor.substate = "work", "scan"
    for i in range(10):
        if not ctrl.step(frame, 100.0 + 2 * i):
            break
    assert refused == ["battle_menu:claim_event_mission"] * 4
    assert not ctrl.active and ctrl.left_overlay == "event"
    assert "not sent" in ctrl.error and ctrl._claims_done == ctrl._claim_attempts == 0


def test_stopping_at_the_refusal_limit_is_not_a_failed_run(tmp_path, monkeypatch):
    ctrl, _, frame = _event_routine(tmp_path, [_EVENT_CLAIM_LINES], [], [])
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    attempts = []

    def refuse(pt, f, **kw):
        attempts.append(kw["reason"])
        if len(attempts) == 4:
            ctrl._stop_event.set()

    ctrl._tap = refuse
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase, ctrl.cursor.substate = "work", "scan"
    for i in range(5):  # the confirming read, then four refused taps
        ctrl.step(frame, 100.0 + 2 * i)
    ctrl.cancel(hard=True)  # collector stop cleanup
    assert len(attempts) == 4 and ctrl.phase == "idle"
    assert ctrl.left_overlay is None and not ctrl.last_results


def test_a_lost_reply_breaks_the_unsent_streak_and_verifies_the_claim(tmp_path, monkeypatch):
    after = [(y, x, "a 2005" if t == "a 1995" else t) for y, x, t in _EVENT_CLAIM_LINES if y != 1127]
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_CLAIM_LINES, after], [], [])
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    attempts = []

    def refuse(pt, f, **kw):
        attempts.append(kw["reason"])
        if len(attempts) == 4:
            state["i"] = 1
            raise TapRefused("lost reply", sent=True)
        raise TapRefused("offline", sent=False)

    ctrl._tap = refuse
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase, ctrl.cursor.substate = "work", "scan"
    for i in range(7):
        assert ctrl.step(frame, 100.0 + 2 * i)
    assert len(attempts) > 4 and ctrl._claims_done == ctrl._claim_attempts == 1
    assert ctrl.active and ctrl.left_overlay is None


def test_event_missions_routine_does_not_count_claim_when_medals_do_not_rise(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    no_change = [(y, x, t) for y, x, t in _EVENT_CLAIM_LINES if t != "CLAIM 100"]
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_TOP_LINES, _EVENT_CLAIM_LINES, no_change], taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.active is False
    assert ctrl.last_result["claimed"] == 0
    assert len([r for _pt, r in taps if r.startswith("battle_menu:claim_event")]) == 1


def _claim_view(y: int | None, medals: int = 1995) -> list[tuple[int, int, str]]:
    """One read of the Missions list with its CLAIM label at `y` (None: claimed out)."""
    card = [(1665, 369, "COMPLETED")] if y is None else [(y - 127, 987, "1/3"), (y, 399, "CLAIM 100")]
    return [(105, 866, f"a {medals}"), (114, 33, "EVENT - HOWLING WOLF"), *card, (2243, 268, "New missions in 15h")]


def _gliding_event(tmp_path: Path, monkeypatch, reads: list, *, shine: bool = False):
    """Each fresh grab is the next read (the last one repeats), its CLAIM button drawn under its label. `shine` changes
    the button's pixels on every grab without moving it."""
    taps: list = []
    ctrl, state, _frame = _event_routine(tmp_path, [_EVENT_TOP_LINES], taps, [])
    seen = {"n": 0, "lines": reads[0]}
    base_lines = ctrl._lines_fn

    def grab():
        lines = reads[min(seen["n"], len(reads) - 1)]
        seen["n"] += 1
        seen["lines"] = lines
        frame = np.full((2560, 1080, 3), _CARD_BGR, dtype=np.uint8)
        for y, x, t in lines:
            if screens.EVENT_CLAIM_LABEL_RE.match(t) and x > 300:
                _draw_event_claim_button(frame, y)
                if shine and seen["n"] % 2:  # its border flares, the fill unchanged
                    border = frame[y - 7 : y + 71, 148:912]
                    border[(border == (169, 39, 113)).all(axis=2)] = (255, 130, 255)
        return frame, None

    ctrl._grab = grab
    ctrl._lines_fn = lambda imgs: [seen["lines"]] if imgs[0].shape[:2] == (2560, 1080) else base_lines(imgs)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase, ctrl.cursor.substate = "work", "scan"
    return ctrl, taps, seen


def _claim_tap_ys(taps: list) -> list[int]:
    return [pt[1] for pt, r in taps if r == "battle_menu:claim_event_mission"]


def _on_button(tap_y: int, label_y: int) -> bool:
    return label_y - 13 + 16 <= tap_y <= label_y + 77 - 16


def test_event_missions_claim_after_a_scroll_waits_for_the_list_to_rest(tmp_path: Path, monkeypatch):
    # Live from 2026-12-12: 25 of 26 claims tapped just after a scroll missed, the list still gliding under them
    top = _EVENT_TOP_LINES
    reads = [top, _claim_view(1601), _claim_view(1300), _claim_view(1154), _claim_view(1154), _claim_view(None, 2005)]
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, reads)
    _run_event(ctrl, None)

    assert [r for _pt, r in taps][0:1] == ["battle_menu:claim_event_mission"]
    ys = _claim_tap_ys(taps)
    assert len(ys) == 1 and _on_button(ys[0], 1154)
    assert ctrl.error is None and ctrl.last_result["claimed"] == 1


def test_event_missions_claim_after_a_claim_waits_out_the_reflow(tmp_path: Path, monkeypatch):
    # The claimed card's next stage slides in: the next CLAIM is read on its way up (1145 -> 906)
    reads = [
        _claim_view(1145), _claim_view(1145),
        _claim_view(1145, 2005), _claim_view(1030, 2005), _claim_view(906, 2005), _claim_view(906, 2005),
        _claim_view(None, 2015),
    ]
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, reads)
    _run_event(ctrl, None)

    ys = _claim_tap_ys(taps)
    assert len(ys) == 2 and _on_button(ys[0], 1145) and _on_button(ys[1], 906)
    assert ctrl.error is None and ctrl.last_result["claimed"] == 2


def test_event_missions_never_taps_a_list_that_never_rests(tmp_path: Path, monkeypatch):
    reads = [_claim_view(y) for y in (900, 1300) * 20]
    ctrl, taps, seen = _gliding_event(tmp_path, monkeypatch, reads)
    for i in range(event._EVT_STILL_CHECKS):
        assert ctrl.step(None, 100.0 + i)
        assert ctrl.phase == "work" and ctrl._failures == 0
    ctrl.step(None, 110.0)

    assert _claim_tap_ys(taps) == [] and ctrl._claim_attempts == 0
    assert ctrl.phase == "return_to_game"
    assert "never held still" in ctrl._abort_reason_after_return
    assert seen["n"] == event._EVT_STILL_CHECKS + 1


def test_event_missions_claims_a_resting_button_whose_pixels_keep_changing(tmp_path: Path, monkeypatch):
    # A shine or pulse on a button that does not move must not stop claiming for good: tapped once the waits are spent
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, [_claim_view(1154)], shine=True)
    for i in range(event._EVT_STILL_CHECKS):
        ctrl.step(None, 100.0 + i)
    assert taps == []
    ctrl.step(None, 110.0)

    ys = _claim_tap_ys(taps)
    assert len(ys) == 1 and _on_button(ys[0], 1154)


def test_event_missions_a_still_claim_costs_one_confirming_read(tmp_path: Path, monkeypatch):
    # The medal count-up wait overlaps it: the second claim goes out on the first read with a steady counter
    reads = [
        _claim_view(1145), _claim_view(1145),
        _claim_view(1145, 2005), _claim_view(1145, 2005),
        _claim_view(None, 2015),
    ]
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, reads)
    ctrl.step(None, 100.0)
    assert taps == [] and ctrl._next_step_at == 100.0 + event._EVT_STILL_SEC
    ctrl.step(None, 101.0)
    assert len(_claim_tap_ys(taps)) == 1
    ctrl.step(None, 103.0)  # verified by the risen counter, which was still moving
    assert ctrl._claims_done == 1 and len(_claim_tap_ys(taps)) == 1
    ctrl.step(None, 104.0)
    assert len(_claim_tap_ys(taps)) == 2


def test_event_missions_one_read_that_loses_the_claim_does_not_end_the_run(tmp_path: Path, monkeypatch):
    # OCR gave "CLAIM 1OO" on the confirming read: with the list's end in view the routine finished, claiming nothing
    lost = [(y, x, "CLAIM 1OO" if t == "CLAIM 100" else t) for y, x, t in _claim_view(1154)]
    good = _claim_view(1154)
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, [good, lost, good, good, _claim_view(None, 2005)])
    _run_event(ctrl, None)
    assert len(_claim_tap_ys(taps)) == 1 and ctrl.last_result["claimed"] == 1

    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, [good, lost] * 20)
    for i in range(event._EVT_STILL_CHECKS + 1):  # one that keeps coming and going is waited on no longer than the bound
        ctrl.step(None, 100.0 + i)
    assert _claim_tap_ys(taps) == [] and ctrl.phase == "return_to_game"


def test_the_free_relic_claim_waits_for_the_track_to_rest(tmp_path: Path, monkeypatch):
    # It follows the scroll to the top like any CLAIM: a track read on its way down is not tapped
    end = [(2243, 268, "New missions in 15h")]
    gliding = [(y - 300 if y < 900 else y, x, t) for y, x, t in _EVENT_RELIC_LINES] + end
    resting = _EVENT_RELIC_LINES + end
    ctrl, taps, _seen = _gliding_event(tmp_path, monkeypatch, [gliding, resting, resting])
    ctrl.step(None, 100.0)
    ctrl.step(None, 101.0)
    assert taps == []
    ctrl.step(None, 102.0)

    assert [r for _pt, r in taps] == ["battle_menu:claim_event_relic"]
    assert 439 <= taps[0][0][1] <= 499


def test_event_missions_routine_scrolls_to_top_when_opened_mid_list(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    mid = [(y, x, t) for y, x, t in _EVENT_CLAIM_LINES if t not in ("CLAIM 100", "COMPLETED")]
    ctrl, state, frame = _event_routine(tmp_path, [mid, _EVENT_TOP_LINES, _EVENT_TOP_LINES + [(2243, 268, "New missions in 15h")]], taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.active is False
    assert ctrl.error is None
    # First swipe drags the list down (finger moves downward) to reach the top
    (sx0, sy0), (sx1, sy1), reason = swipes[0]
    assert "event_top" in reason and sy1 > sy0
    # Swipes stay left of the $14.99 Event Boost price button
    assert all(s[0][0] < 700 and s[1][0] < 700 for s in swipes)


def test_event_missions_drags_start_on_description_text_not_progress_bars(tmp_path: Path, monkeypatch):
    """Live: a drag that starts on a mission progress bar does not scroll the list. Start on description text."""
    taps: list = []
    swipes: list = []
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_TOP_LINES, _EVENT_CLAIM_LINES], taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"
    ctrl.step(frame, 102.0)  # top page: nothing to claim -> scroll down

    assert len(swipes) == 1
    (x0, y0), (x1, y1), _reason = swipes[0]
    # Lowest description line on the top page in the drag band is "Participate in 2 tournaments" (y=2116)
    assert y0 == 2116 + 12 and y1 < y0
    assert x0 == x1 and x0 < 700  # clear of the $14.99 Event Boost button


def test_event_missions_stops_when_a_scroll_does_not_move_the_list(tmp_path: Path, monkeypatch):
    taps: list = []
    swipes: list = []
    ctrl, state, frame = _event_routine(tmp_path, [_EVENT_TOP_LINES], taps, swipes)
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.active is False
    assert ctrl.error is None
    assert len(swipes) == 1  # second identical page means the list is stuck -> stop, no more swipes


def test_detect_event_mission_claims_accepts_medal_icon_read_as_letter():
    """Live OCR reads the medal icon after the reward as a letter: 'CLAIM 20 a'."""
    lines = [(105, 866, "a 2065"), (1500, 987, "3/3"), (1604, 399, "CLAIM 20 a")]
    res = battle_menu.detect_event_mission_claims(lines, (2560, 1080, 3))
    assert len(res["claims"]) == 1


def test_event_missions_waits_for_animated_medal_counter_before_verifying(tmp_path: Path, monkeypatch):
    """The medal counter counts up over ~2s after a claim; a slow counter is not a failed claim."""
    taps: list = []
    swipes: list = []
    no_claim = [(y, x, t) for y, x, t in _EVENT_CLAIM_LINES if t != "CLAIM 100"]
    lagging = list(no_claim)  # still 1995 right after the tap
    risen = [(y, x, ("a 2005" if t == "a 1995" else t)) for y, x, t in no_claim]
    pages = [_EVENT_TOP_LINES, _EVENT_CLAIM_LINES, lagging, lagging, risen]
    ctrl, state, frame = _event_routine(tmp_path, pages, taps, swipes, auto_advance=frozenset({2, 3}))
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "closed" if state["closed"] else "obscured")
    ctrl.start("event_missions", battle_live=True)
    ctrl.phase = "work"

    now = 100.0
    for _ in range(30):
        now += 2.0
        if not ctrl.step(frame, now):
            break

    assert ctrl.active is False
    assert ctrl.last_result["claimed"] == 1


def test_auto_event_missions_toggle_persists_and_runs_on_schedule(tmp_path: Path, monkeypatch):
    app = create_app(config_path=tmp_path / "config.yaml", frame_source=DummyFrames(_battle_frame(menu_open=False)))
    client = app.test_client()
    collector = app.extensions["towerpilot"]["collector"]
    try:
        assert client.get("/api/routines").get_json()["routines"]["auto_claim_event"] is False

        st = client.post("/api/routines", json={"auto_claim_event": True, "event_interval_min": 45}).get_json()
        assert st["routines"]["auto_claim_event"] is True
        assert st["routines"]["event_interval_min"] == 45
        assert "auto_claim_event: true" in (tmp_path / "config.yaml").read_text(encoding="utf-8")

        # Due in a calm live battle -> starts the Event Missions routine as an auto run, then waits the interval
        collector.running = True
        collector.battle_live = True
        started: list[tuple[str, str]] = []
        monkeypatch.setattr(collector._battle_menu, "start", lambda task, **kw: started.append((task, kw.get("trigger"))))
        collector._auto_routine_next_at["event_missions"] = 0.0
        collector._step_auto_routines(1000.0)
        assert started == [("event_missions", "auto")]
        assert collector._auto_routine_next_at["event_missions"] == pytest.approx(1000.0 + 45 * 60)
        assert collector.battle_menu_status()["next_auto_sec"]["event_missions"] is not None

        # Off-battle the countdown stays visible: Event Missions and Battle History also run from Home
        collector.battle_live = False
        assert collector.battle_menu_status()["next_auto_sec"]["event_missions"] is not None
        collector._cfg["routines"]["auto_sync_history"] = True
        assert collector.battle_menu_status()["next_auto_sec"]["history"] is not None
    finally:
        collector.running = False
        app.extensions["towerpilot"]["shutdown"]()


def _reward_reveal_routine(tmp_path: Path, full_frame_lines, taps: list, *, header_lines=(), height: int = 2560):
    def lines_fn(imgs):
        # Full frame: the reveal's text; the header crop: `header_lines`; the return-bar crop: nothing
        img_h = imgs[0].shape[0]
        if img_h == height:
            return [list(full_frame_lines)]
        return [list(header_lines) if img_h == round(140 * height / 2560) else []]

    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (np.zeros((2560, 1080, 3), dtype=np.uint8), None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, f, **kw: taps.append((pt, kw.get("reason", ""))) or {"x": pt[0], "y": pt[1]},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        step_delay_sec=0.0,
        lines_fn=lines_fn,
    )
    routine.start("guild_rewards", battle_live=True)
    routine.phase = "work"
    routine._waiting_dismiss = True  # a Guild chest was just tapped
    return routine


_REVEAL_LINES = [(358, 850, "SKIP"), (1439, 289, "150M COINS"), (1945, 451, "NEXT")]


def test_guild_chest_reward_reveal_is_skipped_on_its_skip_button(tmp_path: Path, monkeypatch):
    # Live 2026-11-30: a Guild chest opened a 4-item reveal (SKIP top right, NEXT, 1/4) and the routine aborted on it
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(tmp_path, _REVEAL_LINES, taps)
    routine.step(np.zeros((2560, 1080, 3), dtype=np.uint8), 100.0)

    assert routine.active is True
    assert len(taps) == 1
    (x, y), reason = taps[0]
    assert reason == "battle_menu:skip_reward_guild_rewards"
    sx, sy, sw, sh = battle_menu.REF_REWARD_SKIP_BUTTON
    assert sx < x < sx + sw and sy < y < sy + sh
    gx, gy, gw, gh = battle_menu.REF_FORBIDDEN_GUILD_STORE
    assert y - 7 > gy + gh  # jitter (5) + drift (2) cannot reach the Guild Store tab fence


def test_reward_reveal_with_spend_text_is_not_tapped(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(tmp_path, [*_REVEAL_LINES, (1600, 300, "BUY $4.99")], taps)
    routine.step(np.zeros((2560, 1080, 3), dtype=np.uint8), 100.0)

    assert taps == []
    assert routine.active is False


def test_reward_reveal_with_spend_text_is_not_tapped_even_with_a_reward_header(tmp_path: Path, monkeypatch):
    # A matching reveal with spend text must not fall back to the fixed dismiss point
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(
        tmp_path, [*_REVEAL_LINES, (2200, 400, "BUY $4.99")], taps, header_lines=[(10, 10, "GUILD REWARDS")]
    )
    routine.step(np.zeros((2560, 1080, 3), dtype=np.uint8), 100.0)

    assert taps == []
    assert routine.active is False


@pytest.mark.parametrize("size", [(1080, 2560), (720, 1707), (540, 1280)])
def test_reward_reveal_skip_point_keeps_jitter_and_drift_off_every_fence(size):
    from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX

    w, h = size
    frame = np.zeros((h, w, 3), dtype=np.uint8)
    pt = battle_menu.BattleMenuRoutine._reward_reveal_skip_point(frame)
    assert pt is not None
    reach = TAP_JITTER_PX + TAP_DRIFT_PX
    sx, sy, sw, sh = detectors.scale_rect(battle_menu.REF_REWARD_SKIP_BUTTON, frame.shape)
    assert sx + reach <= pt[0] <= sx + sw - reach and sy + reach <= pt[1] <= sy + sh - reach
    for raw in (
        battle_menu.REF_FORBIDDEN_STORE,
        battle_menu.REF_FORBIDDEN_EXIT,
        battle_menu.REF_FORBIDDEN_GUILD_LEAVE,
        battle_menu.REF_FORBIDDEN_GUILD_STORE,
    ):
        fx, fy, fw, fh = detectors.scale_rect(raw, frame.shape)
        assert not (fx - reach <= pt[0] <= fx + fw + reach and fy - reach <= pt[1] <= fy + fh + reach)


def test_reward_reveal_ocr_timeout_keeps_the_dismiss_pending_then_skips(tmp_path: Path, monkeypatch):
    import subprocess

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(tmp_path, _REVEAL_LINES, taps)
    real = routine._lines_fn
    fail = {"left": 1}

    def flaky(imgs):
        if imgs[0].shape[0] == 2560 and fail["left"]:
            fail["left"] -= 1
            raise subprocess.TimeoutExpired("winocr-warm", 0)
        return real(imgs)

    routine._lines_fn = flaky
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    routine.step(frame, 100.0)
    assert taps == [] and routine.active is True and routine._waiting_dismiss is True
    routine.step(frame, 101.0)
    assert len(taps) == 1 and taps[0][1] == "battle_menu:skip_reward_guild_rewards"


def test_reward_reveal_ocr_that_keeps_failing_aborts_with_the_ocr_error(tmp_path: Path, monkeypatch):
    import subprocess

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(tmp_path, _REVEAL_LINES, taps)
    real = routine._lines_fn

    def broken(imgs):
        if imgs[0].shape[0] == 2560:
            raise subprocess.TimeoutExpired("winocr-warm", 0)
        return real(imgs)

    routine._lines_fn = broken
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    for i in range(10):
        if not routine.active:
            break
        routine.step(frame, 100.0 + i)
    assert taps == []
    assert routine.active is False
    assert "OCR failed" in (routine.error or "")


def test_reward_reveal_garbled_ocr_reply_keeps_the_dismiss_pending_then_skips(tmp_path: Path, monkeypatch):
    from towerpilot import ocr

    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    taps: list = []
    routine = _reward_reveal_routine(tmp_path, _REVEAL_LINES, taps)
    real = routine._lines_fn
    fail = {"left": 1}

    def garbled(imgs):
        if imgs[0].shape[0] == 2560 and fail["left"]:
            fail["left"] -= 1
            raise ocr.OCRReplyError("Incomplete OCR batch response")
        return real(imgs)

    routine._lines_fn = garbled
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    routine.step(frame, 100.0)
    assert taps == [] and routine.active is True and routine._waiting_dismiss is True
    routine.step(frame, 101.0)
    assert len(taps) == 1


def test_a_garbled_ocr_batch_reply_is_an_ocr_error():
    from towerpilot import ocr

    with pytest.raises(ocr.OCRReplyError):
        ocr._parse_batch_rows(["TP_OCR_IMAGE\t0", "1\t2\tSKIP"], 2)
    with pytest.raises(ocr.OCRReplyError):
        ocr._parse_batch_rows(["TP_OCR_IMAGE\tx"], 1)
    assert issubclass(ocr.OCRReplyError, ValueError)


# --- Weekly Challenge row: reached chests off-screen (live 2026-11-30) -----------------------------------------

_ROW_RIGHT_END = [(196, 803, "completed 7/35"), (447, 130, "15"), (447, 324, "20"), (447, 521, "25"), (447, 718, "30"), (447, 917, "35")]
_ROW_LEFT_END = [(196, 803, "completed 7/35"), (448, 137, "5"), (447, 323, "10"), (447, 521, "15"), (447, 714, "20"), (447, 912, "25")]


def test_visible_milestones_are_reported_and_a_locked_row_gives_no_chest():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    res = battle_menu.detect_daily_missions_claimables(frame, _ROW_RIGHT_END)
    assert res["visible_milestones"] == [15, 20, 25, 30, 35] and res["chest_claims"] == []


def test_the_glowing_reached_chest_is_claimable_once_visible():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    cv2.rectangle(frame, (114, 324), (204, 414), (230, 60, 230), -1)  # chest 5 glows (box centre ~(159, 370))
    res = battle_menu.detect_daily_missions_claimables(frame, _ROW_LEFT_END)
    assert [ms for ms, _ in res["chest_claims"]] == [5]


from towerpilot.routines import daily as daily_mod  # noqa: E402


class _RowRoutine:
    """Just the attributes daily._scroll_chest_row reads and writes."""

    def __init__(self):
        self.swipes = []
        self.cursor = daily_mod.new_cursor()
        self._step_delay_sec = 0.5
        self._next_step_at = 0.0
        self.detail = ""

    def _swipe(self, start, end, frame, **kw):
        self.swipes.append((start, end, kw["reason"]))
        return {"x1": start[0]}


def _found(visible, completed=7):
    return {"visible_milestones": visible, "completed": completed}


def test_a_reached_chest_off_the_left_end_scrolls_the_row_right_once():
    from towerpilot.routines import daily

    rt, frame = _RowRoutine(), np.zeros((2560, 1080, 3), dtype=np.uint8)
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", _found([15, 20, 25, 30, 35]), 100.0) is True
    (start, end, reason), = rt.swipes
    assert start[0] < end[0] and start[1] == end[1] == 465 and reason == "battle_menu:scroll_weekly_1"
    # chest 5 now seen: nothing more to look for
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", _found([5, 10, 15, 20, 25]), 101.0) is False
    assert len(rt.swipes) == 1


def test_a_reached_chest_off_the_right_end_scrolls_left():
    from towerpilot.routines import daily

    rt, frame = _RowRoutine(), np.zeros((2560, 1080, 3), dtype=np.uint8)
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", _found([5, 10, 15, 20, 25], completed=35), 100.0) is True
    (start, end, _r), = rt.swipes
    assert start[0] > end[0]


def test_the_row_scroll_stops_when_nothing_moves_or_the_budget_is_spent():
    from towerpilot.routines import daily

    rt, frame = _RowRoutine(), np.zeros((2560, 1080, 3), dtype=np.uint8)
    row = _found([15, 20, 25, 30, 35])
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", row, 100.0) is True
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", row, 101.0) is False  # the swipe moved nothing: at the end
    rt2 = _RowRoutine()
    rt2.cursor.chest_swipes = daily._MAX_CHEST_SWIPES
    assert daily._scroll_chest_row(rt2, frame, None, "DAILY MISSIONS", row, 100.0) is False
    rt3 = _RowRoutine()
    assert daily._scroll_chest_row(rt3, frame, None, "DAILY MISSIONS", _found([15, 20, 25, 30, 35], completed=4), 100.0) is False  # none reached
    assert daily._scroll_chest_row(rt3, frame, None, "DAILY MISSIONS", _found([]), 100.0) is False  # the row was not read


def test_r1_s3_a_priced_line_in_the_number_band_is_no_milestone_and_gives_no_swipe():
    """Sol r1 S3: "BUY 10 GEMS" in the band read as visible milestone 10 and steered a swipe."""
    from towerpilot.routines import daily

    page = [(196, 803, "completed 7/35"), (447, 300, "BUY 10 GEMS")]
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    res = battle_menu.detect_daily_missions_claimables(frame, page)
    assert res["visible_milestones"] == [] and res["chest_claims"] == []
    rt = _RowRoutine()
    mixed = battle_menu.detect_daily_missions_claimables(frame, _ROW_RIGHT_END + [(470, 600, "BUY 10 GEMS")])
    assert mixed["visible_milestones"] == []  # one stray line in the band: the whole row reads as nothing
    assert daily._scroll_chest_row(rt, frame, None, "DAILY MISSIONS", mixed, 100.0) is False
    assert daily._scroll_chest_row(rt, frame, None, "GUILD", _found([15, 20, 25, 30, 35]), 100.0) is False
    assert rt.swipes == []


def test_r1_s2_a_magenta_strip_along_one_edge_of_the_box_is_not_a_reached_chest():
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    # chest 5's box is (99, 310, 120, 120): a 48px strip down its left edge covers 0.40 of the box, none of its centre
    cv2.rectangle(frame, (99, 310), (146, 429), (230, 60, 230), -1)
    assert battle_menu._unlocked_glow_ratio(frame[310:430, 99:219]) > battle_menu._CHEST_UNLOCKED_GLOW_MIN
    assert battle_menu.detect_daily_missions_claimables(frame, _ROW_LEFT_END)["chest_claims"] == []
    # Sol r2 S2: a 51px strip scores 0.425 of the box and 0.35 of its central half; its far quadrants stay dark
    wide = np.zeros((2560, 1080, 3), dtype=np.uint8)
    cv2.rectangle(wide, (99, 310), (149, 429), (230, 60, 230), -1)
    assert battle_menu.detect_daily_missions_claimables(wide, _ROW_LEFT_END)["chest_claims"] == []


@pytest.mark.parametrize(
    "row,glow,extra",
    [
        (_ROW_LEFT_END, ((114, 324), (204, 414)), (340, 100, "BUY")),  # a price label over chest 5's box
        # Sol r2 S1: chest 5's number at the top of the band (y=390); its box ends at 372, "BUY" sits in the gap
        ([(196, 803, "completed 7/35"), (390, 137, "5"), (390, 323, "10")], ((114, 267), (204, 357)), (377, 100, "BUY")),
    ],
)
def test_r1_s1_text_in_the_chest_box_refuses_a_battle_entry_chest_tap(tmp_path: Path, monkeypatch, row, glow, extra):
    """Sol r1 S1: the row and box text checks only guarded the Home entry."""
    monkeypatch.setattr(detectors, "side_menu_state", lambda f: "obscured")
    frame = np.zeros((2560, 1080, 3), dtype=np.uint8)
    cv2.rectangle(frame, glow[0], glow[1], (230, 60, 230), -1)  # chest 5 glows
    assert [ms for ms, _r in battle_menu.detect_daily_missions_claimables(frame, row)["chest_claims"]] == [5]
    page = row + [extra]
    taps: list = []

    def lines_fn(imgs):
        img_h = imgs[0].shape[0]
        if img_h == 2560:
            return [list(page)]
        return [[(30, 33, "DAILY MISSIONS")] if img_h == round(140) else []]

    routine = battle_menu.BattleMenuRoutine(
        grab_verified_frame=lambda: (frame, None),
        check_foreground=lambda d: (True, "ok"),
        tap=lambda pt, f, **kw: taps.append((pt, kw.get("reason", ""))) or {"x": pt[0], "y": pt[1]},
        swipe=lambda *a, **kw: None,
        log=lambda *a, **kw: None,
        history_store=battle_menu.BattleHistoryStore(tmp_path / "h.json"),
        account_store=loadouts.AccountStore(tmp_path / "a.json"),
        step_delay_sec=0.0,
        lines_fn=lines_fn,
    )
    routine.start("daily_quests", battle_live=True)
    routine.phase = "work"
    routine.step(frame, 100.0)  # the chest's first read: it settles first (Neon N1, PR #154)
    routine.step(frame, 100.0 + daily._CHEST_SETTLE_SEC)  # held still: only the text guard keeps it from a tap
    assert not any("claim_weekly" in r for _pt, r in taps)


def test_merge_fills_missing_coins_from_battle_history():
    """A run_ended whose GAME STATS coin read failed takes the coins from its Battle History match (T10 W265, 12/1)."""
    live_runs = [
        {"event": "run_ended", "ts": datetime(2026, 12, 1, 10, 6).timestamp(), "tier": 10, "wave": 265, "total_coins": None, "total_coins_raw": None,
         "coins_verified": False, "duration_sec": 1524.9, "duration_exact": True, "coins_per_hour": None},
    ]
    hist_runs = [
        {"source": "battle_history", "date": "12/1/2026", "tier": 10, "tournament": False, "wave": 265,
         "total_coins_raw": "18.44B", "total_coins": 18.44e9, "coins_verified": True,
         "coins_per_hour": 43.63e9, "coins_per_hour_fmt": "43.63B", "cells_raw": "0", "cells": 0.0,
         "duration_sec": 1521.5, "duration_exact": True, "profile": ""},
    ]
    merged = run_rules.merge_battle_history_runs(live_runs, hist_runs)
    assert len(merged) == 1
    assert merged[0]["total_coins"] == pytest.approx(18.44e9)
    assert merged[0]["total_coins_raw"] == "18.44B"
    assert merged[0]["coins_verified"] is True
    assert run_rules.summarize_by_tier(merged)[0]["coins_per_hour"] is not None


def test_merge_keeps_live_coins_when_read():
    live_runs = [{"tier": 10, "wave": 265, "total_coins": 18.5e9, "total_coins_raw": "18.50B", "coins_verified": True}]
    hist_runs = [{"tier": 10, "wave": 265, "total_coins": 18.44e9, "total_coins_raw": "18.44B", "coins_verified": True}]
    merged = run_rules.merge_battle_history_runs(live_runs, hist_runs)
    assert merged[0]["total_coins_raw"] == "18.50B"


def test_a_weekly_chest_is_tapped_only_once_it_holds_still():
    # Live 12/09-12/11: the quest claim that reached the milestone unlocked the chest with an animation, and every
    # first tap within 0-2 s of it missed while every retap 2-4 s later opened it
    from types import SimpleNamespace

    from towerpilot.routines import daily

    rt = SimpleNamespace(cursor=daily.new_cursor(), _failures=3, detail="", _next_step_at=0.0)
    rect = (700, 300, 120, 120)
    animating, settled = np.zeros((2560, 1080, 3), np.uint8), np.zeros((2560, 1080, 3), np.uint8)
    animating[300:420, 700:820] = 200  # the box bright mid-animation
    settled[300:420, 700:820] = 60
    assert daily._chest_settled(rt, animating, 30, rect, 1.0) is False  # first read: look again
    assert daily._chest_settled(rt, settled, 30, rect, 1.5) is False  # changed since: look again
    assert rt._next_step_at == 1.5 + daily._CHEST_SETTLE_SEC and rt._failures == 0
    assert daily._chest_settled(rt, settled, 30, rect, 2.0) is True  # the same twice: tap
    # the row moved (the same pixels, another box): not still
    assert daily._chest_settled(rt, settled, 30, rect, 3.0) is False
    assert daily._chest_settled(rt, settled, 30, (710, 300, 120, 120), 3.5) is False


def test_a_weekly_chest_that_never_reads_still_is_tapped_after_the_bounded_wait():
    from types import SimpleNamespace

    from towerpilot.routines import daily

    rt = SimpleNamespace(cursor=daily.new_cursor(), _failures=0, detail="", _next_step_at=0.0)
    rect = (700, 300, 120, 120)
    frames = [np.full((2560, 1080, 3), v, np.uint8) for v in (40, 200)]
    results = [daily._chest_settled(rt, frames[i % 2], 30, rect, float(i)) for i in range(daily._MAX_CHEST_SETTLE_WAITS + 1)]
    assert results == [False] * daily._MAX_CHEST_SETTLE_WAITS + [True]
