# Tower Pilot

Minimal emulator stream viewer and gem collector for **The Tower** (in an Android emulator, on Windows or Linux).
Built as a clean, zero-bloat foundation.

## What it does

- **Live emulator stream** (`/api/stream.mjpg`): socket-only ADB raw screencap (up to 4 FPS) on any emulator, or MuMu's fast native capture (isolated helper process) where it is available.
- **Gem harvesting ON/OFF** with individual toggles for **Ad Gems** and **Floating Gems**.
- **One mode switch — OCR vs Timer**:
  - **OCR** (`"ocr"`): scans the left HUD rail for `CLAIM` via OCR (Windows' built-in WinRT, or PP-OCR on ONNX Runtime elsewhere) for Ad Gems, and uses the zero-template vision detector for Floating Gems.
  - **Timer** (`"timer"`): taps each enabled gem type periodically using its configured `timer_interval_sec`.
- **Battle-only safety guard**: every gem tap verifies a fresh ADB screencap showing an undimmed battle HUD (`detectors.menu_toggle_visible`), unobstructed `com.TechTreeGames.TheTower` foreground window on the paired logical display (`adb.foreground_blocker`), and excludes the ability row and open side menu.
- **Optional run continuity (`run_flow`)**: when `auto_home` / `auto_battle` are enabled, OCR-verified taps dismiss the normal `GAME STATS` screen (`RETRY` + `HOME`, rejecting tournaments) and tap `BATTLE` on the main menu to keep farming runs going automatically. Never surrenders or cancels an active run.
- **Structured event log**: persists trigger events (`harvest_started`, `battle_live`, `ad_gem_spotted`/`collected`/`attempted`, `floating_gem_spotted`/`collected`/`attempted`, `end_stats_home_tapped`, `home_battle_tapped`, skips, errors) to git-ignored `logs/events.jsonl`.
- **Persistent tray app**: runs in the notification area, or in the foreground where there is no tray (`towerpilot/tray.py`, supports `--background`), remembers whether harvesting was ON in `config.yaml` across restarts, and sends a tray notification if a live battle is absent for 10+ minutes.
- **Build-free dashboard** (`towerpilot/static/`): Preact, `@preact/signals` and `htm` as vendored ES modules behind an import map, served directly by Flask — no Node.js, npm, bundler, or build step. See Frontend below.

## Unattended operation

Use Windows Task Scheduler (e.g. `\TowerPilot Dashboard` running `conhost.exe --headless "<repo>\.venv\Scripts\python.exe" -u -m towerpilot.tray --background`) to keep the tray server up across logons. Harvesting ON/OFF, mode (`ocr`/`timer`), intervals, and `run_flow` toggles persist in `config.yaml`, so restarts automatically resume harvesting if it was ON.

## Emulators

The game (v30.0.2) installs on Android 12L (API 32) or newer only. Set the emulator to **1080x2560 portrait** and turn on ADB in its settings.

| Emulator | Runs on | Status |
|---|---|---|
| MuMu Player 12 | Windows | In daily use, with the fast native preview |
| Android Emulator (Android Studio / SDK) | Linux, Windows, macOS | Checked on Linux with a stand-in app showing real game screens; not yet with the game itself |
| BlueStacks 5, Android 13 instance | Windows | Found through `bluestacks.conf`; not tested |
| LDPlayer 14 | Windows | Listed by adb itself; not tested |
| Waydroid | Linux | Found at its default address; not tested. `check` fails if it shows Android no touchscreen, because Tower Pilot then cannot tell that you are playing |

Nox, MEmu, LDPlayer 9 and other emulators on an older Android cannot install the game. Any other one that behaves like stock Android works by its serial alone, once `check` passes: a device with no touchscreen for `check` to find would be tapped while you play.

```sh
python -m towerpilot.emulators                     # list the devices that answer
python -m towerpilot.emulators check emulator-5554 # Android version, screen, touches, windows, OCR, game
python -m towerpilot.emulators use emulator-5554   # check it, then save it to config.yaml (quit Tower Pilot first)
```

The first full-screen start on stock Android shows a "Viewing full screen" notice over the game. Tower Pilot does not tap while it is there: close it once.

## Quick start

### Linux and macOS

Install Python 3.12 or newer with `venv`, and `adb` (your distribution's package, or the Android SDK's `platform-tools`). Then, with the emulator running:

```sh
./start-towerpilot.sh
```

It creates `.venv`, installs the dependencies and opens the dashboard. Quit it, select the emulator with `.venv/bin/python -m towerpilot.emulators use <serial>`, and start it again. Without a system tray it stays in the foreground until Ctrl+C. macOS has hooks but has not been tested.

Tower Pilot runs the PP-OCR models bundled with `rapidocr` locally. It finds text on a smaller copy of each full screen and reads the original pixels. To compare the worker with the package on saved images, run `.venv/bin/python -m towerpilot.ocr_engines FOLDER`. The report in `logs/ocr_compare.json` contains recognized text. Keep it private.

### Windows

Double-click `Start Tower Pilot.cmd` or run:

```powershell
.\Start-TowerPilot.ps1
```

Or run the Flask server directly in the foreground:

```powershell
.\.venv\Scripts\python.exe app.py --port 8620
```

Open `http://127.0.0.1:8620/`. On first launch, `config.yaml` (git-ignored) is created from defaults (and automatically seeds ADB serial, ADB path, MuMu directory, and screen size if a legacy `backend/config.yaml` exists locally).

## API

The Run Ledger shows gem value followed by ad and floating collection counts. Focus or tap a value for the calculation and run window. The calculation uses 6 gems per ad claim and 2 per floating pickup. Each logged collection counts once, including a burst of taps. A floating gem counts once it is seen gone after the tap; until 2026-12-21 each missed tap counted too, so older floating counts run about 30% high. These figures estimate rewards from the log. Tower Pilot does not measure balance changes. Home ads count in session and lifetime totals only.

`GET /api/runs` and `GET /api/metrics` keep `ad_gems` and `floating_gems` as counts. `total_collections` counts pickups, `total_gems` gives their value and `gem_breakdown` lists each rate and subtotal. A recorded battle start takes precedence over elapsed play time. Battle History can supply an estimated start for a manual run. Rows with only a date show a dash. The Prometheus and OTLP gem totals use gem units. Use `towerpilot_gem_collections_total` or `towerpilot.gems.collections` for pickup counts.

Prometheus exposes each profile's calculated gems as the `towerpilot_profile_gems` gauge. It replaces `towerpilot_profile_gems_total` because a History sync can move pickups outside a run. The session and lifetime `towerpilot_gems_collected_total` counters still include all logged pickups.

- `GET /` — serves `towerpilot/static/index.html`
- `GET /api/stream.mjpg` — live MJPEG stream from `FrameSource`
- `GET /api/status` — current harvesting state, mode, per-gem status/counts/timers, stream status, battle guard state, and recent activity
- `POST /api/harvest` — partial update of `running`, `mode`, `ad_gems` (`enabled`, `timer_interval_sec`), `floating_gems` (`enabled`, `timer_interval_sec`), and `run_flow` (`auto_home`, `auto_battle`); persists to `config.yaml` and returns updated status
- `POST /api/routines` — `{action: "run", task}` starts one routine; `{action: "cancel"}` cancels the active one; `{action: "claim_all"}` queues the reward routines (see Dashboard); a body without `action` patches the automatic toggles and intervals.
  - `claim_all` answers `200` with `{claim_all: {outcome: "queued", tasks, reason: null, message}, battle_menu, status}`. It answers `409` with the same keys plus `error` (the message) and `outcome: "refused"` when Gem Harvesting is off (`reason: "harvesting_off"`, "Turn Gem Harvesting ON before running a routine") or a claim-all is already queued (`reason: "claim_all_active"`, "Claim all is already running").
  - `run` answers `409` with `error` set to the refusal message. Owner refusals: "Cannot run a routine while a Setup Test is active", "An inventory scan is already running", and, for a Home routine only, "Cannot start {label} while Run Flow is navigating; try again in a moment" and "Cannot start {label} while the Home Ad Gem is being collected; try again in a moment".
  - `POST /api/account` `{action: "scan"}` answers `409` "Cannot start an inventory scan while a Setup Test is active" or "Cannot start an inventory scan while a Battle Menu routine is active". `POST /api/setup-test` answers `409` "Cannot start a setup test while an inventory scan is running" or "... is queued".
- `GET /api/status` also carries `routines.claim_queue` (routine ids still waiting in the claim-all queue, empty when none), `routines.claim_all_active` (true until the batch's last started routine finishes) and `battle_menu.last_results`, keyed by routine id. Each entry is a `RoutineLastResult` (`towerpilot/schema/status.py`) with the keys `at` (unix time), `ok`, `summary`, `trigger`, `entry` and `claimed` (a count, or null for a routine that claims nothing).

## Dashboard

- **Run verdict line** (alert strip, `towerpilot/static/panels/alerts.js`; every request is named by `presentRunState` in `towerpilot/static/run_state.js`, the panel only sends it). The line says what happens when the current run ends. The keep-running switch sends `POST /api/run-rules` with `{run_flow: {auto_battle: false, auto_retry: false}}` when it is on and `{run_flow: {auto_home: true, auto_battle: true}}` when it is off. "Stop after this run" sends `{finish_and_stop: true}`; once armed it reads "Keep going" and sends `{finish_and_stop: false}`. The fix button shows only when there is a one-press remedy: "Turn on Gem Harvesting" (`POST /api/harvest {running: true}`) when harvesting is off, "Resume" for a hold, and, when the outlook says no battle starts, the matching switch ("Turn on Run Flow", "Turn on Auto Re-Battle", "Turn on End Stats → Home", "Turn on Crash Auto-Resume") or the held profile setting (reset run count, clear expected tier, "Turn on Auto-Continue").
- **Claim all now** (Routines card, Rewards heading) sends `{action: "claim_all"}`. The server (`towerpilot/runtime/routine_scheduler.py`) queues the three reward routines (`routines.registry.reward_ids()`, in registry order) as ordinary routine requests, one at a time. It never leaves a run: a routine that cannot start yet is retried every few seconds, a battle-only routine off battle is skipped, and the queue is emptied when harvesting stops or a routine is cancelled. The button reads "Claiming…" and is disabled while `routines.claim_all_active` is true: the queue is not empty or a routine Claim all started is still running. A second request is refused (409) for that whole time.
- **Reward rows** (`towerpilot/static/panels/routines.js`) read as one sentence, for example "queued · via side menu · next 14:20 (12m) · last 14:05: 3 claimed", built from the routing, the next run's time and countdown (the routine's last finish plus its interval; after a failed run, 10 min, doubling for each failure in a row, never longer than the interval) and `battle_menu.last_results`. A routine with auto on also shows an Interval field (5–1440 min) that posts the routine's `*_interval_min`.

## Who may act on the screen

One screen owner at a time. `towerpilot/owners.py` defines the owners, in the order `collector.step_once` offers the screen (`OWNER_ORDER`): `setup_test`, `routine`, `scanner`, `navigator`. Every request that would start a second owner is refused by `owners.screen_free()` with the reason of the first refusing check; the checks live in `owners.ADMISSION_CHECKS`, in order. A request is refused when:

| Request | Refused when (in this order) |
|---|---|
| Manual routine in battle (`manual_routine`) | Gem Harvesting off; a Setup Test active; a routine active; a scan running |
| Manual routine from Home (`manual_routine_home`) | the four above, then the navigator owns the screen; a Home Ad Gem collection pending |
| Auto routine in battle (`auto_routine_battle`) | Gem Harvesting off; no live battle; tournament run; a battle Ad Gem pending; a routine active; a Setup Test active; a scan running |
| Auto routine on Home (`auto_routine_home`) | Gem Harvesting off; a routine active; a Setup Test active; a scan running; a scan queued; the navigator owns the screen; a Home Ad Gem collection pending |
| Inventory scan (`scan`) | Gem Harvesting off; a Setup Test active; a routine active |
| Setup Test (`setup_test`) | Gem Harvesting off; a Setup Test active; a routine active; a scan running; a scan queued; a tournament run in battle |

Admission only covers the owner-related checks. Path-specific checks (no input device, not on Home, the Home OCR throttle, due times, the Setup Test wave guard) stay with each path. The one deliberate difference that remains: a queued scan does not block a manual routine or a battle auto routine (the scan waits for Home), but it does block a Home auto routine and a Setup Test. A scan that is already running or queued is not a refusal for a new scan request; the scanner treats a repeat request as its own.

## Setup Test confirm guard

The Setup Test surrender (`POST /api/setup-test`, `towerpilot/setup_test.py`) is re-checked on the confirm dialog frame before the confirm tap. In the `confirm_surrender` phase the controller grabs a fresh frame and `_confirm_guard` requires, fail closed: the button label reads `SURRENDER` or `YES`; the button lies inside the confirmation dialog (`detectors.REF_CONFIRM_DIALOG`); and the same wave and tournament check that gates the first tap passes again on that frame (HUD tier readable, not a tournament, wave readable, `1 <= wave <= max_wave`). On any mismatch the Setup Test never taps the confirm button. When the detector verified the action row's lone `NO` / `CANCEL` partner (never `GO HOME`) with room for the whole press on its label, the Setup Test sends one decline tap, checks a fresh frame for the battle HUD in the `verify_decline` phase, and aborts with a notification saying whether the dialog closed; otherwise it aborts with a notification and no tap.

## Layout

### Backend

| Path | Role |
|---|---|
| `app.py` | Flask factory and routes (MJPEG stream, `/api/status`, `/api/harvest`, routine and profile endpoints); the routine config patch allowlist is derived from the routine registry |
| `towerpilot/tray.py` | System-tray launcher hosting `app.create_app()` |
| `towerpilot/config.py` | `DEFAULT_CONFIG`, deep merge, legacy seeding, load/save; `validate_config` delegates to `towerpilot/schema/config.py` |
| `towerpilot/platforms/` | Operating-system hooks (`Platform`: instance lock, process flags, safe file create and delete, alerts), one module per OS |
| `towerpilot/emulators/` | Emulator hooks (`Emulator`: adb location, addresses, game display, native preview), one module per emulator, and the `python -m towerpilot.emulators` command |
| `towerpilot/ocr_engines/` | Text recognizers (`OcrEngine`), each with a worker process: `winrt.py` + `winocr.ps1`, `rapid.py` + `ppocr_worker.py`; `python -m towerpilot.ocr_engines FOLDER` compares them on saved screens |
| `towerpilot/adb.py` | Socket-only ADB client (`127.0.0.1:5037`), foreground window check |
| `towerpilot/capture.py` | Unified `FrameSource` (an emulator's native preview + ADB raw screencap) |
| `towerpilot/input.py` | Human-like ADB socket tapper (jitter, press duration, rate cap) |
| `towerpilot/ocr.py` | OCR reads, deadlines and health over one persistent engine worker |
| `towerpilot/detectors.py`, `towerpilot/screens.py` | Battle HUD guard and vision detectors; off-battle screen identification and tap-target validators |
| `towerpilot/collector.py` | `GemCollector` facade: `__init__`, start/stop, reconfigure, `step_once`, the run loop; re-exports `ROUTINE_PATHS` |
| `towerpilot/runtime/tap_gates.py` | Collector tap dispatchers and safety checks (`_dispatch_tap`, `_dispatch_menu_tap`, `_dispatch_menu_swipe`, `_tap_cfg`) |
| `towerpilot/runtime/harvest.py` | Battle Ad Gem, Floating Gem and Home rail Ad Gem collection |
| `towerpilot/runtime/routine_scheduler.py` | Routine, scan and Setup Test admission, availability, registry-driven auto schedule |
| `towerpilot/runtime/run_observer.py` | Wave watch, HUD meta, live coins, run-ended and battle-started bookkeeping |
| `towerpilot/runtime/status.py` | `status()`, `battle_menu_status()` and flow proxies for `/api/status` |
| `towerpilot/runtime/memory_stores.py` | In-memory store subclasses |
| `towerpilot/routines/registry.py` | `RoutineSpec` and the `ROUTINES` tuple: ids, labels, config keys, defaults, priority, per-context path; derived views and the catalog served in `/api/status` |
| `towerpilot/routines/geometry.py` | Leaf module: every forbidden rect, menu and header geometry, the side-menu icon shapes `_ICON_SHAPES`, `_pt_in_rect` |
| `towerpilot/routines/constants.py`, `towerpilot/routines/vision.py` | Shared limits and delays; pure helpers shared by more than one routine |
| `towerpilot/routines/engine.py` | `BattleMenuRoutine` core: start/cancel/status/step, open/verify/return, `_safe_tap`, `_home_tap_refusal`, `WORKERS` dispatch, per-routine cursor factories (`WORKER_CURSORS`) and `last_results` |
| `towerpilot/routines/context.py` | `WorkerContext` protocol: the only surface a worker may touch (state, parsers, gated `_safe_tap` / `_swipe` / `_tap_point`); the raw tap, frame and foreground callbacks, lock, stop event and notifier are absent |
| `towerpilot/routines/` `history.py`, `daily.py`, `guild.py`, `event.py`, `store.py`, `cards.py`, `modules.py` | One module per routine: detectors, parsers, store and its `step_work` worker |
| `towerpilot/battle_menu.py` | Compatibility facade re-exporting the names that tests, collector and app import from `towerpilot/routines/` |
| `towerpilot/nav.py`, `towerpilot/scanner.py`, `towerpilot/setup_test.py` | Navigator, idle scanner and Setup Test controllers |
| `towerpilot/app_updater.py` | Updates the game from its Play Store page when UPDATE AVAILABLE shows over Home, then reopens it |
| `towerpilot/owners.py` | `ScreenOwner` protocol and `screen_free()` admission function |
| `towerpilot/gates.py` | `verified_frame()`: the shared stop check, paired grab and foreground check before a tap |
| `towerpilot/enums.py` | `StrEnum`s whose values equal the strings used in the status payload |
| `towerpilot/storage.py` | `atomic_write_text` / `atomic_write_json` shared by the JSON and YAML stores |
| `towerpilot/schema/` | pydantic models: `config.py` (config validation) and `status.py` (`/api/status` contract, used by tests only) |
| `towerpilot/profiles.py`, `towerpilot/loadouts.py`, `towerpilot/wiki.py`, `towerpilot/run_rules.py`, `towerpilot/telemetry.py` | Profiles, loadout/account store, wiki cache, run rules, event log |

### Frontend

| Path | Role |
|---|---|
| `towerpilot/static/index.html` | Shell: import map, one `data-panel` root per panel, module script |
| `towerpilot/static/app.js` | Module entry: boots the store and mounts the panels |
| `towerpilot/static/store.js` | Signals; owns the single 1 s `/api/status` poll and the secondary stores |
| `towerpilot/static/api.js`, `towerpilot/static/ui.js` | `getJson` / `postJson`; shared components and formatters |
| `towerpilot/static/run_state.js` | Pure `presentRunState(status)`: one presentation of the run state (state pill, the "why nothing happens" line, the keep-running and stop-after requests, the one-click fix) so the panels do not each recompute hold / freeze / run-outlook precedence |
| `towerpilot/static/panels/` | One file per panel plus `index.js`, the ordered panel list |
| `towerpilot/static/vendor/` | Vendored Preact, hooks, signals, signals-core and htm, `importmap.json`, licences, `VERSIONS.md` |
| `towerpilot/static/style.css` | Dashboard styles |

Frontend libraries are vendored (no CDN, no Node). Versions, SHA-256 hashes and the upgrade steps are in `towerpilot/static/vendor/VERSIONS.md`.

`pydantic` (v2) is a runtime dependency (`requirements.txt`): the config models and the routine registry use it.

## Adding an emulator, OCR engine or operating system

The core never asks which one it runs on; it calls hooks whose defaults suit stock Android.

- **Emulator:** subclass `Emulator` in `towerpilot/emulators/<name>.py`, override only what differs, and add an instance to `EMULATORS`. An id with `has_preview` becomes a `stream.backend` value.
- **OCR engine:** subclass `OcrEngine` with a worker script that speaks the protocol in `towerpilot/ocr_engines/base.py`, and add it to `ENGINES`. `TOWER_PILOT_OCR=<id>` picks one by name.
- **Operating system:** subclass `Platform` (or `PosixPlatform`) and add it to `PLATFORMS` under its `sys.platform` value.

None of these hooks can tap: every tap still goes through `towerpilot/input.py` and the gates in `CLAUDE.md`.

## Adding a routine

A P6 dry run (a dummy battle-only routine with an auto toggle) needed 14 files: 5 production and 9 tests or fixtures.

Production files:

1. Add a `RoutineSpec` to the `ROUTINES` tuple in `towerpilot/routines/registry.py` (id, label, config keys, defaults, first-run offset, priority, per-context path). For a routine with an auto toggle, also add its id to `AUTO_ORDER` in the same file; the module's order check refuses an auto routine missing from it. Config defaults and validation, the `app.py` patch allowlist, the collector tables and the `routines.catalog` in `/api/status` are all views of these tuples.
2. Add a worker module `towerpilot/routines/<name>.py` with a `step_work` function. It takes a `WorkerContext` (`towerpilot/routines/context.py`), not the controller, and owns its scan cursor: a cursor dataclass plus a `new_cursor()` factory, registered in `WORKER_CURSORS` in `towerpilot/routines/engine.py` (a stateless worker needs neither).
3. Import it and add its `WORKERS` entry in `towerpilot/routines/engine.py`. Importing the engine fails if `WORKERS` and the registry ids disagree.
4. Add the shape of the routine's side-menu icon to `_ICON_SHAPES` in `towerpilot/routines/geometry.py`, measured from a frame of the open menu.
5. For an auto routine, add its two flat status fields (the auto flag and the interval) to the `Routines` model in `towerpilot/schema/status.py`, because the status model is closed.

Tests and fixtures that pin these by hand and must be updated (9 files):

- `tests/test_routine_tables_snapshot.py` (the `EXPECTED` literal, typed by hand, never imported from the code under test)
- `tests/test_arch_invariants.py` (worker inventory)
- `tests/test_api_contract.py`
- `tests/test_config_models.py`
- `tests/test_config_contract.py`
- `tests/test_routine_registry.py`
- `tests/test_status_contract.py` (catalog length)
- `tests/fixtures/status.schema.json` (regenerated)
- `tests/ui/scenarios/base/status.json` (the two scalar keys)

If the routine has a Home path, it also needs hand-written work in `towerpilot/screens.py`: a target finder that re-reads the entry label on the frame, a `validate_target` fence, and the opened screen's header for the post-condition. Without it the path fails closed and nothing is tapped.

`config.py`, `schema/config.py`, `app.py`, the collector and everything under `towerpilot/static/` need no edit. The registry never carries coordinates and never grants a tap capability: every tap still passes the gates in `CLAUDE.md`. The dashboard renders its routine rows from the catalog in `/api/status`, but the UI base scenario and DOM goldens are pinned to the current six rows, so a real new routine row is a look change that needs the user's approval and re-recorded routines goldens.

## Adding a dashboard panel

1. Add one file `towerpilot/static/panels/<name>.js`. Emit the existing ids and class names so `style.css` stays unchanged.
2. Import it and add an entry to the list in `towerpilot/static/panels/index.js`.
3. Add a `data-panel="<name>"` root to `towerpilot/static/index.html`.
4. Add a Playwright test `tests/ui/test_panel_<name>.py` (see the existing panel tests).

## Tests

```powershell
python -m pytest -m "not ui"            # offline unit and route tests
python -m playwright install chromium   # once, for the ui tests
python -m pytest -m ui                  # dashboard tests (Playwright)
```

- The `ui` tests start their own Flask app on an ephemeral port, intercept every `/api` call with synthetic scenarios, and drive Playwright's own bundled Chromium. They never touch the live dashboard, the emulator or ADB, and never close any other browser.
- Tests use synthetic frames; no game images are stored.
- DOM goldens live in `tests/ui/golden/`. They were recorded from the legacy page and are now the permanent parity reference; `TP_UPDATE_GOLDEN=1` re-records them from the current page (see `tests/ui/test_legacy_dom.py`). The `alerts` and `routines` panels are no longer compared pixel-for-pixel with the legacy page (`visual.LEGACY_DIVERGED` in `tests/ui/visual.py`): P7 changes their look on purpose (user decision, 2026-11-30). Their DOM goldens and request table remain enforced. The pixel comparison removes those two panels from layout on both pages, so the other ten are compared at identical positions. Scan scenarios carry the same scan state in the status and account documents, so the loadout panel sees one state whichever response arrives first.
- DOM goldens change only together with a look or wording change the user has approved, stated in the PR.

## Verification

```powershell
.\.venv\Scripts\python.exe -m py_compile app.py
Get-ChildItem towerpilot -Recurse -Filter *.py | ForEach-Object { .\.venv\Scripts\python.exe -m py_compile $_.FullName }
.\.venv\Scripts\python.exe -m pytest -m "not ui"
.\.venv\Scripts\python.exe -m pytest -m ui   # when the dashboard changes
```

## Versioning

The version (`VERSION`, `pyproject.toml`, `towerpilot/__init__.py`) moves on every merge to master. `.github/workflows/version.yml` reads the merged pull request's conventional-commit title:

| Title | Bump |
|---|---|
| `feat` | minor |
| `fix`, `perf`, `refactor`, `revert` | patch |
| `!` after the type, or `BREAKING CHANGE` in the body | major |
| `chore`, `docs`, `test`, `ci`, `build`, `style` | none |

It then commits `chore: version X` to master and tags `vX`. Don't bump by hand: a pull request that edits `VERSION` itself keeps the version it set.
