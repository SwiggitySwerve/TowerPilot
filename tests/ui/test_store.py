"""store.js and api.js against the legacy pollStatus / render() refetch logic, under the context's fake clock.

The page's clock is frozen after load; time only moves with page.clock.run_for. Network replies are real, so after each
tick the helpers wait for the poll's response to settle before looking at what the store did.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from . import scenarios
from .conftest import pause_clock

pytestmark = pytest.mark.ui

VENDOR = Path(__file__).resolve().parents[2] / "towerpilot" / "static" / "vendor"
STATUS = ("GET", "/api/status")

_HARNESS = """<!doctype html>
<html><head><meta charset="utf-8">
<script type="importmap">%s</script>
</head><body><div id="root"></div>
<script type="module">
import { effect } from '@preact/signals';
import * as store from '/static/store.js';
import * as api from '/static/api.js';
window.__store = store;
window.__api = api;
window.__applied = 0;
window.__history = [];
effect(() => {
  const v = store.status.value;
  if (!v) return;
  window.__applied += 1;
  window.__history.push(v.marker || 'poll');
});
window.__gets = {};
window.__settled = {};
window.__opts = [];
const orig = window.fetch.bind(window);
window.fetch = (url, opts) => {
  const path = new URL(url, location.href).pathname;
  window.__gets[path] = (window.__gets[path] || 0) + 1;
  window.__opts.push([path, opts || null]);
  const done = () => { window.__settled[path] = (window.__settled[path] || 0) + 1; };
  const p = orig(url, opts);
  p.then((r) => r.clone().text().then(done, done), done);
  return p;
};
window.__ready = true;
</script></body></html>"""


def _importmap() -> str:
    return json.dumps(json.loads((VENDOR / "importmap.json").read_text(encoding="utf-8")))


class Harness:
    def __init__(self, dash) -> None:
        self.dash = dash
        self.page = dash.page
        self.status = scenarios.load("base")["status"]

    def start(self) -> None:
        page = self.page
        page.wait_for_function("window.__ready === true")
        pause_clock(page)

    def serve(self, **changes) -> dict:
        """Serve a deep copy of the base status with the dotted-path changes applied; returns it."""
        payload = copy.deepcopy(self.status)
        for dotted, value in changes.items():
            node = payload
            *parents, leaf = dotted.split("__")
            for key in parents:
                node = node.setdefault(key, {})
            node[leaf] = value
        self.dash.responses[STATUS] = payload
        return payload

    def gets(self) -> dict[str, int]:
        return self.page.evaluate("({ ...window.__gets })")

    def applied(self) -> int:
        return self.page.evaluate("window.__applied")

    def settle_start(self) -> None:
        """Wait for the boot fetches of startPolling and the first status's triggers, then take the baseline."""
        page = self.page
        page.wait_for_function("window.__applied >= 1")
        page.wait_for_function(
            "(window.__gets['/api/profiles'] || 0) >= 3 && (window.__gets['/api/metrics'] || 0) >= 2"
            " && window.__gets['/api/runs'] >= 1 && window.__gets['/api/account'] >= 1"
        )
        page.wait_for_timeout(150)

    def tick(self, ms: int = 1000, *, expect_apply: bool = True) -> None:
        """Advance the fake clock and wait until the poll it triggers has been answered and processed."""
        page = self.page
        before = page.evaluate("window.__settled['/api/status'] || 0")
        applied = self.applied()
        page.clock.run_for(ms)
        page.wait_for_function("(n) => (window.__settled['/api/status'] || 0) > n", arg=before)
        if expect_apply:
            page.wait_for_function("(n) => window.__applied > n", arg=applied)
        page.wait_for_timeout(120)

    def delta(self, before: dict[str, int]) -> dict[str, int]:
        after = self.gets()
        return {path: after.get(path, 0) - before.get(path, 0) for path in after if after.get(path, 0) != before.get(path, 0)}


@pytest.fixture
def harness(module_page):
    dash = module_page(_HARNESS % _importmap())
    h = Harness(dash)
    h.start()
    return h


@pytest.fixture
def running(harness):
    harness.page.evaluate("() => { window.__stop = window.__store.startPolling(); }")
    harness.settle_start()
    return harness


# ---- cadence, offline, in-flight -------------------------------------------------------------------------------


def test_polls_status_every_second_with_no_store_cache(running):
    page = running.page
    assert page.evaluate("window.__gets['/api/status']") == 1
    page.clock.run_for(999)
    page.wait_for_timeout(100)
    assert page.evaluate("window.__gets['/api/status']") == 1
    running.tick(1)
    assert page.evaluate("window.__gets['/api/status']") == 2
    running.tick(1000)
    assert page.evaluate("window.__gets['/api/status']") == 3
    opts = page.evaluate("window.__opts.filter(([p]) => p === '/api/status').map(([, o]) => o)")
    assert opts and all(o == {"cache": "no-store"} for o in opts)
    assert page.evaluate("window.__store.online.value") is True
    assert running.dash.page_errors == []


def test_stop_ends_the_poll_and_start_is_idempotent(running):
    page = running.page
    assert page.evaluate("window.__store.startPolling() === window.__stop") is True
    page.evaluate("() => { window.__stop(); }")
    page.clock.run_for(5000)
    page.wait_for_timeout(100)
    assert page.evaluate("window.__gets['/api/status']") == 1


def test_offline_then_recovery_refetches_and_reloads_the_stream(running):
    page = running.page
    assert page.evaluate("window.__store.streamReload.value") == 0
    before = running.gets()
    running.dash.scenario["routes"]["/api/status"] = "abort"
    running.tick(expect_apply=False)
    assert page.evaluate("window.__store.online.value") is False
    running.tick(expect_apply=False)
    assert page.evaluate("window.__store.streamReload.value") == 0
    assert running.delta(before) == {"/api/status": 2}

    del running.dash.scenario["routes"]["/api/status"]
    running.tick()
    assert page.evaluate("window.__store.online.value") is True
    assert page.evaluate("window.__store.streamReload.value") > 0
    delta = running.delta(before)
    assert delta["/api/status"] == 3
    assert (delta["/api/profiles"], delta["/api/metrics"], delta["/api/account"]) == (1, 1, 1)
    assert "/api/runs" not in delta


def test_a_poll_is_not_applied_while_a_mutation_is_in_flight(running):
    page = running.page
    page.evaluate("""() => {
      window.__done = false;
      window.__store.mutate(() => new Promise((resolve) => { window.__release = resolve; }))
        .then(() => { window.__done = true; });
    }""")
    applied = running.applied()
    running.tick(expect_apply=False)
    running.tick(expect_apply=False)
    assert running.applied() == applied  # two polls answered, neither applied

    page.evaluate("window.__release({ status: { marker: 'from-post' } })")
    page.wait_for_function("window.__done === true")
    assert page.evaluate("window.__history.at(-1)") == "from-post"  # the POST's own status, applied directly
    assert page.evaluate("window.__store.status.value.marker") == "from-post"

    running.tick()  # in flight is back to zero, so polling applies again
    assert page.evaluate("window.__history.at(-1)") == "poll"


def test_in_flight_is_released_when_the_mutation_fails_and_the_error_is_toasted(running):
    page = running.page
    running.dash.scenario["routes"]["/api/harvest"] = 500
    page.evaluate("window.__store.post('/api/harvest', { running: true })")
    page.wait_for_function("window.__store.toast.value && window.__store.toast.value.isError")
    assert page.evaluate("window.__store.toast.value.message") == "scenario"  # the server's error field
    sent = page.evaluate("window.__opts.filter(([p]) => p === '/api/harvest').map(([, o]) => o)")
    assert sent == [
        {"method": "POST", "headers": {"Content-Type": "application/json"}, "body": '{"running":true}'}
    ]
    running.tick()  # a failed mutation must not leave the counter raised


def test_post_applies_the_returned_status_and_toasts_the_label(running):
    page = running.page
    running.dash.responses[("POST", "/api/run-rules")] = {"marker": "rules"}
    page.evaluate("window.__store.post('/api/run-rules', { finish_and_stop: true }, { success: 'Hold set' })")
    page.wait_for_function("window.__store.toast.value && window.__store.toast.value.message === 'Hold set'")
    assert page.evaluate("window.__store.status.value.marker") == "rules"
    assert running.dash.posts[-1]["body"] == {"finish_and_stop": True}
    # a response wrapping the status: only data.status is applied
    running.dash.responses[("POST", "/api/routines")] = {"status": {"marker": "inner"}, "routine": {"message": "ok"}}
    page.evaluate("window.__store.post('/api/routines', { action: 'run', task: 'history' }, { apply: 'status' })")
    page.wait_for_function("window.__store.status.value.marker === 'inner'")


# ---- refetch triggers ------------------------------------------------------------------------------------------


def test_steady_status_triggers_no_refetch(running):
    before = running.gets()
    running.tick()
    running.tick()
    assert running.delta(before) == {"/api/status": 2}


def test_profile_id_change_refetches_profiles_only(running):
    before = running.gets()
    running.serve(profile__active_id="push-1")
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/profiles": 1}


def test_auto_tournament_change_refetches_profiles(running):
    """Spend audit: the switch flips every tournament profile's `enabled` on the server; the list (and any drawer
    opened from it) must not keep the old value, or a save would turn Auto Tournament back on."""
    before = running.gets()
    running.serve(profile__auto_tournament=True)
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/profiles": 1}


def test_next_profile_preview_change_does_not_refetch(running):
    before = running.gets()
    running.serve(profile__next_id="push-1")
    running.tick()
    assert running.delta(before) == {"/api/status": 1}


def test_runs_logged_change_refetches_runs_profiles_and_metrics(running):
    before = running.gets()
    running.serve(run_flow__runs_logged=4)
    running.tick()
    # profiles twice, as in the legacy render(): runs_logged is part of the profile signature and has its own branch
    assert running.delta(before) == {"/api/status": 1, "/api/runs": 1, "/api/profiles": 2, "/api/metrics": 1}


def test_telemetry_signature_change_refetches_metrics_only(running):
    before = running.gets()
    running.serve(telemetry__all_time_gems=99)
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/metrics": 1}


def test_metrics_are_refetched_once_they_are_ten_seconds_stale(running):
    before = running.gets()
    for _ in range(9):
        running.tick()
    assert running.delta(before) == {"/api/status": 9}
    for _ in range(3):
        running.tick()
    delta = running.delta(before)
    assert delta == {"/api/status": 12, "/api/metrics": 1}


def test_scan_finishing_refetches_the_account_and_toasts(running):
    page = running.page
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    before = running.gets()
    running.serve(scan__running=False, scan__phase="done")
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/account": 1}
    assert page.evaluate("window.__store.toast.value.message") == "Inventory scan complete"

    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    before = running.gets()
    running.serve(scan__running=False, scan__phase="error", scan__error="OCR failed")
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/account": 1}
    toast = page.evaluate("window.__store.toast.value")
    assert (toast["message"], toast["isError"]) == ("OCR failed", True)


_SCAN_IDLE = {"running": False, "queued": False, "phase": "idle", "error": None}


def test_apply_scan_state_does_not_fire_the_scan_finished_trigger(running):
    page = running.page
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    before = running.gets()
    page.evaluate("(scan) => window.__store.applyScanState(scan)", _SCAN_IDLE)
    assert page.evaluate("window.__store.status.value.scan.running") is False
    page.wait_for_timeout(150)
    assert "/api/account" not in running.delta(before)
    running.serve(scan__running=False, scan__phase="idle")
    running.tick()
    running.tick()
    assert running.delta(before) == {"/api/status": 2}
    assert page.evaluate("window.__store.toast.value") is None


def test_apply_scan_state_running_keeps_the_latch_armed(running):
    page = running.page
    running.serve(scan__running=False, scan__phase="idle")
    running.tick()
    before = running.gets()
    page.evaluate("(scan) => window.__store.applyScanState(scan)", {**_SCAN_IDLE, "running": True, "phase": "cards"})
    assert page.evaluate("window.__store.status.value.scan.running") is True
    running.tick()
    assert running.delta(before) == {"/api/status": 1, "/api/account": 1}


@pytest.mark.parametrize(
    "task,expected",
    [
        ("history", {"/api/runs": 1, "/api/metrics": 1}),
        ("cards", {"/api/account": 1}),
        ("modules", {"/api/account": 1}),
        ("daily_quests", {}),
    ],
)
def test_routine_completion_refetches_what_the_task_changed(running, task, expected):
    page = running.page
    running.serve(battle_menu__active=True, battle_menu__task=task)
    running.tick()
    before = running.gets()
    running.serve(
        battle_menu__active=False, battle_menu__task=task, battle_menu__last_result={"summary": f"{task} done"}
    )
    running.tick()
    assert running.delta(before) == {"/api/status": 1, **expected}
    assert page.evaluate("window.__store.toast.value.message") == f"{task} done"


def test_opening_loadout_or_telemetry_refetches_account_or_metrics(running):
    page = running.page
    before = running.gets()
    page.evaluate("window.__store.selectSidebarTab('loadout')")
    page.wait_for_function("(n) => window.__gets['/api/account'] > n", arg=before["/api/account"])
    page.evaluate("window.__store.selectSidebarTab('loadout')")  # re-clicking the open tab refetched in the legacy page
    page.wait_for_function("(n) => window.__gets['/api/account'] > n + 1", arg=before["/api/account"])
    page.evaluate("window.__store.selectSidebarTab('telemetry')")
    page.wait_for_function("(n) => window.__gets['/api/metrics'] > n", arg=before["/api/metrics"])
    page.evaluate("window.__store.selectSidebarTab('runs')")
    page.evaluate("window.__store.selectSidebarTab('nonsense')")
    page.wait_for_timeout(150)
    assert running.delta(before) == {"/api/account": 2, "/api/metrics": 1}
    assert page.evaluate("window.__store.sidebarTab.value") == "runs"


def test_failed_refetch_keeps_the_previous_value(running):
    page = running.page
    assert page.evaluate("window.__store.profiles.value") is not None
    running.dash.scenario["routes"]["/api/profiles"] = 500
    page.evaluate("window.__store.refetchProfiles()")
    page.wait_for_function("window.__settled['/api/profiles'] >= 4")
    assert page.evaluate("window.__store.profiles.value") is not None


# ---- cross-panel helpers and api.js ----------------------------------------------------------------------------


def test_drawer_and_toast_helpers(harness):
    page = harness.page
    page.evaluate("""() => {
      const s = window.__store;
      s.openProfileDrawer('farm-default');
      window.__a = [s.profileDrawer.value, s.wikiOpen.value];
      s.openWiki('tier:9');
      window.__b = [s.profileDrawer.value, s.wikiOpen.value, s.wikiRequest.value.query];
      s.openProfileDrawer(null);
      window.__c = [s.profileDrawer.value, s.wikiOpen.value];
      s.closeAllDrawers();
      window.__d = [s.profileDrawer.value, s.wikiOpen.value];
      s.selectLoadoutSubtab('uws');
      window.__e = s.loadoutSubtab.value;
      s.selectLoadoutSubtab('bogus');
      window.__f = s.loadoutSubtab.value;
      s.showToast('a'); const first = s.toast.value.seq; s.showToast('a', true);
      window.__g = [first, s.toast.value.seq, s.toast.value.isError];
    }""")
    assert page.evaluate("[__a, __b, __c, __d, __e, __f]") == [
        ["farm-default", False],
        [None, True, "tier:9"],
        ["+new", False],
        [None, False],
        "uws",
        "cards",
    ]
    first, second, is_error = page.evaluate("__g")
    assert second > first and is_error is True


def test_api_json_helpers_extract_the_server_error(harness):
    page = harness.page
    harness.dash.scenario["routes"]["/api/harvest"] = 400
    result = page.evaluate("""async () => {
      const out = {};
      out.get = await window.__api.getJson('/api/profiles').then((d) => Object.keys(d).length > 0);
      out.post = await window.__api.postJson('/api/harvest', { a: 1 }).catch((e) => e.message);
      out.getError = await window.__api.getJson('/api/harvest').catch((e) => e.message);
      return out;
    }""")
    assert result == {"get": True, "post": "scenario", "getError": "scenario"}
    opts = page.evaluate("window.__opts.filter(([p]) => p === '/api/harvest').map(([, o]) => o)")
    assert opts[0] == {"method": "POST", "headers": {"Content-Type": "application/json"}, "body": '{"a":1}'}
    assert opts[1] == {"cache": "no-store"}


# ---- runRoutine / requestInventorySync (shared by the routines and loadout panels) -----------------------------

_HOLD_ROUTINES_POST = """() => {
  window.__routinePosts = 0;
  const inner = window.fetch;
  window.fetch = (url, opts) => {
    if (new URL(url, location.href).pathname !== '/api/routines') return inner(url, opts);
    window.__routinePosts += 1;
    return new Promise((resolve) => { window.__releaseRoutines = () => resolve(inner(url, opts)); });
  };
}"""


def _routine_posts(running) -> list[dict]:
    return [p for p in running.dash.posts if p["path"] == "/api/routines"]


def test_run_routine_posts_the_task_applies_the_status_and_toasts_the_server_message(running):
    page = running.page
    running.dash.responses[("POST", "/api/routines")] = {"status": {"marker": "routine"}, "routine": {"message": "Queued"}}
    page.evaluate("window.__store.runRoutine('history', 'Battle History')")
    page.wait_for_function("window.__store.toast.value && window.__store.toast.value.message === 'Queued'")
    assert [p["body"] for p in _routine_posts(running)] == [{"action": "run", "task": "history"}]
    assert page.evaluate("window.__store.status.value.marker") == "routine"
    assert page.evaluate("window.__store.toast.value.isError") is False


def test_run_routine_toasts_started_label_when_the_response_has_no_message(running):
    page = running.page
    running.dash.responses[("POST", "/api/routines")] = {"ok": True}
    status_before = page.evaluate("window.__store.status.value")
    page.evaluate("window.__store.runRoutine('history', 'Battle History')")
    page.wait_for_function("window.__store.toast.value && window.__store.toast.value.message === 'Started Battle History'")
    assert page.evaluate("window.__store.status.value") == status_before  # no status in the response: nothing applied


def test_run_routine_failure_toasts_the_error_and_releases_in_flight(running):
    page = running.page
    running.dash.scenario["routes"]["/api/routines"] = 409
    page.evaluate("window.__store.runRoutine('history', 'Battle History')")
    page.wait_for_function("window.__store.toast.value && window.__store.toast.value.isError")
    assert page.evaluate("window.__store.toast.value.message") == "scenario"
    running.tick()  # in flight released: the next poll is applied

    del running.dash.scenario["routes"]["/api/routines"]
    page.route("**/api/routines", lambda route: route.fulfill(status=500, content_type="application/json", body="{}"))
    page.evaluate("window.__store.runRoutine('history', 'Battle History')")
    page.wait_for_function("window.__store.toast.value.message === 'HTTP 500'")  # legacy: err.message wins over the label
    assert page.evaluate("window.__store.toast.value.isError") is True
    running.tick()


def test_request_inventory_sync_allows_one_in_flight_request_then_polls_at_once(running):
    page = running.page
    page.evaluate(_HOLD_ROUTINES_POST)
    page.evaluate("() => { window.__first = window.__store.requestInventorySync('cards'); }")
    assert page.evaluate("window.__store.scanRequestBusy.value") is True
    page.evaluate("() => { window.__second = window.__store.requestInventorySync('modules'); }")
    assert page.evaluate("window.__second === undefined") is True
    assert page.evaluate("window.__routinePosts") == 1

    before = running.gets()
    page.evaluate("window.__releaseRoutines()")
    page.wait_for_function("window.__store.scanRequestBusy.value === false")
    page.wait_for_function("(n) => (window.__settled['/api/status'] || 0) > n", arg=before["/api/status"])
    assert running.delta(before) == {"/api/status": 1, "/api/routines": 1}  # no wait for the 1000 ms timer
    assert page.evaluate("window.__routinePosts") == 1
    assert [p["body"] for p in _routine_posts(running)] == [{"action": "run", "task": "cards"}]


@pytest.mark.parametrize("task,message", [("modules", "Started Modules scan"), ("cards", "Started Cards scan")])
def test_request_inventory_sync_toasts_the_scan_label_without_a_server_message(running, task, message):
    page = running.page
    running.dash.responses[("POST", "/api/routines")] = {"ok": True}
    page.evaluate("(task) => window.__store.requestInventorySync(task)", task)
    page.wait_for_function("(m) => window.__store.toast.value && window.__store.toast.value.message === m", arg=message)
    assert [p["body"] for p in _routine_posts(running)] == [{"action": "run", "task": task}]


# ---- the shared scan signal (the status feed owns it; an account response only seeds it before any status) ------


def test_scan_follows_the_status_scan_on_an_applied_status(running):
    page = running.page
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    assert page.evaluate("window.__store.scan.value.phase") == "cards"
    assert page.evaluate("window.__store.scan.value.running") is True


def test_an_account_scan_never_replaces_a_status_scan(running):
    page = running.page
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    page.evaluate("() => { window.__store.account.value = { scan: { running: false, phase: 'from-account' } }; }")
    assert page.evaluate("window.__store.scan.value.phase") == "cards"
    assert page.evaluate("window.__store.scan.value.running") is True


def test_apply_scan_state_updates_the_scan_signal(running):
    page = running.page
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    page.evaluate("(scan) => window.__store.applyScanState(scan)", _SCAN_IDLE)
    assert page.evaluate("window.__store.scan.value.phase") == "idle"
    assert page.evaluate("window.__store.scan.value.running") is False


def test_opening_loadout_keeps_the_live_scan_over_a_cached_idle_account_scan(running):
    page = running.page
    # the Loadout panel's tab and sub-tab effects are what replayed the cached scan, so mount the real panel
    page.evaluate("() => import('/static/panels/loadout.js').then((m) => m.mount(document.getElementById('root')))")
    page.evaluate("() => { window.__store.account.value = { scan: { running: false, phase: 'idle' } }; }")
    running.serve(scan__running=True, scan__phase="cards")
    running.tick()
    assert page.evaluate("window.__store.scan.value.running") is True
    # one evaluate: the tab's /api/account refetch cannot land in between
    after = page.evaluate("""() => {
      window.__store.selectSidebarTab('loadout');
      window.__store.selectLoadoutSubtab('modules');
      return window.__store.scan.value;
    }""")
    assert after['running'] is True and after['phase'] == "cards"


def test_an_account_response_before_any_status_seeds_the_scan(harness):
    page = harness.page  # polling not started: no status has been seen yet
    page.evaluate("() => { window.__store.account.value = { scan: { running: false, phase: 'from-account' } }; }")
    assert page.evaluate("window.__store.scan.value.phase") == "from-account"
    page.evaluate("(s) => { window.__store.status.value = s; }", harness.serve(scan__running=True, scan__phase="cards"))
    assert page.evaluate("window.__store.scan.value.phase") == "cards"


def test_a_slow_startup_account_reply_cannot_roll_back_a_running_scan(harness):
    page = harness.page
    page.evaluate("(s) => { window.__store.status.value = s; }", harness.serve(scan__running=True, scan__phase="cards"))
    page.evaluate("() => { window.__store.account.value = { scan: { running: false, phase: 'idle' } }; }")
    assert page.evaluate("window.__store.scan.value.running") is True
    assert page.evaluate("window.__store.scan.value.phase") == "cards"


def test_the_account_scan_redelivery_export_is_gone(running):
    assert running.page.evaluate("typeof window.__store.redeliverAccountScan") == "undefined"
