"""Limits and delays shared by the routine engine and its workers (leaf: no towerpilot imports)."""
from __future__ import annotations

_STEP_DELAY_SEC = 1.0
_MAX_FAILURES = 4
_MAX_SCROLL_PAGES = 3
_MAX_CLAIMS_PER_RUN = 10
_MAX_UNVERIFIED_CLAIMS = 3
_MAX_RETURN_ATTEMPTS = 4
# After a claim tap: ticks to wait out a chest opening with nothing to tap, and taps (SKIP / dismiss) per claim
_REWARD_WAIT_TICKS = 8
_MAX_REWARD_TAPS = 3
# Live 2026-12-01/02: a tapped chest read unclaimed for ~6 s before its reward reveal opened; retapped about once a
# second, chests took 5 to 14 taps. Seconds from the last claim tap to wait for the reveal before settling the claim
# (Guild and Weekly Challenge chests).
_REVEAL_WAIT_SEC = 15.0
