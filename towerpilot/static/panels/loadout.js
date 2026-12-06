// Loadout tab: compact sticky toolbar with instant .has-tip tooltips, Cards / Modules / Workshop / UWs sub-tabs,
// presets highlight bar, and aligned color-coded catalog grid.
import { render } from "preact";
import { useMemo, useState } from "preact/hooks";
import { effect, signal } from "@preact/signals";
import { html, fmtTime, sectionCatalog, accountLabels } from "../ui.js";
import * as store from "../store.js";

function Icon({ name, size = 12 }) {
  const common = {
    class: "ui-svg",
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
  if (name === "layers") {
    return html`<svg ...${common}><path d="M8 2.2 13.5 5.3 8 8.4 2.5 5.3 8 2.2Z" /><path d="M2.5 8.4 8 11.5l5.5-3.1" /><path d="M2.5 11.2 8 14.3l5.5-3.1" /></svg>`;
  }
  return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" /></svg>`;
}

// ---- catalog helpers (verbatim from app.js) --------------------------------------------------------------------

const SLOT_LABELS = {
  cannon: "Cannon",
  armor: "Armor",
  generator: "Gen",
  core: "Core",
};

function normalizeKey(str) {
  return String(str || "").trim().toLowerCase();
}

function getActiveProfilePresets(status, profiles) {
  const profStatus = (status && status.profile) || {};
  let cards = profStatus.verified_cards || null;
  let modules = profStatus.verified_modules || null;
  if ((!cards || !modules) && profiles && Array.isArray(profiles.profiles)) {
    const activeId = profStatus.active_id || profiles.active_id;
    const found = profiles.profiles.find((p) => p && p.id === activeId);
    if (found && found.presets) {
      if (!cards && found.presets.cards) cards = found.presets.cards;
      if (!modules && found.presets.modules) modules = found.presets.modules;
    }
  }
  return { cards, modules };
}

function collectPresetNames(snap) {
  const seen = new Set();
  const ordered = [];
  const add = (name) => {
    const s = String(name || "").trim();
    if (s && !seen.has(s)) {
      seen.add(s);
      ordered.push(s);
    }
  };
  if (snap) {
    if (Array.isArray(snap.presets)) snap.presets.forEach(add);
    if (snap.card_presets && typeof snap.card_presets === "object") {
      Object.keys(snap.card_presets).forEach(add);
    }
    if (snap.module_presets && typeof snap.module_presets === "object") {
      Object.keys(snap.module_presets).forEach(add);
    }
  }
  ordered.sort((a, b) => a.localeCompare(b, undefined, { numeric: true, sensitivity: "base" }));
  return ordered;
}

function buildPresetMembershipMaps(snap) {
  const cardMap = new Map();
  const modMap = new Map();
  const addTo = (map, key, preset) => {
    const k = normalizeKey(key);
    if (!k) return;
    if (!map.has(k)) map.set(k, new Set());
    map.get(k).add(preset);
  };

  if (snap && snap.card_presets && typeof snap.card_presets === "object") {
    for (const [preset, entries] of Object.entries(snap.card_presets)) {
      if (!Array.isArray(entries)) continue;
      for (const entry of entries) {
        if (typeof entry === "string") {
          addTo(cardMap, entry, preset);
        } else if (entry && typeof entry === "object") {
          if (entry.slug) addTo(cardMap, entry.slug, preset);
          if (entry.name) addTo(cardMap, entry.name, preset);
        }
      }
    }
  }

  if (snap && snap.module_presets && typeof snap.module_presets === "object") {
    for (const [preset, slots] of Object.entries(snap.module_presets)) {
      if (!slots || typeof slots !== "object") continue;
      for (const entry of Object.values(slots)) {
        if (!entry) continue;
        if (typeof entry === "string") {
          addTo(modMap, entry, preset);
        } else if (typeof entry === "object") {
          if (entry.slug) addTo(modMap, entry.slug, preset);
          if (entry.name) addTo(modMap, entry.name, preset);
        }
      }
    }
  }
  return { cardMap, modMap };
}

function resolveEquippedIn(item, category, membershipMaps) {
  const out = new Set();
  if (Array.isArray(item.equipped_in)) {
    for (const p of item.equipped_in) {
      if (p) out.add(String(p));
    }
  }
  const map = category === "card" ? membershipMaps.cardMap : (category === "module" ? membershipMaps.modMap : null);
  if (map) {
    for (const candidate of [item.slug, item.name]) {
      const k = normalizeKey(candidate);
      if (k && map.has(k)) {
        for (const p of map.get(k)) out.add(p);
      }
    }
  }
  return Array.from(out);
}

function getRarityChipClass(item, category) {
  const r = normalizeKey(item.rarity);
  if (category === "card") {
    if (r === "epic") return "card-epic";
    if (r === "rare") return "card-rare";
    return "card-common";
  }
  if (category === "module") {
    if (r.includes("ancestral")) return "mod-ancestral";
    if (r.includes("mythic")) return "mod-mythic";
    if (r.includes("legendary")) return "mod-legendary";
    if (r.includes("epic")) return "mod-epic";
    if (r.includes("rare")) return "mod-rare";
    return "mod-owned";
  }
  if (category === "uw") {
    return "uw-owned";
  }
  if (category === "uw_plus") {
    return "mod-ancestral";
  }
  if (category === "workshop") {
    const slot = normalizeKey(item.slot);
    if (slot === "defense") return "ws-defense";
    if (slot === "utility") return "ws-utility";
    return "ws-attack";
  }
  return "";
}

function getDetailRarityClass(item, category, detailText) {
  if (category === "card" && item.mastery_unlocked && item.mastery_level !== null && item.mastery_level !== undefined) {
    return "rarity-mastery";
  }
  if (item.maxed || /^max$/i.test(detailText)) return "rarity-max";
  const r = normalizeKey(item.rarity || detailText);
  if (category === "module") {
    if (r.includes("ancestral")) return "rarity-ancestral";
    if (r.includes("mythic")) return "rarity-mythic";
    if (r.includes("legendary")) return "rarity-legendary";
    if (r.includes("epic")) return "rarity-epic";
    if (r.includes("rare")) return "rarity-rare";
  }
  return "";
}

function formatCatalogDetail(item, category) {
  if (!item.owned) return "";
  if (category === "card") {
    if (item.mastery_unlocked && item.mastery_level !== null && item.mastery_level !== undefined) {
      return `7★ M${item.mastery_level}`;
    }
    if (item.maxed) return "7★ Max";
    if (item.stars !== null && item.stars !== undefined && Number(item.stars) > 0) {
      return `${item.stars}★`;
    }
    if (item.level !== null && item.level !== undefined && Number(item.level) > 0) {
      return `Lv.${item.level}`;
    }
    return item.detail ? String(item.detail) : "";
  }
  if (category === "module") {
    // Modules have no level; only the player's slot does (shown on the preset slots).
    if (item.rarity) return String(item.rarity);
    return item.detail ? String(item.detail) : "";
  }
  if (item.detail) return String(item.detail);
  if (item.level !== null && item.level !== undefined && Number(item.level) > 0) {
    return `Lv.${item.level}`;
  }
  return "";
}

function buildItemTooltip(item, category, detailText, equippedIn) {
  const lines = [item.name || item.slug || "Item"];
  const meta = [];
  if (category === "module" && item.slot) {
    meta.push(SLOT_LABELS[normalizeKey(item.slot)] || String(item.slot));
  }
  if (item.rarity) meta.push(String(item.rarity));
  if (detailText && !meta.includes(detailText)) meta.push(detailText);
  if (item.mastery_unlocked && item.mastery_level !== null && item.mastery_level !== undefined) {
    meta.push(`Mastery Lv.${item.mastery_level}/9`);
  }
  meta.push(item.owned ? "Owned" : "Not owned");
  lines.push(meta.join(" · "));
  if (equippedIn.length > 0) {
    lines.push(`Equipped: ${equippedIn.join(", ")}`);
  }
  if (Array.isArray(item.substats) && item.substats.length > 0) {
    lines.push(`Substats: ${item.substats.join(", ")}`);
  }
  lines.push("Click to open Wiki");
  return lines.join("\n");
}

const SCAN_PHASE_LABELS = {
  starting: "Starting scan",
  cards: "Scanning Cards",
  modules: "Scanning Modules",
  returning: "Returning Home",
};

function formatScanProgress(scan) {
  if (!scan) return "Scanning inventory...";
  const parts = [];
  const phase = scan.phase ? String(scan.phase).trim() : "";
  const phaseKey = phase.toLowerCase();
  const detail = scan.detail ? String(scan.detail).trim() : "";
  const progress = scan.progress ? String(scan.progress).trim() : "";
  if (phase) {
    const mapped = SCAN_PHASE_LABELS[phaseKey];
    if (mapped) {
      parts.push(mapped);
    } else {
      const label = phase.charAt(0).toUpperCase() + phase.slice(1);
      parts.push(/^scanning\b/i.test(label) ? label : `Scanning ${label}`);
    }
  }
  const detailLower = detail.toLowerCase();
  const phaseLabelLower = parts.length > 0 ? parts[0].toLowerCase() : "";
  if (detail && detailLower !== phaseKey && detailLower !== phaseLabelLower) {
    parts.push(detail);
  }
  if (progress && progress !== detail) {
    parts.push(progress);
  }
  return parts.length > 0 ? parts.join(" · ") : "Scanning inventory...";
}

const CARD_RARITY_GROUPS = [
  { key: "common", label: "Common", tone: "grp-common" },
  { key: "rare", label: "Rare", tone: "grp-rare" },
  { key: "epic", label: "Epic", tone: "grp-epic" },
];

const MODULE_SLOT_GROUPS = [
  { key: "cannon", label: "Cannon", tone: "grp-cannon" },
  { key: "armor", label: "Armor", tone: "grp-armor" },
  { key: "generator", label: "Generator", tone: "grp-generator" },
  { key: "core", label: "Core", tone: "grp-core" },
];

const WORKSHOP_SLOT_GROUPS = [
  { key: "attack", label: "Attack", tone: "grp-attack" },
  { key: "defense", label: "Defense", tone: "grp-defense" },
  { key: "utility", label: "Utility", tone: "grp-utility" },
];

const GROUP_DEFS_BY_CATEGORY = {
  card: { defs: CARD_RARITY_GROUPS, field: "rarity", fallback: "common" },
  module: { defs: MODULE_SLOT_GROUPS, field: "slot", fallback: "" },
  workshop: { defs: WORKSHOP_SLOT_GROUPS, field: "slot", fallback: "" },
};

// ---- catalog rendering -----------------------------------------------------------------------------------------

function CatalogCell({ item, category, membershipMaps, activePresets, presetFilter }) {
  const presetAware = category === "card" || category === "module";
  const activePresetForCat = category === "card" ? activePresets.cards : (category === "module" ? activePresets.modules : null);

  const owned = Boolean(item.owned);
  const equippedIn = resolveEquippedIn(item, category, membershipMaps);
  let isEquipped = false;
  let notInSelectedPreset = false;

  if (presetAware) {
    if (presetFilter) {
      isEquipped = equippedIn.includes(presetFilter);
      if (!isEquipped) notInSelectedPreset = true;
    } else if (activePresetForCat) {
      isEquipped = equippedIn.includes(activePresetForCat);
    } else {
      isEquipped = equippedIn.length > 0;
    }
  }

  const classes = ["catalog-cell", "has-tip", owned ? "owned" : "unowned"];
  if (owned) {
    const rarityCls = getRarityChipClass(item, category);
    if (rarityCls) classes.push(rarityCls);
    if (category === "card" && item.mastery_unlocked) classes.push("is-mastered");
  }
  if (isEquipped) classes.push("is-equipped");
  if (notInSelectedPreset) classes.push("not-in-preset");

  const detailText = formatCatalogDetail(item, category);
  let statusText;
  if (category === "workshop" || category === "uw" || category === "uw_plus") {
    statusText = owned ? "Unlocked" : (category === "uw_plus" && item.slot ? item.slot : "Locked");
  } else {
    statusText = owned ? (isEquipped ? "Equipped" : "Owned") : "Missing";
  }
  const detRarityCls = detailText ? getDetailRarityClass(item, category, detailText) : "";
  const tip = buildItemTooltip(item, category, detailText, equippedIn);

  return html`<button
    type="button"
    class=${classes.join(" ")}
    data-tip=${tip}
    aria-label=${tip}
    onClick=${() => store.openWiki(item.slug || item.name)}
  >
    <div class="cell-top">
      <span class="cell-name">${item.name || item.slug || ""}</span>
      ${isEquipped ? html`<span class="chip-eq-dot" aria-hidden="true">✓</span>` : null}
    </div>
    <div class="cell-sub">
      <span class="cell-status">${statusText}</span>
      ${detailText ? html`<span class=${"chip-detail" + (detRarityCls ? ` ${detRarityCls}` : "")}>${detailText}</span>` : null}
    </div>
  </button>`;
}

function EquippedModuleSlotsBar({ snap, presetFilter }) {
  const modPresets = (snap && snap.module_presets && typeof snap.module_presets === "object") ? snap.module_presets : {};
  const presetName = (presetFilter && modPresets[presetFilter])
    ? presetFilter
    : Object.keys(modPresets)[0];
  if (!presetName || !modPresets[presetName]) return null;
  const slots = modPresets[presetName];
  const entries = MODULE_SLOT_GROUPS
    .map((g) => ({ group: g, info: slots[g.key] }))
    .filter((x) => x.info && (x.info.level || x.info.rarity || x.info.name));
  if (entries.length === 0) return null;

  return html`<div class="catalog-group">
    <div class="catalog-group-head">
      <span class="catalog-group-label">${`Equipped (${presetName})`}</span>
      <span class="catalog-group-count">${`${entries.length}/4`}</span>
    </div>
    <div class="equipped-slots-grid">
      ${entries.map(({ group, info }) => {
        const rarCls = getRarityChipClass({ rarity: info.rarity || "" }, "module");
        const detCls = info.rarity ? getDetailRarityClass({ rarity: info.rarity }, "module", info.rarity) : "";
        const slotLabel = SLOT_LABELS[group.key] || group.label;
        const meta = [slotLabel, info.level ? `Lv.${info.level}` : "", info.rarity || ""].filter(Boolean).join(" · ");
        const tip = [info.name || group.label, meta, `Preset: ${presetName}`].filter(Boolean).join("\n");
        return html`<div class=${`catalog-cell has-tip owned is-equipped ${rarCls || "mod-owned"}`} data-tip=${tip} aria-label=${tip} tabindex="0">
          <div class="cell-top">
            <span class="cell-name">${info.name || group.label}</span>
            <span class=${`slot-tag slot-${group.key}`}>${slotLabel}</span>
          </div>
          <div class="cell-sub">
            <span class="cell-status">${info.level ? `Lv.${info.level}` : "Equipped"}</span>
            ${info.rarity ? html`<span class=${"chip-detail" + (detCls ? ` ${detCls}` : "")}>${info.rarity}</span>` : null}
          </div>
        </div>`;
      })}
    </div>
  </div>`;
}

// The children of one catalog container (#loadoutCards ...).
function catalogSection(items, category, membershipMaps, activePresets, snap, ownerFilter, presetFilter) {
  const list = Array.isArray(items) ? items : [];
  const filtered = list.filter((item) => {
    const owned = Boolean(item && item.owned);
    if (ownerFilter === "owned") return owned;
    if (ownerFilter === "missing") return !owned;
    return true;
  });

  const bar = category === "module" && snap
    ? html`<${EquippedModuleSlotsBar} snap=${snap} presetFilter=${presetFilter} />`
    : null;

  if (filtered.length === 0) {
    let text;
    if (list.length === 0) {
      text = "None observed yet.";
    } else if (ownerFilter === "missing") {
      text = `All ${list.length} owned!`;
    } else if (ownerFilter === "owned") {
      text = "None owned yet.";
    } else {
      text = "No items.";
    }
    return [bar, html`<span class="ledger-empty">${text}</span>`];
  }

  // Group into consistent, color-coded 3-column grid tables (2 cols on narrow containers)
  const groups = [];
  const cfg = GROUP_DEFS_BY_CATEGORY[category];
  if (cfg) {
    for (const def of cfg.defs) {
      const members = filtered.filter((it) => normalizeKey(it[cfg.field] || cfg.fallback) === def.key);
      if (members.length > 0) {
        groups.push({ label: def.label, tone: def.tone, items: members });
      }
    }
    const other = filtered.filter((it) => !cfg.defs.some((d) => d.key === normalizeKey(it[cfg.field] || cfg.fallback)));
    if (other.length > 0) groups.push({ label: "", other: true, tone: "", items: other });
  } else {
    groups.push({ label: "", tone: "grp-uw", items: filtered });
  }

  return [
    bar,
    ...groups.map((grp) => {
      const label = grp.other ? "Other" : grp.label;
      const ownedInGrp = grp.items.filter((i) => i.owned).length;
      return html`<div class=${"catalog-group" + (grp.tone ? ` ${grp.tone}` : "")}>
        ${label
          ? html`<div class="catalog-group-head">
              <span class="catalog-group-label">${label}</span>
              <span class="catalog-group-count">${`${ownedInGrp}/${grp.items.length}`}</span>
            </div>`
          : null}
        <div class="catalog-grid">
          ${grp.items.map((item) => html`<${CatalogCell}
            item=${item}
            category=${category}
            membershipMaps=${membershipMaps}
            activePresets=${activePresets}
            presetFilter=${presetFilter}
          />`)}
        </div>
      </div>`;
    }),
  ];
}

// ---- header text -----------------------------------------------------------------------------------------------

const OBSERVE_HELP_HOME = "Base unlocks only — open Home Workshop or UWs between runs and click Observe (never pulls battle perks).\nClick any tile to open Wiki.";
const OBSERVE_HELP_SCAN = "Cards & Modules read via Battle Menu in battle, or scanned from Home between runs.\nClick any tile to open Wiki.";

function observeMetaInfo(snap, sub) {
  if (sub === "workshop" || sub === "uws") {
    return { text: "Base unlocks · Home", tip: OBSERVE_HELP_HOME };
  }
  if (!snap) return { text: "Not scanned yet", tip: OBSERVE_HELP_SCAN };
  const counts = snap.counts || {};
  const totalOwned = (counts.cards_owned || 0)
    + (counts.modules_owned || 0)
    + (counts.workshop_owned || 0)
    + (counts.uws_owned || 0)
    + (counts.uw_plus_owned || 0);
  const metaParts = [];
  if (snap.scan && snap.scan.last_scan_at) {
    metaParts.push(`Scanned ${fmtTime(snap.scan.last_scan_at)}`);
  } else if (snap.updated_at) {
    const screen = snap.last_screen || "screen";
    metaParts.push(`Observed ${screen} · ${fmtTime(snap.updated_at)}`);
  }
  if (totalOwned > 0) {
    metaParts.push(`${totalOwned} owned`);
  }
  return {
    text: metaParts.length > 0 ? metaParts.join(" · ") : "Not scanned yet",
    tip: OBSERVE_HELP_SCAN,
  };
}

// ---- scan controls ---------------------------------------------------------------------------------------------

// Hiding the banner leaves its class, text and title as the last visible state set them (legacy renderScanState).
const bannerLook = signal({
  cls: "alert-banner loadout-scan-banner cyan",
  text: "Scanning inventory…",
  title: undefined,
  cancelCls: "mini-btn",
});

function trackScan() {
  const stops = [
    effect(() => {
      const s = store.scan.value;
      if (!s) return;
      const banner = scanBanner(s);
      if (!banner.hidden) bannerLook.value = banner;
    }),
  ];
  return () => stops.forEach((stop) => stop());
}

// Context-dependent primary button: label and title follow the selected sub-tab and the server's path for it.
function primaryButton({ scan, status, sub, busy, observing }) {
  const isRunning = Boolean(scan.running);
  const isQueued = Boolean(scan.queued) && !isRunning;
  const bmActive = Boolean(status && status.battle_menu && status.battle_menu.active);
  const cyan = "mini-btn cyan loadout-primary-btn";

  if (observing) {
    return { disabled: true, cls: cyan, text: "Observing…", title: undefined };
  }
  if (busy) {
    return { disabled: true, cls: cyan, text: "Starting…", title: "Starting inventory action" };
  }
  if (isRunning) {
    return { disabled: true, cls: cyan, text: "Scanning…", title: "Automated inventory scan in progress" };
  }
  if (isQueued) {
    return {
      disabled: true,
      cls: "mini-btn amber loadout-primary-btn",
      text: "Scan Queued",
      title: "Scan queued for next run boundary",
    };
  }
  if (sub === "workshop" || sub === "uws") {
    return {
      disabled: false,
      cls: cyan,
      text: "Observe",
      title: "Zero-tap read on out-of-battle Home Workshop or UWs (never pulls battle perks)",
    };
  }
  // Label follows the server's path for the selected tab: side-menu read in battle, Home scan off-battle
  const isMods = sub === "modules";
  const availability = (status && status.routines && status.routines.availability) || {};
  const avail = availability[isMods ? "modules" : "cards"] || {};
  let text;
  let title;
  if (avail.via === "scan") {
    text = isMods ? "Scan Mods" : "Scan Cards";
    title = `Scan ${isMods ? "Modules" : "Cards"} from Home (waits until the Home screen is confirmed)`;
  } else if (isMods) {
    text = "Read Mods";
    title = "Open Modules via Battle Menu and read equipped slots";
  } else {
    text = "Read Cards";
    title = "Open Cards via Battle Menu and scan cards";
  }
  if (avail.available === false && avail.message) title = String(avail.message);
  return { disabled: bmActive || avail.available === false, cls: cyan, text, title };
}

function scanBanner(scan) {
  const isRunning = Boolean(scan.running);
  const isQueued = Boolean(scan.queued) && !isRunning;
  const errMsg = !isRunning && !isQueued && scan.error ? String(scan.error) : "";
  if (isRunning) {
    const text = formatScanProgress(scan);
    return { hidden: false, cls: "alert-banner loadout-scan-banner cyan", text, title: text, cancelHidden: false, cancelCls: "mini-btn cyan" };
  }
  if (isQueued) {
    const text = (scan.detail && /queue|boundary|battle/i.test(String(scan.detail)))
      ? String(scan.detail)
      : "Scan queued for next boundary";
    return { hidden: false, cls: "alert-banner loadout-scan-banner amber", text, title: text, cancelHidden: false, cancelCls: "mini-btn amber" };
  }
  if (errMsg) {
    const text = `Scan error: ${errMsg}`;
    return { hidden: false, cls: "alert-banner loadout-scan-banner red", text, title: text, cancelHidden: true, cancelCls: "mini-btn" };
  }
  return { hidden: true, cancelHidden: true };
}

// ---- panel -----------------------------------------------------------------------------------------------------

const SUBTABS = [
  { key: "cards", label: "Cards", badge: "cardsTabBadge" },
  { key: "modules", label: "Modules", badge: "modulesTabBadge" },
  { key: "workshop", label: "Workshop", badge: "workshopTabBadge" },
  { key: "uws", label: "UWs", badge: "uwsTabBadge" },
];

const OWNER_FILTERS = [
  { key: "all", label: "All" },
  { key: "owned", label: "Unlocked" },
  { key: "missing", label: "Locked" },
];

function Loadout() {
  const sub = store.loadoutSubtab.value;
  const status = store.status.value;
  const profiles = store.profiles.value;
  const snap = store.account.value;
  const busy = store.scanRequestBusy.value;
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [presetFilter, setPresetFilter] = useState("");
  const [observing, setObserving] = useState(false);
  const [cancelling, setCancelling] = useState(false);

  const scan = store.scan.value || {};
  const primary = primaryButton({ scan, status, sub, busy, observing });
  const banner = { ...bannerLook.value, ...scanBanner(scan) };

  const activePresets = getActiveProfilePresets(status, profiles);
  const presetCards = activePresets.cards;
  const presetModules = activePresets.modules;

  const model = useMemo(() => {
    if (!snap) return null;
    const catalogs = {
      cards: sectionCatalog(snap, "cards", "card"),
      modules: sectionCatalog(snap, "modules", "module"),
      uws: sectionCatalog(snap, "uws", "uw"),
      uwPlus: sectionCatalog(snap, "uw_plus", "uw_plus"),
      workshop: sectionCatalog(snap, "workshop", "workshop"),
    };
    const membershipMaps = buildPresetMembershipMaps(snap);
    const active = { cards: presetCards, modules: presetModules };
    const section = (items, category) => catalogSection(items, category, membershipMaps, active, snap, ownerFilter, presetFilter);
    return {
      catalogs,
      membershipMaps,
      cards: section(catalogs.cards, "card"),
      modules: section(catalogs.modules, "module"),
      workshop: section(catalogs.workshop, "workshop"),
      uws: section(catalogs.uws, "uw"),
      uwPlus: section(catalogs.uwPlus, "uw_plus"),
    };
  }, [snap, ownerFilter, presetFilter, presetCards, presetModules]);

  const labels = accountLabels(snap, model ? model.catalogs : null);

  const showSlots = Boolean(snap && snap.active_card_slots && sub === "cards");

  const presetNames = snap ? collectPresetNames(snap) : [];
  const showPresets = Boolean(snap) && (sub === "cards" || sub === "modules") && presetNames.length > 0;

  const presetPill = (presetName) => {
    let cardCount = 0;
    if (snap.card_presets && Array.isArray(snap.card_presets[presetName])) {
      cardCount = snap.card_presets[presetName].length;
    } else {
      cardCount = model.catalogs.cards.filter((c) => resolveEquippedIn(c, "card", model.membershipMaps).includes(presetName)).length;
    }

    let modCount = 0;
    if (snap.module_presets && snap.module_presets[presetName] && typeof snap.module_presets[presetName] === "object") {
      modCount = Object.values(snap.module_presets[presetName]).filter(Boolean).length;
    } else {
      modCount = model.catalogs.modules.filter((m) => resolveEquippedIn(m, "module", model.membershipMaps).includes(presetName)).length;
    }

    const isActive = presetFilter === presetName;
    const countParts = [];
    if (cardCount > 0) countParts.push(`${cardCount}C`);
    if (modCount > 0) countParts.push(`${modCount}M`);
    const presetTip = isActive
      ? `Showing ${presetName} — click to show all presets`
      : `Highlight items equipped in ${presetName}`;
    return html`<button
      type="button"
      class=${"preset-summary-pill has-tip tip-down tip-left" + (isActive ? " active" : "")}
      aria-pressed=${String(isActive)}
      data-tip=${presetTip}
      aria-label=${presetTip}
      onClick=${() => {
        setPresetFilter(presetFilter === presetName ? "" : presetName);
      }}
    >${presetName}${countParts.length > 0 ? html`<span class="preset-pill-count">${countParts.join(" · ")}</span>` : null}</button>`;
  };

  const onPrimary = () => {
    if (sub === "workshop" || sub === "uws") {
      observeScreen(setObserving);
    } else {
      store.requestInventorySync(sub === "modules" ? "modules" : "cards");
    }
  };

  const meta = observeMetaInfo(snap, sub);
  const loading = (text) => html`<span class="ledger-empty">${text}</span>`;

  return html`
    <div class="sidebar-section loadout-toolbar-section">
      <div id="loadoutSubTabs" class="subtab-bar" role="tablist" aria-label="Inventory Sections">
        ${SUBTABS.map((tab) => html`<button
          type="button"
          role="tab"
          data-subtab=${tab.key}
          aria-selected=${String(sub === tab.key)}
          class=${sub === tab.key ? "active" : undefined}
          onClick=${() => store.selectLoadoutSubtab(tab.key)}
        >${tab.label} <span id=${tab.badge} class="subtab-count">${labels[tab.key]}</span></button>`)}
      </div>
      <div class="loadout-controls-row">
        <div class="loadout-controls-left">
          <div id="loadoutOwnerFilter" class="mini-seg" role="group" aria-label="Ownership filter">
            ${OWNER_FILTERS.map((f) => html`<button
              type="button"
              data-filter=${f.key}
              aria-pressed=${String(ownerFilter === f.key)}
              class=${ownerFilter === f.key ? "active" : undefined}
              onClick=${() => {
                if (f.key !== ownerFilter) setOwnerFilter(f.key);
              }}
            >${f.label}</button>`)}
          </div>
        </div>
        <div class="loadout-controls-right">
          <span class="loadout-btn-tip has-tip tip-down tip-right" data-tip=${primary.title || undefined}>
            <button
              id="loadoutPrimaryBtn"
              class=${primary.cls}
              type="button"
              disabled=${primary.disabled}
              aria-label=${primary.title ? `${primary.text}: ${primary.title}` : primary.text}
              onClick=${onPrimary}
            >${primary.text}</button>
          </span>
          <button
            id="resetAccountBtn"
            class="mini-btn has-tip tip-down tip-right"
            type="button"
            data-tip="Clear observed loadout"
            aria-label="Clear observed loadout"
            onClick=${resetAccount}
          >Clear</button>
        </div>
      </div>
      <div id="loadoutPresetsRow" class="loadout-presets-row" hidden=${!showPresets}>
        <span class="loadout-presets-label" aria-hidden="true">
          <${Icon} name="layers" size=${11} />
          <span>Presets</span>
        </span>
        <div id="loadoutPresets" class="chip-grid">${showPresets ? presetNames.map(presetPill) : null}</div>
      </div>
      <div id="scanBanner" class=${banner.cls} hidden=${banner.hidden}>
        <span id="scanBannerText" class="scan-banner-text" title=${banner.title}>${banner.text}</span>
        <button
          id="cancelScanBtn"
          class=${banner.cancelCls}
          type="button"
          hidden=${banner.cancelHidden}
          disabled=${cancelling}
          onClick=${() => cancelInventoryScan(setCancelling)}
        >Cancel</button>
      </div>
      <div class="loadout-meta-row">
        <div id="observeMeta" class="loadout-meta-text">${meta.text}</div>
        <div class="loadout-meta-right">
          <span id="cardSlotsBadge" class="slots-badge" hidden=${!showSlots}>${showSlots ? `${snap.active_card_slots} slots` : ""}</span>
          <span id="loadoutInfoTip" class="tip-trigger has-tip tip-down tip-right" data-tip=${meta.tip} aria-label=${meta.tip} tabindex="0">
            <${Icon} name="info" size=${12} />
          </span>
        </div>
      </div>
    </div>

    <div id="subtabCards" class="subtab-panel" role="tabpanel" hidden=${sub !== "cards"}>
      <div class="sidebar-section">
        <div id="loadoutCards" class="catalog-tables">${model ? model.cards : loading("Loading catalog…")}</div>
      </div>
    </div>

    <div id="subtabModules" class="subtab-panel" role="tabpanel" hidden=${sub !== "modules"}>
      <div class="sidebar-section">
        <div id="loadoutModules" class="catalog-tables">${model ? model.modules : loading("Loading catalog…")}</div>
      </div>
    </div>

    <div id="subtabWorkshop" class="subtab-panel" role="tabpanel" hidden=${sub !== "workshop"}>
      <div class="sidebar-section">
        <div id="loadoutWorkshop" class="catalog-tables">${model ? model.workshop : loading("Open Home Workshop between runs and click Observe.")}</div>
      </div>
    </div>

    <div id="subtabUws" class="subtab-panel" role="tabpanel" hidden=${sub !== "uws"}>
      <div class="sidebar-section">
        <div id="loadoutUws" class="catalog-tables">${model ? model.uws : loading("Loading catalog…")}</div>
      </div>
      <div class="sidebar-section">
        <div class="section-heading">
          <span>Ultimate Weapon Plus (UW+)</span>
          <span id="uwPlusCount" class="gem-count">${labels.uwPlus}</span>
        </div>
        <div id="loadoutUwPlus" class="catalog-tables">${model ? model.uwPlus : loading("Unlocks after all 9 base UWs.")}</div>
      </div>
    </div>
  `;
}

// ---- actions ---------------------------------------------------------------------------------------------------

async function cancelInventoryScan(setCancelling) {
  setCancelling(true);
  try {
    const data = await store.post("/api/account", { action: "cancel_scan" }, {
      apply: "none",
      success: "Scan cancelled",
      failure: "Cancel failed",
    });
    if (data) {
      if (data.scan) store.applyScanState(data.scan);
      if (data.account) store.account.value = data.account;
    }
  } finally {
    setCancelling(false);
  }
}

async function observeScreen(setObserving) {
  setObserving(true);
  try {
    const data = await store.post("/api/account", { action: "observe" }, {
      apply: "none",
      failure: "Observe failed",
      success: (res) => {
        const found = (res.observed && Array.isArray(res.observed.items)) ? res.observed.items.length : 0;
        const screen = (res.observed && res.observed.screen) ? res.observed.screen : "screen";
        if (screen === "battle") return "Live battle active — open Home Workshop / UWs between runs";
        return `Observed ${found} item${found === 1 ? "" : "s"} (${screen})`;
      },
    });
    if (data && data.account) store.account.value = data.account;
  } finally {
    setObserving(false);
  }
}

async function resetAccount() {
  const data = await store.post("/api/account", { action: "reset" }, {
    apply: "none",
    success: "Observed loadout cleared",
    failure: "Clear failed",
  });
  if (data && data.account) store.account.value = data.account;
}

export function mount(el) {
  // The root keeps its own id, class and role from index.html; the tab buttons are shell, so visibility is ours.
  effect(() => {
    el.hidden = store.sidebarTab.value !== "loadout";
  });
  trackScan();
  render(html`<${Loadout} />`, el);
}
