"""Shared Modules screen scan geometry, tap fences, ROI diff, and record helpers.

Used by both the off-battle inventory scanner (`scanner.py`) and the in-battle
Modules routine (`routines/modules.py`) so safety bounds and limits live in one place.
"""
from __future__ import annotations

from typing import Any

import numpy as np

from towerpilot import detectors, loadouts, screens
from towerpilot.detectors import REF_H, REF_W
from towerpilot.routines.geometry import _pt_in_rect

# Shared Modules screen scan geometry & limits (1080x2560 reference)
REF_MOD_INV_ROI = (30, 1090, 1020, 1170)
REF_MOD_SLOT_X = (100, 980)
REF_MOD_SLOT_Y = (450, 870)
REF_MOD_INV_X = (40, 1040)
REF_MOD_INV_Y = (1100, 2235)
REF_MOD_SAFE_DISMISS = (540, 140)
REF_MOD_BUY_Y = (310, 420)
REF_MOD_CLOSE_X_MIN = 680
REF_MOD_CLOSE_Y = (130, 900)
MAX_MOD_INV_PAGES = 5
MAX_MOD_INV_TOP_SWIPES = 4
MAX_MOD_INV_TAPS = 50
MOD_INV_STALL_MAD = 2.5


def crop_ref_roi(frame: np.ndarray, ref_rect: tuple[int, int, int, int]) -> np.ndarray:
    """Copy a scaled 1080x2560 reference ROI out of `frame`."""
    x, y, w, h = detectors.scale_rect(ref_rect, frame.shape)
    return frame[y : y + h, x : x + w].copy()


def roi_mad(prev_roi: np.ndarray, curr_roi: np.ndarray) -> float:
    """Mean absolute pixel diff between two ROI snapshots, or 255.0 on shape mismatch/empty."""
    if prev_roi.shape != curr_roi.shape or prev_roi.size == 0:
        return 255.0
    return float(np.mean(np.abs(curr_roi.astype(np.float32) - prev_roi.astype(np.float32))))


def is_forbidden_module_detail(detail: dict[str, Any]) -> bool:
    """True when a parsed module popup contains any forbidden/spend label."""
    if detail.get("forbidden"):
        return True
    for key in ("name", "forbidden_text", "popup_text", "raw_text"):
        val = detail.get(key)
        if isinstance(val, str) and screens.is_forbidden_label(val):
            return True
    return any(isinstance(sub, str) and screens.is_forbidden_label(sub) for sub in detail.get("substats") or ())


def safe_module_slot_point(center: Any, slot: str, frame_shape: tuple[int, ...]) -> tuple[int, int] | None:
    """Resolve an equipped module slot tap point inside the safe slot band, or None."""
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    sx, sy = fw / float(REF_W), fh / float(REF_H)
    if isinstance(center, (tuple, list)) and len(center) == 2:
        cx, cy = int(round(center[0])), int(round(center[1]))
    else:
        rx, ry, rw, rh = detectors.scale_rect(loadouts.REF_MODULE_SLOTS[slot], frame_shape)
        cx, cy = rx + rw // 2, ry + rh // 2
    if (
        int(round(REF_MOD_SLOT_X[0] * sx)) <= cx <= int(round(REF_MOD_SLOT_X[1] * sx))
        and int(round(REF_MOD_SLOT_Y[0] * sy)) <= cy <= int(round(REF_MOD_SLOT_Y[1] * sy))
    ):
        return (cx, cy)
    return None


def in_module_inv_bounds(pt: tuple[int, int], frame_shape: tuple[int, ...]) -> bool:
    """True when `pt` sits inside the safe Modules Inventory tile tap band."""
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    sx, sy = fw / float(REF_W), fh / float(REF_H)
    cx, cy = pt
    return (
        int(round(REF_MOD_INV_X[0] * sx)) <= cx <= int(round(REF_MOD_INV_X[1] * sx))
        and int(round(REF_MOD_INV_Y[0] * sy)) <= cy <= int(round(REF_MOD_INV_Y[1] * sy))
    )


def safe_module_dismiss_point(
    close_center: Any,
    frame_shape: tuple[int, ...],
    *,
    forbidden_rects: tuple[tuple[int, int, int, int], ...] = (),
) -> tuple[int, int]:
    """Safe close-X tap point on a module detail popup, falling back to `REF_MOD_SAFE_DISMISS`."""
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    sx, sy = fw / float(REF_W), fh / float(REF_H)
    if isinstance(close_center, (tuple, list)) and len(close_center) == 2:
        pt = (int(round(close_center[0])), int(round(close_center[1])))
        cx, cy = pt
        in_buy = int(round(REF_MOD_BUY_Y[0] * sy)) <= cy <= int(round(REF_MOD_BUY_Y[1] * sy))
        in_forbidden = any(_pt_in_rect(pt, detectors.scale_rect(r, frame_shape)) for r in forbidden_rects)
        if (
            not in_buy
            and not in_forbidden
            and int(round(REF_MOD_CLOSE_X_MIN * sx)) <= cx < fw
            and int(round(REF_MOD_CLOSE_Y[0] * sy)) <= cy <= int(round(REF_MOD_CLOSE_Y[1] * sy))
        ):
            return pt
    dx, dy = detectors.scale_point(REF_MOD_SAFE_DISMISS, frame_shape)
    return (int(round(dx)), int(round(dy)))


def queue_module_inv_tiles(
    detected: dict[str, Any],
    seen_sigs: list[tuple[str, np.ndarray]],
    max_remaining: int,
) -> list[dict[str, Any]]:
    """Filter detected Epic+ inventory tiles against visual duplicates and the remaining tap budget."""
    queue: list[dict[str, Any]] = []
    for tile in detected.get("tiles") or []:
        if len(queue) >= max_remaining:
            break
        rar = str(tile.get("rarity") or "")
        sig = tile.get("sig")
        if isinstance(sig, np.ndarray) and loadouts.is_duplicate_module_sig(rar, sig, seen_sigs):
            continue
        if isinstance(sig, np.ndarray):
            seen_sigs.append((rar, sig))
        queue.append(tile)
    return queue


def build_module_slot_record(detail: dict[str, Any], slot: str, base: dict[str, Any]) -> dict[str, Any]:
    """Merge a module detail popup with the equipped slot's level/rarity baseline."""
    return {
        "slug": detail.get("slug"),
        "name": detail.get("name"),
        "slot": detail.get("slot") or slot,
        # Slot level (player's slot, read off the Modules screen); modules have no level
        "level": base.get("level") if base.get("level") is not None else detail.get("level"),
        "rarity": detail.get("rarity") or base.get("rarity") or "",
        "substats": list(detail.get("substats") or []),
    }


def build_module_item_record(detail: dict[str, Any], tile_rarity: str = "") -> dict[str, Any]:
    """Build an `AccountStore.record_module_item` payload from a parsed inventory detail popup."""
    return {
        "slug": detail.get("slug"),
        "name": detail.get("name"),
        "slot": detail.get("slot") or "",
        "rarity": detail.get("rarity") or tile_rarity,
        "substats": list(detail.get("substats") or []),
    }
