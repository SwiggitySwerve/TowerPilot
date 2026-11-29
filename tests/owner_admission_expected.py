"""Frozen expected admission tables: DATA ONLY (no imports from towerpilot), pinned from the unmodified code.

No later task owns this module: the specification cannot be edited by the task that must satisfy it.

Each path has a table over the FULL boolean product of FACTS (1024 rows). A row's index is the facts read as a
binary number, first fact most significant, False=0 (itertools.product order); TABLES[path][index] is a letter
that LEGEND[path] maps to the outcome: "admit", a refusal reason (routine_decision, and the two auto-routine
steps, whose labels follow PRECEDENCE: the first listed clause that holds), or "ExcType: message" for the two
request paths. request_scan outcomes are the scanner state it ends in. Each TABLES line is 64 rows.

Fixed context: current_wave=10 and a readable battle HUD for request_setup_test (max_wave 50), a blank
off-battle frame for request_scan (queue_if_battle=True), task "history" in a battle for routine_decision,
and an enabled, due Event Missions auto routine for the two auto steps (Home confirmed for the Home step).

KNOWN_DIFFERENCE (paths disagree on the same facts; pinned, not judged):
- scanner.queued: battle auto routines (step_auto_routines) ignore it by design (the scan waits for Home);
  the Home auto step refuses on it; _routine_decision ignores it; request_scan treats it as already queued.
- _routine_decision ignores scanner.queued, nav.owns_screen() and the Home ad timers.
- request_scan ignores battle_menu.active and setup_tester.active (it only needs running).
- request_setup_test ignores scanner.running/queued, nav.owns_screen(), the Home ad timers and
  ad_pending; it refuses only on running, battle_menu.active and its own battle/tournament/wave guard.
  An already active setup test does not refuse a new start.
- BattleMenuRoutine.start (the spied call every admit reaches) checks only its own active flag.
- Only step_auto_routines looks at tournament, ad_pending and battle_live; the Home auto step looks at
  nav.owns_screen() and the Home ad timers instead.
- The Home ad "pending" fact is the due timer; the verify timer blocks the Home auto step identically
  (checked separately in tests/test_owner_admission.py).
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
    },
    'request_setup_test': {
        'a': 'RuntimeError: Turn Gem Harvesting ON before running a setup test',
        'b': 'admit',
        'c': 'RuntimeError: Refused: setup test never cancels a tournament run',
        'd': 'RuntimeError: Cannot start a setup test while a Battle Menu routine is active',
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
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc'
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc'
        'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
        'cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc'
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
        'bbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbcc'
        'bbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbcc'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'bbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbcc'
        'bbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbccbbbbbbcc'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
        'dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd'
    ),
}
