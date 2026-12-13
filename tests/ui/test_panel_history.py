"""The Preact History panel (#tabRuns): live refresh, paging, and the pixel geometry of its two tables.

Per-scenario DOM goldens and legacy pixels: test_legacy_dom.py and test_visual_seam.py. Requests:
test_legacy_interactions.py.
"""
from __future__ import annotations

import sys

import pytest

from towerpilot.gem_rules import gem_totals

from .panels import PANELS

pytestmark = pytest.mark.ui

SELECTOR = PANELS["history"]


def test_show_more_runs_pages_by_six_and_keeps_its_count_across_refreshes(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 8'")
    assert page.locator("#ledgerMoreBtn").inner_text() == "Show more runs (2 left)"

    page.click("#ledgerMoreBtn")
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '8 of 8'")
    assert page.locator("#runLedgerList > li").count() == 8
    assert page.locator("#ledgerMoreBtn").is_hidden()
    # The button vanished with the last batch: focus moved to the first newly shown run.
    assert page.evaluate("document.activeElement === document.getElementById('runLedgerList').children[6]")
    assert dashboard.page_errors == []


def test_ledger_refreshes_when_runs_logged_changes(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 8'")
    first_key = "t:1768474800"
    assert page.locator("#runLedgerList > li").first.get_attribute("data-run-key") == first_key

    newest = {**dashboard.scenario["runs"]["runs"][0], "ts": 1768478400.0, "tier": 10, "wave": 777}
    dashboard.scenario["runs"]["runs"].insert(0, newest)
    flow = dashboard.scenario["status"]["run_flow"]
    flow["runs_logged"] = flow["runs_logged"] + 1

    page.clock.run_for(1100)  # the next status poll carries the new runs_logged, which refetches /api/runs
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 9'")
    assert page.locator("#runLedgerList > li").first.get_attribute("data-run-key") == "t:1768478400"
    assert "W777" in page.locator("#runLedgerList > li").first.inner_text()
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_history_hides_with_its_tab(dashboard):
    dashboard.open("base")
    page = dashboard.page
    page.click("#sidebarTabs button[data-tab='telemetry']")
    page.wait_for_selector(f"{SELECTOR}[hidden]", state="attached")
    page.click("#sidebarTabs button[data-tab='runs']")
    page.wait_for_selector(f"{SELECTOR}:not([hidden])")


@pytest.mark.parametrize("width", [1440, 1600])
def test_gem_amount_and_both_counts_are_visible_and_a_reused_id_cannot_fill_zero(dashboard, width):
    dashboard.install("base")
    rows = dashboard.scenario["runs"]["runs"]
    rows[0].update(gem_totals(49, 12))
    rows[1].update(gem_totals(0, 0))
    rows[1]["iteration_id"] = rows[0]["iteration_id"]
    rows[2] = {"date": "1/15/2026", "tier": 8, "wave": 5120}
    page = dashboard.page
    page.set_viewport_size({"width": width, "height": 960})
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    cells = page.locator("#runLedgerList .ledger-gems")
    assert "+318g" in cells.nth(0).inner_text() and "49 / 12" in cells.nth(0).inner_text()
    assert "+0g" in cells.nth(1).inner_text() and "0 / 0" in cells.nth(1).inner_text()
    assert cells.nth(2).inner_text().strip() == "—"
    # Check the text edge, excluding the tooltip which deliberately extends beyond the cell.
    assert cells.first.evaluate("""el => {
      const edge = el.querySelector('.ledger-pickups').getBoundingClientRect().right;
      const after = el.parentElement.querySelectorAll('.ledger-coins, .ledger-dur');
      return [...after].every(cell => {
        const box = cell.getBoundingClientRect();
        return box.top !== el.getBoundingClientRect().top || edge < box.left;
      });
    }""")


def _tier(tier, profile, runs, med_wave, best_wave, avg_wave, mean, median, peak, tournament=False):
    return {
        "tier": tier, "tournament": tournament, "profile": profile, "runs": runs,
        "avg_wave": avg_wave, "median_wave": med_wave, "best_wave": best_wave,
        "coins_per_hour_fmt": mean, "median_coins_per_hour_fmt": median, "max_coins_per_hour_fmt": peak,
    }


def _run(ts, tier, wave, duration, coins, rate, killer=None, profile="", **extra):
    if "ad_gems" in extra or "floating_gems" in extra:
        extra.update(gem_totals(extra.get("ad_gems", 0), extra.get("floating_gems", 0)))
        extra.update(gem_window_start=ts - duration, gem_window_end=ts, gem_window_source="logged")
    return {
        "ts": ts, "tier": tier, "wave": wave, "duration_sec": duration, "duration_exact": True,
        "total_coins_raw": coins, "coins_per_hour_fmt": rate, "coins_verified": True,
        "killed_by": killer, "profile_name": profile, **extra,
    }


# Every optional piece present in some row and missing in another: profile chip, killer, cells, gems, coins, rate,
# duration, the tournament "+", short and long waves, a chip long enough to truncate.
_MIXED_RUNS = {
    "by_tier": [
        _tier(16, "", 6, 35, 48, 31, "24.02B", "25.10B", "31.40B"),
        _tier(10, "Farming", 22, 8112, 8236, 6777, "1.65T", "1.73T", "1.80T"),
        _tier(8, "Tournament", 2, 1762, 1910, 1762, "297.5M", "297.5M", "340.0M", tournament=True),
        _tier(12, "Tier Push Long Name", 104, 4210, 5120, 4050, "4.06T", "4.05T", "4.27T"),
        _tier(1, "", 1, None, None, None, None, None, None),
    ],
    "runs": [
        _run(1768474800.0, 10, 8085, 38340.0, "18.72T", "1.76T", "Ranged", "Farming", cells_raw="207.16K", ad_gems=40, floating_gems=24),
        _run(1768464000.0, 10, 1597, 8220.0, "1.03T", "450.6B", None, "Farming"),
        _run(1768453200.0, 8, 1762, 7200.0, "595.0M", "297.5M", "Fast", "Tournament", tournament=True, cells_raw="6.86K", ad_gems=5),
        _run(1768442400.0, 16, 34, 95.0, "", "", "Boss", cells_raw="0"),
        _run(1768431600.0, 16, 48, 312.0, "6.20M", "71.5M", None, "", cells_raw="18", duration_exact=False),
        _run(1768420800.0, 12, 4210, 5400.0, "6.4T", "4.27T", "Vampire", "Tier Push Long Name", cells_raw="1.02M",
             floating_gems=130, coins_verified=False),
    ],
}

# Each cell hugs its text, so a column is straight when its text edge is: the left edge of a left-aligned column,
# the right edge of a right-aligned one.
_TIER_SIDES = {
    "tier-col-tier": "left", "tier-col-profile": "left",
    "tier-col-wave": "right", "tier-col-runs": "right", "tier-col-med": "right", "tier-col-max": "right",
}
_LEDGER_LINE_1 = ("ledger-tier", "ledger-wave", "ledger-gems", "ledger-coins", "ledger-cph")
_LEDGER_LINE_2 = ("ledger-dur", "ledger-cells", "ledger-profile", "ledger-when")
_LEDGER_WIDE_COLS = _LEDGER_LINE_1 + ("ledger-dur", "ledger-cells", "ledger-cause", "ledger-profile", "ledger-when")
_LEDGER_SIDES = {
    "ledger-tier": "left", "ledger-wave": "left", "ledger-gems": "left", "ledger-coins": "right", "ledger-cph": "right",
    "ledger-dur": "left", "ledger-cells": "left", "ledger-cause": "left", "ledger-when": "right",
}
_LINE_PX = 16  # one text line in either table
_EPS = 0.05  # px; layout positions are fractional, so "equal" is "within a twentieth of a pixel"

_GEOMETRY_JS = r"""
() => {
  const rect = (el) => {
    const b = el.getBoundingClientRect();
    return { left: b.left, right: b.right, top: b.top, bottom: b.bottom, height: b.height, shown: el.getClientRects().length > 0 };
  };
  // Baseline of every text node: a zero-size inline-block sits on the baseline of the line it is put in. The text is
  // wrapped for the measurement so the probe shares its line even where the parent is a flex container.
  const baselines = (cell) => {
    const texts = [];
    const walker = document.createTreeWalker(cell, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) if (walker.currentNode.textContent.trim()) texts.push(walker.currentNode);
    return texts.map((text) => {
      const parent = text.parentNode;
      const wrap = document.createElement('span');
      const probe = document.createElement('span');
      probe.style.cssText = 'display:inline-block;width:0;height:0;vertical-align:baseline;';
      parent.insertBefore(wrap, text);
      wrap.append(probe, text);
      const y = probe.getBoundingClientRect().bottom;
      parent.insertBefore(text, wrap);
      wrap.remove();
      return y;
    });
  };
  const row = (el) => {
    const out = { ...rect(el), cells: {} };
    for (const cell of el.children) {
      const name = Array.from(cell.classList).find((c) => c.startsWith('tier-col-') || c.startsWith('ledger-'));
      out.cells[name] = { ...rect(cell), baselines: cell.getClientRects().length > 0 ? baselines(cell) : [] };
    }
    return out;
  };
  const table = (box, head, rows) => ({ box: rect(box), head: row(head), rows: Array.from(rows).map(row) });
  const tiers = document.getElementById('tierSummaryList');
  const ledger = document.querySelector('#tabRuns .ledger-table');
  return {
    sidebar: rect(document.getElementById('runsSidebar')),
    tier: table(tiers, tiers.querySelector('.tier-table-head'), tiers.querySelectorAll('.tier-row')),
    ledger: table(ledger, ledger.querySelector('.ledger-head'), ledger.querySelectorAll('#runLedgerList > li')),
  };
}
"""


def _open_mixed(dashboard, viewport):
    page = dashboard.page
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    dashboard.install("base")
    dashboard.scenario["runs"] = _MIXED_RUNS
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 6'")
    page.wait_for_selector("#tierSummaryList .tier-row")
    return page


def _spread(values):
    return max(values) - min(values)


def _assert_columns_straight(table, sides, label):
    """One x per column, shared by the header label and every row, to the pixel."""
    for col, side in sides.items():
        cells = [r["cells"][col] for r in (table["head"], *table["rows"])]
        edges = [c[side] for c in cells if c["shown"]]
        assert len(edges) == len(table["rows"]) + 1, f"{label} {col}: a cell is not rendered"
        assert _spread(edges) <= _EPS, f"{label} column {col} is not straight on its {side} edge: {edges}"


def _assert_one_line(row, cols, label):
    """The cells sit on one line: same box height, same centre, and every piece of text on one baseline."""
    cells = [row["cells"][c] for c in cols]
    filled = [c for c in cells if c["height"]]  # an empty Gems or Profile cell has no box
    assert {round(c["height"], 2) for c in filled} == {_LINE_PX}, f"{label}: cell heights differ"
    centres = [(c["top"] + c["bottom"]) / 2 for c in cells]
    assert _spread(centres) <= _EPS, f"{label}: cells are not centred on one line: {centres}"
    # Text baselines too: a sans chip label beside monospace numbers can sit a pixel low inside equal boxes
    lines = [y for c in cells for y in c["baselines"]]
    assert _spread(lines) <= _EPS, f"{label}: text baselines differ: {lines}"
    return centres[0]


def _assert_rows_stacked(table, max_row_px, label):
    """Rows are one height, touch each other and the header (no card gaps), and stay within the compact budget."""
    rows = table["rows"]
    heights = {round(r["height"], 2) for r in rows}
    assert len(heights) == 1, f"{label}: row heights differ: {sorted(heights)}"
    assert max(heights) <= max_row_px, f"{label}: rows are {max(heights)}px, over the {max_row_px}px compact budget"
    assert abs(table["head"]["bottom"] - rows[0]["top"]) <= _EPS, f"{label}: gap between header and first row"
    for upper, lower in zip(rows, rows[1:]):
        assert abs(upper["bottom"] - lower["top"]) <= _EPS, f"{label}: gap between rows"
    # Header and rows share the box's inner edges: nothing is inset by a border the other lacks
    for r in (table["head"], *rows):
        inset = max(abs(r["left"] - table["head"]["left"]), abs(r["right"] - table["head"]["right"]))
        assert inset <= _EPS, f"{label}: a row is inset {inset}px from the header"


@pytest.mark.parametrize(
    ("viewport", "one_line"),
    [((1600, 960), False), ((1440, 900), True)],
    ids=["sidebar-1600x960", "stacked-1440x900"],
)
@pytest.mark.skipif(sys.platform != "win32", reason="Linux font metrics move text baselines by a pixel; CI's Windows run covers it")
def test_history_tables_are_compact_and_aligned_to_the_pixel(dashboard, viewport, one_line):
    page = _open_mixed(dashboard, viewport)

    tier_rows = page.locator("#tierSummaryList .tier-row")
    assert tier_rows.count() == 5
    assert tier_rows.nth(1).locator(".tier-col-wave").inner_text() == "W8112"
    assert tier_rows.nth(1).locator(".tier-col-med").inner_text() == "1.73T"
    assert tier_rows.nth(1).locator(".tier-col-max").inner_text() == "1.80T"
    assert tier_rows.nth(4).locator(".tier-col-med").inner_text() == "—"
    assert page.locator("#runLedgerList > li").count() == 6

    geo = page.evaluate(_GEOMETRY_JS)
    # 420px sidebar beside the stream at 1600 wide; a full-width stacked card at 1440
    assert (geo["sidebar"]["right"] - geo["sidebar"]["left"] > 640) is one_line

    # Measured Coins / hr: single-line rows, 27-30px cards with 4px gaps before
    tier = geo["tier"]
    _assert_rows_stacked(tier, 24, "by_tier")
    _assert_columns_straight(tier, _TIER_SIDES, "by_tier")
    for i, row in enumerate((tier["head"], *tier["rows"])):
        _assert_one_line(row, _TIER_SIDES, f"by_tier line {i}")

    # Run Ledger: two lines on one grid in the sidebar, one line when stacked wide; 47-49px cards with 5px gaps before
    ledger = geo["ledger"]
    sides = {**_LEDGER_SIDES, "ledger-profile": "left" if one_line else "right"}
    shown_labels = [col for col, cell in ledger["head"]["cells"].items() if cell["shown"]]
    if one_line:
        _assert_rows_stacked(ledger, 24, "ledger")
        assert sorted(shown_labels) == sorted(_LEDGER_WIDE_COLS)
        _assert_columns_straight(ledger, sides, "ledger")
        _assert_one_line(ledger["head"], _LEDGER_WIDE_COLS, "ledger header")
        for i, row in enumerate(ledger["rows"]):
            _assert_one_line(row, _LEDGER_WIDE_COLS, f"ledger row {i}")
    else:
        _assert_rows_stacked(ledger, 40, "ledger")
        assert sorted(shown_labels) == sorted(_LEDGER_LINE_1)
        _assert_columns_straight(ledger, {c: sides[c] for c in _LEDGER_LINE_1}, "ledger line 1")
        _assert_one_line(ledger["head"], _LEDGER_LINE_1, "ledger header")
        body = {"head": ledger["rows"][0], "rows": ledger["rows"][1:]}  # line 2 has no header labels
        _assert_columns_straight(body, {c: sides[c] for c in _LEDGER_LINE_2}, "ledger line 2")
        for i, row in enumerate(ledger["rows"]):
            assert not row["cells"]["ledger-cause"]["shown"], f"ledger row {i}: killed_by should be hidden in compact view"
            first = _assert_one_line(row, _LEDGER_LINE_1, f"ledger row {i} line 1")
            second = _assert_one_line(row, _LEDGER_LINE_2, f"ledger row {i} line 2")
            assert abs(second - first - _LINE_PX) <= _EPS, f"ledger row {i}: lines are not {_LINE_PX}px apart"
            # Both lines share the grid: Tier over Time, Wave over Cells, Coins over Profile, Rate over Ended
            cells = row["cells"]
            for upper, lower, side in (
                ("ledger-tier", "ledger-dur", "left"),
                ("ledger-wave", "ledger-cells", "left"),
                ("ledger-coins", "ledger-profile", "right"),
                ("ledger-cph", "ledger-when", "right"),
            ):
                assert abs(cells[upper][side] - cells[lower][side]) <= _EPS, f"ledger row {i}: {lower} is not under {upper}"

    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_history_details_are_instant_tips_that_nothing_clips(dashboard):
    page = _open_mixed(dashboard, (1600, 960))
    assert page.locator("#tabRuns [title]").count() == 0  # no slow native tooltips left

    tier_row = page.locator("#tierSummaryList .tier-row").nth(1)
    wave = tier_row.locator(".tier-col-wave")
    median = tier_row.locator(".tier-col-med")
    assert wave.get_attribute("data-tip") == "Median W8112\nMax W8236\nAvg W6777"
    assert median.get_attribute("data-tip") == "Median 1.73T/hr\nMean 1.65T/hr"
    assert wave.get_attribute("tabindex") == "0" and median.get_attribute("tabindex") == "0"  # keyboard reachable

    first = page.locator("#runLedgerList > li").first
    badge = first.locator(".ledger-gem-badge")
    tip = badge.get_attribute("data-tip")
    assert "288 gems from 64 logged collections" in tip
    assert "Ad 40 × 6 = 240" in tip and "Floating 24 × 2 = 48" in tip
    assert "Logged start" in tip and badge.get_attribute("aria-label") == tip
    badge.focus()
    assert badge.evaluate("el => getComputedStyle(el, '::after').content.includes('240')")
    assert first.locator(".ledger-wave").get_attribute("data-tip") == "Killed by Ranged"
    assert first.locator(".ledger-cells").inner_text() == "207Kc"
    assert first.locator(".ledger-cells").get_attribute("data-tip") == "207.16K cells"
    assert page.locator("#runLedgerList > li").nth(3).locator(".ledger-cells").inner_text() == "0c"
    assert first.locator(".ledger-cause").is_hidden()
    assert first.locator(".ledger-tier button").get_attribute("data-tip") == "Open wiki for T10"
    approx = page.locator("#runLedgerList > li").nth(4).locator(".ledger-dur")
    assert approx.get_attribute("data-tip").startswith("Approximate (clipped by restart)")
    truncated = page.locator("#runLedgerList > li").nth(5).locator(".ledger-profile")
    assert truncated.get_attribute("data-tip") == "Tier Push Long Name"

    # A tip is drawn outside its cell: any clipping box between the cell and the sidebar card would cut it off
    clipping = page.evaluate(
        """() => {
          const bad = [];
          for (const tip of document.querySelectorAll('#tabRuns .has-tip')) {
            if (tip.getClientRects().length === 0) continue;
            for (let n = tip; n; n = n.parentElement) {
              const cs = getComputedStyle(n);
              if (cs.overflowX !== 'visible' || cs.overflowY !== 'visible') bad.push(`${tip.className} < ${n.id || n.className}`);
              if (n.id === 'runsSidebar') break;
            }
          }
          return bad;
        }"""
    )
    assert clipping == []

    for cell in (wave, first.locator(".ledger-wave"), first.locator(".ledger-cells")):
        cell.hover()
        cell.evaluate(
            "el => new Promise((done) => { const tick = () => getComputedStyle(el, '::after').visibility === 'visible'"
            " ? done() : requestAnimationFrame(tick); tick(); })"
        )
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_ledger_compacts_cells_to_three_sig_figs(dashboard):
    page = dashboard.page
    page.set_viewport_size({"width": 1600, "height": 960})
    dashboard.install("base")
    samples = [
        ("207.16K", "207Kc"),
        ("210.20K", "210Kc"),
        ("42.56K", "42.6Kc"),
        ("6.86K", "6.86Kc"),
        ("999.6K", "1Mc"),
        ("1.5KK", "1.5KK"),
    ]
    dashboard.scenario["runs"] = {
        "by_tier": [],
        "runs": [
            _run(1768474800.0 - i * 3600, 10, 8000 - i, 36000.0, "18.0T", "1.80T", "Fast", "Farming", cells_raw=raw)
            for i, (raw, _) in enumerate(samples)
        ],
    }
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '6 of 6'")
    rows = page.locator("#runLedgerList > li")
    for i, (raw, expected) in enumerate(samples):
        cell = rows.nth(i).locator(".ledger-cells")
        assert cell.inner_text() == expected
        assert cell.get_attribute("data-tip") == f"{raw} cells"
    assert dashboard.console_errors == []
    assert dashboard.page_errors == []


def test_history_color_codes_profile_kinds_and_tournament_tiers(dashboard):
    page = dashboard.page
    page.set_viewport_size({"width": 1600, "height": 960})
    dashboard.install("base")
    dashboard.scenario["profiles"]["profiles"].extend([
        {"id": "shared-farm", "name": "Shared", "kind": "farm", "enabled": True, "priority": 50, "tier": {"mode": "current"}},
        {"id": "shared-push", "name": "Shared", "kind": "push", "enabled": True, "priority": 40, "tier": {"mode": "highest_unlocked"}},
    ])
    dashboard.scenario["runs"] = {
        "by_tier": [
            _tier(10, "Farming", 12, 8000, 8200, 7900, "1.70T", "1.72T", "1.80T"),
            _tier(12, "Tier Push", 2, 4100, 4200, 4100, "1.10T", "1.10T", "1.20T"),
            _tier(8, "Tournament", 3, 1700, 1800, 1700, "300M", "300M", "340M", tournament=True),
            _tier(9, "Deleted Profile", 1, 3000, 3000, 3000, "500B", "500B", "500B"),
            _tier(11, "Shared", 1, 2000, 2000, 2000, "400B", "400B", "400B"),
        ],
        "runs": [
            _run(1768474800.0, 10, 8085, 38340.0, "18.72T", "1.76T", "Ranged", "Farming"),
            _run(1768464000.0, 12, 4100, 7200.0, "2.20T", "1.10T", "Boss", "Renamed Push", profile_id="tier-push"),
            _run(1768453200.0, 8, 1762, 7200.0, "595.0M", "297.5M", "Fast", "Tournament", tournament=True),
            _run(1768442400.0, 9, 3000, 5400.0, "750B", "500B", "Fast", "Deleted Profile"),
            _run(1768431600.0, 11, 2000, 3600.0, "400B", "400B", "Fast", "Shared"),
        ],
    }
    page.goto(dashboard.base_url + "/")
    dashboard.wait_for_render()
    page.wait_for_function("document.getElementById('ledgerCount').textContent.trim() === '5 of 5'")

    tier_rows = page.locator("#tierSummaryList .tier-row")
    assert "farm" in (tier_rows.nth(0).locator(".profile-chip").get_attribute("class") or "").split()
    assert "push" in (tier_rows.nth(1).locator(".profile-chip").get_attribute("class") or "").split()
    assert "tournament" in (tier_rows.nth(2).locator(".profile-chip").get_attribute("class") or "").split()
    assert "is-tournament" in (tier_rows.nth(2).locator(".tier-tag").get_attribute("class") or "").split()
    assert "is-tournament" not in (tier_rows.nth(0).locator(".tier-tag").get_attribute("class") or "").split()
    # Unknown and ambiguous names fall back to neutral (no kind class).
    for idx in (3, 4):
        cls = (tier_rows.nth(idx).locator(".profile-chip").get_attribute("class") or "").split()
        assert not ({"farm", "push", "tournament"} & set(cls))

    ledger_rows = page.locator("#runLedgerList > li")
    assert "farm" in (ledger_rows.nth(0).locator(".profile-chip").get_attribute("class") or "").split()
    assert "push" in (ledger_rows.nth(1).locator(".profile-chip").get_attribute("class") or "").split()
    assert "tournament" in (ledger_rows.nth(2).locator(".profile-chip").get_attribute("class") or "").split()
    assert "is-tournament" in (ledger_rows.nth(2).locator(".ledger-tier button").get_attribute("class") or "").split()
    assert "is-tournament" not in (ledger_rows.nth(0).locator(".ledger-tier button").get_attribute("class") or "").split()
    for idx in (3, 4):
        cls = (ledger_rows.nth(idx).locator(".profile-chip").get_attribute("class") or "").split()
        assert not ({"farm", "push", "tournament"} & set(cls))

    assert dashboard.console_errors == []
    assert dashboard.page_errors == []
