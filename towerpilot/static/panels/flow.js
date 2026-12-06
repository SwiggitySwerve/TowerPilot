// Run Flow and Guards card: four compact flow toggles with instant hover tooltips, plus the collapsed Guards & Limits
// section (Finish Run & Hold, Death Toast, expected tier, max runs, freeze alert, Quiet Window). Every write goes
// through store.post (POST /api/run-rules). Before the first status arrives the card shows the initial static markup
// (Death Toast ON, empty fields, "off" badge).
import { render } from "preact";
import { useEffect, useRef } from "preact/hooks";
import { status, post } from "../store.js";
import { html, ToggleBtn, MiniBtn, CommitInput } from "../ui.js";

export const enabled = true;

const OPEN_KEY = "tp_advanced_flow_open";

function InfoIcon() {
  return html`<svg class="ui-svg" width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" /></svg>`;
}

function updateRunRules(payload, success) {
  return post("/api/run-rules", payload, { success });
}

// Toggle row for a run_flow key (body {run_flow: {key: next}}) or a run_rules key (body {key: next}).
function flipFlow(key) {
  const cur = status.peek();
  updateRunRules({ run_flow: { [key]: !(cur && cur.run_flow && cur.run_flow[key]) } });
}

function flipRule(key, successFor) {
  const cur = status.peek();
  const next = !(cur && cur.run_rules && cur.run_rules[key]);
  updateRunRules({ [key]: next }, successFor ? successFor(next) : undefined);
}

function FlowToggleRow({ id, name, hint, flowKey, on, children }) {
  return html`
    <div class="rule-row compact-toggle-row flow-toggle-row">
      <div class="compact-toggle-label flow-toggle-label">
        <span class="gem-dot flow" aria-hidden="true"></span>
        <span class="rule-name">${name}</span>
        <span class="tip-trigger has-tip tip-left" data-tip=${hint} aria-label=${hint} tabindex="0">
          <${InfoIcon} />
        </span>
        ${children}
      </div>
      <${ToggleBtn} id=${id} variant="flow" on=${on} onClick=${() => flipFlow(flowKey)} />
    </div>
  `;
}

function GuardToggleRow({ id, name, hint, variant, ruleKey, on, successFor, pristine }) {
  // pristine: the static markup before the first status, where Death Toast reads ON without the "on" class.
  const toggle = pristine
    ? html`<button id=${id} type="button" class=${`toggle-btn ${variant}`} aria-pressed="true" onClick=${() => flipRule(ruleKey, successFor)}>ON</button>`
    : html`<${ToggleBtn} id=${id} variant=${variant} on=${on} onClick=${() => flipRule(ruleKey, successFor)} />`;
  return html`
    <div class="rule-row compact-toggle-row">
      <div class="compact-toggle-label">
        <span class="rule-name">${name}</span>
        <span class="tip-trigger has-tip tip-left" data-tip=${hint} aria-label=${hint} tabindex="0">
          <${InfoIcon} />
        </span>
      </div>
      ${toggle}
    </div>
  `;
}

function IntField({ id, label, hint, value, min, max, field, message, successFor }) {
  return html`
    <div class="rule-field-row flow-field-row">
      <label for=${id}>${label} <span class="hint">${hint}</span></label>
      <${CommitInput}
        id=${id}
        class="compact-input num"
        type="number"
        min=${min}
        max=${max}
        step="1"
        inputmode="numeric"
        value=${value}
        invalidMessage=${message}
        onCommit=${(val) => updateRunRules({ [field]: val }, successFor(val))}
      />
    </div>
  `;
}

function TimeField({ id, value, field }) {
  return html`
    <${CommitInput}
      id=${id}
      class="compact-input time"
      type="time"
      value=${value}
      parse=${(raw) => raw}
      valid=${(val) => Boolean(val)}
      onCommit=${(val) => updateRunRules({ [field]: val }, "Quiet window updated")}
    />
  `;
}

function Flow() {
  const data = status.value;
  const loaded = Boolean(data);
  const flow = (data && data.run_flow) || {};
  const rules = (data && data.run_rules) || {};

  // The open state is the user's: it is never passed as a prop, so a re-render leaves it alone, and it is kept in
  // localStorage like the legacy card (which may be unavailable).
  const details = useRef(null);
  useEffect(() => {
    const el = details.current;
    if (!el) return undefined;
    try {
      if (localStorage.getItem(OPEN_KEY) === "1") el.open = true;
    } catch (_) {
      // ignore
    }
    const saveOpen = () => {
      try {
        localStorage.setItem(OPEN_KEY, el.open ? "1" : "0");
      } catch (_) {
        // ignore
      }
    };
    el.addEventListener("toggle", saveOpen);
    return () => el.removeEventListener("toggle", saveOpen);
  }, []);

  let badgeText = "off";
  let badgeClass = "flow-summary-badge";
  if (loaded) {
    const activeGuards = [
      rules.finish_and_stop,
      rules.no_start_enabled,
      Number(rules.expected_tier || 0) > 0,
      Number(rules.max_runs || 0) > 0,
      Number(rules.freeze_timeout_min || 0) > 0,
    ].filter(Boolean).length;
    if (rules.finish_and_stop) {
      badgeText = "hold after run";
      badgeClass += " amber";
    } else if (activeGuards > 0) {
      badgeText = `${activeGuards} set`;
      badgeClass += " green";
    } else {
      badgeText = "default";
    }
  }

  const tier = loaded ? (rules.expected_tier ?? 0) : "";
  const maxRuns = loaded ? (rules.max_runs ?? 0) : "";
  const freeze = loaded ? (rules.freeze_timeout_min ?? 10) : "";
  const from = loaded ? rules.no_start_from || "23:00" : "";
  const until = loaded ? rules.no_start_until || "07:00" : "";

  return html`
    <div class="card-header">
      <span class="title">Run Flow</span>
      <span id="flowStatus" class="gem-status">${flow.status ? String(flow.status) : "off"}</span>
    </div>
    <div class="sidebar-section flow-core-section">
      <div class="flow-core-grid">
        <${FlowToggleRow} id="autoHomeBtn" name="End Stats → Home" hint="Exit Game Stats modal back to Home" flowKey="auto_home" on=${Boolean(flow.auto_home)} />
        <${FlowToggleRow} id="autoRetryBtn" name="Direct Retry" hint="Tap RETRY directly on Game Stats" flowKey="auto_retry" on=${Boolean(flow.auto_retry)} />
        <${FlowToggleRow} id="autoBattleBtn" name="Auto Re-Battle" hint="Tap BATTLE on main menu to restart" flowKey="auto_battle" on=${Boolean(flow.auto_battle)}>
          <span id="runsRestarted" class="gem-count has-tip" data-tip="Runs restarted this session" aria-label="Runs restarted this session" tabindex="0">${String(flow.runs_restarted ?? 0)}</span>
          <${MiniBtn} id="resetRunsBtn" className="flow-reset-btn has-tip" data-tip="Reset session run counter" aria-label="Reset session run counter" onClick=${() => updateRunRules({ action: "reset_run_count" }, "Run counter reset")}>Reset<//>
        <//>
        <${FlowToggleRow} id="autoResumeBtn" name="Crash Auto-Resume" hint="Tap RESUME if interrupted mid-run" flowKey="auto_resume" on=${Boolean(flow.auto_resume)} />
      </div>
    </div>

    <details id="advancedFlowDetails" class="sidebar-section flow-details" ref=${details}>
      <summary class="section-heading flow-summary">
        <span class="flow-summary-left">
          <span class="flow-caret" aria-hidden="true">▸</span>
          <span>Guards & Limits</span>
        </span>
        <span id="advancedFlowSummaryBadge" class=${badgeClass}>${badgeText}</span>
      </summary>

      <div class="flow-details-body flow-details-grid">
        <${GuardToggleRow}
          id="finishStopBtn"
          name="Finish Run & Hold"
          hint="Park at Home after this run"
          variant="amber"
          ruleKey="finish_and_stop"
          on=${Boolean(rules.finish_and_stop)}
          successFor=${(next) => (next ? "Will hold at Home after this run" : "Hold cleared")}
        />
        <${GuardToggleRow}
          id="notifyDeathBtn"
          name="Death Toast"
          hint="Tray alert with run summary"
          variant="flow"
          ruleKey="notify_on_death"
          on=${Boolean(rules.notify_on_death)}
          pristine=${!loaded}
        />
        <${IntField}
          id="expectedTierInput"
          label="Expected tier"
          hint="(0 = any)"
          value=${tier}
          min=${0}
          max=${24}
          field="expected_tier"
          message="Expected tier must be 0–24"
          successFor=${(val) => (val === 0 ? "Expected tier: any" : `Expected tier: T${val}`)}
        />
        <${IntField}
          id="maxRunsInput"
          label="Max runs"
          hint="(0 = unlimited)"
          value=${maxRuns}
          min=${0}
          max=${9999}
          field="max_runs"
          message="Max runs must be 0–9999"
          successFor=${(val) => (val === 0 ? "Max runs: unlimited" : `Max runs: ${val}`)}
        />
        <${IntField}
          id="freezeMinInput"
          label="Freeze alert"
          hint="(min, 0 = off)"
          value=${freeze}
          min=${0}
          max=${180}
          field="freeze_timeout_min"
          message="Freeze alert must be 0–180 min"
          successFor=${(val) => (val === 0 ? "Freeze alert off" : `Freeze alert: ${val}m`)}
        />
        <${GuardToggleRow}
          id="noStartBtn"
          name="Quiet Window"
          hint="Don’t start new runs during hours"
          variant="amber"
          ruleKey="no_start_enabled"
          on=${Boolean(rules.no_start_enabled)}
        />
        <div id="noStartTimesRow" class="time-window-row flow-span-all" hidden=${!rules.no_start_enabled}>
          <label for="noStartFrom">From</label>
          <${TimeField} id="noStartFrom" value=${from} field="no_start_from" />
          <label for="noStartUntil">Until</label>
          <${TimeField} id="noStartUntil" value=${until} field="no_start_until" />
        </div>
      </div>
    </details>
  `;
}

export function mount(el) {
  render(html`<${Flow} />`, el);
}
