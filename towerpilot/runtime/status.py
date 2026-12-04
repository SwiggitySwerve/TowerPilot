"""The /api/status payload and the status-shaped read accessors.

Moved verbatim from towerpilot/collector.py; every method keeps `self` and its attribute names.
"""
from __future__ import annotations

import time
from typing import Any

from towerpilot import detectors
from towerpilot.battle_menu import HOME_ENTRY_TASKS
from towerpilot.nav import run_outlook
from towerpilot.profiles import auto_tournament_on, done_reason, presets_match, preview_next, should_direct_retry, tier_matches
from towerpilot.routines import registry as routine_registry

_OFF_BATTLE_SCREENS = frozenset({"home", "cards", "modules"})  # nav screens that are known to be outside a run


class StatusMixin:
    """The /api/status payload and the status-shaped read accessors."""

    def _attach_history_meta(self, st: dict[str, Any]) -> dict[str, Any]:
        hsnap = self._history_store.snapshot()
        st["history_synced_at"] = hsnap.get("synced_at")
        st["history_count"] = len(hsnap.get("runs") or [])
        return st

    def battle_menu_status(self) -> dict[str, Any]:
        with self._lock:
            st = self._attach_history_meta(self._battle_menu.status())
            now_mono = time.monotonic()
            rcfg = self._routines_cfg()
            next_auto: dict[str, float | None] = {}
            for spec in routine_registry.auto_specs():
                key, task = spec.auto.flag_key, spec.id
                runs_here = self.battle_live or task in HOME_ENTRY_TASKS  # Event / Guild also run from Home
                if self.running and runs_here and bool(rcfg.get(key, False)):
                    due = self._auto_routine_next_at[task]
                    next_auto[task] = max(0.0, round(due - now_mono, 1))
                else:
                    next_auto[task] = None
            st["next_auto_sec"] = next_auto
            st["last_results"] = self._battle_menu.last_results_snapshot()
            return st

    def scan_status(self) -> dict[str, Any]:
        with self._lock:
            return self._scanner.status()

    def _effective_battle_live(self) -> bool:
        battle_live = self.battle_live
        if not self.running or self._last_battle_state is None:
            preview = getattr(self._frames, "last_frame", None)
            if preview is not None:
                menu_state = detectors.side_menu_state(preview)
                battle_live = (not self._cfg["safety"]["battle_only"]) or menu_state in ("closed", "open")
        return bool(battle_live)

    @property
    def flow_status(self) -> str:
        return self._nav.nav_state

    @flow_status.setter
    def flow_status(self, value: str) -> None:
        self._nav.nav_state = value

    @property
    def flow_hold_reason(self) -> str | None:
        return self._nav.hold_reason

    @flow_hold_reason.setter
    def flow_hold_reason(self, value: str | None) -> None:
        self._nav.hold_reason = value

    @property
    def flow_pending_action(self) -> tuple[str, Any, float] | None:
        return self._nav.pending_action

    @flow_pending_action.setter
    def flow_pending_action(self, value: tuple[str, Any, float] | None) -> None:
        self._nav.pending_action = value

    @property
    def flow_last_scan(self) -> float:
        return self._nav.last_scan

    @flow_last_scan.setter
    def flow_last_scan(self, value: float) -> None:
        self._nav.last_scan = value

    @property
    def flow_cooldown_until(self) -> float:
        return self._nav.cooldown_until

    @flow_cooldown_until.setter
    def flow_cooldown_until(self, value: float) -> None:
        self._nav.cooldown_until = value

    @property
    def runs_restarted(self) -> int:
        return self._nav.runs_restarted

    @runs_restarted.setter
    def runs_restarted(self, value: int) -> None:
        self._nav.runs_restarted = value

    @property
    def runs_logged(self) -> int:
        return int(self._telemetry.snapshot()["all_time"]["runs_completed"])

    def status(self) -> dict[str, Any]:
        """Minimal status payload matching the shared /api/status contract."""
        availability = self.routine_availability()  # may OCR the preview: outside the collector lock
        with self._lock:
            now = time.monotonic()
            mode = self._cfg["mode"]
            ad_cfg = self._cfg["ad_gems"]
            fg_cfg = self._cfg["floating_gems"]

            fw, fh = self._frames.last_frame_size or (
                self._cfg["screen"]["width"],
                self._cfg["screen"]["height"],
            )

            # Refresh battle HUD indicator passively from latest preview frame when idle
            battle_live = self.battle_live
            menu_state = self.menu_state
            blocker = self.foreground_blocker
            if not self.running:
                preview = getattr(self._frames, "last_frame", None)
                if preview is not None:
                    menu_state = detectors.side_menu_state(preview)
                    battle_live = (not self._cfg["safety"]["battle_only"]) or menu_state in ("closed", "open")
                    if battle_live:
                        self.foreground_blocker = None
                        blocker = None

            ad_status = "off" if not ad_cfg["enabled"] else (self.ad_status if self.running else "stopped")
            fg_status = "off" if not fg_cfg["enabled"] else (self.fg_status if self.running else "stopped")
            flow_cfg = self._cfg.get("run_flow", {})
            flow_any = self._flow_any_enabled(flow_cfg)
            flow_status = "off" if not flow_any else (self._nav.nav_state if self.running else "stopped")
            rules_cfg = self._rules_cfg()
            elapsed_sec: float | None = None
            if battle_live and self._run_started_at is not None:
                elapsed_sec = max(0.0, round(time.time() - self._run_started_at, 1))

            store_snap = self._profile_store.snapshot()
            by_id = {p["id"]: p for p in store_snap.get("profiles") or []}
            active_id = store_snap.get("active_id")
            queued_id = store_snap.get("queued_id")
            active_prof = by_id.get(active_id)
            queued_prof = by_id.get(queued_id)
            nxt = preview_next(
                self._now_local_fn(), store_snap,
                tournament_open=self._nav.tournament_enterable,
                global_finish_and_stop=bool(rules_cfg.get("finish_and_stop", False)),
            )
            next_prof = by_id.get(nxt["id"])
            if nxt["hold"] is None:
                # Same global run-start rules navigation applies before BATTLE / RETRY.
                rule_hold = self._nav.legacy_guard(
                    rules_cfg, profile=next_prof, detected_tier=self.current_tier, check_tier=False, has_tier_arrows=False,
                )
                if rule_hold is not None:
                    nxt = {**nxt, "source": None, "hold": rule_hold}
            # nav's GAME STATS guard and RETRY decision, from the same functions and arguments nav.step uses.
            tier_hold = self._nav.legacy_guard(
                rules_cfg, profile=next_prof or active_prof, detected_tier=self.current_tier,
                check_tier=True, has_tier_arrows=False,
            )
            retry_ok = should_direct_retry(
                active_prof, next_prof, hold_reason=nxt["hold"] or tier_hold,
                presets_verified=next_prof is not None and presets_match(
                    next_prof, self._nav.verified_cards_preset, self._nav.verified_modules_preset,
                ),
                tier_verified=next_prof is not None and tier_matches(
                    next_prof, self.current_tier, ceiling_reached=self._nav.ceiling_tier_reached,
                ),
                queue_pending=(bool(queued_id) and (next_prof is None or queued_id != next_prof["id"]))
                or self._nav.tournament_check_due(store_snap),
            )

            metrics_snap = self._telemetry.snapshot()
            all_time = metrics_snap["all_time"]
            screen_name = (
                "battle"
                if (not self.running and menu_state in ("closed", "open") and self._nav.current_screen == "unknown")
                else self._nav.current_screen
            )

            return {
                "running": self.running,
                "mode": mode,
                "ad_gems": {
                    "enabled": bool(ad_cfg["enabled"]),
                    "timer_interval_sec": float(ad_cfg["timer_interval_sec"]),
                    "status": ad_status,
                    "next_timer_sec": max(0.0, round(self.ad_next_timer_at - now, 1))
                    if self.running and mode == "timer" and ad_cfg["enabled"]
                    else None,
                    "count": self.ad_count,
                },
                "floating_gems": {
                    "enabled": bool(fg_cfg["enabled"]),
                    "timer_interval_sec": float(fg_cfg["timer_interval_sec"]),
                    "status": fg_status,
                    "next_timer_sec": max(0.0, round(self.fg_next_timer_at - now, 1))
                    if self.running and mode == "timer" and fg_cfg["enabled"]
                    else None,
                    "count": self.fg_count,
                },
                "run_flow": {
                    "auto_home": bool(flow_cfg.get("auto_home")),
                    "auto_battle": bool(flow_cfg.get("auto_battle")),
                    "auto_retry": bool(flow_cfg.get("auto_retry")),
                    "auto_resume": bool(flow_cfg.get("auto_resume")),
                    "status": flow_status,
                    "runs_restarted": self._nav.runs_restarted,
                    "holding": bool(self._nav.hold_reason),
                    "hold_reason": self._nav.hold_reason,
                    "runs_logged": int(all_time["runs_completed"]),
                },
                "run_rules": {
                    "profile_name": str(rules_cfg.get("profile_name", "")),
                    "finish_and_stop": bool(rules_cfg.get("finish_and_stop", False)),
                    "max_runs": int(rules_cfg.get("max_runs", 0) or 0),
                    "expected_tier": int(rules_cfg.get("expected_tier", 0) or 0),
                    "no_start_enabled": bool(rules_cfg.get("no_start_enabled", False)),
                    "no_start_from": str(rules_cfg.get("no_start_from", "23:00")),
                    "no_start_until": str(rules_cfg.get("no_start_until", "07:00")),
                    "freeze_timeout_min": int(rules_cfg.get("freeze_timeout_min", 10) or 0),
                    "notify_on_death": bool(rules_cfg.get("notify_on_death", True)),
                },
                "profile": {
                    "active_id": active_id,
                    "active_name": active_prof["name"] if active_prof else None,
                    "active_kind": active_prof["kind"] if active_prof else None,
                    "queued_id": queued_id,
                    "queued_name": queued_prof["name"] if queued_prof else None,
                    "auto_continue": bool(store_snap.get("auto_continue", True)),
                    "auto_tournament": auto_tournament_on(store_snap),
                    "next_id": nxt["id"],
                    "next_name": next_prof["name"] if next_prof else None,
                    "next_source": nxt["source"],
                    "next_wait": nxt["wait_reason"],
                    "next_hold": nxt["hold"],
                    "done": {pid: why for pid, p in by_id.items() if (why := done_reason(p)) is not None},
                    "screen": screen_name,
                    "nav_state": self._nav.nav_state,
                    "verified_cards": self._nav.verified_cards_preset,
                    "verified_modules": self._nav.verified_modules_preset,
                },
                "telemetry": {
                    "session_id": self._telemetry.session_id,
                    "iteration_id": self._telemetry.iteration_id,
                    "all_time_gems": int(all_time["total_gems"]),
                    "all_time_runs": int(all_time["runs_completed"]),
                },
                "stream": {
                    "backend": self._frames.active_backend,
                    "frame_size": [int(fw), int(fh)],
                    "error": self._frames.last_error,
                },
                "battle": {
                    "live": bool(battle_live),
                    "menu_state": menu_state,
                    "blocker": blocker,
                    # The last run's wave only; current_wave itself stays for the run ledger and Setup Test.
                    "wave": None if screen_name in _OFF_BATTLE_SCREENS else self.current_wave,
                    "tier": self.current_tier,
                    "elapsed_sec": elapsed_sec,
                    "frozen": self.frozen,
                    "coins_raw": self.current_coins_raw,
                    "live_coins_per_hour": self.live_coins_per_hour,
                    "live_coins_per_hour_fmt": self.live_coins_per_hour_fmt,
                },
                "scan": self._scanner.status(),
                "setup_test": self._setup_tester.status(),
                "routines": {
                    **{spec.auto.flag_key: bool(self._routines_cfg().get(spec.auto.flag_key, False)) for spec in routine_registry.auto_specs()},
                    **{
                        spec.auto.interval_key: int(self._routines_cfg().get(spec.auto.interval_key, spec.auto.default_interval_min) or spec.auto.default_interval_min)
                        for spec in routine_registry.auto_specs()
                    },
                    "availability": availability,
                    "claim_queue": list(self._claim_queue),
                    "claim_all_active": self.claim_all_active(),
                    "catalog": routine_registry.catalog(),
                },
                "battle_menu": self.battle_menu_status(),
                "run_outlook": run_outlook(
                    running=self.running, flow=flow_cfg, screen=screen_name, resume_pending=self._nav.resume_pending,
                    hold_reason=self._nav.hold_reason, pending_start=bool(self._nav.pending_start_ids),
                    next_hold=nxt["hold"], tier_hold=tier_hold, retry_ok=retry_ok,
                    run_settled=self._stats_logged_for_run and self.current_tier is not None,
                    foreground_blocker=blocker, scan_queued=self._scanner.queued,
                ),
                "recent": self._telemetry.recent(limit=20),
                "no_progress": self.stuck_reason,  # the stuck watch's report, for the dashboard's Unstick banner
                "stuck_cancelling": self.stuck_cancelling(),  # a soft cancel still running: Unstick again forces it
            }
