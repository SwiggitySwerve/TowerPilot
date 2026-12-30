"""String enums whose values are byte-identical to the literals the code uses today.

Values are API (status payload, tray, dashboard): never rename one. StrEnum members compare equal to,
format as and JSON-serialise as the plain string. This module imports nothing from towerpilot.

`nav_state` is free display text and is deliberately NOT an enum; only the values compared in
control flow are exposed as module constants at the bottom.
"""

from __future__ import annotations

from enum import StrEnum, nonmember


class ScreenName(StrEnum):
    """Every screen name screens.py / nav.py build or compare, plus the Home rail overlay names."""

    HOME = "home"
    BATTLE = "battle"
    GAME_STATS = "game_stats"
    TOURNAMENT_STATS = "tournament_stats"  # the end-of-tournament dialog; its OK goes Home
    TOURNAMENT_BOARD = "tournament_board"  # the leaderboard opened from Home or the end-of-run OK
    TOURNAMENT_TICKET = "tournament_ticket"  # the free ticket reveal the Home trophy may open
    TOURNAMENT_JOIN = "tournament_join"  # the pre-join screen (BATTLE opens the Heat dialog)
    TOURNAMENT_HEAT = "tournament_heat"  # the TOURNAMENT HEAT dialog (its BATTLE spends the ticket)
    TOURNAMENT_HEAT_INFO = "tournament_heat_info"  # the same box over a tournament battle: only its X closes it
    TOURNAMENT_PRIZE = "tournament_prize"  # that leaderboard once the tournament is over: its free prize CLAIM
    EVENT_BOOST_OFFER = "event_boost_offer"  # the paid EVENT BOOST offer over Home; only its X closes it
    UPDATE_AVAILABLE = "update_available"  # the UPDATE AVAILABLE dialog over Home; only its X closes it
    HOLIDAY_CALENDAR = "holiday_calendar"  # the Holiday Login Calendar over Home: its free CLAIM, then its X
    CALENDAR_REVEAL = "calendar_reveal"  # the reward reveal that CLAIM opened (routines/geometry.calendar_reveal)
    WELCOME_BACK = "welcome_back"  # the saved run's WELCOME BACK dialog over Home: only its Resume, never End run
    FREE_TICKET = "free_ticket"  # the Free Ticket dialog over Home when a tournament opens: only its CLAIM
    CARDS = "cards"
    MODULES = "modules"
    UNKNOWN = "unknown"
    TOURNAMENT_MODAL = "tournament_modal"
    # screens.RAIL_OVERLAY_HEADERS keys
    EVENT = "event"
    GUILD = "guild"
    DAILY = "daily"
    HISTORY = "history"
    STORE = "store"
    STORE_REVEAL = "store_reveal"  # the gem reveal a Store gift claim opens (screens.store_reveal_target)


class HoldReason(StrEnum):
    """Every string assigned to a navigator hold_reason (run rules, profile picker, navigator guards)."""

    # run_rules.evaluate_start / profiles._block_reason
    FINISH_AND_STOP = "finish_and_stop"
    MAX_RUNS = "max_runs"
    NO_START_WINDOW = "no_start_window"
    TIER_MISMATCH = "tier_mismatch"
    # profiles.pick_active
    AUTO_CONTINUE_OFF = "auto_continue_off"
    GOAL_COMPLETED = "goal_completed"
    OUTSIDE_WINDOW = "outside_window"
    TOURNAMENT_CLOSED = "tournament_closed"
    TOURNAMENT_COMPLETED = "tournament_completed"
    NO_ELIGIBLE_PROFILE = "no_eligible_profile"
    NO_PROFILES = "no_profiles"
    # profiles.next_goal
    NO_PROFILE = "no_profile"
    # nav.MenuNavigator
    NAV_VERIFY_FAILED = "nav_verify_failed"
    TIER_STEP_FAILED = "tier_step_failed"
    PRESET_VERIFY_FAILED = "preset_verify_failed"
    TIER_STEP_LIMIT = "tier_step_limit"
    TOURNAMENT_CAPTURE_NEEDED = "tournament_capture_needed"
    TOURNAMENT_TICKET_POPUP = "tournament_ticket_popup"
    PROFILE_SAVE_FAILED = "profile_save_failed"
    NAV_NO_PATH = "nav_no_path"
    PRESET_MISSING = "preset_missing"
    HOLD = "hold"  # nav fallback when a hold goal carries no reason

    # Class-level frozensets (nonmember: not enum members). POLICY mirrors collector._LEGACY_POLICY_HOLDS,
    # HARD mirrors nav._HARD_NAV_HOLDS.
    POLICY = nonmember(frozenset({"finish_and_stop", "max_runs", "no_start_window", "tier_mismatch", "auto_continue_off"}))
    HARD = nonmember(frozenset({"nav_verify_failed", "tier_step_failed", "preset_verify_failed", "tier_step_limit"}))


class RoutinePhase(StrEnum):
    """BattleMenuRoutine.phase."""

    IDLE = "idle"
    OPEN_HOME_TARGET = "open_home_target"
    OPEN_MENU = "open_menu"
    OPEN_TARGET = "open_target"
    VERIFY_HOME_TARGET = "verify_home_target"
    WORK = "work"
    CLOSE_MENU = "close_menu"
    RETURN_TO_GAME = "return_to_game"
    ABORTED = "aborted"
    DONE = "done"


class ScanPhase(StrEnum):
    """InventoryScanner.phase."""

    IDLE = "idle"
    QUEUED = "queued"
    STARTING = "starting"
    CARDS = "cards"
    MODULES = "modules"
    RETURNING = "returning"
    DONE = "done"
    ERROR = "error"


class SetupPhase(StrEnum):
    """SetupTester.phase (see the comment on setup_test.SetupTester.phase)."""

    IDLE = "idle"
    ENTER_BATTLE = "enter_battle"
    WAIT_BATTLE = "wait_battle"
    OPEN_MENU = "open_menu"
    TAP_EXIT = "tap_exit"
    CONFIRM_SURRENDER = "confirm_surrender"
    VERIFY_DECLINE = "verify_decline"
    TAP_HOME = "tap_home"
    DONE = "done"
    ABORTED = "aborted"


class RoutineRefusal(StrEnum):
    """Keys of collector._ROUTINE_REFUSALS (why a routine request is refused) plus the one non-refusal
    reason request_routine returns for a scan queued until Home is confirmed."""

    HARVESTING_OFF = "harvesting_off"
    SETUP_TEST_ACTIVE = "setup_test_active"
    ROUTINE_ACTIVE = "routine_active"
    SCAN_RUNNING = "scan_running"
    BATTLE_ONLY = "battle_only"
    NOT_HOME = "not_home"
    NAV_OWNS_SCREEN = "nav_owns_screen"
    HOME_AD_PENDING = "home_ad_pending"
    USER_ACTIVE = "user_active"  # the person is using the game (runtime/user_hold.py)
    WAITING_FOR_HOME = "waiting_for_home"  # outcome "queued", not a refusal


class RoutineContext(StrEnum):
    BATTLE = "battle"
    OFF_BATTLE = "off_battle"


class RoutineVia(StrEnum):
    BATTLE_MENU = "battle_menu"
    HOME_MENU = "home_menu"
    SCAN = "scan"


class RoutineEntry(StrEnum):
    BATTLE = "battle"
    HOME = "home"


# nav_state display strings compared in control flow (nav_state itself stays free text).
NAV_STATE_OFF = "off"
NAV_STATE_STOPPED = "stopped"
NAV_STATE_IN_BATTLE = "in battle"
NAV_STATE_CONFIRMING_BATTLE = "waiting (confirming BATTLE start)"
