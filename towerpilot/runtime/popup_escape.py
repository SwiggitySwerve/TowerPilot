"""Leave a known info popup a stray tap opened over the live battle (All Coins Bonuses, an Ultimate Weapon's info).

Nothing else owns the screen then: the routine that tapped has ended and the battle HUD is dimmed, so harvesting
waits and the run plays on unwatched. One menu tap closes the popup: a fresh ADB frame, the game in front, the popup
identified on that frame by screens.identify_battle_info_popup and its one allowlisted target validated, then a
second fresh frame (game still in front, HUD still dimmed, the popup's title unchanged) right before the tap, and a
16px inset. The post-condition is the battle HUD coming back; a popup still showing gets another bounded try, and
one still showing after the last try is reported once.

The same episode also returns from an Event / Guild / Daily Missions / Store screen a Side Menu routine opened from the
battle left open when it aborted (only while the routine engine's `left_overlay` says so): its header and bottom bar crops identified by
screens.identify_rail_overlay on the fresh frame, and only the "Tap To Return To Game" bar is tapped, never anything
else on that screen.

Separately, a screen nothing recognises (no known screen, no recognised popup or overlay, no owner) for about a
minute while harvesting is on is logged and notified once: harvesting holds there with no tap.
"""
from __future__ import annotations

from typing import NamedTuple

import numpy as np

from towerpilot import detectors, gates, ocr, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.routines.geometry import REF_OVERLAY_HEADER
from towerpilot.runtime.status import _OFF_BATTLE_SCREENS

_POPUP_SETTLE_SEC = 4.0  # let a closing overlay finish before reading the screen
_POPUP_CHECK_SEC = 5.0  # one full-frame OCR per this many seconds while the episode lasts
_POPUP_WATCH_SEC = 600.0  # an obscured spell longer than this is not a stray popup; stop reading
_POPUP_MAX_TAPS = 3
_POPUP_TITLE_MAX_DIFF = 12.0  # mean absolute grey-level change of the title box between the two frames
_MENU_TAP_INSET_PX = 16
_TAP_REACH_PX = TAP_JITTER_PX + TAP_DRIFT_PX  # the furthest a dispatched press lands from its point
_KNOWN_SCREENS = _OFF_BATTLE_SCREENS | {"game_stats"}  # screens nav recognises: not a popup over the battle
_UNIDENTIFIED_HOLD_SEC = 60.0  # an unrecognised screen this long with harvesting on is reported once


class _Found(NamedTuple):
    """What a recogniser identified on the fresh frame: re-checked on a second frame before the one tap."""

    name: str  # the tap reason's suffix and the log's `popup`
    title: str
    title_box: tuple[int, int, int, int]  # must read the same on the second frame
    target: screens.Target
    action: str  # what the log says the tap does


def _same_region(a: np.ndarray, b: np.ndarray, rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    ca, cb = a[y : y + h, x : x + w], b[y : y + h, x : x + w]
    if ca.size == 0 or ca.shape != cb.shape:
        return False
    return float(np.abs(ca.astype(np.int16) - cb.astype(np.int16)).mean()) <= _POPUP_TITLE_MAX_DIFF


_TILE_GRID = (8, 4)  # rows, cols: a dialog of about a tile's size moves that tile's mean well past the limit


def _same_tiles(a: np.ndarray, b: np.ndarray) -> bool:
    """Every tile of a rows x cols grid, and of the same grid shifted by half a tile, unchanged: a local change
    cannot hide in a whole-frame mean, nor by straddling the corner of four tiles."""
    rows, cols = _TILE_GRID
    h, w = a.shape[:2]
    th, tw = h // rows, w // cols
    for oy, ox in ((0, 0), (th // 2, tw // 2)):
        for y0 in range(oy, h - th + 1, th):
            for x0 in range(ox, w - tw + 1, tw):
                if not _same_region(a, b, (x0, y0, tw, th)):
                    return False
    return True


class PopupEscapeMixin:
    """Collector step that closes a known info popup or a left-open overlay over the battle; see the module docstring."""

    def _track_popup_watch(self, in_battle_hud: bool, now: float) -> None:
        """An obscured spell that starts right after the battle HUD was on screen may be a stray popup."""
        if in_battle_hud:
            if self._popup_watch_from is not None and self._popup_taps:
                self.log(
                    f"Stray popup over the battle closed ({self._popup_taps} tap(s)); battle HUD back",
                    event="info_popup_closed",
                    attempts=self._popup_taps,
                )
            self._popup_watch_from = None
            self._popup_taps = 0
            self._popup_notified = False
            self._popup_seen = False
            self._battle_menu.left_overlay = None  # whatever a routine left open is gone: the battle HUD is back
        elif self._popup_watch_from is None and self._popup_last_hud:
            self._popup_watch_from = now
            self._popup_next_check_at = now + _POPUP_SETTLE_SEC
        self._popup_last_hud = in_battle_hud

    def _tick_info_popup(self, frame: np.ndarray, now: float) -> bool:
        """Close a known info popup over the battle with one verified menu tap; True when it tapped."""
        _ = frame  # the decision is made on fresh ADB frames, never on the preview
        left = self._battle_menu.left_overlay
        if left is not None and self._popup_watch_from is None:
            # A battle routine just aborted over its overlay: the bounded episode starts from that handoff
            self._popup_watch_from, self._popup_taps, self._popup_notified, self._popup_seen = now, 0, False, False
            self._popup_next_check_at = now + _POPUP_SETTLE_SEC
        start = self._popup_watch_from
        if start is not None and self._nav.current_screen in _KNOWN_SCREENS:
            # The run ended or the game is on a menu: not a popup over the battle; the episode is over
            self._popup_watch_from, self._popup_taps, self._popup_notified, self._popup_seen = None, 0, False, False
            self._battle_menu.left_overlay = None
            return False
        if not self.running or start is None or now < self._popup_next_check_at:
            return False
        if now - start > _POPUP_WATCH_SEC:
            self._battle_menu.left_overlay = None  # the episode is over: no later screen inherits the routine's overlay
            return False
        self._popup_next_check_at = now + _POPUP_CHECK_SEC
        got = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event)
        if isinstance(got, gates.FrameRefusal):
            return False
        fresh = got.frame
        if detectors.side_menu_state(fresh) in ("closed", "open"):
            return False  # the HUD is back; the next tick ends the episode
        try:
            lines = ocr.read_lines([fresh], scale=1.0, timeout=8.0)[0]
        except ocr.ERRORS:
            return False
        popup = self._read_info_popup(fresh, lines)
        if popup is None and left is not None:
            # Only the very overlay a battle routine opened and aborted over
            found = self._read_battle_overlay(fresh, lines)
            popup = found if found is not None and found.name == f"overlay_{left}" else None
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
            # is the one acted on. A small offer or price button can hide inside a tile's mean, so the Store's frame is
            # read too, between its capture and the foreground check (the game is still in front after that OCR).
            store_read = None
            if popup.name == "overlay_store":
                store_read = lambda f: None if self._store_frame_clear(f, None) else "store frame not clear"  # noqa: E731
            final = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event, store_read)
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
            self.log(f"Stray '{title}' popup still over the battle after {self._popup_taps} taps", event="info_popup_stuck", popup=popup.name)
            self._notify(f"A '{title}' popup over the battle did not close after {self._popup_taps} taps; harvesting waits")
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
        self._popup_taps += 1  # every attempt counts, even one whose ADB send fails after it may have landed
        self.log(
            f"Stray '{title}' popup over the battle: tapping {popup.action} (try {self._popup_taps}/{_POPUP_MAX_TAPS})",
            event="info_popup_tap",
            popup=popup.name,
            title=title,
            attempt=self._popup_taps,
        )
        res = self._dispatch_menu_tap(pt, again.frame, reason=f"popup_escape:{popup.name}", input_display=again.input_display)
        return res is not None

    def _read_info_popup(self, fresh: np.ndarray, lines: list[tuple[int, int, str]]) -> _Found | None:
        """A known info popup with its validated empty-battlefield target, from the full-frame OCR lines."""
        popup = screens.identify_battle_info_popup(lines, fresh.shape)
        target = popup.targets.get("close")
        if target is None or not screens.validate_target(popup.name, target, fresh.shape):
            return None
        return _Found(popup.name, popup.facts["title"], popup.facts["title_box"], target, "empty battlefield")

    def _read_battle_overlay(self, fresh: np.ndarray, lines: list[tuple[int, int, str]] | None) -> _Found | None:
        """An Event / Guild / Daily Missions / Store screen with its validated return bar, from the header and bar crops.

        `lines` (the full-frame read, when there is one) must show no promo or offer dialog over the screen.
        """
        if lines is not None and screens.has_modal_offer_text([t for _y, _x, t in lines]):
            return None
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
        if name == "store" and lines is not None and not self._store_frame_clear(fresh, lines):
            return None  # first read; the re-read compares to this, and the dispatch frame is read again
        target = screens.Target("return", bar_rect, bar, ("battle",))
        if not screens.validate_target(name, target, fresh.shape):
            return None
        return _Found(f"overlay_{name}", header, hdr_rect, target, "the return bar")

    @staticmethod
    def _store_frame_clear(frame: np.ndarray, lines: list[tuple[int, int, str]] | None) -> bool:
        """The Store's prices sit near its return bar: no offer dialog on the frame and nothing but the bar's label
        across it (full-frame OCR, read here when `lines` is None)."""
        if lines is None:
            try:
                lines = ocr.read_lines([frame], scale=1.0, timeout=8.0)[0]
            except ocr.ERRORS:
                return False
        return not screens.has_modal_offer_text([t for _y, _x, t in lines]) and screens.return_bar_clear(lines, frame.shape)

    def _track_unidentified_screen(self, in_battle_hud: bool, now: float) -> None:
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
        self.log(
            f"Unrecognised screen for {held}s with harvesting on; holding with no tap",
            event="screen_unidentified_hold",
            seconds=held,
        )
        self._notify(f"Tower Pilot does not recognise the screen ({held}s); harvesting waits until it changes")
