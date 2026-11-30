// Routines panel: one RoutineRow per entry of status.routines.catalog, in two lists (group "rewards" / "data").
// Reads only store signals; writes only through store.post / runRoutine / requestInventorySync.
import { render } from "preact";
import { html, fmtCountdown, ToggleBtn, MiniBtn } from "../ui.js";
import { status, account, scanRequestBusy, post, runRoutine, requestInventorySync } from "../store.js";

export const enabled = true;

const GROUPS = [
  { group: "rewards", heading: "Rewards", label: "Reward Routines" },
  { group: "data", heading: "Data Sync", label: "Sync Routines" },
];

// Exists only for selector / pixel / wording parity with the legacy markup, whose element ids and button wording are
// irregular. A routine without an entry here gets ids derived from its id (see rowIds) and wording derived from its
// catalog name. Keys: meta/run/auto/count = element ids; runTitle = the Run button's own title; runLabel / toggleLabel =
// toast wording; count = the count chip kind; inventory = a Cards/Modules read (one in flight, follows the scan state);
// interval = false when the chip shows no "<n>m" interval; defaultInterval = chip fallback when the config has none.
const PARITY = {
  history: {
    meta: "historySyncMeta", run: "runHistoryBtn", auto: "autoSyncHistoryBtn", count: "historyCount",
    countKind: "history", runTitle: "Open Battle History now", runLabel: "Battle History sync",
    toggleLabel: "Auto Sync History", interval: false,
  },
  cards: {
    meta: "cardsSyncMeta", run: "runCardsBtn", count: "syncCardsCount", countKind: "cards",
    runTitle: "Sync card inventory now", inventory: true,
  },
  modules: {
    meta: "modulesSyncMeta", run: "runModulesBtn", count: "syncModulesCount", countKind: "modules",
    runTitle: "Sync module inventory now", inventory: true,
  },
  daily_quests: {
    meta: "dailyRoutineMeta", run: "runDailyBtn", auto: "autoClaimDailyBtn",
    runTitle: "Check & claim Daily Quests now", runLabel: "Daily Quests check",
    toggleLabel: "Auto Claim Daily Quests", defaultInterval: 30,
  },
  guild_rewards: {
    meta: "guildRoutineMeta", run: "runGuildBtn", auto: "autoClaimGuildBtn",
    runTitle: "Check & claim Guild Rewards now", runLabel: "Guild Rewards check",
    toggleLabel: "Auto Claim Guild Rewards", defaultInterval: 60,
  },
  event_missions: {
    meta: "eventRoutineMeta", run: "runEventBtn", auto: "autoClaimEventBtn",
    runTitle: "Check & claim Event Missions now", runLabel: "Event Missions check",
    toggleLabel: "Auto Claim Event Missions", defaultInterval: 30,
  },
};

// Shown until the first status carries routines.catalog (the legacy page had these six rows as static markup).
const FALLBACK_CATALOG = [
  { id: "history", name: "Battle History", group: "data", hint: "Exact timings & Coins/hr", auto_key: "auto_sync_history", interval_key: "history_interval_min" },
  { id: "cards", name: "Card Inventory", group: "data", hint: "Unlocked cards: battle menu read or Home scan", auto_key: null, interval_key: null },
  { id: "modules", name: "Module Inventory", group: "data", hint: "Unlocked modules: battle menu read or Home scan", auto_key: null, interval_key: null },
  { id: "daily_quests", name: "Daily Quests", group: "rewards", hint: "Claim quests & weekly chests", auto_key: "auto_claim_daily", interval_key: "daily_interval_min" },
  { id: "guild_rewards", name: "Guild Rewards", group: "rewards", hint: "Claim 100/250/500/750 chests", auto_key: "auto_claim_guild", interval_key: "guild_interval_min" },
  { id: "event_missions", name: "Event Missions", group: "rewards", hint: "Claim completed event missions", auto_key: "auto_claim_event", interval_key: "event_interval_min" },
];

function rowIds(entry) {
  const p = PARITY[entry.id] || {};
  return {
    meta: p.meta || `routine-${entry.id}-meta`,
    run: p.run || `routine-${entry.id}-run`,
    auto: p.auto || `routine-${entry.id}-auto`,
    count: p.count || `routine-${entry.id}-count`,
  };
}

// Cards / Modules "owned/total" labels from the account document (verbatim from the legacy renderAccount).
function sectionCatalog(snap, key) {
  if (snap && snap.catalog && Array.isArray(snap.catalog[key]) && snap.catalog[key].length > 0) return snap.catalog[key];
  const fallback = snap && Array.isArray(snap[key]) ? snap[key] : [];
  return fallback.map((item) => ({ ...item, owned: item.owned !== undefined ? Boolean(item.owned) : true }));
}

function inventoryLabels(snap) {
  if (!snap) return { cards: "0/32", modules: "0/28" };
  const counts = snap.counts || {};
  const cards = sectionCatalog(snap, "cards");
  const mods = sectionCatalog(snap, "modules");
  const cardsOwned = counts.cards_owned ?? cards.filter((i) => i.owned).length;
  const cardsTotal = counts.cards_total ?? cards.length;
  const modsOwned = counts.modules_owned ?? mods.filter((i) => i.owned).length;
  const modsTotal = counts.modules_total ?? mods.length;
  let eqModSlots = 0;
  if (snap.module_presets && typeof snap.module_presets === "object") {
    const firstKey = Object.keys(snap.module_presets)[0];
    if (firstKey && snap.module_presets[firstKey]) {
      eqModSlots = Object.values(snap.module_presets[firstKey]).filter((v) => v && (v.level || v.rarity || v.name)).length;
    }
  }
  return {
    cards: cardsTotal > 0 ? `${cardsOwned}/${cardsTotal}` : String(cardsOwned),
    modules: modsOwned === 0 && eqModSlots > 0 ? `${eqModSlots} eq` : modsTotal > 0 ? `${modsOwned}/${modsTotal}` : String(modsOwned),
  };
}

// The inventory scan state: the status's, else the account document's, else the last one seen (legacy lastScanState).
let lastScan = null;
function scanState(data, snap) {
  if (data && data.scan && typeof data.scan === "object") lastScan = data.scan;
  else if (snap && snap.scan && typeof snap.scan === "object") lastScan = snap.scan;
  return lastScan || {};
}

function metaText(entry, parity, ctx) {
  const { data, cfg, nextAuto, avail, scan, scanBusy } = ctx;
  if (!data) return "—";
  if (!entry.auto_key) {
    if (parity.inventory && scanBusy) return scan.running ? "scanning" : "scan queued";
    return avail.via === "scan" ? "Home scan" : avail.via === "battle_menu" ? "battle menu" : "menu or Home";
  }
  const withInterval = parity.interval !== false;
  const minutes = (cfg[entry.interval_key] || parity.defaultInterval || 30) + "m";
  if (cfg[entry.auto_key]) {
    const next = nextAuto[entry.id];
    if (next !== null && next !== undefined) return `in ${fmtCountdown(next)}`;
    return withInterval ? `waiting · ${minutes}` : "waiting";
  }
  return withInterval ? `off · ${minutes}` : "off";
}

function RoutineRow({ entry, ctx }) {
  const parity = PARITY[entry.id] || {};
  const ids = rowIds(entry);
  const { data, cfg, bm, avail, bmActive, scanBusy } = ctx;
  const name = entry.name || entry.label || entry.id;
  const runTitle = parity.runTitle || `Run ${name} now`;
  const blocked = Boolean(avail && ctx.availability[entry.id] && !avail.available);
  const disabled = bmActive || blocked || (Boolean(parity.inventory) && (scanBusy || scanRequestBusy.value));
  const title = blocked ? String(avail.message || "") : runTitle;

  let countText = null;
  let countTitle = "";
  if (parity.countKind === "history") {
    countText = String(Number(bm.history_count || 0));
    countTitle = "Runs synced";
  } else if (parity.countKind === "cards" || parity.countKind === "modules") {
    countText = ctx.labels[parity.countKind];
    countTitle = "Unlocked";
  }

  const onRun = () => {
    if (parity.inventory) requestInventorySync(entry.id);
    else runRoutine(entry.id, parity.runLabel || name);
  };
  const onToggle = () => {
    const current = status.peek();
    const next = !(current && current.routines && current.routines[entry.auto_key]);
    post("/api/routines", { [entry.auto_key]: next }, { success: `${parity.toggleLabel || `Auto ${name}`} ${next ? "ON" : "OFF"}` });
  };

  return html`
    <div class="gem-row routine-row" title=${entry.hint || ""}>
      <div class="gem-top">
        <div class="routine-main">
          <div class="gem-name-line">
            <span class="gem-dot flow" aria-hidden="true"></span>
            <span class="gem-name">${name}</span>
            ${countText !== null && html`<span id=${ids.count} class="gem-count" title=${countTitle}>${countText}</span>`}
          </div>
          <span id=${ids.meta} class="gem-status routine-chip">${metaText(entry, parity, ctx)}</span>
        </div>
        <div class="routine-controls">
          <${MiniBtn} tone="cyan" id=${ids.run} title=${title} data-base-title=${data ? runTitle : undefined} disabled=${disabled} onClick=${onRun}>Run<//>
          ${entry.auto_key && html`<${ToggleBtn} id=${ids.auto} variant="flow" on=${Boolean(cfg[entry.auto_key])} onClick=${onToggle} />`}
        </div>
      </div>
    </div>`;
}

function Routines() {
  const data = status.value;
  const snap = account.value;
  const cfg = (data && data.routines) || {};
  const bm = (data && data.battle_menu) || {};
  const availability = cfg.availability && typeof cfg.availability === "object" ? cfg.availability : {};
  const scan = scanState(data, snap);
  const catalog = Array.isArray(cfg.catalog) && cfg.catalog.length > 0 ? cfg.catalog : FALLBACK_CATALOG;
  const base = {
    data,
    cfg,
    bm,
    availability,
    nextAuto: bm.next_auto_sec && typeof bm.next_auto_sec === "object" ? bm.next_auto_sec : {},
    bmActive: Boolean(bm.active),
    scan,
    scanBusy: Boolean(scan.running || scan.queued),
    labels: inventoryLabels(snap),
  };
  return html`
    <div class="card-header">
      <span class="title">Routines</span>
    </div>
    ${GROUPS.map(
      ({ group, heading, label }) => html`
        <div class="section-heading routine-group-heading">${heading}</div>
        <div class="gem-list automation-list" aria-label=${label}>
          ${catalog
            .filter((entry) => entry.group === group)
            .map((entry) => html`<${RoutineRow} key=${entry.id} entry=${entry} ctx=${{ ...base, avail: availability[entry.id] || {} }} />`)}
        </div>`
    )}`;
}

export function mount(el) {
  render(html`<${Routines} />`, el);
}
