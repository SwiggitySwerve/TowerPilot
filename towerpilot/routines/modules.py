"""Modules scan worker: equipped slots plus Epic+ inventory tiles, with its safety fences."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import numpy as np

from towerpilot import detectors, loadouts, screens
from towerpilot.routines.constants import _MAX_FAILURES
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.geometry import REF_FORBIDDEN_EXIT, REF_FORBIDDEN_STORE, _pt_in_rect

_MOD_STEP_DELAY_SEC = 0.55
_MAX_MOD_INV_PAGES = 5
_MAX_MOD_INV_TOP_SWIPES = 4
_MAX_MOD_INV_TAPS = 50
_MOD_INV_STALL_MAD = 2.5

# Module scan safety fences (1080x2560 reference)
_REF_MOD_SLOT_X = (100, 980)
_REF_MOD_SLOT_Y = (450, 870)
_REF_MOD_INV_X = (40, 1040)
_REF_MOD_INV_Y = (1100, 2235)
_REF_MOD_INV_ROI = (30, 1090, 1020, 1170)
_REF_MOD_SAFE_DISMISS = (540, 140)
_REF_MOD_BUY_Y = (310, 420)
_REF_MOD_CLOSE_X_MIN = 680
_REF_MOD_CLOSE_Y = (130, 900)


def _is_forbidden_module_detail(detail: dict[str, Any]) -> bool:
    if detail.get("forbidden"):
        return True
    for key in ("name", "forbidden_text", "popup_text", "raw_text"):
        val = detail.get(key)
        if isinstance(val, str) and screens.is_forbidden_label(val):
            return True
    for sub in detail.get("substats") or ():
        if isinstance(sub, str) and screens.is_forbidden_label(sub):
            return True
    return False


def _safe_mod_dismiss_pt(close_center: Any, frame_shape: tuple[int, ...]) -> tuple[int, int]:
    fh, fw = int(frame_shape[0]), int(frame_shape[1])
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)
    if isinstance(close_center, (tuple, list)) and len(close_center) == 2:
        cx, cy = int(round(close_center[0])), int(round(close_center[1]))
        in_buy = int(round(_REF_MOD_BUY_Y[0] * sy)) <= cy <= int(round(_REF_MOD_BUY_Y[1] * sy))
        in_exit = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_EXIT, frame_shape))
        in_store = _pt_in_rect((cx, cy), detectors.scale_rect(REF_FORBIDDEN_STORE, frame_shape))
        if (
            not in_buy
            and not in_exit
            and not in_store
            and int(round(_REF_MOD_CLOSE_X_MIN * sx)) <= cx < fw
            and int(round(_REF_MOD_CLOSE_Y[0] * sy)) <= cy <= int(round(_REF_MOD_CLOSE_Y[1] * sy))
        ):
            return (cx, cy)
    dx, dy = detectors.scale_point(_REF_MOD_SAFE_DISMISS, frame_shape)
    return (int(round(dx)), int(round(dy)))


@dataclass
class ModuleCursor:
    """Modules scan position; engine.start() gives each run a fresh one."""

    substate: str = "init"
    preset: str | None = None
    slots: dict[str, dict[str, Any]] = field(default_factory=dict)
    slot_idx: int = 0
    current_slot: str | None = None
    current_base: dict[str, Any] = field(default_factory=dict)
    inv_page: int = 0
    inv_top_swipes: int = 0
    inv_queue: list[dict[str, Any]] = field(default_factory=list)
    inv_taps: int = 0
    inv_has_lower: bool = False
    inv_prev_roi: np.ndarray | None = None
    seen_sigs: list[tuple[str, np.ndarray]] = field(default_factory=list)
    current_tile: dict[str, Any] | None = None


def new_cursor() -> ModuleCursor:
    return ModuleCursor()


def _mod_inv_roi(rt: WorkerContext, frame: np.ndarray) -> np.ndarray:
    x, y, w, h = detectors.scale_rect(_REF_MOD_INV_ROI, frame.shape)
    return frame[y : y + h, x : x + w].copy()


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    """Walk all 4 main equipped module slots + Epic+ inventory tiles (ignoring Rare/Common)."""
    parse_eq = rt._parse_modules_fn or loadouts.parse_modules_equipped
    parse_det = rt._parse_detail_fn or loadouts.parse_module_detail
    detect_inv = rt._detect_mod_inv_fn or loadouts.detect_module_inventory_tiles
    delay = min(rt._step_delay_sec, _MOD_STEP_DELAY_SEC)
    fh, fw = fresh.shape[:2]
    sx, sy = fw / float(detectors.REF_W), fh / float(detectors.REF_H)

    # 1) Initial screen verify + read 4 outer equipped slots
    if rt.cursor.substate == "init":
        hdr = rt._read_header(fresh)
        if "MODULE" not in hdr:
            rt._failures += 1
            if rt._failures >= _MAX_FAILURES:
                return rt._abort_wrong_screen("MODULES", hdr)
            rt._next_step_at = now + rt._step_delay_sec
            return True
        obs = parse_eq(fresh)
        rt.cursor.preset = obs.get("active_preset")
        rt.cursor.slots = dict(obs.get("slots") or {})
        rt.cursor.slot_idx = 0
        rt._failures = 0
        for slot_key, entry in rt.cursor.slots.items():
            if not isinstance(entry, dict):
                continue
            if entry.get("level") is None and not entry.get("rarity") and not entry.get("slug"):
                continue
            rt._account_store.record_module_slot(
                rt.cursor.preset,
                slot_key,
                {
                    "slug": entry.get("slug"),
                    "name": entry.get("name"),
                    "level": entry.get("level"),
                    "rarity": entry.get("rarity") or "",
                },
            )
        rt.cursor.substate = "tap_slot"

    # 2) Tap each of the 4 main equipped slots to read exact module name & substats
    if rt.cursor.substate == "tap_slot":
        if rt.cursor.slot_idx >= len(loadouts.MODULE_SLOT_ORDER):
            rt.cursor.inv_top_swipes = 0
            rt.cursor.inv_prev_roi = None
            rt.cursor.substate = "scroll_inv_top"
        else:
            slot = loadouts.MODULE_SLOT_ORDER[rt.cursor.slot_idx]
            slot_info = dict(rt.cursor.slots.get(slot) or {})
            center = slot_info.get("center")
            if isinstance(center, (tuple, list)) and len(center) == 2:
                cx, cy = int(round(center[0])), int(round(center[1]))
            else:
                rx, ry, rw, rh = detectors.scale_rect(loadouts.REF_MODULE_SLOTS[slot], fresh.shape)
                cx, cy = rx + rw // 2, ry + rh // 2
            if not (
                int(round(_REF_MOD_SLOT_X[0] * sx)) <= cx <= int(round(_REF_MOD_SLOT_X[1] * sx))
                and int(round(_REF_MOD_SLOT_Y[0] * sy)) <= cy <= int(round(_REF_MOD_SLOT_Y[1] * sy))
            ):
                rt.cursor.slot_idx += 1
                return True
            res = rt._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_slot_{slot}", input_display=disp)
            if res is None and not rt._tap_maybe_sent:  # a lost reply may still have opened its popup: read it
                return rt.active
            rt.cursor.current_slot = slot
            rt.cursor.current_base = slot_info
            rt.cursor.substate = "read_slot_detail"
            rt.detail = f"Reading equipped {slot.title()} ({rt.cursor.slot_idx + 1}/4)"
            rt._next_step_at = now + delay
            return True

    # 3) Read opened equipped-slot detail popup & dismiss safely
    if rt.cursor.substate == "read_slot_detail":
        slot = rt.cursor.current_slot or loadouts.MODULE_SLOT_ORDER[min(rt.cursor.slot_idx, 3)]
        detail = parse_det(fresh)
        if detail is not None:
            if _is_forbidden_module_detail(detail):
                return rt._abort("forbidden prompt detected on module popup")
            if detail.get("slug"):
                merged = {
                    "slug": detail.get("slug"),
                    "name": detail.get("name"),
                    "slot": detail.get("slot") or slot,
                    # Slot level (player's slot, read off the Modules screen); modules have no level
                    "level": rt.cursor.current_base.get("level") if rt.cursor.current_base.get("level") is not None else detail.get("level"),
                    "rarity": detail.get("rarity") or rt.cursor.current_base.get("rarity") or "",
                    "substats": list(detail.get("substats") or []),
                }
                rt._account_store.record_module_slot(rt.cursor.preset, slot, merged)
                rt._seen_items.add(str(merged["slug"]))
            else:
                rt._log(
                    f"Equipped module slot '{slot}' did not match catalog",
                    event="module_slot_unmatched",
                    slot=slot,
                    popup_text=str(detail.get("popup_text") or "")[:240],
                )
            pt = _safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
            if rt._safe_tap(pt, fresh, reason=f"battle_menu:mod_close_{slot}", input_display=disp) is None:
                return rt.active
            rt.cursor.slot_idx += 1
            rt.cursor.substate = "verify_slot_closed"
            rt._failures = 0
            rt._next_step_at = now + delay
            return True
        hdr = rt._read_header(fresh)
        if "MODULE" in hdr:
            rt.cursor.slot_idx += 1
            rt.cursor.substate = "tap_slot"
            rt._failures = 0
            rt._next_step_at = now + 0.25
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return(f"could not read module detail for {slot}")
        rt._next_step_at = now + delay
        return True

    if rt.cursor.substate == "verify_slot_closed":
        detail = parse_det(fresh)
        if detail is None and "MODULE" in rt._read_header(fresh):
            rt._failures = 0
            if rt._cancelling:
                rt.phase = "return_to_game"
                rt._next_step_at = now + 0.2
                return True
            rt.cursor.substate = "tap_slot"
            rt._next_step_at = now + 0.2
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return("module detail popup did not close")
        if detail is not None:
            if _is_forbidden_module_detail(detail):
                return rt._abort("forbidden prompt detected on module popup")
            pt = _safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
            rt._safe_tap(pt, fresh, reason="battle_menu:mod_close_retry", input_display=disp)
        rt._next_step_at = now + delay
        return rt.active

    # 3b) Scroll Modules Inventory back to top (game persists last scroll offset across opens)
    if rt.cursor.substate == "scroll_inv_top":
        inv_roi = _mod_inv_roi(rt, fresh)
        at_top = False
        if rt.cursor.inv_top_swipes > 0 and rt.cursor.inv_prev_roi is not None:
            if inv_roi.shape == rt.cursor.inv_prev_roi.shape and inv_roi.size > 0:
                mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - rt.cursor.inv_prev_roi.astype(np.float32))))
                if mad < _MOD_INV_STALL_MAD:
                    at_top = True
        if at_top or rt.cursor.inv_top_swipes >= _MAX_MOD_INV_TOP_SWIPES:
            rt.cursor.inv_prev_roi = None
            rt.cursor.substate = "scan_inv_page"
        else:
            rt.cursor.inv_prev_roi = inv_roi
            rt.cursor.inv_top_swipes += 1
            rt._swipe(
                (int(round(540 * sx)), int(round(1240 * sy))),
                (int(round(540 * sx)), int(round(2060 * sy))),
                fresh,
                duration_ms=480,
                reason=f"battle_menu:scroll_mod_inv_top_{rt.cursor.inv_top_swipes}",
                input_display=disp,
            )
            rt.detail = "Scrolling Modules inventory to top"
            rt._next_step_at = now + 0.6
            return True

    # 4) Scan visible Epic+ inventory tiles (skip Rare/Common & visual dupes)
    if rt.cursor.substate == "scan_inv_page":
        inv_roi = _mod_inv_roi(rt, fresh)
        if rt.cursor.inv_page > 0 and rt.cursor.inv_prev_roi is not None:
            if inv_roi.shape == rt.cursor.inv_prev_roi.shape and inv_roi.size > 0:
                mad = float(np.mean(np.abs(inv_roi.astype(np.float32) - rt.cursor.inv_prev_roi.astype(np.float32))))
                if mad < _MOD_INV_STALL_MAD:
                    rt.phase = "return_to_game"
                    rt._next_step_at = now + 0.4
                    return True
        rt.cursor.inv_prev_roi = inv_roi

        detected = detect_inv(fresh)
        rt.cursor.inv_has_lower = bool(detected.get("has_lower_tier"))
        queue: list[dict[str, Any]] = []
        for tile in detected.get("tiles") or []:
            if rt.cursor.inv_taps + len(queue) >= _MAX_MOD_INV_TAPS:
                break
            rar = str(tile.get("rarity") or "")
            sig = tile.get("sig")
            if isinstance(sig, np.ndarray) and loadouts.is_duplicate_module_sig(rar, sig, rt.cursor.seen_sigs):
                continue
            if isinstance(sig, np.ndarray):
                rt.cursor.seen_sigs.append((rar, sig))
            queue.append(tile)
        rt.cursor.inv_queue = queue
        if queue:
            rt.cursor.substate = "tap_inv_tile"
        else:
            return _advance_mod_inv_page(rt, fresh, disp, now)

    # 5) Tap queued Epic+ inventory tile -> read detail -> record unique module -> dismiss
    if rt.cursor.substate == "tap_inv_tile":
        if not rt.cursor.inv_queue or rt.cursor.inv_taps >= _MAX_MOD_INV_TAPS:
            return _advance_mod_inv_page(rt, fresh, disp, now)
        tile = rt.cursor.inv_queue.pop(0)
        cx, cy = int(round(tile["center"][0])), int(round(tile["center"][1]))
        if not (
            int(round(_REF_MOD_INV_X[0] * sx)) <= cx <= int(round(_REF_MOD_INV_X[1] * sx))
            and int(round(_REF_MOD_INV_Y[0] * sy)) <= cy <= int(round(_REF_MOD_INV_Y[1] * sy))
        ):
            rt._next_step_at = now + 0.1
            return True
        res = rt._safe_tap((cx, cy), fresh, reason=f"battle_menu:mod_inv_{rt.cursor.inv_taps}", input_display=disp)
        if res is None and not rt._tap_maybe_sent:  # a lost reply may still have opened its popup: read it
            return rt.active
        rt.cursor.inv_taps += 1
        rt.cursor.current_tile = tile
        rt.cursor.substate = "read_inv_detail"
        rt.detail = f"Inspecting Epic+ inventory ({len(rt._seen_items)} unique, {rt.cursor.inv_taps} checked)"
        rt._next_step_at = now + delay
        return True

    if rt.cursor.substate == "read_inv_detail":
        detail = parse_det(fresh)
        if detail is not None:
            if _is_forbidden_module_detail(detail):
                return rt._abort("forbidden prompt detected on module popup")
            if detail.get("slug"):
                tile_rar = (rt.cursor.current_tile or {}).get("rarity") or ""
                rt._account_store.record_module_item(
                    {
                        "slug": detail.get("slug"),
                        "name": detail.get("name"),
                        "slot": detail.get("slot") or "",
                        "rarity": detail.get("rarity") or tile_rar,
                        "substats": list(detail.get("substats") or []),
                    }
                )
                rt._seen_items.add(str(detail["slug"]))
            pt = _safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
            if rt._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close", input_display=disp) is None:
                return rt.active
            rt.cursor.substate = "verify_inv_closed"
            rt._failures = 0
            rt._next_step_at = now + delay
            return True
        if "MODULE" in rt._read_header(fresh):
            rt.cursor.substate = "tap_inv_tile"
            rt._failures = 0
            rt._next_step_at = now + 0.2
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return("could not read inventory module detail")
        rt._next_step_at = now + delay
        return True

    if rt.cursor.substate == "verify_inv_closed":
        detail = parse_det(fresh)
        if detail is None and "MODULE" in rt._read_header(fresh):
            rt._failures = 0
            if rt._cancelling:
                rt.phase = "return_to_game"
                rt._next_step_at = now + 0.2
                return True
            rt.cursor.substate = "tap_inv_tile"
            rt._next_step_at = now + 0.2
            return True
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return("inventory module popup did not close")
        if detail is not None:
            if _is_forbidden_module_detail(detail):
                return rt._abort("forbidden prompt detected on module popup")
            pt = _safe_mod_dismiss_pt(detail.get("close_center"), fresh.shape)
            rt._safe_tap(pt, fresh, reason="battle_menu:mod_inv_close_retry", input_display=disp)
        rt._next_step_at = now + delay
        return rt.active

    rt.phase = "return_to_game"
    return True


def _advance_mod_inv_page(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    """Scroll Modules Inventory down one page if Epic+ rows remain, else return to battle."""
    if (
        rt.cursor.inv_has_lower
        or rt.cursor.inv_page + 1 >= _MAX_MOD_INV_PAGES
        or rt.cursor.inv_taps >= _MAX_MOD_INV_TAPS
    ):
        rt.detail = f"Modules scan done ({len(rt._seen_items)} unique)"
        rt.phase = "return_to_game"
        rt._failures = 0
        rt._next_step_at = now + 0.4
        return True
    sx = fresh.shape[1] / float(detectors.REF_W)
    sy = fresh.shape[0] / float(detectors.REF_H)
    rt._swipe(
        (int(round(540 * sx)), int(round(2060 * sy))),
        (int(round(540 * sx)), int(round(1240 * sy))),
        fresh,
        duration_ms=520,
        reason=f"battle_menu:scroll_mod_inv_{rt.cursor.inv_page + 1}",
        input_display=disp,
    )
    rt.cursor.inv_page += 1
    rt.cursor.substate = "scan_inv_page"
    rt.detail = f"Scrolling Modules inventory (page {rt.cursor.inv_page + 1}, {len(rt._seen_items)} unique)"
    rt._next_step_at = now + 0.75
    return True
