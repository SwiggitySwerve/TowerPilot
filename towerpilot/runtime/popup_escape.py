"""Leave a known info popup a stray tap opened over the live battle (All Coins Bonuses, an Ultimate Weapon's info, the
TOURNAMENT HEAT box, which its X closes).

Nothing else owns the screen then: the routine that tapped has ended and the battle HUD is dimmed, so harvesting
waits and the run plays on unwatched. One menu tap closes the popup: a fresh ADB frame, the game in front, the popup
identified on that frame by screens.identify_battle_info_popup and its one allowlisted target validated, then a
second fresh frame (game still in front, HUD still dimmed, the popup's title unchanged) right before the tap, and a
16px inset. The post-condition is the battle HUD coming back; a popup still showing gets another bounded try, and
one still showing after the last try is reported once.

The same episode also returns from an Event / Guild / Daily Missions / Battle History / Store / Cards / Modules screen a Side Menu routine opened from the
battle left open when it aborted (only while the routine engine's `left_overlay` says so): its header and bottom bar crops identified by
screens.identify_rail_overlay on the fresh frame, and only the "Tap To Return To Game" bar is tapped, never anything
else on that screen. An Event / Guild / Daily Missions / Battle History screen a routine opened from Home gets the same episode; its
post-condition is Home identified on a fresh frame (nav's last read predates the overlay), not the battle HUD.

The first ten minutes get a look every few seconds, and the same screen after that one a minute, with the same checks
and what is left of the same tap budget, until the battle HUD or a known screen is back or harvesting stops.

Which screens exist, their ways out and who may use them are listed in towerpilot/known_screens.py; `_READERS` below
finds them on a frame.

Separately, a screen nav cannot name (no known screen, no recognised popup or overlay, no owner) for about a minute
while harvesting is on is logged and notified once. When it is one Unstick closes, the notice names it and says so.
Otherwise the frame is saved under logs/captures/unidentified/
so an escape for it can be written from the real screen: harvesting holds there with no tap.
"""
from __future__ import annotations

from typing import NamedTuple

import numpy as np

from towerpilot import detectors, frame_compare, gates, ocr, screens
from towerpilot.enums import RoutineEntry
from towerpilot.known_screens import KNOWN_SCREENS, NAV_SCREENS, may_escape
from towerpilot.reference_frames import save_reference_frame
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines.event import EventCursor, relic_dialog
from towerpilot.routines.geometry import REF_OVERLAY_HEADER, reveal_dismiss
from towerpilot.routines.overlay_prompt import PROMPT_OVERLAYS, prompt_over

_POPUP_SETTLE_SEC = 4.0  # let a closing overlay finish before reading the screen
_POPUP_CHECK_SEC = 5.0  # one full-frame OCR per this many seconds while the episode lasts
_POPUP_WATCH_SEC = 600.0  # an obscured spell longer than this gets the slow check below instead
_POPUP_SLOW_CHECK_SEC = 60.0  # a screen misread until then can still turn readable, and holds harvesting meanwhile
_POPUP_MAX_TAPS = 3
_MENU_TAP_INSET_PX = 16
_TAP_REACH_PX = TAP_JITTER_PX + TAP_DRIFT_PX  # the furthest a dispatched press lands from its point
_UNIDENTIFIED_HOLD_SEC = 60.0  # an unrecognised screen this long with harvesting on is reported once


class _Found(NamedTuple):
    """What a recogniser identified on the fresh frame: re-checked on a second frame before the one tap."""

    name: str  # the tap reason's suffix and the log's `popup`
    title: str
    title_box: tuple[int, int, int, int]  # must read the same on the second frame
    target: screens.Target
    action: str  # what the log says the tap does

    @property
    def screen(self) -> str:
        """Its name in known_screens."""
        return self.name.removeprefix("overlay_")


# The escape's recognisers in reading order, each with the known screens it can name
_READERS: tuple[tuple[tuple[str, ...], str], ...] = (
    (screens.BATTLE_INFO_POPUPS, "_read_info_popup"),
    (("tournament_heat_info",), "_read_heat_box"),
    (("relic_box",), "_read_relic_box"),  # before the overlay: OCR can read the Event header through the box's dim
    (("reveal",), "_read_reveal"),
    ((*screens.RAIL_OVERLAY_HEADERS, *screens.BATTLE_OVERLAY_HEADERS), "_read_battle_overlay"),
)

_same_region = frame_compare.same_region
_same_tiles = frame_compare.same_tiles


class PopupEscapeMixin:
    """Collector step that closes a known info popup or a left-open overlay over the battle or Home; see the module
    docstring."""

    def _reset_popup_episode(self, *, watch_from: float | None = None, clear_overlay: bool = False) -> None:
        self._popup_watch_from = watch_from
        self._popup_taps = 0
        self._popup_notified = False
        self._popup_seen = False
        if watch_from is not None:
            self._popup_next_check_at = watch_from + _POPUP_SETTLE_SEC
            self._popup_verify_only = False
        if watch_from is None or clear_overlay:
            self._unstick_escape = False  # an episode ended (start, a routine, the HUD back, a stop): Unstick's too
        if clear_overlay:
            self._battle_menu.left_overlay = None

    def arm_unstick_escape(self, now: float) -> bool:
        """The person's Unstick: start the bounded episode for whichever Event / Guild / Daily Missions / Battle
        History / Store screen, or relic info box over the Event screen, is over the game, as if a routine had left it.
        The episode's own checks and budget hold; nothing is tapped here. Not while harvesting is off; over the battle
        HUD the next tick ends it untapped (`_popup_last_hud` is not read: owner and user-hold ticks leave it stale).
        True when armed."""
        if not self.running:
            return False
        self._reset_popup_episode(watch_from=now)
        self._unstick_escape = True
        # Nav's last read may predate the screen now up (a Home read before the person or a routine opened it):
        # only a read after this may end the episode
        self._nav.current_screen = "unknown"
        return True

    def _left_from_home(self) -> bool:
        """A routine opened the overlay it left open from Home: the way back ends on Home, not the battle HUD."""
        return self._battle_menu.left_overlay is not None and self._battle_menu.entry == RoutineEntry.HOME

    def _track_popup_watch(self, in_battle_hud: bool, now: float) -> None:
        """An obscured spell that starts right after the battle HUD was on screen may be a stray popup."""
        if in_battle_hud:
            if self._popup_watch_from is not None and self._popup_taps and not self._left_from_home():
                self.log(
                    f"Stray popup over the battle closed ({self._popup_taps} tap(s)); battle HUD back",
                    event="info_popup_closed",
                    attempts=self._popup_taps,
                )
            self._reset_popup_episode(clear_overlay=True)  # whatever a routine left open is gone: the battle HUD is back
        elif self._popup_watch_from is None and self._popup_last_hud:
            self._popup_watch_from = now
            self._popup_next_check_at = now + _POPUP_SETTLE_SEC
        self._popup_last_hud = in_battle_hud

    def _tick_info_popup(self, frame: np.ndarray, now: float) -> bool:
        """Close a known info popup over the battle with one verified menu tap; True when it tapped."""
        _ = frame  # the decision is made on fresh ADB frames, never on the preview
        left = self._battle_menu.left_overlay
        any_overlay = self._unstick_escape  # Unstick: whichever overlay is up, even if a routine recorded another
        from_home = self._left_from_home()
        where = "Home" if from_home else "the battle"
        if left is not None and self._popup_watch_from is None:
            # A routine just aborted over its overlay: the bounded episode starts from that handoff
            self._reset_popup_episode(watch_from=now)
            if from_home:
                # Nav's last read (Home, before the routine took the screen) predates the overlay: only a read after
                # this handoff may end the episode
                self._nav.current_screen = "unknown"
        # After an Unstick tap the overlay may have been opened from Home: Home identified is a post-condition too
        home_side = from_home or (any_overlay and self._popup_taps > 0)
        start = self._popup_watch_from
        if start is not None and self._nav.current_screen in NAV_SCREENS:
            if home_side and self._popup_taps:
                # After a tap over Home, nav's read (of the preview) ends the tapping for good, whatever nav reads
                # next; the post-condition is still read on a fresh ADB frame below, at once and then retried
                if not self._popup_verify_only:
                    self._popup_verify_only, self._popup_next_check_at = True, now
            else:
                # The run ended or the game is on a menu: not a popup over the battle; the episode is over
                self._reset_popup_episode(clear_overlay=True)
                return False
        verify_only = home_side and self._popup_verify_only
        if not self.running or start is None or now < self._popup_next_check_at:
            return False
        slow = now - start > _POPUP_WATCH_SEC
        self._popup_next_check_at = now + (_POPUP_SLOW_CHECK_SEC if slow else _POPUP_CHECK_SEC)
        if slow and self._unstick_escape:
            # Unstick's leave to close whichever screen is up ends here; a routine's own overlay keeps its slow check,
            # unless that leave already led to a known screen (then nothing in this episode may tap again)
            if left is None or self._popup_verify_only:
                self._reset_popup_episode(clear_overlay=True)
                return False
            self._unstick_escape = any_overlay = False
            home_side = from_home
        got = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event)
        if isinstance(got, gates.FrameRefusal):
            return False
        fresh = got.frame
        if detectors.side_menu_state(fresh) in ("closed", "open"):
            return False  # the HUD is back; the next tick ends the episode
        if detectors.game_stats_layout(fresh) is not None:
            # The run ended over the overlay: GAME STATS is nav's (HOME), never a return-bar tap under it
            self._reset_popup_episode(clear_overlay=True)
            return False
        if home_side:
            try:
                seen = screens.identify(fresh).name
            except ocr.ERRORS:
                return False
            if seen in NAV_SCREENS or verify_only:
                # Home identified is the post-condition; any other known screen, here or nav's, ends the episode too
                if seen == "home" and self._popup_taps:
                    self.log(
                        f"Overlay left over Home closed ({self._popup_taps} tap(s)); Home back",
                        event="info_popup_closed",
                        attempts=self._popup_taps,
                        where="home",
                    )
                self._reset_popup_episode(clear_overlay=True)
                return False
        try:
            lines = ocr.read_lines([fresh], scale=1.0, timeout=8.0)[0]
        except ocr.ERRORS:
            return False
        popup = self._read_way_out(fresh, lines, left=left, unstick=any_overlay, from_home=from_home)
        self._popup_seen = popup is not None
        if popup is None or self._popup_notified:
            return False  # nothing known, or already reported stuck: keep only the read-only recognition going
        title, target = popup.title, popup.target
        # OCR takes seconds: everything it decided is re-verified on a second fresh frame, the one acted on
        again = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event)
        if isinstance(again, gates.FrameRefusal) or again.frame.shape != fresh.shape:
            return False
        if detectors.side_menu_state(again.frame) in ("closed", "open"):
            return False
        if not (_same_region(fresh, again.frame, popup.title_box) and _same_region(fresh, again.frame, target.rect)):
            return False  # the popup or the battlefield spot changed since the read
        if popup.name.startswith("overlay_"):
            # The bar is the tap target itself: its words, not just its pixels, must still read the same
            reread = self._read_battle_overlay(again.frame, None)
            if reread is None or (reread.name, reread.target.label) != (popup.name, target.label):
                return False
            # That OCR took time too: one more verified frame (game still in front, no battle HUD), unchanged since
            # the first read tile by tile (no dialog opened anywhere since the offer check) and at the header and bar,
            # is the one acted on. Small labels can hide inside a tile's mean. Read Store prices and
            # dialog text again before the foreground check on the dispatch frame.
            def final_read(frame: np.ndarray) -> str | None:
                if popup.name.removeprefix("overlay_") in PROMPT_OVERLAYS | {"store"}:
                    if not self._overlay_frame_clear(popup.name.removeprefix("overlay_"), frame, None):
                        return "overlay frame not clear"
                return None

            final = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event, final_read)
            if isinstance(final, gates.FrameRefusal) or final.frame.shape != fresh.shape:
                return False
            if detectors.side_menu_state(final.frame) in ("closed", "open"):
                return False
            if not (_same_tiles(fresh, final.frame) and _same_region(fresh, final.frame, popup.title_box)):
                return False
            if not _same_region(fresh, final.frame, target.rect):
                return False
            again = final
        if self._popup_taps >= _POPUP_MAX_TAPS:
            self._popup_notified = True
            self.log(f"Stray '{title}' popup still over {where} after {self._popup_taps} taps", event="info_popup_stuck", popup=popup.name)
            self._notify(f"A '{title}' popup over {where} did not close after {self._popup_taps} taps; harvesting waits")
            return False
        # The 16px inset holds wherever the press lands: the margin covers jitter and drift; too small a target: no tap
        pt = detectors.sample_strict_interior_point(target.rect, margin_px=_MENU_TAP_INSET_PX + _TAP_REACH_PX, rng=self._rng)
        if pt is None:
            return False
        # Where the press can land (jitter plus drift), and a margin around it: a small change there barely moves
        # the whole spot's mean
        reach, r = _TAP_REACH_PX, _TAP_REACH_PX + 16
        footprint = (pt[0] - reach, pt[1] - reach, 2 * reach + 1, 2 * reach + 1)
        around_pt = (max(0, pt[0] - r), max(0, pt[1] - r), 2 * r + 1, 2 * r + 1)
        if not (_same_region(fresh, again.frame, footprint) and _same_region(fresh, again.frame, around_pt)):
            return False  # the patch the tap lands in changed since the read
        if popup.name == "relic_box" and left == "event" and not self._unstick_escape:
            # A failed capture can hand off the same dialog after the routine already tried its OK.
            cursor = self._battle_menu.cursor
            if isinstance(cursor, EventCursor) and not cursor.reserve_relic_ok():
                self._popup_notified = True
                self.log(f"Relic box still open after {cursor.relic_ok_taps} OK taps", event="info_popup_stuck", popup=popup.name)
                self._notify(f"The '{title}' relic box did not close after {cursor.relic_ok_taps} OK taps")
                return False
        self._popup_taps += 1  # every attempt counts, even one whose ADB send fails after it may have landed
        self.log(
            f"Stray '{title}' popup over {where}: tapping {popup.action} (try {self._popup_taps}/{_POPUP_MAX_TAPS})",
            event="info_popup_tap",
            popup=popup.name,
            title=title,
            attempt=self._popup_taps,
        )
        res = self._dispatch_menu_tap(pt, again.frame, reason=f"popup_escape:{popup.name}", input_display=again.input_display)
        return res is not None

    def _read_way_out(
        self, fresh: np.ndarray, lines: list[tuple[int, int, str]], *, left: str | None, unstick: bool, from_home: bool
    ) -> _Found | None:
        """The first known screen on the frame that this episode may leave (known_screens.may_escape), with its way out."""
        def allowed(name: str) -> bool:
            return may_escape(name, left=left, unstick=unstick, from_home=from_home)

        for names, reader in _READERS:
            if not any(allowed(name) for name in names):
                continue
            found = getattr(self, reader)(fresh, lines)
            if found is not None and allowed(found.screen):
                return found
        return None

    def _read_info_popup(self, fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> _Found | None:
        """A known info popup with its validated empty-battlefield target, from the full-frame OCR lines."""
        popup = screens.identify_battle_info_popup(lines, fresh.shape)
        target = popup.targets.get("close")
        if target is None or not screens.validate_target(popup.name, target, fresh.shape):
            return None
        return _Found(popup.name, popup.facts["title"], popup.facts["title_box"], target, "empty battlefield")

    @staticmethod
    def _read_heat_box(fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> _Found | None:
        """The TOURNAMENT HEAT box over a tournament battle (screens.identify_battle_heat_box), with its validated X."""
        try:
            box = screens.identify_battle_heat_box(fresh, lines, lambda crops: ocr.read_texts(crops, scale=1.5, timeout=8.0))
        except ocr.ERRORS:
            return None
        if box is None or not screens.validate_target(box.name, box.targets["close"], fresh.shape):
            return None
        return _Found(box.name, box.facts["title"], box.facts["title_box"], box.targets["close"], "its X")

    def _read_relic_box(self, fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> _Found | None:
        """An Event relic's info box (routines/event.relic_dialog) over the Event screen, its return bar read under it,
        with its one validated OK."""
        found = relic_dialog(lines, fresh.shape)  # the return bar too, read in these same lines
        if found is None:
            return None
        target = screens.Target("relic_ok", found.ok_rect, found.ok_label, ("event",))
        if not screens.validate_target("event", target, fresh.shape):
            return None
        return _Found("relic_box", found.title, found.title_box, target, "its OK")

    @staticmethod
    def _read_reveal(fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> _Found | None:
        """A sparse full-screen reveal (routines/geometry.reveal_dismiss) with its own OK or SKIP."""
        found = reveal_dismiss(lines, fresh.shape)
        if found is None:
            return None
        target = screens.Target("reveal_dismiss", found.rect, found.label, ("reveal",))
        return _Found("reveal", found.title, found.title_box, target, f"its {found.label.upper().replace('0', 'O')}")

    def _read_battle_overlay(self, fresh: np.ndarray, lines: list[tuple[int, int, str]] | None) -> _Found | None:
        """An Event / Guild / Daily Missions / Battle History / Store / Cards / Modules screen with its validated return bar, from the header and bar crops.

        `lines` (the full-frame read, when there is one) must show no promo or offer dialog over the screen.
        """
        hdr_rect = detectors.scale_rect(REF_OVERLAY_HEADER, fresh.shape)
        bar_rect = detectors.scale_rect(screens.REF_BATTLE_RETURN_BAR, fresh.shape)
        crops = [fresh[y : y + h, x : x + w] for x, y, w, h in (hdr_rect, bar_rect)]
        try:
            texts = ocr.read_texts(crops, scale=1.5, timeout=8.0)
        except ocr.ERRORS:
            return None
        if len(texts) != 2:
            return None
        header, bar = texts
        name = screens.identify_rail_overlay(header, bar)
        if name is None:
            return None
        if (lines is not None or name == "event") and not self._overlay_frame_clear(name, fresh, lines):
            return None
        target = screens.Target("return", bar_rect, bar, ("battle",))
        if not screens.validate_target(name, target, fresh.shape):
            return None
        return _Found(f"overlay_{name}", header, hdr_rect, target, "the return bar")

    @staticmethod
    def _overlay_frame_clear(name: str, frame: np.ndarray, lines: list[tuple[int, int, str]] | None) -> bool:
        """A readable bar behind a dialog does not authorize Return. A relic's OK may be visible even
        when the full dialog fails verification, in which case neither control is safe."""
        if lines is None:
            try:
                lines = ocr.read_lines([frame], scale=1.0, timeout=8.0)[0]
            except ocr.ERRORS:
                return False
        texts = [t for _y, _x, t in lines]
        if screens.has_modal_offer_text(texts):
            return False
        if name in PROMPT_OVERLAYS:
            return prompt_over(name, lines, frame.shape) is None  # the routines' own check; a relic's OK is one too
        return name != "store" or screens.return_bar_clear(lines, frame.shape)

    def _track_unidentified_screen(self, in_battle_hud: bool, now: float, frame: np.ndarray | None = None) -> None:
        """Report once a screen nothing recognises that holds harvesting for _UNIDENTIFIED_HOLD_SEC; never taps.

        Reads only what the tick already has: nav's last identification (nav reads the screen only while a run
        flow option is on), the popup escape's recognition, and the owners. An identified screen or the battle HUD
        ends the spell and re-allows the notice; an owner, a recognised popup or the game out of front pauses it.
        """
        if in_battle_hud or self._nav.current_screen != "unknown":
            self._unidentified_since = None
            self._unidentified_notified = False
            return
        watching = self._popup_watch_from is not None and now - self._popup_watch_from <= _POPUP_WATCH_SEC
        accounted = (
            (self._popup_seen and watching)
            or self.foreground_blocker is not None
            or not self._flow_any_enabled(self._cfg.get("run_flow", {}))
            or self._nav.owns_screen()
            or self._scanner.running
            or self._scanner.queued
            or self._claim_queue  # it gives up by itself, and the Routines panel's Unstick waits for it
            or self._setup_tester.active
            or self._battle_menu.active
        )
        if accounted:
            self._unidentified_since = None
            return
        if self._unidentified_since is None:
            self._unidentified_since = now
            return
        if self._unidentified_notified or now - self._unidentified_since < _UNIDENTIFIED_HOLD_SEC:
            return
        self._unidentified_notified = True
        held = int(now - self._unidentified_since)
        known = self._name_open_screen(frame) if frame is not None else None
        if known is not None:
            screen = KNOWN_SCREENS[known]
            text = f"{screen.label[0].upper()}{screen.label[1:]} is open and harvesting waits"
            self.log(text, event="screen_unidentified_hold", seconds=held, screen=known)
            tried = self._popup_notified  # its way out was tapped to the limit already, and that was reported
            self._notify(f"{text}. " + ("Close it yourself." if tried else "Press Unstick to close it, or close it yourself."))
            return
        saved = save_reference_frame(frame, "unidentified") if frame is not None else None
        self.log(
            f"Unrecognised screen for {held}s with harvesting on; holding with no tap"
            + (f" (frame {saved.name})" if saved is not None else ""),
            event="screen_unidentified_hold",
            seconds=held,
            frame=str(saved) if saved is not None else None,
        )
        self._notify(f"Tower Pilot does not recognise the screen ({held}s); harvesting waits until it changes")

    def _name_open_screen(self, frame: np.ndarray) -> str | None:
        """The known screen Unstick would close here, read once for the notice; never a tap."""
        try:
            lines = ocr.read_lines([frame], scale=1.0, timeout=8.0)[0]
        except ocr.ERRORS:
            return None
        found = self._read_way_out(frame, lines, left=None, unstick=True, from_home=False)
        return found.screen if found is not None else None
