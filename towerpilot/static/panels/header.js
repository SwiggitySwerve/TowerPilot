// Header panel: title, version, run-state pill, backend / battle pills, screen badge, connection pill, Wiki button.
// Compact single-row chrome with uniform heights, centerline alignment, and downward instant CSS tooltips.
import { render } from "preact";
import { useRef } from "preact/hooks";
import { status, online, openWiki } from "../store.js";
import { presentRunState } from "../run_state.js";
import { html, Pill } from "../ui.js";

function backendPillFor(stream) {
  const backend = String(stream.backend || "none").toLowerCase();
  if (backend === "mumu") {
    return { text: "MuMu", tone: "green", tip: "Capture: MuMu native preview (ADB verified taps)" };
  }
  if (backend === "adb") {
    return { text: "ADB", tone: "cyan", tip: "Capture: ADB socket screencap" };
  }
  return { text: "Offline", tone: "red", tip: "Capture backend offline" };
}

function battlePillFor(battle) {
  if (battle.frozen) return { text: "Frozen", tone: "red", tip: "Battle wave appears frozen — check emulator" };
  if (battle.blocker) return { text: String(battle.blocker), tone: "amber", tip: `Blocked by ${battle.blocker}` };
  if (battle.live) return { text: "Battle Live", tone: "green", tip: "Active battle HUD detected" };
  return { text: "Waiting", tone: "", tip: "Waiting for active battle" };
}

function stateTipFor(state, hasData) {
  if (!hasData) return "Waiting for server status";
  if (state.title) return state.title;
  const t = state.text;
  if (t === "Active") return "Run Flow active — auto-starting runs";
  if (t === "Finishing") return "Finishing current run — will hold after";
  if (t === "Holding") return "Automation holding — see verdict bar below";
  if (t === "Frozen") return "Battle wave appears frozen";
  if (t === "Paused") return "Gem Harvesting paused (Run Flow armed)";
  if (t === "Passive") return "Passive mode — Run Flow toggles are off";
  return "Waiting for server status";
}

function WikiIcon() {
  return html`
    <svg class="ui-svg" width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d="M2.5 3.5h4.2a1.8 1.8 0 0 1 1.3.6v9.1a1.5 1.5 0 0 0-1.3-.7H2.5V3.5Z" />
      <path d="M13.5 3.5H9.3a1.8 1.8 0 0 0-1.3.6v9.1a1.5 1.5 0 0 1 1.3-.7h4.2V3.5Z" />
    </svg>
  `;
}

function Header() {
  const data = status.value;
  const isOnline = online.value;
  // Keep what was last drawn: a version once shown stays, and the connection pill keeps its red tone
  // after the server comes back (it is hidden then).
  const lastVersion = useRef("");
  const wasOffline = useRef(false);
  if (data && data.version) lastVersion.current = "v" + String(data.version).replace(/^v/i, "");
  if (!isOnline) wasOffline.current = true;

  let state = { text: "Off", tone: "", title: "" };
  let backend = { text: "Offline", tone: "", tip: "Capture backend offline" };
  let battlePill = { text: "Waiting", tone: "", tip: "Waiting for active battle" };
  let badgeClass = "screen-badge";
  let badgeText = "unknown";
  if (data) {
    state = presentRunState(data).pill;
    backend = backendPillFor(data.stream || {});
    battlePill = battlePillFor(data.battle || {});
    const info = data.profile || {};
    badgeText = info.screen ? String(info.screen).toLowerCase() : "unknown";
    badgeClass = "screen-badge" + (badgeText ? ` ${badgeText.replace(/[^a-z0-9_-]/g, "")}` : "");
  }
  const stateTip = stateTipFor(state, Boolean(data));
  const screenTip = `Detected game screen: ${badgeText}`;

  return html`
    <div class="brand">
      <img class="brand-icon" src="/icon.png" alt="" width="22" height="22" />
      <h1>Tower Pilot</h1>
      <span id="versionTag" class="version" hidden=${!lastVersion.current}>${lastVersion.current}</span>
      <span class="header-tip-wrap has-tip tip-left" data-tip=${stateTip} tabindex="0">
        <${Pill} id="sidebarStatePill" text=${state.text} tone=${state.tone} />
      </span>
    </div>
    <div class="app-header-right">
      <div class="header-status-group">
        <span class="header-tip-wrap has-tip tip-right" data-tip=${backend.tip} tabindex="0">
          <${Pill} id="backendPill" text=${backend.text} tone=${backend.tone} />
        </span>
        <span class="header-tip-wrap has-tip tip-right" data-tip=${battlePill.tip} tabindex="0">
          <${Pill} id="battlePill" text=${battlePill.text} tone=${battlePill.tone} />
        </span>
        <span id="screenBadge" class=${badgeClass + " has-tip tip-right"} data-tip=${screenTip} tabindex="0">${badgeText}</span>
        <span class="header-tip-wrap has-tip tip-right" data-tip="Lost connection to Tower Pilot server" hidden=${isOnline} tabindex="0">
          <${Pill} id="connPill" text="Server Offline" tone=${wasOffline.current ? "red" : ""} hidden=${isOnline} />
        </span>
      </div>
      <span class="header-sep" aria-hidden="true"></span>
      <button id="openWikiBtn" class="mini-btn sidebar-wiki-btn has-tip tip-right" type="button" data-tip="Open Game Wiki" aria-label="Open Wiki Drawer" onClick=${() => openWiki("")}>
        <${WikiIcon} />
        <span>Wiki</span>
      </button>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Header} />`, el);
}
