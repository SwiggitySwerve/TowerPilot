# Gem collections and values
> **Status:** In Progress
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
