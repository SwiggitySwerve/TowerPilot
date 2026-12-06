"""The Preact stream panel (card 'Emulator Stream' with the docked Current Run cells) reproduces the legacy panel."""
from __future__ import annotations

import pytest


pytestmark = pytest.mark.ui


def _wait_for_data(page, scenario: str) -> None:
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    page.wait_for_selector("#profilesList .profile-row")
    page.wait_for_selector("#runLedgerList > *")
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


_POLL_THREE = """async () => {
  const s = await import('/static/store.js');
  for (let i = 0; i < 3; i++) await s.pollNow();
}"""


def test_stream_img_element_is_stable_across_polls(dashboard):
    page = dashboard.page
    dashboard.open("base")
    _wait_for_data(page, "base")
    handle = page.locator("#streamImg").element_handle()
    page.evaluate("el => { el.dataset.identity = 'kept'; }", handle)
    src = page.evaluate("el => el.getAttribute('src')", handle)

    page.evaluate(_POLL_THREE)

    assert page.evaluate("([a, b]) => a === b", [handle, page.locator("#streamImg").element_handle()])
    assert page.evaluate("el => el.isConnected && el.dataset.identity", handle) == "kept"
    assert page.evaluate("el => el.getAttribute('src')", handle) == src == "/api/stream.mjpg"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_stream_img_reloads_with_a_cache_buster_after_an_offline_recovery(dashboard):
    page = dashboard.page
    dashboard.open("base")
    _wait_for_data(page, "base")
    handle = page.locator("#streamImg").element_handle()
    page.evaluate("async () => { (await import('/static/store.js')).streamReload.value = 1234; }")
    page.wait_for_function("el => el.getAttribute('src') === '/api/stream.mjpg?t=1234'", arg=handle)
    assert page.evaluate("([a, b]) => a === b", [handle, page.locator("#streamImg").element_handle()])


@pytest.mark.parametrize(
    ("scenario", "viewport"),
    [
        ("base", (1600, 960)),
        ("base", (1440, 900)),
        ("base", (1366, 768)),
        ("routine_active", (1366, 768)),
    ],
    ids=["base-1600x960", "base-1440x900", "base-1366x768", "two-banners-1366x768"],
)
def test_stream_live_stats_fit_inside_viewport_inline(dashboard, scenario, viewport):
    page = dashboard.page
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    dashboard.open(scenario)
    _wait_for_data(page, scenario)

    geo = page.evaluate(
        """() => {
          const card = document.querySelector("section[aria-label='Emulator Stream']").getBoundingClientRect();
          const dock = document.querySelector('.docked-telemetry').getBoundingClientRect();
          const cells = Array.from(document.querySelectorAll('.docked-telemetry .stat-cell')).map((el) => {
            const label = el.querySelector('.stat-label').getBoundingClientRect();
            const valEl = el.querySelector('.stat-value');
            const val = valEl.getBoundingClientRect();
            return {
              label: el.querySelector('.stat-label').textContent.trim(),
              value: valEl.textContent.trim(),
              height: el.getBoundingClientRect().height,
              sameLine: Math.abs((label.top + label.bottom) / 2 - (val.top + val.bottom) / 2) <= 3,
              overflow: valEl.scrollWidth - valEl.clientWidth,
            };
          });
          const rate = document.getElementById('liveCoinsPerHour');
          const clipped = [];
          for (let n = rate; n && n !== document.body; n = n.parentElement) {
            const cs = getComputedStyle(n);
            if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') clipped.push(n.id || n.className);
          }
          return {
            vh: window.innerHeight,
            cardBottom: card.bottom,
            dockBottom: dock.bottom,
            dockHeight: dock.height,
            cells,
            rateText: rate.textContent.trim(),
            rateTip: rate.getAttribute('data-tip'),
            rateAria: rate.getAttribute('aria-label'),
            clipped,
          };
        }"""
    )

    assert geo["cardBottom"] <= geo["vh"], f"stream card clips below viewport: {geo['cardBottom']} > {geo['vh']}"
    assert geo["dockBottom"] <= geo["vh"], f"live stats clip below viewport: {geo['dockBottom']} > {geo['vh']}"
    assert geo["dockHeight"] <= 60, f"inline live stats footer is too tall: {geo['dockHeight']}px"
    assert [c["label"] for c in geo["cells"]] == ["Tier", "Wave", "Time", "Rate"]
    for c in geo["cells"]:
        assert c["sameLine"], f"stat cell {c['label']} wrapped onto two lines"
        assert c["overflow"] <= 1, f"stat cell {c['label']} truncated value {c['value']!r} by {c['overflow']}px"
    assert geo["rateTip"] and "Live Coins/hr" in geo["rateTip"]
    assert geo["rateAria"] == f"{geo['rateText']}, {geo['rateTip']}"
    assert geo["clipped"] == [], f"live stats tooltip clipped by {geo['clipped']}"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
