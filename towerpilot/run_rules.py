"""Pure run-restart rules, GAME STATS parser, coin-suffix math, and JSONL run ledger.

Zero external dependencies, zero I/O in decision helpers, zero extra threads.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

# The Tower coin/currency suffixes (case-sensitive for q/Q and s/S).
_COIN_SUFFIXES: dict[str, float] = {
    "": 1.0,
    "K": 1e3,
    "k": 1e3,
    "M": 1e6,
    "m": 1e6,
    "B": 1e9,
    "b": 1e9,
    "T": 1e12,
    "t": 1e12,
    "q": 1e15,
    "Q": 1e18,
    "s": 1e21,
    "S": 1e24,
    "O": 1e27,
    "o": 1e27,
    "N": 1e30,
    "n": 1e30,
    "D": 1e33,
    "d": 1e33,
}

_FORMAT_UNITS: tuple[tuple[float, str], ...] = (
    (1e33, "D"),
    (1e30, "N"),
    (1e27, "O"),
    (1e24, "S"),
    (1e21, "s"),
    (1e18, "Q"),
    (1e15, "q"),
    (1e12, "T"),
    (1e9, "B"),
    (1e6, "M"),
    (1e3, "K"),
)

_HHMM_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# Match numeric amounts like "11.84T", "5.90T", "950K", "1,234", "4.2q", "1.5Q", "3.1s", "2.8S"
# followed by optional coin-icon OCR noise (@, ©, C, G, O after space).
_COIN_TOKEN_RE = re.compile(r"(\d[\d,]*(?:\.\d+)?)\s*([kKmMbBtTqQsSoOnNdD])?(?=\s|$|[+=@©()])")


def valid_hhmm(value: str) -> bool:
    return parse_hhmm_minutes(value) is not None


def parse_hhmm_minutes(value: str) -> int | None:
    if not isinstance(value, str):
        return None
    m = _HHMM_RE.match(value.strip())
    if not m:
        return None
    return int(m.group(1)) * 60 + int(m.group(2))


def in_time_window(now_local: datetime, start_hhmm: str, end_hhmm: str) -> bool:
    """True when `now_local` falls inside [start, end), supporting midnight wrap."""
    start = parse_hhmm_minutes(start_hhmm)
    end = parse_hhmm_minutes(end_hhmm)
    if start is None or end is None or start == end:
        return False
    cur = now_local.hour * 60 + now_local.minute
    if start < end:
        return start <= cur < end
    return cur >= start or cur < end


def parse_coins(raw: str | None) -> float | None:
    """Parse a Tower currency string such as '17.75T' or '4.20q' into a float."""
    if not raw or not isinstance(raw, str):
        return None
    cleaned = raw.strip().replace(",", "")
    m = re.match(r"^(\d+(?:\.\d+)?)\s*([kKmMbBtTqQsSoOnNdD])?$", cleaned)
    if not m:
        return None
    try:
        base = float(m.group(1))
    except ValueError:
        return None
    suffix = m.group(2) or ""
    mult = _COIN_SUFFIXES.get(suffix)
    if mult is None or not math.isfinite(base):
        return None
    val = base * mult
    return val if math.isfinite(val) else None


def format_coins(value: float | None) -> str:
    """Format a coin amount compactly using The Tower's suffix scale."""
    if value is None or not math.isfinite(value) or value < 0:
        return ""
    if value == 0:
        return "0"
    for threshold, suffix in _FORMAT_UNITS:
        if value >= threshold:
            scaled = value / threshold
            if scaled >= 100:
                return f"{scaled:.1f}{suffix}"
            return f"{scaled:.2f}{suffix}"
    return f"{int(round(value))}"


def format_duration_compact(sec: float | None) -> str:
    if sec is None or not math.isfinite(sec) or sec < 0:
        return ""
    total = int(round(sec))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}h{m:02d}m"
    if m > 0:
        return f"{m}m{s:02d}s"
    return f"{s}s"


# A leading 1 OCR read as I / l ("I.03T"); with the 1 split from its decimals ("1. 03T"), both dropped it (live: "03T")
_LEADING_ONE_RE = r"(?<![A-Za-z\d])[Il](?=\.\d)"


def _extract_coin_equation(coins_text: str) -> tuple[str | None, str | None, str | None]:
    """Extract (coins_raw, ad_coins_raw, total_coins_raw) from the GAME STATS coin line. The line is read as-is and
    with a dropped leading 1 repaired; with both amounts read, a repaired total that adds up wins, then one as read."""
    plain, fixed = _coin_tokens(coins_text, repair=False), _coin_tokens(coins_text, repair=True)
    base, ad, total = (parse_coins(t) for t in plain)
    if base is None or ad is None or plain == fixed:
        return fixed
    if fixed[:2] == plain[:2] and _coins_sum_consistent(base, ad, parse_coins(fixed[2])):
        return fixed
    return plain if _coins_sum_consistent(base, ad, total) else fixed


def _coin_tokens(coins_text: str, *, repair: bool) -> tuple[str | None, str | None, str | None]:
    if not coins_text:
        return None, None, None
    # Focus on the portion starting at the first amount (skip headers like "coins earned ...")
    first_digit = re.search(rf"\d|{_LEADING_ONE_RE}" if repair else r"\d", coins_text)
    if not first_digit:
        return None, None, None
    segment = coins_text[first_digit.start() :]
    # Fix occasional OCR split inside a decimal like "5.9 OT" -> "5.90T"
    segment = re.sub(r"(\d\.\d)\s+[Oo]([kKmMbBtTqQsSoOnNdD])\b", r"\g<1>0\2", segment)
    if repair:
        segment = re.sub(_LEADING_ONE_RE, "1", segment)
        segment = re.sub(r"(\d\.)\s+(\d)", r"\1\2", segment)
    def _fmt(match: re.Match[str]) -> str:
        return f"{match.group(1).replace(',', '')}{match.group(2) or ''}"

    # Split on + and = when present for clearest positional mapping
    if "+" in segment and "=" in segment:
        left, rest = segment.split("+", 1)
        mid, right = rest.split("=", 1)
        found = [_fmt(m) if (m := _COIN_TOKEN_RE.search(part)) else None for part in (left, mid, right)]
        return found[0], found[1], found[2]

    tokens = [_fmt(m) for m in _COIN_TOKEN_RE.finditer(segment)]
    if len(tokens) >= 3:
        return tokens[0], tokens[1], tokens[2]
    if len(tokens) == 1:
        return None, None, tokens[0]
    return None, None, None


def coins_per_hour(total: float | None, duration_sec: float | None, *, exact: bool, verified: bool) -> float | None:
    """A run's Coins/hr: only from a verified total over an exact duration of at least 30 s."""
    if (
        exact
        and verified
        and isinstance(total, (int, float))
        and total > 0
        and isinstance(duration_sec, (int, float))
        and duration_sec >= 30.0
    ):
        return total / (duration_sec / 3600.0)
    return None


def repair_run_coins(record: dict[str, Any]) -> dict[str, Any]:
    """A `run_ended` record stored before the leading-1 repair, its total read without its 1 ("03T" for 1.03T): its line
    as read ("<base> + <ad> = 1. 03T") is re-read by `_extract_coin_equation` and a copy comes back with the repaired
    total and Coins/hr only when that total adds up. Any other record comes back as it is, so a second pass is a no-op."""
    base, ad, total = record.get("coins_raw"), record.get("ad_coins_raw"), record.get("total_coins_raw")
    if not (isinstance(base, str) and isinstance(ad, str) and isinstance(total, str)) or "." in total:
        return record
    coins_raw, ad_raw, total_raw = _extract_coin_equation(f"{base} + {ad} = 1. {total}")
    base_val, ad_val, new_total = parse_coins(base), parse_coins(ad), parse_coins(total_raw)
    if (coins_raw, ad_raw) != (base, ad) or base_val is None or ad_val is None or total_raw == total:
        return record
    if new_total is None or not _coins_sum_consistent(base_val, ad_val, new_total):
        return record
    cph = coins_per_hour(new_total, record.get("duration_sec"), exact=bool(record.get("duration_exact", True)), verified=True)
    return {
        **record,
        "total_coins_raw": total_raw,
        "total_coins": new_total,
        "coins_verified": True,
        "coins_per_hour": cph,
        "coins_per_hour_fmt": format_coins(cph) if cph else None,
    }


def _coins_sum_consistent(base: float | None, ad: float | None, total: float | None) -> bool:
    """Built-in OCR sanity check: base + ad_coins should equal total_coins within rounding."""
    if total is None:
        return False
    if base is None or ad is None:
        return True
    expected = base + ad
    if total == 0 and expected == 0:
        return True
    denom = max(abs(total), abs(expected), 1.0)
    # Two-decimal displayed values can round by ~0.01 of the displayed unit (~2% worst case on small mantissas).
    return abs(expected - total) / denom <= 0.03


def parse_end_stats(upper_text: str, coins_text: str = "") -> dict[str, Any]:
    """Parse OCR text from the GAME STATS modal into structured run metrics."""
    upper = " ".join((upper_text or "").split())
    coins_line = " ".join((coins_text or "").split())

    tier: int | None = None
    m_tier = re.search(r"\bTier\s*[:#-]?\s*(\d{1,3})\b", upper, flags=re.IGNORECASE)
    if m_tier:
        tier = int(m_tier.group(1))

    highest_wave: int | None = None
    m_high = re.search(r"\bHighest\s+Wave\s*[:#-]?\s*([\d,]{1,8})\b", upper, flags=re.IGNORECASE)
    if m_high:
        highest_wave = int(m_high.group(1).replace(",", ""))

    # Match standalone "Wave 8996" (avoid matching "Highest Wave: 9020")
    wave: int | None = None
    for m_wave in re.finditer(r"(?<!Highest\s)\bWave\s*[:#-]?\s*([\d,]{1,8})\b", upper, flags=re.IGNORECASE):
        wave = int(m_wave.group(1).replace(",", ""))
        break

    killed_by: str | None = None
    m_kill = re.search(
        r"\bKilled\s+By\s+(.+?)(?=\s+\b(?:Death|MORE\s+STATS|PERKS|coins|RETRY|HOME)\b|$)",
        upper,
        flags=re.IGNORECASE,
    )
    if m_kill:
        candidate = m_kill.group(1).strip(" :-|.,")
        if candidate:
            killed_by = candidate[:48]

    coins_raw, ad_coins_raw, total_coins_raw = _extract_coin_equation(coins_line)
    coins_val = parse_coins(coins_raw)
    ad_coins_val = parse_coins(ad_coins_raw)
    total_coins_val = parse_coins(total_coins_raw)
    coins_verified = _coins_sum_consistent(coins_val, ad_coins_val, total_coins_val)

    return {
        "tier": tier,
        "wave": wave,
        "highest_wave": highest_wave,
        "killed_by": killed_by,
        "coins_raw": coins_raw,
        "ad_coins_raw": ad_coins_raw,
        "total_coins_raw": total_coins_raw,
        "coins_earned": coins_val,
        "ad_coins_earned": ad_coins_val,
        "total_coins": total_coins_val,
        "coins_verified": coins_verified,
        "raw_upper": upper,
        "raw_coins": coins_line,
    }


def decide_home_action(
    now_local: datetime,
    *,
    runs_restarted: int,
    rules: dict[str, Any],
    detected_tier: int | None = None,
    check_tier: bool = False,
) -> tuple[str, str]:
    """Pure decision for starting a new run (BATTLE or RETRY): ('battle', 'ok') or ('hold', reason)."""
    if bool(rules.get("finish_and_stop", False)):
        return "hold", "finish_and_stop"

    max_runs = int(rules.get("max_runs", 0) or 0)
    if max_runs > 0 and runs_restarted >= max_runs:
        return "hold", "max_runs"

    if bool(rules.get("no_start_enabled", False)):
        start = str(rules.get("no_start_from", "") or "")
        end = str(rules.get("no_start_until", "") or "")
        if in_time_window(now_local, start, end):
            return "hold", "no_start_window"

    if check_tier:
        expected_tier = int(rules.get("expected_tier", 0) or 0)
        if expected_tier > 0 and detected_tier != expected_tier:
            return "hold", "tier_mismatch"

    return "battle", "ok"


def hold_label(
    reason: str | None,
    rules: dict[str, Any],
    runs_restarted: int,
    *,
    detected_tier: int | None = None,
) -> str:
    if reason == "finish_and_stop":
        return "holding (finish & stop)"
    if reason == "max_runs":
        max_runs = int(rules.get("max_runs", 0) or 0)
        return f"holding (max runs {runs_restarted}/{max_runs})"
    if reason == "no_start_window":
        start = str(rules.get("no_start_from", "") or "")
        end = str(rules.get("no_start_until", "") or "")
        return f"holding (quiet {start}-{end})"
    if reason == "tier_mismatch":
        expected_tier = int(rules.get("expected_tier", 0) or 0)
        got = f"T{detected_tier}" if detected_tier is not None else "T?"
        return f"holding (tier {got} != T{expected_tier})"
    return f"holding ({reason})" if reason else ""


def format_death_toast(record: dict[str, Any]) -> str:
    """Build a compact death summary like 'T9 W8996, 3h12m, 17.75T (5.55T/hr), killed by Scatter'."""
    parts: list[str] = []
    head: list[str] = []
    if record.get("tier") is not None:
        head.append(f"T{record['tier']}")
    if record.get("wave") is not None:
        head.append(f"W{record['wave']}")
    if head:
        parts.append(" ".join(head))

    dur = format_duration_compact(record.get("duration_sec"))
    if dur:
        parts.append(dur)

    coins_str = record.get("total_coins_raw") or format_coins(record.get("total_coins"))
    cph = record.get("coins_per_hour")
    if coins_str:
        if cph is not None and cph > 0 and record.get("coins_verified", True):
            parts.append(f"{coins_str} ({format_coins(cph)}/hr)")
        else:
            parts.append(coins_str)

    if record.get("killed_by"):
        parts.append(f"killed by {record['killed_by']}")

    return ", ".join(parts) if parts else "Run ended"


def load_run_ledger(event_log_path: Path | None, *, limit: int = 100) -> list[dict[str, Any]]:
    """Read recent `run_ended` records from logs/events.jsonl, newest first."""
    if event_log_path is None or not event_log_path.is_file():
        return []
    records: list[dict[str, Any]] = []
    try:
        with open(event_log_path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or '"run_ended"' not in line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(item, dict) and item.get("event") == "run_ended":
                    records.append(item)
    except OSError:
        return []
    records.reverse()
    return records[:limit]


def date_sort_key(date_str: str | None) -> tuple[int, int, int]:
    """A Battle History date (M/D/YYYY) as (year, month, day); (0, 0, 0) when missing or unreadable."""
    if not date_str:
        return (0, 0, 0)
    m = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{2,4})$", date_str.strip())
    if not m:
        return (0, 0, 0)
    mo, dy, yr = int(m.group(1)), int(m.group(2)), int(m.group(3))
    if yr < 100:
        yr += 2000
    return (yr, mo, dy)


def newest_first(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Ledger rows newest first: by the run's day (its `ts`, else its Battle History date), then its `ts`; undated
    rows last. The sort is stable, so rows the key cannot tell apart keep their order."""

    def key(run: dict[str, Any]) -> tuple[tuple[int, int, int], float]:
        ts = run.get("ts")
        if isinstance(ts, (int, float)) and not isinstance(ts, bool) and ts > 0:
            try:
                day = datetime.fromtimestamp(ts)
            except (OverflowError, OSError, ValueError):  # a timestamp out of range: fall back to the date
                pass
            else:
                return (day.year, day.month, day.day), float(ts)
        return date_sort_key(run.get("date")), 0.0

    return sorted(runs, key=key, reverse=True)


# A run read this soon after local midnight may carry the day before's date. A watched GAME STATS is read within about
# a minute of the run's end (30 of 30 runs in the real log: 0.1-60.5 s after the battle HUD went), so a read later in
# the day is that day's run; the hour leaves room for a tray restart onto the stats.
_PREV_DAY_WINDOW_SEC = 3600.0


def _end_days(ts: Any) -> tuple[tuple[int, int, int] | None, tuple[int, int, int] | None]:
    """A run's local end day, and the day before it when the run was read within `_PREV_DAY_WINDOW_SEC` after
    midnight, as `date_sort_key` tuples; None for a day it cannot match (both without a readable `ts`)."""
    if not isinstance(ts, (int, float)) or isinstance(ts, bool) or ts <= 0:
        return None, None
    try:
        end = datetime.fromtimestamp(ts)
    except (OverflowError, OSError, ValueError):
        return None, None
    midnight = end.replace(hour=0, minute=0, second=0, microsecond=0)
    if (end - midnight).total_seconds() >= _PREV_DAY_WINDOW_SEC:
        return (end.year, end.month, end.day), None
    prev = end - timedelta(days=1)
    return (end.year, end.month, end.day), (prev.year, prev.month, prev.day)


# A live tournament row's duration runs from nav's verified entry to TOURNAMENT STATS (12/8: 1284 s against the game's
# 1200 s); further off than this it is another tournament
_TOURNAMENT_DURATION_TOLERANCE = 0.25


def _closest_history_row(
    run: dict[str, Any], history_runs: list[dict[str, Any]], taken: set[int], day: tuple[int, int, int],
) -> int | None:
    """The free Battle History row on `day` with the run's tier and wave whose coins are closest to the run's (within
    5%); a row whose coins either side cannot compare ranks behind every numeric match, closest duration first.

    A live tournament row (TOURNAMENT STATS is not read: no tier, wave or coins) takes only a tournament row, on its
    tier and wave where it has them: among the day's tournaments, the closest duration within
    `_TOURNAMENT_DURATION_TOLERANCE`, else (no duration) the day's oldest free row: tournaments match oldest first, so
    a later one not synced yet never takes an earlier one's row."""
    r_coins, r_dur = run.get("total_coins"), run.get("duration_sec")
    tournament = bool(run.get("tournament"))
    best_idx: int | None = None
    best_key: tuple[int, float] | None = None
    for idx, h in enumerate(history_runs):
        if idx in taken:
            continue
        if tournament:
            if not h.get("tournament") or any(
                run.get(k) is not None and h.get(k) != run.get(k) for k in ("tier", "wave")
            ):
                continue
        elif h.get("tier") != run.get("tier") or h.get("wave") != run.get("wave"):
            continue
        if date_sort_key(h.get("date")) != day:
            continue
        h_coins, h_dur = h.get("total_coins"), h.get("duration_sec")
        if isinstance(r_coins, (int, float)) and isinstance(h_coins, (int, float)) and r_coins > 0 and h_coins > 0:
            diff = abs(float(r_coins) - float(h_coins)) / max(float(r_coins), float(h_coins))
            if diff > 0.05:
                continue
            key = (0, diff)
        elif isinstance(r_dur, (int, float)) and isinstance(h_dur, (int, float)) and h_dur > 0:
            off = abs(float(r_dur) - float(h_dur))
            if tournament and off > _TOURNAMENT_DURATION_TOLERANCE * float(h_dur):
                continue
            key = (1, off)
        else:
            key = (2, -float(idx) if tournament else 0.0)  # rows come newest first: a tournament's oldest free row
        if best_key is None or key < best_key:
            best_idx, best_key = idx, key
    return best_idx


def merge_battle_history_runs(
    live_runs: list[dict[str, Any]],
    history_runs: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Reconcile GAME STATS `run_ended` records with authoritative Battle History rows.

    - When a `run_ended` row matches a Battle History row on (tier, wave), compatible
      coins (within 5% when both present) and date, enrich it with the game's true `coins_per_hour`,
      exact `duration_sec`, `cells`, and `duration_exact=True` so restart-clipped timings
      are repaired automatically.
    - Non-matching Battle History entries are appended so historical runs & Measured Coins/hr
      populate immediately even for runs completed before TowerPilot was watching.

    The game dates a Battle History row by the run's local end date (M/D/YYYY, no time). Every run first matches
    on the day of its `ts` (when its GAME STATS was read); only then may a run still unmatched take a row from the
    day before, and only when it was read shortly after midnight (`_PREV_DAY_WINDOW_SEC`), so a run never takes
    another day's row from that day's own run. Among a day's rows the closest coins win. A run without a readable
    `ts` matches nothing.
    """
    days = [_end_days(run.get("ts")) for run in live_runs]
    matches: dict[int, int] = {}
    # Runs come newest first; tournaments match oldest first (see _closest_history_row)
    order = [i for i, r in enumerate(live_runs) if not r.get("tournament")]
    order += [i for i, r in reversed(list(enumerate(live_runs))) if r.get("tournament")]
    for pass_idx in (0, 1):
        for i in order:
            run = live_runs[i]
            day = days[i][pass_idx]
            if i in matches or day is None:
                continue
            idx = _closest_history_row(run, history_runs, set(matches.values()), day)
            if idx is not None:
                matches[i] = idx
    matched_hist_indices = set(matches.values())
    merged: list[dict[str, Any]] = []

    for i, run in enumerate(live_runs):
        item = dict(run)
        best_idx = matches.get(i)
        if best_idx is not None:
            h = history_runs[best_idx]
            if h.get("cells_raw") is not None:
                item["cells_raw"] = h["cells_raw"]
                item["cells"] = h.get("cells")
            if h.get("date") and not item.get("date"):
                item["date"] = h["date"]
            for key in ("tier", "wave"):  # a live tournament row has neither
                if item.get(key) is None and h.get(key) is not None:
                    item[key] = h[key]
            # GAME STATS coin read missed: take the coins from the matched Battle History row
            if item.get("total_coins") is None and isinstance(h.get("total_coins"), (int, float)):
                item["total_coins"] = h["total_coins"]
                item["total_coins_raw"] = h.get("total_coins_raw")
                item["coins_verified"] = bool(h.get("coins_verified", True))
            if h.get("tournament"):
                item["tournament"] = True
            # Repair inexact/missing or materially drifted (>5%) duration & Coins/hr from authoritative Battle History
            live_dur = item.get("duration_sec")
            hist_dur = h.get("duration_sec")
            drifted = (
                isinstance(live_dur, (int, float))
                and isinstance(hist_dur, (int, float))
                and hist_dur > 0
                and abs(float(live_dur) - float(hist_dur)) / float(hist_dur) > 0.05
            )
            if (not item.get("duration_exact", True) or item.get("coins_per_hour") is None or drifted) and hist_dur:
                item["duration_sec"] = hist_dur
                item["duration_exact"] = True
                if h.get("coins_per_hour") is not None:
                    item["coins_per_hour"] = h["coins_per_hour"]
                    item["coins_per_hour_fmt"] = h.get("coins_per_hour_fmt") or format_coins(h["coins_per_hour"])
                ts = item.get("ts")
                if isinstance(ts, (int, float)) and not isinstance(ts, bool):
                    item["started_at"] = round(float(ts) - float(hist_dur), 3)
                item["reconciled_from_history"] = True
        merged.append(item)

    # Append unmatched Battle History rows (already newest-first)
    for idx, h in enumerate(history_runs):
        if idx not in matched_hist_indices:
            merged.append(dict(h))

    return merged


def summarize_by_tier(runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Aggregate completed runs by (tier, profile) to measure real Coins/hr."""
    buckets: dict[tuple[int, bool, str], list[dict[str, Any]]] = {}
    for run in runs:
        tier = run.get("tier")
        if not isinstance(tier, int) or isinstance(tier, bool):
            continue
        tournament = bool(run.get("tournament", False))
        profile = str(run.get("profile") or ("Tournament" if tournament else "")).strip()
        buckets.setdefault((tier, tournament, profile), []).append(run)

    summary: list[dict[str, Any]] = []
    for (tier, tournament, profile), items in sorted(buckets.items(), key=lambda kv: (-kv[0][0], kv[0][1], kv[0][2])):
        waves = [r["wave"] for r in items if isinstance(r.get("wave"), int) and not isinstance(r.get("wave"), bool)]
        durs = [
            float(r["duration_sec"])
            for r in items
            if r.get("duration_exact", True)
            and isinstance(r.get("duration_sec"), (int, float))
            and r["duration_sec"] > 0
        ]
        # Sum total coins and duration, plus per-run rates, across runs with verified coins & exact duration
        cph_coins = 0.0
        cph_sec = 0.0
        run_cphs: list[float] = []
        for r in items:
            tc = r.get("total_coins")
            dur = r.get("duration_sec")
            if (
                r.get("duration_exact", True)
                and r.get("coins_verified", True)
                and isinstance(tc, (int, float))
                and tc > 0
                and isinstance(dur, (int, float))
                and dur >= 30.0
            ):
                cph_coins += float(tc)
                cph_sec += float(dur)
                run_cphs.append(float(tc) / (float(dur) / 3600.0))

        cph = (cph_coins / (cph_sec / 3600.0)) if cph_sec > 0 else None
        median_cph = float(statistics.median(run_cphs)) if run_cphs else None
        max_cph = max(run_cphs) if run_cphs else None
        summary.append(
            {
                "tier": tier,
                "tournament": tournament,
                "profile": profile,
                "runs": len(items),
                "avg_wave": int(round(sum(waves) / len(waves))) if waves else None,
                "median_wave": int(round(statistics.median(waves))) if waves else None,
                "best_wave": max(waves) if waves else None,
                "avg_duration_sec": round(sum(durs) / len(durs), 1) if durs else None,
                "coins_per_hour": cph,
                "coins_per_hour_fmt": format_coins(cph) if cph is not None else None,
                "median_coins_per_hour": median_cph,
                "median_coins_per_hour_fmt": format_coins(median_cph) if median_cph is not None else None,
                "max_coins_per_hour": max_cph,
                "max_coins_per_hour_fmt": format_coins(max_cph) if max_cph is not None else None,
            }
        )
    return summary
