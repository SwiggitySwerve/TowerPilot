// Telemetry tab: compact 4-column KPI bar, vertically aligned per-profile metrics table with instant .has-tip
// tooltips, and flush Recent Activity feed.
import { render } from "preact";
import { useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, fmtDuration, fmtInt, fmtRate, fmtTime, resolveProfileKind } from "../ui.js";
import { status, metrics, metricsFailed, profiles, sidebarTab } from "../store.js";

export const enabled = true;

const EM_DASH = "—";

function computeProfileGemsPerHourInfo(data, bucket, scope) {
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
    const label = matched.profile_name || matched.profile_id || "Active profile";
    const rate = `${fmtRate(matched.gems_per_hour)}/hr`;
    return {
      value: rate,
      tip: `Active profile: ${label}\n${rate} · ${fmtInt(matched.total_gems ?? 0)} total gems`,
    };
  }
  if (bucket && Number(bucket.total_duration_sec) > 0 && Number(bucket.total_gems) >= 0) {
    const gph = Number(bucket.total_gems) / (Number(bucket.total_duration_sec) / 3600);
    const rate = `${fmtRate(gph)}/hr`;
    const scopeLabel = scope === "session" ? "Session average" : "All-time average";
    return {
      value: rate,
      tip: `${scopeLabel}\n${rate} over ${fmtDuration(bucket.total_duration_sec)}`,
    };
  }
  return { value: EM_DASH, tip: data ? "Active profile gems/hr" : undefined };
}

function ProfileRow({ row, profileStore }) {
  const name = row.profile_name || row.profile_id || "default";
  const kind = resolveProfileKind(row, profileStore);
  const nameTipLines = [name];
  const waveBits = [];
  if (row.avg_wave !== null && row.avg_wave !== undefined) waveBits.push(`Avg W${row.avg_wave}`);
  if (row.best_wave !== null && row.best_wave !== undefined) waveBits.push(`Best W${row.best_wave}`);
  if (waveBits.length > 0) nameTipLines.push(waveBits.join(" · "));
  if (row.avg_duration_sec) nameTipLines.push(`Avg run: ${fmtDuration(row.avg_duration_sec)}`);
  const nameTip = nameTipLines.join("\n");
  const gemsTip = `${fmtInt(row.total_gems ?? 0)} gems (${fmtInt(row.ad_gems ?? 0)} ad · ${fmtInt(row.floating_gems ?? 0)} float)`;

  return html`<div class="metric-profile-row">
    <span class="metric-col-name has-tip tip-left" data-tip=${nameTip} aria-label=${nameTip} tabindex="0">
      <span class=${"profile-chip" + (kind ? ` ${kind}` : "")}>${name}</span>
    </span>
    <span class="metric-col-runs">${`${row.runs ?? 0}r`}</span>
    <span class="metric-col-cph">
      ${row.coins_per_hour_fmt
        ? html`<span class="cph-val">${`${row.coins_per_hour_fmt}/hr`}</span>`
        : html`<span class="tier-cell-empty" aria-hidden="true">${EM_DASH}</span>`}
    </span>
    <span class="metric-col-gph metric-gph has-tip tip-right" data-tip=${gemsTip} aria-label=${gemsTip} tabindex="0">${`${fmtRate(row.gems_per_hour ?? 0)} g/hr`}</span>
  </div>`;
}

function ProfileList({ data, failed }) {
  const profileStore = profiles.value;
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
    <div class="metric-profile-head" aria-hidden="true">
      <span class="metric-col-name">Profile</span>
      <span class="metric-col-runs">Runs</span>
      <span class="metric-col-cph">Coins/hr</span>
      <span class="metric-col-gph">Gems/hr</span>
    </div>
    ${rows.slice(0, 6).map((row, idx) => html`<${ProfileRow} key=${row.profile_id || row.profile_name || idx} row=${row} profileStore=${profileStore} />`)}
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
  let gemsTip;
  let runsTip;
  let tapsTip;
  let gphTip;
  if (data) {
    const total = bucket.total_gems ?? ((bucket.ad_gems || 0) + (bucket.floating_gems || 0));
    totalGems = fmtInt(total);
    gemsTip = `Total gems: ${totalGems}\nAd: ${fmtInt(bucket.ad_gems ?? 0)} · Floating: ${fmtInt(bucket.floating_gems ?? 0)}`;
    runs = fmtInt(bucket.runs_completed ?? 0);
    runsTip = `Completed: ${runs}\nRestarted: ${fmtInt(bucket.runs_restarted ?? 0)}`;
    navTaps = fmtInt(bucket.nav_taps ?? 0);
    tapsTip = `Nav taps: ${navTaps}\nHolds: ${fmtInt(bucket.holds ?? 0)} · Freezes: ${fmtInt(bucket.freezes ?? 0)}`;
    const gphInfo = computeProfileGemsPerHourInfo(data, bucket, scope);
    gph = gphInfo.value;
    gphTip = gphInfo.tip;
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
        <a class="mini-btn metric-link has-tip tip-down tip-right" href="/api/metrics?format=prometheus" target="_blank" rel="noopener noreferrer" data-tip="Open Prometheus metrics" aria-label="Open Prometheus metrics">Prom</a>
        <a class="mini-btn metric-link has-tip tip-down tip-right" href="/api/metrics?format=otlp" target="_blank" rel="noopener noreferrer" data-tip="Open OTLP JSON metrics" aria-label="Open OTLP JSON metrics">OTLP</a>
      </div>
    </div>

    <div class="metrics-strip" aria-label="Telemetry Counters">
      <div class="metric-cell has-tip tip-down tip-left" data-tip=${gemsTip} aria-label=${gemsTip} tabindex=${gemsTip ? "0" : undefined}>
        <span class="stat-label">Gems</span>
        <span id="metricTotalGems" class="stat-value metric-val-cyan">${totalGems}</span>
      </div>
      <div class="metric-cell has-tip tip-down" data-tip=${runsTip} aria-label=${runsTip} tabindex=${runsTip ? "0" : undefined}>
        <span class="stat-label">Runs</span>
        <span id="metricRuns" class="stat-value">${runs}</span>
      </div>
      <div class="metric-cell has-tip tip-down" data-tip=${tapsTip} aria-label=${tapsTip} tabindex=${tapsTip ? "0" : undefined}>
        <span class="stat-label">Nav Taps</span>
        <span id="metricNavTaps" class="stat-value">${navTaps}</span>
      </div>
      <div class="metric-cell has-tip tip-down tip-right" data-tip=${gphTip} aria-label=${gphTip} tabindex=${gphTip ? "0" : undefined}>
        <span class="stat-label">Gems/hr</span>
        <span id="metricGemsPerHour" class="stat-value metric-val-cyan">${gph}</span>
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
  const rows = Array.isArray(recent) && recent.length > 0 ? activityRows(recent) : [];
  const items = rows.length > 0
    ? rows.map((item) => html`<li class="activity-item">
        <span class="activity-ts">${fmtTime(item.ts)}</span>
        <span class="activity-msg">${item.msg || ""}</span>
      </li>`)
    : html`<li class="activity-empty">No recent activity yet.</li>`;
  return html`<div class="sidebar-section" aria-label="Recent Activity">
    <div class="section-heading">
      <span>Recent Activity</span>
      ${rows.length > 0 && html`<span id="activityCount" class="gem-count">${rows.length}</span>`}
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
