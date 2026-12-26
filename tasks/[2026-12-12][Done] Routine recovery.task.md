# Routine recovery and timing
> **Status:** Done
> **Created:** 2026-12-12
> **Updated:** 2026-12-26
> **Priority:** High
> **Tags:** routines, recovery, timing

---

## Problem

On December 11, three Event Missions runs ended after failing to verify three claims each. Full-screen OCR joined the medal count to the title on all three saved frames. A dispatcher refusal can also keep a routine on the same step indefinitely. The collector rounds short waits up to its next tick.

---

## What needs to happen

Read the medal counter separately when a claim needs it. Bound attempts that never reach the game. Recover stalled routines through the existing verified return and overlay checks. Wake the collector when the routine is due and close the side menu on the first verified open frame after returning.

---

## Key files

- [Event Missions](../towerpilot/routines/event.py) reads and verifies medal totals.
- [Routine engine](../towerpilot/routines/engine.py) owns the tap checks, retry counts and return.
- [No-progress watch](../towerpilot/runtime/stuck_watch.py) distinguishes a stalled routine from an advancing scan.
- [Collector](../towerpilot/collector.py) schedules the next tick.

---

## Context

The saved frames at 17:32:54, 19:45:36 and 19:56:03 all yielded a counter when read separately. The frames show the final screen of each failed run. They cannot establish the outcome of every earlier tap.

---

## Architectural reasoning

Keep the timer in the collector and recovery in the existing routine engine. A lost reply can mean a tap landed. A pending chest still needs its full reveal wait. Neither case can safely use the limit for repeated taps that never went out.

---

## Success criteria

Reproduce the failures offline, verify recovery on both entry paths, and run the full non-UI suite. After deployment, confirm the dashboard is current, a routine finishes and harvesting resumes. Check the next claimable Event Mission for a verified medal rise.

---

## Release verification

[PR #156](https://github.com/SwiggitySwerve/TowerPilot/pull/156) merged as `c710c1d1`. The live collector completed all five scheduled routines on both 2.4.7 and 2.4.8. After the first set it logged both ad and floating pickups.

On 2.4.8 the collector verified two Daily Quest claims and one free Store Gift. Battle History completed with one unread row. After the Store Gift check, the battle was active with the menu closed and both collectors watching.

The Event Missions checks on both versions completed with zero claims. The [saved frames](../logs/evidence/routine-recovery/) cover the earlier counter-reading failure.

On December 25, 2026, the automatic Event Missions run started from battle at 20:42:57. The collector verified four medal increases after claim taps (`event_mission_claimed`). It excluded two unverified attempts from the four claims reported by `battle_menu_completed` at 20:43:27. Harvesting resumed with a floating gem pickup at 20:46:33.
