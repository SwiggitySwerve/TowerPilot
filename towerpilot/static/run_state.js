// One presentation of the run state, shared by the header pill, the alerts hold banner and the run-state controls.
// Pure: no import, no DOM, no fetch. It describes the state and names requests; the caller sends them.
// Every request named here is one the dashboard already sends or an app.py allowlist already accepts.

// The sidebar state pill. Precedence: a nav hold, then Frozen (an alarm outranks the outlook), then the outlook's
// "no battle starts", then Active / Finishing, else Paused / Passive.
function pillFor(data) {
  const battle = data.battle || {};
  const flow = data.run_flow || {};
  const rules = data.run_rules || {};
  const outlook = data.run_outlook || {};
  const running = Boolean(data.running);
  const anyFlow = [flow.auto_home, flow.auto_retry, flow.auto_battle, flow.auto_resume].some(Boolean);
  if (Boolean(flow.holding)) return { text: "Holding", tone: "amber", title: "" };
  if (battle.frozen) return { text: "Frozen", tone: "red", title: "" };
  if (running && anyFlow && outlook.will_start === false) {
    // The server says no battle starts after this run: never show Active.
    if (battle.live) return { text: "Finishing", tone: "amber", title: String(outlook.text || "") };
    return { text: "Holding", tone: "amber", title: "" };
  }
  if (running && anyFlow) {
    return rules.finish_and_stop ? { text: "Finishing", tone: "amber", title: "" } : { text: "Active", tone: "green", title: "" };
  }
  return { text: anyFlow ? "Paused" : "Passive", tone: "", title: "" };
}

const runRules = (body, toast) => ({ url: "/api/run-rules", body, toast });
const FLOW_FIXES = {
  flow_off: ["Turn on Run Flow", { run_flow: { auto_home: true, auto_battle: true } }],
  auto_battle_off: ["Turn on Auto Re-Battle", { run_flow: { auto_battle: true } }],
  auto_home_off: ["Turn on End Stats → Home", { run_flow: { auto_home: true } }],
  auto_resume_off: ["Turn on Crash Auto-Resume", { run_flow: { auto_resume: true } }],
};

function holdFix(reason) {
  if (reason === "finish_and_stop") return runRules({ finish_and_stop: false }, "Resuming auto-restart");
  if (reason === "max_runs") return runRules({ action: "reset_run_count" }, "Counter reset — resuming");
  if (reason === "tier_mismatch") return runRules({ expected_tier: 0 }, "Expected tier cleared");
  return null;
}

function fixFor(kind, data) {
  const flow = data.run_flow || {};
  const outlook = data.run_outlook || {};
  if (kind === "hold") {
    const req = holdFix(flow.hold_reason);
    return req ? { label: "Resume", request: { url: req.url, body: req.body }, toast: req.toast } : null;
  }
  if (kind === "off") {
    return { label: "Turn on Gem Harvesting", request: { url: "/api/harvest", body: { running: true } }, toast: "Gem Harvesting on" };
  }
  if (kind !== "blocked") return null;
  const code = outlook.code;
  if (FLOW_FIXES[code]) {
    const [label, body] = FLOW_FIXES[code];
    return { label, request: { url: "/api/run-rules", body }, toast: label };
  }
  if (code !== "next_hold") return null;
  const held = (data.profile || {}).next_hold;
  if (held === "max_runs") {
    return { label: "Reset run count", request: { url: "/api/run-rules", body: { action: "reset_run_count" } }, toast: "Counter reset" };
  }
  if (held === "tier_mismatch") {
    return { label: "Clear expected tier", request: { url: "/api/run-rules", body: { expected_tier: 0 } }, toast: "Expected tier cleared" };
  }
  if (held === "auto_continue_off") {
    return { label: "Turn on Auto-Continue", request: { url: "/api/profile-slot", body: { auto_continue: true } }, toast: "Auto-Continue on" };
  }
  return null;
}

// Where a finish-and-stop hold leaves the game: nav taps HOME on GAME STATS only with End Stats → Home on.
const stopPlace = (flow) => (flow.auto_home ? "parks on Home" : "holds on GAME STATS");

function lineFor(data) {
  const flow = data.run_flow || {};
  const rules = data.run_rules || {};
  const outlook = data.run_outlook || {};
  const text = String(outlook.text || "");
  if (!data.running) return { kind: "off", tone: "", text };
  if (flow.holding) return { kind: "hold", tone: "amber", text: flow.status ? String(flow.status) : "Holding at Home" };
  if (rules.finish_and_stop) return { kind: "stopping", tone: "amber", text: `Stops after this run: ${stopPlace(flow)}` };
  if (outlook.will_start === false) return { kind: "blocked", tone: "amber", text };
  if (outlook.will_start === true) return { kind: "ok", tone: "", text };
  return { kind: "unknown", tone: "", text };
}

export function presentRunState(status) {
  const data = status || {};
  const flow = data.run_flow || {};
  const rules = data.run_rules || {};
  const on = Boolean((flow.auto_home && flow.auto_battle) || flow.auto_retry);
  const armed = Boolean(rules.finish_and_stop);
  const line = lineFor(data);
  return {
    pill: pillFor(data),
    line,
    keepRunning: {
      on,
      request: on
        ? { url: "/api/run-rules", body: { run_flow: { auto_battle: false, auto_retry: false } } }
        : { url: "/api/run-rules", body: { run_flow: { auto_home: true, auto_battle: true } } },
    },
    stopAfter: {
      armed,
      label: armed ? "Keep going" : "Stop after this run",
      request: { url: "/api/run-rules", body: { finish_and_stop: !armed } },
      toast: armed ? "Hold cleared" : flow.auto_home ? "Will hold at Home after this run" : "Will hold on GAME STATS after this run",
    },
    fix: fixFor(line.kind, data),
  };
}
