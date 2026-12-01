"""Leave a known info popup a stray tap opened over the live battle (All Coins Bonuses, an Ultimate Weapon's info).

Nothing else owns the screen then: the routine that tapped has ended and the battle HUD is dimmed, so harvesting
waits and the run plays on unwatched. One menu tap closes the popup: a fresh ADB frame, the game in front, the popup
identified on that frame by screens.identify_battle_info_popup and its one allowlisted target validated, then a
second fresh frame (game still in front, HUD still dimmed, the popup's title unchanged) right before the tap, and a
16px inset. The post-condition is the battle HUD coming back; a popup still showing gets another bounded try, and
one still showing after the last try is reported once.
"""
from __future__ import annotations

import numpy as np

from towerpilot import detectors, gates, ocr, screens
from towerpilot.input import TAP_DRIFT_PX, TAP_JITTER_PX
from towerpilot.runtime.status import _OFF_BATTLE_SCREENS

_POPUP_SETTLE_SEC = 4.0  # let a closing overlay finish before reading the screen
_POPUP_CHECK_SEC = 5.0  # one full-frame OCR per this many seconds while the episode lasts
_POPUP_WATCH_SEC = 600.0  # an obscured spell longer than this is not a stray popup; stop reading
_POPUP_MAX_TAPS = 3
_POPUP_TITLE_MAX_DIFF = 12.0  # mean absolute grey-level change of the title box between the two frames
_MENU_TAP_INSET_PX = 16
_TAP_REACH_PX = TAP_JITTER_PX + TAP_DRIFT_PX  # the furthest a dispatched press lands from its point
_KNOWN_SCREENS = _OFF_BATTLE_SCREENS | {"game_stats"}  # screens nav recognises: not a popup over the battle


def _same_region(a: np.ndarray, b: np.ndarray, rect: tuple[int, int, int, int]) -> bool:
    x, y, w, h = rect
    ca, cb = a[y : y + h, x : x + w], b[y : y + h, x : x + w]
    if ca.size == 0 or ca.shape != cb.shape:
        return False
    return float(np.abs(ca.astype(np.int16) - cb.astype(np.int16)).mean()) <= _POPUP_TITLE_MAX_DIFF


class PopupEscapeMixin:
    """Collector step that closes a known info popup over the battle; see the module docstring."""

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
        elif self._popup_watch_from is None and self._popup_last_hud:
            self._popup_watch_from = now
            self._popup_next_check_at = now + _POPUP_SETTLE_SEC
        self._popup_last_hud = in_battle_hud

    def _tick_info_popup(self, frame: np.ndarray, now: float) -> bool:
        """Close a known info popup over the battle with one verified menu tap; True when it tapped."""
        _ = frame  # the decision is made on fresh ADB frames, never on the preview
        start = self._popup_watch_from
        if start is not None and self._nav.current_screen in _KNOWN_SCREENS:
            self._popup_watch_from = None  # the run ended or the game is on a menu: not a popup over the battle
            return False
        if not self.running or start is None or now < self._popup_next_check_at:
            return False
        if now - start > _POPUP_WATCH_SEC or self._popup_notified:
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
        popup = screens.identify_battle_info_popup(lines, fresh.shape)
        target = popup.targets.get("close")
        if target is None or not screens.validate_target(popup.name, target, fresh.shape):
            return False
        title = popup.facts["title"]
        # OCR takes seconds: everything it decided is re-verified on a second fresh frame, the one acted on
        again = gates.verified_frame(self._grab_verified_frame, self._check_foreground, self._stop_event)
        if isinstance(again, gates.FrameRefusal) or again.frame.shape != fresh.shape:
            return False
        if detectors.side_menu_state(again.frame) in ("closed", "open"):
            return False
        if not (_same_region(fresh, again.frame, popup.facts["title_box"]) and _same_region(fresh, again.frame, target.rect)):
            return False  # the popup or the battlefield spot changed since the read
        if self._popup_taps >= _POPUP_MAX_TAPS:
            self._popup_notified = True
            self.log(f"Stray '{title}' popup still over the battle after {self._popup_taps} taps", event="info_popup_stuck", popup=popup.name)
            self._notify(f"A '{title}' popup over the battle did not close after {self._popup_taps} taps; harvesting waits")
            return False
        pt = detectors.sample_interior_point(target.rect, inset_px=_MENU_TAP_INSET_PX, rng=self._rng)
        # Where the press can land (jitter plus drift), and a margin around it: a small change there barely moves
        # the whole spot's mean
        reach, r = _TAP_REACH_PX, _TAP_REACH_PX + 16
        footprint = (pt[0] - reach, pt[1] - reach, 2 * reach + 1, 2 * reach + 1)
        around_pt = (max(0, pt[0] - r), max(0, pt[1] - r), 2 * r + 1, 2 * r + 1)
        if not (_same_region(fresh, again.frame, footprint) and _same_region(fresh, again.frame, around_pt)):
            return False  # the patch the tap lands in changed since the read
        self._popup_taps += 1  # every attempt counts, even one whose ADB send fails after it may have landed
        self.log(
            f"Stray '{title}' popup over the battle: tapping empty battlefield (try {self._popup_taps}/{_POPUP_MAX_TAPS})",
            event="info_popup_tap",
            popup=popup.name,
            title=title,
            attempt=self._popup_taps,
        )
        res = self._dispatch_menu_tap(pt, again.frame, reason=f"popup_escape:{popup.name}", input_display=again.input_display)
        return res is not None
