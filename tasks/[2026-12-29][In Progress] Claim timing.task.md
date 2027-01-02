# Claim timing
> **Status:** In Progress
> **Created:** 2026-12-29
> **Updated:** 2027-01-02
> **Priority:** High
> **Tags:** routines, rewards, timing

## Problem

Weekly Challenge chests opened but went uncounted, and Daily Missions aborted each time (11 times from December 14 to 29). Event Mission claims tapped right after a scroll missed 25 times out of 26 from December 12 to 28, while all 8 made without a scroll worked.

---

## What needs to happen

Keep a tapped weekly chest pending until its checkmark or its reward reveal, as Guild chests do. Tap an Event `CLAIM` only once it holds still. Count a scroll's settle delay from the end of the swipe.

---

## Key files

- [Daily Missions](../towerpilot/routines/daily.py) and the [routine engine](../towerpilot/routines/engine.py) own the chest wait and its reveal.
- [Event Missions](../towerpilot/routines/event.py) compares two reads of a `CLAIM` before its tap.

---

## Context

The first look after a chest tap came about 0.9 seconds later, while the mission list still showed. The claim was dropped, and the reveal then covered the return bar. The three chests that counted were first looked at 1.8 seconds or more after the tap.

An Event claim followed its scroll by about 0.7 seconds, and the retry found the button 400 to 550 pixels further along the scroll. The delay was counted from the start of the step, so capture, OCR and the swipe had already used it up.

---

## Success criteria

After deployment, a weekly chest logs `claim_weekly_N`, `skip_reward_daily_quests` and `daily_reward_claimed`, and the routine completes. An Event claim after a scroll logs `event_mission_claimed` with no `battle_menu_claim_unverified` before it, and claims do not regularly wait the full settle limit.

---

## Follow-ups left out

A few routines still give up after one bad read: the Daily and Guild header (2 aborts in 286 opens), the menu just after it opens (3 in 526) and an unread Store countdown (1 in 106).

A weekly chest whose tap never registers is tried once per run and ends with 0 claimed and no notice. It has not happened live. If it does, notify once when a run ends with a chest unverified.

---

## Progress

[PR #179](https://github.com/SwiggitySwerve/TowerPilot/pull/179) merged as `a66fc173` and runs live.

- **Weekly chest: done.** Chest 15 (2026-12-30 02:10) and chest 30 (2027-01-01 10:46) were each claimed, revealed and counted, and the routine completed.
- **Event claim after a scroll: still waiting.** None of the runs up to 2027-01-02 found a mission to claim after a scroll.
