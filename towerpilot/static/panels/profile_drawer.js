// Keep the draft local to one opening. The dashboard can refresh run data without replacing typed values.
import { render } from "preact";
import { useLayoutEffect, useRef, useState } from "preact/hooks";
import { effect } from "@preact/signals";
import { html, Icon, ToggleBtn } from "../ui.js";
import { deleteJson, postJson } from "../api.js";
import {
  NEW_PROFILE, profileDrawer, profiles, status, closeProfileDrawer, mutate, pollNow, refetchProfiles, showToast,
} from "../store.js";

export const enabled = true;

const DEFAULT_PRIORITIES = { farm: 10, push: 20, tournament: 30 };
const DEFAULT_TIERS = { farm: "current", push: "highest_unlocked", tournament: "ignore" };
const WINDOWS = [
  { key: "window", id: "profWindow", label: "Start window", hint: "Only start runs during these hours.", from: "08:00", until: "20:00" },
  { key: "quiet_window", id: "profQuiet", label: "Quiet hours", hint: "Block new starts. Current runs continue.", from: "23:00", until: "07:00" },
];

function initialForm(profile) {
  const kind = profile?.kind || "farm";
  const tier = profile?.tier;
  return {
    name: profile?.name || "",
    kind,
    priority: String(profile?.priority ?? DEFAULT_PRIORITIES[kind]),
    enabled: profile ? profile.enabled : true,
    tierMode: kind === "tournament" ? "ignore" : tier?.mode === "ignore" ? "current" : tier?.mode || DEFAULT_TIERS[kind],
    tierValue: String(tier?.value || 1),
    cards: profile?.presets?.cards || "",
    modules: profile?.presets?.modules || "",
    maxRuns: String(profile?.max_runs ?? 0),
    then: profile?.then || "",
    ...Object.fromEntries(WINDOWS.map(({ key, from, until }) => [key, profile?.[key] || { enabled: false, from, until }])),
  };
}

function Preset({ id, label, count, value, onChange }) {
  return html`
    <div>
      <label for=${id}>${label}</label>
      <select id=${id} value=${value} onChange=${onChange}>
        <option value="">Keep current</option>
        ${Array.from({ length: count }, (_, i) => html`<option key=${i} value=${"Preset " + (i + 1)}>Preset ${i + 1}</option>`)}
      </select>
    </div>
  `;
}

function TimeWindow({ spec, value, update }) {
  const { id, label, hint } = spec;
  return html`
    <div>
      <div class="editor-row">
        <div>
          <label for=${id + "EnabledBtn"}>${label}</label>
          <p>${hint}</p>
        </div>
        <${ToggleBtn} id=${id + "EnabledBtn"} variant="amber" on=${value.enabled} aria-label=${label}
          aria-expanded=${String(value.enabled)} aria-controls=${id + "TimesRow"} onClick=${() => update({ enabled: !value.enabled })} />
      </div>
      <div id=${id + "TimesRow"} class="editor-grid editor-times" hidden=${!value.enabled}>
        ${["from", "until"].map((part) => {
          const text = part === "from" ? "From" : "Until";
          const inputId = id + text;
          return html`
            <div key=${part}>
              <label for=${inputId}>${text}${part === "until" && value.until && value.until < value.from && html` <span>next day</span>`}</label>
              <input id=${inputId} type="time" aria-label=${label + " " + part} value=${value[part]}
                disabled=${!value.enabled} required onInput=${(e) => update({ [part]: e.currentTarget.value })} />
            </div>
          `;
        })}
      </div>
    </div>
  `;
}

function RunStats({ runtime, onReset }) {
  const last = runtime.last_result;
  const result = [last?.tier != null ? "T" + last.tier : "", last?.wave != null ? "W" + last.wave : ""].filter(Boolean).join(" ");
  return html`
    <section id="profRuntimeInfo" class="editor-stats" aria-label="Profile stats">
      <div class="editor-row">
        <h3><${Icon} name="activity" size=${16} />Run history</h3>
        <button type="button" class="editor-link" id="resetProfileStatsBtn" onClick=${onReset}>Reset stats</button>
      </div>
      <dl>
        <div><dt>Completed</dt><dd>${runtime.runs_completed ?? 0} ${runtime.runs_completed === 1 ? "run" : "runs"}</dd></div>
        <div><dt>Last run</dt><dd>${result || "—"}</dd></div>
        ${runtime.baseline_highest_wave != null && html`<div><dt>Baseline</dt><dd>W${runtime.baseline_highest_wave}</dd></div>`}
        ${runtime.last_tourney_cycle && html`<div><dt>Last cycle</dt><dd>${runtime.last_tourney_cycle}</dd></div>`}
      </dl>
    </section>
  `;
}

function DrawerForm({ drawer }) {
  // A keyed form captures the initial Auto Tournament setting until the editor closes.
  const editingId = drawer && drawer !== NEW_PROFILE ? drawer : null;
  const [original] = useState(() => editingId ? profiles.peek()?.profiles.find((p) => p.id === editingId) : null);
  const isEdit = Boolean(editingId);
  const [form, setForm] = useState(() => initialForm(original));
  const [busy, setBusy] = useState(false);
  const [confirm, setConfirm] = useState(null);
  const priorityTouched = useRef(isEdit);
  const nameInput = useRef(null);
  const confirmDialog = useRef(null);
  const store = profiles.value;
  const list = store?.profiles || [];
  const profile = isEdit && list.find((p) => p.id === editingId);
  const info = isEdit ? status.value?.profile : null;
  const active = isEdit && editingId === (info?.active_id || store?.active_id);
  const queued = isEdit && editingId === (info ? info.queued_id : store?.queued_id);
  const canDelete = profile && !active && editingId !== store?.active_id && list.length > 1;
  const tournament = form.kind === "tournament";
  const selectionLabel = tournament ? "Automatic entry for this profile" : "Automatic selection";
  const push = form.kind === "push";
  const canFinish = push || Number(form.maxRuns) > 0;
  const fixed = form.tierMode === "fixed";
  const completed = profile?.runtime?.runs_completed ?? 0;
  const limitReached = Number(form.maxRuns) > 0 && completed >= Number(form.maxRuns);

  useLayoutEffect(() => {
    if (drawer) nameInput.current.focus();
  }, []);

  useLayoutEffect(() => {
    if (confirm) confirmDialog.current.showModal();
  }, [confirm]);

  const set = (patch) => setForm((prev) => ({ ...prev, ...patch }));
  const field = (key) => (e) => set({ [key]: e.currentTarget.value });
  const changeKind = (e) => {
    const kind = e.currentTarget.value;
    const patch = { kind };
    if (!priorityTouched.current) patch.priority = String(DEFAULT_PRIORITIES[kind]);
    if (kind === "tournament" || tournament || (!isEdit && form.tierMode === DEFAULT_TIERS[form.kind])) {
      patch.tierMode = DEFAULT_TIERS[kind];
    }
    set(patch);
  };

  const submit = async (action, payload) => {
    if (busy || (action === "delete" && !canDelete)) return;
    const url = "/api/profiles/" + encodeURIComponent(editingId);
    const success = action === "delete" ? "Profile deleted" : action === "reset" ? "Profile stats reset"
      : isEdit ? "Profile saved" : "Profile created";
    setBusy(true);
    const result = await mutate(async () => {
      if (action === "delete") return deleteJson(url);
      if (action === "reset") return postJson(url + "/reset");
      return postJson("/api/profiles", payload);
    }, { apply: "none", success, failure: "Profile update failed" });
    setBusy(false);
    if (!result) return;
    if (result.store) profiles.value = result.store;
    else refetchProfiles();
    // A response may arrive after Escape and a subsequent opening.
    if (action !== "reset" && nameInput.current?.isConnected) closeProfileDrawer();
    pollNow();
  };

  const save = (e) => {
    e.preventDefault();
    if (busy || confirm || (isEdit && !profile)) return;
    const inputs = e.currentTarget.elements;
    const reject = (id, message) => {
      showToast(message, true);
      inputs[id].focus();
    };
    const name = form.name.trim();
    if (!name || name.length > 40) return reject("profName", "Name must be 1–40 characters");
    if (!inputs.profPriority.validity.valid) return reject("profPriority", "Priority must be 1–100");
    if (fixed && !inputs.profTierValue.validity.valid) return reject("profTierValue", "Fixed tier must be 1–24");
    if (!inputs.profMaxRuns.validity.valid) return reject("profMaxRuns", "Max runs must be 0–9999");

    const payload = {
      name, kind: form.kind, enabled: form.enabled, priority: Number(form.priority),
      tier: { mode: form.tierMode, value: fixed ? Number(form.tierValue) : 0 },
      presets: { cards: form.cards || null, modules: form.modules || null },
      max_runs: Number(form.maxRuns),
      then: form.then || null,
    };
    for (const { key, id, label, from, until } of WINDOWS) {
      const w = form[key];
      if (w.enabled) {
        if (!w.from || !w.until) return reject(id + (!w.from ? "From" : "Until"), label + " needs both times");
        if (w.from === w.until) return reject(id + "Until", label + " needs different start and end times");
      }
      if (key === "quiet_window" || w.enabled || original?.[key]) {
        payload[key] = { enabled: w.enabled, from: w.from || from, until: w.until || until };
      }
    }
    if (isEdit) payload.id = editingId;
    // Auto Tournament may have changed since opening. Leave an untouched switch to the server.
    if (original?.kind === "tournament" && form.enabled === original.enabled) delete payload.enabled;
    submit("save", payload);
  };

  return html`
    <header class="editor-row editor-heading">
      <h2 id="profileDrawerTitle">${isEdit ? "Edit Profile" : "New Profile"}</h2>
      ${active && html`<span class="editor-state">Active</span>`}
      ${queued && html`<span class="editor-state queued">Up next</span>`}
      <button id="closeProfileDrawerBtn" class="icon-btn" type="button" aria-label="Close profile editor" onClick=${closeProfileDrawer}>×</button>
    </header>
    <form id="profileForm" class="profile-form" novalidate=${true} onSubmit=${save}>
      <fieldset class="profile-form-body" disabled=${busy}>
        ${isEdit && !profile && html`<p class="editor-warning" role="alert">This profile is no longer available.</p>`}
        <section>
          <div class="editor-grid editor-identity">
            <div>
              <label for="profName">Profile name</label>
              <input id="profName" ref=${nameInput} type="text" maxlength="40" required placeholder="Name your profile" autocomplete="off" value=${form.name} onInput=${field("name")} />
            </div>
            <div>
              <label for="profKind">Run type</label>
              <select id="profKind" value=${form.kind} onChange=${changeKind}>
                <option value="farm">Farm</option>
                <option value="push">Tier Push</option>
                <option value="tournament">Tournament</option>
              </select>
            </div>
          </div>
          <div class="editor-row">
            <div>
              <label for="profEnabledBtn">${selectionLabel}</label>
              <p>${tournament ? "Automatic entry uses one ticket per tournament." : active
                ? "The active profile can still repeat when this is off." : "Allow the scheduler to select this profile."}</p>
            </div>
            <${ToggleBtn} id="profEnabledBtn" variant="flow" aria-label=${selectionLabel}
              on=${form.enabled} onClick=${() => set({ enabled: !form.enabled })} />
          </div>
        </section>

        <section>
          <h3><${Icon} name="layers" size=${16} />Run setup</h3>
          ${tournament ? html`<p>The tournament bracket sets the tier.</p>` : html`
            <div class=${fixed ? "editor-grid" : ""}>
              <div>
                <label for="profTierMode">Tier</label>
                <select id="profTierMode" value=${form.tierMode} onChange=${field("tierMode")}>
                  <option value="current">Current tier</option>
                  <option value="fixed">Fixed tier</option>
                  <option value="highest_unlocked">Highest unlocked</option>
                </select>
              </div>
              ${fixed && html`
                <div id="profTierValueRow">
                  <label for="profTierValue">Tier number <span>1–24</span></label>
                  <input id="profTierValue" type="number" min="1" max="24" required inputmode="numeric" value=${form.tierValue} onInput=${field("tierValue")} />
                </div>`}
            </div>`}
          <div class="editor-grid">
            <${Preset} id="profCardsPreset" label="Card preset" count=${5} value=${form.cards} onChange=${field("cards")} />
            <${Preset} id="profModulesPreset" label="Module preset" count=${2} value=${form.modules} onChange=${field("modules")} />
          </div>
        </section>

        <section>
          <h3><${Icon} name="flag" size=${16} />Scheduling</h3>
          <div class="editor-grid">
            <div>
              <label for="profPriority">Priority <span>1–100</span></label>
              <input id="profPriority" type="number" min="1" max="100" required inputmode="numeric" value=${form.priority}
                onInput=${(e) => { priorityTouched.current = true; set({ priority: e.currentTarget.value }); }} />
              <p>${tournament ? "Ranks tournament profiles" : "Higher numbers go first"}</p>
            </div>
            <div>
              <label for="profMaxRuns">Max runs</label>
              <input id="profMaxRuns" type="number" min="0" max="9999" required inputmode="numeric" value=${form.maxRuns} onInput=${field("maxRuns")} />
              <p>0 means unlimited</p>
            </div>
          </div>
          ${profile?.runtime?.goal_done
            ? html`<p class="editor-warning" role="status">Goal completed. Reset stats to clear the goal and run count.</p>`
            : limitReached && html`<p class="editor-warning" role="status">Limit reached. Raise it or reset stats to allow another run.</p>`}
          ${(canFinish || form.then) && html`
            <div>
              <label for="profThen">Next profile</label>
              <select id="profThen" value=${form.then} onChange=${field("then")}>
                <option value="">Let the scheduler decide</option>
                ${list.filter((p) => p.id !== editingId).map((p) => html`<option key=${p.id} value=${p.id}>${p.name}</option>`)}
              </select>
              <p>${push ? "After a new personal best or the run limit." : canFinish ? "After the run limit." : "Set a run limit to use this choice."}</p>
            </div>`}
        </section>

        <section>
          <h3><${Icon} name="clock" size=${16} />Start times <span>Local time</span></h3>
          ${WINDOWS.map((spec) => html`
            <${TimeWindow} key=${spec.key} spec=${spec} value=${form[spec.key]}
              update=${(patch) => set({ [spec.key]: { ...form[spec.key], ...patch } })} />`)}
        </section>
        ${profile?.runtime && html`<${RunStats} runtime=${profile.runtime} onReset=${() => setConfirm("reset")} />`}
      </fieldset>

      <footer class="editor-row editor-footer">
        ${canDelete && html`<button type="button" class="editor-link" id="deleteProfileBtn" disabled=${busy} onClick=${() => setConfirm("delete")}>Delete</button>`}
        <button type="button" class="editor-cancel" onClick=${closeProfileDrawer}>Cancel</button>
        <button id="saveProfileBtn" type="submit" disabled=${busy || (isEdit && !profile)}>${isEdit ? "Save changes" : "Create profile"}</button>
      </footer>
    </form>

    ${confirm && html`
      <dialog ref=${confirmDialog} class="editor-confirm" aria-labelledby="confirmTitle"
        onKeyDown=${(e) => e.stopPropagation()} onClose=${() => setConfirm(null)}>
        <h3 id="confirmTitle">${confirm === "reset" ? "Reset stats for" : "Delete"} ${original?.name}?</h3>
        <p>${confirm === "reset"
          ? "This clears completed runs, the last result and the wave baseline. The run limit starts over."
          : "This removes the profile, its stats and any links to it from other profiles."}</p>
        <div class="editor-row">
          <button type="button" class="editor-cancel" onClick=${() => confirmDialog.current.close()}>Cancel</button>
          <button type="button" id="confirmProfileAction" disabled=${confirm === "delete" && !canDelete} onClick=${() => {
            confirmDialog.current.close();
            submit(confirm);
          }}>${confirm === "reset" ? "Reset stats" : "Delete profile"}</button>
        </div>
      </dialog>`}
  `;
}

function ProfileDrawer() {
  const drawer = profileDrawer.value;
  return html`<${DrawerForm} key=${drawer} drawer=${drawer} />`;
}

export function mount(el) {
  const main = document.querySelector("main");
  let opener;
  effect(() => {
    const open = Boolean(profileDrawer.value);
    if (open && el.hidden) opener = document.activeElement;
    el.hidden = !open;
    main.inert = open;
    if (!open) opener?.focus({ preventScroll: true });
  });
  render(html`<${ProfileDrawer} />`, el);
}
