// Header panel: title, version, run-state pill, backend / battle pills, screen badge, connection pill, Wiki button.
// Emits the same elements, ids and classes as the legacy header markup in index.html.
import { render } from "preact";
import { useRef } from "preact/hooks";
import { status, online, openWiki } from "../store.js";
import { presentRunState } from "../run_state.js";
import { html, Pill } from "../ui.js";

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
    state = presentRunState(data).pill;
    backend = backendPillFor(data.stream || {});
    battlePill = battlePillFor(data.battle || {});
    const info = data.profile || {};
    badgeText = info.screen ? String(info.screen).toLowerCase() : "unknown";
    badgeClass = "screen-badge" + (badgeText ? ` ${badgeText.replace(/[^a-z0-9_-]/g, "")}` : "");
  }

  return html`
    <div class="brand">
      <img class="brand-icon" src="/icon.png" alt="" width="22" height="22" />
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
