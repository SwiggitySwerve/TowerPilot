// Telemetry tab: the metrics section (scope toggle, counters strip, per-profile rows) and the Recent Activity feed.
// Ported from app.js computeProfileGemsPerHour / renderMetrics / renderActivity; same elements, ids, classes and text.
import { render } from "preact";
import { useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, fmtInt, fmtRate, fmtTime } from "../ui.js";
import { status, metrics, metricsFailed, sidebarTab } from "../store.js";

export const enabled = true;

const EM_DASH = "—";

function computeProfileGemsPerHour(data, bucket) {
  const current = status.value;
  const byProfile = (data && data.by_profile && typeof data.by_profile === "object") ? data.by_profile : {};
  const activeId = (current && current.profile && current.profile.active_id)
    || (data && data.active_profile && data.active_profile.profile_id)
    || null;
  const activeName = (current && current.profile && current.profile.active_name)
    || (data && data.active_profile && data.active_profile.profile_name)
    || null;

  const entries = Object.values(byProfile);
  let matched = null;
  if (activeId) {
    matched = entries.find((e) => e && e.profile_id === activeId) || null;
  }
  if (!matched && activeName) {
    matched = entries.find((e) => e && e.profile_name === activeName) || null;
  }
  if (matched && Number.isFinite(Number(matched.gems_per_hour)) && Number(matched.gems_per_hour) > 0) {
    return `${fmtRate(matched.gems_per_hour)}/hr`;
  }
  if (bucket && Number(bucket.total_duration_sec) > 0 && Number(bucket.total_gems) >= 0) {
    const gph = Number(bucket.total_gems) / (Number(bucket.total_duration_sec) / 3600);
    return `${fmtRate(gph)}/hr`;
  }
  return EM_DASH;
}

function ProfileRow({ row }) {
  const name = row.profile_name || row.profile_id || "default";
  return html`<div class="metric-profile-row">
    <div class="metric-profile-left">
      <span class="metric-profile-name" title=${name}>${name}</span>
      <span style=${{ color: "var(--muted)" }}>${`${row.runs ?? 0}r`}</span>
    </div>
    <div class="metric-profile-stats">
      ${row.coins_per_hour_fmt ? html`<span class="cph-val">${`${row.coins_per_hour_fmt}/hr`}</span>` : null}
      <span class="metric-gph" title=${`${row.total_gems ?? 0} gems (${row.ad_gems ?? 0} ad, ${row.floating_gems ?? 0} float)`}>${`${fmtRate(row.gems_per_hour ?? 0)} g/hr`}</span>
    </div>
  </div>`;
}

function ProfileList({ data, failed }) {
  if (!data) {
    return html`<div id="metricsByProfileList" class="metrics-profile-list">
      <div class="ledger-empty">${failed ? "Telemetry unavailable." : "No profile metrics yet."}</div>
    </div>`;
  }
  const rows = (data.by_profile && typeof data.by_profile === "object") ? Object.values(data.by_profile) : [];
  rows.sort((a, b) => Number((b && b.runs) || 0) - Number((a && a.runs) || 0));
  if (rows.length === 0) {
    return html`<div id="metricsByProfileList" class="metrics-profile-list">
      <div class="ledger-empty">Complete a run to see per-profile stats.</div>
    </div>`;
  }
  return html`<div id="metricsByProfileList" class="metrics-profile-list">
    ${rows.slice(0, 6).map((row) => html`<${ProfileRow} row=${row} />`)}
  </div>`;
}

function Metrics() {
  const [scope, setScope] = useState("all_time");
  const data = metrics.value;
  const failed = metricsFailed.value;
  const bucket = data ? (scope === "session" ? (data.session || {}) : (data.all_time || {})) : null;

  let totalGems = EM_DASH;
  let runs = EM_DASH;
  let navTaps = EM_DASH;
  let gph = EM_DASH;
  let gemsTitle;
  let runsTitle;
  let tapsTitle;
  if (data) {
    const total = bucket.total_gems ?? ((bucket.ad_gems || 0) + (bucket.floating_gems || 0));
    totalGems = fmtInt(total);
    gemsTitle = `Ad: ${fmtInt(bucket.ad_gems ?? 0)} · Floating: ${fmtInt(bucket.floating_gems ?? 0)}`;
    runs = fmtInt(bucket.runs_completed ?? 0);
    runsTitle = `Restarted: ${fmtInt(bucket.runs_restarted ?? 0)}`;
    navTaps = fmtInt(bucket.nav_taps ?? 0);
    tapsTitle = `Holds: ${fmtInt(bucket.holds ?? 0)} · Freezes: ${fmtInt(bucket.freezes ?? 0)}`;
    gph = computeProfileGemsPerHour(data, bucket);
  }

  const pick = (e) => {
    const btn = e.target.closest("button[data-scope]");
    if (!btn) return;
    setScope(btn.dataset.scope === "session" ? "session" : "all_time");
  };
  const segButton = (value, label) => html`<button type="button" data-scope=${value} aria-pressed=${String(scope === value)} class=${scope === value ? "active" : undefined}>${label}</button>`;

  return html`<div id="metricsSection" class="sidebar-section" aria-label="Telemetry Metrics">
    <div class="section-heading">
      <span>Telemetry</span>
      <div class="metrics-header-actions">
        <div id="metricsScopeToggle" class="mini-seg" role="group" aria-label="Metrics scope" onClick=${pick}>
          ${segButton("all_time", "All-Time")}
          ${segButton("session", "Session")}
        </div>
        <a class="mini-btn metric-link" href="/api/metrics?format=prometheus" target="_blank" rel="noopener noreferrer" title="Prometheus metrics">Prom</a>
        <a class="mini-btn metric-link" href="/api/metrics?format=otlp" target="_blank" rel="noopener noreferrer" title="OTLP JSON metrics">OTLP</a>
      </div>
    </div>

    <div class="metrics-strip" aria-label="Telemetry Counters">
      <div class="metric-cell">
        <span class="stat-label">Total Gems</span>
        <span id="metricTotalGems" class="stat-value" title=${gemsTitle}>${totalGems}</span>
      </div>
      <div class="metric-cell">
        <span class="stat-label">Runs</span>
        <span id="metricRuns" class="stat-value" title=${runsTitle}>${runs}</span>
      </div>
      <div class="metric-cell">
        <span class="stat-label">Nav Taps</span>
        <span id="metricNavTaps" class="stat-value" title=${tapsTitle}>${navTaps}</span>
      </div>
      <div class="metric-cell">
        <span class="stat-label">Profile Gems/hr</span>
        <span id="metricGemsPerHour" class="stat-value">${gph}</span>
      </div>
    </div>

    <${ProfileList} data=${data} failed=${failed} />
  </div>`;
}

function activityRows(recent) {
  let rows = recent.slice();
  if (rows.length >= 2 && Number(rows[0].ts) < Number(rows[rows.length - 1].ts)) {
    rows = rows.slice(-8).reverse();
  } else {
    rows = rows.slice(0, 8);
  }
  return rows;
}

function Activity() {
  const current = status.value;
  const recent = current ? current.recent : null;
  const items = Array.isArray(recent) && recent.length > 0
    ? activityRows(recent).map((item) => html`<li class="activity-item">
        <span class="activity-ts">${fmtTime(item.ts)}</span>
        <span class="activity-msg">${item.msg || ""}</span>
      </li>`)
    : html`<li class="activity-empty">No recent activity yet.</li>`;
  return html`<div class="sidebar-section" aria-label="Recent Activity">
    <div class="section-heading">
      <span>Recent Activity</span>
    </div>
    <ul id="activityList" class="activity-list">${items}</ul>
  </div>`;
}

function Telemetry() {
  return html`<${Metrics} /><${Activity} />`;
}

export function mount(el) {
  // The root is the tab panel itself; its visibility follows the sidebar tab (the legacy tab effect leaves it alone).
  effect(() => {
    el.hidden = sidebarTab.value !== "telemetry";
  });
  render(html`<${Telemetry} />`, el);
}
