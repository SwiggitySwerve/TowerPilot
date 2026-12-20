"""Battle History parsing and persistent store."""
from __future__ import annotations

import copy
import json
import re
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from towerpilot import detectors, ocr, run_rules, screens, storage
from towerpilot.routines.constants import _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import ScrollDrag
from towerpilot.routines.vision import _clean_amount

ROOT = Path(__file__).resolve().parents[2]



DEFAULT_HISTORY_PATH = ROOT / "data" / "battle_history.json"
# Pages read per sync: the whole in-game list (about six new rows per swipe), bounded
_MAX_HISTORY_PAGES = 20
_MAX_PAGE_REREADS = 2  # extra reads of a page with a card that did not read in full
_CONFIRM_SCALES = (2.0, 1.5)  # OCR scales a re-sync tries, in turn, to confirm the 1.0 pass of a page
# A card's Coins / Coins/Hour implying a run outside these did not read right: the shortest stored run is 3.5 s (wave 1)
# and the longest about 11 h; a dropped suffix or point is off by a factor of 1000 or 100
_MIN_RUN_SEC = 1.0
_MAX_RUN_SEC = 72.0 * 3600.0

_DATE_RE = re.compile(r"\b(\d{1,2}/\d{1,2}/\d{2,4})\b")

_TIER_RE = re.compile(r"\bTier\s*[:#-]?\s*([0-9IliOo]{1,2})\s*(\+)?", re.IGNORECASE)

# OCR can read a digit as a letter, as for the tier (live 2026-12-01: "Wave 1" read as "Wavel")
_WAVE_RE = re.compile(r"\bWave\s*[:#-]?\s*([\dIlOo][\d,IlOo]{0,6})\b", re.IGNORECASE)
_DIGIT_LOOKALIKES = str.maketrans("IliOo", "11100")

_COINS_RE = re.compile(r"\bCoins\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)

_CPH_RE = re.compile(r"Coins\s*/\s*Hour\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)

_CELLS_RE = re.compile(r"\bCells\s*:\s*([\d,.Oo]+\s*[kKmMbBtTqQsSoOnNdD]?)", re.IGNORECASE)


def history_entry_key(entry: dict[str, Any]) -> tuple[Any, ...]:
    """Stable deduplication key for a Battle History row."""
    return (
        str(entry.get("date") or ""),
        entry.get("tier"),
        bool(entry.get("tournament", False)),
        entry.get("wave"),
        str(entry.get("total_coins_raw") or entry.get("coins_raw") or ""),
    )



def _page_cards(
    lines: list[tuple[int, int, str]], frame_height: int
) -> tuple[float, int, list[tuple[int, int, str]], list[tuple[int, int, int, str]]]:
    """(y scale, body bottom, body lines, cards as (anchor_y, band top, band bottom, joined text)) for one BATTLE
    HISTORY page."""
    sy = frame_height / float(detectors.REF_H)
    row_band = max(45, int(round(135 * sy)))
    min_y = int(round(230 * sy))
    max_y = int(round(2390 * sy))

    body = [(y, x, t.strip()) for y, x, t in lines if min_y <= y <= max_y and t and t.strip()]
    body.sort(key=lambda it: (it[0], it[1]))

    anchors: list[int] = []
    for y, _x, text in body:
        if _TIER_RE.search(text) or _WAVE_RE.search(text):
            if not anchors or (y - anchors[-1]) > int(round(90 * sy)):
                anchors.append(y)

    cards: list[tuple[int, int, int, str]] = []
    for idx, ay in enumerate(anchors):
        next_ay = anchors[idx + 1] if idx + 1 < len(anchors) else max_y
        lo_y = ay - int(round(36 * sy))
        hi_y = min(ay + row_band, next_ay - int(round(30 * sy)))
        cards.append((ay, lo_y, hi_y, " ".join(t for y, _x, t in body if lo_y <= y <= hi_y)))
    return sy, max_y, body, cards


def _parse_card(joined: str) -> dict[str, Any] | None:
    """One card's run record, or None when its date, Tier, Wave or Coins metrics did not read."""
    m_tier = _TIER_RE.search(joined)
    m_wave = _WAVE_RE.search(joined)
    if not m_tier or not m_wave:
        return None

    m_coins = _COINS_RE.search(joined)
    m_cph = _CPH_RE.search(joined)
    if not m_coins or not m_cph:
        return None  # every card shows both; the store keys a run by its coins, so a partial read is a second run

    tier_digits = m_tier.group(1).translate(_DIGIT_LOOKALIKES)
    wave_digits = m_wave.group(1).replace(",", "").translate(_DIGIT_LOOKALIKES)
    if not tier_digits.isdigit() or not wave_digits.isdigit():
        return None
    tier = int(tier_digits)
    tournament = bool(m_tier.group(2))
    wave = int(wave_digits)
    m_date = _DATE_RE.search(joined)
    if not m_date:
        return None  # a run without its date is a different key: stored, it duplicates the dated read of it
    date_str = m_date.group(1)

    m_cells = _CELLS_RE.search(joined)

    coins_raw = _clean_amount(m_coins.group(1)) if m_coins else None
    cph_raw = _clean_amount(m_cph.group(1)) if m_cph else None
    cells_raw = _clean_amount(m_cells.group(1)) if m_cells else None

    coins_val = run_rules.parse_coins(coins_raw)
    cph_val = run_rules.parse_coins(cph_raw)
    cells_val = run_rules.parse_coins(cells_raw)
    if coins_val is None or cph_val is None or (coins_val == 0) != (cph_val == 0):
        return None  # a run with coins earns them at some rate, and one without earns none

    duration_sec: float | None = None
    if coins_val > 0 and cph_val > 0:
        dur = (coins_val / cph_val) * 3600.0
        if not _MIN_RUN_SEC <= dur <= _MAX_RUN_SEC:
            return None  # a misread amount (live 12/7: "18.17T" read without its point, 1101 h of play)
        if dur >= 10.0:
            duration_sec = round(dur, 1)

    return {
        "source": "battle_history",
        "date": date_str,
        "tier": tier,
        "tournament": tournament,
        "wave": wave,
        "total_coins_raw": coins_raw,
        "total_coins": coins_val,
        "coins_verified": coins_val is not None,
        "coins_per_hour": cph_val,
        "coins_per_hour_fmt": cph_raw or (run_rules.format_coins(cph_val) if cph_val else None),
        "cells_raw": cells_raw,
        "cells": cells_val,
        "duration_sec": duration_sec,
        "duration_exact": duration_sec is not None,
        "profile": "Tournament" if tournament else "",
    }


def parse_battle_history_page(
    lines: list[tuple[int, int, str]],
    *,
    frame_height: int = detectors.REF_H,
) -> list[dict[str, Any]]:
    """Parse OCR lines `(y, x, text)` from a BATTLE HISTORY screen into run records.

    Skips cards whose Tier, Wave or Coins metrics did not read (a partly clipped bottom card among them) so
    incomplete rows never pollute deduplication or ledger reconciliation.
    """
    return [run for *_band, run in _page_runs(lines, frame_height)]


def _page_runs(lines: list[tuple[int, int, str]], frame_height: int) -> list[tuple[int, int, int, dict[str, Any]]]:
    """The cards that read in full, as (anchor_y, band top, band bottom, run)."""
    if not lines:
        return []
    _sy, _max_y, _body, cards = _page_cards(lines, frame_height)
    return [(ay, lo, hi, run) for ay, lo, hi, joined in cards if (run := _parse_card(joined)) is not None]


# Mean grey difference of the list's cards between two frames aligned by a shift (live 2026-12-01): 0.6-3.9 at the
# true shift (the cards' art animates), 4.5-10 a pixel off, 9-12 a card (195 px) off, 30-45 for any other shift
_LIST_ALIGNED_MAX = 6.0


_SCROLLBAR_X = (1068, 1079)  # the list's scrollbar (ref px): a light track with a dark thumb (live 2026-12-01)
_SCROLLBAR_Y = (282, 2380)
_CARDS_RIGHT = 1050  # the cards end left of the scrollbar, which moves on its own when the list scrolls


def list_scroll_ends(frame: np.ndarray) -> tuple[bool, bool] | None:
    """(at the top, at the bottom) of the Battle History list, from where its scrollbar thumb touches the track, or
    None when no thumb shows. The list opens wherever it was left (live: at its bottom)."""
    sx, sy = frame.shape[1] / float(detectors.REF_W), frame.shape[0] / float(detectors.REF_H)
    x0, x1 = int(round(_SCROLLBAR_X[0] * sx)), int(round(_SCROLLBAR_X[1] * sx))
    top, bottom = int(round(_SCROLLBAR_Y[0] * sy)), int(round(_SCROLLBAR_Y[1] * sy))
    track = np.median(frame[top:bottom, x0:x1].astype(np.float32).mean(axis=2), axis=1)
    if track.size == 0 or float(track.max() - track.min()) < 40:
        return None
    thumb = np.flatnonzero(track < (float(track.max()) + float(track.min())) / 2)
    edge = max(2, int(round(6 * sy)))
    return bool(thumb[0] <= edge), bool(thumb[-1] >= track.size - 1 - edge)


def _list_grey(frame: np.ndarray) -> np.ndarray:
    """The list's cards in grey (the scrollbar left out: its thumb moves with the list, not with the cards)."""
    sy = frame.shape[0] / float(detectors.REF_H)
    top, bottom = int(round(230 * sy)), int(round(2390 * sy))
    right = int(round(_CARDS_RIGHT * frame.shape[1] / float(detectors.REF_W)))
    return frame[top:bottom, :right].astype(np.float32).mean(axis=2)


def _grey_mismatch(ga: np.ndarray, gb: np.ndarray, shift: int) -> float | None:
    """Mean grey difference between the list rows still in view on both crops when `gb` shows `ga`'s list moved
    `shift` px up (0: not moved), or None for a shift the list cannot make (down, or a whole screen)."""
    if ga.shape != gb.shape or shift > 0 or ga.shape[0] + shift <= 0:
        return None
    return float(np.abs(ga[-shift:] - gb[: ga.shape[0] + shift]).mean())


def _list_moved_by(a: np.ndarray, b: np.ndarray, shift: int) -> bool:
    """Frame `b` shows frame `a`'s history list moved `shift` px up (0: not moved): the cards line up to within their
    animation. A wrong shift, even by one card, misaligns their text."""
    mismatch = _grey_mismatch(_list_grey(a), _list_grey(b), shift)
    return mismatch is not None and mismatch <= _LIST_ALIGNED_MAX


def list_held_still(previous: np.ndarray, fresh: np.ndarray) -> bool:
    return _list_moved_by(previous, fresh, 0)


def history_page_unreadable(
    lines: list[tuple[int, int, str]], *, frame_height: int = detectors.REF_H
) -> tuple[int, list[int]]:
    """(count of cards above the bottom band, y of each one in it) that are on the page but did not read in full: a
    card whose metrics did not read, a date with no Tier / Wave line beside it, or a Coins line outside every card.
    The bottom card may be clipped by the list edge (the next page shows it whole), so it is reported apart. A Coins
    line alone at the very top is the card above, its date and Tier cut off by the list edge after a scroll (the page
    before read it); so is a card at the very top without its date."""
    if not lines:
        return 0, []
    sy, max_y, body, cards = _page_cards(lines, frame_height)
    bottom = max_y - int(round(200 * sy))
    clipped_top = int(round(340 * sy))  # the first card's Coins line sits near 403
    date_hidden = int(round(320 * sy))  # above this a card's date can be under the list's top edge (first card: 327)
    near = int(round(60 * sy))
    misses = [
        ay for ay, _lo, _hi, joined in cards
        if _parse_card(joined) is None and not (ay < date_hidden and not _DATE_RE.search(joined))
    ]
    for y, _x, text in body:
        if _DATE_RE.search(text) and not any(abs(y - ay) <= near for ay, *_rest in cards):
            misses.append(y)
        elif (
            y >= clipped_top
            and (_COINS_RE.search(text) or _CPH_RE.search(text))
            and not any(lo <= y <= hi for _ay, lo, hi, _j in cards)
        ):
            misses.append(y)
    return sum(1 for y in misses if y < bottom), sorted(y for y in misses if y >= bottom)



class BattleHistoryStore:
    """Thread-safe atomic JSON store for authoritative in-game Battle History runs."""

    def __init__(self, path: Path = DEFAULT_HISTORY_PATH) -> None:
        self._path = path
        self._lock = threading.RLock()

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {"version": 1, "synced_at": None, "runs": []}

    def _read_unlocked(self) -> dict[str, Any]:
        """The stored runs; a missing file is empty. A file that exists but is not a run store raises
        HistoryStoreUnreadable, so a write never overwrites a store it could not read."""
        if not self._path.is_file():
            return self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8-sig"))
        except Exception as exc:
            raise HistoryStoreUnreadable(f"{self._path.name} did not parse ({exc})") from exc
        if not isinstance(raw, dict) or not isinstance(raw.get("runs"), list):
            raise HistoryStoreUnreadable(f"{self._path.name} is not a run store")
        return {"version": 1, "synced_at": raw.get("synced_at"), "runs": list(raw["runs"])}

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        storage.atomic_write_json(self._path, data, prefix=".history_", indent=2, sort_keys=False)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            try:
                return copy.deepcopy(self._read_unlocked())
            except HistoryStoreUnreadable:
                return self._empty()

    def merge_runs(self, new_runs: list[dict[str, Any]], *, synced_at: float | None = None) -> dict[str, int]:
        """Merge newly scraped Battle History entries, preserving newest-first order."""
        with self._lock:
            data = self._read_unlocked()
            existing: list[dict[str, Any]] = data["runs"]
            by_key: dict[tuple[Any, ...], dict[str, Any]] = {
                history_entry_key(r): dict(r) for r in existing
            }
            ordered_keys: list[tuple[Any, ...]] = []
            added = 0
            updated = 0

            for item in new_runs:
                if not isinstance(item, dict):
                    continue
                if not _has_coins(item):
                    continue
                k = history_entry_key(item)
                if k not in by_key:
                    added += 1
                    by_key[k] = dict(item)
                else:
                    merged = dict(by_key[k])
                    changed = False
                    for fld, val in item.items():
                        if val is not None and merged.get(fld) != val:
                            merged[fld] = val
                            changed = True
                    if changed:
                        updated += 1
                    by_key[k] = merged
                if k not in ordered_keys:
                    ordered_keys.append(k)

            for r in existing:
                k = history_entry_key(r)
                if k not in ordered_keys:
                    ordered_keys.append(k)

            data["runs"] = _retained([by_key[k] for k in ordered_keys])
            data["synced_at"] = round(synced_at if synced_at is not None else time.time(), 3)
            self._write_unlocked(data)
            return {"added": added, "updated": updated, "total": len(data["runs"])}

    def replace_runs(self, runs: list[dict[str, Any]], *, synced_at: float | None = None) -> dict[str, int]:
        """Re-sync: for every day after the oldest one the game lists, the store becomes exactly the game's list
        (`runs` newest first). The game keeps only its latest runs, so stored runs from that oldest day (it may list
        only part of it) and before are kept. The file is first copied byte for byte to `.bak`; if that copy fails
        (HistoryBackupError) nothing is replaced. The write itself is atomic."""
        with self._lock:
            stored = self._read_unlocked()["runs"]
            before = {history_entry_key(r) for r in stored}
            if self._path.is_file():
                try:
                    shutil.copy2(self._path, self._path.with_name(self._path.name + ".bak"))
                except OSError as exc:
                    raise HistoryBackupError(str(exc)) from exc
            listed = [dict(r) for r in runs if isinstance(r, dict) and _has_coins(r)]
            listed_keys = {history_entry_key(r) for r in listed}
            dated = [run_rules.date_sort_key(r.get("date")) for r in listed if r.get("date")]
            oldest = min(dated) if dated else None
            # An undated stored run sorts as oldest and is kept: its stats alone cannot show it is a listed run
            aged_out = [
                dict(r) for r in stored
                if history_entry_key(r) not in listed_keys and (oldest is None or run_rules.date_sort_key(r.get("date")) <= oldest)
            ]
            kept = _retained(listed + aged_out)
            after = {history_entry_key(r) for r in kept}
            data = {"version": 1, "synced_at": round(synced_at if synced_at is not None else time.time(), 3), "runs": kept}
            self._write_unlocked(data)
            return {"added": len(after - before), "removed": len(before - after), "total": len(kept)}


class HistoryBackupError(OSError):
    """The re-sync backup could not be written; the store was not touched."""


class HistoryStoreUnreadable(ValueError):
    """The store file exists but did not parse as a run store; nothing was written over it."""


class HistorySyncError(RuntimeError):
    """The sync read the game but could not store it; the message names the stage. The store is unchanged."""


_MAX_STORED_RUNS = 100


def _has_coins(run: dict[str, Any]) -> bool:
    return run.get("total_coins") is not None or run.get("coins_per_hour") is not None


def _retained(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Newest date first (stable: same-day rows keep their newest-first order), capped."""
    return sorted(runs, key=lambda r: run_rules.date_sort_key(r.get("date")), reverse=True)[:_MAX_STORED_RUNS]


@dataclass
class HistoryCursor:
    """resync: replace the store with the game's list (only when the whole list was read, gap-free).
    complete: the list stopped moving after real swipes (its end); gap: a page shared no row with the one before it;
    swipe_refused: a scroll was never sent, so the read is partial."""

    resync: bool = False
    prev_rows: dict[tuple[Any, ...], int | None] = field(default_factory=dict)  # last read: key -> card y (None: repeated)
    stalls: int = 0
    complete: bool = False
    gap: bool = False
    swipe_refused: bool = False
    rereads: int = 0
    unreadable: bool = False  # a card stayed unreadable after the page's re-reads
    # y of each bottom card that did not read, moved with the list on each scroll; it stays until a read shows a
    # whole card there
    tail_misses: list[int] = field(default_factory=list)
    prev_frame: np.ndarray | None = None  # the last read's frame: the list's pixels confirm OCR's move
    # Reading starts at the list's top: it opens wherever it was left (live: its bottom)
    top_done: bool = False
    top_seen: bool = False  # the scrollbar showed the top before reading began
    top_swipes: int = 0
    top_stills: int = 0
    top_frame: np.ndarray | None = None
    end_seen: bool = False  # the scrollbar showed the bottom on the read that ended the list


def new_cursor() -> HistoryCursor:
    return HistoryCursor()


def complete_sync(store: BattleHistoryStore, cur: HistoryCursor, scanned: list[dict[str, Any]]) -> tuple[dict[str, Any], str]:
    """Store what the scan read (top of the list first) and say how. A re-sync replaces the store only after a whole,
    gap-free, fully readable read from the list's top to its bottom with its backup written; a partial read merges. A
    store that could not be read, backed up or written raises HistorySyncError naming the stage; the store is left as
    it was."""
    # The game lists newest first (live 2026-12-01: 11/23 at the bottom, older runs aged out); the dates decide when
    # they differ, so the store is newest first either way
    dated = [run_rules.date_sort_key(r.get("date")) for r in scanned if r.get("date")]
    runs = list(reversed(scanned)) if dated and dated[0] < dated[-1] else list(scanned)
    if cur.swipe_refused:
        read = "a scroll was refused"
    elif not cur.top_seen:
        read = "list top not confirmed"
    elif cur.gap:
        read = "gap in the list"
    elif cur.unreadable:
        read = "a row did not read"
    elif not cur.complete:
        read = "list end not reached"
    elif not cur.end_seen:
        read = "list end not confirmed"
    else:
        read = "whole list"
    replace = cur.resync and read == "whole list" and bool(runs)
    try:
        stats = store.replace_runs(runs) if replace else store.merge_runs(runs)
    except (OSError, HistoryStoreUnreadable) as exc:
        if isinstance(exc, HistoryBackupError):
            stage = "backup failed"
        elif isinstance(exc, HistoryStoreUnreadable):
            stage = "store unreadable"
        else:
            stage = "store write failed"
        raise HistorySyncError(
            f"Battle History {'re-sync' if replace else 'sync'} aborted: {stage} ({exc}); store unchanged"
        ) from exc
    if replace:
        summary = (
            f"Battle History re-synced from the game ({stats['total']} runs, {stats['added']} new, "
            f"{stats['removed']} dropped)"
        )
        return {**stats, "read": read}, summary
    note = f"; re-sync skipped: {read}" if cur.resync else ("" if read == "whole list" else f"; {read}")
    return {**stats, "read": read}, f"Battle History synced ({stats['added']} new, {stats['total']} total runs){note}"


def _keys_at(rt: WorkerContext, fresh: np.ndarray, scale: float) -> list[tuple[Any, ...]] | None:
    """The page's run keys read by OCR at `scale`, or None when that pass failed (a large frame scaled up can pass the
    OCR engine's image size limit)."""
    try:
        lines = rt._read_lines(fresh, scale=scale)
    except ocr.ERRORS:
        return None
    return [history_entry_key(r) for r in parse_battle_history_page(lines, frame_height=fresh.shape[0])]


def _top_drag(frame: np.ndarray) -> ScrollDrag:
    sx, sy = frame.shape[1] / detectors.REF_W, frame.shape[0] / detectors.REF_H
    x = round(540 * sx)
    return ScrollDrag("history", (x, round(720 * sy)), (x, round(1920 * sy)), 550, _MAX_HISTORY_PAGES)


def restore_drag(frame: np.ndarray, lines: list[tuple[int, int, str]]) -> ScrollDrag | None:
    ends = list_scroll_ends(frame)
    if ends is not None and ends[0]:
        return None
    if not any(_TIER_RE.search(t) or _WAVE_RE.search(t) for _, _, t in lines):
        return None
    return _top_drag(frame)


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    hdr = rt._read_header(fresh)
    bar = rt._read_return_bar(fresh)
    if screens.identify_rail_overlay(hdr, bar) != "history":
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_wrong_screen("BATTLE HISTORY", hdr)
        rt._next_step_at = now + rt._step_delay_sec
        return True
    cur: HistoryCursor = rt.cursor
    sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
    if not cur.top_done:
        # Scroll to the top first, until the scrollbar shows it; with no scrollbar to read, until the list stops moving
        # (unconfirmed: a re-sync then merges)
        ends = list_scroll_ends(fresh)
        still = cur.top_frame is not None and list_held_still(cur.top_frame, fresh)
        cur.top_stills = cur.top_stills + 1 if still else 0
        if (ends is not None and ends[0]) or cur.top_stills >= 2 or cur.top_swipes >= _MAX_HISTORY_PAGES:
            cur.top_done, cur.top_seen = True, ends is not None and ends[0]
        else:
            drag = _top_drag(fresh)
            sent = rt._swipe(
                drag.start, drag.end, fresh, duration_ms=drag.duration_ms,
                reason=f"battle_menu:history_to_top_{cur.top_swipes + 1}",
                input_display=disp,
            )
            if sent is None:
                cur.swipe_refused = True
                rt.phase = "return_to_game"
                rt._next_step_at = now + 0.4
                return True
            cur.top_swipes += 1
            cur.top_frame = fresh
            rt.detail = "Scrolling Battle History to the top"
            rt._next_step_at = now + rt._step_delay_sec
            return True
    lines = rt._read_lines(fresh, scale=1.0)
    interior_bad, bottom_misses = history_page_unreadable(lines, frame_height=fresh.shape[0])
    page_runs = _page_runs(lines, fresh.shape[0])
    parsed = [run for *_band, run in page_runs]
    # A re-sync drops stored runs the read does not show, so one misread must not stand: an OCR pass at another scale
    # has to read the same runs, in the same order (one scale can miss a card another reads, so two are tried)
    keys = [history_entry_key(r) for r in parsed]
    passes_differ = cur.resync and not any(_keys_at(rt, fresh, s) == keys for s in _CONFIRM_SCALES)
    if interior_bad or not parsed or passes_differ:
        # A card on the page did not read in full or the two passes disagree, or no row read at all: read this page
        # again, then note it
        if cur.rereads < _MAX_PAGE_REREADS:
            cur.rereads += 1
            rt._next_step_at = now + rt._step_delay_sec
            return True
        cur.unreadable = True
    cur.rereads = 0
    new_on_page = 0
    for item, k in zip(parsed, keys):
        if k not in rt._seen_keys:
            rt._seen_keys.add(k)
            rt._accumulated_runs.append(item)
            new_on_page += 1
    if rt._page > 0 and keys and not (set(keys) & cur.prev_rows.keys()):
        cur.gap = True  # the swipe moved past rows this read never saw
    # Each row's y, or None for a key the page shows more than once (same day, wave and coins): no place to match on
    rows: dict[tuple[Any, ...], int | None] = {}
    for k, (ay, *_rest) in zip(keys, page_runs):
        rows[k] = None if k in rows else ay
    if cur.tail_misses:
        # A pending miss moves with the list and clears only where this read shows a whole card. The move must be
        # certain: at least two rows shown once on both reads moved alike (a repeated run can match its copy, a row
        # can misread), and the list's pixels must show that very move (the list only scrolls up). Otherwise the miss
        # cannot be placed: the read is not whole.
        moves = sorted(
            ay - prev for k, ay in rows.items() if ay is not None and (prev := cur.prev_rows.get(k)) is not None
        )
        near, jitter = int(round(60 * sy)), int(round(12 * sy))  # rows' agreement; OCR's own y wobble
        shift: int | None = None
        if len(moves) >= 2 and moves[-1] - moves[0] <= near and cur.prev_frame is not None:
            est = moves[len(moves) // 2]
            ga, gb = _list_grey(cur.prev_frame), _list_grey(fresh)  # once, then each shift is a slice
            fits = [
                (m, s) for s in range(est - jitter, min(est + jitter, 0) + 1)
                if (m := _grey_mismatch(ga, gb, s)) is not None
            ]
            best = min(fits, default=None)
            shift = best[1] if best is not None and best[0] <= _LIST_ALIGNED_MAX else None
        if shift is not None:
            cur.tail_misses = [
                y + shift for y in cur.tail_misses
                if not any(lo <= y + shift <= hi for _ay, lo, hi, _run in page_runs)
            ]
        else:
            cur.unreadable = True
            cur.tail_misses = []
    cur.tail_misses = sorted(set(cur.tail_misses) | set(bottom_misses))
    if keys:
        cur.prev_rows = rows
        cur.prev_frame = fresh
    rt._page += 1
    rt._failures = 0
    rt.detail = f"Battle History page {rt._page} ({len(rt._accumulated_runs)} runs)"
    if rt._page > 1 and keys and new_on_page == 0:
        # Rows read, none new: the end of the list, or a swipe that did not take. Two in a row is the end. A read
        # with no rows is no evidence either way (it stopped the scan above as unreadable).
        cur.stalls += 1
        if cur.stalls >= 2:
            cur.complete = True
            ends = list_scroll_ends(fresh)
            cur.end_seen = ends is not None and ends[1]  # not a swipe that failed twice mid-list
            if cur.tail_misses:
                cur.unreadable = True  # the list's last card, which no later page shows, did not read
    else:
        cur.stalls = 0
    if not cur.complete and parsed and rt._page < _MAX_HISTORY_PAGES:
        # A slow drag, so the list moves with the finger: a fast swipe flung it past a whole page (live 2026-12-01),
        # leaving no row in common with the page before
        sent = rt._swipe(
            (int(round(540 * sx)), int(round(1800 * sy))),
            (int(round(540 * sx)), int(round(900 * sy))),
            fresh,
            duration_ms=1200,
            reason=f"battle_menu:scroll_history_{rt._page}",
            input_display=disp,
        )
        if sent is not None:
            rt._next_step_at = now + rt._step_delay_sec
            return True
        cur.swipe_refused = True  # an unchanged next page would prove nothing: stop with a partial read
    rt.phase = "return_to_game"
    rt._next_step_at = now + 0.4
    return True
