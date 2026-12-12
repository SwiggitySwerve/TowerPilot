"""Value logged pickups, never individual taps, timer attempts or the cumulative session counter.

An ad claim pays six gems and a floating pickup pays two. These totals describe logged activity.
The collector does not observe the account balance before and after a tap.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

GEMS_PER_COLLECTION = {"ad": 6, "floating": 2}
BATTLE_COLLECTIONS = {"ad_gem_collected": "ad", "floating_gem_collected": "floating"}
ALL_COLLECTIONS = {**BATTLE_COLLECTIONS, "home_ad_gem_collected": "ad"}


def gem_totals(ad: int, floating: int) -> dict[str, Any]:
    """Keep the original *_gems fields as collection counts for existing API clients."""
    breakdown = {}
    for kind, count in (("ad", ad), ("floating", floating)):
        each = GEMS_PER_COLLECTION[kind]
        breakdown[kind] = {"collections": count, "each": each, "gems": count * each}
    return {
        "ad_gems": ad, "floating_gems": floating, "total_collections": ad + floating,
        "total_gems": sum(part["gems"] for part in breakdown.values()), "gem_breakdown": breakdown,
    }


@dataclass
class RunCollections:
    """One interval in log order. Two pickups with equal timestamps are still distinct events."""

    start: float | None = None
    started_by: str | None = None
    pickups: list[tuple[float, str, bool]] = field(default_factory=list)

    def totals(self, end: float | None, start: float | None, *, unattributed: bool = False) -> dict[str, Any]:
        counts = {"ad": 0, "floating": 0}
        for ts, kind, needs_profile in self.pickups:
            if unattributed and not needs_profile:
                continue
            if end is not None and ts <= end and (start is None or start <= ts):
                counts[kind] += 1
        return {**gem_totals(**counts), "gem_window_start": start, "gem_window_end": end}
