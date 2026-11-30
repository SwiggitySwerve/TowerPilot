// Alerts panel: the full-width strip with the freeze, hold, Setup Test and Battle Menu routine banners.
// Ported from the guarded blocks for 'alerts' in app.js (render and the Cancel / Resume click handlers).
import { render } from "preact";
import { status, post } from "../store.js";
import { html } from "../ui.js";

export const enabled = true;

// The header's state pill and this strip's hold banner come from one decision (app.js render): a nav hold keeps its
// own label and Resume control, and Frozen (an alarm) outranks the outlook. Returns { text, resumeHidden } or null.
function holdBannerOf(data) {
  const battle = data.battle || {};
  const flow = data.run_flow || {};
  const outlook = data.run_outlook || {};
  const running = Boolean(data.running);
  const anyFlow = [flow.auto_home, flow.auto_retry, flow.auto_battle, flow.auto_resume].some(Boolean);
  if (Boolean(flow.holding)) {
    return {
      text: flow.status ? String(flow.status) : "Holding at Home",
      resumeHidden: !(
        flow.hold_reason === "finish_and_stop"
        || flow.hold_reason === "max_runs"
        || flow.hold_reason === "tier_mismatch"
      ),
    };
  }
  if (battle.frozen) return null;
  if (running && anyFlow && outlook.will_start === false && !battle.live) {
    // The server says no battle starts after this run.
    return { text: String(outlook.text || "") || "Holding at Home", resumeHidden: true };
  }
  return null;
}

function updateRunRules(payload, toastLabel) {
  return post("/api/run-rules", payload, { success: toastLabel });
}

function resume() {
  const current = status.peek();
  const reason = current && current.run_flow && current.run_flow.hold_reason;
  if (reason === "finish_and_stop") {
    updateRunRules({ finish_and_stop: false }, "Resuming auto-restart");
  } else if (reason === "max_runs") {
    updateRunRules({ action: "reset_run_count" }, "Counter reset — resuming");
  } else if (reason === "tier_mismatch") {
    updateRunRules({ expected_tier: 0 }, "Expected tier cleared");
  }
}

function cancelRoutine() {
  post("/api/routines", { action: "cancel" }, { success: "Battle Menu routine cancelled" });
}

function cancelSetupTest() {
  post("/api/setup-test", { action: "cancel" }, { success: "Setup test cancelled" });
}

function Alerts() {
  const data = status.value || {};
  const battle = data.battle || {};
  const bm = data.battle_menu || {};
  const st = data.setup_test || {};
  const hold = holdBannerOf(data);
  const stText = st.active ? (st.detail ? String(st.detail) : `Setup test: ${st.phase || "running"}`) : "Setup test running…";
  const bmText = !bm.active ? "Running routine…" : bm.detail ? String(bm.detail) : "Running Battle Menu routine…";
  return html`
    <div id="freezeBanner" class="alert-banner red" hidden=${!battle.frozen}>
      <span>Battle wave appears frozen</span>
    </div>
    <div id="holdBanner" class="alert-banner amber" hidden=${!hold}>
      <span id="holdBannerText">${hold ? hold.text : "Holding at Home"}</span>
      <button id="resumeHoldBtn" class="mini-btn amber" type="button" hidden=${!hold || hold.resumeHidden} onClick=${resume}>Resume</button>
    </div>
    <div id="setupTestBanner" class="alert-banner cyan" hidden=${!st.active}>
      <span id="setupTestBannerText">${stText}</span>
      <button id="cancelSetupTestBtn" class="mini-btn" type="button" onClick=${cancelSetupTest}>Cancel</button>
    </div>
    <div id="battleMenuBanner" class="alert-banner cyan" hidden=${!bm.active}>
      <span id="battleMenuBannerText">${bmText}</span>
      <button id="cancelBattleMenuBtn" class="mini-btn" type="button" onClick=${cancelRoutine}>Cancel</button>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Alerts} />`, el);
}
