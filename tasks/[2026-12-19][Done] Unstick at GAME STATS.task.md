# Unstick at GAME STATS
> **Status:** Done
> **Created:** 2026-12-19
> **Updated:** 2026-12-26
> **Priority:** High
> **Tags:** recovery, navigation, dashboard

## Problem

The December 19 unidentified frame showed a taller GAME STATS dialog. The fixed crop cut off the title. The layout fallback refused the Dissonant record caption. Normal results also produced `H0ME` when the crop included the button glow.

---

## What needs to happen

Read the title relative to the frame and both labels inside their borders. Keep normal Run Flow decisions. When OCR cannot read the buttons, recognize the record caption separately from a Dissonant control. Offer Unstick from Routines before the stalled screen warning.

---

## Key files

- [Detectors](../towerpilot/detectors.py) locate the dialog and read its buttons.
- [Screens](../towerpilot/screens.py) and [navigation](../towerpilot/nav.py) guard the delayed HOME fallback.
- [Routines](../towerpilot/static/panels/routines.js) and the [stuck watch](../towerpilot/runtime/stuck_watch.py) share the existing Unstick request.

---

## Context

On the captured dialog the record heading sits above the Wave and Boost row, which sits above RETRY and HOME. The [offline tests](../tests/test_end_of_run_resilience.py) draw both dialog heights without game artwork.

---

## Architectural reasoning

The navigator already verifies the foreground, the fresh tap frame and the destination. Unstick asks it to read again. Only the stuck banner can interrupt an active task.

---

## Success criteria

Replay normal and Dissonant results. Verify the delayed fallback can only select HOME and still refuses offers and unsafe buttons. Check the Routines request and confirm the collector resumes a configured run.

---

## Verification

[PR #160](https://github.com/SwiggitySwerve/TowerPilot/pull/160) merged as `d8203bb2`.

On 2026-12-24, Run Flow detected GAME STATS at 12:23:22, tapped HOME at 12:23:28 and detected Home at 12:23:46. It tapped BATTLE and logged `battle_live` at 12:24:00 (`logs/events.jsonl`, session `bcefb995`). This was automatic recovery.

The delayed HOME-only fallback and Dissonant results were tested offline only. The [end-of-run tests](../tests/test_end_of_run_resilience.py) and [Unstick tests](../tests/test_unstick.py) passed, including refusal of unsafe controls and checks that Routines leaves active work alone.
