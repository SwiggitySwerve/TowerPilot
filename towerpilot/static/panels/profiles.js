// Profiles card: compact active-profile strip, Auto-Continue / Auto Tournament switches with hover tooltips, and
// compact scannable profile cards with icon indicators + structured tooltips. Edit / New open the drawer through the
// store's profileDrawer signal.
import { render } from "preact";
import { html, fmtDuration, MiniBtn, ToggleBtn } from "../ui.js";
import { status, profiles, profilesFailed, mutate, openProfileDrawer } from "../store.js";
import { postJson } from "../api.js";

export const enabled = true;

const KIND_LABELS = { farm: "FARM", push: "PUSH", tournament: "TOURNEY" };

function kindClass(kind) {
  if (kind === "push" || kind === "tournament" || kind === "farm") return kind;
  return "farm";
}

function kindLabel(kind) {
  return KIND_LABELS[kind] || String(kind || "FARM").toUpperCase();
}

function shortPreset(preset, prefix) {
  if (!preset) return "";
  const m = String(preset).match(/(\d+)/);
  return m ? `${prefix}${m[1]}` : `${prefix}:${preset}`;
}

function reasonWords(reason) {
  if (reason === "auto_continue_off") return "auto-continue off";
  if (reason === "no_start_window") return "quiet hours";
  return String(reason || "").replace(/_/g, " ");
}

// Crisp 16x16 stroke icons shared by profile badges, meta chips and toggle hints.
function Icon({ name, size = 12 }) {
  const common = {
    class: "profile-svg",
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
  if (name === "loop") {
    return html`<svg ...${common}><path d="M12.5 5.5A5 5 0 0 0 3.7 4.5" /><path d="M3.5 2.5v2.5H6" /><path d="M3.5 10.5a5 5 0 0 0 8.8 1" /><path d="M12.5 13.5V11H10" /></svg>`;
  }
  if (name === "flag") {
    return html`<svg ...${common}><path d="M3.5 13.5v-11" /><path d="M3.5 3h7.8l-1.5 2.8 1.5 2.7H3.5" /></svg>`;
  }
  if (name === "layers") {
    return html`<svg ...${common}><path d="M8 2.2 13.5 5.3 8 8.4 2.5 5.3 8 2.2Z" /><path d="M2.5 8.4 8 11.5l5.5-3.1" /><path d="M2.5 11.2 8 14.3l5.5-3.1" /></svg>`;
  }
  if (name === "moon") {
    return html`<svg ...${common}><path d="M12.8 10.1A5.2 5.2 0 0 1 5.9 3.2a5.5 5.5 0 1 0 6.9 6.9Z" /></svg>`;
  }
  if (name === "clock") {
    return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M8 4.8V8l2.2 1.4" /></svg>`;
  }
  return html`<svg ...${common}><circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" /></svg>`;
}

// Structured profile details for compact card display and full hover tooltips.
function buildProfileInfo(profile, byId) {
  const tier = profile.tier || {};
  let tierFull = "Current tier";
  let tierShort = "Current tier";
  if (profile.kind === "tournament" || tier.mode === "ignore") {
    tierFull = "Tournament bracket";
    tierShort = "Tournament bracket";
  } else if (tier.mode === "fixed" && tier.value) {
    tierFull = `Tier ${tier.value} (fixed)`;
    tierShort = `Tier ${tier.value}`;
  } else if (tier.mode === "highest_unlocked") {
    tierFull = "Highest unlocked";
    tierShort = "Highest tier";
  }

  const presets = profile.presets || {};
  const hasPresets = Boolean(presets.cards || presets.modules);
  const presetBits = [shortPreset(presets.cards, "C"), shortPreset(presets.modules, "M")].filter(Boolean);
  const presetTip = [
    presets.cards ? `Cards: ${presets.cards}` : "Cards: unchanged",
    presets.modules ? `Modules: ${presets.modules}` : "Modules: unchanged",
  ].join("\n");

  const runsLine = [
    tierFull,
    presets.cards ? `Cards ${presets.cards}` : "Cards unchanged",
    presets.modules ? `Modules ${presets.modules}` : "Modules unchanged",
  ].join(" · ");

  const rt = profile.runtime || {};
  const runsDone = Number(rt.runs_completed || 0);
  const maxRuns = Number(profile.max_runs || 0);
  const ends = [];
  if (profile.kind === "tournament") ends.push("once per tournament");
  if (profile.kind === "push") {
    const base = rt.baseline_highest_wave;
    ends.push(base !== null && base !== undefined ? `on new PB (baseline W${base})` : "on new PB");
  }
  if (maxRuns > 0) ends.push(`after ${maxRuns} run${maxRuns === 1 ? "" : "s"} (${runsDone}/${maxRuns})`);
  const loops = ends.length === 0;
  const thenProf = profile.then ? byId[profile.then] : null;
  const thenName = profile.then ? (thenProf ? thenProf.name : profile.then) : "";

  let stopsBase = loops ? "never (loops)" : ends.join(" or ");
  if (thenName) stopsBase += ` → then ${thenName}`;

  const qw = profile.quiet_window || {};
  const quietRange = qw.enabled && qw.from && qw.until ? `${qw.from}–${qw.until}` : "";
  const win = profile.window || {};
  const windowRange = win.enabled && win.from && win.until ? `${win.from}–${win.until}` : "";

  let stopsLine = stopsBase;
  if (quietRange) stopsLine += ` · quiet ${quietRange}`;
  if (windowRange) stopsLine += ` · window ${windowRange}`;

  const lr = rt.last_result;
  let lastLine = "No runs yet";
  let lastCompact = null;
  if (lr) {
    const head = [
      lr.tier !== null && lr.tier !== undefined ? `T${lr.tier}` : "",
      lr.wave !== null && lr.wave !== undefined ? `W${lr.wave}` : "",
    ].filter(Boolean).join(" ");
    const duration = fmtDuration(lr.duration_sec);
    const coins = lr.total_coins_raw || "";
    const bits = [head, duration, coins, lr.killed_by ? `killed by ${lr.killed_by}` : ""];
    lastLine = bits.filter(Boolean).join(" · ") || "Result unreadable";
    lastCompact = { head, coins, duration, unreadable: !head && !coins && !duration };
  }

  const fullTip = `Runs: ${runsLine}\nStops: ${stopsLine}\nLast: ${lastLine}`;
  return {
    tierShort,
    thenName,
    hasPresets,
    presetShort: presetBits.join(" "),
    presetTip,
    loops,
    runsDone,
    maxRuns,
    stopsTip: `Stops: ${stopsBase}`,
    quietRange,
    windowRange,
    lastLine,
    lastCompact,
    fullTip,
  };
}

function buildNextChipText(info, flow) {
  let text;
  if (info.next_hold) {
    text = `After this run: hold (${reasonWords(info.next_hold)})`;
  } else if (info.next_source === "loop") {
    text = "Up next: same (looping)";
  } else if (info.next_id && info.next_id === info.active_id) {
    text = "Up next: same (one more run)";
  } else {
    text = `Up next: ${info.next_name || info.next_id || "—"}`;
    if (info.next_source === "scheduled") text += " (scheduled)";
  }
  if (info.next_wait && info.queued_id && info.queued_id !== info.next_id) {
    text += ` · ${info.queued_name || info.queued_id} waiting (${reasonWords(info.next_wait)})`;
  }
  const f = flow || {};
  if (!f.auto_battle && !f.auto_retry) text += " · Run Flow off";
  return text;
}

// Legacy order: the store from the reply first, then the status; mutate applies data.status after fn returns.
function activateProfile(profileId, mode, displayName) {
  if (!profileId) return undefined;
  const label = displayName || profileId;
  return mutate(async () => {
    const data = await postJson(`/api/profiles/${encodeURIComponent(profileId)}/activate`, { mode });
    if (data.store) profiles.value = data.store;
    return data;
  }, {
    apply: "status",
    // Selection only ever applies at the next run; the active profile changes when that run starts.
    success: (data) => (mode === "cancel"
      ? "Queued profile cancelled"
      : data.store && data.store.queued_id === profileId ? `Queued next: ${label}` : `Already looping: ${label}`),
    failure: "Profile switch failed",
  });
}

function updateProfileSlot(autoContinue) {
  return mutate(async () => {
    const data = await postJson("/api/profile-slot", { auto_continue: autoContinue });
    if (data.store) profiles.value = data.store;
    return data;
  }, {
    apply: "status",
    success: autoContinue ? "Auto-Continue ON: looping the active profile" : "Auto-Continue OFF: holds after this run",
    failure: "Auto-Continue update failed",
  });
}

// Auto Tournament: every tournament profile on or off (the store adds the starter one if there is none)
function updateAutoTournament(on) {
  return mutate(async () => {
    const data = await postJson("/api/profile-slot", { auto_tournament: on });
    if (data.store) profiles.value = data.store;
    return data;
  }, {
    apply: "status",
    success: on ? "Auto Tournament ON: enters each tournament once" : "Auto Tournament OFF",
    failure: "Auto Tournament update failed",
  });
}

// The server's state (profiles.auto_tournament_on: an enabled tournament profile that can still run), like Auto-Continue
function onAutoTournament() {
  const current = status.peek();
  updateAutoTournament(!(current && current.profile && current.profile.auto_tournament === true));
}

function onCancelQueued(e) {
  const current = status.peek();
  const qid = e.currentTarget.dataset.profileId || (current && current.profile && current.profile.queued_id);
  if (qid) activateProfile(qid, "cancel", "");
}

function onAutoContinue() {
  const current = status.peek();
  const cur = !(current && current.profile && current.profile.auto_continue === false);
  updateProfileSlot(!cur);
}

function Badge({ text, tone, icon, tip }) {
  const cls = "profile-badge" + (tone ? ` ${tone}` : "") + (tip ? " has-tip" : "");
  return html`
    <span class=${cls} data-tip=${tip || undefined} aria-label=${tip || text} tabindex=${tip ? "0" : undefined}>
      ${icon && html`<${Icon} name=${icon} size=${10} />`}
      <span>${text}</span>
    </span>
  `;
}

function IconChip({ icon, label, tone, tip }) {
  const cls = "profile-icon-chip has-tip tip-right" + (tone ? ` ${tone}` : "");
  return html`
    <span class=${cls} data-tip=${tip} aria-label=${tip} tabindex="0">
      <${Icon} name=${icon} size=${11} />
      ${label ? html`<span class="profile-icon-label">${label}</span>` : null}
    </span>
  `;
}

function Strip() {
  const data = status.value;
  const loaded = data !== null && data !== undefined;
  const info = (loaded && data.profile) || {};
  const flow = loaded ? data.run_flow : undefined;

  const activeName = info.active_name || "";
  const activeKind = info.active_kind || "";

  const navBits = [];
  if (info.nav_state && info.nav_state !== "idle") navBits.push(String(info.nav_state));
  const vc = shortPreset(info.verified_cards, "C");
  const vm = shortPreset(info.verified_modules, "M");
  if (vc) navBits.push(vc);
  if (vm) navBits.push(vm);
  const navText = navBits.join(" · ");

  const autoContinue = info.auto_continue !== false;
  const autoTournament = info.auto_tournament === true;
  const autoContinueTip = autoContinue
    ? "Loop the selected profile after each run"
    : "Stop after each run unless one is queued";
  const autoTournamentTip = autoTournament
    ? "Enter each tournament once, at the first run end after it opens"
    : "Tournaments are skipped";
  const showChip = Boolean(info.active_id || info.next_id);
  const chipText = showChip ? buildNextChipText(info, flow) : "Up next: —";

  return html`
    <div id="activeProfileStrip" class="profile-screen-strip" aria-label="Active Profile">
      <div class="profile-strip-main">
        <span id="activeKindPill" class=${`kind-pill ${activeName ? kindClass(activeKind) : "farm"}`} hidden=${!activeName}>${activeName ? kindLabel(activeKind) : "FARM"}</span>
        <span id="activeProfileName" class="active-profile-name" title=${loaded ? activeName : undefined}>${activeName || "—"}</span>
        <span id="navStateText" class="nav-state-text" title=${navText || undefined} hidden=${!navText}>${navText}</span>
      </div>
      <div id="queuedChipRow" class="queued-chip-row" hidden=${!showChip}>
        <span class="queued-chip">
          <span id="queuedProfileText" title=${showChip ? chipText : undefined}>${chipText}</span>
          <button id="cancelQueuedBtn" class="queued-cancel-btn" type="button" title="Cancel queued profile" aria-label="Cancel queued profile" data-profile-id=${info.queued_id ? String(info.queued_id) : undefined} hidden=${!info.queued_id} onClick=${onCancelQueued}>×</button>
        </span>
      </div>
      <div class="profile-toggles">
        <div class="rule-row profile-toggle-row">
          <div class="profile-toggle-label">
            <span class="rule-name">Auto-Continue</span>
            <span id="autoContinueHint" class="profile-tip-trigger has-tip tip-left" data-tip=${autoContinueTip} aria-label=${autoContinueTip} tabindex="0">
              <${Icon} name="info" size=${12} />
            </span>
          </div>
          <${ToggleBtn} id="autoContinueBtn" on=${autoContinue} variant="flow" onClick=${onAutoContinue} />
        </div>
        <div class="rule-row profile-toggle-row">
          <div class="profile-toggle-label">
            <span class="rule-name">Auto Tournament</span>
            <span id="autoTournamentHint" class="profile-tip-trigger has-tip tip-left" data-tip=${autoTournamentTip} aria-label=${autoTournamentTip} tabindex="0">
              <${Icon} name="info" size=${12} />
            </span>
          </div>
          <${ToggleBtn} id="autoTournamentBtn" on=${autoTournament} variant="flow" onClick=${onAutoTournament} />
        </div>
      </div>
    </div>
  `;
}

function Row({ prof, byId, sp, activeId, queuedId, autoContinue }) {
  const isActive = prof.id === activeId;
  const isQueued = Boolean(queuedId && prof.id === queuedId);
  const isLooping = isActive && autoContinue && sp.next_source === "loop" && sp.next_id === prof.id;
  const doneMap = sp.done || {};
  const doneWhy = Object.prototype.hasOwnProperty.call(doneMap, prof.id) ? doneMap[prof.id] : null;
  const cls = "profile-row"
    + (isActive ? " is-active" : "")
    + (isQueued && !isActive ? " is-queued" : "")
    + (!prof.enabled ? " is-disabled" : "");
  const name = prof.name || prof.id;
  const waiting = sp.next_wait && sp.next_id !== prof.id;

  // One action: Cancel the Up next card, Run again on the active card when not looping, else Run next.
  let act = null;
  if (isQueued) {
    act = html`<${MiniBtn} tone="amber" title="Cancel Up next" onClick=${() => activateProfile(prof.id, "cancel", prof.name)}>Cancel<//>`;
  } else if (isActive && !autoContinue) {
    act = html`<${MiniBtn} tone="cyan" title="Run this profile once more after the current run" onClick=${() => activateProfile(prof.id, "next", prof.name)}>Run again<//>`;
  } else if (!isActive) {
    act = html`<${MiniBtn} tone="cyan" title="Run this profile from the next run boundary" onClick=${() => activateProfile(prof.id, "next", prof.name)}>Run next<//>`;
  }

  const info = buildProfileInfo(prof, byId);
  const lc = info.lastCompact;

  return html`
    <div class=${cls}>
      <div class="profile-row-top">
        <div class="profile-row-title">
          <span class=${`kind-pill ${kindClass(prof.kind)}`}>${kindLabel(prof.kind)}</span>
          <span class="profile-row-name" title=${name}>${name}</span>
          ${isActive && html`<${Badge} text="ACTIVE" tone="green" icon=${isLooping ? "loop" : null} tip=${isLooping ? "Active · loops after each run" : "Currently active profile"} />`}
          ${isActive && !autoContinue && html`<${Badge} text="LAST RUN" tone="amber" tip="Holds after this run (Auto-Continue off)" />`}
          ${isQueued && html`<${Badge} text="UP NEXT" tone="amber" icon=${waiting ? "clock" : null} tip=${waiting ? `Up next · waiting (${reasonWords(sp.next_wait)})` : "Queued to run next"} />`}
          ${sp.next_source === "scheduled" && sp.next_id === prof.id && html`<${Badge} text="SCHEDULED" tone="cyan" tip="Scheduled to run next" />`}
          ${doneWhy && html`<${Badge} text="DONE" tip=${`Done: ${reasonWords(doneWhy)}`} />`}
        </div>
        <div class="profile-row-actions">
          ${act}
          <${MiniBtn} title=${`Edit ${name}`} onClick=${() => openProfileDrawer(prof.id)}>Edit<//>
        </div>
      </div>
      <div class="profile-row-meta">
        <div class="profile-meta-main">
          ${lc
            ? html`
              <span class="profile-last-run has-tip tip-left" data-tip=${`Last: ${info.lastLine}`} aria-label=${`Last: ${info.lastLine}`} tabindex="0">
                ${lc.unreadable
                  ? html`<span class="profile-stat-dim">Result unreadable</span>`
                  : html`
                    ${lc.head && html`<span class="profile-stat-strong">${lc.head}</span>`}
                    ${lc.head && (lc.coins || lc.duration) && html`<span class="profile-stat-sep">·</span>`}
                    ${lc.coins && html`<span class="profile-stat-coins">${lc.coins}</span>`}
                    ${lc.coins && lc.duration && html`<span class="profile-stat-sep">·</span>`}
                    ${lc.duration && html`<span class="profile-stat-dim">${lc.duration}</span>`}
                  `}
              </span>`
            : html`
              <span class="profile-target-line">
                <span class="profile-target-tier">${info.tierShort}</span>
                ${info.thenName && html`<span class="profile-target-then">${`→ ${info.thenName}`}</span>`}
              </span>`}
        </div>
        <div class="profile-meta-icons">
          ${info.hasPresets && html`<${IconChip} icon="layers" label=${info.presetShort} tone="cyan" tip=${info.presetTip} />`}
          ${info.maxRuns > 0
            ? html`<${IconChip} icon="flag" label=${`${info.runsDone}/${info.maxRuns}`} tip=${info.stopsTip} />`
            : info.loops
              ? html`<${IconChip} icon="loop" tone=${isLooping ? "green" : ""} tip=${info.stopsTip} />`
              : html`<${IconChip} icon="flag" tip=${info.stopsTip} />`}
          ${info.quietRange && html`<${IconChip} icon="moon" tone="amber" tip=${`Quiet window: ${info.quietRange}`} />`}
          ${info.windowRange && html`<${IconChip} icon="clock" tone="cyan" tip=${`Run window: ${info.windowRange}`} />`}
          <${IconChip} icon="info" tip=${info.fullTip} />
        </div>
      </div>
    </div>
  `;
}

function List() {
  const store = profiles.value;
  const failed = profilesFailed.value;
  const data = status.value;
  if (!store && !failed) return html`<div class="ledger-empty">Loading profiles…</div>`;
  if (!store || !Array.isArray(store.profiles) || store.profiles.length === 0) {
    return html`<div class="ledger-empty">${store ? "No profiles configured." : "Profiles unavailable."}</div>`;
  }
  const sp = (data && data.profile) || {};
  const activeId = sp.active_id || store.active_id || null;
  const queuedId = sp.queued_id !== undefined ? sp.queued_id : (store.queued_id || null);
  const autoContinue = sp.auto_continue !== undefined ? sp.auto_continue !== false : store.auto_continue !== false;
  const byId = {};
  for (const p of store.profiles) byId[p.id] = p;
  return store.profiles.map((prof) => html`<${Row} key=${prof.id} prof=${prof} byId=${byId} sp=${sp} activeId=${activeId} queuedId=${queuedId} autoContinue=${autoContinue} />`);
}

function Profiles() {
  return html`
    <div class="card-header">
      <span class="title">Profiles</span>
      <${MiniBtn} tone="cyan" id="newProfileBtn" title="Create a new profile" onClick=${() => openProfileDrawer(null)}>+ New<//>
    </div>
    <${Strip} />
    <div class="sidebar-section">
      <div id="profilesList" class="profiles-list profiles-grid"><${List} /></div>
    </div>
  `;
}

export function mount(el) {
  render(html`<${Profiles} />`, el);
}
