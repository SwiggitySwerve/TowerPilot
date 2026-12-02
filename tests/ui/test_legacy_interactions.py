"""Pin what the dashboard SENDS: every user-triggered request, replayed against scenario base.

This is a permanent parity suite: ``interactions.py`` is the committed table of requests the legacy page sent, and the
panels must keep sending exactly those. Edit the table only with a user-approved behaviour change, stated in the PR.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from .interactions import INTERACTIONS, OMISSIONS, entry_id, panel_names, run_interaction, run_interactions
from .panels import PANELS

pytestmark = pytest.mark.ui

_STATIC = Path(__file__).resolve().parents[2] / "towerpilot" / "static"


@pytest.mark.parametrize("entry", INTERACTIONS, ids=entry_id)
def test_dashboard_sends_exactly_the_pinned_requests(dashboard, entry):
    run_interaction(dashboard, entry)
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_run_interactions_replays_one_panel_on_a_single_page(dashboard):
    expected = sum(1 for entry in INTERACTIONS if entry["panel"] == "alerts")
    assert expected > 1
    assert run_interactions(dashboard, "alerts") == expected


def test_every_panel_with_a_user_request_has_entries():
    assert {entry["panel"] for entry in INTERACTIONS} <= set(PANELS)
    assert set(panel_names()) == set(PANELS)
    covered = {entry["panel"] for entry in INTERACTIONS}
    assert covered == set(PANELS), f"panels without an interaction: {set(PANELS) - covered}"


def test_every_api_path_in_app_js_is_covered_or_deliberately_omitted():
    def root(path: str) -> str:  # /api/profiles/<id>/activate -> /api/profiles
        return "/".join(path.split("/")[:3])

    sources = [path for path in sorted(_STATIC.rglob("*.js")) if "vendor" not in path.relative_to(_STATIC).parts]
    assert sources, "no dashboard modules found"
    source = "\n".join(path.read_text(encoding="utf-8") for path in sources)
    used = {root(m.rstrip("/")) for m in re.findall(r"/api/[A-Za-z0-9_./-]+", source)}
    pinned = {root(r["path"]) for e in INTERACTIONS for r in e["expect"].get("requests", [])}
    pinned |= {root(g["path"]) for e in INTERACTIONS for g in e["expect"].get("gets", [])}
    missing = {path for path in used - pinned if path not in OMISSIONS}
    assert missing == set(), f"the dashboard modules talk to {missing} but no interaction pins it and no omission explains it"
    assert all(reason.strip() for reason in OMISSIONS.values())
