"""Screen ownership: the ScreenOwner protocol and the one admission function, screen_free().

Pure: it imports nothing from towerpilot.

screen_free(snapshot, request) is the OWNER-RELATED part of the admission paths, and nothing else.
Projection of tests/owner_admission_expected.py that it covers: for each path, the refusal (or admit) outcome
as a function of the ten OwnerSnapshot facts, including clause precedence. It does NOT cover path-specific
non-owner checks (no input device -> battle_only, not_home, the Home OCR throttle, due times, the
request_scan queued-vs-running outcome, the setup test's wave and HUD guard). For request_scan the projection
is "refuse while harvesting is off or another owner holds the screen" (admit:queued and admit:running both
count as admit). For setup_test the one non-owner guard that rides on a snapshot fact, tournament, is included
(tournament AND battle_live; the expected tables fix a readable wave of 10, so that is all that decides the column).

The rule (user decision 2026-11-30, "Tighten all"): one screen owner at a time. A Setup Test, a Battle Menu
routine and a scan each refuse a request that would start a second owner; a Home-menu routine also waits for
the navigator and the Home Ad Gem. Paths that still differ on purpose (a queued scan does not block a manual
routine or a battle auto routine; the auto paths look at different facts) are visible in ADMISSION_CHECKS
below, the one table where every difference lives.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

# Order in which collector.step_once offers the screen to its owners.
OWNER_ORDER = ('setup_test', 'routine', 'scanner', 'navigator')


@runtime_checkable
class ScreenOwner(Protocol):
    """Anything that can hold the screen. cancel()/status() are deliberately absent: signatures differ."""

    name: str

    def owns_screen(self) -> bool: ...


@dataclass(frozen=True)
class OwnerSnapshot:
    running: bool = False
    setup_test_active: bool = False
    routine_active: bool = False
    scan_running: bool = False
    scan_queued: bool = False
    nav_owns_screen: bool = False
    home_ad_pending: bool = False
    battle_live: bool = False
    tournament: bool = False
    ad_pending: bool = False

    @property
    def tournament_in_battle(self) -> bool:
        # The setup test's tournament guard only applies with a live battle in front.
        return self.tournament and self.battle_live


# request -> ordered (fact, value that refuses, reason); the first clause that holds names the refusal.
ADMISSION_CHECKS: dict[str, tuple[tuple[str, bool, str], ...]] = {
    # collector._routine_decision for a battle-menu or scan path: ignores scan_queued, nav_owns_screen and the Home ad timers.
    'manual_routine': (
        ('running', False, 'harvesting_off'),
        ('setup_test_active', True, 'setup_test_active'),
        ('routine_active', True, 'routine_active'),
        ('scan_running', True, 'scan_running'),
    ),
    # collector._routine_decision for a Home-menu path off-battle: the 'manual_routine' clauses, then the
    # navigator and the Home ad timers (one owner at a time); still ignores scan_queued.
    'manual_routine_home': (
        ('running', False, 'harvesting_off'),
        ('setup_test_active', True, 'setup_test_active'),
        ('routine_active', True, 'routine_active'),
        ('scan_running', True, 'scan_running'),
        ('nav_owns_screen', True, 'nav_owns_screen'),
        ('home_ad_pending', True, 'home_ad_pending'),
    ),
    # step_auto_routines: ignores scan_queued (the scan waits for Home) and the navigator.
    'auto_routine_battle': (
        ('running', False, 'harvesting_off'),
        ('battle_live', False, 'battle_not_live'),
        ('tournament', True, 'tournament'),
        ('ad_pending', True, 'ad_pending'),
        ('routine_active', True, 'routine_active'),
        ('setup_test_active', True, 'setup_test_active'),
        ('scan_running', True, 'scan_running'),
    ),
    # step_home_auto_routines: looks at the navigator and Home ad timers instead of tournament/ad_pending.
    'auto_routine_home': (
        ('running', False, 'harvesting_off'),
        ('routine_active', True, 'routine_active'),
        ('setup_test_active', True, 'setup_test_active'),
        ('scan_running', True, 'scan_running'),
        ('scan_queued', True, 'scan_queued'),
        ('nav_owns_screen', True, 'nav_owns_screen'),
        ('home_ad_pending', True, 'home_ad_pending'),
    ),
    # request_scan: one owner at a time; a Setup Test or a routine in progress refuses it. A scan that is
    # already running or queued is not a refusal here (the scanner treats a repeat request as its own).
    'scan': (
        ('running', False, 'harvesting_off'),
        ('setup_test_active', True, 'setup_test_active'),
        ('routine_active', True, 'routine_active'),
    ),
    # request_setup_test: one owner at a time (a second Setup Test, a routine, a running or queued scan all
    # refuse); still ignores the navigator, the Home ad timers and ad_pending.
    'setup_test': (
        ('running', False, 'harvesting_off'),
        ('setup_test_active', True, 'setup_test_active'),
        ('routine_active', True, 'routine_active'),
        ('scan_running', True, 'scan_running'),
        ('scan_queued', True, 'scan_queued'),
        ('tournament_in_battle', True, 'tournament'),
    ),
}


def screen_free(snap: OwnerSnapshot, request: str) -> str | None:
    """None when the request is admitted, else the reason of the first refusing check."""
    for fact, refuses_when, reason in ADMISSION_CHECKS[request]:
        if getattr(snap, fact) is refuses_when:
            return reason
    return None
