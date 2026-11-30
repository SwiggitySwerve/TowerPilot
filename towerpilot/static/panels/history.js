// History panel (#tabRuns): measured Coins/hr by tier and the Run Ledger. Ported from app.js renderLedger and
// findIterationGems; reads the runs and metrics signals, keeps the "Show more runs" count as local state.
import { render } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, fmtDuration, fmtRunWhen } from "../ui.js";
import { runs, metrics, sidebarTab, openWiki } from "../store.js";

export const enabled = true;

const LEDGER_STEP = 6;
const MUTED = "color: var(--muted);";

function WikiLink({ label, query, className = "inline-link" }) {
  return html`<button type="button" class=${className} title=${`Open wiki for ${label}`} onClick=${() => openWiki(query)}>${label}</button>`;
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

function TierRow({ row }) {
  const wavePart = row.avg_wave ? `avg W${row.avg_wave} · ` : "";
  return html`<div class="tier-row">
    <div class="tier-row-left">
      <${WikiLink} label=${`T${row.tier}${row.tournament ? "+" : ""}`} query=${`tier:${row.tier}`} className="inline-link tier-tag" />
      ${row.profile ? html`<span class="profile-chip" title=${row.profile}>${row.profile}</span>` : null}
      <span style=${MUTED}>${`${wavePart}${row.runs}r`}</span>
    </div>
    <span class="cph-val">${row.coins_per_hour_fmt ? `${row.coins_per_hour_fmt}/hr` : "—"}</span>
  </div>`;
}

function LedgerItem({ run, iterations, itemKey }) {
  const gemInfo = findIterationGems(run, iterations);
  const totalStr = run.total_coins_raw || "";
  const cphStr = run.coins_per_hour_fmt ? ` (${run.coins_per_hour_fmt}/hr)` : "";
  const exact = run.duration_exact !== false;
  const profileLabel = run.profile_name || run.profile;

  // Parts joined by " · " exactly as the legacy meta line builds them (separator and part are separate text nodes)
  const parts = [];
  if (run.duration_sec) {
    parts.push(html`<span style=${exact ? undefined : "color: var(--amber);"} title=${exact ? undefined : "Approximate (clipped by restart) — sync Battle History for exact timing"}>${(exact ? "" : "~") + fmtDuration(run.duration_sec)}</span>`);
  }
  if (run.cells_raw) parts.push(`${run.cells_raw} cells`);
  if (run.killed_by) parts.push(html`<${WikiLink} label=${run.killed_by} query=${run.killed_by} />`);
  if (profileLabel) parts.push(`[${profileLabel}]`);
  const leftMeta = [];
  parts.forEach((part, i) => {
    if (i > 0) leftMeta.push(" · ");
    leftMeta.push(part);
  });

  return html`<li class="ledger-item" data-run-key=${itemKey}>
    <div class="ledger-top">
      <span style="font-weight: 700;">
        ${run.tier !== null && run.tier !== undefined
          ? html`<${WikiLink} label=${`T${run.tier}${run.tournament ? "+" : ""}`} query=${`tier:${run.tier}`} />`
          : "T?"}
        ${run.wave !== null && run.wave !== undefined ? ` W${run.wave}` : " W?"}
        ${gemInfo ? html`<span class="ledger-gem-badge" title=${`Ad: ${gemInfo.ad} + Floating: ${gemInfo.fg}`}>${`+${gemInfo.total}g`}</span>` : null}
      </span>
      <span style=${run.coins_verified === false ? "color: var(--amber);" : "color: var(--green);"}>${totalStr ? `${totalStr}${cphStr}` : "—"}</span>
    </div>
    <div class="ledger-meta">
      <span>${parts.length ? leftMeta : "—"}</span>
      <span>${whenText(run)}</span>
    </div>
  </li>`;
}

function History() {
  const [ledgerShown, setLedgerShown] = useState(LEDGER_STEP); // survives background refreshes
  const listRef = useRef(null);
  const focusIndex = useRef(null);

  const metricsData = metrics.value;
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
    return html`<${LedgerItem} key=${itemKey} itemKey=${base} run=${run} iterations=${iterations} />`;
  });

  return html`<div class="sidebar-section">
      <div class="section-heading">Measured Coins / hr</div>
      <div id="tierSummaryList" class="tier-summary-list">
        ${byTier.length === 0
          ? html`<div class="ledger-empty">Complete a run to measure Coins/hr.</div>`
          : byTier.slice(0, 6).map((row, i) => html`<${TierRow} key=${i} row=${row} />`)}
      </div>
    </div>
    <div class="sidebar-section">
      <div class="section-heading">
        <span>Run Ledger</span>
        <span id="ledgerCount" class="gem-count">${runList.length > 0 ? `${shown} of ${runList.length}` : "0"}</span>
      </div>
      <ul id="runLedgerList" class="ledger-list" ref=${listRef}>
        ${runList.length === 0 ? html`<li class="ledger-empty">No completed runs logged yet.</li>` : items}
      </ul>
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
