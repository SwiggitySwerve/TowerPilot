# Tournament Heat menu
> **Status:** In Progress
> **Created:** 2026-12-30
> **Updated:** 2026-12-30
> **Priority:** High
> **Tags:** routines, tournament, recovery

## Problem

On December 30, during a tournament, Guild Rewards tapped the Heat icon and opened the TOURNAMENT HEAT box over the battle. That box has no return bar, so the routine aborted and harvesting held. Unstick did not know the box either.

---

## What needs to happen

Find Guild and History in the side menu by where History's own icon is, not by the Exit Battle label alone. Close the box by its X from the stray popup recovery and from Unstick.

---

## Key files

- [Side menu geometry](../towerpilot/routines/geometry.py) tells the two tournament menus apart.
- [Screens](../towerpilot/screens.py) identifies the box, and [popup recovery](../towerpilot/runtime/popup_escape.py) closes it.

---

## Context

The menu now has Heat and Trophy in row 6 and History and Guild in row 7. The one-icon tournament menu seen before put EXIT BATTLE at the same height. The [saved frames](../logs/evidence/tournament-heat-menu-2026-12-30/) show the menu and the box.

---

## Success criteria

In a tournament, Guild Rewards opens the Guild screen, completes and returns to the battle. Unstick or the automatic recovery closes an open TOURNAMENT HEAT box and the battle is read again.
