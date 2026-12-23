# Holiday login calendar
> **Status:** Done
> **Created:** 2026-12-21
> **Updated:** 2026-12-22
> **Priority:** High
> **Tags:** navigation, recovery, rewards

---

## Problem

The game opened its Holiday Login Calendar over Home when the 02:07 run ended on December 21. Nothing recognised it, so Run Flow held until the person closed it at 10:41, about 8.5 hours later. The event had 13 days left and offers one reward a day.

---

## What needs to happen

Claim the free daily reward, leave the reveal it opens, then close the calendar by its X and carry on. The person chose claiming over closing it unclaimed on December 21.

---

## Key files

- [Screens](../towerpilot/screens.py) identifies the calendar and fences its two targets.
- [Geometry](../towerpilot/routines/geometry.py) reads the reveal (`calendar_reveal`).
- [Navigation](../towerpilot/nav.py) claims at most three times per visit, then closes.

---

## Context

The [saved frame](../logs/evidence/holiday-calendar-2026-12-21/) shows the EVENT BOOST offer's frame behind the calendar, which nav already closes. No frame shows what the calendar's CLAIM opens. The reveal check covers the two layouts seen elsewhere: SKIP, a prize and CLAIM (Store gift, tournament ticket), and SKIP with OK (a relic).

---

## Architectural reasoning

The title and body are matched exactly, like the other two popups over Home. A general rule that closes any popup by its X would need its own decision from the person.

---

## Success criteria

After deployment, the next calendar logs `holiday_calendar_claimed`, then Home and a new battle with no `screen_unidentified_hold`. If the reveal is not recognised, the saved unidentified frame shows its layout.

---

## Release verification

[PR #164](https://github.com/SwiggitySwerve/TowerPilot/pull/164) merged as `e844ae17` and went live as 2.5.0 on December 21 during a battle, with both gem collectors watching. On December 22 at 10:32 the calendar opened after an emulator crash: nav claimed its reward (150 gems) and closed it by its X.
