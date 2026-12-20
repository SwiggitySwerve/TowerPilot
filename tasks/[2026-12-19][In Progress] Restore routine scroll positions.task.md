# Restore routine scroll positions
> **Status:** In Progress
> **Created:** 2026-12-19
> **Updated:** 2026-12-19
> **Priority:** Medium
> **Tags:** routines, history, rewards

## Problem

History and Event Missions close from the last page read. Daily Missions can leave the Weekly Challenge row at the right. The Guild contribution chests sit above a separate Members list.

---

## What needs to happen

Return each verified list to its beginning before closing. Keep resets bounded and separate from collection, with no new claims, no changes to History scan evidence and no delay to cancellation. Check the four routines on a live run after deployment.

---

## Key files

[The routine engine](../towerpilot/routines/engine.py) owns the return phase. [History](../towerpilot/routines/history.py), [Daily](../towerpilot/routines/daily.py), [Guild](../towerpilot/routines/guild.py) and [Event](../towerpilot/routines/event.py) identify their own scroll areas.

---

## Context

The five-page History test closed on the fifth page before the change. In the [Guild captures](../logs/evidence/guild-chat-tab-2026-12-09/), both Chat and Members show the Members tab label. Only the roster has a separate Members heading below the contribution bar.

---

## Success criteria

Verify that each routine returns to its starting position from battle and Home, preserves results and exits even when a swipe fails or the list stops moving. Reopen each section after deployment to check the retained position.
