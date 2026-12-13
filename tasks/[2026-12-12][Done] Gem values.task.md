# Gem collections and values
> **Status:** Done
> **Created:** 2026-12-12
> **Updated:** 2026-12-12
> **Priority:** High
> **Tags:** telemetry, dashboard, history

---

## Problem

Run Ledger and Telemetry label each collection as one gem. A run can span several iteration IDs, and another run can reuse one. A manual tournament can follow a farming run whose end the log missed.

---

## What needs to happen

Assign battle collections to the recorded run window. Show the ad and floating counts, the reward for each and their sum. Keep Home pickups in overall totals. Distinguish zero from missing evidence.

---

## Key files

- [Telemetry](../towerpilot/telemetry.py) replays the log and supplies the ledger.
- [History](../towerpilot/static/panels/history.js) and [Telemetry](../towerpilot/static/panels/telemetry.js) show the breakdown.

---

## Context

The game reports playing time in Battle History. Time spent paused can put real collections before a start calculated from that duration. Use a logged start when available. A battle collection event records a dispatched claim or burst. It cannot prove a change in the player's balance.

---

## Architectural reasoning

Use one calculation for the ledger, metrics and exports. Keep raw counts compatible with existing clients. Use the log order to separate runs with equal timestamps. Reconcile uncertain starts when History supplies duration.

---

## Success criteria

Verify split and reused IDs, Home exclusions, equal timestamps, attempts and tournament repair. Check compact and wide dashboard layouts. Compare the deployed ledger with a direct timestamp count from the saved log.

---

## Release verification

[PR #157](https://github.com/SwiggitySwerve/TowerPilot/pull/157) merged as `1536d0c4`. Both reviewers approved `1aa68395` and all nine CI checks passed. The offline suites passed 3,116 non-UI and 442 dashboard tests, with one intentional skip.

The live dashboard reported version 2.4.8 at `f6cfc8bc` with `code.stale=false`. Harvesting resumed in the same farming run. The [local audit](../logs/evidence/gem-values/) matched every timestamped ledger row against the raw pickup events, with no overlapping assignments. All 38 farming iterations agreed with the ledger. JSON, Prometheus and OTLP agreed on session and lifetime counts and values.

The amounts use six gems per ad and an assumed two per floating pickup. They estimate rewards from logged actions. The collector cannot verify a balance change. The profile amount is now a gauge named `towerpilot_profile_gems` because History can revise it.

Two synthetic legacy cases can still affect estimated duration after an obscured restart. Equal timestamps on both sides can supply an inexact duration, and a HUD without an iteration ID can leave the duration short. Neither case occurred in the saved-log audit.
