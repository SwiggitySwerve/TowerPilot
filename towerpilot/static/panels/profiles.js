// Profiles card: the active-profile strip, the Up next chip, the Auto-Continue and Auto Tournament toggles and the
// profile list.
// Ported from the legacy app.js (renderActiveProfileStrip, buildNextChipText, buildProfileLines, renderProfiles,
// activateProfile, updateProfileSlot); same element tree, ids, classes and text. Edit / New open the drawer through the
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

// Runs / Stops / Last lines of a profile card, in words.
function buildProfileLines(profile, byId) {
  const tier = profile.tier || {};
  let tierText = "Current tier";
  if (profile.kind === "tournament" || tier.mode === "ignore") {
    tierText = "Tournament bracket";
  } else if (tier.mode === "fixed" && tier.value) {
    tierText = `Tier ${tier.value} (fixed)`;
  } else if (tier.mode === "highest_unlocked") {
    tierText = "Highest unlocked";
  }
  const presets = profile.presets || {};
  const runs = [
    tierText,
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
  let stops = ends.length ? ends.join(" or ") : "never (loops)";
  if (profile.then) {
    const thenProf = byId[profile.then];
    stops += ` → then ${thenProf ? thenProf.name : profile.then}`;
  }
  const qw = profile.quiet_window || {};
  if (qw.enabled && qw.from && qw.until) stops += ` · quiet ${qw.from}–${qw.until}`;
  const win = profile.window || {};
  if (win.enabled && win.from && win.until) stops += ` · window ${win.from}–${win.until}`;

  const lr = rt.last_result;
  let last = "No runs yet";
  if (lr) {
    const head = [lr.tier !== null && lr.tier !== undefined ? `T${lr.tier}` : "", lr.wave !== null && lr.wave !== undefined ? `W${lr.wave}` : ""]
      .filter(Boolean).join(" ");
    const bits = [head, fmtDuration(lr.duration_sec), lr.total_coins_raw || "", lr.killed_by ? `killed by ${lr.killed_by}` : ""];
    last = bits.filter(Boolean).join(" · ") || "Result unreadable";
  }
  return { runs, stops, last };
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

// profiles.done_reason: the run cap reached, or the goal completed
function profileDone(p) {
  const runtime = p.runtime || {};
  return (p.max_runs > 0 && (runtime.runs_completed || 0) >= p.max_runs) || runtime.goal_done === true;
}

// ON exactly when the scheduler would enter a tournament: an enabled tournament profile that can still run
function autoTournamentOn(store) {
  return Boolean(store && Array.isArray(store.profiles)
    && store.profiles.some((p) => p.kind === "tournament" && p.enabled && !profileDone(p)));
}

function onAutoTournament() {
  updateAutoTournament(!autoTournamentOn(profiles.peek()));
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

function Badge({ text, tone, title }) {
  return html`<span class=${"pill" + (tone ? ` ${tone}` : "")} title=${title || text}>${text}</span>`;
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
  const autoTournament = autoTournamentOn(profiles.value);
  const showChip = Boolean(info.active_id || info.next_id);
  const chipText = showChip ? buildNextChipText(info, flow) : "Up next: —";

  return html`
    <div id="activeProfileStrip" class="profile-screen-strip" aria-label="Active Profile">
      <div class="profile-strip-main">
        <span id="activeKindPill" class=${`kind-pill ${activeName ? kindClass(activeKind) : "farm"}`} hidden=${!activeName}>${activeName ? kindLabel(activeKind) : "FARM"}</span>
        <span id="activeProfileName" class="active-profile-name" title=${loaded ? activeName : undefined}>${activeName || "—"}</span>
        <span id="navStateText" class="nav-state-text" title=${navText || undefined} hidden=${!navText}>${navText}</span>
      </div>
      <div class="rule-row">
        <div class="rule-info">
          <div class="rule-name">Auto-Continue</div>
          <div id="autoContinueHint" class="gem-status">${autoContinue ? "Loop the selected profile after each run" : "Stop after each run unless one is queued"}</div>
        </div>
        <${ToggleBtn} id="autoContinueBtn" on=${autoContinue} variant="flow" onClick=${onAutoContinue} />
      </div>
      <div class="rule-row">
        <div class="rule-info">
          <div class="rule-name">Auto Tournament</div>
          <div id="autoTournamentHint" class="gem-status">${autoTournament ? "Enter each tournament once, at the first run end after it opens" : "Tournaments are skipped"}</div>
        </div>
        <${ToggleBtn} id="autoTournamentBtn" on=${autoTournament} variant="flow" onClick=${onAutoTournament} />
      </div>
      <div id="queuedChipRow" class="queued-chip-row" hidden=${!showChip}>
        <span class="queued-chip">
          <span id="queuedProfileText" title=${showChip ? chipText : undefined}>${chipText}</span>
          <button id="cancelQueuedBtn" class="queued-cancel-btn" type="button" title="Cancel queued profile" aria-label="Cancel queued profile" data-profile-id=${info.queued_id ? String(info.queued_id) : undefined} hidden=${!info.queued_id} onClick=${onCancelQueued}>×</button>
        </span>
      </div>
    </div>
  `;
}

function Row({ prof, byId, sp, activeId, queuedId, autoContinue }) {
  const isActive = prof.id === activeId;
  const isQueued = Boolean(queuedId && prof.id === queuedId);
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

  const lines = buildProfileLines(prof, byId);
  const summaries = [["Runs  ", lines.runs], ["Stops ", lines.stops], ["Last  ", lines.last]];

  return html`
    <div class=${cls}>
      <div class="profile-row-top">
        <div class="profile-row-title">
          <span class=${`kind-pill ${kindClass(prof.kind)}`}>${kindLabel(prof.kind)}</span>
          <span class="profile-row-name" title=${name}>${name}</span>
          ${isActive && html`<${Badge} text="ACTIVE" tone="green" />`}
          ${isActive && !autoContinue && html`<${Badge} text="LAST RUN" tone="amber" />`}
          ${isActive && autoContinue && sp.next_source === "loop" && sp.next_id === prof.id && html`<${Badge} text="LOOPING" tone="green" />`}
          ${isQueued && html`<${Badge} text=${waiting ? `UP NEXT · waiting (${reasonWords(sp.next_wait)})` : "UP NEXT"} tone="amber" />`}
          ${sp.next_source === "scheduled" && sp.next_id === prof.id && html`<${Badge} text="SCHEDULED" tone="cyan" />`}
          ${doneWhy && html`<${Badge} text="DONE" title=${`Done: ${reasonWords(doneWhy)}`} />`}
        </div>
        <div class="profile-row-actions">
          ${act}
          <${MiniBtn} title=${`Edit ${name}`} onClick=${() => openProfileDrawer(prof.id)}>Edit<//>
        </div>
      </div>
      ${summaries.map(([label, text]) => html`<div class="profile-row-summary" title=${text}>${`${label}${text}`}</div>`)}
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
