"""The island seam: a panel module that says ``enabled = true`` takes over its root and the legacy code leaves it alone.

For each of the twelve panels in turn, ``panels/<name>.js`` is replaced (through ``page.route``) by a module that is
enabled and renders a marker. The marker must be there, the other eleven panels must still match their legacy goldens
(so no legacy block reaches into a panel that is not its own) and the page must log no error (so no guard is missing
a ``$()`` lookup of an element the migrated panel removed).

The other panels are read through the store (``openWiki``, ``openProfileDrawer``, tab buttons), never through the
panel under test, whose elements are gone.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from .domsnap import snapshot
from .panels import PANELS

pytestmark = pytest.mark.ui

GOLDEN_DIR = Path(__file__).parent / "golden" / "base"
_STORE = "import('/static/store.js')"
_LOADED = (
    "async () => { const s = await import('/static/store.js');"
    " return Boolean(s.status.value && s.profiles.value && s.runs.value && s.metrics.value && s.account.value); }"
)
_MARKER = "seam-marker"


def _stub(panel: str) -> str:
    return (
        "export const enabled = true;\n"
        "export function mount(el) {\n"
        "  const marker = document.createElement('div');\n"
        f"  marker.id = '{_MARKER}';\n"
        f"  marker.textContent = '{panel}';\n"
        "  el.appendChild(marker);\n"
        "}\n"
    )


def _golden(name: str) -> dict:
    return json.loads((GOLDEN_DIR / f"{name}.json").read_text(encoding="utf-8"))


def _read_others(page, skip: str) -> dict[str, dict]:
    """Snapshots of every panel but ``skip``, in the order the goldens were recorded (see test_legacy_dom)."""
    snaps: dict[str, dict] = {}

    def take(name: str) -> None:
        if name != skip:
            snaps[name] = snapshot(page, PANELS[name])

    for name in ("header", "alerts", "stream", "master", "routines", "profiles", "flow", "history"):
        take(name)

    # A migrated tab panel owns its own visibility (the legacy tab effect leaves it alone), so only wait on the others.
    page.click("#sidebarTabs button[data-tab='loadout']")
    if skip != "loadout":
        page.wait_for_selector("#tabLoadout:not([hidden])")
    take("loadout")

    page.click("#sidebarTabs button[data-tab='telemetry']")
    if skip != "telemetry":
        page.wait_for_selector("#tabTelemetry:not([hidden])")
    take("telemetry")

    if skip != "wiki":
        page.evaluate(f"{_STORE}.then((s) => s.openWiki(''))")
        page.wait_for_selector("#wikiDrawer:not([hidden])")
        page.fill("#wikiSearchInput", "Damage")
        page.press("#wikiSearchInput", "Enter")
        page.wait_for_function("document.getElementById('wikiTitle').textContent.trim() === 'Damage'")
        page.wait_for_function("document.getElementById('wikiContent').children.length > 0")
        page.wait_for_selector("#wikiResults > *")
        take("wiki")
        page.evaluate(f"{_STORE}.then((s) => s.closeWiki())")
        page.wait_for_selector("#wikiDrawer[hidden]", state="attached")

    if skip != "profile_drawer":
        page.evaluate(f"{_STORE}.then((s) => s.openProfileDrawer(s.profiles.peek().profiles[0].id))")
        page.wait_for_selector("#profileDrawer:not([hidden])")
        take("profile_drawer")
    return snaps


@pytest.mark.parametrize("panel", list(PANELS))
def test_enabled_panel_mounts_and_the_other_eleven_keep_their_legacy_dom(dashboard, panel):
    page = dashboard.page
    dashboard.install("base")
    page.route(
        f"**/static/panels/{panel}.js",
        lambda route: route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=_stub(panel)),
    )
    page.goto(dashboard.base_url + "/")
    page.wait_for_function(_LOADED)

    assert page.locator(f"[data-panel='{panel}'] #{_MARKER}").count() == 1
    assert page.locator(f"#{_MARKER}").count() == 1  # and only inside its own root

    problems = [
        f"{name}: differs from the legacy golden"
        for name, tree in _read_others(page, panel).items()
        if tree != _golden(name)
    ]
    assert problems == []
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
