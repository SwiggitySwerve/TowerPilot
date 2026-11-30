// Dashboard boot module. store.js owns the poll, the fetched data and the shared UI state; every panel in
// panels/index.js renders itself into its [data-panel] root. What stays here belongs to no panel: the workspace tab
// buttons, the drawer backdrop, the global Escape key and the #toast host.
import { effect, untracked } from "@preact/signals";
import * as store from "./store.js";
import { panels } from "./panels/index.js";
import { fmtDuration, fmtCountdown, fmtTime, fmtRunWhen, fmtInt, fmtRate } from "./ui.js";

const $ = (id) => document.getElementById(id);

// --- Shell ------------------------------------------------------------------------------------------------------

let toastTimer = null;
effect(() => {
  const t = store.toast.value;
  if (!t) return;
  const el = $("toast");
  el.textContent = t.message;
  el.className = "toast show" + (t.isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.remove("show");
  }, t.isError ? 2800 : 1600);
});

// Workspace tabs (History | Loadout | Telemetry): the buttons and #runsSidebar are shell; each tab panel owns its own
// visibility.
effect(() => {
  const activeTab = store.sidebarTab.value;
  untracked(() => {
    // History grows with the page; Loadout and Telemetry keep the fixed-height panel and its own scroll
    $("runsSidebar").classList.toggle("workspace-auto", activeTab === "runs");
    for (const btn of $("sidebarTabs").querySelectorAll("button[data-tab]")) {
      const active = btn.dataset.tab === activeTab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    }
  });
});

// The backdrop is shared by the wiki and the profile drawers; the drawers follow the same signals themselves.
effect(() => {
  const wikiShown = store.wikiOpen.value;
  const drawer = store.profileDrawer.value;
  $("wikiBackdrop").hidden = !(wikiShown || drawer);
});

$("sidebarTabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-tab]");
  if (btn) store.selectSidebarTab(btn.dataset.tab);
});

$("wikiBackdrop").addEventListener("click", store.closeAllDrawers);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && (store.profileDrawer.peek() || store.wikiOpen.peek())) {
    store.closeAllDrawers();
  }
});

// --- Legacy reference helpers -----------------------------------------------------------------------------------
// tests/ui/test_primitives.py compares the ui.js primitives against these three DOM helpers and the formatters on
// the live page. No panel calls them.

function setPill(el, text, tone) {
  el.className = "pill" + (tone ? " " + tone : "");
  el.textContent = "";
  const dot = document.createElement("span");
  dot.className = "dot";
  el.appendChild(dot);
  el.appendChild(document.createTextNode(text));
}

function setToggle(btn, isOn, variant) {
  btn.textContent = isOn ? "ON" : "OFF";
  btn.className = `toggle-btn ${variant}` + (isOn ? " on" : "");
  btn.setAttribute("aria-pressed", String(isOn));
}

function makeProfileBadge(text, tone) {
  const badge = document.createElement("span");
  badge.className = "pill" + (tone ? ` ${tone}` : "");
  badge.textContent = text;
  badge.title = text;
  return badge;
}

Object.assign(window, {
  setPill, setToggle, makeProfileBadge, showToast: store.showToast,
  fmtDuration, fmtCountdown, fmtTime, fmtRunWhen, fmtInt, fmtRate,
});

// --- Boot -------------------------------------------------------------------------------------------------------

// A panel that throws while mounting is logged once and its root is emptied, so nothing in it looks live; the other
// panels still mount.
for (const { name, module } of panels) {
  const el = document.querySelector(`[data-panel="${name}"]`);
  try {
    if (!el) throw new Error(`no [data-panel="${name}"] element`);
    el.replaceChildren();
    module.mount(el);
  } catch (err) {
    console.error(`panel ${name} failed to mount`, err);
    if (el) el.replaceChildren();
  }
}

store.startPolling();
