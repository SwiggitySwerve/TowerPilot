"""Boot: every panel mounts, the page logs nothing, and a panel that throws in ``mount`` takes only itself down.

The DOM goldens (test_legacy_dom), the interaction table (test_legacy_interactions) and the pixel comparison
(test_visual_seam) prove what each panel renders and sends. This file proves the boot module around them.

A failing panel must also leave no control that looks live but is unbound, so its root is checked to be empty.
"""
from __future__ import annotations

import pytest

from .panels import PANELS

pytestmark = pytest.mark.ui

_LOADED = (
    "async () => { const s = await import('/static/store.js');"
    " return Boolean(s.status.value && s.profiles.value && s.runs.value && s.metrics.value && s.account.value); }"
)
_THROWS = "export function mount() { throw new Error('boom'); }\n"


def test_boot_mounts_every_panel_with_zero_console_errors(dashboard):
    page = dashboard.page
    dashboard.install("base")
    page.goto(dashboard.base_url + "/")
    page.wait_for_function(_LOADED)

    for name in PANELS:
        assert page.locator(f"[data-panel='{name}']").count() == 1, name
        assert page.evaluate(f"document.querySelector(\"[data-panel='{name}']\").childElementCount") > 0, name
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


@pytest.mark.parametrize("panel", list(PANELS))
def test_a_panel_that_throws_in_mount_does_not_stop_the_others(dashboard, panel):
    page = dashboard.page
    dashboard.install("base")
    page.route(
        f"**/static/panels/{panel}.js",
        lambda route: route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=_THROWS),
    )
    page.goto(dashboard.base_url + "/")
    page.wait_for_function(_LOADED)

    # Nothing is left in the failed root, so nothing in it looks live but is unbound.
    assert page.evaluate(f"document.querySelector(\"[data-panel='{panel}']\").childElementCount") == 0
    for name in PANELS:
        if name != panel:
            assert page.evaluate(f"document.querySelector(\"[data-panel='{name}']\").childElementCount") > 0, name

    logged = [text for text in dashboard.console_errors if f"panel {panel} failed to mount" in text]
    assert len(logged) == 1
    assert [text for text in dashboard.console_errors if text not in logged] == []
    assert dashboard.page_errors == []
