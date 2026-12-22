# Game updater
> **Status:** In Progress
> **Created:** 2026-12-21
> **Updated:** 2026-12-22
> **Priority:** High
> **Tags:** navigation, recovery, tournament

---

## Problem

A waiting game update can block a tournament entry. Nav closes the UPDATE AVAILABLE dialog by its X, so the update waits until the person installs it. On December 16 the tournament's last BATTLE went back to the pre-join screen, two days after nav had closed that dialog, and entry held until the person took over. The saved frame of that hold is gone, so the update is the likely cause, not a proven one.

---

## What needs to happen

At every update dialog over Home, update the game from its Play Store page and bring it back. The person chose this on December 21 over updating only for a tournament or only on a button press. Never update during a run.

---

## Key files

- [The updater](../towerpilot/app_updater.py) owns the screen from the store page to the game's return.
- [Navigation](../towerpilot/nav.py) starts it from the dialog and keeps the X as the fallback.
- [The collector](../towerpilot/collector.py) steps it before the capture, which fails while the game is replaced.

---

## Context

On this emulator `uiautomator dump` answers in about 4 seconds, the game was installed by the Play Store, and Android resolves the store link and the game's launcher entry. On December 22 at 02:00, between two runs, a script opened the real Play Store page without tapping. `update_button()` found the one Update button at (54, 632), 472 by 108, on a page that also lists paid gem packs. The game was back in front about 8 seconds after the page was read. The [saved page](../logs/evidence/app-updater/) keeps its view tree and picture.

Two follow-ups were left out on purpose. A tray restart during the few minutes of an update forgets it, so nothing reopens the game. A start refused for an unreadable version, a second display or a touch logs nothing, though it still waits 6 hours before the next try.

---

## Architectural reasoning

The Play Store is an ordinary Android screen, so its view tree gives the button's exact label and bounds. The installed `versionCode` shows that the update finished, whatever the page shows.

---

## Success criteria

The next update dialog logs `app_update_started`, `app_updated` and then a new battle. If the new version changes a screen nav reads, the unidentified frame shows it.
