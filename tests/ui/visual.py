"""In-memory pixel comparison of the current dashboard with the legacy dashboard served from a pinned git ref.

``legacy_ref.txt`` names the last commit where ``app.js`` is the classic script. The legacy page is built by fulfilling
``/`` and ``/static/app.js`` (through ``page.route``) with ``git show <ref>:towerpilot/static/{index.html,app.js}`` in a
second, separate browser context; ``style.css`` and every ``/api`` call are the live ones, so both pages see the same
scenario. Screenshots are taken as bytes, decoded with Pillow and compared in memory: nothing is written to disk.
"""
from __future__ import annotations

import io
import subprocess
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterator
from urllib.parse import urlsplit

import pytest
from PIL import Image, ImageChops

from . import scenarios
from .conftest import CLOCK, Dashboard
from .panels import PANELS

_REPO = Path(__file__).resolve().parents[2]
_REF_FILE = Path(__file__).with_name("legacy_ref.txt")
_LEDGER_STEP = 6  # history.js LEDGER_STEP: runs shown before "Show more runs"
_STATIC = "towerpilot/static"


# Panels that are intentionally no longer legacy-identical:
# - 'alerts' & 'routines': P7 (2026-11-30) adds run-state controls and compact one-line routine rows.
# - 'profiles': user redesign (2026-12-06) compacts profile cards to 2 rows with icon tooltips & slim strip toggles.
# - 'history': user redesign (2026-12-06) adds Median/Max Coins/hr and vertically aligned grid columns for by-tier & ledger.
# - 'header': dashboard polish (2026-12-06) adds grouped status pills, 23px rhythm, and downward .has-tip tooltips.
# - 'master' & 'flow': dashboard polish (2026-12-06) compacts controls to single-line rows with .has-tip info triggers.
# - 'loadout' & 'telemetry': dashboard polish (2026-12-06) compacts KPI strip, aligns per-profile grid, and adds edge-aware tooltips.
# - 'stream': user redesign (2026-12-06) compacts docked Live Stats to an inline 2x2 footer inside a viewport-fit flex card.
# Their DOM goldens and interaction tests stay enforced; only the legacy-pixel check is skipped. Their new height would
# shift sibling panels, so pixel_pair removes them from layout on both pages and compares the remaining panels in place.
LEGACY_DIVERGED = frozenset({"header", "alerts", "stream", "master", "routines", "profiles", "flow", "history", "loadout", "telemetry"})


@lru_cache(maxsize=1)
def _legacy_sources() -> tuple[bytes | None, bytes | None, str]:
    """(index.html, app.js, reason): the legacy files from the pinned ref, or None and why they are unavailable."""
    try:
        ref = _REF_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return None, None, f"cannot read {_REF_FILE.name}: {exc}"
    if not ref:
        return None, None, f"{_REF_FILE.name} is empty"
    files: list[bytes] = []
    for name in ("index.html", "app.js"):
        try:
            done = subprocess.run(
                ["git", "show", f"{ref}:{_STATIC}/{name}"], cwd=_REPO, capture_output=True, timeout=30, check=False
            )
        except (OSError, subprocess.SubprocessError) as exc:
            return None, None, f"git is unavailable: {exc}"
        if done.returncode != 0:
            return None, None, f"git show {ref}:{_STATIC}/{name} failed: {done.stderr.decode(errors='replace').strip()}"
        files.append(done.stdout)
    return files[0], files[1], ""


# Chromium paints antialiased edges (dotted underlines, rounded corners) slightly differently in a subtree that was
# rebuilt after its first paint than in one built once, and which of the two a page ends up with is a race between its
# first paint and its data loads. Hiding the body and showing it again drops the layout tree on both pages, so every
# screenshot starts from a freshly built one. A focus ring's rounded corner is antialiased just as unevenly, and
# focus is not what this comparison is about, so focus is dropped too.
_FRESH_LAYOUT = """() => {
  if (document.activeElement && document.activeElement.blur) document.activeElement.blur();
  const body = document.body;
  body.style.display = 'none';
  void body.offsetHeight;
  body.style.display = '';
  void body.offsetHeight;
}"""


def _png_to_image(png: bytes) -> Image.Image:
    # RGB, not RGBA: Image.getbbox() looks at the alpha channel only, which would call every difference "none".
    return Image.open(io.BytesIO(png)).convert("RGB")


# Chromium's compositor can shift a channel by a level or two between runs on a loaded machine (seen on CI as
# 108 pixels off by at most 2 around a badge). That much is forgiven; a wider faint change (a CSS tint across a
# panel) still counts in full.
_RASTER_NOISE_LEVELS = 2
_RASTER_NOISE_MAX_PIXELS = 256


def _count_changed(diff: Image.Image, above: int) -> int:
    bands = [band.point(lambda v: 255 if v > above else 0) for band in diff.split()]
    changed = bands[0]
    for band in bands[1:]:
        changed = ImageChops.lighter(changed, band)
    return changed.histogram()[255]


def _differing_pixels(a: Image.Image, b: Image.Image) -> int:
    diff = ImageChops.difference(a, b)
    if diff.getbbox() is None:
        return 0
    real = _count_changed(diff, _RASTER_NOISE_LEVELS)
    faint = _count_changed(diff, 0) - real
    return real + (faint if faint > _RASTER_NOISE_MAX_PIXELS else 0)


def _wait_ready(page, scenario: str) -> None:
    """The page has rendered the scenario's status and loaded its profiles, runs and metrics."""
    if scenario == "offline":
        page.wait_for_function("!document.getElementById('connPill').hidden")
    else:
        page.wait_for_function("document.getElementById('versionTag').textContent.trim() !== ''")
    page.wait_for_selector("#profilesList .profile-row")
    wait_for_ledger(page, scenario)
    page.wait_for_function("document.getElementById('metricTotalGems').textContent.trim() !== '—'")


def wait_for_ledger(page, scenario: str) -> None:
    """The run ledger shows its final runs: "<shown> of <total>" from /api/runs, or, offline (no status, so no runs
    fetch), from the metrics' iterations that stand in for it. A rendered list is not enough: the "No completed runs"
    placeholder is a list child, and the metrics stand-in shows before /api/runs answers."""
    data = scenarios.load(scenario)
    runs = data["metrics"].get("iterations") if scenario == "offline" else data["runs"].get("runs")
    if not runs:
        page.wait_for_selector("#runLedgerList > *")
        return
    text = f"{min(_LEDGER_STEP, len(runs))} of {len(runs)}"
    page.wait_for_function("text => document.getElementById('ledgerCount').textContent.trim() === text", arg=text)


@dataclass
class PixelPair:
    current: Dashboard
    legacy: Dashboard

    @property
    def pages(self):
        return (self.current.page, self.legacy.page)

    def each(self, action: Callable) -> None:
        """Run ``action(page)`` on the current page and then the legacy page."""
        for page in self.pages:
            action(page)

    def _shoot(self, page, selector: str) -> Image.Image | None:
        locator = page.locator(selector)
        box = locator.bounding_box()
        if box is None or box["width"] <= 0 or box["height"] <= 0:
            return None  # an empty strip has no pixels; both pages must agree on that
        return _png_to_image(locator.screenshot(animations="disabled", caret="hide"))

    def assert_same(self, selector: str, label: str | None = None) -> None:
        label = label or selector
        # A click leaves the pointer where it was, and Chromium applies :hover to whatever a drawer or tab then opens
        # under it after a delay of its own; park both pointers in the page margin so no hover state is in play.
        for page in self.pages:
            page.mouse.move(0, 0)
            page.evaluate(_FRESH_LAYOUT)
        cur = self._shoot(self.current.page, selector)
        old = self._shoot(self.legacy.page, selector)
        if cur is None or old is None:
            assert (cur is None) == (old is None), f"{label}: only one page has a visible, non-empty element"
            return
        assert cur.size == old.size, f"{label}: size {cur.size} differs from the legacy page's {old.size}"
        count = _differing_pixels(cur, old)
        assert count == 0, f"{label}: {count} pixels differ from the legacy page"


@contextmanager
def pixel_pair(dashboard: Dashboard, scenario: str) -> Iterator[PixelPair]:
    """Open ``scenario`` on the current page and on a legacy page (own browser context), both fully loaded."""
    index, app_js, reason = _legacy_sources()
    if index is None or app_js is None:
        pytest.skip(f"legacy page unavailable: {reason}")
    page = dashboard.page
    browser = page.context.browser
    context = browser.new_context(viewport=page.viewport_size, locale="en-US", timezone_id="UTC")
    try:
        legacy = Dashboard(context.new_page(), dashboard.base_url)
        legacy.install(scenario)  # the scenario routes and clock first; the legacy files below take priority
        # Date.now() stays at CLOCK on both pages. Otherwise each page refetches metrics once its data is 10 s old and
        # rebuilds the ledger at its own moment, and Chromium paints a rebuilt dotted underline with slightly
        # different antialiasing than the first build, so a screenshot between the two rebuilds would differ.
        legacy.page.clock.set_fixed_time(CLOCK)

        def serve(route) -> None:
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(status=200, content_type="text/html; charset=utf-8", body=index)
            elif path == "/static/app.js":
                route.fulfill(status=200, content_type="text/javascript; charset=utf-8", body=app_js)
            else:
                route.fallback()

        legacy.page.route("**/*", serve)
        legacy.page.goto(dashboard.base_url + "/")
        dashboard.install(scenario)
        dashboard.page.clock.set_fixed_time(CLOCK)
        dashboard.page.goto(dashboard.base_url + "/")
        _wait_ready(dashboard.page, scenario)
        _wait_ready(legacy.page, scenario)
        hide = ", ".join(PANELS[name] for name in sorted(LEGACY_DIVERGED))
        for pg in (dashboard.page, legacy.page):
            pg.add_style_tag(content=f"{hide} {{ display: none !important; }}")
        yield PixelPair(dashboard, legacy)
        assert legacy.page_errors == []
    finally:
        context.close()


def assert_same_pixels(dashboard: Dashboard, scenario: str, selector: str) -> None:
    """The element matching ``selector`` is pixel-identical on the current page and on the legacy page."""
    with pixel_pair(dashboard, scenario) as pair:
        pair.assert_same(selector)


def assert_all_panels_same(pair: PixelPair, scenario: str) -> None:
    """Every panel, in the order tests/ui/test_legacy_dom.py reads them (tabs and drawers change what is visible)."""
    failures: list[str] = []

    def check(name: str) -> None:
        if name in LEGACY_DIVERGED:
            return
        try:
            pair.assert_same(PANELS[name], name)
        except AssertionError as exc:
            failures.append(str(exc))

    for name in ("header", "alerts", "stream", "master", "routines", "profiles", "flow", "history"):
        check(name)

    if "loadout" not in LEGACY_DIVERGED:
        pair.each(lambda page: page.click("#sidebarTabs button[data-tab='loadout']"))
        pair.each(lambda page: page.wait_for_selector("#tabLoadout .catalog-cell"))
        check("loadout")

    if "telemetry" not in LEGACY_DIVERGED:
        pair.each(lambda page: page.click("#sidebarTabs button[data-tab='telemetry']"))
        pair.each(lambda page: page.wait_for_selector("#tabTelemetry:not([hidden])"))
        check("telemetry")

    # Header is hidden in pixel_pair (in LEGACY_DIVERGED), so trigger #openWikiBtn via DOM to open the drawer.
    pair.each(lambda page: page.evaluate("() => document.getElementById('openWikiBtn').click()"))
    pair.each(lambda page: page.wait_for_selector("#wikiDrawer:not([hidden])"))
    pair.each(lambda page: page.fill("#wikiSearchInput", "Damage"))
    pair.each(lambda page: page.press("#wikiSearchInput", "Enter"))
    pair.each(lambda page: page.wait_for_function("document.getElementById('wikiTitle').textContent.trim() === 'Damage'"))
    pair.each(lambda page: page.wait_for_function("document.getElementById('wikiContent').children.length > 0"))
    pair.each(lambda page: page.wait_for_selector("#wikiResults > *"))
    check("wiki")
    pair.each(lambda page: page.click("#closeWikiBtn"))
    pair.each(lambda page: page.wait_for_selector("#wikiDrawer[hidden]", state="attached"))

    # Profiles is hidden in pixel_pair (in LEGACY_DIVERGED), so trigger its Edit button via DOM to open the drawer.
    pair.each(lambda page: page.evaluate("() => document.querySelector('#profilesList .profile-row button[title^=\"Edit \"]').click()"))
    pair.each(lambda page: page.wait_for_selector("#profileDrawer:not([hidden])"))
    check("profile_drawer")

    assert failures == [], f"scenario {scenario}: " + "; ".join(failures)
