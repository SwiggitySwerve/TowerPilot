// History panel (#tabRuns): measured Coins/hr by tier and the Run Ledger. Ported from app.js renderLedger and
// findIterationGems; reads the runs and metrics signals, keeps the "Show more runs" count as local state.
import { render } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, fmtDuration, fmtRunWhen, resolveProfileKind } from "../ui.js";
import { runs, metrics, profiles, sidebarTab, openWiki } from "../store.js";

export const enabled = true;

const LEDGER_STEP = 6;
const CELL_SUFFIXES = ["", "K", "M", "B", "T", "q", "Q", "s", "S", "O", "N", "D"];

// Compact raw cell counts to at most 3 significant digits ("207.16K" -> "207K", "6.86K" -> "6.86K", "0" -> "0").
// Returns null when the input cannot be parsed as a known Tower amount so callers avoid appending a stray "c".
function fmtCompactCells(raw) {
  if (raw === null || raw === undefined) return null;
  const text = String(raw).trim();
  if (!text) return null;
  const m = text.match(/^([\d,]+(?:\.\d+)?)\s*([a-zA-Z]*)$/);
  if (!m) return null;
  let num = Number(m[1].replace(/,/g, ""));
  if (!Number.isFinite(num) || num < 0) return null;
  let sfx = m[2] || "";
  if (sfx === "k" || sfx === "m" || sfx === "b" || sfx === "t" || sfx === "o" || sfx === "n" || sfx === "d") {
    sfx = sfx.toUpperCase();
  }
  let idx = CELL_SUFFIXES.indexOf(sfx);
  if (idx === -1) return null;
  if (num === 0) return "0";
  while (num >= 1000 && idx < CELL_SUFFIXES.length - 1) {
    num /= 1000;
    idx += 1;
  }
  let rounded = Number(num.toPrecision(3));
  if (rounded >= 1000 && idx < CELL_SUFFIXES.length - 1) {
    rounded = Number((rounded / 1000).toPrecision(3));
    idx += 1;
  }
  return `${rounded}${CELL_SUFFIXES[idx]}`;
}

// Instant .has-tip tooltip; tip=false where a parent cell already carries the tooltip (a tip inside a clipped cell is cut off)
function WikiLink({ label, query, className = "inline-link", tip = true }) {
  const hint = `Open wiki for ${label}`;
  return html`<button type="button" class=${className + (tip ? " has-tip tip-left" : "")} data-tip=${tip ? hint : undefined} aria-label=${hint} onClick=${() => openWiki(query)}>${label}</button>`;
}

function findIterationGems(run, iterations) {
  let ad = Number(run.ad_gems || 0);
  let fg = Number(run.floating_gems || 0);
  if (ad > 0 || fg > 0) {
    return { ad, fg, total: ad + fg };
  }
  if (iterations.length === 0) return null;

  let match = null;
  if (run.iteration_id) {
    match = iterations.find((it) => it && it.iteration_id === run.iteration_id) || null;
  }
  if (!match && (run.iso || run.ts || run.ended_at)) {
    const tsNum = Number(run.ts);
    match = iterations.find((it) => {
      if (!it || it.tier !== run.tier || it.wave !== run.wave) return false;
      if (run.iso && it.ended_at && it.ended_at === run.iso) return true;
      if (run.ended_at && it.ended_at && it.ended_at === run.ended_at) return true;
      if (Number.isFinite(tsNum) && it.ended_at !== null && it.ended_at !== undefined) {
        const itSec = typeof it.ended_at === "string"
          ? Date.parse(it.ended_at) / 1000
          : Number(it.ended_at);
        if (Number.isFinite(itSec) && Math.abs(itSec - tsNum) < 3) return true;
      }
      return false;
    }) || null;
  }
  if (!match) return null;
  ad = Number(match.ad_gems || 0);
  fg = Number(match.floating_gems || 0);
  return (ad + fg) > 0 ? { ad, fg, total: ad + fg } : null;
}

// Timestamped runs key on their timestamp; Battle History rows reuse its dedup fields (history_entry_key), which never
// change on a later sync (a duration correction keeps focus on the same run)
function runKey(run) {
  return (run.ts ?? run.ended_at) != null
    ? `t:${run.ts ?? run.ended_at}`
    : `h:${run.date ?? ""}|${run.tier ?? ""}|${run.tournament ? 1 : 0}|${run.wave ?? ""}|${run.total_coins_raw || run.coins_raw || ""}`;
}

function whenText(run) {
  if (run.ts !== undefined && run.ts !== null) return fmtRunWhen(run.ts);
  if (run.ended_at) return fmtRunWhen(run.ended_at);
  if (run.date) {
    const dayMs = Date.parse(String(run.date));
    return Number.isFinite(dayMs)
      ? new Date(dayMs).toLocaleDateString(undefined, { month: "short", day: "numeric" })
      : String(run.date);
  }
  return "";
}

function TierRow({ row, profileStore }) {
  const medWave = row.median_wave ?? row.avg_wave;
  const maxWave = row.best_wave ?? medWave;
  const waveTipBits = [];
  if (medWave !== null && medWave !== undefined) waveTipBits.push(`Median W${medWave}`);
  if (maxWave !== null && maxWave !== undefined) waveTipBits.push(`Max W${maxWave}`);
  if (row.avg_wave !== null && row.avg_wave !== undefined) waveTipBits.push(`Avg W${row.avg_wave}`);
  const waveTip = waveTipBits.join("\n") || undefined;

  const medCph = row.median_coins_per_hour_fmt ?? row.coins_per_hour_fmt;
  const maxCph = row.max_coins_per_hour_fmt ?? row.coins_per_hour_fmt;
  const medTipBits = [];
  if (medCph) medTipBits.push(`Median ${medCph}/hr`);
  if (row.coins_per_hour_fmt) medTipBits.push(`Mean ${row.coins_per_hour_fmt}/hr`);
  const medTip = medTipBits.join("\n") || undefined;
  const kind = row.profile ? resolveProfileKind(row, profileStore) : "";

  return html`<div class="tier-row">
    <span class="tier-col-tier">
      <${WikiLink} label=${`T${row.tier}${row.tournament ? "+" : ""}`} query=${`tier:${row.tier}`} className=${"inline-link tier-tag" + (row.tournament ? " is-tournament" : "")} />
    </span>
    <span class=${"tier-col-profile" + (row.profile ? " has-tip tip-left" : "")} data-tip=${row.profile || undefined}>
      ${row.profile
        ? html`<span class=${"profile-chip" + (kind ? ` ${kind}` : "")}>${row.profile}</span>`
        : html`<span class="tier-cell-empty" aria-hidden="true">—</span>`}
    </span>
    ${medWave !== null && medWave !== undefined
      ? html`<span class="tier-col-wave has-tip" data-tip=${waveTip} aria-label=${waveTip} tabindex="0">${`W${medWave}`}</span>`
      : html`<span class="tier-col-wave tier-cell-empty">—</span>`}
    <span class="tier-col-runs">${`${row.runs}r`}</span>
    ${medCph
      ? html`<span class="tier-col-med cph-val has-tip tip-right" data-tip=${medTip} aria-label=${medTip} tabindex="0">${medCph}</span>`
      : html`<span class="tier-col-med tier-cell-empty">—</span>`}
    <span class=${"tier-col-max " + (maxCph ? "cph-max" : "tier-cell-empty")}>${maxCph || "—"}</span>
  </div>`;
}

// One flat grid row: compact sidebar hides Killed by (shown on Wave hover) and puts compact Cells under Wave;
// wide stacked layout shows all ten columns on one line.
function LedgerItem({ run, iterations, itemKey, profileStore }) {
  const gemInfo = findIterationGems(run, iterations);
  const totalStr = run.total_coins_raw || "";
  const cphStr = run.coins_per_hour_fmt ? `${run.coins_per_hour_fmt}/hr` : "";
  const exact = run.duration_exact !== false;
  const approx = Boolean(run.duration_sec) && !exact;
  const profileLabel = run.profile_name || run.profile || "";
  const profileKind = profileLabel ? resolveProfileKind(run, profileStore) : "";
  const unverified = run.coins_verified === false ? " is-unverified" : "";
  const valueClass = (base, text) => base + (text ? unverified : " tier-cell-empty");

  const waveText = run.wave !== null && run.wave !== undefined ? `W${run.wave}` : "W?";
  const killerTip = run.killed_by ? `Killed by ${run.killed_by}` : undefined;
  const cellsRaw = run.cells_raw === null || run.cells_raw === undefined ? "" : String(run.cells_raw).trim();
  const cellsCompact = fmtCompactCells(cellsRaw);
  const cellsDisplay = cellsCompact !== null ? `${cellsCompact}c` : cellsRaw;
  const cellsTip = cellsDisplay ? `${cellsRaw} cells` : undefined;

  return html`<li class="ledger-item" data-run-key=${itemKey}>
    <span class="ledger-tier">
      ${run.tier !== null && run.tier !== undefined
        ? html`<${WikiLink} label=${`T${run.tier}${run.tournament ? "+" : ""}`} query=${`tier:${run.tier}`} className=${"inline-link" + (run.tournament ? " is-tournament" : "")} />`
        : "T?"}
    </span>
    ${killerTip
      ? html`<span class="ledger-wave has-tip tip-left" data-tip=${killerTip} aria-label=${`${waveText}, ${killerTip}`} tabindex="0">${waveText}</span>`
      : html`<span class="ledger-wave">${waveText}</span>`}
    <span class="ledger-gems">
      ${gemInfo ? html`<span class="ledger-gem-badge has-tip tip-left" data-tip=${`Ad: ${gemInfo.ad} + Floating: ${gemInfo.fg}`}>${`+${gemInfo.total}g`}</span>` : null}
    </span>
    <span class=${valueClass("ledger-coins", totalStr)}>${totalStr || "—"}</span>
    <span class=${valueClass("ledger-cph", cphStr)}>${cphStr || "—"}</span>
    ${run.duration_sec
      ? html`<span class=${"ledger-dur" + (approx ? " is-approx has-tip tip-left" : "")} data-tip=${approx ? "Approximate (clipped by restart) — sync Battle History for exact timing" : undefined}>${(exact ? "" : "~") + fmtDuration(run.duration_sec)}</span>`
      : html`<span class="ledger-dur tier-cell-empty">—</span>`}
    ${cellsDisplay
      ? html`<span class="ledger-cells has-tip tip-left" data-tip=${cellsTip} aria-label=${cellsTip} tabindex="0">${cellsDisplay}</span>`
      : html`<span class="ledger-cells tier-cell-empty" aria-hidden="true">—</span>`}
    ${run.killed_by
      ? html`<span class="ledger-cause has-tip tip-left" data-tip=${killerTip}>
          <span class="ledger-cause-text"><${WikiLink} label=${run.killed_by} query=${run.killed_by} tip=${false} /></span>
        </span>`
      : html`<span class="ledger-cause tier-cell-empty" aria-hidden="true">—</span>`}
    <span class=${"ledger-profile" + (profileLabel ? " has-tip tip-right" : "")} data-tip=${profileLabel || undefined}>
      ${profileLabel ? html`<span class=${"profile-chip" + (profileKind ? ` ${profileKind}` : "")}>${profileLabel}</span>` : null}
    </span>
    <span class="ledger-when">${whenText(run)}</span>
  </li>`;
}

function History() {
  const [ledgerShown, setLedgerShown] = useState(LEDGER_STEP); // survives background refreshes
  const listRef = useRef(null);
  const focusIndex = useRef(null);

  const metricsData = metrics.value;
  const profileStore = profiles.value;
  const iterations = metricsData && Array.isArray(metricsData.iterations) ? metricsData.iterations : [];
  // The ledger comes from /api/runs; until that loads, the metrics' iterations stand in for it.
  let payload = runs.value;
  if (!payload && iterations.length > 0) {
    payload = { by_tier: Array.isArray(metricsData.by_tier) ? metricsData.by_tier : [], runs: iterations };
  }
  const byTier = Array.isArray(payload && payload.by_tier) ? payload.by_tier : [];
  const runList = Array.isArray(payload && payload.runs) ? payload.runs : [];
  const shown = Math.min(ledgerShown, runList.length);

  useLayoutEffect(() => {
    const index = focusIndex.current;
    focusIndex.current = null;
    const item = index === null || !listRef.current ? null : listRef.current.children[index];
    if (item) {
      item.tabIndex = -1;
      item.focus();
    }
  });

  const showMore = () => {
    const firstNew = Math.min(ledgerShown, runList.length);
    // The button vanishes with the last batch: keep keyboard focus on the first newly revealed run
    if (runList.length <= ledgerShown + LEDGER_STEP) focusIndex.current = firstNew;
    setLedgerShown(ledgerShown + LEDGER_STEP);
  };

  const seen = new Map();
  const items = runList.slice(0, shown).map((run) => {
    const base = runKey(run);
    const n = seen.get(base) || 0;
    seen.set(base, n + 1);
    const itemKey = n === 0 ? base : `${base}#${n}`;
    return html`<${LedgerItem} key=${itemKey} itemKey=${base} run=${run} iterations=${iterations} profileStore=${profileStore} />`;
  });

  return html`<div class="sidebar-section">
      <div class="section-heading">Measured Coins / hr</div>
      <div id="tierSummaryList" class=${"tier-summary-list" + (byTier.length > 0 ? " history-table" : "")}>
        ${byTier.length === 0
          ? html`<div class="ledger-empty">Complete a run to measure Coins/hr.</div>`
          : html`
            <div class="tier-table-head" aria-hidden="true">
              <span class="tier-col-tier">Tier</span>
              <span class="tier-col-profile">Profile</span>
              <span class="tier-col-wave">Med W</span>
              <span class="tier-col-runs">Runs</span>
              <span class="tier-col-med">Median</span>
              <span class="tier-col-max">Max</span>
            </div>
            ${byTier.slice(0, 6).map((row, i) => html`<${TierRow} key=${i} row=${row} profileStore=${profileStore} />`)}
          `}
      </div>
    </div>
    <div class="sidebar-section">
      <div class="section-heading">
        <span>Run Ledger</span>
        <span id="ledgerCount" class="gem-count">${runList.length > 0 ? `${shown} of ${runList.length}` : "0"}</span>
      </div>
      ${runList.length === 0
        ? html`<ul id="runLedgerList" class="ledger-list" ref=${listRef}><li class="ledger-empty">No completed runs logged yet.</li></ul>`
        : html`<div class="ledger-table history-table">
          <div class="ledger-head" aria-hidden="true">
            <span class="ledger-tier">Tier</span>
            <span class="ledger-wave">Wave</span>
            <span class="ledger-gems">Gems</span>
            <span class="ledger-coins">Coins</span>
            <span class="ledger-cph">Rate</span>
            <span class="ledger-dur">Time</span>
            <span class="ledger-cells">Cells</span>
            <span class="ledger-cause">Killed by</span>
            <span class="ledger-profile">Profile</span>
            <span class="ledger-when">Ended</span>
          </div>
          <ul id="runLedgerList" class="ledger-list" ref=${listRef}>${items}</ul>
        </div>`}
      <button id="ledgerMoreBtn" class="mini-btn ledger-more-btn" type="button" hidden=${runList.length <= shown} onClick=${showMore}>${payload ? `Show more runs (${runList.length - shown} left)` : "Show more runs"}</button>
    </div>`;
}

export function mount(el) {
  // The tab buttons are shell; this panel owns its own visibility.
  effect(() => {
    el.hidden = sidebarTab.value !== "runs";
  });
  render(html`<${History} />`, el);
}
