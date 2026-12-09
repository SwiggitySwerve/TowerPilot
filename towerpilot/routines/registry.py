"""Routine registry: the single data-only source for routine ids, labels, config keys, defaults and paths.

Holds no coordinates and no callables and grants no capability: a Home path still needs its hand-written
validator in screens.py and fails closed without it. Imports only stdlib and pydantic (no other towerpilot module).
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, model_validator


class AutoSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    flag_key: str
    interval_key: str
    default_interval_min: int
    min_interval_min: int = 5
    max_interval_min: int = 1440
    first_delay_sec: float
    default_enabled: bool = False


class RoutineSpec(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    label: str  # battle_menu._TASK_LABELS
    group: Literal["rewards", "data"]
    row_name: str
    row_hint: str
    battle_path: str
    home_path: Literal["home_menu", "scan"] | None = None
    home_entry: tuple[str, str] | None = None  # (Home entry / overlay name, header token)
    auto: AutoSpec | None = None


class RoutineRegistry(BaseModel):
    model_config = ConfigDict(frozen=True)

    routines: tuple[RoutineSpec, ...]

    @model_validator(mode="after")
    def _unique(self) -> "RoutineRegistry":
        ids = [r.id for r in self.routines]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate routine id")
        keys = [k for r in self.routines if r.auto for k in (r.auto.flag_key, r.auto.interval_key)]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate routine config key")
        return self


ROUTINES: tuple[RoutineSpec, ...] = (
    RoutineSpec(
        id="history",
        label="Battle History",
        group="data",
        row_name="Battle History",
        row_hint="Exact timings & Coins/hr",
        battle_path="battle_menu",
        home_path="home_menu",
        home_entry=("history", "HISTORY"),
        auto=AutoSpec(flag_key="auto_sync_history", interval_key="history_interval_min", default_interval_min=60, first_delay_sec=60.0),
    ),
    RoutineSpec(
        id="cards",
        label="Cards",
        group="data",
        row_name="Card Inventory",
        row_hint="Unlocked cards: battle menu read or Home scan",
        battle_path="battle_menu",
        home_path="scan",
    ),
    RoutineSpec(
        id="modules",
        label="Modules",
        group="data",
        row_name="Module Inventory",
        row_hint="Unlocked modules: battle menu read or Home scan",
        battle_path="battle_menu",
        home_path="scan",
    ),
    RoutineSpec(
        id="daily_quests",
        label="Daily Quests",
        group="rewards",
        row_name="Daily Quests",
        row_hint="Claim quests & weekly chests",
        battle_path="battle_menu",
        home_path="home_menu",
        home_entry=("daily", "DAILY"),
        auto=AutoSpec(flag_key="auto_claim_daily", interval_key="daily_interval_min", default_interval_min=30, first_delay_sec=90.0),
    ),
    RoutineSpec(
        id="guild_rewards",
        label="Guild Rewards",
        group="rewards",
        row_name="Guild Rewards",
        row_hint="Claim 100/250/500/750 chests",
        battle_path="battle_menu",
        home_path="home_menu",
        home_entry=("guild", "GUILD"),
        auto=AutoSpec(flag_key="auto_claim_guild", interval_key="guild_interval_min", default_interval_min=60, first_delay_sec=120.0),
    ),
    RoutineSpec(
        id="event_missions",
        label="Event Missions",
        group="rewards",
        row_name="Event Missions",
        row_hint="Claim completed event missions",
        battle_path="battle_menu",
        home_path="home_menu",
        home_entry=("event", "EVENT"),
        auto=AutoSpec(flag_key="auto_claim_event", interval_key="event_interval_min", default_interval_min=30, first_delay_sec=150.0),
    ),
    RoutineSpec(
        id="store_gift",
        label="Store Gift",
        group="rewards",
        row_name="Store Gift",
        row_hint="Claim the Store's free gem gift",
        battle_path="battle_menu",
        home_path="home_menu",
        home_entry=("store", "STORE"),
        auto=AutoSpec(flag_key="auto_claim_store", interval_key="store_interval_min", default_interval_min=60, first_delay_sec=180.0),
    ),
)

# The collector's _auto_schedule priority order (differs from ROUTINES order only by skipping non-auto routines)
AUTO_ORDER: tuple[str, ...] = ("history", "daily_quests", "guild_rewards", "event_missions", "store_gift")
# Order of battle_menu._HOME_RAIL_ENTRY (differs from ROUTINES order)
_HOME_ENTRY_ORDER: tuple[str, ...] = ("event_missions", "guild_rewards", "daily_quests", "store_gift", "history")

RoutineRegistry(routines=ROUTINES)  # fail at import time on a duplicate id or config key


def _check_orders(routines: tuple[RoutineSpec, ...], auto_order: tuple[str, ...], home_entry_order: tuple[str, ...]) -> None:
    """Raise ValueError when the hand-kept order tuples and the specs disagree."""
    for name, order, expected in (
        ("AUTO_ORDER", auto_order, [r.id for r in routines if r.auto is not None]),
        ("_HOME_ENTRY_ORDER", home_entry_order, [r.id for r in routines if r.home_entry is not None]),
    ):
        dupes = sorted({i for i in order if order.count(i) > 1})
        if dupes:
            raise ValueError(f"{name} has duplicate ids: {dupes}")
        missing = sorted(set(expected) - set(order))
        extra = sorted(set(order) - set(expected))
        if missing or extra:
            raise ValueError(f"{name} disagrees with the specs: missing {missing}, unexpected {extra}")
    bad = sorted(r.id for r in routines if (r.home_entry is not None) != (r.home_path == "home_menu"))
    if bad:
        raise ValueError(f"home_entry must be set exactly when home_path is 'home_menu': {bad}")


_check_orders(ROUTINES, AUTO_ORDER, _HOME_ENTRY_ORDER)


def task_ids() -> tuple[str, ...]:
    return tuple(r.id for r in ROUTINES)


def by_id(routine_id: str) -> RoutineSpec:
    for r in ROUTINES:
        if r.id == routine_id:
            return r
    raise KeyError(routine_id)


def reward_ids() -> tuple[str, ...]:
    """Ids of the reward-claiming routines, in ROUTINES order (the claim-all queue)."""
    return tuple(r.id for r in ROUTINES if r.group == "rewards")


def labels() -> dict[str, str]:
    return {r.id: r.label for r in ROUTINES}


def home_entry_map() -> dict[str, tuple[str, str]]:
    return {t: by_id(t).home_entry for t in _HOME_ENTRY_ORDER}  # type: ignore[misc]


def home_entry_tasks() -> tuple[str, ...]:
    return _HOME_ENTRY_ORDER


def routine_paths() -> dict[str, dict[str, str]]:
    return {r.id: {"battle": r.battle_path, **({"home": r.home_path} if r.home_path else {})} for r in ROUTINES}


def auto_specs() -> tuple[RoutineSpec, ...]:
    """Routines with an auto schedule, in the collector's priority order."""
    return tuple(by_id(t) for t in AUTO_ORDER)


def config_defaults() -> dict[str, Any]:
    flags = {s.auto.flag_key: s.auto.default_enabled for s in auto_specs()}
    intervals = {s.auto.interval_key: s.auto.default_interval_min for s in auto_specs()}
    return {**flags, **intervals}


def patchable_keys() -> frozenset[str]:
    return frozenset(config_defaults())


def first_delays() -> dict[str, float]:
    return {s.id: s.auto.first_delay_sec for s in auto_specs()}


def catalog() -> list[dict[str, Any]]:
    return [
        {
            "id": r.id,
            "label": r.label,
            "group": r.group,
            "name": r.row_name,
            "hint": r.row_hint,
            "auto_key": r.auto.flag_key if r.auto else None,
            "interval_key": r.auto.interval_key if r.auto else None,
            "has_home_path": r.home_path is not None,
        }
        for r in ROUTINES
    ]
