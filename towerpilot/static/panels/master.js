// Automation Controls card: the Gem Harvesting master switch, the Collection Mode segment, and the Ad Gems and
// Floating Gems rows. Every write goes through store.post (POST /api/harvest) and nothing is shown before the server
// has said so.
import { render } from "preact";
import { useState } from "preact/hooks";
import { status, post } from "../store.js";
import { html, ToggleBtn, CommitInput, fmtDuration } from "../ui.js";

export const enabled = true;

function InfoIcon() {
  return html`<svg class="ui-svg" width="12" height="12" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="8" r="5.7" /><path d="M8 7.3v3.2" /><circle cx="8" cy="5.1" r="0.6" fill="currentColor" stroke="none" /></svg>`;
}

function updateHarvest(payload, success) {
  return post("/api/harvest", payload, { success });
}

// Legacy formatGemStatus: "<status> · next in <t>" only in timer mode for an enabled gem with a countdown.
function gemStatus(gem, mode) {
  const base = gem && gem.status ? String(gem.status) : "idle";
  if (mode === "timer" && gem && gem.enabled && gem.next_timer_sec !== null && gem.next_timer_sec !== undefined) {
    return `${base} · next in ${fmtDuration(gem.next_timer_sec)}`;
  }
  return base;
}

const finitePositive = (val) => Number.isFinite(val) && val > 0;

// One gem row. `field` is the /api/harvest key (ad_gems | floating_gems), `prefix` the id prefix (ad | floating).
function GemRow({ gem, mode, name, prefix, field, tip }) {
  // The human text follows the field while it is being typed (legacy "input" listener), else the server's interval.
  const [typed, setTyped] = useState(null);
  const interval = gem.timer_interval_sec;
  const hasInterval = interval !== null && interval !== undefined && Number.isFinite(Number(interval));
  const rounded = hasInterval ? Math.round(Number(interval)) : null;
  const human = typed !== null ? typed : hasInterval ? fmtDuration(rounded) : "";
  const onInput = (e) => {
    const v = Number(e.currentTarget.value);
    setTyped(Number.isFinite(v) && v > 0 ? fmtDuration(v) : "");
  };
  const valid = (val) => {
    const ok = finitePositive(val);
    if (!ok) setTyped(null);
    return ok;
  };
  const onCommit = async (val) => {
    try {
      await updateHarvest({ [field]: { timer_interval_sec: val } }, "Timer updated");
    } finally {
      setTyped(null);
    }
  };
  const toggle = () => {
    const cur = status.peek();
    const next = !(cur && cur[field] && cur[field].enabled);
    updateHarvest({ [field]: { enabled: next } });
  };
  return html`
    <div class="gem-row master-gem-row">
      <div class="gem-top compact-toggle-row">
        <div class="gem-info">
          <div class="gem-name-line">
            <span class=${"gem-dot " + prefix} aria-hidden="true"></span>
            <span class="gem-name">${name}</span>
            <span class="tip-trigger has-tip tip-left" data-tip=${tip} aria-label=${tip} tabindex="0">
              <${InfoIcon} />
            </span>
            <span id=${prefix + "Count"} class="gem-count has-tip" data-tip="Collected this session" aria-label="Collected this session" tabindex="0">${String(gem.count ?? 0)}</span>
          </div>
          <div id=${prefix + "Status"} class="gem-status">${gemStatus(gem, mode)}</div>
        </div>
        <${ToggleBtn} id=${prefix + "ToggleBtn"} variant=${prefix} on=${Boolean(gem.enabled)} onClick=${toggle} />
      </div>
      <div id=${prefix + "TimerRow"} class="timer-row" hidden=${mode !== "timer"}>
        <label for=${prefix + "TimerInput"}>Interval</label>
        <${CommitInput}
          id=${prefix + "TimerInput"}
          class="timer-input"
          type="number"
          min="5"
          max="86400"
          step="1"
          inputmode="numeric"
          value=${hasInterval ? rounded : ""}
          parse=${Number}
          valid=${valid}
          invalidMessage="Enter a positive number of seconds"
          onInput=${onInput}
          onCommit=${onCommit}
        />
        <span class="timer-unit">sec</span>
        <span id=${prefix + "TimerHuman"} class="timer-human">${human}</span>
      </div>
    </div>
  `;
}

function Master() {
  const data = status.value || {};
  const running = Boolean(data.running);
  const mode = data.mode === "timer" ? "timer" : "ocr";
  const setMode = (next) => {
    const cur = status.peek();
    if (cur && cur.mode === next) return;
    updateHarvest({ mode: next });
  };
  const harvest = () => {
    const cur = status.peek();
    updateHarvest({ running: !(cur && cur.running) });
  };
  const modeBtn = (value, text) => html`
    <button type="button" data-mode=${value} aria-pressed=${String(mode === value)} class=${mode === value ? "active" : ""} onClick=${() => setMode(value)}>${text}</button>
  `;
  return html`
    <button id="harvestBtn" class=${"harvest-btn" + (running ? " on" : "")} type="button" aria-pressed=${String(running)} onClick=${harvest}>
      <span class="harvest-left">
        <span class="power-dot" aria-hidden="true"></span>
        <span id="harvestLabel" class="harvest-label">${running ? "Gem Harvesting: ON" : "Gem Harvesting: OFF"}</span>
      </span>
      <span id="harvestBadge" class="harvest-badge">${running ? "RUNNING" : "STOPPED"}</span>
    </button>
    <div class="mode-strip" aria-label="Collection Mode">
      <div class="mode-title">
        <strong>Collection Mode</strong>
        <span id="modeHint">${mode === "timer" ? "Periodic taps on fixed timer intervals" : "OCR & vision detection"}</span>
      </div>
      <div id="modeSeg" class="seg" role="group" aria-label="Collection Mode">
        ${modeBtn("ocr", "OCR")}
        ${modeBtn("timer", "Timer")}
      </div>
    </div>
    <div class="gem-list automation-list" aria-label="Automation Routines">
      <${GemRow} gem=${data.ad_gems || {}} mode=${mode} name="Ad Gems" prefix="ad" field="ad_gems" tip="Taps the 5-gem ad button when visible" />
      <${GemRow} gem=${data.floating_gems || {}} mode=${mode} name="Floating Gems" prefix="floating" field="floating_gems" tip="Taps floating gems drifting around the tower" />
    </div>
  `;
}

export function mount(el) {
  render(html`<${Master} />`, el);
}
