"""Frozen expected admission tables: DATA ONLY (no imports from towerpilot).

The tables were pinned from the unmodified code in P1; P7-T1 (user decision 2026-11-30, "Tighten all": one
screen owner at a time) rewrote three of them BY RULE from the committed ones (never by running the new code),
so this module is the specification the code must satisfy. The rules, each replacing the KNOWN_DIFFERENCE
line it retires:
- request_scan: after harvesting_off, refuse when a Setup Test is active, then when a Battle Menu routine is
  active (retires "request_scan ignores battle_menu.active and setup_tester.active"). 384 cells changed.
- request_setup_test: after harvesting_off, refuse when a Setup Test is active, then a routine is active, then
  a scan is running, then a scan is queued, then the existing tournament refusal (retires "request_setup_test
  ignores scanner.running/queued" and "An already active setup test does not refuse a new start"). 352 cells.
- routine_decision_home (new path): a manual routine whose resolved path is "home_menu" off-battle also refuses
  while nav.owns_screen() or a Home ad timer is pending (retires "_routine_decision ignores nav.owns_screen()
  and the Home ad timers" for the Home path). Clause order: harvesting_off, setup_test_active, routine_active,
  scan_running, nav_owns_screen, home_ad_pending, else admit.
routine_decision, step_home_auto_routines and step_auto_routines are unchanged.

Each path has a table over the FULL boolean product of FACTS (1024 rows). A row's index is the facts read as a
binary number, first fact most significant, False=0 (itertools.product order); TABLES[path][index] is a letter
that LEGEND[path] maps to the outcome: "admit", a refusal reason (the two routine_decision paths and the two
auto-routine steps, whose labels follow PRECEDENCE: the first listed clause that holds), or "ExcType: message"
for the two request paths. request_scan outcomes are the scanner state it ends in. Each TABLES line is 64 rows.

Fixed context: current_wave=10 and a readable battle HUD for request_setup_test (max_wave 50), a blank
off-battle frame for request_scan (queue_if_battle=True), task "history" in a battle for routine_decision,
task "event_missions" off-battle on a confirmed Home for routine_decision_home, and an enabled, due Event
Missions auto routine for the two auto steps (Home confirmed for the Home step).

KNOWN_DIFFERENCE (paths still disagree on the same facts; pinned, not judged):
- scanner.queued: battle auto routines (step_auto_routines) ignore it by design (the scan waits for Home);
  the Home auto step refuses on it; manual routines (battle and Home) ignore it; request_scan treats it as
  already queued.
- BattleMenuRoutine.start (the spied call every admit reaches) checks only its own active flag.
- Only step_auto_routines looks at tournament, ad_pending and battle_live; the Home auto step looks at
  nav.owns_screen() and the Home ad timers instead.
- The Home ad "pending" fact is the due timer; the verify timer counts like the due timer (checked separately
  in tests/test_owner_admission.py).
- request_setup_test still ignores nav.owns_screen(), the Home ad timers and ad_pending; a battle manual
  routine still ignores nav.owns_screen() and the Home ad timers.
"""
FACTS = ('running', 'setup_active', 'routine_active', 'scan_running', 'scan_queued', 'nav_owns_screen', 'home_ad_pending', 'battle_live', 'tournament', 'ad_pending')

# PRECEDENCE[path]: (fact, value that refuses, label), in source clause order; the first that holds names the refusal.
PRECEDENCE = {
    'step_home_auto_routines': (
        ('running', False, 'harvesting_off'),
        ('routine_active', True, 'routine_active'),
        ('setup_active', True, 'setup_test_active'),
        ('scan_running', True, 'scan_running'),
        ('scan_queued', True, 'scan_queued'),
        ('nav_owns_screen', True, 'nav_owns_screen'),
        ('home_ad_pending', True, 'home_ad_pending'),
    ),
    'step_auto_routines': (
        ('running', False, 'harvesting_off'),
        ('battle_live', False, 'battle_not_live'),
        ('tournament', True, 'tournament'),
        ('ad_pending', True, 'ad_pending'),
        ('routine_active', True, 'routine_active'),
        ('setup_active', True, 'setup_test_active'),
        ('scan_running', True, 'scan_running'),
    ),
}

LEGEND = {
    'routine_decision': {
        'a': 'harvesting_off',
        'b': 'admit',
        'c': 'scan_running',
        'd': 'routine_active',
        'e': 'setup_test_active',
    },
    'routine_decision_home': {
        'a': 'harvesting_off',
        'b': 'admit',
        'c': 'home_ad_pending',
        'd': 'nav_owns_screen',
        'e': 'scan_running',
        'f': 'routine_active',
        'g': 'setup_test_active',
    },
    'step_home_auto_routines': {
        'a': 'harvesting_off',
        'b': 'admit',
        'c': 'home_ad_pending',
        'd': 'nav_owns_screen',
        'e': 'scan_queued',
        'f': 'scan_running',
        'g': 'routine_active',
        'h': 'setup_test_active',
    },
    'step_auto_routines': {
        'a': 'harvesting_off',
        'b': 'battle_not_live',
        'c': 'admit',
        'd': 'ad_pending',
        'e': 'tournament',
        'f': 'scan_running',
        'g': 'routine_active',
        'h': 'setup_test_active',
    },
    'request_scan': {
        'a': 'RuntimeError: Turn Gem Harvesting ON before starting an inventory scan',
        'b': 'admit:queued',
        'c': 'admit:running',
        'd': 'RuntimeError: Cannot start an inventory scan while a Battle Menu routine is active',
        'e': 'RuntimeError: Cannot start an inventory scan while a Setup Test is active',
    },
    'request_setup_test': {
        'a': 'RuntimeError: Turn Gem Harvesting ON before running a setup test',
        'b': 'admit',
        'c': 'RuntimeError: Refused: setup test never cancels a tournament run',
        'd': 'RuntimeError: Cannot start a setup test while a Battle Menu routine is active',
        'e': 'RuntimeError: Cannot start a setup test while an inventory scan is queued',
        'f': 'RuntimeError: Cannot start a setup test while an inventory scan is running',
        'g': 'RuntimeError: A Setup Test is already active',
    },
}

TABLES = {
    'routine_decision': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
    ),
    'routine_decision_home': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbbbbbccccccccddddddddddddddddbbbbbbbbccccccccdddddddddddddddd'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
        'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
    ),
    'step_home_auto_routines': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbbbbbccccccccddddddddddddddddeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'hhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhh'
        'hhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhhh'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
    ),
    'step_auto_routines': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbcdeebbbbcdeebbbbcdeebbbbcdeebbbbcdeebbbbcdeebbbbcdeebbbbcdee'
        'bbbbfdeebbbbfdeebbbbfdeebbbbfdeebbbbfdeebbbbfdeebbbbfdeebbbbfdee'
        'bbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdee'
        'bbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdee'
        'bbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdee'
        'bbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdeebbbbhdee'
        'bbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdee'
        'bbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdeebbbbgdee'
    ),
    'request_scan': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
    ),
    'request_setup_test': (
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
        'bbbbbbccbbbbbbccbbbbbbccbbbbbbcceeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee'
        'ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
        'gggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggggg'
    ),
}
