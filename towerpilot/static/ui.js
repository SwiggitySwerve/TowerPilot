// Shared dashboard primitives. Each emits the markup and class names the legacy app.js helpers produce; text is
// always rendered as text nodes.
import { h } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import htm from "htm";
import { toast, showToast } from "./store.js";

export const html = htm.bind(h);

// ---- formatters (verbatim from app.js) -------------------------------------------------------------------------

export function fmtDuration(sec) {
  if (sec === null || sec === undefined || !Number.isFinite(Number(sec))) return "";
  const s = Math.max(0, Math.round(Number(sec)));
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const r = s % 60;
  if (h > 0) return `${h}h ${String(m).padStart(2, "0")}m`;
  if (m > 0) return `${m}m ${String(r).padStart(2, "0")}s`;
  return `${r}s`;
}

// Routine chips: compact countdowns ("45s", "12m", "23h59m").
export function fmtCountdown(sec) {
  return fmtDuration(sec).replace(/^(\d+m) \d+s$/, "$1").replace(/^(\d+h) /, "$1");
}

export function fmtTime(ts) {
  if (ts === null || ts === undefined) return "--:--:--";
  if (typeof ts === "string" && ts.includes("T")) {
    const parsed = Date.parse(ts);
    if (Number.isFinite(parsed)) {
      return new Date(parsed).toTimeString().slice(0, 8);
    }
  }
  if (!Number.isFinite(Number(ts))) return "--:--:--";
  return new Date(Number(ts) * 1000).toTimeString().slice(0, 8);
}

// Ledger rows carry the day: runs last ~10h, so a bare clock time is ambiguous
export function fmtRunWhen(ts) {
  let ms = NaN;
  if (typeof ts === "string" && ts.includes("T")) ms = Date.parse(ts);
  else if (Number.isFinite(Number(ts))) ms = Number(ts) * 1000;
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const day = d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `${day} ${d.toTimeString().slice(0, 5)}`;
}

export function fmtInt(val) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "—";
  return Math.round(Number(val)).toLocaleString();
}

// The server owns both the rates and the run window. Never infer pickups from taps or a reused iteration id.
export function fmtGemBreakdown(row) {
  const parts = row?.gem_breakdown;
  if (!parts?.ad || !parts.floating || row.total_gems == null) return undefined;
  const line = (name, part) => `${name} ${fmtInt(part.collections)} × ${part.each} = ${fmtInt(part.gems)}`;
  const lines = [
    `${fmtInt(row.total_gems)} gems from ${fmtInt(row.total_collections)} logged ${row.total_collections === 1 ? "collection" : "collections"}`,
    line("Ad", parts.ad), line("Floating", parts.floating),
  ];
  if (row.gem_window_start != null && row.gem_window_end != null) {
    const source = { logged: "Logged start", history: "Start from Battle History" }[row.gem_window_source];
    lines.push(source || "Estimated start", `${fmtRunWhen(row.gem_window_start)} – ${fmtRunWhen(row.gem_window_end)}`);
  }
  return lines.join("\n");
}

export function fmtRate(val) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "—";
  const n = Number(val);
  if (n <= 0) return "0";
  return n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(1);
}

const PROFILE_KINDS = new Set(["farm", "push", "tournament"]);

// Resolve a run, by_tier row, or telemetry profile row to a known profile kind ("farm" | "push" | "tournament" | "").
// Priority: explicit tournament flag -> profile_id match -> unambiguous name match -> "" (neutral).
export function resolveProfileKind(entry, profileStore) {
  if (!entry || typeof entry !== "object") return "";
  if (entry.tournament) return "tournament";
  const list = profileStore && Array.isArray(profileStore.profiles) ? profileStore.profiles : [];
  if (list.length === 0) return "";

  const pid = entry.profile_id;
  if (pid) {
    const byId = list.find((p) => p && p.id === pid);
    if (byId && PROFILE_KINDS.has(byId.kind)) return byId.kind;
  }

  const name = String(entry.profile_name || entry.profile || "").trim();
  if (!name) return "";
  const kinds = new Set();
  for (const p of list) {
    if (!p || !PROFILE_KINDS.has(p.kind)) continue;
    if (p.name === name || p.id === name) kinds.add(p.kind);
  }
  return kinds.size === 1 ? kinds.values().next().value : "";
}

// ---- inventory labels (shared by the routines and loadout panels) ------------------------------------------------

export function sectionCatalog(snap, key, category) {
  if (snap && snap.catalog && Array.isArray(snap.catalog[key]) && snap.catalog[key].length > 0) {
    return snap.catalog[key];
  }
  const fallback = snap && Array.isArray(snap[key]) ? snap[key] : [];
  return fallback.map((item) => ({
    ...item,
    category: item.category || category,
    owned: item.owned !== undefined ? Boolean(item.owned) : true,
  }));
}

// The tab badges and the UW+ count; the markup's own values until the first account arrives. catalogs is optional
// (the loadout panel passes its memoised ones); it is computed from snap when not passed.
export function accountLabels(snap, catalogs) {
  if (!snap) {
    return { cards: "0/32", modules: "0/28", workshop: "0/48", uws: "0/9", uwPlus: "0/9" };
  }
  const { cards, modules, uws, uwPlus, workshop } = catalogs || {
    cards: sectionCatalog(snap, "cards", "card"),
    modules: sectionCatalog(snap, "modules", "module"),
    uws: sectionCatalog(snap, "uws", "uw"),
    uwPlus: sectionCatalog(snap, "uw_plus", "uw_plus"),
    workshop: sectionCatalog(snap, "workshop", "workshop"),
  };
  const counts = snap.counts || {};
  const cardsOwned = counts.cards_owned ?? cards.filter((i) => i.owned).length;
  const cardsTotal = counts.cards_total ?? cards.length;
  const modsOwned = counts.modules_owned ?? modules.filter((i) => i.owned).length;
  const modsTotal = counts.modules_total ?? modules.length;
  const uwsOwned = counts.uws_owned ?? uws.filter((i) => i.owned).length;
  const uwsTotal = counts.uws_total ?? uws.length;
  const upOwned = counts.uw_plus_owned ?? uwPlus.filter((i) => i.owned).length;
  const upTotal = counts.uw_plus_total ?? uwPlus.length;
  const wsOwned = counts.workshop_owned ?? workshop.filter((i) => i.owned).length;
  const wsTotal = counts.workshop_total ?? workshop.length;

  // Count equipped module slots so badge doesn't read '0/25' beside 'Equipped 4/4'
  let eqModSlots = 0;
  if (snap.module_presets && typeof snap.module_presets === "object") {
    const firstKey = Object.keys(snap.module_presets)[0];
    if (firstKey && snap.module_presets[firstKey]) {
      eqModSlots = Object.values(snap.module_presets[firstKey])
        .filter((v) => v && (v.level || v.rarity || v.name)).length;
    }
  }
  return {
    cards: cardsTotal > 0 ? `${cardsOwned}/${cardsTotal}` : String(cardsOwned),
    modules: (modsOwned === 0 && eqModSlots > 0)
      ? `${eqModSlots} eq`
      : (modsTotal > 0 ? `${modsOwned}/${modsTotal}` : String(modsOwned)),
    workshop: wsTotal > 0 ? `${wsOwned}/${wsTotal}` : String(wsOwned),
    uws: uwsTotal > 0 ? `${uwsOwned}/${uwsTotal}` : String(uwsOwned),
    uwPlus: `${upOwned}/${upTotal}`,
  };
}

// ---- components ------------------------------------------------------------------------------------------------

// Shared 16x16 inline stroke SVG glyphs used across dashboard panels.
const ICON_GLYPHS = {
  info: () => html`<circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" />`,
  loop: () => html`<path d="M12.5 5.5A5 5 0 0 0 3.7 4.5" /><path d="M3.5 2.5v2.5H6" /><path d="M3.5 10.5a5 5 0 0 0 8.8 1" /><path d="M12.5 13.5V11H10" />`,
  flag: () => html`<path d="M3.5 13.5v-11" /><path d="M3.5 3h7.8l-1.5 2.8 1.5 2.7H3.5" />`,
  layers: () => html`<path d="M8 2.2 13.5 5.3 8 8.4 2.5 5.3 8 2.2Z" /><path d="M2.5 8.4 8 11.5l5.5-3.1" /><path d="M2.5 11.2 8 14.3l5.5-3.1" />`,
  moon: () => html`<path d="M12.8 10.1A5.2 5.2 0 0 1 5.9 3.2a5.5 5.5 0 1 0 6.9 6.9Z" />`,
  clock: () => html`<circle cx="8" cy="8" r="5.7" /><path d="M8 4.8V8l2.2 1.4" />`,
  book: () => html`<path d="M2.5 3.5h4.2a1.8 1.8 0 0 1 1.3.6v9.1a1.5 1.5 0 0 0-1.3-.7H2.5V3.5Z" /><path d="M13.5 3.5H9.3a1.8 1.8 0 0 0-1.3.6v9.1a1.5 1.5 0 0 1 1.3-.7h4.2V3.5Z" />`,
  freeze: () => html`<path d="M8 2v12M2.8 5l10.4 6M13.2 5 2.8 11" />`,
  warn: () => html`<path d="M8 2.4 14 13H2L8 2.4Z" /><path d="M8 6.3v3.2" /><circle cx="8" cy="11.2" r="0.55" fill="currentColor" stroke="none" />`,
  ok: () => html`<circle cx="8" cy="8" r="5.7" /><path d="M5.6 8.2 7.3 9.9 10.6 6.4" />`,
  pause: () => html`<circle cx="8" cy="8" r="5.7" /><path d="M6.6 5.8v4.4M9.4 5.8v4.4" />`,
  flask: () => html`<path d="M6.2 2.5h3.6M7 2.5v3.2L3.6 12a1.2 1.2 0 0 0 1 1.8h6.8a1.2 1.2 0 0 0 1-1.8L9 5.7V2.5" />`,
  activity: () => html`<path d="M2 8.5h2.5l1.6-4 2.4 7 1.7-3H14" />`,
};

export function Icon({ name = "info", size = 12, className = "ui-svg" }) {
  const glyph = ICON_GLYPHS[name] || ICON_GLYPHS.info;
  return html`<svg class=${className} width=${size} height=${size} viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${glyph()}</svg>`;
}

// setPill: <span class="pill [tone]"><span class="dot"></span>text</span>
export function Pill({ text, tone, ...rest }) {
  return html`<span ...${rest} class=${"pill" + (tone ? " " + tone : "")}><span class="dot"></span>${text}</span>`;
}

// setToggle: ON/OFF text, "toggle-btn <variant>[ on]", aria-pressed. variant: flow | ad | floating | amber
export function ToggleBtn({ on, variant, ...rest }) {
  return html`<button type="button" ...${rest} class=${`toggle-btn ${variant}` + (on ? " on" : "")} aria-pressed=${String(Boolean(on))}>${on ? "ON" : "OFF"}</button>`;
}

// "mini-btn [tone]" button (tone: amber | cyan | green); className adds extra classes after the tone
export function MiniBtn({ tone, className, children, ...rest }) {
  const cls = ["mini-btn", tone, className].filter(Boolean).join(" ");
  return html`<button type="button" ...${rest} class=${cls}>${children}</button>`;
}

// makeProfileBadge: <span class="pill [tone]" title=text>text</span>
export function Chip({ text, tone, ...rest }) {
  return html`<span ...${rest} class=${"pill" + (tone ? ` ${tone}` : "")} title=${text}>${text}</span>`;
}

// showToast: #toast, "toast show[ error]", hidden again after 1600 ms (2800 ms for an error). The last message and
// the error class stay after it hides, like the legacy element.
export function Toast() {
  const t = toast.value;
  const [shown, setShown] = useState(false);
  const seq = t ? t.seq : 0;
  useLayoutEffect(() => {
    if (!seq) return undefined;
    setShown(true);
    const timer = setTimeout(() => setShown(false), t.isError ? 2800 : 1600);
    return () => clearTimeout(timer);
  }, [seq]);
  const cls = "toast" + (shown ? " show" : "") + (t && t.isError ? " error" : "");
  return html`<div id="toast" class=${cls} role="status" aria-live="polite">${t ? t.message : ""}</div>`;
}

// bindCommitInput / bindTimerInput: commits on change (Enter blurs the field, which fires change). A focused field is
// not overwritten by new props. With min/max (integers) or valid(), an invalid value toasts invalidMessage, sends
// nothing and puts the current value back. parse defaults to parseInt(raw, 10); pass parse={Number} for decimals.
export function CommitInput({ value, onCommit, onInput, parse, valid, min, max, invalidMessage, ...rest }) {
  const ref = useRef(null);
  const text = value === null || value === undefined ? "" : String(value);
  const restore = () => {
    if (ref.current) ref.current.value = text;
  };
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && document.activeElement !== el && el.value !== text) el.value = text;
  });
  const isValid = (val) => {
    if (valid) return valid(val);
    if (min === undefined && max === undefined) return true;
    return Number.isInteger(val) && (min === undefined || val >= min) && (max === undefined || val <= max);
  };
  const commit = (e) => {
    const val = (parse || ((raw) => parseInt(raw, 10)))(e.currentTarget.value);
    if (!isValid(val)) {
      if (invalidMessage) showToast(invalidMessage, true);
      restore();
      return;
    }
    onCommit(val);
  };
  const keydown = (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      e.currentTarget.blur();
    }
  };
  return html`<input ...${rest} min=${min} max=${max} ref=${ref} onChange=${commit} onInput=${onInput} onKeyDown=${keydown} />`;
}
