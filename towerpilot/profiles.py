"""Unified modular profiles, atomic ProfileStore, and pure boundary scheduler.

Pure Python — zero cv2, ADB, or OCR dependencies.
"""
from __future__ import annotations

import copy
import json
import re
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from towerpilot.run_rules import in_time_window, valid_hhmm
from towerpilot.storage import atomic_write_json

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_PROFILES_PATH = ROOT / "data" / "profiles.json"

SCHEMA_VERSION = 1
VALID_KINDS: tuple[str, ...] = ("farm", "push", "tournament")
DEFAULT_PRIORITIES: dict[str, int] = {"farm": 10, "push": 20, "tournament": 30}
VALID_TIER_MODES: tuple[str, ...] = ("current", "fixed", "highest_unlocked", "ignore")
VALID_CARD_PRESETS: tuple[str, ...] = tuple(f"Preset {i}" for i in range(1, 6))
VALID_MODULE_PRESETS: tuple[str, ...] = ("Preset 1", "Preset 2")

_ID_RE = re.compile(r"^[a-z0-9_-]{1,32}$")
_DONE_REASONS: tuple[str, ...] = ("max_runs", "goal_completed")
_LAST_RESULT_TYPES: dict[str, tuple[type, ...]] = {
    "tier": (int,),
    "wave": (int,),
    "duration_sec": (int, float),
    "total_coins_raw": (str,),
    "killed_by": (str,),
    "ended_at": (str, int, float),
}


def _require_bool(val: Any, name: str) -> bool:
    if not isinstance(val, bool):
        raise ValueError(f"{name} must be a boolean")
    return val


def _require_int(val: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(val, bool) or not isinstance(val, int) or not (lo <= val <= hi):
        raise ValueError(f"{name} must be an integer between {lo} and {hi}")
    return val


def _validate_window(raw: Any, name: str, *, allow_none: bool) -> dict[str, Any] | None:
    if raw is None:
        return None if allow_none else {"enabled": False, "from": "23:00", "until": "07:00"}
    if not isinstance(raw, dict):
        raise ValueError(f"{name} must be a mapping")
    enabled = _require_bool(raw.get("enabled", False), f"{name}.enabled")
    start, end = raw.get("from", "23:00"), raw.get("until", "07:00")
    if not isinstance(start, str) or not valid_hhmm(start):
        raise ValueError(f"{name}.from must be HH:MM (00:00-23:59)")
    if not isinstance(end, str) or not valid_hhmm(end):
        raise ValueError(f"{name}.until must be HH:MM (00:00-23:59)")
    return {"enabled": enabled, "from": start.strip(), "until": end.strip()}


def _default_runtime() -> dict[str, Any]:
    return {
        "runs_completed": 0,
        "last_completed_at": None,
        "baseline_highest_wave": None,
        "last_tourney_cycle": None,
    }


def _clean_last_result(raw: Any) -> dict[str, Any] | None:
    """Keep only well-typed `runtime.last_result` fields; anything else reads as no result."""
    if not isinstance(raw, dict):
        return None
    out: dict[str, Any] = {}
    for key, types in _LAST_RESULT_TYPES.items():
        val = raw.get(key)
        out[key] = val if isinstance(val, types) and not isinstance(val, bool) else None
    return out


def validate_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize a profile dict; raise ValueError on invalid input."""
    if not isinstance(raw, dict):
        raise ValueError("profile must be a mapping")

    pid = raw.get("id")
    if not isinstance(pid, str) or not _ID_RE.match(pid.strip()):
        raise ValueError("id must be a lowercase slug matching [a-z0-9_-]{1,32}")
    pid = pid.strip()

    name_raw = raw.get("name")
    if not isinstance(name_raw, str) or not (1 <= len(name_raw.strip()) <= 40):
        raise ValueError("name must be a 1..40 character string")
    name = name_raw.strip()

    kind = raw.get("kind", "farm")
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        raise ValueError(f"kind must be one of {VALID_KINDS}")

    enabled = _require_bool(raw.get("enabled", True), "enabled")
    priority = _require_int(raw.get("priority", DEFAULT_PRIORITIES[kind]), "priority", 1, 100)

    tier_def = {"mode": "ignore" if kind == "tournament" else "current", "value": 0}
    tier_raw = tier_def if raw.get("tier") is None else raw.get("tier")
    if not isinstance(tier_raw, dict):
        raise ValueError("tier must be a mapping")
    tier_mode = tier_raw.get("mode", tier_def["mode"])
    if not isinstance(tier_mode, str) or tier_mode not in VALID_TIER_MODES:
        raise ValueError(f"tier.mode must be one of {VALID_TIER_MODES}")
    tv = tier_raw.get("value", 0)
    if tier_mode == "fixed":
        tier_value = _require_int(tv, "tier.value", 1, 24)
    else:
        if tv is not None:
            _require_int(tv, "tier.value", 0, 24)
        tier_value = 0

    presets_raw = {} if raw.get("presets") is None else raw.get("presets")
    if not isinstance(presets_raw, dict):
        raise ValueError("presets must be a mapping")
    cards_raw, mods_raw = presets_raw.get("cards"), presets_raw.get("modules")
    if cards_raw in (None, ""):
        cards_preset = None
    elif isinstance(cards_raw, str) and cards_raw in VALID_CARD_PRESETS:
        cards_preset = cards_raw
    else:
        raise ValueError(f"presets.cards must be None or one of {VALID_CARD_PRESETS}")

    if mods_raw in (None, ""):
        modules_preset = None
    elif isinstance(mods_raw, str) and mods_raw in VALID_MODULE_PRESETS:
        modules_preset = mods_raw
    else:
        raise ValueError(f"presets.modules must be None or one of {VALID_MODULE_PRESETS}")

    max_runs = _require_int(raw.get("max_runs", 0), "max_runs", 0, 9999)
    window = _validate_window(raw.get("window"), "window", allow_none=True)
    quiet_window = _validate_window(raw.get("quiet_window"), "quiet_window", allow_none=False)

    then_raw = raw.get("then")
    if then_raw in (None, ""):
        then_id = None
    elif isinstance(then_raw, str) and _ID_RE.match(then_raw.strip()):
        then_id = then_raw.strip()
        if then_id == pid:
            raise ValueError("then cannot reference the profile itself")
    else:
        raise ValueError("then must be None or a valid profile id slug")

    rt_raw = {} if raw.get("runtime") is None else raw.get("runtime")
    if not isinstance(rt_raw, dict):
        raise ValueError("runtime must be a mapping")
    runs_completed = _require_int(rt_raw.get("runs_completed", 0), "runtime.runs_completed", 0, 10_000_000)
    last_completed = rt_raw.get("last_completed_at")
    if last_completed is not None and (isinstance(last_completed, bool) or not isinstance(last_completed, (str, int, float))):
        raise ValueError("runtime.last_completed_at must be None, str, or timestamp")
    base_raw = rt_raw.get("baseline_highest_wave")
    baseline = None if base_raw is None else _require_int(base_raw, "runtime.baseline_highest_wave", 0, 10_000_000)
    cycle_raw = rt_raw.get("last_tourney_cycle")
    if cycle_raw in (None, ""):
        last_cycle = None
    elif isinstance(cycle_raw, str):
        last_cycle = cycle_raw.strip() or None
    else:
        raise ValueError("runtime.last_tourney_cycle must be None or a string")
    runtime: dict[str, Any] = {
        "runs_completed": runs_completed,
        "last_completed_at": last_completed,
        "baseline_highest_wave": baseline,
        "last_tourney_cycle": last_cycle,
    }
    # Optional keys: absent means "no result yet" / "goal not done", so older files stay valid.
    last_result = _clean_last_result(rt_raw.get("last_result"))
    if last_result is not None:
        runtime["last_result"] = last_result
    if rt_raw.get("goal_done") is True:
        runtime["goal_done"] = True

    return {
        "id": pid,
        "name": name,
        "kind": kind,
        "enabled": enabled,
        "priority": priority,
        "tier": {"mode": tier_mode, "value": tier_value},
        "presets": {"cards": cards_preset, "modules": modules_preset},
        "max_runs": max_runs,
        "window": window,
        "quiet_window": quiet_window,
        "then": then_id,
        "runtime": runtime,
    }


def presets_match(
    profile: dict[str, Any],
    verified_cards_preset: str | None,
    verified_modules_preset: str | None,
) -> bool:
    """True when all preset requirements on `profile` match verified screen state."""
    presets = profile.get("presets") or {}
    c, m = presets.get("cards"), presets.get("modules")
    return (c is None or verified_cards_preset == c) and (m is None or verified_modules_preset == m)


def tier_matches(profile: dict[str, Any], current_tier: int | None, *, ceiling_reached: bool = False) -> bool:
    """True when `current_tier` / `ceiling_reached` satisfies `profile['tier']`."""
    tier_cfg = profile.get("tier") or {}
    mode = tier_cfg.get("mode", "current")
    if mode in ("current", "ignore"):
        return True
    if mode == "fixed":
        return current_tier == tier_cfg.get("value")
    return mode == "highest_unlocked" and bool(ceiling_reached)


def done_reason(profile: dict[str, Any]) -> str | None:
    """Why `profile` has finished (`max_runs` / `goal_completed`), or None while it can still run."""
    max_runs = int(profile.get("max_runs", 0) or 0)
    if max_runs > 0 and int((profile.get("runtime") or {}).get("runs_completed", 0) or 0) >= max_runs:
        return "max_runs"
    if (profile.get("runtime") or {}).get("goal_done") is True:
        return "goal_completed"
    return None


def _block_reason(
    profile: dict[str, Any],
    now_local: datetime,
    *,
    tournament_open: bool,
    tourney_cycle: str,
) -> str | None:
    done = done_reason(profile)
    if done is not None:
        return done
    qw = profile.get("quiet_window") or {}
    if qw.get("enabled") and in_time_window(now_local, str(qw.get("from", "")), str(qw.get("until", ""))):
        return "no_start_window"
    win = profile.get("window")
    if isinstance(win, dict) and win.get("enabled"):
        if not in_time_window(now_local, str(win.get("from", "")), str(win.get("until", ""))):
            return "outside_window"
    if profile.get("kind") == "tournament":
        if not tournament_open:
            return "tournament_closed"
        if (profile.get("runtime") or {}).get("last_tourney_cycle") == tourney_cycle:
            return "tournament_completed"
    return None


def tournament_entry_holds(entry: Any, now: float) -> bool:
    """Scheduling: the stored tournament entry keeps the tournament profile out until that tournament's join deadline
    (none read: until a verified Home shows it closed). Past it, the trophy may be opened to recheck."""
    if not isinstance(entry, dict):
        return False
    until = entry.get("until")
    return until is None or now < float(until)


def _id_distance(a: str, b: str) -> int:
    """Edit distance between two Tournament IDs."""
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


# A record whose join deadline is unknown or has passed holds this long, then the trophy is rechecked: its board's
# complete ID shows whether it is still the same tournament (blocked again) or a new one (entered). A missed closed Home
# between two tournaments then costs at most this long, never the whole next tournament.
_ENTRY_RECHECK_SEC = 6 * 3600


def auto_tournament_on(store_snap: dict[str, Any]) -> bool:
    """What the Auto Tournament switch shows and nav plans by: an enabled tournament profile that can still run."""
    return any(
        p.get("kind") == "tournament" and p.get("enabled") and done_reason(p) is None
        for p in store_snap.get("profiles", [])
    )


# A Tournament ID read whole is 16 letters and digits. A misread one is a few characters off, or cut short where OCR
# split it, and two misreads of one ID can each be off in different places; another tournament's random ID differs
# almost everywhere. Only half the ID or more changed counts as another tournament.
_TOURNAMENT_ID_RE = re.compile(r"[A-Z0-9]{16}")
_ANOTHER_TOURNAMENT_MIN_EDITS = 8


def complete_tournament_id(tournament_id: str | None) -> bool:
    """A Tournament ID read whole: 16 letters and digits."""
    return bool(tournament_id and _TOURNAMENT_ID_RE.fullmatch(tournament_id))


def another_tournament(stored_id: str | None, read_id: str | None) -> bool:
    """Only two complete IDs far apart are two tournaments; a partial, split or misread ID is the same one."""
    return bool(
        stored_id and read_id and _TOURNAMENT_ID_RE.fullmatch(stored_id) and _TOURNAMENT_ID_RE.fullmatch(read_id)
        and _id_distance(stored_id, read_id) >= _ANOTHER_TOURNAMENT_MIN_EDITS
    )


def tournament_entry_blocks_ticket(entry: Any, tournament_id: str | None) -> bool:
    """The ticket tap: any stored entry blocks it, whatever its deadline, unless the board shows another tournament's
    complete id. Only a verified closed Home clears it otherwise."""
    if not isinstance(entry, dict):
        return False
    return not another_tournament(entry.get("id"), tournament_id)


def _clean_tournament_entry(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    tid, until = raw.get("id"), raw.get("until")
    return {
        "id": tid if isinstance(tid, str) and tid else None,
        "until": float(until) if isinstance(until, (int, float)) and not isinstance(until, bool) else None,
    }


def _choose(
    now_local: datetime,
    store_state: dict[str, Any],
    *,
    tournament_open: bool,
    global_finish_and_stop: bool,
    tourney_cycle: str | None,
) -> tuple[dict[str, Any] | None, str | None, str | None, str | None]:
    """Labs-style slot choice, returning (profile, hold_reason, source, queue_wait_reason).

    Order: finish_and_stop > unblocked queue > auto-continue off (hold) > enabled profile
    with strictly higher priority than active (scheduled) > active (loop) > active's `then`
    chain once done > highest-priority enabled fallback > hold. A blocked queue stays
    pending without holding the slot.
    """
    profiles = list(store_state.get("profiles") or [])
    by_id = {p["id"]: p for p in profiles if isinstance(p, dict) and "id" in p}
    active = by_id.get(store_state.get("active_id"))
    cycle = tourney_cycle if tourney_cycle is not None else now_local.strftime("%Y-%m-%d")

    def blocked(prof: dict[str, Any]) -> str | None:
        return _block_reason(prof, now_local, tournament_open=tournament_open, tourney_cycle=cycle)

    def off(prof: dict[str, Any]) -> bool:
        """Auto Tournament off: a disabled tournament profile runs only when the person queues it."""
        return prof.get("kind") == "tournament" and not prof.get("enabled")

    if global_finish_and_stop:
        return (active, "finish_and_stop", None, None)
    if not by_id:
        return (None, "no_profiles", None, None)

    queued = by_id.get(store_state.get("queued_id"))
    wait = blocked(queued) if queued is not None else None
    if queued is not None and wait is None:
        return (queued, None, "queued", None)
    if not store_state.get("auto_continue", True):
        if queued is not None:
            return (queued, wait, None, wait)
        return (active, "auto_continue_off", None, None)

    active_id = active["id"] if active is not None else None
    # An enabled tournament profile that may enter (Auto Tournament) comes first, whatever the priorities
    eligible = sorted(
        (
            (-int(p.get("priority", 10)), idx, p)
            for idx, p in enumerate(profiles)
            if p.get("enabled") and p["id"] != active_id and blocked(p) is None
        ),
        key=lambda item: (item[2].get("kind") != "tournament", item[0], item[1]),
    )
    a_reason = blocked(active) if active is not None else None
    if a_reason is None and active is not None and off(active):
        a_reason = "tournament_off"
    if active is not None and a_reason is None:
        first = eligible[0][2] if eligible else None
        if first is not None and (
            (first.get("kind") == "tournament" and active.get("kind") != "tournament")
            or -eligible[0][0] > int(active.get("priority", 10))
        ):
            return (first, None, "scheduled", wait)
        return (active, None, "loop", wait)

    chain_hold: tuple[dict[str, Any], str] | None = None
    if active is not None and a_reason in _DONE_REASONS:
        visited = {active["id"]}
        nxt_id = active.get("then")
        while nxt_id and nxt_id not in visited and nxt_id in by_id:
            visited.add(nxt_id)
            cand = by_id[nxt_id]
            c_reason = "tournament_off" if off(cand) else blocked(cand)
            if c_reason is None:
                return (cand, None, "then", wait)
            if c_reason in _DONE_REASONS and cand.get("then"):
                nxt_id = cand.get("then")
                continue
            chain_hold = (cand, c_reason)
            break
    if eligible:
        return (eligible[0][2], None, "fallback", wait)
    if chain_hold is not None:
        return (chain_hold[0], chain_hold[1], None, wait)
    if active is not None:
        return (active, a_reason, None, wait)
    return (None, "no_eligible_profile", None, wait)


def pick_active(
    now_local: datetime,
    store_state: dict[str, Any],
    *,
    tournament_open: bool = False,
    global_finish_and_stop: bool = False,
    tourney_cycle: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Choose next profile at a run boundary, returning (profile, hold_reason). See `_choose`."""
    prof, hold, _source, _wait = _choose(
        now_local, store_state, tournament_open=tournament_open,
        global_finish_and_stop=global_finish_and_stop, tourney_cycle=tourney_cycle,
    )
    return (copy.deepcopy(prof), hold)


def preview_next(
    now_local: datetime,
    store_state: dict[str, Any],
    *,
    tournament_open: bool = False,
    global_finish_and_stop: bool = False,
    tourney_cycle: str | None = None,
) -> dict[str, Any]:
    """Pure preview of the next run boundary: {id, source, wait_reason, hold}."""
    prof, hold, source, wait = _choose(
        now_local, store_state, tournament_open=tournament_open,
        global_finish_and_stop=global_finish_and_stop, tourney_cycle=tourney_cycle,
    )
    return {"id": prof["id"] if prof is not None else None, "source": source, "wait_reason": wait, "hold": hold}


def should_direct_retry(
    current_profile: dict[str, Any] | None,
    next_profile: dict[str, Any] | None,
    *,
    hold_reason: str | None,
    presets_verified: bool,
    tier_verified: bool,
    queue_pending: bool = False,
) -> bool:
    """True ONLY when GAME STATS -> RETRY is safe without visiting HOME first.

    A pending (blocked) queue forces a HOME visit so tournament/tier facts are re-read there.
    """
    return (
        hold_reason is None
        and not queue_pending
        and current_profile is not None
        and next_profile is not None
        and next_profile.get("id") == current_profile.get("id")
        and next_profile.get("kind") != "tournament"
        and bool(presets_verified)
        and bool(tier_verified)
    )


def next_goal(
    profile: dict[str, Any] | None,
    *,
    verified_cards_preset: str | None,
    verified_modules_preset: str | None,
    current_tier: int | None,
    ceiling_reached: bool = False,
    hold_reason: str | None = None,
) -> dict[str, Any]:
    """Return the next concrete navigation goal for `profile`."""
    if hold_reason is not None:
        return {"action": "hold", "reason": hold_reason}
    if profile is None:
        return {"action": "hold", "reason": "no_profile"}

    presets = profile.get("presets") or {}
    if presets.get("cards") is not None and verified_cards_preset != presets["cards"]:
        return {"action": "select_card_preset", "target_screen": "cards", "preset": presets["cards"]}
    if presets.get("modules") is not None and verified_modules_preset != presets["modules"]:
        return {"action": "select_module_preset", "target_screen": "modules", "preset": presets["modules"]}
    if profile.get("kind") == "tournament":
        return {"action": "enter_tournament", "target_screen": "home"}

    tier_cfg = profile.get("tier") or {}
    mode, value = tier_cfg.get("mode", "current"), int(tier_cfg.get("value", 0) or 0)
    if mode == "fixed" and value > 0 and current_tier != value:
        return {"action": "set_tier", "target_screen": "home", "mode": "fixed", "value": value}
    if mode == "highest_unlocked" and not ceiling_reached:
        return {"action": "set_tier", "target_screen": "home", "mode": "highest_unlocked", "value": 0}
    return {"action": "start_battle", "target_screen": "home"}


class ProfileStore:
    """Thread-safe atomic JSON store (`data/profiles.json`) for modular profiles."""

    def __init__(self, path: Path = DEFAULT_PROFILES_PATH) -> None:
        self._path = Path(path)
        self._lock = threading.RLock()
        self._replaced_entry: dict[str, Any] | None = None  # what the last reservation replaced (an unsent tap restores it)

    @staticmethod
    def _empty() -> dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION, "auto_continue": True, "active_id": None, "queued_id": None,
            "tournament_entry": None, "profiles": [],
        }

    @staticmethod
    def _find(data: dict[str, Any], profile_id: str) -> tuple[int, dict[str, Any]]:
        for idx, prof in enumerate(data["profiles"]):
            if prof["id"] == profile_id:
                return idx, prof
        raise KeyError(f"Profile {profile_id!r} not found")

    def _read_unlocked(self) -> dict[str, Any]:
        # Set when an existing file could not be read: every write refuses until a read succeeds again, so a
        # transient failure never replaces the profiles (or the tournament entry) with an empty store
        self._read_failed = False
        if not self._path.is_file():
            return self._empty()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            self._read_failed = True
            return self._empty()
        if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), list):
            self._read_failed = True
            return self._empty()
        profiles, seen = [], set()
        for item in raw["profiles"]:
            try:
                norm = validate_profile(item)
            except ValueError:
                continue
            if norm["id"] not in seen:
                seen.add(norm["id"])
                profiles.append(norm)
        active = raw.get("active_id") if raw.get("active_id") in seen else (profiles[0]["id"] if profiles else None)
        queued = raw.get("queued_id") if raw.get("queued_id") in seen else None
        if "auto_continue" not in raw and queued != active:
            # Pre-slot file: the old code disabled a push at its PB without a goal_done marker. Keep a
            # disabled active push from looping until the user selects it again (queue_next clears it);
            # a file that already queues it has that selection.
            for prof in profiles:
                if prof["id"] == active and prof["kind"] == "push" and not prof["enabled"]:
                    prof["runtime"]["goal_done"] = True
        auto_continue = raw.get("auto_continue", True)
        return {
            "schema_version": SCHEMA_VERSION,
            "auto_continue": auto_continue if isinstance(auto_continue, bool) else True,
            "active_id": active,
            "queued_id": queued,
            # nav's one entry per tournament: {"id", "until"} (see tournament_entry_holds), or None
            "tournament_entry": _clean_tournament_entry(raw.get("tournament_entry")),
            "profiles": profiles,
        }

    def _write_unlocked(self, data: dict[str, Any]) -> None:
        if getattr(self, "_read_failed", False):
            raise OSError(f"profile store {self._path} could not be read; not overwritten")
        atomic_write_json(self._path, data, prefix=".profiles_", ensure_ascii=False, indent=2)

    def seed_from_config(self, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Populate 3 starter profiles on first load if the store file does not yet exist."""
        with self._lock:
            if self._path.is_file():
                # An existing file is never replaced by the starters, even when it reads empty (unreadable for now)
                return copy.deepcopy(self._read_unlocked())

            rules = (cfg or {}).get("run_rules") or {}
            farm_name = str(rules.get("profile_name") or "").strip()[:40] or "Farming"
            exp = rules.get("expected_tier", 0)
            farm_tier = (
                {"mode": "fixed", "value": exp}
                if isinstance(exp, int) and not isinstance(exp, bool) and 1 <= exp <= 24
                else {"mode": "current", "value": 0}
            )
            max_runs = rules.get("max_runs", 0)
            if isinstance(max_runs, bool) or not isinstance(max_runs, int) or not (0 <= max_runs <= 9999):
                max_runs = 0
            qw_from = str(rules.get("no_start_from") or "23:00").strip()
            qw_until = str(rules.get("no_start_until") or "07:00").strip()
            starters = [
                validate_profile({
                    "id": "farm-default", "name": farm_name, "kind": "farm", "enabled": True, "priority": 10,
                    "tier": farm_tier, "max_runs": max_runs,
                    "quiet_window": {
                        "enabled": bool(rules.get("no_start_enabled", False)),
                        "from": qw_from if valid_hhmm(qw_from) else "23:00",
                        "until": qw_until if valid_hhmm(qw_until) else "07:00",
                    },
                }),
                validate_profile({
                    "id": "tier-push", "name": "Tier Push", "kind": "push", "enabled": False, "priority": 20,
                    "tier": {"mode": "highest_unlocked", "value": 0}, "max_runs": 1, "then": "farm-default",
                }),
                validate_profile({
                    "id": "tournament", "name": "Tournament", "kind": "tournament", "enabled": False, "priority": 30,
                    "tier": {"mode": "ignore", "value": 0}, "max_runs": 1, "then": "farm-default",
                }),
            ]
            data = {
                "schema_version": SCHEMA_VERSION, "auto_continue": True,
                "active_id": "farm-default", "queued_id": None, "tournament_entry": None, "profiles": starters,
            }
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return copy.deepcopy(self._read_unlocked())

    def get(self, profile_id: str | None) -> dict[str, Any] | None:
        if not profile_id:
            return None
        with self._lock:
            for prof in self._read_unlocked()["profiles"]:
                if prof["id"] == profile_id:
                    return copy.deepcopy(prof)
        return None

    @staticmethod
    def _generate_id(name: Any, existing_ids: set[str]) -> str:
        raw = name.strip().lower() if isinstance(name, str) else ""
        base = re.sub(r"[^a-z0-9_-]+", "-", raw).strip("-_")[:32] or "profile"
        if base not in existing_ids:
            return base
        n = 2
        while True:
            suffix = f"-{n}"
            cand = f"{base[: 32 - len(suffix)]}{suffix}"
            if cand not in existing_ids:
                return cand
            n += 1

    def upsert(self, raw: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            candidate = dict(raw) if isinstance(raw, dict) else raw
            is_edit = isinstance(candidate, dict) and candidate.get("id") is not None
            if isinstance(candidate, dict) and ("id" not in candidate or candidate["id"] is None):
                existing_ids = {p["id"] for p in data["profiles"]}
                candidate["id"] = self._generate_id(candidate.get("name"), existing_ids)
            raw_id = candidate.get("id").strip() if isinstance(candidate, dict) and isinstance(candidate.get("id"), str) else None
            existing_idx = next((i for i, p in enumerate(data["profiles"]) if p["id"] == raw_id), None) if raw_id else None
            if existing_idx is not None and isinstance(candidate, dict) and "runtime" not in candidate:
                candidate["runtime"] = copy.deepcopy(data["profiles"][existing_idx]["runtime"])
            if is_edit and "enabled" not in candidate:
                if existing_idx is not None:
                    # An edit that leaves `enabled` out keeps the stored value (the Auto Tournament switch owns it)
                    candidate["enabled"] = data["profiles"][existing_idx]["enabled"]
                elif candidate.get("kind") == "tournament":
                    # a drawer edit of a tournament profile deleted meanwhile never recreates it (enabled by default)
                    raise ValueError("Profile no longer exists")
            normalized = validate_profile(candidate)
            if normalized["kind"] == "tournament" and not normalized["enabled"] and data["queued_id"] == normalized["id"]:
                # switched off, or made a tournament profile while off: not left queued (Run next queues it again)
                data["queued_id"] = None
            if existing_idx is not None:
                data["profiles"][existing_idx] = normalized
            else:
                data["profiles"].append(normalized)
            if data["active_id"] is None:
                data["active_id"] = normalized["id"]
            self._write_unlocked(data)
            return copy.deepcopy(normalized)

    def delete(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            idx, _ = self._find(data, profile_id)
            if len(data["profiles"]) <= 1:
                raise ValueError("Cannot delete the last remaining profile")
            data["profiles"].pop(idx)
            if data["queued_id"] == profile_id:
                data["queued_id"] = None
            for prof in data["profiles"]:
                if prof.get("then") == profile_id:
                    prof["then"] = None
            if data["active_id"] == profile_id:
                data["active_id"] = next((p["id"] for p in data["profiles"] if p.get("enabled")), data["profiles"][0]["id"])
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def queue_next(self, profile_id: str | None) -> dict[str, Any]:
        """Select the profile for the next run. `active_id` only changes when nav starts that run."""
        with self._lock:
            data = self._read_unlocked()
            if profile_id is None:
                data["queued_id"] = None
            else:
                _, prof = self._find(data, profile_id)
                # Selecting a finished push again is the user asking it to run again.
                prof["runtime"].pop("goal_done", None)
                data["queued_id"] = profile_id
                if profile_id == data["active_id"] and data["auto_continue"]:
                    # Already looping: picking the active profile just drops any pending switch.
                    data["queued_id"] = None
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def set_auto_continue(self, enabled: bool) -> dict[str, Any]:
        value = _require_bool(enabled, "auto_continue")
        with self._lock:
            data = self._read_unlocked()
            data["auto_continue"] = value
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def set_auto_tournament(self, enabled: bool) -> dict[str, Any]:
        """Auto Tournament: enable or disable every tournament profile. On, each plays once per tournament (no run cap:
        nav skips a tournament already entered), and the starter Tournament profile is added if there is none."""
        value = _require_bool(enabled, "auto_tournament")
        with self._lock:
            data = self._read_readable()
            was_on = auto_tournament_on(data)
            tourneys = [p for p in data["profiles"] if p["kind"] == "tournament"]
            if value and not tourneys:
                existing = {p["id"] for p in data["profiles"]}
                tourneys = [validate_profile({
                    "id": self._generate_id("tournament", existing), "name": "Tournament", "kind": "tournament",
                    "tier": {"mode": "ignore", "value": 0},
                })]
                data["profiles"].extend(tourneys)
            for prof in tourneys:
                prof["enabled"] = value
                if value:
                    prof["max_runs"] = 0
                    prof["runtime"].pop("goal_done", None)
            if not value and data["queued_id"] in {p["id"] for p in tourneys}:
                data["queued_id"] = None  # Off means no tournament at the next run boundary either
            if value and not was_on and data["tournament_entry"] is None:
                # The open tournament may already be entered (by hand, or by a build that kept no record): it waits for
                # a verified closed Home rather than risk a second ticket
                data["tournament_entry"] = {"id": None, "until": time.time() + _ENTRY_RECHECK_SEC}
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def _read_readable(self) -> dict[str, Any]:
        """The store for a write that must not replace it: an empty read is a file that could not be read."""
        data = self._read_unlocked()
        if not data["profiles"]:
            raise OSError("profile store unreadable")
        return data

    def reserve_tournament_entry(self, tournament_id: str | None, until: float | None) -> bool:
        """Record the open tournament as entered, before nav's ticket tap. False when an entry blocks it (no second
        ticket): that entry then holds until a verified closed Home, so a passed deadline does not reopen the trophy
        again. Raises OSError when the store cannot be read, so a lost file never reads as "not entered"."""
        with self._lock:
            data = self._read_readable()
            entry = data["tournament_entry"]
            if tournament_entry_blocks_ticket(entry, tournament_id):
                self._pin_unlocked(data)
                return False
            self._replaced_entry = entry
            if until is None:  # no join deadline read: recheck later rather than hold until a closed Home
                until = time.time() + _ENTRY_RECHECK_SEC
            data["tournament_entry"] = {"id": tournament_id, "until": until}
            self._write_unlocked(data)
            return True

    def record_tournament_entry(self, tournament_id: str | None) -> None:
        """The person may have entered this tournament (a battle started while nav's entry was held): it replaces the
        stored record, an older tournament's included, until the next recheck. No ID blocks every board."""
        with self._lock:
            data = self._read_readable()
            data["tournament_entry"] = {"id": tournament_id, "until": time.time() + _ENTRY_RECHECK_SEC}
            self._write_unlocked(data)

    def pin_tournament_entry(self, tournament_id: str | None) -> bool:
        """The stored entry holds until a verified closed Home (nav reopened its tournament: no BATTLE was offered).
        False when there is none, or the board shows another tournament (rechecked at the next run end)."""
        with self._lock:
            data = self._read_readable()
            if tournament_entry_blocks_ticket(data["tournament_entry"], tournament_id):
                return self._pin_unlocked(data)
            return False

    def _pin_unlocked(self, data: dict[str, Any]) -> bool:
        """The stored entry blocked this board: it holds again, until a closed Home or the next recheck."""
        entry = data["tournament_entry"]
        if entry is None:
            return False
        until = time.time() + _ENTRY_RECHECK_SEC
        if entry.get("until") is None or entry["until"] < until:
            data["tournament_entry"] = {**entry, "until": until}
            self._write_unlocked(data)
        return True

    def unreserve_tournament_entry(self) -> dict[str, Any] | None:
        """The ticket tap certainly was not sent: put back the entry the last reservation replaced (none, or another
        tournament's record, which must keep its limit). Returns it."""
        with self._lock:
            data = self._read_readable()
            data["tournament_entry"] = self._replaced_entry
            self._write_unlocked(data)
            return copy.deepcopy(self._replaced_entry)

    def release_tournament_entry(self) -> None:
        """The tournament closed: the next one may be entered."""
        with self._lock:
            data = self._read_readable()
            data["tournament_entry"] = None
            self._write_unlocked(data)

    def activate(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            self._find(data, profile_id)
            data["active_id"] = profile_id
            self._write_unlocked(data)
            return copy.deepcopy(data)

    def clear_queued(self, profile_id: str | None = None) -> dict[str, Any]:
        """Clear `queued_id` (if `profile_id` is None or matches current `queued_id`)."""
        with self._lock:
            data = self._read_unlocked()
            if data["queued_id"] is not None and (profile_id is None or data["queued_id"] == profile_id):
                data["queued_id"] = None
                self._write_unlocked(data)
            return copy.deepcopy(data)

    def set_baseline_wave(self, profile_id: str, highest_wave: int) -> dict[str, Any]:
        wave = _require_int(highest_wave, "highest_wave", 0, 10_000_000)
        with self._lock:
            data = self._read_unlocked()
            _, prof = self._find(data, profile_id)
            prof["runtime"]["baseline_highest_wave"] = wave
            self._write_unlocked(data)
            return copy.deepcopy(prof)

    def record_run_ended(self, profile_id: str, record: dict[str, Any]) -> dict[str, Any]:
        """Update runtime counters, detect push PBs, and queue `then` transition if finished."""
        with self._lock:
            data = self._read_unlocked()
            _, prof = self._find(data, profile_id)
            rt = prof["runtime"]
            rt["runs_completed"] = int(rt.get("runs_completed", 0)) + 1
            rt["last_completed_at"] = record.get("ended_at") or record.get("ts") or datetime.now().isoformat(timespec="seconds")
            rt["last_result"] = _clean_last_result({**record, "ended_at": rt["last_completed_at"]})

            def _opt_int(val: Any) -> int | None:
                return val if isinstance(val, int) and not isinstance(val, bool) else None

            wave, highest, rec_base = _opt_int(record.get("wave")), _opt_int(record.get("highest_wave")), _opt_int(record.get("baseline_highest_wave"))
            baseline = rt.get("baseline_highest_wave") if rt.get("baseline_highest_wave") is not None else rec_base
            new_pb = prof["kind"] == "push" and wave is not None and baseline is not None and wave > baseline
            candidates = [v for v in (baseline, wave, highest) if v is not None]
            if candidates:
                rt["baseline_highest_wave"] = max(candidates)
            if prof["kind"] == "tournament" and isinstance(record.get("tourney_cycle"), str) and record["tourney_cycle"].strip():
                rt["last_tourney_cycle"] = record["tourney_cycle"].strip()

            max_runs = int(prof.get("max_runs", 0) or 0)
            max_runs_reached = max_runs > 0 and rt["runs_completed"] >= max_runs
            goal_completed = new_pb
            if goal_completed:
                prof["enabled"] = False
                rt["goal_done"] = True

            transition_to = None
            then_id = prof.get("then")
            then_prof = next((p for p in data["profiles"] if p["id"] == then_id), None)
            if then_prof is not None and then_prof["kind"] == "tournament" and not then_prof["enabled"]:
                then_prof = None  # Auto Tournament off: never queued automatically
            if (max_runs_reached or goal_completed) and then_prof is not None:
                transition_to = then_id
                if data["queued_id"] is None:
                    data["queued_id"] = then_id

            self._write_unlocked(data)
            return {
                "profile": copy.deepcopy(prof),
                "runs_completed": rt["runs_completed"],
                "new_pb": new_pb,
                "goal_completed": goal_completed,
                "max_runs_reached": max_runs_reached,
                "transition_to": transition_to,
            }

    def reset_runtime(self, profile_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._read_unlocked()
            _, prof = self._find(data, profile_id)
            prof["runtime"] = _default_runtime()
            self._write_unlocked(data)
            return copy.deepcopy(prof)
