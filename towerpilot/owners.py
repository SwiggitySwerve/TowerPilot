"""Screen ownership: the ScreenOwner protocol and the one admission function, screen_free().

Pure and unwired: nothing imports this module yet, and it imports nothing from towerpilot.

screen_free(snapshot, request) reproduces the OWNER-RELATED part of today's five admission paths, and
nothing else. Projection of tests/owner_admission_expected.py that it covers: for each path, the refusal
(or admit) outcome as a function of the ten OwnerSnapshot facts, including clause precedence. It does NOT
cover path-specific non-owner checks (no input device -> battle_only, not_home, the Home OCR throttle, due
times, the request_scan queued-vs-running outcome, the setup test's wave and HUD guard). For request_scan
the projection is "refuse only while harvesting is off" (admit:queued and admit:running both count as
admit). For setup_test the one non-owner guard that rides on a snapshot fact, tournament, is included
(tournament AND battle_live; the expected tables fix a readable wave of 10, so that is all that decides the column).

Paths disagree on purpose or by history; ADMISSION_CHECKS below is the one table where every difference
is visible. Differences are pinned, not judged: do not "fix" one here.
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
    # collector._routine_decision: ignores scan_queued, nav_owns_screen and the Home ad timers.
    'manual_routine': (
        ('running', False, 'harvesting_off'),
        ('setup_test_active', True, 'setup_test_active'),
        ('routine_active', True, 'routine_active'),
        ('scan_running', True, 'scan_running'),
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
    # request_scan: ignores routine and setup test; only needs harvesting on.
    'scan': (
        ('running', False, 'harvesting_off'),
    ),
    # request_setup_test: ignores scanner, navigator, Home ad timers; an active setup test does not refuse.
    'setup_test': (
        ('running', False, 'harvesting_off'),
        ('routine_active', True, 'routine_active'),
        ('tournament_in_battle', True, 'tournament'),
    ),
}


def screen_free(snap: OwnerSnapshot, request: str) -> str | None:
    """None when the request is admitted, else the reason of the first refusing check."""
    for fact, refuses_when, reason in ADMISSION_CHECKS[request]:
        if getattr(snap, fact) is refuses_when:
            return reason
    return None
