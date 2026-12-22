"""Battle Ad Gem, Floating Gem and Home rail Ad Gem collection and step functions.

Moved verbatim from towerpilot/collector.py; every method keeps `self` and its attribute names.
"""
from __future__ import annotations

import math
import time
from typing import Any

import numpy as np

from towerpilot import detectors, screens

_AD_SCAN_INTERVAL_SEC = 2.0
_SCAN_ERROR_LOG_EVERY_SEC = 300.0  # the same Ad Gem scan error is logged again at most this often (with a count)

_AD_COOLDOWN_SEC = 60.0

_AD_DEFAULT_TAP_POINT = (120, 680)

_HOME_AD_VERIFY_SEC = 2.0

_MENU_TAP_INSET_PX = 16

_FG_SCAN_INTERVAL_SEC = 1.5

_FG_COOLDOWN_SEC = 45.0
# A tap counts as a pickup only once the gem is seen gone: this many reads in a row without it (one read of a gem that is
# there finds it only about 60% of the time), the first a moment after the tap. Still there: tapped again, up to the
# limit. Live 2026-12-21: 702 logged pickups were about 533 gems, each miss waiting out the full cooldown.
_FG_VERIFY_DELAY_SEC = 2.0
_FG_CLEAR_READS = 5
_FG_MAX_TRIES = 5
_FG_VERIFY_LIMIT_SEC = 20.0  # a check takes about 10 s; not settled by then (a routine took the screen): an attempt
_FG_REREADS = 3  # fresh frames that miss a gem the preview shows, before tapping along its orbit instead

# Measured 2026-12-22 on 788 logged sightings and one recorded pass: a circle to within 1 px, clockwise at a steady 30
# deg/s (88 px/s), around one of two centres, half the ability row's shift apart (so probably the upgrade panel open
# and closed). A tap at the place the frame shows lands behind the gem by the frame's age: 48 taps missed one gem
# while a loaded machine took 2-3.6 s from the picture to the tap.
_FG_ORBIT_CENTER = (540, 800)
_FG_ORBIT_CENTERS = (_FG_ORBIT_CENTER, (540, 800 + detectors.REF_ABILITY_ROW_CLOSED_SHIFT / 2))

_FG_ORBIT_RADIUS = 169.0

_FG_ORBIT_DEG_PER_SEC = 30.0
_FG_ORBIT_TOLERANCE_PX = 12.0  # further off both circles: not a known orbit, so aimed at where it was seen
_FG_TOUCH_DELAY_SEC = 0.05  # from sending the tap to the finger down

_FG_ORBIT_ANGLE_DEG = 135.0

_FG_ORBIT_SPREAD_DEG = 6.0

_FG_ORBIT_JITTER = 0.03

_TIMER_SKIP_BACKOFF_SEC = 5.0

_FAILURE_BACKOFF_SEC = 5.0


class HarvestMixin:
    """Battle Ad Gem, Floating Gem and Home rail Ad Gem collection and step functions."""

    def _reset_timers(self, now: float) -> None:
        self.ad_next_timer_at = now + float(self._cfg["ad_gems"]["timer_interval_sec"])
        self.fg_next_timer_at = now + float(self._cfg["floating_gems"]["timer_interval_sec"])

    def _log_ad_scan_error(self, msg: str, exc: BaseException, now: float, **fields: Any) -> None:
        """An Ad Gem scan runs every _AD_SCAN_INTERVAL_SEC: with OCR down it logged one line each time (about 3,000 in
        the 2026-12-04 outage). Each distinct error is logged at most every _SCAN_ERROR_LOG_EVERY_SEC, with a count."""
        err = str(exc)
        repeats = self._ad_scan_errors.admit(err, now)
        if repeats is not None:
            self.log(f"{msg}: {err}{repeats}", event="ad_gem_error", trigger="ocr", error=err, **fields)

    def _fail_ad_attempt(self) -> None:
        self.ad_pending_due_at = None
        self.ad_visible_hit = None
        self.ad_cooldown_until = max(self.ad_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)

    def _collect_ad_gem(self, *, trigger: str, rect: tuple[int, int, int, int] | None = None) -> bool:
        """Verify live battle on a fresh ADB frame, then tap Ad Gem."""
        if self._stop_event.is_set():
            return False
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self.ad_status = "capture error"
            self._fail_ad_attempt()
            self.log(f"Ad Gem capture failed: {exc}", event="ad_gem_error", trigger=trigger, error=str(exc))
            return False

        ok, why = self._check_safety_guard(fresh, check_foreground=True, input_display=input_display)
        if not ok:
            self.ad_status = f"skipped ({why})"
            self._fail_ad_attempt()
            self.log(f"Ad Gem skipped ({trigger}): {why}", event="ad_gem_skipped", trigger=trigger, reason=why)
            if trigger == "timer":
                self.ad_next_timer_at = time.monotonic() + _TIMER_SKIP_BACKOFF_SEC
            return False

        target_rect = rect
        if trigger == "ocr":
            try:
                confirmed = detectors.detect_ad_gem(fresh)
            except Exception as exc:
                self.ad_status = "ocr error"
                self._fail_ad_attempt()
                self.log(f"Ad Gem OCR recheck failed: {exc}", event="ad_gem_error", trigger=trigger, error=str(exc))
                return False
            if confirmed is None:
                self._fail_ad_attempt()
                self.ad_status = "offer gone"
                self.log("Ad Gem disappeared before tap", event="ad_gem_gone", trigger=trigger)
                return False
            target_rect = confirmed.rect
            self.ad_visible_hit = confirmed

        if target_rect is not None:
            pt = detectors.sample_ad_gem_point(target_rect, fresh.shape, rng=self._rng)
            if pt is None:
                self._fail_ad_attempt()
                self.ad_status = "skipped (in_ability_row)"
                self.log(f"Skipped ad_gem:{trigger}: in_ability_row", event="tap_skipped",
                         reason=f"ad_gem:{trigger}", why="in_ability_row", rect=list(target_rect))
                return False
        else:
            sx, sy = detectors.scale_point(_AD_DEFAULT_TAP_POINT, fresh.shape)
            pt = (int(round(sx)), int(round(sy)))

        res = self._dispatch_tap(
            pt,
            fresh,
            reason=f"ad_gem:{trigger}",
            input_display=input_display,
            display_resolved=True,
        )
        if res is None:
            self._fail_ad_attempt()
            return False

        now = time.monotonic()
        self.ad_cooldown_until = now + _AD_COOLDOWN_SEC
        self.ad_next_timer_at = now + float(self._cfg["ad_gems"]["timer_interval_sec"])
        self.ad_pending_due_at = None
        self.ad_visible_hit = None
        if trigger == "timer":
            self.ad_status = "timer tapped"
            self.log(
                f"Ad Gem timer tap at {res['x']},{res['y']}",
                event="ad_gem_attempted",
                trigger=trigger,
                x=res["x"],
                y=res["y"],
            )
        else:
            self.ad_count += 1
            self.ad_status = "collected"
            self.log(
                f"Ad Gem collected ({trigger}) at {res['x']},{res['y']}",
                event="ad_gem_collected",
                trigger=trigger,
                x=res["x"],
                y=res["y"],
                count=self.ad_count,
            )
        return True

    def _collect_floating_gem(
        self,
        *,
        trigger: str,
        detected: detectors.FloatingGemHit | None = None,
    ) -> bool:
        """Verify live battle on a fresh ADB frame before EACH tap in the burst."""
        if self._stop_event.is_set():
            return False
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self.fg_status = "capture error"
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            self.log(f"Floating Gem capture failed: {exc}", event="floating_gem_error", trigger=trigger, error=str(exc))
            return False

        ok, why = self._check_safety_guard(fresh, check_foreground=True, input_display=input_display)
        if not ok:
            self.fg_status = f"skipped ({why})"
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            self.log(f"Floating Gem skipped ({trigger}): {why}", event="floating_gem_skipped", trigger=trigger, reason=why)
            if trigger == "timer":
                self.fg_next_timer_at = time.monotonic() + _TIMER_SKIP_BACKOFF_SEC
            return False

        center = detectors.scale_point(_FG_ORBIT_CENTER, fresh.shape)
        radius = _FG_ORBIT_RADIUS * (fresh.shape[1] / detectors.REF_W)

        points: list[tuple[int, int]]
        fresh_hit = detectors.detect_floating_gem(fresh) if detected is not None else None
        orbits = self._gem_orbits(fresh_hit.center, fresh.shape) if fresh_hit is not None else []
        if detected is not None and (fresh_hit is None or len(orbits) > 1) and self._fg_rereads < _FG_REREADS - 1:
            self._fg_rereads += 1
            self.fg_status = "aiming"
            return False  # the next scan reads it again: a guess along the orbit misses more than half the time
        self._fg_rereads = 0
        if fresh_hit is not None:
            points = [self._lead_gem(fresh_hit.center, orbits[0]) if len(orbits) == 1 else fresh_hit.center]
        else:
            orbit_r = radius
            if detected is not None:
                measured_r = math.hypot(detected.center[0] - center[0], detected.center[1] - center[1])
                if measured_r >= 30:
                    orbit_r = measured_r
            points = detectors.orbit_tap_points(
                center,
                orbit_r,
                _FG_ORBIT_ANGLE_DEG,
                self._fg_taps_per_burst,
                _FG_ORBIT_SPREAD_DEG,
                _FG_ORBIT_JITTER,
                rng=self._rng,
            )

        tapped = []
        current_frame = fresh
        for idx, pt in enumerate(points):
            if self._stop_event.is_set():
                break
            if idx > 0:
                try:
                    current_frame, input_display = self._grab_verified_frame()
                except Exception as exc:
                    self.log(
                        f"Floating Gem burst aborted on capture: {exc}",
                        event="floating_gem_error",
                        trigger=trigger,
                        error=str(exc),
                    )
                    break
                ok_step, why_step = self._check_safety_guard(
                    current_frame,
                    check_foreground=True,
                    input_display=input_display,
                )
                if not ok_step:
                    self.fg_status = f"aborted ({why_step})"
                    self.log(
                        f"Floating Gem burst aborted ({trigger}): {why_step}",
                        event="floating_gem_skipped",
                        trigger=trigger,
                        reason=why_step,
                    )
                    break
            res = self._dispatch_tap(
                pt,
                current_frame,
                reason=f"floating_gem:{trigger}",
                input_display=input_display,
                display_resolved=True,
            )
            if res is not None:
                tapped.append(res)

        if not tapped:
            self.fg_cooldown_until = max(self.fg_cooldown_until, time.monotonic() + _FAILURE_BACKOFF_SEC)
            return False

        now = time.monotonic()
        self.fg_next_timer_at = now + float(self._cfg["floating_gems"]["timer_interval_sec"])
        if trigger == "timer":
            self.fg_cooldown_until = now + _FG_COOLDOWN_SEC
            self.fg_status = "timer tapped"
            self.log(
                f"Floating Gem timer tap ({len(tapped)} tap{'s' if len(tapped) != 1 else ''})",
                event="floating_gem_attempted",
                trigger=trigger,
                points=[[r["x"], r["y"]] for r in tapped],
            )
        else:
            self._fg_tapped_at, self._fg_clear_reads = now, 0
            self._fg_tries += 1
            self._fg_points += [[r["x"], r["y"]] for r in tapped]
            self.fg_cooldown_until = now + _FG_VERIFY_DELAY_SEC
            self.fg_status = "checking"
        return True

    @staticmethod
    def _gem_orbits(seen: tuple[int, int], shape: tuple[int, ...]) -> list[tuple[float, float]]:
        """The centres of the known orbits through `seen`: both where the two circles touch (one frame cannot tell
        them apart there, and the gem moves in opposite directions), none off them."""
        scale = shape[1] / detectors.REF_W
        centers = [detectors.scale_point(c, shape) for c in _FG_ORBIT_CENTERS]
        return [
            (cx, cy)
            for cx, cy in centers
            if abs(math.hypot(seen[0] - cx, seen[1] - cy) - _FG_ORBIT_RADIUS * scale) <= _FG_ORBIT_TOLERANCE_PX * scale
        ]

    def _lead_gem(self, seen: tuple[int, int], orbit: tuple[float, float]) -> tuple[int, int]:
        """Where a gem seen at `seen` on this thread's fresh ADB frame is by the time a tap sent now lands."""
        taken_at = getattr(self._frames, "adb_frame_taken_at", None)
        if taken_at is None:
            return seen
        cx, cy = orbit
        dx, dy = seen[0] - cx, seen[1] - cy
        radius = math.hypot(dx, dy)
        lead_sec = max(0.0, time.monotonic() - taken_at) + _FG_TOUCH_DELAY_SEC
        angle = math.atan2(dy, dx) + math.radians(_FG_ORBIT_DEG_PER_SEC * lead_sec)  # y grows downward: clockwise
        return int(round(cx + radius * math.cos(angle))), int(round(cy + radius * math.sin(angle)))

    def _reset_fg_check(self) -> None:
        self._fg_tapped_at: float | None = None  # a tap whose result is not settled yet
        self._fg_clear_reads = self._fg_tries = self._fg_rereads = 0
        self._fg_points: list[list[int]] = []

    def _settle_floating_gem(self, *, collected: bool, now: float) -> None:
        """End the check of the tapped gem: a pickup, or only an attempt."""
        n = len(self._fg_points)
        taps = f"{n} tap{'s' if n != 1 else ''}"
        if collected:
            self.fg_count += 1
            self.log(f"Floating Gem collected (vision, {taps})", event="floating_gem_collected", trigger="vision",
                     points=self._fg_points, count=self.fg_count)
        else:
            self.log(f"Floating Gem not confirmed collected (vision, {taps})", event="floating_gem_attempted",
                     trigger="vision", points=self._fg_points)
        self._reset_fg_check()
        self.fg_cooldown_until = now + _FG_COOLDOWN_SEC
        self.fg_status = "collected" if collected else "not collected"

    def _check_tapped_gem(self, hit: detectors.FloatingGemHit | None, now: float) -> bool:
        """One read after a tap: True when the gem is still there and should be tapped again."""
        if now - self._fg_tapped_at > _FG_VERIFY_LIMIT_SEC:
            self._settle_floating_gem(collected=False, now=now)
            if hit is not None:
                self.fg_cooldown_until = now  # still on the field: the next scan starts over with it
        elif hit is None:
            self._fg_clear_reads += 1
            self._fg_rereads = 0
            self.fg_status = "checking"
            if self._fg_clear_reads >= _FG_CLEAR_READS:
                self._settle_floating_gem(collected=True, now=now)
        else:
            self._fg_clear_reads = 0
            if self._fg_rereads == 0:  # once per miss, not per read of the same one
                self.log(f"Floating Gem still there after tap {self._fg_tries}", event="floating_gem_missed",
                         tries=self._fg_tries, center=list(hit.center))
            if self._fg_tries < _FG_MAX_TRIES:
                return True
            self._settle_floating_gem(collected=False, now=now)
        return False

    def _step_ad_gems(self, frame: np.ndarray, now: float) -> None:
        ad_cfg = self._cfg["ad_gems"]
        if not ad_cfg["enabled"]:
            self.ad_status = "off"
            return
        if now < self.ad_cooldown_until:
            self.ad_status = f"cooldown ({int(self.ad_cooldown_until - now)}s)"
            return

        mode = self._cfg["mode"]
        if mode == "ocr":
            if self.ad_pending_due_at is not None:
                if now >= self.ad_pending_due_at:
                    rect = self.ad_visible_hit.rect if self.ad_visible_hit is not None else None
                    self._collect_ad_gem(trigger="ocr", rect=rect)
                    return
                self.ad_status = f"tapping in {self.ad_pending_due_at - now:.1f}s"
                return

            if now - self.ad_last_scan >= _AD_SCAN_INTERVAL_SEC:
                self.ad_last_scan = now
                try:
                    hit = detectors.detect_ad_gem(frame)
                except Exception as exc:
                    self.ad_status = "ocr error"
                    self._log_ad_scan_error("Ad Gem OCR failed", exc, now)
                    hit = None
                if hit is not None:
                    self.ad_visible_hit = hit
                    dmin, dmax = self._ad_delay_sec
                    delay = self._rng.uniform(float(dmin), float(dmax))
                    self.ad_pending_due_at = now + delay
                    self.ad_status = f"tapping in {delay:.1f}s"
                    self.log(
                        f"Ad Gem spotted ({hit.text}), tapping in {delay:.1f}s",
                        event="ad_gem_spotted",
                        ocr_text=hit.text,
                        rect=list(hit.rect),
                        delay_sec=round(delay, 2),
                    )
                    if delay <= 0.05:
                        self._collect_ad_gem(trigger="ocr", rect=hit.rect)
                    return
                self.ad_visible_hit = None

            self.ad_status = "watching"
            return

        if now >= self.ad_next_timer_at:
            self._collect_ad_gem(trigger="timer")
            return
        self.ad_status = "timer armed"

    def _clear_home_ad_gem(self) -> None:
        self._home_ad_due_at = None
        self._home_ad_verify_at = None

    def _settle_home_ad_gem_for_battle(self) -> None:
        """Battle took the screen: drop a pending Home tap; a tap awaiting its check stays unverified."""
        if self._home_ad_verify_at is not None:
            self.ad_cooldown_until = max(self.ad_cooldown_until, time.monotonic() + _AD_COOLDOWN_SEC)
            self.log(
                "Home Ad Gem claim unverified (battle started)",
                event="ad_gem_unverified",
                context="home",
                reason="battle_started",
            )
        self._clear_home_ad_gem()

    def _step_home_ad_gem(self, frame: np.ndarray, now: float, *, waiting_why: str) -> None:
        """Off-battle harvest: claim the Home rail Ad Gem, the Home-screen form of the battle Ad Gem."""
        if not self._cfg["ad_gems"]["enabled"]:
            self._clear_home_ad_gem()
            self.ad_status = "off"
            return
        if self._home_ad_verify_at is not None:
            if now >= self._home_ad_verify_at:
                self._verify_home_ad_gem()
            else:
                self.ad_status = "verifying (home)"
            return
        if now < self.ad_cooldown_until:
            self.ad_status = f"cooldown ({int(self.ad_cooldown_until - now)}s)"
            return
        if self._cfg["mode"] != "ocr":
            self.ad_status = f"waiting ({waiting_why})"
            return
        if self._home_ad_due_at is not None:
            if now >= self._home_ad_due_at:
                self._collect_home_ad_gem()
                return
            self.ad_status = f"tapping in {self._home_ad_due_at - now:.1f}s (home)"
            return
        if now - self.ad_last_scan < _AD_SCAN_INTERVAL_SEC:
            return
        self.ad_last_scan = now
        try:
            hit = detectors.detect_ad_gem(frame, search_roi=detectors.REF_HOME_AD_GEM_ROI)
            on_home = hit is not None and screens.identify(frame).name == "home"
        except Exception as exc:
            self.ad_status = "ocr error"
            self._log_ad_scan_error("Home Ad Gem OCR failed", exc, now, context="home")
            return
        if hit is None:
            self.ad_status = "watching (off-battle)"
            return
        if not screens.validate_home_ad_gem(hit.text, hit.rect, frame.shape):
            self.ad_status = "waiting (label not allowed)"
            return
        if not on_home:
            self.ad_status = "waiting (not home)"
            return
        dmin, dmax = self._ad_delay_sec
        delay = self._rng.uniform(float(dmin), float(dmax))
        self._home_ad_due_at = now + delay
        self.ad_status = f"tapping in {delay:.1f}s (home)"
        self.log(
            f"Home Ad Gem spotted ({hit.text}), tapping in {delay:.1f}s",
            event="ad_gem_spotted",
            context="home",
            ocr_text=hit.text,
            rect=list(hit.rect),
            delay_sec=round(delay, 2),
        )
        if delay <= 0.05:
            self._collect_home_ad_gem()

    def _fail_home_ad_gem(self, status: str, msg: str, **fields: Any) -> None:
        self._clear_home_ad_gem()
        self._fail_ad_attempt()
        self.ad_status = status
        self.log(msg, context="home", **fields)

    def _collect_home_ad_gem(self) -> None:
        """Menu tap: fresh ADB frame, game in front, identified Home, re-detected CLAIM, 16px inset."""
        self._home_ad_due_at = None
        try:
            fresh, input_display = self._grab_verified_frame()
        except Exception as exc:
            self._fail_home_ad_gem("capture error", f"Home Ad Gem capture failed: {exc}", event="ad_gem_error", error=str(exc))
            return
        fg_ok, fg_why = self._check_foreground(input_display)
        if not fg_ok:
            self._fail_home_ad_gem(
                f"skipped ({fg_why})", f"Home Ad Gem skipped: {fg_why}", event="ad_gem_skipped", reason=fg_why
            )
            return
        try:
            screen_name = screens.identify(fresh).name
            hit = detectors.detect_ad_gem(fresh, search_roi=detectors.REF_HOME_AD_GEM_ROI) if screen_name == "home" else None
        except Exception as exc:
            self._fail_home_ad_gem("ocr error", f"Home Ad Gem OCR recheck failed: {exc}", event="ad_gem_error", error=str(exc))
            return
        if screen_name != "home":
            self._fail_home_ad_gem(
                "skipped (not home)", f"Home Ad Gem skipped: screen is {screen_name}", event="ad_gem_skipped", reason="not_home"
            )
            return
        if hit is None:
            self._fail_home_ad_gem("offer gone", "Home Ad Gem disappeared before tap", event="ad_gem_gone")
            return
        if not screens.validate_home_ad_gem(hit.text, hit.rect, fresh.shape):
            self._fail_home_ad_gem(
                "skipped (label not allowed)",
                f"Home Ad Gem skipped: label {hit.text!r} at {list(hit.rect)} not allowed",
                event="ad_gem_skipped",
                reason="label_not_allowed",
            )
            return
        pt = detectors.sample_interior_point(hit.rect, inset_px=_MENU_TAP_INSET_PX, rng=self._rng)
        res = self._dispatch_menu_tap(pt, fresh, reason="ad_gem:home", input_display=input_display)
        if res is None:
            self._clear_home_ad_gem()
            self._fail_ad_attempt()
            return
        self._home_ad_verify_at = time.monotonic() + _HOME_AD_VERIFY_SEC
        self.ad_status = "verifying (home)"
        self.log(
            f"Home Ad Gem tapped at {res['x']},{res['y']}",
            event="ad_gem_tapped",
            context="home",
            x=res["x"],
            y=res["y"],
        )

    def _verify_home_ad_gem(self) -> None:
        """Post-condition: still on Home and the CLAIM button is gone. Only then does it count."""
        self._home_ad_verify_at = None
        self.ad_cooldown_until = time.monotonic() + _AD_COOLDOWN_SEC
        try:
            fresh, _input_display = self._grab_verified_frame()
            screen_name = screens.identify(fresh).name
            still_there = detectors.detect_ad_gem(fresh, search_roi=detectors.REF_HOME_AD_GEM_ROI) is not None
        except Exception as exc:
            self.ad_status = "unverified (home)"
            self.log(f"Home Ad Gem claim unverified: {exc}", event="ad_gem_unverified", context="home", error=str(exc))
            return
        if screen_name == "home" and not still_there:
            self.ad_count += 1
            self.ad_status = "collected (home)"
            self.log(
                "Ad Gem collected (home)",
                event="home_ad_gem_collected",
                trigger="ocr",
                context="home",
                count=self.ad_count,
            )
            return
        why = "button_still_shown" if screen_name == "home" else f"screen_{screen_name}"
        self.ad_status = "unverified (home)"
        self.log(f"Home Ad Gem claim unverified ({why})", event="ad_gem_unverified", context="home", reason=why)

    def _step_floating_gems(self, frame: np.ndarray, now: float) -> None:
        fg_cfg = self._cfg["floating_gems"]
        if not fg_cfg["enabled"]:
            self.fg_status = "off"
            return
        if now < self.fg_cooldown_until:
            self.fg_status = f"cooldown ({int(self.fg_cooldown_until - now)}s)"
            return

        mode = self._cfg["mode"]
        if mode == "ocr":
            if now - self.fg_last_scan >= _FG_SCAN_INTERVAL_SEC:
                self.fg_last_scan = now
                hit = detectors.detect_floating_gem(frame)
                if self._fg_tapped_at is not None:
                    if self._check_tapped_gem(hit, now):
                        self._collect_floating_gem(trigger="vision", detected=hit)
                    return
                if hit is not None:
                    if self._fg_rereads == 0:
                        self.log(
                            f"Floating Gem spotted (score {hit.score})",
                            event="floating_gem_spotted",
                            score=hit.score,
                            center=list(hit.center),
                        )
                    self._collect_floating_gem(trigger="vision", detected=hit)
                    return
                self._fg_rereads = 0
            if self._fg_tapped_at is None:
                self.fg_status = "watching"
            return

        if now >= self.fg_next_timer_at:
            self._collect_floating_gem(trigger="timer")
            return
        self.fg_status = "timer armed"
