// Dashboard boot module. store.js owns the poll, the fetched data and the shared UI state; every panel in
// panels/index.js renders itself into its [data-panel] root. What stays here belongs to no panel: the workspace tab
// buttons, the drawer backdrop, the global Escape key and the #toast host.
import { effect, untracked } from "@preact/signals";
import * as store from "./store.js";
import { panels } from "./panels/index.js";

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

// Track where #layoutGrid starts so sticky viewport-fit cards (stream + live stats) never clip below the fold
// regardless of how many alert banners appear above the grid.
const layoutGrid = $("layoutGrid");
const syncGridTop = () => {
  if (!layoutGrid) return;
  document.documentElement.style.setProperty("--grid-top", `${Math.ceil(layoutGrid.offsetTop)}px`);
};
if (layoutGrid) {
  if (typeof ResizeObserver === "function") {
    const ro = new ResizeObserver(syncGridTop);
    const header = document.querySelector(".app-header");
    const alerts = $("alertStrip");
    if (header) ro.observe(header);
    if (alerts) ro.observe(alerts);
  }
  window.addEventListener("resize", syncGridTop);
}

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

syncGridTop();
store.startPolling();
