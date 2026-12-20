// Dashboard store: the shared signals, the single 1 s status poll and the refetch triggers.
// Reproduces app.js pollStatus / render's refetch logic; panels read signals and call the helpers below.
import { signal, effect, batch } from "@preact/signals";
import { getJson, postJson } from "./api.js";

export const status = signal(null);
export const profiles = signal(null);
export const metrics = signal(null);
export const runs = signal(null);
export const account = signal(null);
export const online = signal(true);
export const profilesFailed = signal(false); // /api/profiles failed and nothing is loaded yet ("Profiles unavailable.")
export const metricsFailed = signal(false); // same for /api/metrics ("Telemetry unavailable.")
export const streamReload = signal(0); // Date.now() of the last offline -> online recovery; the stream img appends it as ?t=

// Cross-panel UI state
export const toast = signal(null); // { message, isError, seq }
export const sidebarTab = signal("runs"); // runs | loadout | telemetry
export const loadoutSubtab = signal("cards"); // cards | modules | workshop | uws
export const wikiRequest = signal(null); // { query, seq }: the wiki panel loads query when seq changes
export const wikiOpen = signal(false);
export const NEW_PROFILE = "+new"; // Outside the profile ID alphabet. A profile named New has ID "new".
export const profileDrawer = signal(null); // profile ID, NEW_PROFILE or null
export const scanRequestBusy = signal(false); // an inventory sync request is being sent (routines + loadout panels)

// The inventory scan state. The status feed (and the scan mutations, which write into it) owns it; an account
// response only seeds it before any status has carried a scan, so a slow account reply cannot roll it back.
export const scan = signal(null);

effect(() => {
  const s = status.value;
  if (s && s.scan && typeof s.scan === "object") scan.value = s.scan;
});
effect(() => {
  const a = account.value;
  const s = status.peek();
  if (s && s.scan && typeof s.scan === "object") return;
  if (a && a.scan && typeof a.scan === "object") scan.value = a.scan;
});

const POLL_MS = 1000;
const METRICS_STALE_MS = 10000;

let inFlight = 0;
let seq = 0;

// ---- helpers shared by panels ----------------------------------------------------------------------------------

export function showToast(message, isError = false) {
  seq += 1;
  toast.value = { message: String(message), isError: Boolean(isError), seq };
}

// The drawer helpers batch their writes so an effect watching several of these signals runs once, on the final state.
export function openWiki(query = "") {
  batch(() => {
    profileDrawer.value = null;
    seq += 1;
    wikiRequest.value = { query, seq };
    wikiOpen.value = true;
  });
}

export function closeWiki() {
  wikiOpen.value = false;
}

export function closeAllDrawers() {
  batch(() => {
    wikiOpen.value = false;
    profileDrawer.value = null;
  });
}

export function openProfileDrawer(idOrNew) {
  batch(() => {
    wikiOpen.value = false;
    profileDrawer.value = idOrNew || NEW_PROFILE;
  });
}

export function closeProfileDrawer() {
  profileDrawer.value = null;
}

export function selectSidebarTab(tab) {
  const next = tab === "loadout" || tab === "telemetry" ? tab : "runs";
  if (sidebarTab.peek() === next) {
    // The signal does not change, so the effect would not fire; the legacy click refetched anyway.
    if (next === "loadout") refetchAccount();
    if (next === "telemetry") refetchMetrics();
    return;
  }
  sidebarTab.value = next;
}

export function selectLoadoutSubtab(sub) {
  loadoutSubtab.value = ["cards", "modules", "workshop", "uws"].includes(sub) ? sub : "cards";
}

// ---- refetch ---------------------------------------------------------------------------------------------------

let lastMetricsFetchTs = 0;

async function refetch(url, target, failed) {
  try {
    target.value = await getJson(url);
    if (failed) failed.value = false;
  } catch (_) {
    // non-fatal: the previous value stays; with none yet the panel can show its "unavailable" line
    if (failed && target.peek() == null) failed.value = true;
  }
}

export function refetchProfiles() {
  return refetch("/api/profiles", profiles, profilesFailed);
}

export function refetchMetrics() {
  lastMetricsFetchTs = Date.now();
  return refetch("/api/metrics", metrics, metricsFailed);
}

export function refetchRuns() {
  return refetch("/api/runs", runs);
}

export function refetchAccount() {
  return refetch("/api/account", account);
}

// ---- mutations -------------------------------------------------------------------------------------------------

// Wraps a POST. While any mutation is in flight a polled status is not applied, so a slow poll cannot overwrite the
// state the POST returned. apply: "auto" applies data.status ?? data (legacy postJson); "status" applies data.status
// only when present (legacy runBattleMenuRoutine); "none" applies nothing.
export async function mutate(fn, { apply = "auto", success, failure = "Update failed" } = {}) {
  inFlight += 1;
  try {
    const data = await fn();
    if (apply === "auto") applyStatus(data && data.status ? data.status : data);
    else if (apply === "status" && data && data.status) applyStatus(data.status);
    const message = typeof success === "function" ? success(data) : success;
    if (message) showToast(message);
    return data;
  } catch (err) {
    showToast((err && err.message) || failure, true);
    const current = status.peek();
    if (current) status.value = { ...current }; // legacy re-rendered lastStatus, resetting any edited field
    return undefined;
  } finally {
    inFlight = Math.max(0, inFlight - 1);
  }
}

export function post(url, body, options) {
  return mutate(() => postJson(url, body), options);
}

// The collector checks the screen on its next tick. Acknowledging the request doesn't verify recovery.
export function unstick({ idleOnly = false } = {}) {
  return post("/api/unstick", idleOnly ? { idle_only: true } : {}, { apply: "none", success: (data) => {
    const actions = data?.unstick?.actions || [];
    return "Unstick requested. " + (actions.length ? actions.join("; ") : "Checking the screen.");
  } });
}

function applyStatus(data) {
  status.value = data;
  online.value = true;
}

// Mirrors legacy runBattleMenuRoutine: start a Battle Menu routine and apply the status the server returns.
export function runRoutine(task, label) {
  return mutate(() => postJson("/api/routines", { action: "run", task }), {
    apply: "status",
    success: (data) => (data && data.routine && data.routine.message) || `Started ${label}`,
    failure: `Failed to start ${label}`,
  });
}

// Shared by the routines and loadout panels: one in-flight inventory request at a time; the server decides the path.
export function requestInventorySync(task) {
  if (scanRequestBusy.peek()) return;
  scanRequestBusy.value = true;
  return runRoutine(task, task === "modules" ? "Modules scan" : "Cards scan").finally(() => {
    scanRequestBusy.value = false;
    pollNow();
  });
}

// ---- polling ---------------------------------------------------------------------------------------------------

let pollTimer = null;
let stopCurrent = null;
let wasOffline = false;

async function pollStatus() {
  clearTimeout(pollTimer);
  try {
    const data = await getJson("/api/status");
    if (wasOffline) {
      wasOffline = false;
      streamReload.value = Math.max(Date.now(), streamReload.peek() + 1);
      refetchProfiles();
      refetchMetrics();
      refetchAccount();
    }
    if (inFlight === 0) applyStatus(data);
  } catch (_) {
    wasOffline = true;
    online.value = false;
  } finally {
    if (stopCurrent) pollTimer = setTimeout(pollStatus, POLL_MS);
  }
}

export function pollNow() {
  return pollStatus();
}

let lastScanRunning = false;

// Mirrors legacy cancelInventoryScan: apply a scan state from a POST response without arming the scan-finished trigger.
export function applyScanState(scan) {
  if (!scan || typeof scan !== "object") return;
  lastScanRunning = Boolean(scan.running);
  if (status.peek()) status.value = { ...status.peek(), scan };
}

// Refetch triggers, evaluated on every applied status (legacy render()).
function statusTriggers() {
  let lastRunsLogged = -1;
  let lastProfileSig = "";
  let lastMetricsSig = "";
  let lastBattleMenuActive = false;
  let lastBattleMenuTask = null;

  return effect(() => {
    const data = status.value
    if (!data) return;
    const flow = data.run_flow || {};
    const profileInfo = data.profile || {};

    // Auto Tournament flips every tournament profile's `enabled`: refetch, so no open drawer saves a stale value back
    const storeSig = `${profileInfo.active_id || ""}|${profileInfo.queued_id || ""}|${flow.runs_logged || 0}|${profileInfo.auto_tournament === true ? "1" : "0"}`;
    const nextProfileSig = `${storeSig}|${profileInfo.auto_continue !== false ? "1" : "0"}|${profileInfo.next_id || ""}|${profileInfo.next_source || ""}|${profileInfo.next_wait || ""}|${Object.keys(profileInfo.done || {}).join(",")}`;
    if (nextProfileSig !== lastProfileSig) {
      const changedIds = lastProfileSig.split("|").slice(0, 4).join("|") !== storeSig;
      lastProfileSig = nextProfileSig;
      if (changedIds) refetchProfiles(); // otherwise the profiles panel re-renders from the status signal
    }

    const logged = Number(flow.runs_logged ?? 0);
    const telemetry = data.telemetry || {};
    const nextMetricsSig = `${telemetry.all_time_gems ?? ""}|${telemetry.all_time_runs ?? ""}|${telemetry.iteration_id ?? ""}|${logged}|${flow.runs_restarted ?? 0}`;
    const metricsStale = Date.now() - lastMetricsFetchTs > METRICS_STALE_MS;
    if (logged !== lastRunsLogged) {
      lastRunsLogged = logged;
      refetchRuns();
      refetchProfiles();
      lastMetricsSig = nextMetricsSig;
      refetchMetrics();
    } else if (nextMetricsSig !== lastMetricsSig || metricsStale) {
      lastMetricsSig = nextMetricsSig;
      refetchMetrics();
    }

    if (data.scan && typeof data.scan === "object") {
      const isRunning = Boolean(data.scan.running);
      if (lastScanRunning && !isRunning) {
        refetchAccount();
        if (data.scan.error) showToast(String(data.scan.error), true);
        else if (data.scan.phase === "done") showToast("Inventory scan complete");
      }
      lastScanRunning = isRunning;
    }

    const bm = data.battle_menu || {};
    const bmActive = Boolean(bm.active);
    if (lastBattleMenuActive && !bmActive) {
      if (bm.error) showToast(String(bm.error), true);
      else if (bm.last_result && bm.last_result.summary) showToast(String(bm.last_result.summary));
      if (lastBattleMenuTask === "history") {
        refetchRuns();
        refetchMetrics();
      } else if (lastBattleMenuTask === "cards" || lastBattleMenuTask === "modules") {
        refetchAccount();
      }
    }
    lastBattleMenuActive = bmActive;
    if (bmActive) lastBattleMenuTask = bm.task || null;
  });
}

// Opening the Loadout tab refreshes the account, Telemetry refreshes the metrics.
function tabTriggers() {
  let first = true;
  return effect(() => {
    const tab = sidebarTab.value;
    if (first) {
      first = false;
      return;
    }
    if (tab === "loadout") refetchAccount();
    if (tab === "telemetry") refetchMetrics();
  });
}

// Starts the poll and the triggers plus the initial loads (legacy boot). Returns a stop function; a second call
// while running returns the first stop function.
export function startPolling() {
  if (stopCurrent) return stopCurrent;
  const stops = [statusTriggers(), tabTriggers()];
  pollStatus();
  refetchProfiles();
  refetchMetrics();
  refetchAccount();
  stopCurrent = () => {
    clearTimeout(pollTimer);
    for (const stop of stops) stop();
    stopCurrent = null;
    lastScanRunning = false;
  };
  return stopCurrent;
}
