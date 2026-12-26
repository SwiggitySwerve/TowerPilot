# Faster offline OCR
> **Status:** In Progress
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

At `3203bd5`, WinRT and the worker agreed on screen identity and target rectangles on 50 saved frames. Both returned unknown on 30. A later synthetic review found that sharing a row's highest coordinate could move a price outside the Store tile. The worker now keeps the original coordinates. Repeat the comparison after that change.

---

## Success criteria

- No new unsafe targets or lost purchase evidence on saved frames. Check claimable Store gifts, gem reveals, free relics, chests and tournament claims as real examples become available.
- Offline tests and CI pass. Confirm the deployed version is current and check a normal collector cycle.
