// Header panel: title, version, run-state pill, backend / battle pills, screen badge, connection pill, Wiki button.
// Emits the same elements, ids and classes as the legacy header markup in index.html.
import { render } from "preact";
import { useRef } from "preact/hooks";
import { status, online, openWiki } from "../store.js";
import { html, Pill } from "../ui.js";

export const enabled = true;

// The sidebar state pill: one decision shared with the alerts panel's hold banner.
// Precedence: a nav hold, then Frozen (an alarm outranks the outlook), then the outlook's "no battle starts", then
// Active / Finishing, else Paused / Passive.
function statePillFor(data) {
  const battle = data.battle || {};
  const flow = data.run_flow || {};
  const rules = data.run_rules || {};
  const outlook = data.run_outlook || {};
  const running = Boolean(data.running);
  const anyFlow = [flow.auto_home, flow.auto_retry, flow.auto_battle, flow.auto_resume].some(Boolean);
  if (Boolean(flow.holding)) return { text: "Holding", tone: "amber", title: "" };
  if (battle.frozen) return { text: "Frozen", tone: "red", title: "" };
  if (running && anyFlow && outlook.will_start === false) {
    // The server says no battle starts after this run: never show Active.
    if (battle.live) return { text: "Finishing", tone: "amber", title: String(outlook.text || "") };
    return { text: "Holding", tone: "amber", title: "" };
  }
  if (running && anyFlow) {
    return rules.finish_and_stop ? { text: "Finishing", tone: "amber", title: "" } : { text: "Active", tone: "green", title: "" };
  }
  return { text: anyFlow ? "Paused" : "Passive", tone: "", title: "" };
}

function backendPillFor(stream) {
  const backend = String(stream.backend || "none").toLowerCase();
  if (backend === "mumu") return { text: "MuMu", tone: "green" };
  if (backend === "adb") return { text: "ADB", tone: "cyan" };
  return { text: "Offline", tone: "red" };
}

function battlePillFor(battle) {
  if (battle.frozen) return { text: "Frozen", tone: "red" };
  if (battle.blocker) return { text: String(battle.blocker), tone: "amber" };
  if (battle.live) return { text: "Battle Live", tone: "green" };
  return { text: "Waiting", tone: "" };
}

function Header() {
  const data = status.value;
  const isOnline = online.value;
  // The legacy page keeps what it last drew: a version once shown stays, and the connection pill keeps its red tone
  // after the server comes back (it is hidden then).
  const lastVersion = useRef("");
  const wasOffline = useRef(false);
  if (data && data.version) lastVersion.current = "v" + String(data.version).replace(/^v/i, "");
  if (!isOnline) wasOffline.current = true;

  let state = { text: "Off", tone: "" };
  let backend = { text: "Offline", tone: "" };
  let battlePill = { text: "Waiting", tone: "" };
  let badgeClass = "screen-badge";
  let badgeText = "unknown";
  if (data) {
    state = statePillFor(data);
    backend = backendPillFor(data.stream || {});
    battlePill = battlePillFor(data.battle || {});
    const info = data.profile || {};
    badgeText = info.screen ? String(info.screen).toLowerCase() : "unknown";
    badgeClass = "screen-badge" + (badgeText ? ` ${badgeText.replace(/[^a-z0-9_-]/g, "")}` : "");
  }

  return html`
    <div class="brand">
      <h1>Tower Pilot</h1>
      <span id="versionTag" class="version">${lastVersion.current}</span>
      <${Pill} id="sidebarStatePill" text=${state.text} tone=${state.tone} title=${data ? state.title : undefined} />
    </div>
    <div class="app-header-right">
      <${Pill} id="backendPill" text=${backend.text} tone=${backend.tone} />
      <${Pill} id="battlePill" text=${battlePill.text} tone=${battlePill.tone} />
      <span id="screenBadge" class=${badgeClass}>${badgeText}</span>
      <${Pill} id="connPill" text="Server Offline" tone=${wasOffline.current ? "red" : ""} hidden=${isOnline} />
      <button id="openWikiBtn" class="mini-btn sidebar-wiki-btn" type="button" title="Open Wiki Drawer" onClick=${() => openWiki("")}>Wiki</button>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Header} />`, el);
}
