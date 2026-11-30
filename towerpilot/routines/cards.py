"""Cards scan worker for the in-battle Side Menu routine."""
from __future__ import annotations

import numpy as np

from towerpilot import detectors, loadouts
from towerpilot.routines.context import WorkerContext
from towerpilot.routines.constants import _MAX_FAILURES, _MAX_SCROLL_PAGES


def step_work(rt: WorkerContext, fresh: np.ndarray, disp: int | None, now: float) -> bool:
    hdr = rt._read_header(fresh)
    if "CARD" not in hdr and rt._page == 0:
        rt._failures += 1
        if rt._failures >= _MAX_FAILURES:
            return rt._abort_via_return(f"expected CARDS, saw '{hdr[:32]}'")
        rt._next_step_at = now + rt._step_delay_sec
        return True
    obs = loadouts.parse_cards_page(fresh)
    cards_found = obs.get("cards") or []
    new_cards = 0
    for c in cards_found:
        slug = str(c.get("slug") or c.get("name") or "")
        if slug and slug not in rt._seen_items:
            rt._seen_items.add(slug)
            new_cards += 1
    if cards_found or obs.get("active_slots"):
        rt._account_store.record_cards_scan(
            obs.get("active_preset"),
            cards_found,
            active_slots=obs.get("active_slots"),
        )
    rt._page += 1
    rt._failures = 0
    rt.detail = f"Cards page {rt._page} ({len(rt._seen_items)} seen)"
    if rt._page < _MAX_SCROLL_PAGES and new_cards > 0:
        sx, sy = fresh.shape[1] / float(detectors.REF_W), fresh.shape[0] / float(detectors.REF_H)
        rt._swipe(
            (int(round(540 * sx)), int(round(2050 * sy))),
            (int(round(540 * sx)), int(round(1150 * sy))),
            fresh,
            duration_ms=550,
            reason=f"battle_menu:scroll_cards_{rt._page}",
            input_display=disp,
        )
        rt._next_step_at = now + rt._step_delay_sec
        return True
    rt.phase = "return_to_game"
    rt._next_step_at = now + 0.4
    return True
