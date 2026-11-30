"""screen_free() versus the frozen admission tables over the full boolean product."""
from __future__ import annotations

import ast
import itertools
from pathlib import Path

import pytest

from towerpilot import owners
from towerpilot.owners import OwnerSnapshot, ScreenOwner, screen_free

from tests import owner_admission_expected as exp

_FACT_TO_FIELD = {'setup_active': 'setup_test_active'}

# request -> expected-table path
_PATH = {
    'manual_routine': 'routine_decision',
    'auto_routine_battle': 'step_auto_routines',
    'auto_routine_home': 'step_home_auto_routines',
    'scan': 'request_scan',
    'setup_test': 'request_setup_test',
}

# setup_test legend entries are exception messages; map them to screen_free reasons.
_SETUP_TEST_REASON = {
    'RuntimeError: Turn Gem Harvesting ON before running a setup test': 'harvesting_off',
    'RuntimeError: Refused: setup test never cancels a tournament run': 'tournament',
    'RuntimeError: Cannot start a setup test while a Battle Menu routine is active': 'routine_active',
}


def _expected_reason(request: str, index: int) -> str | None:
    path = _PATH[request]
    outcome = exp.LEGEND[path][exp.TABLES[path][index]]
    if request == 'scan':
        return None if outcome.startswith('admit') else 'harvesting_off'
    if request == 'setup_test':
        return None if outcome == 'admit' else _SETUP_TEST_REASON[outcome]
    return None if outcome == 'admit' else outcome


def _snap(values: tuple[bool, ...]) -> OwnerSnapshot:
    return OwnerSnapshot(**{_FACT_TO_FIELD.get(f, f): v for f, v in zip(exp.FACTS, values)})


@pytest.mark.parametrize('request_name', sorted(_PATH))
def test_screen_free_matches_expected_tables(request_name):
    rows = list(itertools.product((False, True), repeat=len(exp.FACTS)))
    assert len(rows) == 1024
    for index, values in enumerate(rows):
        got = screen_free(_snap(values), request_name)
        want = _expected_reason(request_name, index)
        assert got == want, (request_name, dict(zip(exp.FACTS, values)), got, want)


def test_known_differences():
    base = dict(running=True)
    queued = OwnerSnapshot(scan_queued=True, **base)
    assert screen_free(queued, 'auto_routine_battle') == 'battle_not_live'
    assert screen_free(OwnerSnapshot(scan_queued=True, battle_live=True, **base), 'auto_routine_battle') is None
    assert screen_free(queued, 'manual_routine') is None
    assert screen_free(queued, 'auto_routine_home') == 'scan_queued'
    busy = OwnerSnapshot(routine_active=True, setup_test_active=True, scan_running=True, **base)
    assert screen_free(busy, 'scan') is None
    assert screen_free(OwnerSnapshot(setup_test_active=True, scan_running=True, **base), 'setup_test') is None


def test_every_request_has_checks():
    assert set(owners.ADMISSION_CHECKS) == set(_PATH)


def test_protocol_structural():
    class Fake:
        name = 'fake'

        def owns_screen(self) -> bool:
            return False

    class NoName:
        def owns_screen(self) -> bool:
            return False

    class NoMethod:
        name = 'x'

    assert isinstance(Fake(), ScreenOwner)
    assert not isinstance(NoMethod(), ScreenOwner)
    assert not isinstance(NoName(), ScreenOwner)
    assert owners.OWNER_ORDER == ('setup_test', 'routine', 'scanner', 'navigator')


def test_owners_imports_nothing_from_towerpilot():
    tree = ast.parse(Path(owners.__file__).read_text(encoding='utf-8'))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            assert not any(a.name.split('.')[0] == 'towerpilot' for a in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0 and (node.module or '').split('.')[0] != 'towerpilot'
