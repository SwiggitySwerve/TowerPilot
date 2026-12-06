// Alerts panel: the full-width strip with the freeze banner, the stuck banner (Unstick now), the run verdict line and the
// Setup Test and Battle Menu routine banners. The run verdict line replaces the old amber hold banner: what happens when this run ends, the
// keep-running switch, the one-press fix when nothing will happen, and Stop after this run.
import { render } from "preact";
import { status, profiles, post, mutate } from "../store.js";
import { postJson } from "../api.js";
import { presentRunState } from "../run_state.js";
import { html, ToggleBtn, MiniBtn } from "../ui.js";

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
  return html`
    <div id="freezeBanner" class="alert-banner red" hidden=${!battle.frozen}>
      <span>Battle wave appears frozen</span>
    </div>
    <div id="stuckBanner" class="alert-banner amber" hidden=${!stuckText}>
      <span id="stuckBannerText">${stuckText}</span>
      <button id="unstickBtn" class="mini-btn" type="button" onClick=${unstick}>Unstick now</button>
    </div>
    <div id="runVerdict" class=${"alert-banner" + (run.line.tone ? " " + run.line.tone : "")} hidden=${!status.value}>
      <${ToggleBtn} id="keepRunningBtn" variant="flow" title="Keep running after each run" on=${run.keepRunning.on} onClick=${() => sendRequest(run.keepRunning.request)} />
      <span id="runVerdictText">${run.line.text}</span>
      ${run.fix && status.value ? html`<${MiniBtn} id="runVerdictFixBtn" tone="amber" onClick=${() => sendRequest(run.fix.request, run.fix.toast)}>${run.fix.label}<//>` : null}
      <${MiniBtn} id="stopAfterBtn" onClick=${() => sendRequest(run.stopAfter.request, run.stopAfter.toast)}>${run.stopAfter.label}<//>
    </div>
    <div id="setupTestBanner" class="alert-banner cyan" hidden=${!st.active}>
      <span id="setupTestBannerText">${stText}</span>
      <button id="cancelSetupTestBtn" class="mini-btn" type="button" onClick=${cancelSetupTest}>Cancel</button>
    </div>
    <div id="battleMenuBanner" class="alert-banner cyan" hidden=${!bm.active}>
      <span id="battleMenuBannerText">${bmText}</span>
      <button id="cancelBattleMenuBtn" class="mini-btn" type="button" onClick=${cancelRoutine}>Cancel</button>
    </div>
    <div id="startupBanner" class=${"alert-banner " + (boot && boot.stuck ? "amber" : "cyan")} hidden=${!boot}>
      <span id="startupBannerText">${bootText}</span>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Alerts} />`, el);
}
