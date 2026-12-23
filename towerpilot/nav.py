"""Menu navigation state machine for verified off-battle transitions.

Owns out-of-battle screen tracking, single-tap-per-tick execution, unified
fresh-ADB + foreground + allowlisted-target verification, post-condition checks
with 3-strike abort-and-hold, and modular profile execution.
"""
from __future__ import annotations

import random
import re
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable

import cv2
import numpy as np

from towerpilot import detectors, ocr, profiles, reference_frames, run_rules, screens
from towerpilot.enums import (
    NAV_STATE_IN_BATTLE, NAV_STATE_OFF, HoldReason,
)
from towerpilot.error_throttle import ErrorLogThrottle
from towerpilot.gates import FrameRefusal, verified_frame
from towerpilot.input import TapRefused
from towerpilot.profiles import ProfileStore
from towerpilot.routines import geometry

_PRESET_NUM_RE = re.compile(r"preset\s*(\d+)", re.IGNORECASE)
_MAX_STEP_FAILURES = 3
_MAX_TIER_STEPS = 25
_CEILING_STALL_THRESHOLD = 2
_HARD_NAV_HOLDS = HoldReason.HARD
# The UPDATE AVAILABLE dialog's 3-strike hold ends when another screen is read, or once the dialog's layout has been
# missing from the frame this long (an OCR outage or a screen nothing recognises never wedges it)
_UPDATE_POPUP_GONE_SEC = 30.0
_TOURNEY_CLOSED_CHECK_SEC = 60.0  # with Run Flow off: how often a fresh read looks for the entered tournament's close
# Screen OCR failing this long makes GAME STATS recognisable by its layout alone, for its HOME tap only (the run is
# over; CLAUDE.md rule 3). RETRY, and every other screen, still need their text read.
_PIXEL_STATS_AFTER_SEC = 60.0
_OCR_ERROR_LOG_EVERY_SEC = 300.0  # the same identify error is logged again at most this often (with a count)
_HOME_START_KEYS = ("home_battle", "tournament_open")  # the taps that start the next battle from Home
# nav not stepped this long (a scan or routine owned the screen, Harvesting was off): Home was not watched meanwhile
_WATCH_GAP_SEC = 15.0
_CALENDAR_MAX_CLAIMS = 3  # login calendar CLAIM taps per visit; one still offered after them is left by its X
_FREE_TICKET_MAX_CLAIMS = 3  # Free Ticket dialog CLAIM taps per visit; one that comes back after them holds
_FREE_TICKET_REVEAL_SEC = 60.0  # outside an entry, the ticket reveal is nav's only this long after the dialog's CLAIM
_CALENDAR_REVEAL_SEC = 60.0  # a reward reveal is the calendar's only this long after its CLAIM tap


class ScreenUnread(Exception):
    """GAME STATS is on the frame by its layout, but OCR read nothing on it: an OCR failure, not an unknown screen."""


@dataclass
class VerifiedTapContext:
    """Callbacks injected by GemCollector so MenuNavigator stays decoupled from ADB/Tapper."""

    grab_verified_frame: Callable[[], tuple[np.ndarray, int | None]]
    check_foreground: Callable[[int | None], tuple[bool, str]]
    tap: Callable[..., dict[str, Any] | None]
    log: Callable[..., Any]
    notify: Callable[[str, str], None]
    stop_event: threading.Event
    rng: random.Random
    now_local_fn: Callable[[], datetime]
    delay_sec: tuple[float, float] = (2.0, 4.0)
    # A battle start from Home (BATTLE, or the open tournament's trophy) waits at least this long after Home is seen,
    # and is cancelled if the screen leaves Home or Auto Re-Battle goes off meanwhile
    home_start_delay_sec: float = 0.0
    scan_interval_sec: float = 3.0
    cooldown_sec: float = 15.0
    menu_cooldown_sec: float = 1.5
    failure_backoff_sec: float = 5.0
    # The person is using the game (runtime/user_hold.py): a refused tap is theirs, not a failed step
    paused: Callable[[], bool] = lambda: False
    # Take the screen to update the game from the Play Store (app_updater.py); False when it cannot or tried lately
    start_app_update: Callable[[Callable[[], bool]], bool] = lambda _confirm: False


def _flow_any_enabled(flow_cfg: dict[str, Any]) -> bool:
    return bool(
        flow_cfg.get("auto_home")
        or flow_cfg.get("auto_battle")
        or flow_cfg.get("auto_retry")
        or flow_cfg.get("auto_resume")
    )


def _preset_target_name(screen_name: str, preset_label: str | None) -> str | None:
    m = _PRESET_NUM_RE.search(preset_label or "")
    if not m:
        return None
    num = int(m.group(1))
    if (screen_name == "cards" and 1 <= num <= 5) or (screen_name == "modules" and num in (1, 2)):
        return f"preset_{num}"
    return None


def run_outlook(
    *, running: bool, flow: dict[str, Any], screen: str, resume_pending: bool, hold_reason: str | None,
    pending_start: bool, next_hold: str | None, tier_hold: str | None,
    retry_ok: bool, run_settled: bool, foreground_blocker: str | None, scan_queued: bool,
) -> dict[str, Any]:
    """Pure status-time answer to "will a battle start after this run, and if not, why".

    `will_start` is False only where `step` refuses for the same toggle, stored fact or hold function result;
    anything nav would decide from a frame it has not seen yet is None (unknown), never False. Until the run is
    settled (credited from GAME STATS with its tier read) that means toggles only: nav re-judges holds, tier and
    RETRY on every GAME STATS scan, and crediting can queue a `then` profile.
    """
    auto_home, auto_battle = bool(flow.get("auto_home")), bool(flow.get("auto_battle"))
    auto_retry, auto_resume = bool(flow.get("auto_retry")), bool(flow.get("auto_resume"))

    def out(will_start: bool | None, route: str, code: str, text: str) -> dict[str, Any]:
        return {"will_start": will_start, "route": route, "code": code, "text": text}

    if not running:
        return out(False, "none", "harvest_off", "Gem Harvesting is off")
    if not (_flow_any_enabled(flow) or scan_queued):
        return out(False, "none", "flow_off", "Run Flow is off")
    if pending_start:
        return out(None, "home_battle", "confirming_start", "Confirming the BATTLE start")
    if foreground_blocker:
        return out(None, "unknown", "foreground_blocked", f"Game window covered ({foreground_blocker})")
    if screen in ("home", "welcome_back") and resume_pending:
        if auto_resume:
            return out(True, "resume", "resume", "RESUME next")
        return out(False, "none", "auto_resume_off", "RESUME is showing and Crash Auto-Resume is off")
    if hold_reason in _HARD_NAV_HOLDS:
        return out(False, "none", "nav_hold", f"Holding ({hold_reason})")
    if scan_queued:
        return out(None, "unknown", "scan_queued", "Inventory scan first")
    in_run = screen == "battle" or not run_settled
    if screen in ("battle", "game_stats"):
        if auto_retry and retry_ok:
            return out(True, "retry_likely", "retry", "RETRY after this run")
        if in_run and (auto_retry or (auto_home and auto_battle)):
            return out(None, "unknown", "run_in_progress", "Decided when this run ends")
        if not auto_home:
            if next_hold and not in_run:
                return out(False, "none", "next_hold", f"No new battle after this run: next run holds ({next_hold})")
            if auto_retry and tier_hold:
                return out(False, "none", "tier_hold", f"No new battle after this run: {tier_hold}")
            return out(False, "none", "auto_home_off", "No new battle after this run: stays on GAME STATS")
    elif screen not in ("home", "cards", "modules"):
        return out(None, "unknown", "screen_unknown", "Screen not recognized yet")
    if not auto_battle:
        return out(False, "none", "auto_battle_off", "No new battle after this run: Auto Re-Battle is off")
    if next_hold:
        return out(False, "none", "next_hold", f"No new battle after this run: next run holds ({next_hold})")
    if hold_reason:  # a hold nav re-derives every scan (preset missing, no path, ...): not decided here
        return out(None, "unknown", "holding", f"Holding ({hold_reason})")
    return out(True, "home_battle", "home_battle", "BATTLE from Home after this run")


_CAPTURE_MIN_GAP_SEC = 10.0
_CAPTURE_SAME_FRAME_DIFF = 4.0  # mean grey-level difference of 36x80 thumbnails below which a frame is a repeat
_CAPTURE_KEEP = 200  # newest frames kept; older ones are deleted after each save (about 2 MB each)


class MenuNavigator:
    """State machine owning out-of-battle screen tracking and verified menu taps."""

    def __init__(
        self,
        ctx: VerifiedTapContext,
        *,
        identify_fn: Callable[[np.ndarray], screens.Screen] | None = None,
    ) -> None:
        self._ctx = ctx
        self._identify_fn = identify_fn

        self.current_screen: str = "unknown"
        self.resume_pending: bool = False  # the last identified Home showed RESUME, or the WELCOME BACK dialog (a saved run)
        self.nav_state: str = NAV_STATE_OFF
        self.hold_reason: str | None = None
        self._last_hold_reason: str | None = None

        self.verified_cards_preset: str | None = None
        self.verified_modules_preset: str | None = None
        self.ceiling_tier_reached: bool = False
        self.tier_stall_count: int = 0
        self.step_failures: int = 0

        self.last_scan: float = 0.0
        self.cooldown_until: float = 0.0
        self.pending_action: tuple[str, Any, float] | None = None
        # When Home was reached (nav's own tap onto it, or the first Home read since another screen): the Home start
        # delay counts from here, so nav's post-tap cooldown is part of it
        self._home_reached_at: float | None = None
        self._last_step_at: float | None = None
        self.runs_restarted: int = 0
        self.current_tier: int | None = None
        self._save_fail_notified: bool = False
        # (profile_id, previous_id) of a BATTLE tap whose ADB dispatch failed: it may or may not have reached the
        # game, so it is settled from the next verified frame (settle_pending_start) before nav does anything else.
        self._pending_start: tuple[str, str | None] | None = None
        self.settled_run_credited = False

        self._expected_next: tuple[str, ...] | None = None
        self._expected_from: str | None = None
        self._expected_target: str | None = None
        self._expected_tier_step: tuple[str, int | None, bool] | None = None
        self._expected_preset: tuple[str, str] | None = None
        self._tier_steps_taken: int = 0
        self._last_tournament_open: bool = False
        # Whether Home was seen since the last battle (None: neither seen since startup). A Tournament leaderboard is
        # closed only when it follows a battle with no Home between, or nav's own verified TOURNAMENT STATS OK tap.
        self._home_since_battle: bool | None = None
        # nav's own verified tap opened this leaderboard: TOURNAMENT STATS OK, or the trophy that opened a prize screen
        self._tourney_ok_tapped: bool = False
        self._tourney_offer_notified: bool = False  # once per dialog
        self._tourney_prize_notified: bool = False  # once per prize screen
        # The Tournament ID whose prize CLAIM nav sent: never again for it (a stale battle preview cannot re-arm it)
        self._tourney_prize_claimed_id: str | None = None
        self._tourney_entry_profile: str | None = None
        self._tourney_ticket_profile: str | None = None
        self._tourney_ticket_held = False
        # This open tournament was entered (or its ticket tap sent): no further entry until a fresh ADB Home shows it
        # closed. A verified entry and a released hold (Unstick, Harvesting OFF) both keep it: one ticket per tournament.
        self._tourney_ticket_tried = False
        # The store's copy of that limit (tournament_entry, it survives a restart) as last read, and a release a
        # verified closed Home made that is not saved yet
        self._tourney_entered_stored = False
        self._tourney_release_pending = False
        self._run_end_home_route = False  # End Stats -> Home and BATTLE are on: a run end can go Home and start there
        # nav left a screen it opened without entering: no trophy until a battle starts or a verified closed Home
        # (in memory only: it never authorizes a tap, it only stops a trophy/Return loop)
        self._tourney_recheck_after_run = False
        # nav's own Return went out from this screen: the next identified read checks it is gone
        self._own_return_check: str | None = None
        # nav's entry episode: the last tap it sent ("trophy", "claim" for the free ticket, "join" for the pre-join
        # BATTLE; None outside one), when (monotonic), and the store record it reserved before its join BATTLE
        self._tourney_step: str | None = None
        self._tourney_tap_at = float("-inf")
        self._tourney_reservation: dict[str, Any] | None = None
        # A battle the person started during a held entry could not be saved: no tournament until it is (retried every
        # tick) or a verified closed Home
        self._person_entry_unsaved = False
        self._tourney_closed_checked_at: float = float("-inf")
        # The last fresh ADB frame that passed the foreground check (kept through an OCR error), None after a read
        # whose capture or foreground check failed
        self._last_verified_frame: np.ndarray | None = None
        self._last_capture_at: float = float("-inf")
        self._last_capture_thumb: np.ndarray | None = None
        self._active_profile_id: str | None = None
        self._last_hold_profile: dict[str, Any] | None = None
        self._ocr_fail_since: float | None = None  # first of an unbroken run of failed screen reads
        self._ocr_error_log = ErrorLogThrottle(_OCR_ERROR_LOG_EVERY_SEC)
        self._pixel_stats_armed = False  # GAME STATS was recognised by layout in this OCR outage
        self._stats_unread_saved = False  # this outage's first GAME STATS frame OCR could not read is saved
        self._update_popup_held = False  # the hold is the UPDATE AVAILABLE dialog's 3-strike hold
        # nav has tapped (or scheduled) the dialog's X and not yet read another screen since: its 3-tap budget is live
        self._update_popup_cycle = False
        self._update_popup_gone_since: float | None = None  # in a cycle: when its layout was last missing, unbroken
        self._end_free_ticket_visit()
        self._end_calendar_visit()

    name = "navigator"

    def _pixel_game_stats(self, frame: np.ndarray) -> screens.Screen | None:
        """GAME STATS by its layout alone, with HOME as its only target; see _PIXEL_STATS_AFTER_SEC."""
        hit = detectors.game_stats_layout(frame)
        if hit is None:
            return None
        home = screens.Target("home", hit.home, "HOME", ("home",))
        if not screens.validate_target("game_stats", home, frame.shape):
            return None
        return screens.Screen("game_stats", {"has_retry": False, "pixel_only": True}, {"home": home})

    def _pixel_ready(self, now: float) -> bool:
        return self._ocr_fail_since is not None and now - self._ocr_fail_since >= _PIXEL_STATS_AFTER_SEC

    def _note_identify_error(self, exc: BaseException, now: float) -> None:
        """Start (or continue) the outage clock and log the error, each distinct one at most every
        _OCR_ERROR_LOG_EVERY_SEC (with how often it repeated), whichever path read the screen."""
        if self._ocr_fail_since is None:
            self._ocr_fail_since = now
        err = str(exc)
        repeats = self._ocr_error_log.admit(err, now)
        if repeats is not None:
            self._ctx.log(f"Screen identify OCR failed: {err}{repeats}", event="auto_restart_error", error=err)

    @staticmethod
    def _dialog_shows_refusal(frame: np.ndarray, layout: detectors.StatsLayout) -> bool | None:
        """Whether OCR reads offer, promo, gem-price or denylisted text (screens.is_refusal_text) in the screen header
        or inside the GAME STATS dialog's own box, never the screen behind it (its CLAIM buttons). The dialog's own
        text ("GAME STATS ... HOME RETRY") is no refusal. None when this read fails: inconclusive, never a go-ahead."""
        dx, dy, dw, dh = layout.dialog
        pad = max(2, int(round(16 * frame.shape[1] / detectors.REF_W)))
        hx, hy, hw, hh = detectors.scale_rect(screens.REF_SCREEN_HEADER, frame.shape)
        crops = [frame[hy : hy + hh, hx : hx + hw], frame[dy + pad : dy + dh - pad, dx + pad : dx + dw - pad]]
        try:
            batches = ocr.read_lines(crops, scale=2.0, timeout=3.0)
        except ocr.ERRORS:
            return None
        if len(batches) != 2:
            return None
        header, dialog = batches
        return screens.is_refusal_text(" ".join(t for _, _, t in header)) or screens.stats_dialog_refused(
            dialog, home_y=layout.home[1] - dy - pad, sy=frame.shape[0] / detectors.REF_H,
        )

    def _read_screen(self, frame: np.ndarray, now: float) -> screens.Screen:
        """identify(), with every failed read (an OCR error, or nothing read on a GAME STATS layout) kept on the
        outage clock and logged; a real read ends the outage."""
        try:
            screen = self._identify_screen(frame)
            if screen.name == "unknown" and not screen.facts and now - self._calendar_claimed_at <= _CALENDAR_REVEAL_SEC:
                lines = ocr.read_lines([frame], scale=2.0, timeout=2.5)
                screen = geometry.calendar_reveal(lines[0] if lines else [], frame.shape) or screen
        except Exception as exc:
            self._note_identify_error(exc, now)
            raise
        layout = (
            detectors.game_stats_layout(frame)
            if screen is not None and screen.name == "unknown" and not screen.facts and not screen.targets else None
        )
        refusal = self._dialog_shows_refusal(frame, layout) if layout is not None else True
        if refusal is None:
            # The classifier read something it could not place and this check could not read at all: no tap from this
            # frame, and the outage clock neither starts nor resets on it
            return screen
        if not refusal:
            # Unread, not refused: the classifier marks an explicit refusal in its facts (a promo header, an offer),
            # and an offer, price or denylisted word read in the dialog keeps it an unknown screen too
            unread = ScreenUnread("GAME STATS by its layout, but OCR could not read it as GAME STATS")
            self._note_identify_error(unread, now)
            if not self._stats_unread_saved:
                self._stats_unread_saved = True
                path = reference_frames.save_reference_frame(frame, "game_stats_unread", keep=_CAPTURE_KEEP)
                if path is not None:
                    self._ctx.log(f"Unread GAME STATS frame saved: {path.name}", event="game_stats_unread_frame_saved",
                                  path=str(path))
            raise unread
        self._ocr_fail_since, self._pixel_stats_armed, self._stats_unread_saved = None, False, False
        self._ocr_error_log.clear()
        return screen

    def _tournament_capture_eligible(self, profile_store: ProfileStore) -> bool:
        """Whether an unidentified screen might be part of the tournament flow."""
        if self._last_tournament_open:
            return True
        snap = profile_store.snapshot()
        wanted = {snap.get("active_id"), snap.get("queued_id")}
        return any(p.get("kind") == "tournament" and p.get("id") in wanted for p in snap.get("profiles", []))

    def _capture_tournament_reference(self, frame: np.ndarray, now: float, *, first: bool = False) -> bool:
        """Save a tournament reference frame, skipping repeats and rate-limiting saves; `first` (a ticket hold's or an
        offer dialog's first frame) is always saved."""
        if not first and now - self._last_capture_at < _CAPTURE_MIN_GAP_SEC:
            return False
        grey = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY) if frame.ndim == 3 else frame
        thumb = cv2.resize(grey, (36, 80), interpolation=cv2.INTER_AREA).astype(np.int16)
        if not first and self._last_capture_thumb is not None and float(np.abs(thumb - self._last_capture_thumb).mean()) < _CAPTURE_SAME_FRAME_DIFF:
            return False
        path = reference_frames.save_reference_frame(frame, "tournament", keep=_CAPTURE_KEEP)
        if path is None:
            return False
        self._last_capture_at, self._last_capture_thumb = now, thumb
        self._ctx.log(f"Tournament reference frame saved: {path.name}", event="tournament_frame_saved", path=str(path))
        return True

    def _hold_for_prize(self, frame: np.ndarray | None, now: float) -> None:
        """A prize screen nav does not claim (End Stats -> Home off, no verified CLAIM, or its CLAIM already sent): no
        tap; the first frame saved and one notice per prize screen."""
        self._notify_tournament_banner(
            "_tourney_prize_notified", frame, now,
            log_msg="Tournament prize ready to claim on the Tournament screen: holding, no tap",
            event="tournament_prize_hold",
            toast="Your Tournament prize is ready to claim. Tower Pilot is holding.",
        )
        self.nav_state = "holding (tournament prize)"

    def _verify_prize_claim(self, now: float, rules: dict[str, Any]) -> bool:
        """The prize CLAIM's post-condition, read on a fresh ADB frame: the leaderboard without its prize, or Home.
        Any other read is retried for up to _MAX_STEP_FAILURES scans, then nav holds with no further tap until the
        person releases it (a hard hold), saving that frame and notifying once."""
        expected = self._expected_next or ()
        fresh, after = self._fresh_verified_screen()
        if after is not None:
            self._note_screen(after, fresh, now, verified=True)
        if after is not None and after.name in expected:
            self._clear_expectation()
            self.step_failures = 0
            self.nav_state = "claimed tournament prize"
            self._ctx.log(f"Tournament prize claimed (now {after.name})", event="tournament_prize_claimed", actual=after.name)
            return False
        self.step_failures += 1
        if self.step_failures < _MAX_STEP_FAILURES:
            self.nav_state = "verifying tournament prize CLAIM"
            return True
        self._clear_expectation()
        self.step_failures = 0
        frame = self._last_verified_frame  # never a frame whose foreground check failed
        saved = frame is not None and self._capture_tournament_reference(frame, now, first=True)
        actual = after.name if after is not None else "unread"
        self._ctx.log(f"Tournament prize CLAIM sent but not verified (got {actual}): holding, no tap",
                      event="tournament_prize_unverified", actual=actual, reference_saved=saved)
        msg = ("Tower Pilot tapped CLAIM on your Tournament prize but could not confirm it. Holding; please check the "
               "game." + (" Saved a reference frame." if saved else ""))
        self._set_hold(HoldReason.NAV_VERIFY_FAILED, rules, label_override="holding (tournament prize CLAIM unverified)",
                       notify_msg=None if self._tourney_offer_notified else msg)  # an offer read already notified
        self._tourney_prize_notified = self._tourney_offer_notified = True  # one notice for this attempt and its hold
        return True

    @property
    def last_tournament_open(self) -> bool:
        return self._last_tournament_open

    @property
    def tournament_entered(self) -> bool:
        """The store's tournament entry still holds (it survives a restart; see profiles.tournament_entry_holds)."""
        return self._tourney_entered_stored

    @property
    def tournament_enterable(self) -> bool:
        """Open and not entered yet: the profile scheduler sees an entered tournament as closed, so a tournament profile
        plays once per tournament and the next profile runs meanwhile."""
        return (self._last_tournament_open and not self.tournament_entered and not self._tourney_recheck_after_run
                and not self._person_entry_unsaved)

    def tournament_check_due(self, store_snap: dict[str, Any]) -> bool:
        """Auto Tournament: a run end goes Home rather than straight to RETRY while a tournament profile can still run
        and Home can start the next battle. Only Home shows the trophy, and only a Home showing it closed releases an
        entry."""
        return self._run_end_home_route and profiles.auto_tournament_on(store_snap)

    def _sync_tourney_store(self, profile_store: ProfileStore) -> None:
        """Save a release a verified closed Home made, then read the store's one-entry limit. An unreadable store reads
        empty: the last value stays (the BATTLE tap's own reservation refuses an unreadable store)."""
        if self._person_entry_unsaved:
            self._save_person_entry(profile_store)
        if self._tourney_release_pending:
            try:
                profile_store.release_tournament_entry()
                self._tourney_release_pending = False
            except OSError as exc:
                self._ctx.log(f"Saving the closed tournament failed: {exc}", event="profile_save_failed", error=str(exc))
        snap = profile_store.snapshot()
        if snap.get("profiles"):
            self._tourney_entered_stored = profiles.tournament_entry_holds(snap.get("tournament_entry"))

    @property
    def last_hold_reason(self) -> str | None:
        return self._last_hold_reason

    @property
    def last_hold_profile(self) -> dict[str, Any] | None:
        return self._last_hold_profile

    @property
    def tournament_ticket_pending(self) -> bool:
        return self._tourney_ticket_profile is not None

    def _prize_unclaimed(self, screen: screens.Screen) -> bool:
        """A prize screen whose Tournament ID nav has not sent a CLAIM for."""
        tid = screen.facts.get("tournament_id")
        return tid is not None and tid != self._tourney_prize_claimed_id

    @property
    def prize_claim_pending(self) -> bool:
        """A prize CLAIM was sent and its result is not yet read (_verify_prize_claim)."""
        return self._expected_from == "tournament_prize" and self._expected_target == "claim"

    def owns_screen(self) -> bool:
        """A tap is scheduled, its result is being verified, or a tournament ticket needs manual action."""
        return self.pending_action is not None or self._expected_next is not None or self.tournament_ticket_pending

    def verify_on(self, screen: screens.Screen, *, cfg: dict[str, Any]) -> None:
        """Settle an outstanding tap's post-condition on a screen another routine just identified (no second read)."""
        if self._expected_next is None or self.prize_claim_pending:
            return  # the prize CLAIM's result is read only on a fresh ADB frame (_verify_prize_claim)
        self._note_screen(screen)
        rules = cfg.get("run_rules", {}) if isinstance(cfg.get("run_rules"), dict) else {}
        self._verify_post_condition(screen, rules)

    def _notify_tournament_banner(
        self, attr: str, frame: np.ndarray | None, now: float, *, log_msg: str, event: str, toast: str,
    ) -> None:
        notified = getattr(self, attr)
        saved = frame is not None and self._capture_tournament_reference(frame, now, first=not notified)
        if not notified:
            self._ctx.log(log_msg, event=event, reference_saved=saved)
            self._ctx.notify(toast + (" Saved a reference frame." if saved else ""), "Tower Pilot")
        setattr(self, attr, True)

    def _note_screen(
        self, screen: screens.Screen, frame: np.ndarray | None = None, now: float = 0.0, *, verified: bool = False,
    ) -> None:
        """`verified`: a fresh ADB frame with the game unobstructed in front (never the stream preview)."""
        self.current_screen = (
            "unknown"
            if screen.name in ("cards", "modules") and self._home_since_battle is not True
            else screen.name
        )
        if screen.name != "home":
            self._home_reached_at = None  # an overlay that reads as unknown interrupts Home too
        elif self._home_reached_at is None:
            self._home_reached_at = now or time.monotonic()
        if verified and screen.name == "home" and screen.facts.get("tournament_closed"):
            self._tourney_ticket_tried = False  # that tournament is over; the next one may be entered
            self._tourney_release_pending = True
            self._tourney_recheck_after_run = False
            self._person_entry_unsaved = False
        # Every identified frame: notify once per ticket or purchase dialog over the Tournament leaderboard. Only a
        # recognised screen re-arms it, so an unread frame between two reads of one dialog is not a new dialog.
        if screen.facts.get("tournament_offer") and not self.tournament_ticket_pending:
            self._notify_tournament_banner(
                "_tourney_offer_notified", frame, now,
                log_msg="Ticket or purchase dialog over the Tournament leaderboard: holding, no tap",
                event="tournament_offer_hold",
                toast="A ticket or purchase dialog is over the Tournament leaderboard. Tower Pilot is holding.",
            )
        elif screen.name not in ("unknown", "tournament_prize"):  # step claims a prize screen or holds (_hold_for_prize)
            self._tourney_offer_notified = False
            self._tourney_prize_notified = False
        if screen.name == "battle":
            self._home_since_battle = False
        elif screen.name == "home":
            if verified:
                self._home_since_battle = True
            elif self._home_since_battle is False:
                self._home_since_battle = None
            self._tourney_ok_tapped = False
        self.resume_pending = self._shows_saved_run(screen)

    @staticmethod
    def _shows_saved_run(screen: screens.Screen) -> bool:
        return screen.name == "welcome_back" or (
            screen.name == "home" and bool(screen.facts.get("has_resume") or "resume" in screen.targets))

    def _update_popup_in_play(self, frame: np.ndarray, now: float) -> bool:
        """With Run Flow off: the UPDATE AVAILABLE dialog's X tap scheduled or awaiting its post-condition, its pixel
        layout on this frame, or its 3-strike hold, which one preview frame without the layout never ends."""
        if self.pending_action is not None and self.pending_action[0] == "update_available_close":
            return True
        if self._expected_from == "update_available":
            return True
        if screens.update_available_layout(frame):
            self._update_popup_gone_since = None
            return True
        if not (self._update_popup_cycle or (self._update_popup_held and self.hold_reason is not None)):
            return False
        # Between X taps and in the hold alike, one frame without the dialog never resets its budget
        if self._update_popup_gone_since is None:
            self._update_popup_gone_since = now
        return now - self._update_popup_gone_since < _UPDATE_POPUP_GONE_SEC

    def _clear_expectation(self) -> None:
        self._expected_next = self._expected_from = self._expected_target = None
        self._expected_tier_step = None
        self._expected_preset = None

    def clear_hold(self, *, profile: bool = False) -> None:
        """Drop the hold and its last-logged copy; `profile` also forgets the profile it was logged for."""
        self.hold_reason = None
        self._last_hold_reason = None
        self._update_popup_held = False
        self._update_popup_gone_since = None
        if profile:
            self._last_hold_profile = None

    def forget_verified(self) -> None:
        """The person used the game: forget the presets, tier ceiling and Home nav had verified, and keep everything in
        flight (a pending check, an entry record, a hold) for reset_verification or its own settling."""
        self._forget(clear_presets=True, clear_tier=True, clear_home=True)

    def _forget(self, *, clear_presets: bool, clear_tier: bool, clear_home: bool) -> None:
        if clear_home:
            self._home_reached_at = None  # Harvesting stopped or started: nothing was watched meanwhile
            self._home_since_battle = None
            self._tourney_ok_tapped = False  # nothing was watched meanwhile: a board seen next is of unknown origin
            self.current_screen = "unknown"
        if clear_presets:
            self.verified_cards_preset = None
            self.verified_modules_preset = None
        if clear_tier:
            self.ceiling_tier_reached = False
            self.tier_stall_count = 0
            self._tier_steps_taken = 0

    def reset_verification(
        self, *, clear_presets: bool = True, clear_tier: bool = True, clear_hold: bool = False, clear_home: bool = False
    ) -> None:
        """Clear in-flight expectations and optionally preset/tier/hold/home verification state."""
        self._forget(clear_presets=clear_presets, clear_tier=clear_tier, clear_home=clear_home)
        if clear_hold:
            self.clear_hold(profile=True)
            # A held ticket is the person's to settle; releasing the hold (Unstick, Harvesting OFF) hands nav back
            self._tourney_ticket_profile = None
            self._tourney_ticket_held = False
        self.step_failures = 0
        self._update_popup_cycle = False  # its budget went with step_failures
        self._end_calendar_visit()
        self._end_free_ticket_visit()
        self.pending_action = None
        self._clear_expectation()
        self._end_entry_episode()

    def _end_calendar_visit(self) -> None:
        """The login calendar is gone: its CLAIM budget starts over and no reveal is its own."""
        self._calendar_claims = 0
        self._calendar_claimed_at = float("-inf")
        self._calendar_result_unread = False

    def _note_calendar(self, screen: screens.Screen) -> None:
        """Log a calendar CLAIM once a later read shows it worked, and end the visit on any other screen."""
        if screen.name == "unknown":
            return
        if self._calendar_result_unread and screen.name != "holiday_calendar":
            self._calendar_result_unread = False
            prize = screen.facts.get("prize")
            self._ctx.log("Holiday Login Calendar reward claimed" + (f" ({prize})" if prize else ""),
                          event="holiday_calendar_claimed", prize=prize)
        if screen.name not in ("holiday_calendar", "calendar_reveal"):
            self._end_calendar_visit()

    def _end_free_ticket_visit(self) -> None:
        self._free_ticket_claims = 0  # the dialog's CLAIM taps this visit
        self._free_ticket_claimed_at = float("-inf")  # the last of them (monotonic)

    def _own_ticket_reveal(self) -> bool:
        return time.monotonic() - self._free_ticket_claimed_at <= _FREE_TICKET_REVEAL_SEC

    def _note_free_ticket(self, screen: screens.Screen) -> None:
        """Log the Free Ticket dialog's CLAIM once a later read shows it and its reveal gone, which ends the visit."""
        if self._free_ticket_claims and screen.name not in ("free_ticket", "tournament_ticket", "unknown"):
            self._end_free_ticket_visit()
            self._ctx.log("Free tournament ticket claimed", event="free_ticket_claimed")

    def _end_entry_episode(self) -> None:
        """No entry episode: nothing nav reads next is its own tournament screen. A reservation stays in the store."""
        self._tourney_entry_profile = None
        self._tourney_step = None
        self._tourney_reservation = None

    def on_enter_battle(self, *, flow_enabled: bool) -> None:
        """Reset transient off-battle & tier-ceiling state while preserving verified loadout presets."""
        self.current_screen = "battle"
        self._home_reached_at = None
        self._home_since_battle, self._tourney_ok_tapped, self._tourney_offer_notified, self._tourney_prize_notified = (
            False, False, False, False
        )
        self._tourney_recheck_after_run = False
        self.reset_verification(clear_presets=False, clear_tier=True, clear_hold=True)
        self.nav_state = NAV_STATE_IN_BATTLE if flow_enabled else NAV_STATE_OFF

    def _format_hold_label(
        self,
        reason: str | None,
        rules: dict[str, Any],
        *,
        profile: dict[str, Any] | None = None,
        detected_tier: int | None = None,
    ) -> str:
        if reason == HoldReason.AUTO_CONTINUE_OFF:
            return "holding (auto-continue off)"
        if reason == HoldReason.GOAL_COMPLETED:
            return "holding (goal reached)"
        if reason == HoldReason.TOURNAMENT_TICKET_POPUP:
            return "holding (tournament ticket)"
        prof = profile if profile is not None else self._last_hold_profile
        if prof is not None:
            if reason == HoldReason.MAX_RUNS:
                prof_max = int(prof.get("max_runs", 0) or 0)
                if prof_max > 0:
                    done = int((prof.get("runtime") or {}).get("runs_completed", 0) or 0)
                    return f"holding (max runs {done}/{prof_max})"
            elif reason == HoldReason.NO_START_WINDOW:
                qw = prof.get("quiet_window") or {}
                if qw.get("enabled"):
                    return f"holding (quiet {qw.get('from', '')}-{qw.get('until', '')})"
            elif reason == HoldReason.OUTSIDE_WINDOW:
                win = prof.get("window") or {}
                if isinstance(win, dict) and win.get("enabled"):
                    return f"holding (window {win.get('from', '')}-{win.get('until', '')})"
            elif reason == HoldReason.TIER_MISMATCH:
                tier_cfg = prof.get("tier") or {}
                if tier_cfg.get("mode") == "fixed" and int(tier_cfg.get("value", 0) or 0) > 0:
                    got = f"T{detected_tier}" if detected_tier is not None else "T?"
                    return f"holding (tier {got} != T{int(tier_cfg['value'])})"
                if tier_cfg.get("mode") == "highest_unlocked":
                    return "holding (tier ceiling unverified)"
        return run_rules.hold_label(reason, rules, self.runs_restarted, detected_tier=detected_tier)

    def _set_hold(
        self,
        reason: str,
        rules: dict[str, Any],
        *,
        profile: dict[str, Any] | None = None,
        detected_tier: int | None = None,
        label_override: str | None = None,
        notify_msg: str | None = None,
    ) -> None:
        self.hold_reason = reason
        if profile is not None:
            self._last_hold_profile = profile
        self.nav_state = label_override or self._format_hold_label(
            reason, rules, profile=profile, detected_tier=detected_tier
        )
        if self._last_hold_reason != reason:
            self._last_hold_reason = reason
            self._ctx.log(f"Auto-restart holding: {self.nav_state}", event="run_hold", reason=reason, tier=detected_tier)
            if notify_msg:
                self._ctx.notify(notify_msg, "Tower Pilot")

    def _identify_screen(self, frame: np.ndarray) -> screens.Screen:
        return self._identify_fn(frame) if self._identify_fn is not None else screens.identify(frame)

    def _verify_post_condition(self, screen: screens.Screen, rules: dict[str, Any]) -> bool:
        """Verify previous tap reached expected screen/tier/preset; abort & hold after 3 failures."""
        if self._expected_next is None:
            return True
        exp_next, exp_from, exp_target = self._expected_next, self._expected_from, self._expected_target
        exp_tier, exp_preset = self._expected_tier_step, self._expected_preset
        self._clear_expectation()

        if screen.name not in exp_next:
            self.step_failures += 1
            self._ctx.log(
                f"Nav verify failed ({exp_from} --[{exp_target}]--> expected {list(exp_next)}, got {screen.name}, {self.step_failures}/{_MAX_STEP_FAILURES})",
                event="nav_verify_failed", src=exp_from, target=exp_target,
                expected=list(exp_next), actual=screen.name, failures=self.step_failures,
            )
            if self.step_failures >= _MAX_STEP_FAILURES:
                self._set_hold(
                    HoldReason.NAV_VERIFY_FAILED, rules, detected_tier=self.current_tier,
                    label_override=f"holding (nav failed 3x on {screen.name})",
                    notify_msg=f"Navigation paused: unexpected screen '{screen.name}' after 3 attempts.",
                )
                return False
            return True

        if exp_tier is not None:
            direction, prev_tier, is_ceiling = exp_tier
            new_tier = screen.facts.get("tier")
            if is_ceiling and direction == "next":
                if new_tier is not None and prev_tier is not None and new_tier > prev_tier:
                    self.tier_stall_count = self.step_failures = 0
                else:
                    self.tier_stall_count += 1
                    if self.tier_stall_count >= _CEILING_STALL_THRESHOLD:
                        self.ceiling_tier_reached = True
                        self.step_failures = 0
                        self._ctx.log(
                            f"Highest unlocked tier ceiling reached at T{new_tier}",
                            event="nav_tier_ceiling", src="home", dst="home", target="tier_ceiling", tier=new_tier,
                        )
            else:
                moved = new_tier is not None and prev_tier is not None and (
                    (direction == "next" and new_tier > prev_tier) or (direction == "prev" and new_tier < prev_tier)
                )
                if moved:
                    self.step_failures = 0
                else:
                    self.step_failures += 1
                    if self.step_failures >= _MAX_STEP_FAILURES:
                        self._set_hold(
                            HoldReason.TIER_STEP_FAILED, rules, detected_tier=new_tier,
                            label_override="holding (tier step failed 3x)",
                            notify_msg="Navigation paused: tier failed to change after 3 attempts.",
                        )
                        return False
            return True

        if exp_preset is not None:
            preset_kind, wanted = exp_preset
            if screen.facts.get("active_preset") == wanted:
                if preset_kind == "cards":
                    self.verified_cards_preset = wanted
                else:
                    self.verified_modules_preset = wanted
                self.step_failures = 0
            else:
                self.step_failures += 1
                if self.step_failures >= _MAX_STEP_FAILURES:
                    self._set_hold(
                        HoldReason.PRESET_VERIFY_FAILED, rules,
                        label_override=f"holding ({preset_kind} preset verify failed 3x)",
                        notify_msg=f"Navigation paused: {preset_kind} preset did not switch to {wanted}.",
                    )
                    return False
            return True

        if exp_from == "update_available" and exp_target == "close":
            self._ctx.log(
                "Update Available dialog over Home closed (Home back)",
                event="update_available_closed",
                actual=screen.name,
            )
        self.step_failures = 0
        return True

    def _fail_tap(
        self, status: str, event: str, msg: str, *, screen_obj: screens.Screen | None = None, quiet: bool = False,
        **meta: Any,
    ) -> tuple[bool, dict[str, Any] | None, screens.Screen | None]:
        self.pending_action = None
        self.nav_state = status
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + self._ctx.failure_backoff_sec)
        if not quiet:  # quiet: the caller already logged it (a throttled OCR error)
            self._ctx.log(msg, event=event, **meta)
        return False, None, screen_obj

    def _execute_verified_tap(
        self,
        *,
        expected_screen: str,
        target_name: str,
        reason: str,
        profile_id: str | None = None,
        dst_screen: str | None = None,
        cooldown_sec: float | None = None,
        before_tap_fn: Callable[[np.ndarray, screens.Screen, screens.Target], bool] | None = None,
    ) -> tuple[bool, dict[str, Any] | None, screens.Screen | None]:
        """Unified menu tap pipeline: fresh ADB -> foreground -> identify -> validate -> 16px inset -> tap."""
        self._last_verified_frame = None
        got = verified_frame(self._ctx.grab_verified_frame, self._ctx.check_foreground, self._ctx.stop_event)
        if isinstance(got, FrameRefusal):
            if got.kind == "stopped":
                self.pending_action = None
                return False, None, None
            if got.kind == "capture_failed":
                return self._fail_tap("capture error", "auto_restart_error", f"Auto-restart capture failed: {got.detail}", action=reason, error=got.detail)
            return self._fail_tap(f"skipped ({got.detail})", "auto_restart_skipped", f"Auto-restart skipped ({reason}): {got.detail}", action=reason, reason=got.detail)
        fresh, input_display = got.frame, got.input_display
        self._last_verified_frame = fresh

        pixel_only = False
        try:
            screen = self._read_screen(fresh, time.monotonic())
        except Exception as exc:
            if not (self._pixel_stats_armed and expected_screen == "game_stats" and target_name == "home"):
                return self._fail_tap("ocr error", "auto_restart_error", f"Auto-restart OCR failed: {exc}", quiet=True)
            # The failed read took time: take the tap frame now and match the layout on it, with no OCR before the tap
            got = verified_frame(self._ctx.grab_verified_frame, self._ctx.check_foreground, self._ctx.stop_event)
            if isinstance(got, FrameRefusal):
                if got.kind == "stopped":
                    self.pending_action = None
                    return False, None, None
                return self._fail_tap(f"skipped ({got.detail})", "auto_restart_skipped", f"Auto-restart skipped ({reason}): {got.detail}", action=reason, reason=got.detail)
            fresh, input_display = got.frame, got.input_display
            self._last_verified_frame = fresh
            pixel = self._pixel_game_stats(fresh)
            if pixel is None:
                return self._fail_tap(
                    "target gone", "auto_restart_gone", f"GAME STATS layout gone from the tap frame ({reason})", action=reason,
                )
            screen, pixel_only = pixel, True  # HOME is its one target

        self._note_screen(screen, fresh, time.monotonic(), verified=True)
        if screen.name == "home":  # a verified Home: the run credited at settlement is over
            self.settled_run_credited = False
        if screen.name in ("battle", "unknown") or screen.name != expected_screen:
            return self._fail_tap(
                "target gone", "auto_restart_gone",
                f"Auto-restart target disappeared ({reason}: expected {expected_screen}, got {screen.name})",
                screen_obj=screen, action=reason, expected_screen=expected_screen, actual_screen=screen.name,
            )

        target = screen.targets.get(target_name)
        if target is None or not screens.validate_target(screen.name, target, fresh.shape):
            return self._fail_tap(
                "target gone" if target is None else "tap refused",
                "tap_refused" if target is not None else "auto_restart_gone",
                f"Nav target rejected ({screen.name}.{target_name})",
                screen_obj=screen, action=reason, screen=screen.name, target=target_name,
            )

        if before_tap_fn is not None and not pixel_only and not before_tap_fn(fresh, screen, target):
            self.pending_action = None
            return False, None, screen
        if self._ctx.stop_event.is_set():
            self.pending_action = None
            return False, None, screen

        pt = detectors.sample_interior_point(target.rect, inset_px=target.inset_px, rng=self._ctx.rng)
        try:
            res, unknown = self._ctx.tap(pt, fresh, reason=reason, input_display=input_display), False
        except TapRefused:  # sent over ADB, then the transport failed or timed out: it may have reached the game
            res, unknown = None, True
        if res is None:
            self.pending_action = None
            self.cooldown_until = max(self.cooldown_until, time.monotonic() + self._ctx.failure_backoff_sec)
            self.nav_state = "tap refused"
            return False, ({"outcome_unknown": True} if unknown else None), screen

        self.pending_action = None
        self.cooldown_until = time.monotonic() + (self._ctx.cooldown_sec if cooldown_sec is None else cooldown_sec)
        self._expected_next, self._expected_from, self._expected_target = target.expects, screen.name, target.name
        dst = dst_screen or (target.expects[0] if target.expects else screen.name)
        if dst == "home" and self._home_reached_at is None:
            self._home_reached_at = time.monotonic()
        self._ctx.log(
            f"Nav {screen.name} --[{target.name}]--> {dst} at {res['x']},{res['y']}",
            event="nav_step", src=screen.name, dst=dst, target=target.name,
            profile_id=profile_id, x=res["x"], y=res["y"],
        )
        return True, res, screen

    def _schedule_or_execute(
        self, *, action_key: str, target: screens.Target, now: float, status_prefix: str,
        detect_event: str, detect_msg: str, execute_fn: Callable[[], bool], min_delay: float = 0.0,
        **detect_meta: Any,
    ) -> bool:
        delay = max(min_delay, self._ctx.rng.uniform(float(self._ctx.delay_sec[0]), float(self._ctx.delay_sec[1])))
        self.pending_action = (action_key, target, now + delay)
        self.nav_state = f"{status_prefix} in {delay:.1f}s"
        self._ctx.log(
            f"{detect_msg} in {delay:.1f}s", event=detect_event,
            rect=list(target.rect), delay_sec=round(delay, 2), **detect_meta,
        )
        return execute_fn() if delay <= 0.05 else False

    def restart_home_wait(self) -> None:
        """Another owner had the screen (a routine, scan, Setup Test or popup escape), nav was not stepped, or Run Flow
        changed: a waiting battle start from Home is dropped and its delay starts over from the next Home read."""
        self._home_reached_at = None
        if self.pending_action is not None and self.pending_action[0] in _HOME_START_KEYS:
            if self.pending_action[0] == "tournament_open":
                self._end_entry_episode()
            self.pending_action = None

    def _home_start_wait(self, now: float) -> float:
        """What is left of the Home start delay, counted from when Home was reached."""
        if self._home_reached_at is None:
            self._home_reached_at = now
        return max(0.0, self._ctx.home_start_delay_sec - (now - self._home_reached_at))

    def _home_start_interrupted(self, frame: np.ndarray, now: float) -> bool:
        """While a battle start from Home waits, read the preview each scan interval: anything but Home (a menu or
        overlay opened, a battle started by hand) cancels it, and the delay starts over when Home is back. A failed
        read does not cancel; the tap re-verifies Home on a fresh frame."""
        if now - self.last_scan < self._ctx.scan_interval_sec:
            return False
        self.last_scan = now
        try:
            seen = self._identify_screen(frame).name
        except Exception:
            return False
        if seen == "home":
            return False
        self._home_reached_at = None
        self._ctx.log(f"Battle start cancelled: the screen left Home ({seen})", event="home_start_cancelled", screen=seen)
        return True

    def _sync_active_profile(self, profile_store: ProfileStore, next_profile: dict[str, Any] | None) -> None:
        """Track the profile being set up for the next run. The store's `active_id` changes only when
        that run's BATTLE tap lands, so cancelling mid-setup leaves the previous profile active."""
        if next_profile is None:
            return
        next_id = next_profile["id"]
        if self._active_profile_id is None:
            self._active_profile_id = next_id
            return
        if next_id != self._active_profile_id:
            self._active_profile_id = next_id
            self.reset_verification(clear_presets=True, clear_tier=True)

    def _slot_still_starts(self, key: str, rules: dict[str, Any], profile_store: ProfileStore) -> bool:
        """Re-pick right before a start tap: the slot may have changed since it was planned (Auto-Continue,
        queue, or a stats scrape that finished the profile). False means do not tap; replan from a fresh frame."""
        snap = profile_store.snapshot()
        if key == "tournament_heat":
            # The spend tap follows nav's own reservation at its join BATTLE: still the stored record, it is this entry
            enterable = (self._tourney_reservation is not None and snap.get("tournament_entry") == self._tourney_reservation
                         and self._last_tournament_open and not self._tourney_recheck_after_run
                         and not self._person_entry_unsaved)
        else:
            enterable = self.tournament_enterable and (key != "end_stats_retry" or self._run_end_home_route)
        nxt, slot_hold = profiles.pick_active(
            self._ctx.now_local_fn(), snap, tournament_open=enterable,
            global_finish_and_stop=bool(rules.get("finish_and_stop", False)),
        )
        if slot_hold is not None:
            self._set_hold(slot_hold, rules, profile=nxt)
            return False
        entering_tournament = key in ("tournament_open", "tournament_join", "tournament_heat")
        if entering_tournament:
            planned = self._tourney_entry_profile
        else:
            planned = (self._active_profile_id or snap.get("active_id")) if key == "home_battle" else snap.get("active_id")
        queued = snap.get("queued_id")
        if nxt is None or nxt["id"] != planned or (key == "end_stats_retry" and (
                (queued and queued != nxt["id"]) or self.tournament_check_due(snap))):
            self.nav_state = "watching"
            return False
        if entering_tournament:
            why = self.legacy_guard(rules, profile=nxt, detected_tier=self.current_tier, check_tier=False, has_tier_arrows=False)
            if why is not None:
                self._set_hold(why, rules, profile=nxt)
                return False
            return profiles.next_goal(
                nxt, verified_cards_preset=self.verified_cards_preset, verified_modules_preset=self.verified_modules_preset,
                current_tier=self.current_tier, ceiling_reached=self.ceiling_tier_reached,
            )["action"] == "enter_tournament"
        return True

    def legacy_guard(
        self, rules: dict[str, Any], *, profile: dict[str, Any] | None,
        detected_tier: int | None, check_tier: bool, has_tier_arrows: bool,
    ) -> str | None:
        prof_tier_mode = (profile or {}).get("tier", {}).get("mode", "current")
        action, reason = run_rules.decide_home_action(
            self._ctx.now_local_fn(), runs_restarted=self.runs_restarted, rules=rules,
            detected_tier=detected_tier, check_tier=check_tier and (prof_tier_mode == "current" or not has_tier_arrows),
        )
        return reason if action == "hold" else None

    def _record_profile_run(self, profile_store: ProfileStore, profile_id: str, record: dict[str, Any]) -> None:
        try:
            res = profile_store.record_run_ended(profile_id, record)
        except KeyError:
            return
        if res.get("new_pb"):
            self._ctx.notify(f"New PB on {res['profile']['name']}! Wave {record.get('wave')}", "Tower Pilot")
        if res.get("transition_to"):
            self._ctx.log(
                f"Profile {profile_id} completed -> queued {res['transition_to']}",
                event="profile_switched", queued_profile_id=res["transition_to"], completed_profile_id=profile_id,
            )

    def _activate_start_profile(
        self, profile_store: ProfileStore, profile_id: str, rules: dict[str, Any], *, name: str,
    ) -> bool:
        """Persist the profile that will receive run credit before sending the start tap."""
        try:
            profile_store.activate(profile_id)
        except OSError as exc:
            msg = None if self._save_fail_notified else f"Could not save {name} as the active profile; run not started. Retrying."
            self._save_fail_notified = True
            self._set_hold(HoldReason.PROFILE_SAVE_FAILED, rules, label_override="holding (profile save failed)", notify_msg=msg)
            self._ctx.log(f"Saving active profile failed: {exc}", event="profile_save_failed", error=str(exc))
            return False
        self._save_fail_notified = False
        return True

    def _open_tournament_trophy(self, *, rules: dict[str, Any], profile_store: ProfileStore) -> bool:
        """Home's trophy, re-read open on its tap frame: it starts nav's entry episode (read on the next tick)."""
        pid = self._tourney_entry_profile
        if pid is None:
            self.pending_action = None
            return False
        self._tourney_ticket_tried = False  # whether this entry's ticket tap went out (settling and hold wording)

        def before_tap(_frame: np.ndarray, screen: screens.Screen, _target: screens.Target) -> bool:
            if not screen.facts.get("tournament_open") or self.resume_pending:
                return False
            return self._slot_still_starts("tournament_open", rules, profile_store)

        ok, res, _ = self._execute_verified_tap(
            expected_screen="home", target_name="tournament", reason="run_flow:tournament_open", profile_id=pid,
            dst_screen="tournament_join", cooldown_sec=self._ctx.menu_cooldown_sec, before_tap_fn=before_tap,
        )
        if res is not None and (res.get("dry_run") or not res.get("dispatched", True)):
            ok = False
            self._clear_expectation()
        if not ok and (res or {}).get("outcome_unknown"):
            # The trophy send is unconfirmed: a screen seen next may be the person's, so nav claims none of it (no
            # BATTLE, no Return), tells the person once, and waits for the next battle before trying the trophy again.
            self._tourney_recheck_after_run = True
            self._ctx.log("Tournament trophy tap unconfirmed; no further tournament tap", event="tournament_trophy_unconfirmed")
            self._ctx.notify("Tower Pilot's tap on the Tournament trophy may not have gone through. If a Tournament "
                             "screen is open, tap Return To Game.", "Tower Pilot")
        if ok:
            self._tourney_step, self._tourney_tap_at = "trophy", time.monotonic()
            return True  # keep the profile until the trophy's result has been read
        self._end_entry_episode()
        return False

    # The entry episode's taps after the trophy: (the screen, its target, the step it records)
    _ENTRY_STEPS: dict[str, tuple[str, str, str | None]] = {
        "tournament_claim": ("tournament_ticket", "claim", "claim"),  # the free ticket reveal
        "tournament_join": ("tournament_join", "battle", "join"),  # the pre-join BATTLE: opens the Heat dialog
        "tournament_heat": ("tournament_heat", "battle", None),  # the Heat dialog's BATTLE: spends the ticket
    }

    def _entry_episode_tick(
        self, now: float, rules: dict[str, Any], profile_store: ProfileStore, *, entering: bool,
    ) -> bool:
        """nav's own entry episode: read the result of its last tap on a fresh frame, then send the next step in this
        same tick. A leaderboard means the tournament is already entered: recorded, and left by Return. nav's own
        pre-join screen it does not enter is left by Return too. Anything else holds for the person."""
        step, pid = self._tourney_step, self._tourney_entry_profile
        if pid is None:
            self._end_entry_episode()
            return False
        if not self._entry_tap_recent():
            # Too long since nav's last entry tap (no frame could be read meanwhile): a screen now may be the person's,
            # so nav claims none (no BATTLE, no Return), tells the person once and waits for the next battle
            self._end_entry_episode()
            self._clear_expectation()
            self._tourney_recheck_after_run = True
            self._ctx.log("Tournament screen not read in time after nav's tap; no tournament tap",
                          event="tournament_board_late")
            self._ctx.notify("Tower Pilot could not check the Tournament screen in time. If it is open, tap Return "
                             "To Game.", "Tower Pilot")
            return False
        fresh, read = self._fresh_verified_screen()
        if read is not None:
            self._note_screen(read, fresh, now, verified=True)
            self._verify_post_condition(read, rules)
        if self._ctx.stop_event.is_set() or self._ctx.paused():
            self._end_entry_episode()
            return False
        name = read.name if read is not None else "unread"
        opened = step in ("trophy", "claim")  # nav's trophy (or the free ticket's CLAIM) opened what is read now
        if opened and read is not None and name == "tournament_board":
            # The leaderboard: this tournament was already entered (by hand). Recorded, so it is not tried again.
            self._record_entered(profile_store)
            self._leave_own_screen(pid, read)
            return True
        if step == "trophy" and read is not None and name == "tournament_prize":
            # The trophy opened a finished tournament's prize, not an entry: no ticket here. The episode ends; step
            # claims the prize next, and the leaderboard nav's own tap opened is left by its Return bar (the trophy's
            # post-condition already verified it above).
            self._end_entry_episode()
            self._tourney_ok_tapped = True
            return False
        if step == "trophy" and read is not None and name == "tournament_ticket" and "claim" in read.targets:
            return self._entry_step_tap("tournament_claim", rules=rules, profile_store=profile_store, read=read)
        if opened and read is not None and name == "tournament_join":
            if entering and "battle" in read.targets:
                return self._entry_step_tap("tournament_join", rules=rules, profile_store=profile_store, read=read)
            self._leave_own_screen(pid, read)  # nav opened it and enters nothing
            return True
        if step == "join" and entering and read is not None and name == "tournament_heat" and "battle" in read.targets:
            return self._entry_step_tap("tournament_heat", rules=rules, profile_store=profile_store, read=read)
        self._clear_expectation()
        self._hold_tournament_entry(pid, self._last_verified_frame, name, now, rules, profile_store)
        return True

    def _entry_step_tap(
        self, key: str, *, rules: dict[str, Any], profile_store: ProfileStore, read: screens.Screen,
    ) -> bool:
        """One entry step on the screen this tick verified, re-read on its own tap frame. The join BATTLE saves the
        entry first (no save, no tap); the Heat BATTLE, the one that spends the ticket, needs that same record still
        stored and activates the tournament profile first."""
        screen_name, target_name, next_step = self._ENTRY_STEPS[key]
        pid = self._tourney_entry_profile
        active_id = profile_store.snapshot().get("active_id")
        activated = False
        reserved: dict[str, Any] | None = None

        def before_tap(_frame: np.ndarray, _screen: screens.Screen, _target: screens.Target) -> bool:
            nonlocal activated, reserved
            if not self._entry_tap_recent():
                return False  # this tap frame came too late after nav's last tap: maybe the person's screen
            if key == "tournament_claim":
                return True  # free: whatever it opens is read next tick
            if self._person_entry_unsaved or not self._slot_still_starts(key, rules, profile_store):
                return False
            if key == "tournament_join":
                reserved = self._reserve_tournament_entry(profile_store)
                return reserved is not None
            if pid != active_id:
                name = (profile_store.get(pid) or {}).get("name", pid)
                activated = self._activate_start_profile(profile_store, pid, rules, name=name)
            return pid == active_id or activated

        ok, res, tap_read = self._execute_verified_tap(
            expected_screen=screen_name, target_name=target_name, reason=f"run_flow:{key}", profile_id=pid,
            dst_screen=read.targets[target_name].expects[0], cooldown_sec=self._ctx.menu_cooldown_sec,
            before_tap_fn=before_tap,
        )
        if res is not None and (res.get("dry_run") or not res.get("dispatched", True)):
            ok = False
            self._clear_expectation()
        unconfirmed = bool((res or {}).get("outcome_unknown"))  # it may or may not have reached the game
        sent = ok or unconfirmed
        if reserved is not None:
            if sent:
                self._tourney_reservation = reserved
            else:
                self._release_unsent_entry(profile_store, reserved)
        if ok and next_step is not None:
            self._tourney_step, self._tourney_tap_at = next_step, time.monotonic()
            return True
        if unconfirmed and next_step is not None:
            # If it never arrived, the screen read next may be the person's: nav taps nothing more (the entry stays)
            self._hold_tournament_entry(pid, self._last_verified_frame, screen_name, time.monotonic(), rules,
                                        profile_store)
            return True
        if sent:  # the Heat BATTLE went out: the ticket is spent, settled on the next verified frame
            self._clear_expectation()
            self._end_entry_episode()
            self._tourney_ticket_profile = pid
            self._tourney_ticket_held = False
            self._tourney_ticket_tried = True
            self.nav_state = "waiting (confirming tournament entry)"
            return True
        if activated:
            self._restore_previous(profile_store, active_id, pid)
        if self._ctx.stop_event.is_set() or self._ctx.paused():
            self._end_entry_episode()
            return False
        if tap_read is not None and tap_read.name == screen_name == "tournament_join":
            self._leave_own_screen(pid, tap_read)  # BATTLE refused on nav's own pre-join screen: nothing entered
            return True
        # BATTLE's own tap frame (kept through an OCR error); None when its capture or foreground check failed
        self._hold_tournament_entry(
            pid, self._last_verified_frame, tap_read.name if tap_read else "unread", time.monotonic(), rules,
            profile_store,
        )
        return True

    def _reserve_tournament_entry(self, profile_store: ProfileStore) -> dict[str, Any] | None:
        """Before nav's join BATTLE: record the open tournament as entered in the store, so no restart or later read
        can send a second ticket. None (no tap) when an entry is already stored or the store cannot be saved."""
        try:
            entry = profile_store.reserve_tournament_entry()
        except OSError as exc:
            self._ctx.log(f"Saving the tournament entry failed; BATTLE not tapped: {exc}", event="profile_save_failed",
                          error=str(exc))
            return None
        self._tourney_entered_stored = True  # reserved now, or already stored
        if entry is not None:
            self._tourney_release_pending = False  # an older closed Home's release must not erase this entry
        else:
            self._ctx.log("This tournament was already entered; BATTLE not tapped", event="tournament_already_entered")
        return entry

    def _entry_tap_recent(self) -> bool:
        """nav claims a tournament screen as its own only this soon after its last entry tap (checked on the read and
        at each tap)."""
        window = self._ctx.menu_cooldown_sec + 2 * self._ctx.scan_interval_sec + 10.0
        return time.monotonic() - self._tourney_tap_at <= window

    def _leave_own_screen(self, pid: str | None, own: screens.Screen) -> None:
        """nav opened this pre-join screen or leaderboard in this entry and enters nothing: it leaves in the same tick,
        by the Return bar re-read on a fresh frame showing the same screen (and the same Tournament ID, on a
        leaderboard). Nothing outlives the tick, so a screen seen later is never nav's; a Return that is refused, fails
        or leaves the screen up is left to the person, notified once. The trophy waits for the next battle (or a
        closed Home), so a tournament with nothing to enter is not reopened at every tick."""
        self._end_entry_episode()
        self._tourney_recheck_after_run = True
        own_id = own.facts.get("tournament_id")
        ok, res, _ = self._execute_verified_tap(
            expected_screen=own.name, target_name="return", reason="run_flow:tournament_board_return",
            profile_id=pid, dst_screen="home",
            before_tap_fn=lambda _f, screen, _t: screen.facts.get("tournament_id") == own_id and self._entry_tap_recent(),
        )
        if ok or (res or {}).get("outcome_unknown"):
            self._own_return_check = own.name
        else:
            self._own_board_left_open()

    def _own_board_left_open(self) -> None:
        self._ctx.log("Could not leave the Tournament screen nav opened; no retry", event="tournament_board_left_open")
        self._ctx.notify("Tower Pilot opened a Tournament screen and could not leave it. Tap Return To Game.",
                         "Tower Pilot")

    def _save_tournament_entry(self, profile_store: ProfileStore) -> bool:
        try:
            profile_store.record_tournament_entry()
        except OSError as exc:
            self._ctx.log(f"Saving the tournament entry failed: {exc}", event="profile_save_failed", error=str(exc))
            return False
        self._tourney_entered_stored = True
        return True

    def _record_entered(self, profile_store: ProfileStore) -> None:
        """nav's trophy opened the leaderboard: the open tournament is already entered. Stored, so a restart does not
        open it again (a failed save only costs another look)."""
        self._save_tournament_entry(profile_store)

    def _record_person_entry(self, profile_store: ProfileStore) -> None:
        """A battle started while nav's entry was held, with no ticket tap from nav (or nav held partway): the person
        may have spent a ticket. An entry is stored (retried every tick until saved), so no ticket goes out until a
        verified closed Home releases it."""
        self._person_entry_unsaved = True
        self._save_person_entry(profile_store)

    def _save_person_entry(self, profile_store: ProfileStore) -> None:
        if self._save_tournament_entry(profile_store):
            self._person_entry_unsaved = False
            self._tourney_release_pending = False  # an older closed Home's release must not erase this entry

    def _release_unsent_entry(self, profile_store: ProfileStore, entry: dict[str, Any]) -> None:
        """The join BATTLE certainly was not sent: its reservation is removed, and only it. A failed save keeps it."""
        try:
            self._tourney_entered_stored = profiles.tournament_entry_holds(profile_store.unreserve_tournament_entry(entry))
        except OSError as exc:
            self._ctx.log(f"Releasing the unsent tournament entry failed: {exc}", event="profile_save_failed",
                          error=str(exc))

    def _hold_tournament_entry(
        self, pid: str, frame: np.ndarray | None, screen_name: str, now: float, rules: dict[str, Any],
        profile_store: ProfileStore,
    ) -> None:
        """No ticket tap was sent: hold now, saving the refusing frame and notifying once; the person settles it. The
        person may enter this tournament themselves while it holds, so an entry is saved now (retried until saved): a
        restart during the hold cannot forget it and buy a second ticket."""
        self._end_entry_episode()
        self._tourney_ticket_profile = pid
        self._start_ticket_hold(frame, screen_name, now, rules)
        self._record_person_entry(profile_store)

    def _start_ticket_hold(self, frame: np.ndarray | None, screen_name: str, now: float, rules: dict[str, Any]) -> None:
        """Hold for the person: the first frame saved and one notice (none when this screen already had both)."""
        noticed = self._tourney_offer_notified or self._tourney_prize_notified
        saved = frame is not None and self._capture_tournament_reference(frame, now, first=not noticed)
        self._tourney_ticket_held = True
        if not self._tourney_prize_notified:
            self._tourney_offer_notified = True  # ordinary board detection sees the same dialog after a release
        sent = self._tourney_ticket_tried
        what = "Tournament ticket tap did not reach the battle HUD" if sent else "Tournament entry stopped before BATTLE"
        self._ctx.log(f"{what}; holding for manual action", event="tournament_ticket_hold", actual=screen_name,
                      reference_saved=saved, ticket_sent=sent)
        reference = "saved a reference frame" if saved else "reference frame unavailable"
        self._set_hold(HoldReason.TOURNAMENT_TICKET_POPUP, rules, notify_msg=None if noticed else (
            f"Tournament ticket popup: {reference}. If a confirmation is shown, tap it yourself." if sent else
            f"Tournament entry stopped partway: {reference}. Finish or close the Tournament screen yourself."))

    def _schedule_tournament_trophy(
        self, target: screens.Target, now: float, *, rules: dict[str, Any], profile_store: ProfileStore,
    ) -> bool:
        """The trophy tap may wait out the usual delay; every later entry step is sent in the tick that verified it."""
        return self._schedule_or_execute(
            action_key="tournament_open", target=target, now=now, status_prefix="tapping tournament trophy",
            detect_event="tournament_trophy_detected", detect_msg="Tournament is open -> trophy",
            execute_fn=lambda: self._open_tournament_trophy(rules=rules, profile_store=profile_store),
            min_delay=self._home_start_wait(now),
        )

    def _hold_or_status(self, rules: dict[str, Any], default: str = "watching") -> str:
        return (
            self._format_hold_label(self.hold_reason, rules, detected_tier=self.current_tier)
            if self.hold_reason
            else default
        )

    def _log_profile_switch(self, profile_store: ProfileStore, prev_pid: str | None, run_pid: str | None) -> None:
        if not run_pid or run_pid == prev_pid:
            return
        prof = profile_store.get(run_pid)
        name = prof["name"] if prof else run_pid
        self._ctx.log(
            f"Active profile switched: {prev_pid} -> {name}",
            event="profile_switched", profile_id=run_pid, profile_name=name, previous_profile_id=prev_pid,
        )

    def _scrape_and_record(
        self, frame: np.ndarray, profile_store: ProfileStore, profile_id: str | None,
        on_run_ended_fn: Callable[[np.ndarray], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        rec = on_run_ended_fn(frame)
        if rec is not None and profile_id:
            self._record_profile_run(profile_store, profile_id, rec)
        return rec

    def record_run_end(
        self, frame: np.ndarray, profile_store: ProfileStore,
        on_run_ended_fn: Callable[[np.ndarray], dict[str, Any] | None],
    ) -> dict[str, Any] | None:
        """GAME STATS read with no tap (Run Flow off, or the person's touch hold): the run's record, to the active profile."""
        return self._scrape_and_record(frame, profile_store, profile_store.snapshot().get("active_id"), on_run_ended_fn)

    def _refresh_closed_home(self, profile_store: ProfileStore, now: float) -> None:
        fresh_home, home = self._fresh_verified_screen()
        if home is not None:
            self._note_screen(home, fresh_home, now, verified=True)
            self._sync_tourney_store(profile_store)

    def _dispatch_boundary(
        self, action_key: str, *, rules: dict[str, Any], profile_store: ProfileStore,
        on_run_ended_fn: Callable[[np.ndarray], dict[str, Any] | None], on_battle_started_fn: Callable[..., None],
    ) -> bool:
        if action_key == "tournament_open":
            return self._open_tournament_trophy(rules=rules, profile_store=profile_store)
        eff_pid = profile_store.snapshot().get("active_id")

        if action_key == "tournament_stats_ok":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="tournament_stats", target_name="ok", reason="run_flow:tournament_stats_ok",
                profile_id=eff_pid, dst_screen="home",
            )
            self._tourney_ok_tapped = self._tourney_ok_tapped or ok
            return ok

        if action_key == "tournament_prize_claim":
            # Rule 2 carve-out: the finished tournament's free prize, one CLAIM per Tournament ID; identify
            # re-reads the whole prize layout on the tap frame, and _verify_prize_claim reads the result fresh
            ok, res, scr = self._execute_verified_tap(
                expected_screen="tournament_prize", target_name="claim", reason="run_flow:tournament_prize_claim",
                profile_id=eff_pid, dst_screen="tournament_board", cooldown_sec=self._ctx.menu_cooldown_sec,
                before_tap_fn=lambda _f, s, _t: self._prize_unclaimed(s),
            )
            if res is not None and (res.get("dry_run") or not res.get("dispatched", True)):
                ok = False
                self._clear_expectation()
            if (ok or (res or {}).get("outcome_unknown")) and scr is not None:
                self._tourney_prize_claimed_id = scr.facts["tournament_id"]
                self.step_failures = 0  # the CLAIM's own result gets every retry
                self._tourney_offer_notified = False  # an offer read while verifying is this attempt's one notice
                # A send whose outcome is unknown is verified the same way as a confirmed one
                self._expected_next, self._expected_from, self._expected_target = (
                    scr.targets["claim"].expects, "tournament_prize", "claim"
                )
            return ok

        if action_key == "event_boost_close":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="event_boost_offer", target_name="close", reason="run_flow:event_boost_close",
                profile_id=eff_pid, dst_screen="home",
            )
            return ok

        if action_key == "update_available_close":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="update_available", target_name="close", reason="run_flow:update_available_close",
                profile_id=eff_pid, dst_screen="home",
            )
            return ok

        if action_key == "calendar_claim":
            # Rule 2 carve-out: the login calendar's free daily reward
            ok, res, _ = self._execute_verified_tap(
                expected_screen="holiday_calendar", target_name="claim", reason="run_flow:calendar_claim",
                profile_id=eff_pid, cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            if ok or (res or {}).get("outcome_unknown"):
                self._calendar_claims += 1
                self.step_failures = 0  # the HOME tap that found the calendar was a miss; its own steps get every retry
                self._calendar_claimed_at, self._calendar_result_unread = time.monotonic(), True
            return ok

        if action_key == "calendar_dismiss":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="calendar_reveal", target_name="dismiss", reason="run_flow:calendar_dismiss",
                profile_id=eff_pid, cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            return ok

        if action_key == "calendar_close":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="holiday_calendar", target_name="close", reason="run_flow:calendar_close",
                profile_id=eff_pid, dst_screen="home",
                # never past a CLAIM the preview missed
                before_tap_fn=lambda _f, s, _t: "claim" not in s.targets or self._calendar_claims >= _CALENDAR_MAX_CLAIMS,
            )
            return ok

        if action_key == "free_ticket_claim":
            # Rule 2 carve-out: the free ticket a newly opened tournament offers over Home
            ok, res, _ = self._execute_verified_tap(
                expected_screen="free_ticket", target_name="claim", reason="run_flow:free_ticket_claim",
                profile_id=eff_pid, dst_screen="home", cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            if ok or (res or {}).get("outcome_unknown"):
                self._free_ticket_claims += 1
                self._free_ticket_claimed_at = time.monotonic()
            return ok

        if action_key == "free_ticket_reveal_claim":
            ok, _, _ = self._execute_verified_tap(
                expected_screen="tournament_ticket", target_name="claim", reason="run_flow:free_ticket_reveal_claim",
                profile_id=eff_pid, dst_screen="home", cooldown_sec=self._ctx.menu_cooldown_sec,
                before_tap_fn=lambda _f, _s, _t: self._own_ticket_reveal(),
            )
            return ok

        if action_key == "tournament_board_return":
            if not (self._tourney_ok_tapped or self._home_since_battle is False):
                self.pending_action = None  # the board's origin changed since it was scheduled: it is the person's
                return False
            ok, res, _ = self._execute_verified_tap(
                expected_screen="tournament_board", target_name="return", reason="run_flow:tournament_board_return",
                profile_id=eff_pid, dst_screen="home",
            )
            if ok or (res or {}).get("outcome_unknown"):  # one return per run end: a reopened board is the user's
                self._tourney_ok_tapped, self._home_since_battle = False, None
            return ok

        if action_key == "end_stats_home":
            ok, res, _ = self._execute_verified_tap(
                expected_screen="game_stats", target_name="home", reason="run_flow:end_stats_home",
                profile_id=eff_pid, dst_screen="home",
                before_tap_fn=lambda f, _s, _t: (self._scrape_and_record(f, profile_store, eff_pid, on_run_ended_fn), True)[1],
            )
            if not ok or res is None:
                return False
            self.nav_state = self._hold_or_status(rules, default="tapped HOME")
            self._ctx.log(f"End Stats -> HOME tapped at {res['x']},{res['y']}", event="end_stats_home_tapped", x=res["x"], y=res["y"])
            return True

        if action_key == "end_stats_retry":
            def _before_retry(fresh: np.ndarray, _s: screens.Screen, _t: screens.Target) -> bool:
                self._scrape_and_record(fresh, profile_store, eff_pid, on_run_ended_fn)
                why = self.legacy_guard(rules, profile=profile_store.get(eff_pid), detected_tier=self.current_tier, check_tier=True, has_tier_arrows=False)
                if why is not None:
                    self._set_hold(why, rules, detected_tier=self.current_tier)
                    return False
                return self._slot_still_starts("end_stats_retry", rules, profile_store)

            ok, res, _ = self._execute_verified_tap(
                expected_screen="game_stats", target_name="retry", reason="run_flow:end_stats_retry",
                profile_id=eff_pid, dst_screen="battle", before_tap_fn=_before_retry,
            )
            if not ok or res is None:
                return False
            self.runs_restarted += 1
            self.clear_hold()
            self.nav_state = "tapped RETRY"
            self._clear_queued_after_battle(profile_store, eff_pid)
            on_battle_started_fn(exact=True, tier=self.current_tier, kind="end_stats_retry")
            self._ctx.log(
                f"End Stats -> RETRY tapped at {res['x']},{res['y']}",
                event="end_stats_retry_tapped", x=res["x"], y=res["y"], tier=self.current_tier, runs_restarted=self.runs_restarted,
            )
            return True

        if action_key in ("home_resume", "welcome_back_resume"):
            src, where = ("home", "Home") if action_key == "home_resume" else ("welcome_back", "WELCOME BACK")
            ok, res, scr = self._execute_verified_tap(
                expected_screen=src, target_name="resume", reason=f"run_flow:{action_key}",
                profile_id=eff_pid, dst_screen="battle",
            )
            if not ok or res is None:
                return False
            if scr is not None and scr.facts.get("tier") is not None:
                self.current_tier = scr.facts["tier"]
            self.clear_hold()
            self.nav_state = "tapped RESUME"
            on_battle_started_fn(exact=False, tier=self.current_tier, kind="home_resume")
            self._ctx.log(
                f"{where} -> RESUME tapped at {res['x']},{res['y']}",
                event="home_resume_tapped", x=res["x"], y=res["y"], tier=self.current_tier,
            )
            return True

        run_pid = self._active_profile_id or eff_pid
        saved_new_active = False

        def _before_battle(_f: np.ndarray, scr: screens.Screen, _t: screens.Target) -> bool:
            # The tap frame's own tournament state (a preview can show it closed): an open one takes the slot first
            self._last_tournament_open = bool(scr.facts.get("tournament_open"))
            if not self._slot_still_starts("home_battle", rules, profile_store):
                return False
            tval = scr.facts.get("tier")
            if tval is not None:
                self.current_tier = tval
            prof = profile_store.get(run_pid)
            if prof is not None and not profiles.tier_matches(prof, tval, ceiling_reached=self.ceiling_tier_reached):
                self._set_hold(HoldReason.TIER_MISMATCH, rules, profile=prof, detected_tier=tval)
                return False
            why = self.legacy_guard(
                rules, profile=prof, detected_tier=tval,
                check_tier=True, has_tier_arrows=("tier_next" in scr.targets or "tier_prev" in scr.targets),
            )
            if why is not None:
                self._set_hold(why, rules, profile=prof, detected_tier=tval)
                return False
            if run_pid and run_pid != eff_pid:
                # Last step before the tap (same tick, after the final slot pick): save the run's profile as
                # active, so the store always names the running profile (credit, RETRY, restarts). No save, no tap.
                if not self._activate_start_profile(profile_store, run_pid, rules, name=prof["name"] if prof else run_pid):
                    return False
                nonlocal saved_new_active
                saved_new_active = True
            return True

        ok, res, scr = self._execute_verified_tap(
            expected_screen="home", target_name="battle", reason="run_flow:home_battle",
            profile_id=run_pid, dst_screen="battle", before_tap_fn=_before_battle,
        )
        if not ok or res is None:
            if res is not None and run_pid:
                # The ADB dispatch failed (connect or timeout): it may or may not have reached the game. Settle it
                # from the next verified frame instead of guessing.
                self._pending_start = (run_pid, eff_pid)
            elif saved_new_active:
                # Confirmed refusal (the tap never went out): put the previous active profile back.
                self._restore_previous(profile_store, eff_pid, run_pid)
            return False
        if scr is not None and scr.facts.get("tier") is not None:
            self.current_tier = scr.facts["tier"]
        self._log_profile_switch(profile_store, eff_pid, run_pid)
        self.runs_restarted += 1
        self.clear_hold()
        self.nav_state = "tapped BATTLE"
        on_battle_started_fn(exact=True, tier=self.current_tier, kind="home_battle")
        self._ctx.log(
            f"Home -> BATTLE tapped at {res['x']},{res['y']}",
            event="home_battle_tapped", x=res["x"], y=res["y"], tier=self.current_tier, runs_restarted=self.runs_restarted,
        )
        self._clear_queued_after_battle(profile_store, run_pid)
        return True

    def _restore_previous(self, profile_store: ProfileStore, prev_pid: str | None, run_pid: str) -> None:
        """Undo the pre-tap save of a start that did not happen, so it changes nothing (a cancel made now applies)."""
        if not prev_pid or prev_pid == run_pid:
            return
        try:
            profile_store.activate(prev_pid)
        except (OSError, KeyError) as exc:
            name = (profile_store.get(run_pid) or {}).get("name", run_pid)
            self._ctx.notify(
                f"Could not restore the previous profile; {name} stays active, so a queue cancel made now will not apply.",
                "Tower Pilot",
            )
            self._ctx.log(f"Restoring the previous active profile failed: {exc}", event="profile_save_failed", error=str(exc))

    @property
    def pending_start_ids(self) -> tuple[str | None, ...]:
        return self._pending_start or ()

    def _fresh_verified_screen(self) -> tuple[np.ndarray | None, screens.Screen | None]:
        """The tap gates' grab: a fresh ADB frame, identified only if the game is unobstructed in front."""
        self._last_verified_frame = None
        try:
            fresh, input_display = self._ctx.grab_verified_frame()
            if not self._ctx.check_foreground(input_display)[0]:
                return fresh, None
            self._last_verified_frame = fresh
        except Exception:
            return None, None
        try:
            screen = self._read_screen(fresh, time.monotonic())
        except Exception:
            return fresh, None  # unread (logged on the outage clock); the frame stays for a layout check
        if screen is not None and screen.name == "battle":
            self._home_since_battle = False
        return fresh, screen

    def _settle_tournament_ticket(
        self, now: float, rules: dict[str, Any], profile_store: ProfileStore,
        on_battle_started_fn: Callable[..., None],
    ) -> None:
        """Resolve the ticket tap on a fresh frame and leave every non-battle result to the player."""
        if self._tourney_ticket_held:
            self._set_hold(HoldReason.TOURNAMENT_TICKET_POPUP, rules)
        if now < self.cooldown_until or now - self.last_scan < self._ctx.scan_interval_sec:
            return
        self.last_scan = now
        fresh, screen = self._fresh_verified_screen()
        if fresh is None or screen is None:
            return
        pid = self._tourney_ticket_profile
        self._note_screen(screen, fresh, now, verified=True)
        if self._tourney_release_pending:
            self._sync_tourney_store(profile_store)
        if screen.name == "battle":
            sent = self._tourney_ticket_tried
            self._tourney_ticket_profile = None
            self._tourney_ticket_tried = True  # entered (by nav's tap or the person's): this tournament is done
            if not sent:  # no ticket tap went out: the person started this battle; not credited as a tournament entry
                self._record_person_entry(profile_store)
                self.on_enter_battle(flow_enabled=True)
                self._ctx.log("A battle started while the tournament entry was held; not credited as a tournament entry",
                              event="tournament_entry_unconfirmed", profile_id=pid)
                return
            self.runs_restarted += 1
            self.current_tier = None  # the Home tier doesn't describe a tournament battle
            on_battle_started_fn(exact=False, tier=None, kind="tournament_entry")
            self._clear_queued_after_battle(profile_store, pid)
            self.on_enter_battle(flow_enabled=True)
            self._ctx.log("Tournament battle verified after the ticket tap", event="tournament_entered",
                          profile_id=pid, runs_restarted=self.runs_restarted)
            return
        if self._tourney_ticket_held and screen.name == "home" and screen.facts.get("tournament_closed"):
            self._tourney_ticket_profile = None
            self._tourney_ticket_held = False
            self._tourney_ticket_tried = False
            self.clear_hold()
            self.nav_state = "watching"
            return
        if self._tourney_ticket_held:
            if screen.name == "unknown":
                self._capture_tournament_reference(fresh, now)
            return
        self._start_ticket_hold(fresh, screen.name, now, rules)

    def recheck_settled_run(self, now: float) -> None:
        """A preview HUD after a run was credited at settlement: clear the guard only if a fresh verified frame is
        in battle (a real new run). A stale preview HUD alone never clears it."""
        if not self.settled_run_credited or now - self.last_scan < self._ctx.scan_interval_sec:
            return
        self.last_scan = now
        scr = self._fresh_verified_screen()[1]
        if scr is not None and scr.name == "battle":
            self.settled_run_credited = False

    def settle_pending_start(
        self, profile_store: ProfileStore, on_battle_started_fn: Callable[..., None],
        on_run_ended_fn: Callable[[np.ndarray], dict[str, Any] | None], now: float,
    ) -> None:
        """Settle a BATTLE tap whose ADB dispatch failed, only from a fresh foreground-verified ADB frame (a preview
        frame can trigger this, never decide it): battle, GAME STATS (Home only reaches it through a run) or a saved
        run (Home with RESUME, or WELCOME BACK) mean it started; Home with BATTLE and no RESUME means it did not."""
        if self._pending_start is None or now - self.last_scan < self._ctx.scan_interval_sec:
            return
        fresh, scr = self._fresh_verified_screen()
        verified = self._last_verified_frame  # set only once the game is unobstructed in front
        if scr is None and verified is not None and self._pixel_ready(now):
            scr = self._pixel_game_stats(verified)  # the run started and ended, read by layout while OCR fails
        resume = scr is not None and self._shows_saved_run(scr)
        if scr is None or not (scr.name in ("battle", "game_stats") or resume or (scr.name == "home" and "battle" in scr.targets)):
            self.last_scan = now
            return
        started = scr.name != "home" or resume
        run_pid, prev_pid = self._pending_start
        self._pending_start = None
        self.settled_run_credited = False
        if not started:
            self._restore_previous(profile_store, prev_pid, run_pid)
            return
        # It started: finish the bookkeeping a successful BATTLE tap does (credit already follows the saved profile).
        self._log_profile_switch(profile_store, prev_pid, run_pid)
        self.runs_restarted += 1
        on_battle_started_fn(exact=False, tier=self.current_tier, kind="home_battle")  # a new run: its stats are unlogged
        self._clear_queued_after_battle(profile_store, run_pid)
        if scr.name == "game_stats":  # credit the run from this verified frame now; a tap cooldown may delay the scan
            if self._scrape_and_record(fresh, profile_store, run_pid, on_run_ended_fn) is not None:
                self.settled_run_credited = True  # until a new start or Home: a preview HUD now is the stale old run

    @staticmethod
    def _clear_queued_after_battle(profile_store: ProfileStore, profile_id: str | None) -> None:
        if not profile_id:
            return
        clear_q = getattr(profile_store, "clear_queued", None)
        if callable(clear_q):
            clear_q(profile_id)
        elif profile_store.snapshot().get("queued_id") == profile_id:
            profile_store.queue_next(None)

    def step(
        self,
        frame: np.ndarray,
        now: float,
        *,
        cfg: dict[str, Any],
        profile_store: ProfileStore,
        on_run_ended_fn: Callable[[np.ndarray], dict[str, Any] | None],
        on_battle_started_fn: Callable[..., None],
        force_home: bool = False,
    ) -> bool:
        """One-tap-per-tick off-battle navigation & passive run-end scraping."""
        flow_cfg = cfg.get("run_flow", {})
        auto_home, auto_battle = bool(flow_cfg.get("auto_home")), bool(flow_cfg.get("auto_battle"))
        auto_retry, auto_resume = bool(flow_cfg.get("auto_retry")), bool(flow_cfg.get("auto_resume"))
        rules = cfg.get("run_rules", {}) if isinstance(cfg.get("run_rules"), dict) else {}
        must_go_home = bool(force_home)
        self._run_end_home_route = auto_home and auto_battle
        self._sync_tourney_store(profile_store)
        if self._last_step_at is not None and now - self._last_step_at > _WATCH_GAP_SEC:
            self.restart_home_wait()  # a backstop for any owner that does not say so
        self._last_step_at = now

        def _dispatch(key: str) -> bool:
            return self._dispatch_boundary(
                key, rules=rules, profile_store=profile_store,
                on_run_ended_fn=on_run_ended_fn, on_battle_started_fn=on_battle_started_fn,
            )

        if self.tournament_ticket_pending:
            self._settle_tournament_ticket(now, rules, profile_store, on_battle_started_fn)
            return True  # nav owns the screen until the person settles it: no Home harvest meanwhile

        if self._pending_start is not None:
            self.settle_pending_start(profile_store, on_battle_started_fn, on_run_ended_fn, now)
            if self._pending_start is not None:
                self.nav_state = "waiting (confirming BATTLE start)"
                return False

        if self.prize_claim_pending:
            # The CLAIM's result is read before anything else, Run Flow on or off; nav keeps the screen meanwhile
            if now < self.cooldown_until or now - self.last_scan < self._ctx.scan_interval_sec:
                return True
            self.last_scan = now
            return self._verify_prize_claim(now, rules)

        # With Run Flow off, nav's one job is the UPDATE AVAILABLE dialog's X: while it is on the frame, or its close
        # is in flight, the steps below run for it alone (popup_only), with the same tap frame re-read, post-condition
        # and 3-strike hold as with Run Flow on
        popup_only = not (_flow_any_enabled(flow_cfg) or must_go_home)
        if popup_only and not self._update_popup_in_play(frame, now):
            self.pending_action = None
            self.clear_hold()
            self._clear_expectation()  # nothing verifies taps while nav is off; never leave one owning the screen
            self.step_failures = 0  # the next dialog, or Run Flow back on, starts with a full 3-tap budget
            self._update_popup_cycle, self._update_popup_gone_since = False, None
            # nothing is read while off: no outage, and the next one saves its own unread GAME STATS frame
            self._ocr_fail_since, self._pixel_stats_armed, self._stats_unread_saved = None, False, False
            self._end_entry_episode()
            # nothing is watched while off: a board seen after Run Flow is back is of unknown origin
            self._tourney_ok_tapped, self._home_since_battle = False, None
            self.nav_state = NAV_STATE_OFF
            if self._tourney_entered_stored and now - self._tourney_closed_checked_at >= _TOURNEY_CLOSED_CHECK_SEC:
                self._tourney_closed_checked_at = now
                self._refresh_closed_home(profile_store, now)  # a closed Home lifts the limit
            if now - self.last_scan >= self._ctx.scan_interval_sec:
                self.last_scan = now
                try:
                    if detectors.detect_end_stats_home(frame) is not None:
                        self.current_screen = "game_stats"
                        self.record_run_end(frame, profile_store, on_run_ended_fn)
                except Exception:
                    pass
            return False
        if popup_only:
            # Even on the first tick after Run Flow went off, nothing Run Flow left behind may act or count here: no
            # entry step, no other scheduled tap, no other tap's post-condition, no hold but the dialog's own
            self._end_entry_episode()
            if self.pending_action is not None and self.pending_action[0] != "update_available_close":
                self.pending_action = None
            if self._expected_from is not None and self._expected_from != "update_available":
                self._clear_expectation()
                self.step_failures = 0
            if self.hold_reason is not None and not self._update_popup_held:
                self.clear_hold()
                self.step_failures = 0

        if now < self.cooldown_until:
            self.nav_state = f"cooldown ({int(self.cooldown_until - now)}s)"
            return False

        if self.pending_action is not None:
            key, tgt, due = self.pending_action
            enabled_map = {
                "end_stats_home": auto_home or must_go_home,
                "end_stats_retry": auto_retry and not must_go_home,
                "home_battle": auto_battle and not must_go_home,
                "home_resume": auto_resume,
                "welcome_back_resume": auto_resume,
                "tournament_open": auto_battle and not must_go_home,
                "tournament_stats_ok": auto_home or must_go_home,
                "tournament_board_return": auto_home or must_go_home,
                "tournament_prize_claim": auto_home or must_go_home,
            }
            if key in enabled_map and not enabled_map[key]:
                self.pending_action = None
                if key == "tournament_open":
                    self._end_entry_episode()
                self.nav_state = "watching"
                return False
            if key in ("home_battle", "end_stats_retry"):
                why = self.legacy_guard(rules, profile=profile_store.get(profile_store.snapshot().get("active_id")), detected_tier=self.current_tier, check_tier=False, has_tier_arrows=False)
                if why is not None:
                    self.pending_action = None
                    self._set_hold(why, rules)
                    return False
                if not self._slot_still_starts(key, rules, profile_store):
                    self.pending_action = None
                    return False
            if now < due:
                if key in _HOME_START_KEYS and self._home_start_interrupted(frame, now):
                    self.pending_action = None
                    if key == "tournament_open":
                        self._end_entry_episode()
                    self.nav_state = "watching"
                    return False
                self.nav_state = f"tapping {tgt.label} in {due - now:.1f}s"
                return False
            return _dispatch(key)

        if now - self.last_scan < self._ctx.scan_interval_sec:
            if self.nav_state in ("off", "stopped", "in battle") and not popup_only:
                self.nav_state = "watching"
            return False
        self.last_scan = now

        if self._tourney_step is not None:
            return self._entry_episode_tick(now, rules, profile_store, entering=auto_battle and not must_go_home)

        try:
            screen = self._read_screen(frame, now)
        except Exception as exc:
            pixel = self._pixel_game_stats(frame) if (auto_home or must_go_home) and self._pixel_ready(now) else None
            if pixel is None:
                if self.hold_reason not in _HARD_NAV_HOLDS:  # a hold keeps its label through a failed read
                    self.nav_state = "ocr error"
                return False
            if not self._pixel_stats_armed:
                self._pixel_stats_armed = True
                self._ctx.log(
                    f"Screen OCR failing for {int(now - self._ocr_fail_since)}s ({exc}); GAME STATS recognised by its "
                    "layout -> HOME", event="end_stats_pixel_fallback", error=str(exc),
                )
            screen = pixel

        self._note_screen(screen, frame, now)
        if self._own_return_check is not None and screen.name != "unknown":
            # The first identified read after nav's own Return: that screen still up on a fresh frame means it failed
            if screen.name != self._own_return_check:
                self._own_return_check = None
            else:
                _fresh_board, still = self._fresh_verified_screen()
                if still is not None and still.name != "unknown":
                    left_open = still.name == self._own_return_check
                    self._own_return_check = None
                    if left_open:
                        self._own_board_left_open()
        if ((self._tourney_entered_stored or self._tourney_recheck_after_run) and screen.name == "home"
                and screen.facts.get("tournament_closed")):
            # The ticket limit clears only on a fresh, in-front ADB Home (never a cached preview frame)
            self._refresh_closed_home(profile_store, now)
        if screen.name == "battle":
            self.on_enter_battle(flow_enabled=not popup_only)
            return False
        held_from = self._expected_from
        if not self._verify_post_condition(screen, rules):
            # The dialog's own hold only when it stayed up (or nothing was read): a 3rd miss onto another recognised
            # screen is an ordinary nav hold, kept until Unstick
            self._update_popup_held = held_from == "update_available" and screen.name in ("update_available", "unknown")
            return False
        self._note_calendar(screen)
        self._note_free_ticket(screen)
        if screen.name not in ("update_available", "unknown"):
            self._update_popup_cycle = False
            if self._update_popup_held:
                # The dialog is gone (closed by hand): its hold ends with it, Run Flow on or off
                self.clear_hold()
                self.step_failures = 0
                self.nav_state = NAV_STATE_OFF if popup_only else "watching"
        resumable = auto_resume and screen.name in ("home", "welcome_back") and "resume" in screen.targets
        # Each press of the dialog's Resume may spend one of the game's few resumes: its own 3-strike hold stands
        if self.hold_reason in _HARD_NAV_HOLDS and not (resumable and screen.name == "home"):
            return False
        if popup_only and screen.name != "update_available":
            self.nav_state = NAV_STATE_OFF
            return False

        # Off-battle Cards/Modules require positive proof of Home since startup/battle (never trust a lone
        # Cards/Modules read on startup or during a live battle if the return bar failed to OCR).
        if screen.name in ("cards", "modules") and self._home_since_battle is not True:
            self.nav_state = "watching (battle overlay)"
            return False

        if screen.name == "home":
            if screen.facts.get("tier") is not None:
                self.current_tier = screen.facts["tier"]
            self._last_tournament_open = bool(screen.facts.get("tournament_open", False))
        elif screen.name == "cards" and screen.facts.get("active_preset"):
            self.verified_cards_preset = screen.facts["active_preset"]
        elif screen.name == "modules" and screen.facts.get("active_preset"):
            self.verified_modules_preset = screen.facts["active_preset"]

        # Priority 1: Crash RESUME overrides holds; when auto_resume is OFF, never tap Home controls over a crashed run!
        if resumable:
            self.clear_hold()
            # RESUME BATTLE shows after a crash and after Exit Battle -> Go Home alike: name what is seen
            action_key, seen = (
                ("home_resume", "on Home (RESUME BATTLE)") if screen.name == "home"
                else ("welcome_back_resume", f"in the WELCOME BACK dialog (wave {screen.facts.get('wave')})")
            )
            return self._schedule_or_execute(
                action_key=action_key, target=screen.targets["resume"], now=now,
                status_prefix="tapping RESUME", detect_event="home_resume_detected",
                detect_msg=f"Saved run {seen} -> RESUME", tier=screen.facts.get("tier"),
                execute_fn=lambda: _dispatch(action_key),
            )
        if self.resume_pending:
            self.nav_state = "watching (resume pending)"
            return False

        # A tournament run is over: its stats dialog's OK, then the leaderboard it opens, go Home (End Stats -> Home).
        # One of unknown origin (Home seen since the last battle, or nothing seen since startup) is left alone; a board
        # nav opened itself was already left in the tick that refused its BATTLE.
        if screen.name == "tournament_board":
            after_run = self._tourney_ok_tapped or self._home_since_battle is False
            if not after_run or not (auto_home or must_go_home) or "return" not in screen.targets:
                self.nav_state = "watching (tournament)"
                return False
            return self._schedule_or_execute(
                action_key="tournament_board_return", target=screen.targets["return"], now=now,
                status_prefix="tapping Return To Game", detect_event="tournament_board_detected",
                detect_msg="Tournament leaderboard after the run -> Tap To Return To Game",
                execute_fn=lambda: _dispatch("tournament_board_return"),
            )
        if screen.name == "free_ticket":
            # Re-identified on the tap frame; one that stays ends in the 3-strike post-condition hold, one that keeps
            # coming back after its reveal (each CLAIM verified) in this one
            if self._free_ticket_claims >= _FREE_TICKET_MAX_CLAIMS:
                self._set_hold(
                    HoldReason.NAV_VERIFY_FAILED, rules, label_override="holding (free ticket still offered)",
                    notify_msg="Navigation paused: the Free Ticket dialog is still open after 3 CLAIM taps.",
                )
                return False
            return self._schedule_or_execute(
                action_key="free_ticket_claim", target=screen.targets["claim"], now=now,
                status_prefix="claiming the free tournament ticket", detect_event="free_ticket_detected",
                detect_msg="Free Ticket dialog over Home -> CLAIM", execute_fn=lambda: _dispatch("free_ticket_claim"),
            )
        if screen.name == "tournament_ticket" and "claim" in screen.targets and self._own_ticket_reveal():
            return self._schedule_or_execute(
                action_key="free_ticket_reveal_claim", target=screen.targets["claim"], now=now,
                status_prefix="claiming the ticket reveal", detect_event="free_ticket_reveal_detected",
                detect_msg="Free ticket reveal -> CLAIM", execute_fn=lambda: _dispatch("free_ticket_reveal_claim"),
            )
        if screen.name in ("tournament_ticket", "tournament_join", "tournament_heat"):
            self.nav_state = "watching (tournament)"  # only nav's own entry episode taps these (and only in its tick)
            return False
        if screen.name == "tournament_stats":
            # Its tier, wave and coins are not read yet: its frame kept to build that read (the ledger's exact match)
            self._capture_tournament_reference(frame, now)
            if not (auto_home or must_go_home) or "ok" not in screen.targets:
                self.nav_state = "watching (tournament stats)"
                return False
            return self._schedule_or_execute(
                action_key="tournament_stats_ok", target=screen.targets["ok"], now=now,
                status_prefix="tapping OK", detect_event="tournament_stats_detected",
                detect_msg="Tournament over (TOURNAMENT STATS) -> OK",
                execute_fn=lambda: _dispatch("tournament_stats_ok"),
            )
        # A finished tournament's prize: its free CLAIM once (End Stats -> Home), then the leaderboard route above
        if screen.name == "tournament_prize":
            claim = screen.targets.get("claim")
            if not self._prize_unclaimed(screen) or claim is None or not (auto_home or must_go_home):
                self._hold_for_prize(frame, now)
                return False
            return self._schedule_or_execute(
                action_key="tournament_prize_claim", target=claim, now=now,
                status_prefix="tapping prize CLAIM", detect_event="tournament_prize_detected",
                detect_msg="Finished tournament's prize -> CLAIM",
                execute_fn=lambda: _dispatch("tournament_prize_claim"),
            )
        if screen.name == "event_boost_offer":
            # Its X, re-identified on the tap frame; the post-condition is Home, and an offer that stays ends in the
            # 3-strike post-condition hold like every nav tap
            return self._schedule_or_execute(
                action_key="event_boost_close", target=screen.targets["close"], now=now,
                status_prefix="closing the Event Boost offer", detect_event="event_boost_offer_detected",
                detect_msg="Event Boost offer over Home -> its X", execute_fn=lambda: _dispatch("event_boost_close"),
            )
        if screen.name == "update_available":
            if _flow_any_enabled(flow_cfg):
                # The owner, 2026-12-21: update at every update popup. Only off a run: the dialog over a Home whose
                # button reads BATTLE (no saved run), read again on a fresh frame. A refused or failed update leaves the dialog to its X below.
                def still_shown() -> bool:
                    _fresh, again = self._fresh_verified_screen()
                    return (again is not None and again.name == "update_available"
                            and again.facts.get("home_button") == "BATTLE")

                if self._ctx.start_app_update(still_shown):
                    return True
            self._update_popup_cycle = True
            # Its X, re-identified on the tap frame; the post-condition is Home, and a dialog that stays ends in the
            # 3-strike post-condition hold like every nav tap
            return self._schedule_or_execute(
                action_key="update_available_close", target=screen.targets["close"], now=now,
                status_prefix="closing the Update Available dialog", detect_event="update_available_detected",
                detect_msg="Update Available dialog over Home -> its X", execute_fn=lambda: _dispatch("update_available_close"),
            )
        if screen.name == "holiday_calendar":
            if "claim" in screen.targets and self._calendar_claims < _CALENDAR_MAX_CLAIMS:
                return self._schedule_or_execute(
                    action_key="calendar_claim", target=screen.targets["claim"], now=now,
                    status_prefix="claiming the login calendar reward", detect_event="holiday_calendar_detected",
                    detect_msg="Holiday Login Calendar over Home -> CLAIM", execute_fn=lambda: _dispatch("calendar_claim"),
                )
            if "claim" in screen.targets:
                self._calendar_result_unread = False  # still offered after every try: it never worked
            return self._schedule_or_execute(
                action_key="calendar_close", target=screen.targets["close"], now=now,
                status_prefix="closing the login calendar", detect_event="holiday_calendar_closing",
                detect_msg="Holiday Login Calendar, nothing to claim -> its X", execute_fn=lambda: _dispatch("calendar_close"),
            )
        if screen.name == "calendar_reveal":
            tgt = screen.targets["dismiss"]
            return self._schedule_or_execute(
                action_key="calendar_dismiss", target=tgt, now=now,
                status_prefix="closing the calendar reward", detect_event="calendar_reveal_detected",
                detect_msg=f"Login calendar reward ({screen.facts['prize']}) -> {tgt.label}",
                execute_fn=lambda: _dispatch("calendar_dismiss"),
            )

        if screen.name == "unknown":
            if (
                not screen.facts.get("tournament_offer")
                and self._tournament_capture_eligible(profile_store)
            ):
                self._capture_tournament_reference(frame, now)
            self.nav_state = self._hold_or_status(rules)
            return False

        store_snap = profile_store.snapshot()
        active_id = store_snap.get("active_id")
        current_prof = profile_store.get(active_id)
        if self._active_profile_id is None and active_id is not None:
            self._active_profile_id = active_id

        # Priority 2: GAME STATS boundary (scrape once, decide RETRY vs HOME).
        if screen.name == "game_stats":
            rec = self._scrape_and_record(frame, profile_store, active_id, on_run_ended_fn)
            if rec is not None and active_id:
                store_snap = profile_store.snapshot()
                current_prof = profile_store.get(store_snap.get("active_id"))
            ended_tier = (
                rec["tier"] if (rec and rec.get("tier") is not None)
                else (screen.facts.get("tier") if screen.facts.get("tier") is not None else self.current_tier)
            )
            if ended_tier is not None:
                self.current_tier = ended_tier

            next_prof, pick_hold = profiles.pick_active(
                self._ctx.now_local_fn(), store_snap,
                # a tournament is only planned here when this run end can reach Home and start it there
                tournament_open=self.tournament_enterable and self._run_end_home_route,
                global_finish_and_stop=bool(rules.get("finish_and_stop", False)),
            )
            eff_hold = pick_hold or self.legacy_guard(
                rules, profile=next_prof or current_prof, detected_tier=ended_tier, check_tier=True, has_tier_arrows=False
            )
            queued_id = store_snap.get("queued_id")
            queue_pending = bool(queued_id) and (next_prof is None or queued_id != next_prof["id"])
            if auto_retry and not must_go_home and "retry" in screen.targets:
                p_ok = next_prof is not None and profiles.presets_match(next_prof, self.verified_cards_preset, self.verified_modules_preset)
                t_ok = next_prof is not None and profiles.tier_matches(next_prof, ended_tier, ceiling_reached=self.ceiling_tier_reached)
                if profiles.should_direct_retry(
                    current_prof, next_prof, hold_reason=eff_hold, presets_verified=p_ok, tier_verified=t_ok,
                    queue_pending=queue_pending or self.tournament_check_due(store_snap),
                ):
                    self.clear_hold()
                    return self._schedule_or_execute(
                        action_key="end_stats_retry", target=screen.targets["retry"], now=now,
                        status_prefix="tapping RETRY", detect_event="end_stats_retry_detected",
                        detect_msg="GAME STATS detected -> RETRY",
                        execute_fn=lambda: _dispatch("end_stats_retry"),
                    )
                if eff_hold is not None:
                    self._set_hold(eff_hold, rules, profile=next_prof or current_prof, detected_tier=ended_tier)
                    if not (auto_home or must_go_home):
                        return False
            if (auto_home or must_go_home) and "home" in screen.targets:
                return self._schedule_or_execute(
                    action_key="end_stats_home", target=screen.targets["home"], now=now,
                    status_prefix="tapping HOME", detect_event="end_stats_detected",
                    detect_msg="GAME STATS detected -> HOME",
                    execute_fn=lambda: _dispatch("end_stats_home"),
                )
            switching = next_prof is not None and (current_prof is None or next_prof["id"] != current_prof["id"])
            if eff_hold is None and (switching or queue_pending):
                self.nav_state = "waiting (Up next needs End Stats -> Home)"
            return False

        # Priority 3: Menu navigation & battle start on home / cards / modules.
        if must_go_home or not auto_battle:
            self.nav_state = self._hold_or_status(rules)
            return False

        next_prof, pick_hold = profiles.pick_active(
            self._ctx.now_local_fn(), store_snap,
            tournament_open=self.tournament_enterable, global_finish_and_stop=bool(rules.get("finish_and_stop", False)),
        )
        has_arrows = screen.name == "home" and ("tier_next" in screen.targets or "tier_prev" in screen.targets)
        eff_hold = pick_hold or self.legacy_guard(
            rules, profile=next_prof or current_prof, detected_tier=self.current_tier,
            check_tier=(screen.name == "home"), has_tier_arrows=has_arrows,
        )
        if eff_hold is not None:
            self._set_hold(eff_hold, rules, profile=next_prof or current_prof, detected_tier=self.current_tier)
            return False

        self._sync_active_profile(profile_store, next_prof)
        assert next_prof is not None
        pid = next_prof["id"]
        if screen.name == "home":
            hw = screen.facts.get("highest_wave")
            if isinstance(hw, int) and not isinstance(hw, bool) and next_prof.get("runtime", {}).get("baseline_highest_wave") != hw:
                profile_store.set_baseline_wave(pid, hw)

        goal = profiles.next_goal(
            next_prof, verified_cards_preset=self.verified_cards_preset,
            verified_modules_preset=self.verified_modules_preset,
            current_tier=self.current_tier, ceiling_reached=self.ceiling_tier_reached,
        )
        action = goal["action"]
        if action == "hold":
            self._set_hold(str(goal.get("reason") or HoldReason.HOLD), rules, detected_tier=self.current_tier)
            return False

        target_screen = str(goal.get("target_screen") or "home")
        if screen.name != target_screen:
            path = screens.plan_path(screen.name, target_screen)
            if not path:
                self._set_hold(HoldReason.NAV_NO_PATH, rules, label_override=f"holding (no path {screen.name} -> {target_screen})")
                return False
            edge = path[0]
            if edge.target_name not in screen.targets:
                self.nav_state = f"waiting ({edge.target_name})"
                return False
            self.nav_state = f"navigating {screen.name} -> {edge.dst}"
            ok, _, _ = self._execute_verified_tap(
                expected_screen=screen.name, target_name=edge.target_name, reason=f"nav:{edge.src}_{edge.dst}",
                profile_id=pid, dst_screen=edge.dst, cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            return ok

        if action in ("select_card_preset", "select_module_preset"):
            wanted, kind_lbl = str(goal["preset"]), ("cards" if action == "select_card_preset" else "modules")
            tname = _preset_target_name(kind_lbl, wanted)
            if tname is None or tname not in screen.targets:
                self._set_hold(HoldReason.PRESET_MISSING, rules, label_override=f"holding ({kind_lbl} {wanted} not visible)")
                return False
            self.nav_state = f"switching {kind_lbl} -> {wanted}"
            ok, _, _ = self._execute_verified_tap(
                expected_screen=kind_lbl, target_name=tname, reason=f"nav:{kind_lbl}_{tname}",
                profile_id=pid, dst_screen=kind_lbl, cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            if ok:
                self._expected_preset = (kind_lbl, wanted)
            return ok

        if action == "set_tier":
            if self._tier_steps_taken >= _MAX_TIER_STEPS:
                self._set_hold(
                    HoldReason.TIER_STEP_LIMIT, rules, detected_tier=self.current_tier,
                    label_override="holding (tier step limit reached)",
                    notify_msg="Navigation paused: reached max 25 tier steps.",
                )
                return False
            cur = self.current_tier
            if goal.get("mode") == "fixed":
                if cur is None:
                    self.nav_state = "watching (tier unreadable)"
                    return False
                direction = "next" if cur < int(goal.get("value", 0)) else "prev"
                tname = "tier_next" if direction == "next" else "tier_prev"
                self.nav_state = f"stepping tier T{cur} -> T{cur + (1 if direction == 'next' else -1)}"
                tier_info = (direction, cur, False)
            else:
                tname, tier_info = "tier_next", ("next", cur, True)
                self.nav_state = f"pushing tier T{cur} -> max" if cur is not None else "pushing tier -> max"
            ok, _, _ = self._execute_verified_tap(
                expected_screen="home", target_name=tname, reason=f"nav:{tname}",
                profile_id=pid, dst_screen="home", cooldown_sec=self._ctx.menu_cooldown_sec,
            )
            if ok:
                self._expected_tier_step = tier_info
                self._tier_steps_taken += 1
            return ok

        if action == "enter_tournament":
            trophy = screen.targets.get("tournament")
            if self.tournament_entered:
                self.nav_state = "waiting (tournament already entered)"
                return False
            if not self._last_tournament_open or trophy is None:
                self.nav_state = "waiting (tournament trophy)"
                return False
            self._tourney_entry_profile = pid
            self.clear_hold()
            return self._schedule_tournament_trophy(trophy, now, rules=rules, profile_store=profile_store)

        if action == "start_battle" and "battle" in screen.targets:
            self.clear_hold()
            return self._schedule_or_execute(
                action_key="home_battle", target=screen.targets["battle"], now=now,
                status_prefix="tapping BATTLE", detect_event="home_battle_detected",
                detect_msg="Home screen detected -> BATTLE", tier=screen.facts.get("tier"),
                min_delay=self._home_start_wait(now),
                execute_fn=lambda: _dispatch("home_battle"),
            )

        self.nav_state = "watching"
        return False
