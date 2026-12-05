// Profile editor drawer panel: aside#profileDrawer. Same element tree, ids and classes as the legacy drawer (app.js
// populateProfileDrawer / saveProfileForm / resetEditingProfileStats / deleteEditingProfile). The root's hidden
// attribute follows the store's profileDrawer signal; Escape and the backdrop are shell and stay in app.js.
// The form is local component state, initialised when the drawer opens, so a status poll never touches a typed value.
import { render } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, MiniBtn, ToggleBtn } from "../ui.js";
import { deleteJson, postJson } from "../api.js";
import {
  profileDrawer,
  profiles,
  closeProfileDrawer,
  mutate,
  pollNow,
  refetchProfiles,
  showToast,
} from "../store.js";

export const enabled = true;

const DASH = "–";
const DEFAULT_PRIORITIES = { farm: 10, push: 20, tournament: 30 };

function profileList() {
  const data = profiles.peek();
  return data && Array.isArray(data.profiles) ? data.profiles : [];
}

// Everything the drawer shows for one opening: legacy populateProfileDrawer's inputs, read once.
function buildSession(drawer) {
  const list = profileList();
  const profile = drawer && drawer !== "new" ? list.find((p) => p.id === drawer) || null : null;
  return { profile, list, opened: Boolean(drawer) };
}

function initialForm(profile) {
  const kind = (profile && profile.kind) || "farm";
  const tier = (profile && profile.tier) || {};
  const presets = (profile && profile.presets) || {};
  const qw = (profile && profile.quiet_window) || {};
  return {
    name: (profile && profile.name) || "",
    kind,
    priority: String(
      profile && profile.priority !== undefined && profile.priority !== null
        ? profile.priority
        : DEFAULT_PRIORITIES[kind] || 10,
    ),
    enabled: profile ? Boolean(profile.enabled) : true,
    tierMode: tier.mode || (kind === "tournament" ? "ignore" : "current"),
    tierValue: String(tier.value && Number(tier.value) >= 1 ? tier.value : 1),
    cards: presets.cards || "",
    modules: presets.modules || "",
    maxRuns: String(profile && profile.max_runs !== undefined ? profile.max_runs : 0),
    then: (profile && profile.then) || "",
    quietEnabled: Boolean(qw.enabled),
    quietFrom: qw.from || "23:00",
    quietUntil: qw.until || "07:00",
  };
}

function runtimeText(profile) {
  if (!profile || !profile.runtime) return null;
  const rt = profile.runtime;
  const bits = [`Completed: ${rt.runs_completed ?? 0}r`];
  if (rt.baseline_highest_wave !== null && rt.baseline_highest_wave !== undefined) {
    bits.push(`Baseline W${rt.baseline_highest_wave}`);
  }
  if (rt.last_tourney_cycle) bits.push(`Last cycle: ${rt.last_tourney_cycle}`);
  return bits.join(" · ");
}

function DrawerForm({ session }) {
  const { profile, list } = session;
  const isEdit = Boolean(profile && profile.id);
  const editingId = isEdit ? profile.id : null;
  const [form, setForm] = useState(() => initialForm(profile));
  const [runtime, setRuntime] = useState(() => runtimeText(isEdit ? profile : null));
  const [saving, setSaving] = useState(false);
  const priorityTouched = useRef(isEdit);
  const refs = { name: useRef(null), priority: useRef(null), tierValue: useRef(null), maxRuns: useRef(null) };

  useLayoutEffect(() => {
    if (session.opened && refs.name.current) refs.name.current.focus();
  }, []);

  const set = (patch) => setForm((prev) => ({ ...prev, ...patch }));
  const reject = (message, ref) => {
    showToast(message, true);
    if (ref.current) ref.current.focus();
  };
  const applyStore = (data) => {
    if (data && data.store) profiles.value = data.store;
    else refetchProfiles();
  };

  const save = async (e) => {
    e.preventDefault();
    const name = form.name.trim();
    if (!name || name.length > 40) return reject(`Name must be 1${DASH}40 characters`, refs.name);

    const priority = parseInt(form.priority, 10);
    if (!Number.isInteger(priority) || priority < 1 || priority > 100) {
      return reject(`Priority must be 1${DASH}100`, refs.priority);
    }

    let tierValue = 0;
    if (form.tierMode === "fixed") {
      tierValue = parseInt(form.tierValue, 10);
      if (!Number.isInteger(tierValue) || tierValue < 1 || tierValue > 24) {
        return reject(`Fixed tier must be 1${DASH}24`, refs.tierValue);
      }
    }

    const maxRuns = parseInt(form.maxRuns || "0", 10);
    if (!Number.isInteger(maxRuns) || maxRuns < 0 || maxRuns > 9999) {
      return reject(`Max runs must be 0${DASH}9999`, refs.maxRuns);
    }

    const payload = {
      name,
      kind: form.kind,
      enabled: form.enabled,
      priority,
      tier: { mode: form.tierMode, value: tierValue },
      presets: { cards: form.cards || null, modules: form.modules || null },
      max_runs: maxRuns,
      quiet_window: {
        enabled: form.quietEnabled,
        from: form.quietFrom || "23:00",
        until: form.quietUntil || "07:00",
      },
      then: form.then || null,
    };
    if (editingId) payload.id = editingId;
    // A tournament profile's `enabled` belongs to the Auto Tournament switch: an edit sends it only when changed here,
    // so a drawer opened before the switch moved never saves the old value back (the server keeps the stored one)
    if (isEdit && profile.kind === "tournament" && form.enabled === Boolean(profile.enabled)) delete payload.enabled;

    setSaving(true);
    try {
      const data = await mutate(
        async () => {
          const result = await postJson("/api/profiles", payload);
          applyStore(result);
          closeProfileDrawer();
          return result;
        },
        { apply: "none", success: isEdit ? "Profile saved" : "Profile created", failure: "Failed to save profile" },
      );
      if (data !== undefined) pollNow();
    } finally {
      setSaving(false);
    }
  };

  const resetStats = async () => {
    if (!editingId) return;
    await mutate(
      async () => {
        const data = await postJson(`/api/profiles/${encodeURIComponent(editingId)}/reset`);
        if (data.store) profiles.value = data.store;
        if (data.profile) setRuntime(runtimeText(data.profile));
        return data;
      },
      { apply: "none", success: "Profile stats reset", failure: "Reset stats failed" },
    );
  };

  const remove = async () => {
    if (!editingId || list.length <= 1) return;
    const data = await mutate(
      async () => {
        const result = await deleteJson(`/api/profiles/${encodeURIComponent(editingId)}`);
        applyStore(result);
        closeProfileDrawer();
        return result;
      },
      { apply: "none", success: "Profile deleted", failure: "Delete failed" },
    );
    if (data !== undefined) pollNow();
  };

  const changeKind = (e) => {
    const kind = e.currentTarget.value;
    const patch = { kind };
    if (!priorityTouched.current) patch.priority = String(DEFAULT_PRIORITIES[kind] || 10);
    if (!editingId) patch.tierMode = kind === "tournament" ? "ignore" : kind === "push" ? "highest_unlocked" : "current";
    set(patch);
  };

  return html`
    <div class="card-header">
      <div class="header-left">
        <span id="profileDrawerTitle" class="title">${isEdit ? "Edit Profile" : "New Profile"}</span>
        <span id="profileDrawerIdBadge" class="version" hidden=${!isEdit}>${isEdit ? profile.id : ""}</span>
      </div>
      <div class="sidebar-header-actions">
        <button id="closeProfileDrawerBtn" class="icon-btn" type="button" title="Close Profile Editor" onClick=${closeProfileDrawer}>×</button>
      </div>
    </div>

    <form id="profileForm" class="profile-form" novalidate=${""} onSubmit=${save}>
      <div class="profile-form-body">
        <div class="rule-field-row stacked">
          <label for="profName">Name</label>
          <input id="profName" ref=${refs.name} class="compact-input text" type="text" maxlength="40" required=${true} placeholder="e.g. T9 eHP Farm" autocomplete="off" value=${form.name} onInput=${(e) => set({ name: e.currentTarget.value })} />
        </div>

        <div class="drawer-two-col">
          <div class="rule-field-row stacked">
            <label for="profKind">Kind</label>
            <select id="profKind" class="compact-input select" value=${form.kind} onChange=${changeKind}>
              <option value="farm">Farm</option>
              <option value="push">Tier Push</option>
              <option value="tournament">Tournament</option>
            </select>
          </div>
          <div class="rule-field-row stacked">
            <label for="profPriority">Priority <span class="hint">(1–100)</span></label>
            <input id="profPriority" ref=${refs.priority} class="compact-input num full" type="number" min="1" max="100" step="1" inputmode="numeric" value=${form.priority} onInput=${(e) => {
              priorityTouched.current = true;
              set({ priority: e.currentTarget.value });
            }} />
          </div>
        </div>

        <div class="rule-row drawer-toggle-row">
          <div class="rule-info">
            <div class="rule-name">Enabled</div>
            <div class="gem-status">Let the scheduler cut in with this profile</div>
          </div>
          <${ToggleBtn} id="profEnabledBtn" variant="flow" on=${form.enabled} onClick=${() => set({ enabled: !form.enabled })} />
        </div>

        <div class="drawer-divider"></div>

        <div class="rule-field-row stacked">
          <label for="profTierMode">Tier Mode</label>
          <select id="profTierMode" class="compact-input select" value=${form.tierMode} onChange=${(e) => set({ tierMode: e.currentTarget.value })}>
            <option value="current">Current Tier</option>
            <option value="fixed">Fixed Tier</option>
            <option value="highest_unlocked">Highest Unlocked</option>
            <option value="ignore">Ignore (Tournament)</option>
          </select>
        </div>

        <div id="profTierValueRow" class="rule-field-row" hidden=${form.tierMode !== "fixed"}>
          <label for="profTierValue">Fixed Tier <span class="hint">(1–24)</span></label>
          <input id="profTierValue" ref=${refs.tierValue} class="compact-input num" type="number" min="1" max="24" step="1" inputmode="numeric" value=${form.tierValue} onInput=${(e) => set({ tierValue: e.currentTarget.value })} />
        </div>

        <div class="drawer-two-col">
          <div class="rule-field-row stacked">
            <label for="profCardsPreset">Card Preset</label>
            <select id="profCardsPreset" class="compact-input select" value=${form.cards} onChange=${(e) => set({ cards: e.currentTarget.value })}>
              <option value="">None</option>
              <option value="Preset 1">Preset 1</option>
              <option value="Preset 2">Preset 2</option>
              <option value="Preset 3">Preset 3</option>
              <option value="Preset 4">Preset 4</option>
              <option value="Preset 5">Preset 5</option>
            </select>
          </div>
          <div class="rule-field-row stacked">
            <label for="profModulesPreset">Module Preset</label>
            <select id="profModulesPreset" class="compact-input select" value=${form.modules} onChange=${(e) => set({ modules: e.currentTarget.value })}>
              <option value="">None</option>
              <option value="Preset 1">Preset 1</option>
              <option value="Preset 2">Preset 2</option>
            </select>
          </div>
        </div>

        <div class="drawer-divider"></div>

        <div class="drawer-two-col">
          <div class="rule-field-row stacked">
            <label for="profMaxRuns">Max Runs <span class="hint">(0 = ∞)</span></label>
            <input id="profMaxRuns" ref=${refs.maxRuns} class="compact-input num full" type="number" min="0" max="9999" step="1" inputmode="numeric" value=${form.maxRuns} onInput=${(e) => set({ maxRuns: e.currentTarget.value })} />
          </div>
          <div class="rule-field-row stacked">
            <label for="profThen">Fallback Profile</label>
            <select id="profThen" class="compact-input select" value=${form.then} onChange=${(e) => set({ then: e.currentTarget.value })}>
              <option value="">None</option>
              ${list.filter((p) => !(editingId && p.id === editingId)).map((p) => html`<option key=${p.id} value=${p.id}>${p.name || p.id}</option>`)}
            </select>
          </div>
        </div>

        <div class="rule-row drawer-toggle-row">
          <div class="rule-info">
            <div class="rule-name">Quiet Window</div>
            <div class="gem-status">Skip starting this profile during hours</div>
          </div>
          <${ToggleBtn} id="profQuietEnabledBtn" variant="amber" on=${form.quietEnabled} onClick=${() => set({ quietEnabled: !form.quietEnabled })} />
        </div>

        <div id="profQuietTimesRow" class="time-window-row" hidden=${!form.quietEnabled}>
          <label for="profQuietFrom">From</label>
          <input id="profQuietFrom" class="compact-input time" type="time" value=${form.quietFrom} onInput=${(e) => set({ quietFrom: e.currentTarget.value })} />
          <label for="profQuietUntil">Until</label>
          <input id="profQuietUntil" class="compact-input time" type="time" value=${form.quietUntil} onInput=${(e) => set({ quietUntil: e.currentTarget.value })} />
        </div>

        <div id="profRuntimeInfo" class="runtime-info-box" hidden=${runtime === null}>${runtime === null ? "" : runtime}</div>
      </div>

      <div class="drawer-footer">
        <div class="drawer-footer-left">
          <${MiniBtn} id="resetProfileStatsBtn" tone="amber" hidden=${!isEdit} onClick=${resetStats}>Reset Stats<//>
          <${MiniBtn} id="deleteProfileBtn" tone="red" hidden=${!isEdit || list.length <= 1} onClick=${remove}>Delete<//>
        </div>
        <button id="saveProfileBtn" class="primary-btn drawer-save-btn" type="submit" disabled=${saving}>Save</button>
      </div>
    </form>
  `;
}

// A new session (the drawer opening, or switching to another profile) remounts the form, which re-initialises it.
function ProfileDrawer() {
  const drawer = profileDrawer.value;
  const state = useRef({ seen: null, nonce: 0, session: buildSession(null) });
  const s = state.current;
  if (!drawer) {
    s.seen = null;
  } else if (drawer !== s.seen) {
    s.seen = drawer;
    s.nonce += 1;
    s.session = buildSession(drawer);
  }
  return html`<${DrawerForm} key=${s.nonce} session=${s.session} />`;
}

export function mount(el) {
  effect(() => {
    el.hidden = !profileDrawer.value;
  });
  render(html`<${ProfileDrawer} />`, el);
}
