# Faster offline OCR
> **Status:** Done
> **Created:** 2026-12-26
> **Updated:** 2026-12-26
> **Priority:** Medium
> **Tags:** OCR, performance, tap safety

## Problem

The package reader took a median 697 ms per saved screen in a 12-image comparison. The new worker took 294 ms in that run. Timings vary with load.

---

## What needs to happen

Compare the final worker against WinRT on saved screens, verify prices and tap targets, and check the deployed collector after merge. Keep images and comparison reports private.

---

## Key files

- [Worker](../towerpilot/ocr_engines/ppocr_worker.py) detects text, recognizes original pixels and caches exact matches.
- [OCR client](../towerpilot/ocr.py) preserves reading order and label coordinates.
- [Screen guards](../towerpilot/screens.py) reject priced tournament offers.
- [Claim tests](../tests/test_ocr_claims.py) and [tournament tests](../tests/test_ocr_tournament.py) exercise rendered screens through the real models.

---

## Context

At `3203bd5`, WinRT and the worker agreed on screen identity and target rectangles on 50 saved frames. Both returned unknown on 30. A later synthetic review found that sharing a row's highest coordinate could move a price outside the Store tile. The worker now keeps the original coordinates.

---

## Success criteria

- No new unsafe targets or lost purchase evidence on saved frames. Check claimable Store gifts, gem reveals, free relics, chests and tournament claims as real examples become available.
- Offline tests and CI pass. Confirm the deployed version is current and check a normal collector cycle.

---

## Verification

[PR #174](https://github.com/SwiggitySwerve/TowerPilot/pull/174) merged as `6b31538` after all nine checks passed. The Linux non-UI suite passed 3,403 tests and skipped 13. The Windows retest passed 271 focused tests.

On the final PR head, `df9b31e`, PP-OCR and WinRT agreed on screen names and navigation target rectangles across 40 saved frames. Matching navigation results alone missed a separate recovery problem. PP-OCR could read the Event Return bar behind a rejected Lycan Essence dialog. After the fix, both engines refused Return on the initial read, reread and dispatch frame with zero simulated taps. Each allowed one ordinary Event Return. The positive relic OK case used synthetic frames only.

The saved examples included matching Event claim targets and a gem reveal. A Guild chest target shifted seven pixels and stayed inside the chest. Both engines refused the tournament prize example. These results do not establish that every claimable screen works. Overlapping text during a fading popup still produced a merged cash reading.

---

## Live check

Windows reported version 2.9.2 (`3081feaf`) current, with battle progress and an automatic Battle History sync. Daily Missions verified two claims. A weekly chest went uncounted before popup recovery closed the reveal and returned to battle. The counting issue is under separate investigation.

Windows selects WinRT first by default. The live check confirms collector activity on the release. It does not establish which engine handled those claims or that PP-OCR ran live.
