// Alerts panel: the full-width strip with the freeze banner, the stuck banner (Unstick now), the run verdict line and the
// Setup Test and Battle Menu routine banners. Compact single-row banners with grouped left status / right actions,
// crisp 16x16 inline SVG icons, and downward instant CSS tooltips.
import { render } from "preact";
import { status, profiles, post, mutate } from "../store.js";
import { postJson } from "../api.js";
import { presentRunState } from "../run_state.js";
import { html, ToggleBtn, MiniBtn } from "../ui.js";

function AlertIcon({ name, size = 14, tone }) {
  const common = {
    class: "ui-svg alert-icon" + (tone ? ` ${tone}` : ""),
    width: size,
    height: size,
    viewBox: "0 0 16 16",
    fill: "none",
    stroke: "currentColor",
    "stroke-width": "1.6",
    "stroke-linecap": "round",
    "stroke-linejoin": "round",
    "aria-hidden": "true",
  };
  if (name === "freeze") {
    return html`<svg ...${common}><path d="M8 2v12M2.8 5l10.4 6M13.2 5 2.8 11" /></svg>`;
  }
  if (name === "warn") {
    return html`<svg ...${common}><path d="M8 2.4 14 13H2L8 2.4Z" /><path d="M8 6.3v3.2" /><circle cx="8" cy="11.2" r="0.55" fill="currentColor" stroke="none" /></svg>`;
  }
  if (name === "ok") {
    return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M5.6 8.2 7.3 9.9 10.6 6.4" /></svg>`;
  }
  if (name === "pause") {
    return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M6.6 5.8v4.4M9.4 5.8v4.4" /></svg>`;
  }
  if (name === "flask") {
    return html`<svg ...${common}><path d="M6.2 2.5h3.6M7 2.5v3.2L3.6 12a1.2 1.2 0 0 0 1 1.8h6.8a1.2 1.2 0 0 0 1-1.8L9 5.7V2.5" /></svg>`;
  }
  if (name === "activity") {
    return html`<svg ...${common}><path d="M2 8.5h2.5l1.6-4 2.4 7 1.7-3H14" /></svg>`;
  }
  return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" /></svg>`;
}

function verdictIconFor(kind) {
  if (kind === "ok") return { name: "ok", tone: "green" };
  if (kind === "off") return { name: "pause", tone: "muted" };
  if (kind === "hold" || kind === "stopping" || kind === "blocked") return { name: "warn", tone: "" };
  return { name: "info", tone: "muted" };
}

// Sends the request the run-state helper named. The profile-slot call keeps the profiles panel's status-only apply;
// the rest are plain posts. The panel decides nothing: the helper owns every body and toast.
function sendRequest(req, toast) {
  if (req.url === "/api/profile-slot") {
    return mutate(async () => {
      const data = await postJson(req.url, req.body);
      if (data.store) profiles.value = data.store;
      return data;
    }, { apply: "status", success: toast });
  }
  return post(req.url, req.body, { success: toast });
}

function cancelRoutine() {
  post("/api/routines", { action: "cancel" }, { success: "Battle Menu routine cancelled" });
}

function cancelSetupTest() {
  post("/api/setup-test", { action: "cancel" }, { success: "Setup test cancelled" });
}

// The answer carries no status (it never waits on the collector lock); the next status poll refreshes the banner.
function unstick() {
  post("/api/unstick", {}, { apply: "none", success: (data) => {
    const actions = (data && data.unstick && data.unstick.actions) || [];
    return actions.length ? `Unstuck: ${actions.join("; ")}` : "Unstuck: re-reading the screen";
  } });
}

function Alerts() {
  const data = status.value || {};
  const battle = data.battle || {};
  const bm = data.battle_menu || {};
  const st = data.setup_test || {};
  const run = presentRunState(status.value);
  // The stuck watch's report, or a soft cancel still ending an owner (pressing again forces it)
  const stuckText = data.no_progress
    ? `Looks stuck: ${data.no_progress}`
    : data.stuck_cancelling ? `Cancelling ${data.stuck_cancelling}; Unstick now forces it` : "";
  const stText = st.active ? (st.detail ? String(st.detail) : `Setup test: ${st.phase || "running"}`) : "Setup test running…";
  const bmText = !bm.active ? "Running routine…" : bm.detail ? String(bm.detail) : "Running Battle Menu routine…";
  // Startup health: shown until every link a run needs is ready (the tray logs the summary line once it is)
  const boot = data.startup && !data.startup.done ? data.startup : null;
  const bootText = !boot ? "" : (boot.stuck ? "Startup stuck: " : "Starting up: ") + `waiting for ${boot.waiting_for}`
    + (boot.detail ? ` (${boot.detail})` : "") + ` · ${Math.round(boot.elapsed_sec || 0)}s`;
  const vIcon = verdictIconFor(run.line.kind);
  const keepTip = run.keepRunning.on
    ? "Auto-restarts battles after each run. Click to turn off Auto Re-Battle & Direct Retry."
    : "Auto-restart is off. Click to enable End Stats → Home & Auto Re-Battle.";
  const stopTip = run.stopAfter.armed
    ? "Clear the armed hold and keep starting new runs"
    : "Arm a one-time hold after the current run finishes";

  return html`
    <div id="freezeBanner" class="alert-banner red" hidden=${!battle.frozen}>
      <div class="alert-banner-main">
        <${AlertIcon} name="freeze" />
        <span>Battle wave appears frozen</span>
      </div>
    </div>
    <div id="stuckBanner" class="alert-banner amber" hidden=${!stuckText}>
      <div class="alert-banner-main">
        <${AlertIcon} name="warn" />
        <span id="stuckBannerText">${stuckText}</span>
      </div>
      <div class="alert-banner-actions">
        <button id="unstickBtn" class="mini-btn amber has-tip tip-right" type="button" data-tip="Release hold or force-cancel stuck task and re-read screen" onClick=${unstick}>Unstick now</button>
      </div>
    </div>
    <div id="runVerdict" class=${"alert-banner" + (run.line.tone ? " " + run.line.tone : "")} hidden=${!status.value}>
      <div class="verdict-main">
        <div class="verdict-switch">
          <${ToggleBtn} id="keepRunningBtn" variant="flow" aria-label="Keep running after each run" on=${run.keepRunning.on} onClick=${() => sendRequest(run.keepRunning.request)} />
          <span class="verdict-switch-label">Keep running</span>
          <span class="tip-trigger has-tip tip-left" data-tip=${keepTip} aria-label=${keepTip} tabindex="0">
            <${AlertIcon} name="info" size=${12} />
          </span>
        </div>
        <span class="verdict-sep" aria-hidden="true"></span>
        <div class="verdict-status">
          <${AlertIcon} name=${vIcon.name} tone=${vIcon.tone} />
          <span id="runVerdictText" class="verdict-text">${run.line.text}</span>
        </div>
      </div>
      <div class="verdict-actions">
        ${run.fix && status.value ? html`<${MiniBtn} id="runVerdictFixBtn" tone="amber" onClick=${() => sendRequest(run.fix.request, run.fix.toast)}>${run.fix.label}<//>` : null}
        <${MiniBtn} id="stopAfterBtn" tone=${run.stopAfter.armed ? "cyan" : undefined} className="has-tip tip-right" data-tip=${stopTip} onClick=${() => sendRequest(run.stopAfter.request, run.stopAfter.toast)}>${run.stopAfter.label}<//>
      </div>
    </div>
    <div id="setupTestBanner" class="alert-banner cyan" hidden=${!st.active}>
      <div class="alert-banner-main">
        <${AlertIcon} name="flask" />
        <span id="setupTestBannerText">${stText}</span>
      </div>
      <div class="alert-banner-actions">
        <button id="cancelSetupTestBtn" class="mini-btn has-tip tip-right" type="button" data-tip="Abort the running Setup Test" onClick=${cancelSetupTest}>Cancel</button>
      </div>
    </div>
    <div id="battleMenuBanner" class="alert-banner cyan" hidden=${!bm.active}>
      <div class="alert-banner-main">
        <${AlertIcon} name="activity" />
        <span id="battleMenuBannerText">${bmText}</span>
      </div>
      <div class="alert-banner-actions">
        <button id="cancelBattleMenuBtn" class="mini-btn has-tip tip-right" type="button" data-tip="Cancel the active Battle Menu routine" onClick=${cancelRoutine}>Cancel</button>
      </div>
    </div>
    <div id="startupBanner" class=${"alert-banner " + (boot && boot.stuck ? "amber" : "cyan")} hidden=${!boot}>
      <div class="alert-banner-main">
        <${AlertIcon} name=${boot && boot.stuck ? "warn" : "activity"} />
        <span id="startupBannerText">${bootText}</span>
      </div>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Alerts} />`, el);
}
