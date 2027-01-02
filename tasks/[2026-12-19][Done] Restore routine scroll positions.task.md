# Restore routine scroll positions
> **Status:** Done
> **Created:** 2026-12-19
> **Updated:** 2027-01-02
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

---

## Verification

`93716d8e` (2026-12-19) lets lists settle after the reset swipes. [PR #180](https://github.com/SwiggitySwerve/TowerPilot/pull/180) added offline tests of the four routines from battle and Home, including refused swipes.

On 2027-01-02 at 00:10, on 2.12.1, each routine ran once from battle after an earlier run had scrolled its list. Screencaps taken as each screen opened showed History at the newest run, Daily with the first weekly chests and the first mission, Guild at its first member and Event at its first mission.

No routine has been opened from Home since the change, so that side is tested offline only.
