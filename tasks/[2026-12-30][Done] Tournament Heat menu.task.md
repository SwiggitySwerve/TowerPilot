# Tournament Heat menu
> **Status:** Done
> **Created:** 2026-12-30
> **Updated:** 2027-01-02
> **Priority:** High
> **Tags:** routines, tournament, recovery

## Problem

On December 30, during a tournament, Guild Rewards tapped the Heat icon and opened the TOURNAMENT HEAT box over the battle. That box has no return bar, so the routine aborted and harvesting held. Unstick did not know the box either.

---

## What needs to happen

Find Guild and History in the side menu by where History's own icon is, not by the Exit Battle label alone. Close the box by its X from the stray popup recovery and from Unstick.

---

## Key files

- [Side menu geometry](../towerpilot/routines/geometry.py) finds each icon by its look.
- [Screens](../towerpilot/screens.py) identifies the box, and [popup recovery](../towerpilot/runtime/popup_escape.py) closes it.

---

## Context

The menu now has Heat and Trophy in row 6 and History and Guild in row 7. The one-icon tournament menu seen before put EXIT BATTLE at the same height. The [saved frames](../logs/evidence/tournament-heat-menu-2026-12-30/) show the menu and the box.

---

## Success criteria

In a tournament, Guild Rewards opens the Guild screen, completes and returns to the battle. Unstick or the automatic recovery closes an open TOURNAMENT HEAT box and the battle is read again.

---

## Verification

[PR #181](https://github.com/SwiggitySwerve/TowerPilot/pull/181) merged as `c6905f6d`. [PR #185](https://github.com/SwiggitySwerve/TowerPilot/pull/185), merged as `0413c2d4`, replaced its fixed icon positions: each icon is now found by its look.

On 2026-12-30, in the tournament with Heat and Trophy, Unstick closed the box with one tap on its X (02:27:39) and Guild Rewards completed (02:31:49). From 16:43 that day to 2027-01-01, routines on 2.12.1 opened Guild and History in the tournament menu with Trophy alone and in the normal menu.

Finding icons by their look in the Heat menu was checked on a saved frame only.
