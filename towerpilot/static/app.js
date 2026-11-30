// Legacy dashboard, now an ES module hosting Preact islands. store.js owns the poll, the fetched data and the shared
// UI state; this file still renders every panel itself unless the panel's module says `enabled = true`.
import { effect, untracked } from "@preact/signals";
import * as store from "./store.js";
import { deleteJson, postJson as apiPostJson } from "./api.js";
import { panels as panelList } from "./panels/index.js";

const panels = Object.fromEntries(panelList.map(({ name, module }) => [name, module]));

const $ = (id) => document.getElementById(id);

// Store data read at the moment of use (peek: legacy code never subscribes).
const curStatus = () => store.status.peek();
const curProfiles = () => store.profiles.peek();
const curMetrics = () => store.metrics.peek();
const curAccount = () => store.account.peek();

let lastRunsPayload = null;
const LEDGER_STEP = 6;
let ledgerShown = LEDGER_STEP; // survives background refreshes
let metricsScope = "all_time";
let lastProfileSig = "";
let editingProfileId = null;
let priorityTouched = false;
let activeWikiQuery = "";
let activeWikiCategory = "";
let lastScanState = null;
let loadoutOwnerFilter = "all";
let loadoutPresetFilter = "";

const KIND_LABELS = {
  farm: "FARM",
  push: "PUSH",
  tournament: "TOURNEY",
};

const DEFAULT_PRIORITIES = {
  farm: 10,
  push: 20,
  tournament: 30,
};

const showToast = store.showToast;

// The toast element is shell, not a panel: it renders whatever store.toast says.
let toastTimer = null;
function renderToast(t) {
  if (!t) return;
  const el = $("toast");
  el.textContent = t.message;
  el.className = "toast show" + (t.isError ? " error" : "");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.classList.remove("show");
  }, t.isError ? 2800 : 1600);
}

function fmtDuration(sec) {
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
function fmtCountdown(sec) {
  return fmtDuration(sec).replace(/^(\d+m) \d+s$/, "$1").replace(/^(\d+h) /, "$1");
}

function fmtTime(ts) {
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
function fmtRunWhen(ts) {
  let ms = NaN;
  if (typeof ts === "string" && ts.includes("T")) ms = Date.parse(ts);
  else if (Number.isFinite(Number(ts))) ms = Number(ts) * 1000;
  if (!Number.isFinite(ms)) return "";
  const d = new Date(ms);
  const day = d.toLocaleDateString(undefined, { month: "short", day: "numeric" });
  return `${day} ${d.toTimeString().slice(0, 5)}`;
}

function fmtInt(val) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "\u2014";
  return Math.round(Number(val)).toLocaleString();
}

function fmtRate(val) {
  if (val === null || val === undefined || !Number.isFinite(Number(val))) return "\u2014";
  const n = Number(val);
  if (n <= 0) return "0";
  return n >= 100 ? Math.round(n).toLocaleString() : n.toFixed(1);
}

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

function formatGemStatus(gem, mode) {
  const base = (gem && gem.status) ? String(gem.status) : "idle";
  if (mode === "timer" && gem && gem.enabled && gem.next_timer_sec !== null && gem.next_timer_sec !== undefined) {
    return `${base} \u00b7 next in ${fmtDuration(gem.next_timer_sec)}`;
  }
  return base;
}

function syncInputValue(inputEl, value) {
  if (document.activeElement === inputEl) return;
  const next = value === null || value === undefined ? "" : String(value);
  if (inputEl.value !== next) {
    inputEl.value = next;
  }
}

function syncTimerInput(inputEl, humanEl, value) {
  if (document.activeElement === inputEl) return;
  if (value !== null && value !== undefined && Number.isFinite(Number(value))) {
    const rounded = Math.round(Number(value));
    if (inputEl.value !== String(rounded)) {
      inputEl.value = String(rounded);
    }
    humanEl.textContent = fmtDuration(rounded);
  }
}

function makeInlineWikiButton(label, query, className = "inline-link") {
  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = className;
  btn.textContent = label;
  btn.title = `Open wiki for ${label}`;
  btn.addEventListener("click", () => store.openWiki(query));
  return btn;
}

function renderActivity(recent) {
  if (panels.telemetry.enabled) return;
  const list = $("activityList");
  list.textContent = "";
  if (!Array.isArray(recent) || recent.length === 0) {
    const li = document.createElement("li");
    li.className = "activity-empty";
    li.textContent = "No recent activity yet.";
    list.appendChild(li);
    return;
  }

  let rows = recent.slice();
  if (rows.length >= 2 && Number(rows[0].ts) < Number(rows[rows.length - 1].ts)) {
    rows = rows.slice(-8).reverse();
  } else {
    rows = rows.slice(0, 8);
  }

  for (const item of rows) {
    const li = document.createElement("li");
    li.className = "activity-item";

    const tsEl = document.createElement("span");
    tsEl.className = "activity-ts";
    tsEl.textContent = fmtTime(item.ts);

    const msgEl = document.createElement("span");
    msgEl.className = "activity-msg";
    msgEl.textContent = item.msg || "";

    li.appendChild(tsEl);
    li.appendChild(msgEl);
    list.appendChild(li);
  }
}

// --- Profiles UI & Slide-over Editor Drawer ----------------------------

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
  ].join(" \u00b7 ");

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
    stops += ` \u2192 then ${thenProf ? thenProf.name : profile.then}`;
  }
  const qw = profile.quiet_window || {};
  if (qw.enabled && qw.from && qw.until) stops += ` \u00b7 quiet ${qw.from}\u2013${qw.until}`;
  const win = profile.window || {};
  if (win.enabled && win.from && win.until) stops += ` \u00b7 window ${win.from}\u2013${win.until}`;

  const lr = rt.last_result;
  let last = "No runs yet";
  if (lr) {
    const head = [lr.tier !== null && lr.tier !== undefined ? `T${lr.tier}` : "", lr.wave !== null && lr.wave !== undefined ? `W${lr.wave}` : ""]
      .filter(Boolean).join(" ");
    const bits = [head, fmtDuration(lr.duration_sec), lr.total_coins_raw || "", lr.killed_by ? `killed by ${lr.killed_by}` : ""];
    last = bits.filter(Boolean).join(" \u00b7 ") || "Result unreadable";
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
    text = `Up next: ${info.next_name || info.next_id || "\u2014"}`;
    if (info.next_source === "scheduled") text += " (scheduled)";
  }
  if (info.next_wait && info.queued_id && info.queued_id !== info.next_id) {
    text += ` \u00b7 ${info.queued_name || info.queued_id} waiting (${reasonWords(info.next_wait)})`;
  }
  const f = flow || {};
  if (!f.auto_battle && !f.auto_retry) text += " \u00b7 Run Flow off";
  return text;
}

function renderActiveProfileStrip(profileInfo, flowInfo) {
  const info = profileInfo || {};
  if (!panels.header.enabled) {
    const screenEl = $("screenBadge");
    const screen = info.screen ? String(info.screen).toLowerCase() : "unknown";
    screenEl.textContent = screen;
    screenEl.className = "screen-badge" + (screen ? ` ${screen.replace(/[^a-z0-9_-]/g, "")}` : "");
  }
  if (panels.profiles.enabled) return;

  const kindEl = $("activeKindPill");
  const nameEl = $("activeProfileName");
  const activeName = info.active_name || "";
  const activeKind = info.active_kind || "";
  if (activeName) {
    kindEl.textContent = kindLabel(activeKind);
    kindEl.className = `kind-pill ${kindClass(activeKind)}`;
    kindEl.hidden = false;
    nameEl.textContent = activeName;
    nameEl.title = activeName;
  } else {
    kindEl.hidden = true;
    nameEl.textContent = "\u2014";
    nameEl.title = "";
  }

  const navEl = $("navStateText");
  const navBits = [];
  if (info.nav_state && info.nav_state !== "idle") {
    navBits.push(String(info.nav_state));
  }
  const vc = shortPreset(info.verified_cards, "C");
  const vm = shortPreset(info.verified_modules, "M");
  if (vc) navBits.push(vc);
  if (vm) navBits.push(vm);
  if (navBits.length > 0) {
    navEl.textContent = navBits.join(" \u00b7 ");
    navEl.title = navBits.join(" \u00b7 ");
    navEl.hidden = false;
  } else {
    navEl.textContent = "";
    navEl.hidden = true;
  }

  const autoContinue = info.auto_continue !== false;
  setToggle($("autoContinueBtn"), autoContinue, "flow");
  $("autoContinueHint").textContent = autoContinue
    ? "Loop the selected profile after each run"
    : "Stop after each run unless one is queued";

  const queuedRow = $("queuedChipRow");
  const cancelBtn = $("cancelQueuedBtn");
  if (info.active_id || info.next_id) {
    const chipText = buildNextChipText(info, flowInfo);
    $("queuedProfileText").textContent = chipText;
    $("queuedProfileText").title = chipText;
    queuedRow.hidden = false;
  } else {
    queuedRow.hidden = true;
  }
  if (info.queued_id) {
    cancelBtn.dataset.profileId = String(info.queued_id);
    cancelBtn.hidden = false;
  } else {
    delete cancelBtn.dataset.profileId;
    cancelBtn.hidden = true;
  }
}

function makeProfileBadge(text, tone) {
  const badge = document.createElement("span");
  badge.className = "pill" + (tone ? ` ${tone}` : "");
  badge.textContent = text;
  badge.title = text;
  return badge;
}

function renderProfiles(profileStore) {
  if (panels.profiles.enabled) return;
  const container = $("profilesList");
  container.textContent = "";
  if (!profileStore || !Array.isArray(profileStore.profiles) || profileStore.profiles.length === 0) {
    const empty = document.createElement("div");
    empty.className = "ledger-empty";
    empty.textContent = profileStore ? "No profiles configured." : "Profiles unavailable.";
    container.appendChild(empty);
    return;
  }

  const statusProfile = (curStatus() && curStatus().profile) || {};
  const activeId = statusProfile.active_id || profileStore.active_id || null;
  const queuedId = statusProfile.queued_id !== undefined ? statusProfile.queued_id : (profileStore.queued_id || null);
  const autoContinue = statusProfile.auto_continue !== undefined
    ? statusProfile.auto_continue !== false
    : profileStore.auto_continue !== false;

  const byId = {};
  for (const p of profileStore.profiles) {
    byId[p.id] = p;
  }

  for (const prof of profileStore.profiles) {
    const isActive = prof.id === activeId;
    const isQueued = Boolean(queuedId && prof.id === queuedId);
    const doneMap = statusProfile.done || {};
    const doneWhy = Object.prototype.hasOwnProperty.call(doneMap, prof.id) ? doneMap[prof.id] : null;

    const row = document.createElement("div");
    row.className = "profile-row"
      + (isActive ? " is-active" : "")
      + (isQueued && !isActive ? " is-queued" : "")
      + (!prof.enabled ? " is-disabled" : "");

    const top = document.createElement("div");
    top.className = "profile-row-top";

    const titleWrap = document.createElement("div");
    titleWrap.className = "profile-row-title";

    const pill = document.createElement("span");
    pill.className = `kind-pill ${kindClass(prof.kind)}`;
    pill.textContent = kindLabel(prof.kind);

    const nameEl = document.createElement("span");
    nameEl.className = "profile-row-name";
    nameEl.textContent = prof.name || prof.id;
    nameEl.title = prof.name || prof.id;

    titleWrap.appendChild(pill);
    titleWrap.appendChild(nameEl);

    if (isActive) {
      titleWrap.appendChild(makeProfileBadge("ACTIVE", "green"));
      if (!autoContinue) {
        titleWrap.appendChild(makeProfileBadge("LAST RUN", "amber"));
      } else if (statusProfile.next_source === "loop" && statusProfile.next_id === prof.id) {
        titleWrap.appendChild(makeProfileBadge("LOOPING", "green"));
      }
    }
    if (isQueued) {
      const waiting = statusProfile.next_wait && statusProfile.next_id !== prof.id;
      titleWrap.appendChild(makeProfileBadge(
        waiting ? `UP NEXT \u00b7 waiting (${reasonWords(statusProfile.next_wait)})` : "UP NEXT",
        "amber",
      ));
    }
    if (statusProfile.next_source === "scheduled" && statusProfile.next_id === prof.id) {
      titleWrap.appendChild(makeProfileBadge("SCHEDULED", "cyan"));
    }
    if (doneWhy) {
      const doneBadge = makeProfileBadge("DONE", "");
      doneBadge.title = `Done: ${reasonWords(doneWhy)}`;
      titleWrap.appendChild(doneBadge);
    }

    const actions = document.createElement("div");
    actions.className = "profile-row-actions";

    // One action: Cancel the Up next card, Run again on the active card when not looping, else Run next.
    let actBtn = null;
    if (isQueued) {
      actBtn = document.createElement("button");
      actBtn.className = "mini-btn amber";
      actBtn.textContent = "Cancel";
      actBtn.title = "Cancel Up next";
      actBtn.addEventListener("click", () => activateProfile(prof.id, "cancel", prof.name));
    } else if (isActive && !autoContinue) {
      actBtn = document.createElement("button");
      actBtn.className = "mini-btn cyan";
      actBtn.textContent = "Run again";
      actBtn.title = "Run this profile once more after the current run";
      actBtn.addEventListener("click", () => activateProfile(prof.id, "next", prof.name));
    } else if (!isActive) {
      actBtn = document.createElement("button");
      actBtn.className = "mini-btn cyan";
      actBtn.textContent = "Run next";
      actBtn.title = "Run this profile from the next run boundary";
      actBtn.addEventListener("click", () => activateProfile(prof.id, "next", prof.name));
    }

    const editBtn = document.createElement("button");
    editBtn.type = "button";
    editBtn.className = "mini-btn";
    editBtn.textContent = "Edit";
    editBtn.title = `Edit ${prof.name || prof.id}`;
    editBtn.addEventListener("click", () => store.openProfileDrawer(prof.id));

    if (actBtn) {
      actBtn.type = "button";
      actions.appendChild(actBtn);
    }
    actions.appendChild(editBtn);

    top.appendChild(titleWrap);
    top.appendChild(actions);

    row.appendChild(top);
    const lines = buildProfileLines(prof, byId);
    for (const [label, text] of [["Runs\u00a0\u00a0", lines.runs], ["Stops\u00a0", lines.stops], ["Last\u00a0\u00a0", lines.last]]) {
      const line = document.createElement("div");
      line.className = "profile-row-summary";
      line.textContent = `${label}${text}`;
      line.title = text;
      row.appendChild(line);
    }
    container.appendChild(row);
  }
}

// Legacy order: the store from the reply first, then the status (render), then the profile list again so it reads the
// new status. mutate applies data.status after fn returns, so the profile list is drawn once more afterwards.
async function activateProfile(profileId, mode, displayName) {
  if (!profileId) return;
  const label = displayName || profileId;
  await store.mutate(async () => {
    const data = await apiPostJson(`/api/profiles/${encodeURIComponent(profileId)}/activate`, { mode });
    if (data.store) store.profiles.value = data.store;
    return data;
  }, {
    apply: "status",
    // Selection only ever applies at the next run; the active profile changes when that run starts.
    success: (data) => (mode === "cancel"
      ? "Queued profile cancelled"
      : data.store && data.store.queued_id === profileId ? `Queued next: ${label}` : `Already looping: ${label}`),
    failure: "Profile switch failed",
  });
  if (curProfiles()) renderProfiles(curProfiles());
}

async function updateProfileSlot(autoContinue) {
  await store.mutate(async () => {
    const data = await apiPostJson("/api/profile-slot", { auto_continue: autoContinue });
    if (data.store) store.profiles.value = data.store;
    return data;
  }, {
    apply: "status",
    success: autoContinue ? "Auto-Continue ON: looping the active profile" : "Auto-Continue OFF: holds after this run",
    failure: "Auto-Continue update failed",
  });
  if (curProfiles()) renderProfiles(curProfiles());
}

function syncProfileDrawerVisibility() {
  $("profTierValueRow").hidden = $("profTierMode").value !== "fixed";
  const quietOn = $("profQuietEnabledBtn").getAttribute("aria-pressed") === "true";
  $("profQuietTimesRow").hidden = !quietOn;
}

function populateThenOptions(excludeId, selectedThen) {
  const sel = $("profThen");
  sel.textContent = "";
  const noneOpt = document.createElement("option");
  noneOpt.value = "";
  noneOpt.textContent = "None";
  sel.appendChild(noneOpt);

  const list = (curProfiles() && Array.isArray(curProfiles().profiles))
    ? curProfiles().profiles
    : [];
  for (const p of list) {
    if (excludeId && p.id === excludeId) continue;
    const opt = document.createElement("option");
    opt.value = p.id;
    opt.textContent = p.name || p.id;
    sel.appendChild(opt);
  }
  sel.value = selectedThen || "";
}

function renderProfileRuntimeInfo(profile) {
  const box = $("profRuntimeInfo");
  if (!profile || !profile.runtime) {
    box.hidden = true;
    box.textContent = "";
    return;
  }
  const rt = profile.runtime;
  const bits = [`Completed: ${rt.runs_completed ?? 0}r`];
  if (rt.baseline_highest_wave !== null && rt.baseline_highest_wave !== undefined) {
    bits.push(`Baseline W${rt.baseline_highest_wave}`);
  }
  if (rt.last_tourney_cycle) {
    bits.push(`Last cycle: ${rt.last_tourney_cycle}`);
  }
  box.textContent = bits.join(" \u00b7 ");
  box.hidden = false;
}

// Fills the drawer form. Showing/hiding the drawer and its backdrop is the store's profileDrawer signal (drawerEffect).
function populateProfileDrawer(profile = null) {
  const isEdit = Boolean(profile && profile.id);
  editingProfileId = isEdit ? profile.id : null;
  priorityTouched = isEdit;

  $("profileDrawerTitle").textContent = isEdit ? "Edit Profile" : "New Profile";
  const idBadge = $("profileDrawerIdBadge");
  if (isEdit) {
    idBadge.textContent = profile.id;
    idBadge.hidden = false;
  } else {
    idBadge.textContent = "";
    idBadge.hidden = true;
  }

  const kind = (profile && profile.kind) || "farm";
  $("profName").value = (profile && profile.name) || "";
  $("profKind").value = kind;
  $("profPriority").value = String(
    profile && profile.priority !== undefined && profile.priority !== null
      ? profile.priority
      : (DEFAULT_PRIORITIES[kind] || 10)
  );
  setToggle($("profEnabledBtn"), profile ? Boolean(profile.enabled) : true, "flow");

  const tier = (profile && profile.tier) || {};
  const tierMode = tier.mode || (kind === "tournament" ? "ignore" : "current");
  $("profTierMode").value = tierMode;
  $("profTierValue").value = String(tier.value && Number(tier.value) >= 1 ? tier.value : 1);

  const presets = (profile && profile.presets) || {};
  $("profCardsPreset").value = presets.cards || "";
  $("profModulesPreset").value = presets.modules || "";

  $("profMaxRuns").value = String(profile && profile.max_runs !== undefined ? profile.max_runs : 0);
  populateThenOptions(editingProfileId, (profile && profile.then) || "");

  const qw = (profile && profile.quiet_window) || {};
  setToggle($("profQuietEnabledBtn"), Boolean(qw.enabled), "amber");
  $("profQuietFrom").value = qw.from || "23:00";
  $("profQuietUntil").value = qw.until || "07:00";

  syncProfileDrawerVisibility();
  renderProfileRuntimeInfo(isEdit ? profile : null);

  const totalCount = (curProfiles() && Array.isArray(curProfiles().profiles))
    ? curProfiles().profiles.length
    : 0;
  $("resetProfileStatsBtn").hidden = !isEdit;
  $("deleteProfileBtn").hidden = !isEdit || totalCount <= 1;

  $("profName").focus();
}

async function saveProfileForm(e) {
  e.preventDefault();
  const name = $("profName").value.trim();
  if (!name || name.length > 40) {
    showToast("Name must be 1\u201340 characters", true);
    $("profName").focus();
    return;
  }

  const kind = $("profKind").value;
  const priority = parseInt($("profPriority").value, 10);
  if (!Number.isInteger(priority) || priority < 1 || priority > 100) {
    showToast("Priority must be 1\u2013100", true);
    $("profPriority").focus();
    return;
  }

  const tierMode = $("profTierMode").value;
  let tierValue = 0;
  if (tierMode === "fixed") {
    tierValue = parseInt($("profTierValue").value, 10);
    if (!Number.isInteger(tierValue) || tierValue < 1 || tierValue > 24) {
      showToast("Fixed tier must be 1\u201324", true);
      $("profTierValue").focus();
      return;
    }
  }

  const maxRuns = parseInt($("profMaxRuns").value || "0", 10);
  if (!Number.isInteger(maxRuns) || maxRuns < 0 || maxRuns > 9999) {
    showToast("Max runs must be 0\u20139999", true);
    $("profMaxRuns").focus();
    return;
  }

  const quietEnabled = $("profQuietEnabledBtn").getAttribute("aria-pressed") === "true";
  const quietFrom = $("profQuietFrom").value || "23:00";
  const quietUntil = $("profQuietUntil").value || "07:00";

  const payload = {
    name,
    kind,
    enabled: $("profEnabledBtn").getAttribute("aria-pressed") === "true",
    priority,
    tier: { mode: tierMode, value: tierValue },
    presets: {
      cards: $("profCardsPreset").value || null,
      modules: $("profModulesPreset").value || null,
    },
    max_runs: maxRuns,
    quiet_window: {
      enabled: quietEnabled,
      from: quietFrom,
      until: quietUntil,
    },
    then: $("profThen").value || null,
  };
  if (editingProfileId) {
    payload.id = editingProfileId;
  }

  const saveBtn = $("saveProfileBtn");
  saveBtn.disabled = true;
  try {
    const data = await apiPostJson("/api/profiles", payload);
    const wasEdit = Boolean(editingProfileId);
    if (data.store) {
      store.profiles.value = data.store;
    } else {
      store.refetchProfiles();
    }
    store.closeProfileDrawer();
    showToast(wasEdit ? "Profile saved" : "Profile created");
    store.pollNow();
  } catch (err) {
    showToast(err.message || "Failed to save profile", true);
  } finally {
    saveBtn.disabled = false;
  }
}

async function resetEditingProfileStats() {
  if (!editingProfileId) return;
  try {
    const data = await apiPostJson(`/api/profiles/${encodeURIComponent(editingProfileId)}/reset`);
    if (data.store) {
      store.profiles.value = data.store;
    }
    if (data.profile) {
      renderProfileRuntimeInfo(data.profile);
    }
    showToast("Profile stats reset");
  } catch (err) {
    showToast(err.message || "Reset stats failed", true);
  }
}

async function deleteEditingProfile() {
  if (!editingProfileId) return;
  const totalCount = (curProfiles() && Array.isArray(curProfiles().profiles))
    ? curProfiles().profiles.length
    : 0;
  if (totalCount <= 1) return;
  try {
    const data = await deleteJson(`/api/profiles/${encodeURIComponent(editingProfileId)}`);
    if (data.store) {
      store.profiles.value = data.store;
    } else {
      store.refetchProfiles();
    }
    store.closeProfileDrawer();
    showToast("Profile deleted");
    store.pollNow();
  } catch (err) {
    showToast(err.message || "Delete failed", true);
  }
}

// --- Persistent Telemetry & Multi-Iteration Metrics --------------------

function computeProfileGemsPerHour(metrics, bucket) {
  const byProfile = (metrics && metrics.by_profile && typeof metrics.by_profile === "object")
    ? metrics.by_profile
    : {};
  const activeId = (curStatus() && curStatus().profile && curStatus().profile.active_id)
    || (metrics && metrics.active_profile && metrics.active_profile.profile_id)
    || null;
  const activeName = (curStatus() && curStatus().profile && curStatus().profile.active_name)
    || (metrics && metrics.active_profile && metrics.active_profile.profile_name)
    || null;

  const entries = Object.values(byProfile);
  let matched = null;
  if (activeId) {
    matched = entries.find((e) => e && e.profile_id === activeId) || null;
  }
  if (!matched && activeName) {
    matched = entries.find((e) => e && e.profile_name === activeName) || null;
  }
  if (matched && Number.isFinite(Number(matched.gems_per_hour)) && Number(matched.gems_per_hour) > 0) {
    return `${fmtRate(matched.gems_per_hour)}/hr`;
  }
  if (bucket && Number(bucket.total_duration_sec) > 0 && Number(bucket.total_gems) >= 0) {
    const gph = Number(bucket.total_gems) / (Number(bucket.total_duration_sec) / 3600);
    return `${fmtRate(gph)}/hr`;
  }
  return "\u2014";
}

function renderMetrics(metrics) {
  if (panels.telemetry.enabled) return;
  const totalGemsEl = $("metricTotalGems");
  const runsEl = $("metricRuns");
  const navTapsEl = $("metricNavTaps");
  const gphEl = $("metricGemsPerHour");
  const profileBox = $("metricsByProfileList");

  if (!metrics) {
    totalGemsEl.textContent = "\u2014";
    runsEl.textContent = "\u2014";
    navTapsEl.textContent = "\u2014";
    gphEl.textContent = "\u2014";
    profileBox.textContent = "";
    const empty = document.createElement("div");
    empty.className = "ledger-empty";
    empty.textContent = "Telemetry unavailable.";
    profileBox.appendChild(empty);
    return;
  }

  const bucket = metricsScope === "session"
    ? (metrics.session || {})
    : (metrics.all_time || {});

  const totalGems = bucket.total_gems ?? ((bucket.ad_gems || 0) + (bucket.floating_gems || 0));
  totalGemsEl.textContent = fmtInt(totalGems);
  totalGemsEl.title = `Ad: ${fmtInt(bucket.ad_gems ?? 0)} \u00b7 Floating: ${fmtInt(bucket.floating_gems ?? 0)}`;
  runsEl.textContent = fmtInt(bucket.runs_completed ?? 0);
  runsEl.title = `Restarted: ${fmtInt(bucket.runs_restarted ?? 0)}`;
  navTapsEl.textContent = fmtInt(bucket.nav_taps ?? 0);
  navTapsEl.title = `Holds: ${fmtInt(bucket.holds ?? 0)} \u00b7 Freezes: ${fmtInt(bucket.freezes ?? 0)}`;
  gphEl.textContent = computeProfileGemsPerHour(metrics, bucket);

  profileBox.textContent = "";
  const byProfile = (metrics.by_profile && typeof metrics.by_profile === "object")
    ? Object.values(metrics.by_profile)
    : [];
  byProfile.sort((a, b) => Number((b && b.runs) || 0) - Number((a && a.runs) || 0));

  if (byProfile.length === 0) {
    const empty = document.createElement("div");
    empty.className = "ledger-empty";
    empty.textContent = "Complete a run to see per-profile stats.";
    profileBox.appendChild(empty);
    return;
  }

  for (const row of byProfile.slice(0, 6)) {
    const el = document.createElement("div");
    el.className = "metric-profile-row";

    const left = document.createElement("div");
    left.className = "metric-profile-left";

    const nameSpan = document.createElement("span");
    nameSpan.className = "metric-profile-name";
    nameSpan.textContent = row.profile_name || row.profile_id || "default";
    nameSpan.title = nameSpan.textContent;

    const runsSpan = document.createElement("span");
    runsSpan.style.color = "var(--muted)";
    runsSpan.textContent = `${row.runs ?? 0}r`;

    left.appendChild(nameSpan);
    left.appendChild(runsSpan);

    const right = document.createElement("div");
    right.className = "metric-profile-stats";

    if (row.coins_per_hour_fmt) {
      const cph = document.createElement("span");
      cph.className = "cph-val";
      cph.textContent = `${row.coins_per_hour_fmt}/hr`;
      right.appendChild(cph);
    }

    const gph = document.createElement("span");
    gph.className = "metric-gph";
    gph.textContent = `${fmtRate(row.gems_per_hour ?? 0)} g/hr`;
    gph.title = `${row.total_gems ?? 0} gems (${row.ad_gems ?? 0} ad, ${row.floating_gems ?? 0} float)`;
    right.appendChild(gph);

    el.appendChild(left);
    el.appendChild(right);
    profileBox.appendChild(el);
  }
}

// Runs when the store has new metrics (or none could be loaded).
function onMetrics(data) {
  if (!data) {
    renderMetrics(null);
    return;
  }
  renderMetrics(data);
  // Re-render ledger so per-iteration gem badges stay in sync with metrics
  if (lastRunsPayload) {
    renderLedger(lastRunsPayload);
  } else if (Array.isArray(data.iterations) && data.iterations.length > 0) {
    renderLedger({
      by_tier: Array.isArray(data.by_tier) ? data.by_tier : [],
      runs: data.iterations,
    });
  }
}

// --- Run Ledger & Measured Coins/hr ------------------------------------

function findIterationGems(run) {
  let ad = Number(run.ad_gems || 0);
  let fg = Number(run.floating_gems || 0);
  if (ad > 0 || fg > 0) {
    return { ad, fg, total: ad + fg };
  }
  const iterations = (curMetrics() && Array.isArray(curMetrics().iterations))
    ? curMetrics().iterations
    : [];
  if (iterations.length === 0) return null;

  let match = null;
  if (run.iteration_id) {
    match = iterations.find((it) => it && it.iteration_id === run.iteration_id) || null;
  }
  if (!match && (run.iso || run.ts || run.ended_at)) {
    const tsNum = Number(run.ts);
    match = iterations.find((it) => {
      if (!it || it.tier !== run.tier || it.wave !== run.wave) return false;
      if (run.iso && it.ended_at && it.ended_at === run.iso) return true;
      if (run.ended_at && it.ended_at && it.ended_at === run.ended_at) return true;
      if (Number.isFinite(tsNum) && it.ended_at !== null && it.ended_at !== undefined) {
        const itSec = typeof it.ended_at === "string"
          ? Date.parse(it.ended_at) / 1000
          : Number(it.ended_at);
        if (Number.isFinite(itSec) && Math.abs(itSec - tsNum) < 3) return true;
      }
      return false;
    }) || null;
  }
  if (!match) return null;
  ad = Number(match.ad_gems || 0);
  fg = Number(match.floating_gems || 0);
  return (ad + fg) > 0 ? { ad, fg, total: ad + fg } : null;
}

function renderLedger(payload) {
  lastRunsPayload = payload;
  if (panels.history.enabled) return;
  const tierBox = $("tierSummaryList");
  const ledgerList = $("runLedgerList");
  const byTier = Array.isArray(payload && payload.by_tier) ? payload.by_tier : [];
  const runs = Array.isArray(payload && payload.runs) ? payload.runs : [];

  const shown = Math.min(ledgerShown, runs.length);
  $("ledgerCount").textContent = runs.length > 0 ? `${shown} of ${runs.length}` : "0";
  const moreBtn = $("ledgerMoreBtn");
  moreBtn.hidden = runs.length <= shown;
  moreBtn.textContent = `Show more runs (${runs.length - shown} left)`;

  tierBox.textContent = "";
  if (byTier.length === 0) {
    const empty = document.createElement("div");
    empty.className = "ledger-empty";
    empty.textContent = "Complete a run to measure Coins/hr.";
    tierBox.appendChild(empty);
  } else {
    for (const row of byTier.slice(0, 6)) {
      const el = document.createElement("div");
      el.className = "tier-row";

      const left = document.createElement("div");
      left.className = "tier-row-left";

      left.appendChild(
        makeInlineWikiButton(
          `T${row.tier}${row.tournament ? "+" : ""}`,
          `tier:${row.tier}`,
          "inline-link tier-tag",
        ),
      );

      if (row.profile) {
        const chip = document.createElement("span");
        chip.className = "profile-chip";
        chip.textContent = row.profile;
        chip.title = row.profile;
        left.appendChild(chip);
      }

      const meta = document.createElement("span");
      meta.style.color = "var(--muted)";
      const wavePart = row.avg_wave ? `avg W${row.avg_wave} \u00b7 ` : "";
      meta.textContent = `${wavePart}${row.runs}r`;
      left.appendChild(meta);

      const right = document.createElement("span");
      right.className = "cph-val";
      right.textContent = row.coins_per_hour_fmt ? `${row.coins_per_hour_fmt}/hr` : "\u2014";

      el.appendChild(left);
      el.appendChild(right);
      tierBox.appendChild(el);
    }
  }

  // Background refreshes rebuild the list: remember which run had keyboard focus and give it back after
  const focusedLi = document.activeElement && document.activeElement.closest ? document.activeElement.closest("#runLedgerList > li") : null;
  const focusKey = focusedLi ? focusedLi.dataset.runKey : null;
  ledgerList.textContent = "";
  if (runs.length === 0) {
    const li = document.createElement("li");
    li.className = "ledger-empty";
    li.textContent = "No completed runs logged yet.";
    ledgerList.appendChild(li);
    return;
  }

  for (const run of runs.slice(0, shown)) {
    const li = document.createElement("li");
    li.className = "ledger-item";
    // Timestamped runs key on their timestamp; Battle History rows reuse its dedup fields (history_entry_key),
    // which never change on a later sync (a duration correction keeps focus on the same run)
    li.dataset.runKey = (run.ts ?? run.ended_at) != null
      ? `t:${run.ts ?? run.ended_at}`
      : `h:${run.date ?? ""}|${run.tier ?? ""}|${run.tournament ? 1 : 0}|${run.wave ?? ""}|${run.total_coins_raw || run.coins_raw || ""}`;

    const top = document.createElement("div");
    top.className = "ledger-top";

    const head = document.createElement("span");
    head.style.fontWeight = "700";
    if (run.tier !== null && run.tier !== undefined) {
      head.appendChild(
        makeInlineWikiButton(`T${run.tier}${run.tournament ? "+" : ""}`, `tier:${run.tier}`),
      );
    } else {
      head.appendChild(document.createTextNode("T?"));
    }
    const wStr = run.wave !== null && run.wave !== undefined ? ` W${run.wave}` : " W?";
    head.appendChild(document.createTextNode(wStr));

    const gemInfo = findIterationGems(run);
    if (gemInfo) {
      const gemBadge = document.createElement("span");
      gemBadge.className = "ledger-gem-badge";
      gemBadge.textContent = `+${gemInfo.total}g`;
      gemBadge.title = `Ad: ${gemInfo.ad} + Floating: ${gemInfo.fg}`;
      head.appendChild(gemBadge);
    }

    const coins = document.createElement("span");
    const totalStr = run.total_coins_raw || "";
    const cphStr = run.coins_per_hour_fmt ? ` (${run.coins_per_hour_fmt}/hr)` : "";
    coins.textContent = totalStr ? `${totalStr}${cphStr}` : "\u2014";
    coins.style.color = run.coins_verified === false ? "var(--amber)" : "var(--green)";

    top.appendChild(head);
    top.appendChild(coins);

    const meta = document.createElement("div");
    meta.className = "ledger-meta";

    const leftMeta = document.createElement("span");
    let hasPart = false;
    if (run.duration_sec) {
      const durSpan = document.createElement("span");
      const exact = run.duration_exact !== false;
      durSpan.textContent = (exact ? "" : "~") + fmtDuration(run.duration_sec);
      if (!exact) {
        durSpan.style.color = "var(--amber)";
        durSpan.title = "Approximate (clipped by restart) \u2014 sync Battle History for exact timing";
      }
      leftMeta.appendChild(durSpan);
      hasPart = true;
    }
    if (run.cells_raw) {
      if (hasPart) leftMeta.appendChild(document.createTextNode(" \u00b7 "));
      leftMeta.appendChild(document.createTextNode(`${run.cells_raw} cells`));
      hasPart = true;
    }
    if (run.killed_by) {
      if (hasPart) leftMeta.appendChild(document.createTextNode(" \u00b7 "));
      leftMeta.appendChild(makeInlineWikiButton(run.killed_by, run.killed_by));
      hasPart = true;
    }
    const profileLabel = run.profile_name || run.profile;
    if (profileLabel) {
      if (hasPart) leftMeta.appendChild(document.createTextNode(" \u00b7 "));
      leftMeta.appendChild(document.createTextNode(`[${profileLabel}]`));
      hasPart = true;
    }
    if (!hasPart) leftMeta.textContent = "\u2014";

    const timeMeta = document.createElement("span");
    if (run.ts !== undefined && run.ts !== null) {
      timeMeta.textContent = fmtRunWhen(run.ts);
    } else if (run.ended_at) {
      timeMeta.textContent = fmtRunWhen(run.ended_at);
    } else if (run.date) {
      const dayMs = Date.parse(String(run.date));
      timeMeta.textContent = Number.isFinite(dayMs)
        ? new Date(dayMs).toLocaleDateString(undefined, { month: "short", day: "numeric" })
        : String(run.date);
    } else {
      timeMeta.textContent = "";
    }

    meta.appendChild(leftMeta);
    meta.appendChild(timeMeta);

    li.appendChild(top);
    li.appendChild(meta);
    ledgerList.appendChild(li);
  }
  if (focusKey) {
    const again = [...ledgerList.children].find((el) => el.dataset.runKey === focusKey);
    if (again) {
      again.tabIndex = -1;
      again.focus({ preventScroll: true });
    }
  }
}

// --- Loadout tab (inventory scanner & master catalog) ------------------

const SLOT_LABELS = {
  cannon: "Cannon",
  armor: "Armor",
  generator: "Gen",
  core: "Core",
};

const DEFAULT_PRESET_NAMES = ["Preset 1", "Preset 2", "Preset 3", "Preset 4", "Preset 5"];

function normalizeKey(str) {
  return String(str || "").trim().toLowerCase();
}

function getActiveProfilePresets() {
  const profStatus = (curStatus() && curStatus().profile) || {};
  let cards = profStatus.verified_cards || null;
  let modules = profStatus.verified_modules || null;
  if ((!cards || !modules) && curProfiles() && Array.isArray(curProfiles().profiles)) {
    const activeId = profStatus.active_id || curProfiles().active_id;
    const found = curProfiles().profiles.find((p) => p && p.id === activeId);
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
      return `7\u2605 M${item.mastery_level}`;
    }
    if (item.maxed) return "7\u2605 Max";
    if (item.stars !== null && item.stars !== undefined && Number(item.stars) > 0) {
      return `${item.stars}\u2605`;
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
  lines.push(meta.join(" \u00b7 "));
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
  return parts.length > 0 ? parts.join(" \u00b7 ") : "Scanning inventory...";
}

function updateLoadoutPrimaryBtn() {
  if (panels.loadout.enabled) return;
  const btn = $("loadoutPrimaryBtn");
  if (!btn) return;
  const s = lastScanState || {};
  const isRunning = Boolean(s.running);
  const isQueued = Boolean(s.queued) && !isRunning;
  const bmActive = Boolean(curStatus() && curStatus().battle_menu && curStatus().battle_menu.active);

  if (store.scanRequestBusy.peek()) {
    btn.disabled = true;
    btn.className = "mini-btn cyan loadout-primary-btn";
    btn.textContent = "Starting\u2026";
    btn.title = "Starting inventory action";
  } else if (isRunning) {
    btn.disabled = true;
    btn.className = "mini-btn cyan loadout-primary-btn";
    btn.textContent = "Scanning\u2026";
    btn.title = "Automated inventory scan in progress";
  } else if (isQueued) {
    btn.disabled = true;
    btn.className = "mini-btn amber loadout-primary-btn";
    btn.textContent = "Scan Queued";
    btn.title = "Scan queued for next run boundary";
  } else if (store.loadoutSubtab.peek() === "workshop" || store.loadoutSubtab.peek() === "uws") {
    btn.disabled = false;
    btn.className = "mini-btn cyan loadout-primary-btn";
    btn.textContent = "Observe";
    btn.title = "Zero-tap read on out-of-battle Home Workshop or UWs (never pulls battle perks)";
  } else {
    // Label follows the server's path for the selected tab: side-menu read in battle, Home scan off-battle
    const isMods = store.loadoutSubtab.peek() === "modules";
    const availability = (curStatus() && curStatus().routines && curStatus().routines.availability) || {};
    const avail = availability[isMods ? "modules" : "cards"] || {};
    btn.disabled = bmActive || avail.available === false;
    btn.className = "mini-btn cyan loadout-primary-btn";
    if (avail.via === "scan") {
      btn.textContent = isMods ? "Scan Mods" : "Scan Cards";
      btn.title = `Scan ${isMods ? "Modules" : "Cards"} from Home (waits until the Home screen is confirmed)`;
    } else if (isMods) {
      btn.textContent = "Read Mods";
      btn.title = "Open Modules via Battle Menu and read equipped slots";
    } else {
      btn.textContent = "Read Cards";
      btn.title = "Open Cards via Battle Menu and scan cards";
    }
    if (avail.available === false && avail.message) btn.title = String(avail.message);
  }
}

function triggerLoadoutPrimaryAction() {
  if (store.loadoutSubtab.peek() === "workshop" || store.loadoutSubtab.peek() === "uws") {
    observeScreen();
  } else {
    store.requestInventorySync(store.loadoutSubtab.peek() === "modules" ? "modules" : "cards");
  }
}

// One in-flight inventory request at a time (store.requestInventorySync, from the Loadout tab or the Data Sync rows):
// while it is being sent both Run buttons and the Loadout button show it.
function renderScanRequestBusy(busy) {
  if (busy && !panels.routines.enabled) {
    $("runCardsBtn").disabled = true;
    $("runModulesBtn").disabled = true;
  }
  updateLoadoutPrimaryBtn();
}

function renderScanState(scan) {
  if (panels.loadout.enabled) {
    if (scan && typeof scan === "object") lastScanState = scan;
    return;
  }
  if (scan && typeof scan === "object") {
    lastScanState = scan;
  }
  const s = lastScanState || {};
  const isRunning = Boolean(s.running);
  const isQueued = Boolean(s.queued) && !isRunning;
  const errMsg = !isRunning && !isQueued && s.error ? String(s.error) : "";

  updateLoadoutPrimaryBtn();

  const banner = $("scanBanner");
  const bannerText = $("scanBannerText");
  const cancelBtn = $("cancelScanBtn");

  if (isRunning) {
    banner.className = "alert-banner loadout-scan-banner cyan";
    bannerText.textContent = formatScanProgress(s);
    bannerText.title = bannerText.textContent;
    cancelBtn.hidden = false;
    cancelBtn.className = "mini-btn cyan";
    banner.hidden = false;
  } else if (isQueued) {
    banner.className = "alert-banner loadout-scan-banner amber";
    const qText = (s.detail && /queue|boundary|battle/i.test(String(s.detail)))
      ? String(s.detail)
      : "Scan queued for next boundary";
    bannerText.textContent = qText;
    bannerText.title = qText;
    cancelBtn.hidden = false;
    cancelBtn.className = "mini-btn amber";
    banner.hidden = false;
  } else if (errMsg) {
    banner.className = "alert-banner loadout-scan-banner red";
    bannerText.textContent = `Scan error: ${errMsg}`;
    bannerText.title = bannerText.textContent;
    cancelBtn.hidden = true;
    banner.hidden = false;
  } else {
    banner.hidden = true;
    cancelBtn.hidden = true;
  }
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

function buildCatalogCell(item, category, membershipMaps, activePresets) {
  const presetAware = category === "card" || category === "module";
  const activePresetForCat = category === "card" ? activePresets.cards : (category === "module" ? activePresets.modules : null);

  const owned = Boolean(item.owned);
  const equippedIn = resolveEquippedIn(item, category, membershipMaps);
  let isEquipped = false;
  let notInSelectedPreset = false;

  if (presetAware) {
    if (loadoutPresetFilter) {
      isEquipped = equippedIn.includes(loadoutPresetFilter);
      if (!isEquipped) notInSelectedPreset = true;
    } else if (activePresetForCat) {
      isEquipped = equippedIn.includes(activePresetForCat);
    } else {
      isEquipped = equippedIn.length > 0;
    }
  }

  const btn = document.createElement("button");
  btn.type = "button";
  const classes = ["catalog-cell", owned ? "owned" : "unowned"];
  if (owned) {
    const rarityCls = getRarityChipClass(item, category);
    if (rarityCls) classes.push(rarityCls);
    if (category === "card" && item.mastery_unlocked) classes.push("is-mastered");
  }
  if (isEquipped) classes.push("is-equipped");
  if (notInSelectedPreset) classes.push("not-in-preset");
  btn.className = classes.join(" ");

  const topRow = document.createElement("div");
  topRow.className = "cell-top";

  const nameEl = document.createElement("span");
  nameEl.className = "cell-name";
  nameEl.textContent = item.name || item.slug || "";
  topRow.appendChild(nameEl);

  if (isEquipped) {
    const eqDot = document.createElement("span");
    eqDot.className = "chip-eq-dot";
    eqDot.textContent = "\u2713";
    eqDot.setAttribute("aria-hidden", "true");
    topRow.appendChild(eqDot);
  }
  btn.appendChild(topRow);

  const detailText = formatCatalogDetail(item, category);
  const subRow = document.createElement("div");
  subRow.className = "cell-sub";

  const statusTag = document.createElement("span");
  statusTag.className = "cell-status";
  if (category === "workshop" || category === "uw" || category === "uw_plus") {
    statusTag.textContent = owned ? "Unlocked" : (category === "uw_plus" && item.slot ? item.slot : "Locked");
  } else {
    statusTag.textContent = owned ? (isEquipped ? "Equipped" : "Owned") : "Missing";
  }
  subRow.appendChild(statusTag);

  if (detailText) {
    const det = document.createElement("span");
    const detRarityCls = getDetailRarityClass(item, category, detailText);
    det.className = "chip-detail" + (detRarityCls ? ` ${detRarityCls}` : "");
    det.textContent = detailText;
    subRow.appendChild(det);
  }
  btn.appendChild(subRow);

  btn.title = buildItemTooltip(item, category, detailText, equippedIn);
  btn.addEventListener("click", () => store.openWiki(item.slug || item.name));
  return btn;
}

function renderEquippedModuleSlotsBar(container, snap) {
  const modPresets = (snap && snap.module_presets && typeof snap.module_presets === "object") ? snap.module_presets : {};
  const presetName = (loadoutPresetFilter && modPresets[loadoutPresetFilter])
    ? loadoutPresetFilter
    : Object.keys(modPresets)[0];
  if (!presetName || !modPresets[presetName]) return;
  const slots = modPresets[presetName];
  const entries = MODULE_SLOT_GROUPS
    .map((g) => ({ group: g, info: slots[g.key] }))
    .filter((x) => x.info && (x.info.level || x.info.rarity || x.info.name));
  if (entries.length === 0) return;

  const wrap = document.createElement("div");
  wrap.className = "catalog-group";

  const head = document.createElement("div");
  head.className = "catalog-group-head";
  const lbl = document.createElement("span");
  lbl.textContent = `Equipped (${presetName})`;
  const cnt = document.createElement("span");
  cnt.className = "catalog-group-count";
  cnt.textContent = `${entries.length}/4`;
  head.appendChild(lbl);
  head.appendChild(cnt);
  wrap.appendChild(head);

  const grid = document.createElement("div");
  grid.className = "equipped-slots-grid";

  for (const { group, info } of entries) {
    const tile = document.createElement("div");
    const rarCls = getRarityChipClass({ rarity: info.rarity || "" }, "module");
    tile.className = `catalog-cell owned is-equipped ${rarCls || "mod-owned"}`;

    const top = document.createElement("div");
    top.className = "cell-top";
    const nm = document.createElement("span");
    nm.className = "cell-name";
    nm.textContent = info.name || group.label;
    top.appendChild(nm);
    const badge = document.createElement("span");
    badge.className = `slot-tag slot-${group.key}`;
    badge.textContent = SLOT_LABELS[group.key] || group.label;
    top.appendChild(badge);
    tile.appendChild(top);

    const sub = document.createElement("div");
    sub.className = "cell-sub";
    const lv = document.createElement("span");
    lv.className = "cell-status";
    lv.textContent = info.level ? `Lv.${info.level}` : "Equipped";
    sub.appendChild(lv);
    if (info.rarity) {
      const rar = document.createElement("span");
      const detCls = getDetailRarityClass({ rarity: info.rarity }, "module", info.rarity);
      rar.className = "chip-detail" + (detCls ? ` ${detCls}` : "");
      rar.textContent = info.rarity;
      sub.appendChild(rar);
    }
    tile.appendChild(sub);
    grid.appendChild(tile);
  }

  wrap.appendChild(grid);
  container.appendChild(wrap);
}

function renderCatalogSection(container, items, category, membershipMaps, activePresets, snap) {
  container.textContent = "";
  const list = Array.isArray(items) ? items : [];
  const filtered = list.filter((item) => {
    const owned = Boolean(item && item.owned);
    if (loadoutOwnerFilter === "owned") return owned;
    if (loadoutOwnerFilter === "missing") return !owned;
    return true;
  });

  if (category === "module" && snap) {
    renderEquippedModuleSlotsBar(container, snap);
  }

  if (filtered.length === 0) {
    const span = document.createElement("span");
    span.className = "ledger-empty";
    if (list.length === 0) {
      span.textContent = "None observed yet.";
    } else if (loadoutOwnerFilter === "missing") {
      span.textContent = `All ${list.length} owned!`;
    } else if (loadoutOwnerFilter === "owned") {
      span.textContent = "None owned yet.";
    } else {
      span.textContent = "No items.";
    }
    container.appendChild(span);
    return;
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
    if (other.length > 0) groups.push({ label: "Other", tone: "", items: other });
  } else {
    groups.push({ label: "", tone: "grp-uw", items: filtered });
  }

  for (const grp of groups) {
    const wrap = document.createElement("div");
    wrap.className = "catalog-group" + (grp.tone ? ` ${grp.tone}` : "");

    if (grp.label) {
      const ownedInGrp = grp.items.filter((i) => i.owned).length;
      const head = document.createElement("div");
      head.className = "catalog-group-head";

      const title = document.createElement("span");
      title.className = "catalog-group-label";
      title.textContent = grp.label;

      const countEl = document.createElement("span");
      countEl.className = "catalog-group-count";
      countEl.textContent = `${ownedInGrp}/${grp.items.length}`;

      head.appendChild(title);
      head.appendChild(countEl);
      wrap.appendChild(head);
    }

    const grid = document.createElement("div");
    grid.className = "catalog-grid";

    for (const item of grp.items) {
      grid.appendChild(buildCatalogCell(item, category, membershipMaps, activePresets));
    }

    wrap.appendChild(grid);
    container.appendChild(wrap);
  }
}

function renderPresetSummary(snap, catalogCards, catalogModules, membershipMaps) {
  const presetsBox = $("loadoutPresets");
  const presetsRow = $("loadoutPresetsRow");
  presetsBox.textContent = "";
  const presetNames = collectPresetNames(snap);
  const showPresets = (store.loadoutSubtab.peek() === "cards" || store.loadoutSubtab.peek() === "modules") && presetNames.length > 0;
  presetsRow.hidden = !showPresets;
  if (!showPresets) return;

  for (const presetName of presetNames) {
    let cardCount = 0;
    if (snap.card_presets && Array.isArray(snap.card_presets[presetName])) {
      cardCount = snap.card_presets[presetName].length;
    } else {
      cardCount = catalogCards.filter((c) => resolveEquippedIn(c, "card", membershipMaps).includes(presetName)).length;
    }

    let modCount = 0;
    if (snap.module_presets && snap.module_presets[presetName] && typeof snap.module_presets[presetName] === "object") {
      modCount = Object.values(snap.module_presets[presetName]).filter(Boolean).length;
    } else {
      modCount = catalogModules.filter((m) => resolveEquippedIn(m, "module", membershipMaps).includes(presetName)).length;
    }

    const btn = document.createElement("button");
    btn.type = "button";
    const isActive = loadoutPresetFilter === presetName;
    btn.className = "preset-summary-pill" + (isActive ? " active" : "");
    btn.setAttribute("aria-pressed", String(isActive));
    btn.appendChild(document.createTextNode(presetName));

    const countParts = [];
    if (cardCount > 0) countParts.push(`${cardCount}C`);
    if (modCount > 0) countParts.push(`${modCount}M`);
    if (countParts.length > 0) {
      const cnt = document.createElement("span");
      cnt.className = "preset-pill-count";
      cnt.textContent = countParts.join(" \u00b7 ");
      btn.appendChild(cnt);
    }

    btn.title = isActive
      ? `Showing ${presetName} \u2014 click to show all presets`
      : `Highlight items equipped in ${presetName}`;
    btn.addEventListener("click", () => {
      loadoutPresetFilter = loadoutPresetFilter === presetName ? "" : presetName;
      if (curAccount()) renderAccount(curAccount());
    });
    presetsBox.appendChild(btn);
  }
}

function getSectionCatalog(snap, key, category) {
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

function renderObserveMeta(snap) {
  const el = $("observeMeta");
  if (!el) return;
  if (store.loadoutSubtab.peek() === "workshop" || store.loadoutSubtab.peek() === "uws") {
    el.textContent = "Base unlocks only \u2014 open Home Workshop / UWs between runs and click Observe.";
    return;
  }
  const counts = (snap && snap.counts) || {};
  const totalOwned = (counts.cards_owned || 0)
    + (counts.modules_owned || 0)
    + (counts.workshop_owned || 0)
    + (counts.uws_owned || 0)
    + (counts.uw_plus_owned || 0);
  const metaParts = [];
  if (snap && snap.scan && snap.scan.last_scan_at) {
    metaParts.push(`Scanned ${fmtTime(snap.scan.last_scan_at)}`);
  } else if (snap && snap.updated_at) {
    const screen = snap.last_screen || "screen";
    metaParts.push(`Observed ${screen} at ${fmtTime(snap.updated_at)}`);
  }
  if (totalOwned > 0) {
    metaParts.push(`${totalOwned} owned`);
  }
  el.textContent = metaParts.length > 0
    ? metaParts.join(" \u00b7 ")
    : "Base unlocks only \u2014 scan or observe between runs.";
}

function renderAccount(snap) {
  if (!snap) return;

  if (snap.scan && typeof snap.scan === "object") {
    renderScanState(snap.scan);
  } else {
    updateLoadoutPrimaryBtn();
  }

  const catalogCards = getSectionCatalog(snap, "cards", "card");
  const catalogModules = getSectionCatalog(snap, "modules", "module");
  const catalogUws = getSectionCatalog(snap, "uws", "uw");
  const catalogUwPlus = getSectionCatalog(snap, "uw_plus", "uw_plus");
  const catalogWorkshop = getSectionCatalog(snap, "workshop", "workshop");

  const counts = snap.counts || {};
  const cardsOwned = counts.cards_owned ?? catalogCards.filter((i) => i.owned).length;
  const cardsTotal = counts.cards_total ?? catalogCards.length;
  const modsOwned = counts.modules_owned ?? catalogModules.filter((i) => i.owned).length;
  const modsTotal = counts.modules_total ?? catalogModules.length;
  const uwsOwned = counts.uws_owned ?? catalogUws.filter((i) => i.owned).length;
  const uwsTotal = counts.uws_total ?? catalogUws.length;
  const upOwned = counts.uw_plus_owned ?? catalogUwPlus.filter((i) => i.owned).length;
  const upTotal = counts.uw_plus_total ?? catalogUwPlus.length;
  const wsOwned = counts.workshop_owned ?? catalogWorkshop.filter((i) => i.owned).length;
  const wsTotal = counts.workshop_total ?? catalogWorkshop.length;

  // Count equipped module slots so badge doesn't read '0/25' beside 'Equipped 4/4'
  let eqModSlots = 0;
  if (snap.module_presets && typeof snap.module_presets === "object") {
    const firstKey = Object.keys(snap.module_presets)[0];
    if (firstKey && snap.module_presets[firstKey]) {
      eqModSlots = Object.values(snap.module_presets[firstKey])
        .filter((v) => v && (v.level || v.rarity || v.name)).length;
    }
  }

  const cardsLabel = cardsTotal > 0 ? `${cardsOwned}/${cardsTotal}` : String(cardsOwned);
  const modsLabel = (modsOwned === 0 && eqModSlots > 0)
    ? `${eqModSlots} eq`
    : (modsTotal > 0 ? `${modsOwned}/${modsTotal}` : String(modsOwned));
  const uwsLabel = uwsTotal > 0 ? `${uwsOwned}/${uwsTotal}` : String(uwsOwned);
  const wsLabel = wsTotal > 0 ? `${wsOwned}/${wsTotal}` : String(wsOwned);

  if (!panels.routines.enabled) {
    $("syncCardsCount").textContent = cardsLabel;
    $("syncModulesCount").textContent = modsLabel;
  }
  if (panels.loadout.enabled) return;

  $("cardsTabBadge").textContent = cardsLabel;
  $("modulesTabBadge").textContent = modsLabel;
  $("workshopTabBadge").textContent = wsLabel;
  $("uwsTabBadge").textContent = uwsLabel;
  $("uwPlusCount").textContent = `${upOwned}/${upTotal}`;

  const slotsBadge = $("cardSlotsBadge");
  if (snap.active_card_slots && store.loadoutSubtab.peek() === "cards") {
    slotsBadge.textContent = `${snap.active_card_slots} slots`;
    slotsBadge.hidden = false;
  } else {
    slotsBadge.textContent = "";
    slotsBadge.hidden = true;
  }

  const membershipMaps = buildPresetMembershipMaps(snap);
  const activePresets = getActiveProfilePresets();

  renderCatalogSection($("loadoutCards"), catalogCards, "card", membershipMaps, activePresets, snap);
  renderCatalogSection($("loadoutModules"), catalogModules, "module", membershipMaps, activePresets, snap);
  renderCatalogSection($("loadoutWorkshop"), catalogWorkshop, "workshop", membershipMaps, activePresets, snap);
  renderCatalogSection($("loadoutUws"), catalogUws, "uw", membershipMaps, activePresets, snap);
  renderCatalogSection($("loadoutUwPlus"), catalogUwPlus, "uw_plus", membershipMaps, activePresets, snap);
  renderPresetSummary(snap, catalogCards, catalogModules, membershipMaps);
  renderObserveMeta(snap);
}

async function cancelInventoryScan() {
  const cancelBtn = $("cancelScanBtn");
  cancelBtn.disabled = true;
  try {
    const data = await apiPostJson("/api/account", { action: "cancel_scan" });
    if (data.scan) {
      store.applyScanState(data.scan); // renders the scan state through the status effect
    }
    if (data.account) store.account.value = data.account;
    showToast("Scan cancelled");
  } catch (err) {
    showToast(err.message || "Cancel failed", true);
  } finally {
    cancelBtn.disabled = false;
  }
}

async function observeScreen() {
  const btn = $("loadoutPrimaryBtn");
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Observing\u2026";
  }
  try {
    const data = await apiPostJson("/api/account", { action: "observe" });
    if (data.account) store.account.value = data.account;
    const found = (data.observed && Array.isArray(data.observed.items)) ? data.observed.items.length : 0;
    const screen = (data.observed && data.observed.screen) ? data.observed.screen : "screen";
    if (screen === "battle") {
      showToast("Live battle active \u2014 open Home Workshop / UWs between runs");
    } else {
      showToast(`Observed ${found} item${found === 1 ? "" : "s"} (${screen})`);
    }
  } catch (err) {
    showToast(err.message || "Observe failed", true);
  } finally {
    updateLoadoutPrimaryBtn();
  }
}

async function resetAccount() {
  try {
    const data = await apiPostJson("/api/account", { action: "reset" });
    if (data.account) store.account.value = data.account;
    showToast("Observed loadout cleared");
  } catch (err) {
    showToast(err.message || "Clear failed", true);
  }
}

// --- Contextual Wiki Drawer --------------------------------------------

async function searchWikiIndex(q, category) {
  const params = new URLSearchParams({ mode: "search", q: q || "" });
  if (category) params.set("category", category);
  try {
    const res = await fetch(`/api/wiki?${params.toString()}`, { cache: "no-store" });
    if (!res.ok) return;
    const data = await res.json();
    const box = $("wikiResults");
    box.textContent = "";
    const results = Array.isArray(data.results) ? data.results : [];
    if (results.length === 0) {
      const hint = document.createElement("span");
      hint.className = "ledger-empty";
      hint.textContent = q ? `Press Enter to search Fandom for "${q}".` : "Type to search the game index.";
      box.appendChild(hint);
      return;
    }
    for (const item of results.slice(0, 18)) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "wiki-chip";
      btn.appendChild(document.createTextNode(item.name));
      const cat = document.createElement("span");
      cat.className = "chip-detail";
      cat.textContent = item.category;
      btn.appendChild(cat);
      btn.addEventListener("click", () => loadWikiEntry(item.slug));
      box.appendChild(btn);
    }
  } catch (_) {
    // ignore
  }
}

function renderWikiContent(container, text) {
  container.textContent = "";
  if (!text) {
    const p = document.createElement("div");
    p.className = "ledger-empty";
    p.textContent = "No text excerpt available.";
    container.appendChild(p);
    return;
  }
  for (const line of String(text).split("\n")) {
    const trimmed = line.trim();
    if (!trimmed) continue;
    if (trimmed.startsWith("## ")) {
      const h = document.createElement("div");
      h.className = "wiki-heading";
      h.textContent = trimmed.slice(3);
      container.appendChild(h);
    } else if (trimmed.includes(" | ")) {
      const r = document.createElement("div");
      r.className = "wiki-row";
      r.textContent = trimmed;
      container.appendChild(r);
    } else {
      const p = document.createElement("div");
      p.textContent = trimmed;
      container.appendChild(p);
    }
  }
}

async function loadWikiEntry(query, refresh = false) {
  if (!query) return;
  activeWikiQuery = query;
  const article = $("wikiArticle");
  article.hidden = false;
  $("wikiTitle").textContent = "Loading...";
  $("wikiMeta").textContent = "";
  $("wikiContent").textContent = "";
  $("wikiError").hidden = true;
  $("wikiRefreshBtn").hidden = true;
  $("wikiExternalLink").hidden = true;
  $("wikiCachePill").hidden = true;

  const params = new URLSearchParams({ q: query });
  if (refresh) params.set("refresh", "1");
  try {
    const res = await fetch(`/api/wiki?${params.toString()}`, { cache: "no-store" });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);

    $("wikiTitle").textContent = data.name || query;
    const metaBits = [];
    if (data.category) metaBits.push(data.category.toUpperCase());
    if (Array.isArray(data.aliases) && data.aliases.length > 0) metaBits.push(data.aliases.join(" / "));
    if (data.page_title && data.page_title !== data.name) metaBits.push(`Page: ${data.page_title}`);
    if (data.revid) metaBits.push(`rev ${data.revid}`);
    $("wikiMeta").textContent = metaBits.join(" \u00b7 ");

    const pill = $("wikiCachePill");
    if (data.fetched_at) {
      setPill(pill, data.cached ? "Cached" : "Live", data.cached ? "cyan" : "green");
      pill.hidden = false;
    }

    if (data.url) {
      const link = $("wikiExternalLink");
      link.href = data.url;
      link.hidden = false;
    }
    $("wikiRefreshBtn").hidden = false;

    if (data.error) {
      $("wikiError").textContent = data.error;
      $("wikiError").hidden = false;
    }
    renderWikiContent($("wikiContent"), data.excerpt || "");
  } catch (err) {
    $("wikiTitle").textContent = query;
    $("wikiError").textContent = err.message || "Failed to load wiki";
    $("wikiError").hidden = false;
  }
}

// store.openWiki(query) shows the drawer (drawerEffect); this fills it for that request.
function loadWikiRequest(query = "") {
  const input = $("wikiSearchInput");
  if (query) {
    const displayQ = String(query).includes(":") ? String(query).split(":").slice(1).join(":").replace(/_/g, " ") : String(query);
    input.value = displayQ;
    searchWikiIndex(displayQ, activeWikiCategory);
    loadWikiEntry(query);
  } else {
    searchWikiIndex(input.value.trim(), activeWikiCategory);
    input.focus();
  }
}

// --- Main status render ------------------------------------------------

function render(data) {
  const stream = data.stream || {};
  const battle = data.battle || {};
  const flow = data.run_flow || {};
  const rules = data.run_rules || {};
  const profileInfo = data.profile || {};
  const routinesCfg = data.routines || {};
  const bm = data.battle_menu || {};
  const bmActive = Boolean(bm.active);
  const running = Boolean(data.running);
  const mode = data.mode === "timer" ? "timer" : "ocr";

  // The sidebar state pill (header) and the hold banner (alerts) come from one decision.
  // Precedence: a nav hold keeps its own label and Resume control, and Frozen (an alarm) outranks the outlook.
  const enabledFlowCount = [flow.auto_home, flow.auto_retry, flow.auto_battle, flow.auto_resume].filter(Boolean).length;
  const anyFlow = enabledFlowCount > 0;
  const outlook = data.run_outlook || {};
  let statePill;
  let statePillTitle = "";
  let holdBanner = null; // { text, resumeHidden } or null when the banner is hidden (resumeHidden undefined: untouched)
  if (Boolean(flow.holding)) {
    statePill = ["Holding", "amber"];
    holdBanner = {
      text: flow.status ? String(flow.status) : "Holding at Home",
      resumeHidden: !(
        flow.hold_reason === "finish_and_stop"
        || flow.hold_reason === "max_runs"
        || flow.hold_reason === "tier_mismatch"
      ),
    };
  } else if (battle.frozen) {
    statePill = ["Frozen", "red"];
  } else if (running && anyFlow && outlook.will_start === false) {
    // The server says no battle starts after this run: never show Active.
    const why = String(outlook.text || "");
    if (battle.live) {
      statePill = ["Finishing", "amber"];
      statePillTitle = why;
    } else {
      statePill = ["Holding", "amber"];
      holdBanner = { text: why || "Holding at Home", resumeHidden: true };
    }
  } else if (running && anyFlow) {
    statePill = rules.finish_and_stop ? ["Finishing", "amber"] : ["Active", "green"];
  } else {
    statePill = [anyFlow ? "Paused" : "Passive", ""];
  }

  if (!panels.header.enabled) {
    if (data.version) {
      $("versionTag").textContent = "v" + String(data.version).replace(/^v/i, "");
    }

    const backend = String(stream.backend || "none").toLowerCase();
    if (backend === "mumu") {
      setPill($("backendPill"), "MuMu", "green");
    } else if (backend === "adb") {
      setPill($("backendPill"), "ADB", "cyan");
    } else {
      setPill($("backendPill"), "Offline", "red");
    }

    if (battle.frozen) {
      setPill($("battlePill"), "Frozen", "red");
    } else if (battle.blocker) {
      setPill($("battlePill"), String(battle.blocker), "amber");
    } else if (battle.live) {
      setPill($("battlePill"), "Battle Live", "green");
    } else {
      setPill($("battlePill"), "Waiting", "");
    }

    $("sidebarStatePill").title = statePillTitle;
    setPill($("sidebarStatePill"), statePill[0], statePill[1]);
  }

  if (!panels.stream.enabled) {
    if (Array.isArray(stream.frame_size) && stream.frame_size.length === 2) {
      const [w, h] = stream.frame_size;
      if (w > 0 && h > 0) {
        $("streamStage").style.aspectRatio = `${w} / ${h}`;
      }
    }

    const streamErr = $("streamError");
    if (stream.error) {
      streamErr.textContent = String(stream.error);
      streamErr.hidden = false;
    } else {
      streamErr.hidden = true;
    }

    const tierBtn = $("liveTierBtn");
    if (battle.tier !== null && battle.tier !== undefined) {
      tierBtn.textContent = `T${battle.tier}`;
      tierBtn.disabled = false;
      tierBtn.dataset.tier = String(battle.tier);
    } else {
      tierBtn.textContent = "—";
      tierBtn.disabled = true;
      delete tierBtn.dataset.tier;
    }
    $("liveWave").textContent = battle.wave !== null && battle.wave !== undefined ? String(battle.wave) : "—";
    $("liveElapsed").textContent = battle.elapsed_sec !== null && battle.elapsed_sec !== undefined
      ? fmtDuration(battle.elapsed_sec)
      : "—";
    const liveCphEl = $("liveCoinsPerHour");
    if (liveCphEl) {
      if (battle.live_coins_per_hour_fmt) {
        liveCphEl.textContent = `${battle.live_coins_per_hour_fmt}/hr`;
        liveCphEl.title = battle.coins_raw ? `Balance: ${battle.coins_raw}` : "Live in-run rate";
      } else if (battle.coins_raw) {
        liveCphEl.textContent = `${battle.coins_raw}`;
        liveCphEl.title = `Balance: ${battle.coins_raw} (sampling live Coins/hr…)`;
      } else {
        liveCphEl.textContent = "—";
        liveCphEl.title = "Samples live HUD coin rate during battle";
      }
    }
  }

  if (!panels.alerts.enabled) {
    $("freezeBanner").hidden = !battle.frozen;

    const stBanner = $("setupTestBanner");
    if (stBanner) {
      const st = data.setup_test || {};
      if (st.active) {
        $("setupTestBannerText").textContent = st.detail ? String(st.detail) : `Setup test: ${st.phase || "running"}`;
        stBanner.hidden = false;
      } else {
        stBanner.hidden = true;
      }
    }

    if (holdBanner) {
      $("holdBannerText").textContent = holdBanner.text;
      $("holdBanner").hidden = false;
      if (holdBanner.resumeHidden !== undefined) $("resumeHoldBtn").hidden = holdBanner.resumeHidden;
    } else {
      $("holdBanner").hidden = true;
    }

    const bmBanner = $("battleMenuBanner");
    if (bmActive) {
      $("battleMenuBannerText").textContent = bm.detail ? String(bm.detail) : "Running Battle Menu routine…";
      bmBanner.hidden = false;
    } else {
      bmBanner.hidden = true;
    }
  }

  // Active Profile & Screen Strip (screen badge: header, the rest: profiles)
  renderActiveProfileStrip(profileInfo, data.run_flow);

  // Keep profile cards in sync when the Up next preview shifts. A change of active/queued/logged runs is refetched
  // by the store (store.js statusTriggers), which redraws the list when the profiles arrive.
  const storeSig = `${profileInfo.active_id || ""}|${profileInfo.queued_id || ""}|${(data.run_flow && data.run_flow.runs_logged) || 0}`;
  const nextProfileSig = `${storeSig}|${profileInfo.auto_continue !== false ? "1" : "0"}|${profileInfo.next_id || ""}|${profileInfo.next_source || ""}|${profileInfo.next_wait || ""}|${Object.keys(profileInfo.done || {}).join(",")}`;
  if (nextProfileSig !== lastProfileSig) {
    const changedIds = lastProfileSig.split("|").slice(0, 3).join("|") !== storeSig;
    lastProfileSig = nextProfileSig;
    if (!changedIds && curProfiles()) renderProfiles(curProfiles());
  }

  if (!panels.master.enabled) {
    // Master harvesting button
    const harvestBtn = $("harvestBtn");
    harvestBtn.className = "harvest-btn" + (running ? " on" : "");
    harvestBtn.setAttribute("aria-pressed", String(running));
    $("harvestLabel").textContent = running ? "Gem Harvesting: ON" : "Gem Harvesting: OFF";
    $("harvestBadge").textContent = running ? "RUNNING" : "STOPPED";

    // Collection mode switch
    $("modeHint").textContent = mode === "timer"
      ? "Periodic taps on fixed timer intervals"
      : "OCR & vision detection";
    for (const btn of $("modeSeg").querySelectorAll("button")) {
      const active = btn.dataset.mode === mode;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    }

    // Ad Gems row
    const ad = data.ad_gems || {};
    setToggle($("adToggleBtn"), Boolean(ad.enabled), "ad");
    $("adCount").textContent = String(ad.count ?? 0);
    $("adStatus").textContent = formatGemStatus(ad, mode);
    $("adTimerRow").hidden = mode !== "timer";
    syncTimerInput($("adTimerInput"), $("adTimerHuman"), ad.timer_interval_sec);

    // Floating Gems row
    const fg = data.floating_gems || {};
    setToggle($("floatingToggleBtn"), Boolean(fg.enabled), "floating");
    $("floatingCount").textContent = String(fg.count ?? 0);
    $("floatingStatus").textContent = formatGemStatus(fg, mode);
    $("floatingTimerRow").hidden = mode !== "timer";
    syncTimerInput($("floatingTimerInput"), $("floatingTimerHuman"), fg.timer_interval_sec);
  }

  if (!panels.flow.enabled) {
    // Run continuity & rules (left sidebar -> Advanced Flow & Guards)
    setToggle($("autoHomeBtn"), Boolean(flow.auto_home), "flow");
    setToggle($("autoRetryBtn"), Boolean(flow.auto_retry), "flow");
    setToggle($("autoBattleBtn"), Boolean(flow.auto_battle), "flow");
    setToggle($("autoResumeBtn"), Boolean(flow.auto_resume), "flow");
    setToggle($("finishStopBtn"), Boolean(rules.finish_and_stop), "amber");
    setToggle($("noStartBtn"), Boolean(rules.no_start_enabled), "amber");
    setToggle($("notifyDeathBtn"), Boolean(rules.notify_on_death), "flow");

    $("runsRestarted").textContent = String(flow.runs_restarted ?? 0);
    $("flowStatus").textContent = flow.status ? String(flow.status) : "off";

    syncInputValue($("expectedTierInput"), rules.expected_tier ?? 0);
    syncInputValue($("maxRunsInput"), rules.max_runs ?? 0);
    syncInputValue($("noStartFrom"), rules.no_start_from || "23:00");
    syncInputValue($("noStartUntil"), rules.no_start_until || "07:00");
    $("noStartTimesRow").hidden = !rules.no_start_enabled;
    syncInputValue($("freezeMinInput"), rules.freeze_timeout_min ?? 10);

    // Summary badge for collapsible Guards & Limits
    const activeGuards = [
      rules.finish_and_stop,
      rules.no_start_enabled,
      Number(rules.expected_tier || 0) > 0,
      Number(rules.max_runs || 0) > 0,
      Number(rules.freeze_timeout_min || 0) > 0,
    ].filter(Boolean).length;
    const advBadge = $("advancedFlowSummaryBadge");
    if (rules.finish_and_stop) {
      advBadge.textContent = "hold after run";
      advBadge.className = "flow-summary-badge amber";
    } else if (activeGuards > 0) {
      advBadge.textContent = `${activeGuards} set`;
      advBadge.className = "flow-summary-badge green";
    } else {
      advBadge.textContent = "default";
      advBadge.className = "flow-summary-badge";
    }
  }

  // Refetching on run/telemetry changes, and the scan / battle-menu finished toasts, are the store's
  // (store.js statusTriggers). Live inventory scan state (loadout) is rendered here.
  if (data.scan && typeof data.scan === "object") {
    renderScanState(data.scan);
  } else {
    renderScanState(null);
  }

  // Live Battle Menu routines (auto toggles + on-demand status)
  if (!panels.routines.enabled) {
    setToggle($("autoSyncHistoryBtn"), Boolean(routinesCfg.auto_sync_history), "flow");
    setToggle($("autoClaimDailyBtn"), Boolean(routinesCfg.auto_claim_daily), "flow");
    setToggle($("autoClaimGuildBtn"), Boolean(routinesCfg.auto_claim_guild), "flow");
    setToggle($("autoClaimEventBtn"), Boolean(routinesCfg.auto_claim_event), "flow");

    const nextAuto = (bm.next_auto_sec && typeof bm.next_auto_sec === "object") ? bm.next_auto_sec : {};
    const hCount = Number(bm.history_count || 0);
    const hNext = nextAuto.history;
    $("historyCount").textContent = String(hCount);
    if (routinesCfg.auto_sync_history) {
      $("historySyncMeta").textContent = (hNext !== null && hNext !== undefined)
        ? `in ${fmtCountdown(hNext)}`
        : "waiting";
    } else {
      $("historySyncMeta").textContent = "off";
    }

    const dNext = nextAuto.daily_quests;
    if (routinesCfg.auto_claim_daily) {
      $("dailyRoutineMeta").textContent = (dNext !== null && dNext !== undefined)
        ? `in ${fmtCountdown(dNext)}`
        : `waiting · ${routinesCfg.daily_interval_min || 30}m`;
    } else {
      $("dailyRoutineMeta").textContent = `off · ${routinesCfg.daily_interval_min || 30}m`;
    }

    const gNext = nextAuto.guild_rewards;
    if (routinesCfg.auto_claim_guild) {
      $("guildRoutineMeta").textContent = (gNext !== null && gNext !== undefined)
        ? `in ${fmtCountdown(gNext)}`
        : `waiting · ${routinesCfg.guild_interval_min || 60}m`;
    } else {
      $("guildRoutineMeta").textContent = `off · ${routinesCfg.guild_interval_min || 60}m`;
    }

    const eNext = nextAuto.event_missions;
    if (routinesCfg.auto_claim_event) {
      $("eventRoutineMeta").textContent = (eNext !== null && eNext !== undefined)
        ? `in ${fmtCountdown(eNext)}`
        : `waiting · ${routinesCfg.event_interval_min || 30}m`;
    } else {
      $("eventRoutineMeta").textContent = `off · ${routinesCfg.event_interval_min || 30}m`;
    }

    // Run buttons follow the server's per-context availability (battle-only routines grey out off-battle)
    const availability = (routinesCfg.availability && typeof routinesCfg.availability === "object") ? routinesCfg.availability : {};
    const scanBusy = Boolean(lastScanState && (lastScanState.running || lastScanState.queued));
    for (const [id, task] of [
      ["runHistoryBtn", "history"],
      ["runDailyBtn", "daily_quests"],
      ["runGuildBtn", "guild_rewards"],
      ["runEventBtn", "event_missions"],
      ["runCardsBtn", "cards"],
      ["runModulesBtn", "modules"],
    ]) {
      const avail = availability[task];
      const blocked = Boolean(avail && !avail.available);
      const btn = $(id);
      if (btn.dataset.baseTitle === undefined) btn.dataset.baseTitle = btn.title;
      btn.disabled = bmActive || blocked || ((task === "cards" || task === "modules") && (scanBusy || store.scanRequestBusy.peek()));
      btn.title = blocked ? String(avail.message || "") : btn.dataset.baseTitle;
    }
    // Inventory rows name the path the server will take from where the game is now
    for (const [metaId, task] of [["cardsSyncMeta", "cards"], ["modulesSyncMeta", "modules"]]) {
      const avail = availability[task] || {};
      $(metaId).textContent = scanBusy
        ? (lastScanState.running ? "scanning" : "scan queued")
        : avail.via === "scan" ? "Home scan" : avail.via === "battle_menu" ? "battle menu" : "menu or Home";
    }
  }
  updateLoadoutPrimaryBtn();

  renderActivity(data.recent);
}

// Re-render the current status (a rejected edit puts the field back to the server's value).
function rerender() {
  const current = curStatus();
  if (current) store.status.value = { ...current };
}

// POST through the store so a polled status cannot overwrite the reply while it is in flight.
function postJson(url, payload, toastLabel) {
  return store.post(url, payload, { success: toastLabel });
}

function updateHarvest(payload, toastLabel) {
  return postJson("/api/harvest", payload, toastLabel);
}

function updateRunRules(payload, toastLabel) {
  return postJson("/api/run-rules", payload, toastLabel);
}

function updateRoutines(payload, toastLabel) {
  return postJson("/api/routines", payload, toastLabel);
}

// --- Store wiring: the legacy renderers run from the store's signals -------------------------------------------

effect(() => {
  const data = store.status.value;
  if (data) untracked(() => render(data));
});

effect(() => {
  const online = store.online.value;
  if (panels.header.enabled) return;
  const conn = $("connPill");
  if (online) {
    conn.hidden = true;
  } else {
    setPill(conn, "Server Offline", "red");
    conn.hidden = false;
  }
});

effect(() => {
  const stamp = store.streamReload.value;
  if (stamp > 0 && !panels.stream.enabled) $("streamImg").src = "/api/stream.mjpg?t=" + stamp;
});

effect(() => {
  const data = store.profiles.value;
  const failed = store.profilesFailed.value;
  untracked(() => {
    if (data) renderProfiles(data);
    else if (failed) renderProfiles(null);
  });
});

effect(() => {
  const data = store.metrics.value;
  const failed = store.metricsFailed.value;
  untracked(() => {
    if (data) onMetrics(data);
    else if (failed) onMetrics(null);
  });
});

effect(() => {
  const data = store.runs.value;
  if (data) untracked(() => renderLedger(data));
});

effect(() => {
  const data = store.account.value;
  if (data) untracked(() => renderAccount(data));
});

effect(() => {
  renderToast(store.toast.value);
});

effect(() => {
  const busy = store.scanRequestBusy.value;
  untracked(() => renderScanRequestBusy(busy));
});

// Workspace tabs (History | Loadout | Telemetry). The tab buttons and #runsSidebar are shell.
effect(() => {
  const activeTab = store.sidebarTab.value;
  untracked(() => {
    if (!panels.history.enabled) $("tabRuns").hidden = activeTab !== "runs";
    // History grows with the page; Loadout and Telemetry keep the fixed-height panel and its own scroll
    $("runsSidebar").classList.toggle("workspace-auto", activeTab === "runs");
    if (!panels.loadout.enabled) $("tabLoadout").hidden = activeTab !== "loadout";
    if (!panels.telemetry.enabled && $("tabTelemetry")) {
      $("tabTelemetry").hidden = activeTab !== "telemetry";
    }
    for (const btn of $("sidebarTabs").querySelectorAll("button[data-tab]")) {
      const active = btn.dataset.tab === activeTab;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    }
  });
});

// Loadout inventory sub-tabs (Cards | Modules | Workshop | UWs). Skipped on the first run: the markup is the start state.
let subtabStarted = false;
effect(() => {
  const active = store.loadoutSubtab.value;
  if (!subtabStarted) {
    subtabStarted = true;
    return;
  }
  untracked(() => {
    if (panels.loadout.enabled) return;
    const map = {
      cards: "subtabCards",
      modules: "subtabModules",
      workshop: "subtabWorkshop",
      uws: "subtabUws",
    };
    for (const [key, id] of Object.entries(map)) {
      $(id).hidden = key !== active;
    }
    for (const btn of $("loadoutSubTabs").querySelectorAll("button[data-subtab]")) {
      const isAct = btn.dataset.subtab === active;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-selected", String(isAct));
    }
    updateLoadoutPrimaryBtn();
    if (curAccount()) {
      renderAccount(curAccount());
    } else {
      renderObserveMeta(null);
    }
  });
});

// The two drawers and their backdrop (shell) follow wikiOpen / profileDrawer; a new wikiRequest or a newly opened
// profileDrawer then fills the drawer. One effect, so showing always happens before filling (focus needs it).
let seenWikiSeq = 0;
let seenDrawer = null;
effect(() => {
  const wikiShown = store.wikiOpen.value;
  const request = store.wikiRequest.value;
  const drawer = store.profileDrawer.value;
  untracked(() => {
    $("wikiBackdrop").hidden = !(wikiShown || drawer);
    if (!panels.wiki.enabled) $("wikiDrawer").hidden = !wikiShown;
    if (!panels.profile_drawer.enabled) {
      $("profileDrawer").hidden = !drawer;
      if (!drawer) editingProfileId = null;
    }

    if (request && request.seq !== seenWikiSeq) {
      seenWikiSeq = request.seq;
      if (!panels.wiki.enabled) loadWikiRequest(request.query);
    }
    if (drawer && drawer !== seenDrawer && !panels.profile_drawer.enabled) {
      const list = curProfiles() && Array.isArray(curProfiles().profiles) ? curProfiles().profiles : [];
      populateProfileDrawer(drawer === "new" ? null : list.find((p) => p.id === drawer) || null);
    }
    seenDrawer = drawer;
  });
});

// --- Bindings: shell first, then each panel's own (skipped when that panel is migrated) ----------------------

$("sidebarTabs").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-tab]");
  if (btn) store.selectSidebarTab(btn.dataset.tab);
});

$("wikiBackdrop").addEventListener("click", store.closeAllDrawers);
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") {
    if (store.profileDrawer.peek() || store.wikiOpen.peek()) {
      store.closeAllDrawers();
    }
  }
});

function bindCommitInput(inputEl, handler) {
  inputEl.addEventListener("change", handler);
  inputEl.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      inputEl.blur();
    }
  });
}

function bindTimerInput(inputEl, humanEl, key) {
  inputEl.addEventListener("input", () => {
    const v = Number(inputEl.value);
    humanEl.textContent = (Number.isFinite(v) && v > 0) ? fmtDuration(v) : "";
  });

  const commit = () => {
    const val = Number(inputEl.value);
    if (!Number.isFinite(val) || val <= 0) {
      if (curStatus() && curStatus()[key]) {
        const prev = Math.round(Number(curStatus()[key].timer_interval_sec || 0));
        inputEl.value = prev > 0 ? String(prev) : "";
        humanEl.textContent = fmtDuration(prev);
      }
      showToast("Enter a positive number of seconds", true);
      return;
    }
    updateHarvest({ [key]: { timer_interval_sec: val } }, "Timer updated");
  };

  bindCommitInput(inputEl, commit);
}

// Header
if (!panels.header.enabled) {
  $("openWikiBtn").addEventListener("click", () => store.openWiki(""));
}

// Alerts
if (!panels.alerts.enabled) {
  $("cancelBattleMenuBtn").addEventListener("click", () => {
    postJson("/api/routines", { action: "cancel" }, "Battle Menu routine cancelled");
  });
  $("cancelSetupTestBtn").addEventListener("click", () => {
    postJson("/api/setup-test", { action: "cancel" }, "Setup test cancelled");
  });
  $("resumeHoldBtn").addEventListener("click", () => {
    const reason = curStatus() && curStatus().run_flow && curStatus().run_flow.hold_reason;
    if (reason === "finish_and_stop") {
      updateRunRules({ finish_and_stop: false }, "Resuming auto-restart");
    } else if (reason === "max_runs") {
      updateRunRules({ action: "reset_run_count" }, "Counter reset — resuming");
    } else if (reason === "tier_mismatch") {
      updateRunRules({ expected_tier: 0 }, "Expected tier cleared");
    }
  });
}

// Stream
if (!panels.stream.enabled) {
  $("liveTierBtn").addEventListener("click", () => {
    const t = $("liveTierBtn").dataset.tier;
    if (t) store.openWiki(`tier:${t}`);
  });
}

// Master (harvesting)
if (!panels.master.enabled) {
  $("harvestBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().running);
    updateHarvest({ running: next });
  });

  $("modeSeg").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-mode]");
    if (!btn) return;
    const mode = btn.dataset.mode;
    if (curStatus() && curStatus().mode === mode) return;
    updateHarvest({ mode });
  });

  $("adToggleBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().ad_gems && curStatus().ad_gems.enabled);
    updateHarvest({ ad_gems: { enabled: next } });
  });

  $("floatingToggleBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().floating_gems && curStatus().floating_gems.enabled);
    updateHarvest({ floating_gems: { enabled: next } });
  });

  bindTimerInput($("adTimerInput"), $("adTimerHuman"), "ad_gems");
  bindTimerInput($("floatingTimerInput"), $("floatingTimerHuman"), "floating_gems");
}

// Routines
if (!panels.routines.enabled) {
  $("runHistoryBtn").addEventListener("click", () => store.runRoutine("history", "Battle History sync"));
  $("runDailyBtn").addEventListener("click", () => store.runRoutine("daily_quests", "Daily Quests check"));
  $("runGuildBtn").addEventListener("click", () => store.runRoutine("guild_rewards", "Guild Rewards check"));
  $("runEventBtn").addEventListener("click", () => store.runRoutine("event_missions", "Event Missions check"));
  $("runCardsBtn").addEventListener("click", () => store.requestInventorySync("cards"));
  $("runModulesBtn").addEventListener("click", () => store.requestInventorySync("modules"));
  $("autoSyncHistoryBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().routines && curStatus().routines.auto_sync_history);
    updateRoutines({ auto_sync_history: next }, next ? "Auto Sync History ON" : "Auto Sync History OFF");
  });
  $("autoClaimDailyBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().routines && curStatus().routines.auto_claim_daily);
    updateRoutines({ auto_claim_daily: next }, next ? "Auto Claim Daily Quests ON" : "Auto Claim Daily Quests OFF");
  });
  $("autoClaimGuildBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().routines && curStatus().routines.auto_claim_guild);
    updateRoutines({ auto_claim_guild: next }, next ? "Auto Claim Guild Rewards ON" : "Auto Claim Guild Rewards OFF");
  });
  $("autoClaimEventBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().routines && curStatus().routines.auto_claim_event);
    updateRoutines({ auto_claim_event: next }, next ? "Auto Claim Event Missions ON" : "Auto Claim Event Missions OFF");
  });
}

// Profiles
if (!panels.profiles.enabled) {
  $("newProfileBtn").addEventListener("click", () => store.openProfileDrawer(null));
  $("cancelQueuedBtn").addEventListener("click", () => {
    const qid = $("cancelQueuedBtn").dataset.profileId
      || (curStatus() && curStatus().profile && curStatus().profile.queued_id);
    if (qid) activateProfile(qid, "cancel", "");
  });
  $("autoContinueBtn").addEventListener("click", () => {
    const cur = !(curStatus() && curStatus().profile && curStatus().profile.auto_continue === false);
    updateProfileSlot(!cur);
  });
}

// Profile drawer
if (!panels.profile_drawer.enabled) {
  $("closeProfileDrawerBtn").addEventListener("click", store.closeProfileDrawer);
  $("profileForm").addEventListener("submit", saveProfileForm);
  $("resetProfileStatsBtn").addEventListener("click", resetEditingProfileStats);
  $("deleteProfileBtn").addEventListener("click", deleteEditingProfile);

  $("profEnabledBtn").addEventListener("click", () => {
    const next = $("profEnabledBtn").getAttribute("aria-pressed") !== "true";
    setToggle($("profEnabledBtn"), next, "flow");
  });

  $("profQuietEnabledBtn").addEventListener("click", () => {
    const next = $("profQuietEnabledBtn").getAttribute("aria-pressed") !== "true";
    setToggle($("profQuietEnabledBtn"), next, "amber");
    syncProfileDrawerVisibility();
  });

  $("profTierMode").addEventListener("change", syncProfileDrawerVisibility);

  $("profPriority").addEventListener("input", () => {
    priorityTouched = true;
  });

  $("profKind").addEventListener("change", () => {
    const kind = $("profKind").value;
    if (!priorityTouched) {
      $("profPriority").value = String(DEFAULT_PRIORITIES[kind] || 10);
    }
    if (!editingProfileId) {
      if (kind === "tournament") {
        $("profTierMode").value = "ignore";
      } else if (kind === "push") {
        $("profTierMode").value = "highest_unlocked";
      } else {
        $("profTierMode").value = "current";
      }
      syncProfileDrawerVisibility();
    }
  });
}

// Flow
if (!panels.flow.enabled) {
  try {
    if (localStorage.getItem("tp_advanced_flow_open") === "1") {
      $("advancedFlowDetails").open = true;
    }
  } catch (_) {
    // ignore
  }

  $("advancedFlowDetails").addEventListener("toggle", () => {
    try {
      localStorage.setItem("tp_advanced_flow_open", $("advancedFlowDetails").open ? "1" : "0");
    } catch (_) {
      // ignore
    }
  });

  $("autoHomeBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_flow && curStatus().run_flow.auto_home);
    updateRunRules({ run_flow: { auto_home: next } });
  });

  $("autoRetryBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_flow && curStatus().run_flow.auto_retry);
    updateRunRules({ run_flow: { auto_retry: next } });
  });

  $("autoBattleBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_flow && curStatus().run_flow.auto_battle);
    updateRunRules({ run_flow: { auto_battle: next } });
  });

  $("autoResumeBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_flow && curStatus().run_flow.auto_resume);
    updateRunRules({ run_flow: { auto_resume: next } });
  });

  $("resetRunsBtn").addEventListener("click", () => {
    updateRunRules({ action: "reset_run_count" }, "Run counter reset");
  });

  $("finishStopBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_rules && curStatus().run_rules.finish_and_stop);
    updateRunRules({ finish_and_stop: next }, next ? "Will hold at Home after this run" : "Hold cleared");
  });

  $("noStartBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_rules && curStatus().run_rules.no_start_enabled);
    updateRunRules({ no_start_enabled: next });
  });

  $("notifyDeathBtn").addEventListener("click", () => {
    const next = !(curStatus() && curStatus().run_rules && curStatus().run_rules.notify_on_death);
    updateRunRules({ notify_on_death: next });
  });

  bindCommitInput($("expectedTierInput"), () => {
    const val = parseInt($("expectedTierInput").value, 10);
    if (!Number.isInteger(val) || val < 0 || val > 24) {
      showToast("Expected tier must be 0–24", true);
      rerender();
      return;
    }
    updateRunRules({ expected_tier: val }, val === 0 ? "Expected tier: any" : `Expected tier: T${val}`);
  });

  bindCommitInput($("maxRunsInput"), () => {
    const val = parseInt($("maxRunsInput").value, 10);
    if (!Number.isInteger(val) || val < 0 || val > 9999) {
      showToast("Max runs must be 0–9999", true);
      rerender();
      return;
    }
    updateRunRules({ max_runs: val }, val === 0 ? "Max runs: unlimited" : `Max runs: ${val}`);
  });

  bindCommitInput($("freezeMinInput"), () => {
    const val = parseInt($("freezeMinInput").value, 10);
    if (!Number.isInteger(val) || val < 0 || val > 180) {
      showToast("Freeze alert must be 0–180 min", true);
      rerender();
      return;
    }
    updateRunRules({ freeze_timeout_min: val }, val === 0 ? "Freeze alert off" : `Freeze alert: ${val}m`);
  });

  bindCommitInput($("noStartFrom"), () => {
    const val = $("noStartFrom").value;
    if (val) updateRunRules({ no_start_from: val }, "Quiet window updated");
  });

  bindCommitInput($("noStartUntil"), () => {
    const val = $("noStartUntil").value;
    if (val) updateRunRules({ no_start_until: val }, "Quiet window updated");
  });
}

// History
if (!panels.history.enabled) {
  $("ledgerMoreBtn").addEventListener("click", () => {
    const firstNew = Math.min(ledgerShown, (lastRunsPayload && lastRunsPayload.runs || []).length);
    ledgerShown += LEDGER_STEP;
    if (lastRunsPayload) renderLedger(lastRunsPayload);
    if ($("ledgerMoreBtn").hidden) {
      // The button vanished with the last batch: keep keyboard focus on the first newly revealed run
      const item = $("runLedgerList").children[firstNew];
      if (item) {
        item.tabIndex = -1;
        item.focus();
      }
    }
  });
}

// Loadout
if (!panels.loadout.enabled) {
  $("loadoutSubTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-subtab]");
    if (btn) store.selectLoadoutSubtab(btn.dataset.subtab);
  });
  $("loadoutPrimaryBtn").addEventListener("click", triggerLoadoutPrimaryAction);
  $("cancelScanBtn").addEventListener("click", cancelInventoryScan);
  $("resetAccountBtn").addEventListener("click", resetAccount);
  $("loadoutOwnerFilter").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-filter]");
    if (!btn) return;
    const next = btn.dataset.filter;
    if (next !== "all" && next !== "owned" && next !== "missing") return;
    loadoutOwnerFilter = next;
    for (const b of $("loadoutOwnerFilter").querySelectorAll("button[data-filter]")) {
      const active = b.dataset.filter === loadoutOwnerFilter;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    }
    if (curAccount()) renderAccount(curAccount());
  });
}

// Telemetry
if (!panels.telemetry.enabled) {
  $("metricsScopeToggle").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-scope]");
    if (!btn) return;
    metricsScope = btn.dataset.scope === "session" ? "session" : "all_time";
    for (const b of $("metricsScopeToggle").querySelectorAll("button[data-scope]")) {
      const active = b.dataset.scope === metricsScope;
      b.classList.toggle("active", active);
      b.setAttribute("aria-pressed", String(active));
    }
    if (curMetrics()) renderMetrics(curMetrics());
  });
}

// Wiki
if (!panels.wiki.enabled) {
  $("closeWikiBtn").addEventListener("click", store.closeWiki);
  $("wikiRefreshBtn").addEventListener("click", () => {
    if (activeWikiQuery) loadWikiEntry(activeWikiQuery, true);
  });
  $("wikiSearchInput").addEventListener("input", () => {
    searchWikiIndex($("wikiSearchInput").value.trim(), activeWikiCategory);
  });
  $("wikiSearchInput").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      const q = $("wikiSearchInput").value.trim();
      if (q) loadWikiEntry(q);
    }
  });
  $("wikiCats").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-cat]");
    if (!btn) return;
    activeWikiCategory = btn.dataset.cat || "";
    for (const b of $("wikiCats").querySelectorAll("button[data-cat]")) {
      b.classList.toggle("active", b === btn);
    }
    searchWikiIndex($("wikiSearchInput").value.trim(), activeWikiCategory);
  });
}

// --- Boot ------------------------------------------------------------------------------------------------------

// The classic script leaked its helpers as globals, and tests/ui/test_primitives.py compares ui.js against them.
// A module no longer does, so the few helpers the tests (and a console user) call are published explicitly.
Object.assign(window, {
  setPill, setToggle, makeProfileBadge, showToast,
  fmtDuration, fmtCountdown, fmtTime, fmtRunWhen, fmtInt, fmtRate,
});

// Migrated panels replace their legacy markup and mount themselves; every other panel stays as rendered above.
for (const { name, module } of panelList) {
  if (!module.enabled) continue;
  try {
    const el = document.querySelector(`[data-panel="${name}"]`);
    if (!el) throw new Error(`no [data-panel="${name}"] element`);
    el.replaceChildren();
    module.mount(el);
  } catch (err) {
    console.error(`panel ${name} failed to mount`, err);
  }
}

store.startPolling();
