"""The Playwright scenarios must stay shaped like the real payloads, or the UI tests prove nothing.

Not marked ``ui``: it needs no browser. Every scenario's merged status is validated with ``StatusModel``; profiles, metrics,
runs and account get a structural check (same top-level key set, same types for present keys) against the real endpoint
of a ``make_app`` test app. A scenario that drifts is listed in ``_KNOWN_DRIFT`` as a strict xfail naming the key path.
"""
from __future__ import annotations

from typing import Any

import pytest

from tests.support.fakes import FakeFrames, battle_frame, make_app
from tests.ui import scenarios
from towerpilot import __version__, nav
from towerpilot.schema.status import StatusModel

ENDPOINTS = {
    "profiles": "/api/profiles",
    "metrics": "/api/metrics",
    "runs": "/api/runs",
    "account": "/api/account",
}

# (scenario, payload) -> exact key path and reason; strict xfail so a fix flips the case to a failure that demands removal.
_KNOWN_DRIFT: dict[tuple[str, str], str] = {}


@pytest.fixture(scope="module")
def real_payloads(tmp_path_factory):
    app = make_app(tmp_path_factory.mktemp("real"), FakeFrames(battle_frame()))
    try:
        client = app.test_client()
        yield {key: client.get(path).get_json() for key, path in ENDPOINTS.items()}
    finally:
        app.extensions["towerpilot"]["shutdown"]()


def _kind(value: Any) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def _structure_problems(real: Any, scenario: Any) -> list[str]:
    """Top-level key set must match; present keys must share a type (None is compatible with any type)."""
    if not isinstance(real, dict) or not isinstance(scenario, dict):
        return [] if _kind(real) == _kind(scenario) else [f"<root>: real {_kind(real)} vs scenario {_kind(scenario)}"]
    problems = []
    missing = sorted(set(real) - set(scenario))
    extra = sorted(set(scenario) - set(real))
    if missing:
        problems.append(f"missing keys {missing}")
    if extra:
        problems.append(f"extra keys {extra}")
    for key in sorted(set(real) & set(scenario)):
        r, s = real[key], scenario[key]
        if r is None or s is None:
            continue
        if _kind(r) != _kind(s):
            problems.append(f"{key}: real {_kind(r)} vs scenario {_kind(s)}")
    return problems


def _cases():
    for name in scenarios.names():
        for key in ("status", *ENDPOINTS):
            drift = _KNOWN_DRIFT.get((name, key))
            marks = [pytest.mark.xfail(strict=True, reason=f"{name}: {drift}")] if drift else []
            yield pytest.param(name, key, id=f"{name}-{key}", marks=marks)


@pytest.mark.parametrize("name,key", list(_cases()))
def test_scenario_matches_real_payload(name, key, request):
    scenario = scenarios.load(name)
    if key == "status":
        StatusModel.model_validate({"version": __version__, **scenario["status"]})
        return
    real = request.getfixturevalue("real_payloads")[key]
    problems = _structure_problems(real, scenario[key])
    assert not problems, f"{name}.{key}: " + "; ".join(problems)


_FLOW = {"auto_home": True, "auto_battle": True, "auto_resume": True, "auto_retry": True}
_IDLE: dict[str, Any] = dict(
    running=True, flow=_FLOW, screen="home", resume_pending=False, hold_reason=None, pending_start=False,
    next_hold=None, tier_hold=None, retry_ok=False, run_settled=False, foreground_blocker=None, scan_queued=False,
)

# The run_outlook inputs each scenario's merged status stands for; the scenario must equal what nav.run_outlook returns.
_OUTLOOK_INPUTS: dict[str, dict[str, Any]] = {
    "finishing": {**_IDLE, "screen": "battle", "next_hold": "finish_and_stop"},
    "harvest_off": {**_IDLE, "running": False},
    "holding": {**_IDLE, "hold_reason": "tier_mismatch", "next_hold": "finish_and_stop"},
    "home_idle": {**_IDLE, "pending_start": True},
    "outlook_wont_start": {
        **_IDLE, "screen": "battle", "flow": {**_FLOW, "auto_retry": False, "auto_battle": False},
    },
    "outlook_wont_start_home": {**_IDLE, "next_hold": "max_runs"},
}


@pytest.mark.parametrize("name", sorted(_OUTLOOK_INPUTS))
def test_scenario_run_outlook_is_what_nav_returns(name):
    status = scenarios.load(name)["status"]
    assert nav.run_outlook(**_OUTLOOK_INPUTS[name]) == status["run_outlook"]
