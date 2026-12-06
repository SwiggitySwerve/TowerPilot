"""Pydantic contract for the /api/status body.

Imported by tests only. Never call it from app.py or collector.py: a schema bug must not 500 the 1 s poll.
Each model mirrors one producer; the closed objects forbid unknown keys so a new status key shows up as a
test failure and one diff in tests/fixtures/status.schema.json.
"""
from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class AdGems(_Closed):  # GemCollector.status "ad_gems"
    enabled: bool
    timer_interval_sec: float
    status: str
    next_timer_sec: float | None
    count: int


class FloatingGems(_Closed):  # GemCollector.status "floating_gems"
    enabled: bool
    timer_interval_sec: float
    status: str
    next_timer_sec: float | None
    count: int


class RunFlow(_Closed):  # GemCollector.status "run_flow"
    auto_home: bool
    auto_battle: bool
    auto_retry: bool
    auto_resume: bool
    status: str  # "off" | "stopped" | MenuNavigator.nav_state (free text)
    runs_restarted: int
    holding: bool
    hold_reason: str | None
    runs_logged: int


class RunRules(_Closed):  # GemCollector.status "run_rules"
    profile_name: str
    finish_and_stop: bool
    max_runs: int
    expected_tier: int
    no_start_enabled: bool
    no_start_from: str
    no_start_until: str
    freeze_timeout_min: int
    notify_on_death: bool


class Profile(_Closed):  # GemCollector.status "profile"
    active_id: str | None
    active_name: str | None
    active_kind: str | None
    queued_id: str | None
    queued_name: str | None
    auto_continue: bool
    auto_tournament: bool
    next_id: str | None
    next_name: str | None
    next_source: str | None
    next_wait: str | None
    next_hold: str | None
    done: dict[str, Any]  # profiles.done_reason(p) per profile id (a reason string)
    screen: str
    nav_state: str
    verified_cards: str | None
    verified_modules: str | None


class Telemetry(_Closed):  # GemCollector.status "telemetry"
    session_id: str
    iteration_id: str | None
    all_time_gems: int
    all_time_runs: int


class Stream(_Closed):  # GemCollector.status "stream"
    backend: str
    frame_size: list[int]
    error: str | None


class Battle(_Closed):  # GemCollector.status "battle"
    live: bool
    menu_state: str
    blocker: str | None
    wave: int | None
    tier: int | None
    elapsed_sec: float | None
    frozen: bool
    coins_raw: str | None
    live_coins_per_hour: float | None
    live_coins_per_hour_fmt: str | None


class Scan(_Closed):  # InventoryScanner.status
    running: bool
    queued: bool
    scope: str
    phase: str
    detail: str
    progress: str
    last_scan_at: float | None
    error: str | None


class SetupTest(_Closed):  # SetupTester.status
    active: bool
    mode: str
    phase: str
    max_wave: int
    detail: str
    error: str | None
    iterations_completed: int


class RoutineAvailability(_Closed):  # GemCollector._routine_decision, keys of _ROUTINE_REFUSALS plus None
    context: Literal["battle", "off_battle"]
    via: Literal["battle_menu", "home_menu", "scan"] | None
    available: bool
    reason: Literal[
        "harvesting_off", "setup_test_active", "routine_active", "scan_running", "battle_only", "not_home",
        "nav_owns_screen", "home_ad_pending",
    ] | None
    message: str | None


class RoutineCatalogEntry(_Closed):  # routines.registry.catalog()
    id: str
    label: str
    group: Literal["rewards", "data"]
    name: str
    hint: str
    auto_key: str | None
    interval_key: str | None
    has_home_path: bool


class RoutineLastResult(_Closed):  # BattleMenuRoutine.last_results[task]
    at: float
    ok: bool
    summary: str
    trigger: str
    entry: str
    claimed: int | None


class Routines(_Closed):  # GemCollector.status "routines"
    auto_sync_history: bool
    auto_claim_daily: bool
    auto_claim_guild: bool
    auto_claim_event: bool
    auto_claim_store: bool
    history_interval_min: int
    daily_interval_min: int
    guild_interval_min: int
    event_interval_min: int
    store_interval_min: int
    availability: dict[str, RoutineAvailability]  # keyed by routine task id
    catalog: list[RoutineCatalogEntry]
    claim_queue: list[str]  # routine ids still waiting in the claim-all queue
    claim_all_active: bool  # the claim-all queue is not empty or a routine Claim all started is still running


class BattleMenu(_Closed):  # BattleMenuRoutine.status + GemCollector._attach_history_meta + next_auto_sec
    active: bool
    task: str | None
    phase: str
    detail: str
    error: str | None
    last_result: dict[str, Any] | None  # BattleMenuRoutine.last_result: {task, summary, **worker result}
    last_completed_at: dict[str, float]
    history_synced_at: float | None
    history_count: int
    next_auto_sec: dict[str, float | None]
    last_results: dict[str, RoutineLastResult]  # keyed by routine task id


class RunOutlook(_Closed):  # nav.run_outlook
    will_start: bool | None
    route: Literal["none", "home_battle", "unknown", "resume", "retry_likely"]
    code: str
    text: str


class Code(_Closed):  # towerpilot.code_identity.status (added by app.py status_payload)
    running: str | None
    checkout: str | None
    stale: bool | None
    started_at: float


class StartupLink(_Closed):  # runtime.startup_health.StartupHealth.snapshot "links"
    key: Literal["adb", "game", "harvesting", "screen"]
    label: str
    state: Literal["ready", "waiting", "off"]
    after_sec: float | None


class Startup(_Closed):  # runtime.startup_health.StartupHealth.snapshot (added by app.py status_payload)
    done: bool
    total_sec: float | None
    elapsed_sec: float
    waiting_for: str | None
    detail: str | None
    stuck: bool
    links: list[StartupLink]


class StatusModel(_Closed):
    version: str  # added by app.py status_payload
    code: Code | None = None  # added by app.py status_payload; absent from the collector's own status()
    startup: Startup | None = None  # added by app.py status_payload; None until the tray starts the check
    running: bool
    mode: str
    ad_gems: AdGems
    floating_gems: FloatingGems
    run_flow: RunFlow
    run_rules: RunRules
    profile: Profile
    telemetry: Telemetry
    stream: Stream
    battle: Battle
    scan: Scan
    setup_test: SetupTest
    routines: Routines
    battle_menu: BattleMenu
    run_outlook: RunOutlook
    recent: list[dict[str, Any]]  # TelemetryLogger.recent entries
    no_progress: str | None  # StuckWatchMixin.stuck_reason
    stuck_cancelling: str | None  # StuckWatchMixin.stuck_cancelling()
