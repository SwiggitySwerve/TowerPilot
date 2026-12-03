"""Wave watch, HUD metadata, live coins and run start/end bookkeeping.

Moved verbatim from towerpilot/collector.py; every method keeps `self` and its attribute names.
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from towerpilot import detectors, run_rules

_HUD_META_SCAN_INTERVAL_SEC = 15.0


class RunObserverMixin:
    """Wave watch, HUD metadata, live coins and run start/end bookkeeping."""

    def reset_runs_restarted(self) -> None:
        with self._lock:
            self._nav.runs_restarted = 0
            snap = self._profile_store.snapshot()
            for pid in {snap.get("active_id"), snap.get("queued_id")}:
                if not pid:
                    continue
                prof = self._profile_store.get(pid)
                if prof is not None and int((prof.get("runtime") or {}).get("runs_completed", 0) or 0) > 0:
                    prof["runtime"]["runs_completed"] = 0
                    self._profile_store.upsert(prof)
            if self._nav.hold_reason == "max_runs":
                self._nav.clear_hold(profile=True)
                if self.running:
                    self._nav.nav_state = "watching"
            self.log("Run counter reset to 0", event="run_count_reset")

    def runs_ledger(self, limit: int = 50) -> dict[str, Any]:
        with self._lock:
            base = self._telemetry.runs_ledger(limit=1000)
            hist = self._history_store.snapshot().get("runs") or []
            if not hist:
                return {"runs": base["runs"][:limit], "by_tier": base["by_tier"]}
            merged = run_rules.newest_first(run_rules.merge_battle_history_runs(base["runs"], hist))
            return {
                "runs": merged[:limit],
                "by_tier": run_rules.summarize_by_tier(merged),
            }

    def _reset_live_coins(self) -> None:
        self._run_start_coins = None
        self._run_start_coins_at = None
        self._low_coins_streak = 0
        self._high_coins_streak = 0
        self._pending_coin_val = None
        self._coins_rebased_low = False
        self.current_coins = None
        self.current_coins_raw = None
        self.live_coins_per_hour = None
        self.live_coins_per_hour_fmt = None
        self._battle_is_tournament = False

    def _on_battle_started(self, *, exact: bool, tier: int | None, kind: str) -> None:
        self._run_started_at = time.time()
        self._run_start_exact = exact
        self._reset_live_coins()
        if exact or kind in ("home_battle", "tournament_entry"):  # every new run starts without the previous run's wave
            self.current_wave = None
        if kind in ("home_battle", "home_resume", "tournament_entry"):
            self._stats_logged_for_run = False
        if exact or kind in ("home_resume", "tournament_entry"):  # confirmed or dispatched start of a new run
            self._nav.settled_run_credited = False
        if kind == "tournament_entry":
            self._battle_is_tournament = True
        if tier is not None or kind == "tournament_entry":
            self.current_tier = tier

    def _step_wave_watch(self, frame: np.ndarray, now: float) -> None:
        """Passively read current wave every ~5s and alert if the emulator freezes."""
        if now - self._wave_last_scan < self._wave_scan_interval_sec:
            return
        self._wave_last_scan = now
        try:
            wave, labelled = detectors.read_wave_reading(frame)
        except Exception:
            return
        if wave is None:
            return
        # A run's wave only rises (a new run resets current_wave): a lower bare number is a misread panel amount
        if not labelled and self.current_wave is not None and wave < self.current_wave:
            return

        if self.current_wave is None or wave != self.current_wave:
            was_frozen = self.frozen
            self.current_wave = wave
            self._wave_changed_at = now
            self.frozen = False
            self._freeze_notified = False
            if was_frozen:
                self.log(f"Battle resumed at Wave {wave}", event="battle_unfrozen", wave=wave)
            return

        freeze_min = int(self._rules_cfg().get("freeze_timeout_min", 10) or 0)
        if freeze_min > 0 and (now - self._wave_changed_at) >= freeze_min * 60.0:
            if not self.frozen:
                self.frozen = True
                self.log(
                    f"Battle frozen at Wave {wave} for {freeze_min}+ min",
                    event="battle_frozen",
                    wave=wave,
                    minutes=freeze_min,
                )
            if not self._freeze_notified:
                self._freeze_notified = True
                self._notify(f"Battle frozen at Wave {wave} for {freeze_min}+ min")

    def _step_hud_meta(self, frame: np.ndarray, now: float) -> None:
        """Passively read battle Tier + top-left HUD coin balance every ~15s for live Coins/hr."""
        if now - self._hud_meta_last_scan < _HUD_META_SCAN_INTERVAL_SEC:
            return
        self._hud_meta_last_scan = now
        try:
            meta = detectors.read_battle_hud_meta(frame)
        except Exception:
            return
        if meta.get("tournament"):
            self._battle_is_tournament = True
        tier = meta.get("tier")
        if isinstance(tier, int) and self.current_tier is None:
            self.current_tier = tier
        coins = meta.get("coins")
        coins_raw = meta.get("coins_raw")
        if isinstance(coins, (int, float)) and coins >= 0:
            cval = float(coins)
            now_wall = time.time()
            fmt_raw = str(coins_raw) if coins_raw else run_rules.format_coins(cval)

            if self._run_start_coins is None:
                self._run_start_coins = cval
                self._run_start_coins_at = now_wall
                self._low_coins_streak = 0
                self._high_coins_streak = 0
                self._pending_coin_val = None
                self.current_coins = cval
                self.current_coins_raw = fmt_raw
                return

            def _consistent_pending(val: float) -> bool:
                p = self._pending_coin_val
                return p is not None and (p == 0.0 if val == 0.0 else abs(val - p) / max(val, p, 1.0) <= 0.15)

            # Lower reading: require 3 consecutive consistent readings before rebasing (blocks 1-2 frame OCR dips,
            # while allowing a genuinely bad high initial baseline like 662.5T -> 66.25T to self-heal).
            if cval < self._run_start_coins or (self.current_coins is not None and cval < self.current_coins):
                self._high_coins_streak = 0
                self._low_coins_streak = (self._low_coins_streak + 1) if _consistent_pending(cval) else 1
                self._pending_coin_val = cval
                if self._low_coins_streak >= 3:
                    self._coins_rebased_low = True  # possibly onto suffix-less misreads: guard jumps for the rest of the run
                    self._run_start_coins = cval
                    self._run_start_coins_at = now_wall
                    self._low_coins_streak = 0
                    self._pending_coin_val = None
                    self.current_coins = cval
                    self.current_coins_raw = fmt_raw
                    self.live_coins_per_hour = None
                    self.live_coins_per_hour_fmt = None
                return

            # Upward jump > 1.5x: require 2 consecutive consistent readings before accepting (blocks 1-frame spikes
            # while allowing a bad low initial baseline like 6.25T -> 66.25T or long-pause growth to recover). Guarded
            # whenever the reading passes 1e6 or the balance was rebased downward, so a rebase onto suffix-less reads
            # ('65.7', '850.00') never lets the real 65.8T / 850K count as earnings, while ordinary early growth below
            # 1e6 is not held back.
            if (
                self.current_coins is not None
                and cval > self.current_coins * 1.5
                and (cval > 1e6 or self._coins_rebased_low)
            ):
                self._low_coins_streak = 0
                self._high_coins_streak = (self._high_coins_streak + 1) if _consistent_pending(cval) else 1
                self._pending_coin_val = cval
                if self._high_coins_streak < 2:
                    return
                self._high_coins_streak = 0
                self._pending_coin_val = None
                # Confirmed upward jump (>1.5x): always rebase cleanly so a decimal-drop misread
                # (e.g. 6.62T -> 662T twice) never inflates Coins/hr as fake earnings.
                self._run_start_coins = cval
                self._run_start_coins_at = now_wall
                self.current_coins = cval
                self.current_coins_raw = fmt_raw
                self.live_coins_per_hour = None
                self.live_coins_per_hour_fmt = None
                return

            self._low_coins_streak = 0
            self._high_coins_streak = 0
            self._pending_coin_val = None
            self.current_coins = cval
            self.current_coins_raw = fmt_raw
            if self._run_start_coins_at is not None:
                dt = now_wall - self._run_start_coins_at
                delta = cval - self._run_start_coins
                if dt >= 60.0 and delta > 0:
                    cph = delta / (dt / 3600.0)
                    self.live_coins_per_hour = cph
                    self.live_coins_per_hour_fmt = run_rules.format_coins(cph)

    def _record_run_ended(self, frame: np.ndarray) -> dict[str, Any] | None:
        """Passively scrape GAME STATS once per run end, log to telemetry, and notify."""
        if self._stats_logged_for_run:
            return None
        try:
            parsed = detectors.read_end_stats(frame)
        except Exception:
            parsed = None
        if not parsed:
            return None

        self._stats_logged_for_run = True
        now_wall = time.time()
        duration_sec: float | None = None
        duration_exact = bool(self._run_start_exact)
        if self._run_started_at is not None and now_wall >= self._run_started_at:
            duration_sec = round(now_wall - self._run_started_at, 1)
        self._run_started_at = None
        self._run_start_exact = False
        self._reset_live_coins()

        tier = parsed["tier"] if parsed.get("tier") is not None else self.current_tier
        wave = parsed["wave"] if parsed.get("wave") is not None else self.current_wave
        self.current_wave = None  # recorded: the next run (however it starts) begins from no wave, not this one's
        if tier is not None:
            self.current_tier = tier

        total_coins = parsed.get("total_coins")
        coins_per_hour: float | None = None
        if (
            duration_exact
            and parsed.get("coins_verified", True)
            and isinstance(total_coins, (int, float))
            and total_coins > 0
            and duration_sec is not None
            and duration_sec >= 30.0
        ):
            coins_per_hour = total_coins / (duration_sec / 3600.0)

        rules = self._rules_cfg()
        snap = self._profile_store.snapshot()
        active_prof = self._profile_store.get(snap.get("active_id"))
        profile_label = (
            active_prof["name"]
            if active_prof is not None
            else str(rules.get("profile_name") or "").strip()
        )
        profile_id = active_prof["id"] if active_prof is not None else None
        record: dict[str, Any] = {
            "ts": round(now_wall, 3),
            "iso": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now_wall)),
            "event": "run_ended",
            "tier": tier,
            "wave": wave,
            "highest_wave": parsed.get("highest_wave"),
            "killed_by": parsed.get("killed_by"),
            "coins_raw": parsed.get("coins_raw"),
            "ad_coins_raw": parsed.get("ad_coins_raw"),
            "total_coins_raw": parsed.get("total_coins_raw"),
            "coins_earned": parsed.get("coins_earned"),
            "ad_coins_earned": parsed.get("ad_coins_earned"),
            "total_coins": total_coins,
            "coins_verified": bool(parsed.get("coins_verified", False)),
            "duration_sec": duration_sec,
            "duration_exact": duration_exact,
            "coins_per_hour": coins_per_hour,
            "coins_per_hour_fmt": run_rules.format_coins(coins_per_hour) if coins_per_hour else None,
            "profile": profile_label,
            "profile_id": profile_id,
            "profile_name": profile_label or None,
        }
        summary = run_rules.format_death_toast(record)
        record["msg"] = f"Run ended: {summary}"

        self.log(
            record["msg"],
            event="run_ended",
            profile_id=profile_id,
            profile_name=profile_label or None,
            tier=tier,
            wave=wave,
            highest_wave=parsed.get("highest_wave"),
            killed_by=parsed.get("killed_by"),
            coins_raw=parsed.get("coins_raw"),
            ad_coins_raw=parsed.get("ad_coins_raw"),
            total_coins_raw=parsed.get("total_coins_raw"),
            coins_earned=parsed.get("coins_earned"),
            ad_coins_earned=parsed.get("ad_coins_earned"),
            total_coins=total_coins,
            coins_verified=bool(parsed.get("coins_verified", False)),
            duration_sec=duration_sec,
            duration_exact=duration_exact,
            coins_per_hour=coins_per_hour,
            coins_per_hour_fmt=record["coins_per_hour_fmt"],
            profile=profile_label,
        )
        if bool(rules.get("notify_on_death", True)):
            self._notify(summary)
        return record
