// Routines panel: one RoutineRow per entry of status.routines.catalog, in two lists (group "rewards" / "data").
// Reads only store signals; writes only through store.post / runRoutine / requestInventorySync.
import { render } from "preact";
import { html, fmtCountdown, accountLabels, ToggleBtn, MiniBtn, CommitInput } from "../ui.js";
import { status, account, scan as scanSignal, scanRequestBusy, post, runRoutine, requestInventorySync, unstick } from "../store.js";

const GROUPS = [
  { group: "rewards", heading: "Rewards", label: "Reward Routines" },
  { group: "data", heading: "Data Sync", label: "Sync Routines" },
];

// Exists only for selector / pixel / wording parity with the legacy markup, whose element ids and button wording are
// irregular. A routine without an entry here gets ids derived from its id (see rowIds) and wording derived from its
// catalog name. Keys: meta/run/auto/count/intervalId = element ids; runTitle = the Run button's own title; runLabel /
// toggleLabel = toast wording; count = the count chip kind; inventory = a Cards/Modules read (one in flight, follows the
// scan state); defaultInterval = interval fallback when the config has none.
const PARITY = {
  history: {
    meta: "historySyncMeta", run: "runHistoryBtn", auto: "autoSyncHistoryBtn", count: "historyCount",
    countKind: "history", runTitle: "Open Battle History now", runLabel: "Battle History sync",
    toggleLabel: "Auto Sync Battle History", intervalId: "historyIntervalInput", defaultInterval: 60,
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
    toggleLabel: "Auto Claim Daily Quests", intervalId: "dailyIntervalInput", defaultInterval: 30,
  },
  guild_rewards: {
    meta: "guildRoutineMeta", run: "runGuildBtn", auto: "autoClaimGuildBtn",
    runTitle: "Check & claim Guild Rewards now", runLabel: "Guild Rewards check",
    toggleLabel: "Auto Claim Guild Rewards", intervalId: "guildIntervalInput", defaultInterval: 60,
  },
  event_missions: {
    meta: "eventRoutineMeta", run: "runEventBtn", auto: "autoClaimEventBtn",
    runTitle: "Check & claim Event Missions now", runLabel: "Event Missions check",
    toggleLabel: "Auto Claim Event Missions", intervalId: "eventIntervalInput", defaultInterval: 30,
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
    interval: p.intervalId || `routine-${entry.id}-interval`,
  };
}

const intervalMinutes = (entry, parity, cfg) => cfg[entry.interval_key] || parity.defaultInterval || 30;

// "HH:MM" of a unix time, in the browser's timezone
const clock = (at) => new Date(Number(at) * 1000).toTimeString().slice(0, 5);

function routeText(avail) {
  if (avail.reason === "battle_only" || avail.reason === "not_home") return "not from here";
  if (avail.via === "battle_menu") return "via side menu";
  if (avail.via === "home_menu") return "via Home";
  if (avail.via === "scan") return "Home scan";
  return null;
}

function lastText(result) {
  if (!result) return null;
  if (!result.ok) return `last ${clock(result.at)}: failed`;
  return typeof result.claimed === "number" ? `last ${clock(result.at)}: ${result.claimed} claimed` : `last ${clock(result.at)}: done`;
}

function metaText(entry, parity, ctx) {
  const { data, cfg, nextAuto, avail, scan, scanBusy, running, claimQueue, results } = ctx;
  if (!data) return "—";
  if (!entry.auto_key) {
    if (parity.inventory && scanBusy) return scan.running ? "scanning" : "scan queued";
    return avail.via === "scan" ? "Home scan" : avail.via === "battle_menu" ? "battle menu" : "menu or Home";
  }
  const auto = Boolean(cfg[entry.auto_key]);
  const next = nextAuto[entry.id];
  // The next run's clock time, then the countdown to it (the owner, 2026-12-07: next = last finish + interval)
  const nextText = !running
    ? "waits for Gem Harvesting"
    : typeof next === "number"
      ? `next ${clock(Date.now() / 1000 + next)} (${fmtCountdown(next)})`
      : "waits for a battle";
  return [
    claimQueue.includes(entry.id) ? "queued" : null,
    routeText(avail),
    auto ? null : "auto off",  // the interval itself shows in the row's field
    auto ? nextText : null,
    lastText(results[entry.id]),
  ].filter(Boolean).join(" · ");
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
  const result = ctx.results[entry.id];
  const notFromHere = avail.reason === "battle_only" || avail.reason === "not_home";
  const meta = metaText(entry, parity, ctx);
  const chipTitle = [meta, notFromHere ? String(avail.message || "") : result ? String(result.summary || "") : ""].filter(Boolean).join("\n");
  const auto = Boolean(entry.auto_key && cfg[entry.auto_key]);
  const onInterval = (n) => post("/api/routines", { [entry.interval_key]: n }, { success: `${name}: every ${n} min` });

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

  const hasAuto = Boolean(entry.auto_key);
  const isQueued = ctx.claimQueue.includes(entry.id);
  const isError = Boolean(result && !result.ok);
  const chipTone = isError ? " is-error" : notFromHere ? " is-warn" : isQueued ? " is-queued" : hasAuto && !auto ? " is-muted" : "";
  const chipCls = "gem-status routine-chip" + chipTone;

  const dotTone = entry.group === "data" ? "sync" : "flow";
  const dotState = !hasAuto ? " is-manual" : !auto ? " is-off" : "";
  const nameLine = html`
    <div class="gem-name-line">
      <span class=${`gem-dot ${dotTone}${dotState}`} aria-hidden="true"></span>
      <span class="gem-name">${name}</span>
      ${countText !== null && html`<span id=${ids.count} class="gem-count" title=${countTitle}>${countText}</span>`}
    </div>`;

  if (hasAuto) {
    return html`
      <div class="gem-row routine-row has-auto" title=${entry.hint || ""}>
        <div class="gem-top routine-top">
          ${nameLine}
          <div class="routine-controls">
            ${auto && entry.interval_key && html`
              <span class="routine-interval">
                <${CommitInput}
                  id=${ids.interval}
                  class="timer-input"
                  type="number"
                  min="5"
                  max="1440"
                  step="1"
                  inputmode="numeric"
                  aria-label="Interval (min)"
                  title="Interval in minutes (5–1440)"
                  value=${intervalMinutes(entry, parity, cfg)}
                  invalidMessage="Interval must be 5–1440 min"
                  onCommit=${onInterval}
                />
                <span class="routine-interval-unit" aria-hidden="true">m</span>
              </span>`}
            <${MiniBtn} tone="cyan" id=${ids.run} title=${title} data-base-title=${data ? runTitle : undefined} disabled=${disabled} onClick=${onRun}>Run<//>
            <${ToggleBtn} id=${ids.auto} variant="flow" on=${auto} onClick=${onToggle} />
          </div>
        </div>
        <div class="routine-meta-row">
          <span id=${ids.meta} class=${chipCls} title=${chipTitle}>${meta}</span>
        </div>
      </div>`;
  }

  return html`
    <div class="gem-row routine-row is-inline" title=${entry.hint || ""}>
      <div class="gem-top routine-top">
        <div class="routine-main">
          ${nameLine}
          <span id=${ids.meta} class=${chipCls} title=${chipTitle}>${meta}</span>
        </div>
        <div class="routine-controls">
          <${MiniBtn} tone="cyan" id=${ids.run} title=${title} data-base-title=${data ? runTitle : undefined} disabled=${disabled} onClick=${onRun}>Run<//>
        </div>
      </div>
    </div>`;
}

function ClaimAllBtn({ running, queued }) {
  const title = !running
    ? "Turn on Gem Harvesting to claim rewards"
    : queued
      ? "Claiming rewards one after another"
      : "Check Daily Quests, Guild Rewards and Event Missions now, one after another";
  const onClick = () =>
    post("/api/routines", { action: "claim_all" }, {
      apply: "status",
      success: (data) => (data && data.claim_all && data.claim_all.message) || "Claiming rewards",
    });
  return html`<${MiniBtn} tone="cyan" id="claimAllBtn" title=${title} disabled=${!running || queued} onClick=${onClick}>${queued ? "Claiming…" : "Claim all now"}<//>`;
}

function Routines() {
  const data = status.value;
  const snap = account.value;
  const cfg = (data && data.routines) || {};
  const bm = (data && data.battle_menu) || {};
  const availability = cfg.availability && typeof cfg.availability === "object" ? cfg.availability : {};
  const scan = scanSignal.value || {};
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
    running: Boolean(data && data.running),
    claimQueue: Array.isArray(cfg.claim_queue) ? cfg.claim_queue : [],
    results: bm.last_results && typeof bm.last_results === "object" ? bm.last_results : {},
    labels: accountLabels(snap),
  };
  const busy = base.bmActive || base.scanBusy || scanRequestBusy.value || data?.setup_test?.active || cfg.claim_all_active;
  const unstickTitle = !base.running ? "Turn on Gem Harvesting to recover the screen"
    : busy ? "Wait for the active task to finish"
    : "Release the hold, check for a stuck menu or GAME STATS, and resume Run Flow";
  return html`
    <div class="card-header">
      <span class="title">Routines</span>
      <${MiniBtn} id="routineUnstickBtn" tone="amber" title=${unstickTitle}
        disabled=${!base.running || busy} onClick=${() => unstick({ idleOnly: true })}>Unstick<//>
    </div>
    ${GROUPS.map(
      ({ group, heading, label }) => html`
        <div class=${`section-heading routine-group-heading group-${group}`}>
          ${heading}
          ${group === "rewards" && html`<${ClaimAllBtn} running=${base.running} queued=${Boolean(cfg.claim_all_active)} />`}
        </div>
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
