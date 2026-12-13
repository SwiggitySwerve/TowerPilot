"""Value logged pickups, never individual taps, timer attempts or the cumulative session counter.

The calculation assumes six gems per ad and two per floating pickup. These totals describe logged activity.
The collector does not observe the account balance before and after a tap.
"""
from __future__ import annotations

import math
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


_TOTAL_FIELDS = tuple(gem_totals(0, 0))
RUN_GEM_FIELDS = (*_TOTAL_FIELDS, "gem_window_start", "gem_window_end", "gem_window_source")


def timed_gem_rate(runs: list[dict[str, Any]]) -> dict[str, float | None]:
    """Use only completed runs with both a readable gem window and a positive duration."""
    gems, seconds = 0, 0.0
    for run in runs:
        duration = run.get("duration_sec")
        if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration):
            continue
        if duration > 0 and run.get("total_gems") is not None:
            seconds += duration
            gems += run["total_gems"]
    return {"gems_per_hour": round(gems / (seconds / 3600), 2) if seconds >= 30 else None, "timed_duration_sec": seconds}


@dataclass
class PendingRestart:
    """Observations in the new session while we still need a timestamp to check the old run's age."""

    session: str
    continues: bool = False
    iterations: set[str] = field(default_factory=set)
    pickups: list[tuple[float | None, str, bool]] = field(default_factory=list)


@dataclass
class RunCollections:
    """One interval in log order. Two pickups with equal timestamps are still distinct events."""

    start: float | None = None
    started_by: str | None = None
    legacy_start: bool = False
    session: str | None = None
    iteration_seen_at: dict[str, float | None] = field(default_factory=dict)
    last_observed_at: float | None = None
    last_prejoin_at: float | None = None
    restart_off_battle: bool = False
    pending: PendingRestart | None = None
    ambiguous_restart: bool = False
    possible_new_battle: float | None = None
    legacy_live_times: list[float] = field(default_factory=list)
    pickups: list[tuple[float | None, str, bool]] = field(default_factory=list)

    def observe_iteration(self, iteration: str | None, ts: float | None) -> None:
        """An untimed or out-of-order observation cannot replace a more recent known timestamp."""
        if ts is not None and (self.last_observed_at is None or ts > self.last_observed_at):
            self.last_observed_at = ts
        if iteration:
            previous = self.iteration_seen_at.get(iteration)
            if previous is None or (ts is not None and ts > previous):
                self.iteration_seen_at[iteration] = ts

    def join_session(self, session: str) -> None:
        """Only evidence from before the join can extend the restarted session's duration."""
        self.last_prejoin_at = self.last_observed_at
        self.session = session
        self.restart_off_battle = False

    def observe_live(self, ts: float | None) -> None:
        """Keep possible starts in log order only while the original sessionless start can expire."""
        if self.legacy_start and ts is not None and (not self.legacy_live_times or ts > self.legacy_live_times[-1]):
            self.legacy_live_times.append(ts)

    def defer_restart(self, session: str, iteration: str | None, continues: bool) -> None:
        if self.pending is None:
            self.pending = PendingRestart(session)
        elif self.pending.session != session:
            if self.pending.continues and continues:
                # Two restarts straight into battle, still without a clock reading.
                self.pending.session = session
            else:
                self.keep_matching_pickups(self.pending)
                self.pending = PendingRestart(session)
        self.pending.continues |= continues
        if iteration:
            self.pending.iterations.add(iteration)

    def include_restart(self, pending: PendingRestart, confirmed_at: float | None) -> None:
        """Keep the new observations even if all evidence from the old session expired."""
        self.pickups.extend(pending.pickups)
        for iteration in pending.iterations:
            self.observe_iteration(iteration, confirmed_at)

    def keep_matching_pickups(self, pending: PendingRestart) -> None:
        """A matching id preserves missing pickup evidence without authorizing any new ids."""
        if pending.continues or not pending.iterations.isdisjoint(self.iteration_seen_at):
            self.pickups.extend(pending.pickups)

    def recent_legacy(self, cutoff: float) -> RunCollections:
        """A sessionless log can include an old, unclosed battle and a recent one in the same interval."""
        recent = RunCollections()
        recent.legacy_live_times = [ts for ts in self.legacy_live_times if ts >= cutoff]
        if recent.legacy_live_times:
            recent.start = recent.legacy_live_times[0]
            recent.started_by = "battle_live"
        for pickup in self.pickups:
            ts, kind, _ = pickup
            if ts is not None and ts < cutoff:
                continue
            recent.pickups.append(pickup)
            if recent.started_by is None or (ts is not None and (recent.start is None or ts < recent.start)):
                recent.start, recent.started_by = ts, f"{kind}_gem_collected"
        if recent.started_by is None:
            return recent

        # A surviving run keeps its restart history. A fully expired run leaves no state behind.
        recent.legacy_start = True
        recent.session = self.session
        recent.iteration_seen_at = {
            key: ts for key, ts in self.iteration_seen_at.items() if ts is not None and ts >= cutoff
        }
        if self.last_observed_at is not None and self.last_observed_at >= cutoff:
            recent.last_observed_at = self.last_observed_at
        if self.last_prejoin_at is not None and self.last_prejoin_at >= cutoff:
            recent.last_prejoin_at = self.last_prejoin_at
        recent.restart_off_battle = self.restart_off_battle
        # A timed restart is only ambiguous while we still have evidence on its earlier side.
        boundary = self.possible_new_battle
        if boundary is None or (boundary >= cutoff and (recent.start is None or recent.start < boundary)):
            recent.ambiguous_restart = self.ambiguous_restart
            recent.possible_new_battle = boundary
        return recent

    def totals(self, end: float | None, start: float | None, *, unattributed: bool = False) -> dict[str, Any]:
        bounds = {"gem_window_start": start, "gem_window_end": end}
        if end is None or start is None or start > end or any(ts is None for ts, _, _ in self.pickups):
            return {**bounds, **dict.fromkeys(_TOTAL_FIELDS)}
        counts = {"ad": 0, "floating": 0}
        for ts, kind, needs_profile in self.pickups:
            if unattributed and not needs_profile:
                continue
            if ts is not None and start <= ts <= end:
                counts[kind] += 1
        return {**gem_totals(**counts), **bounds}
