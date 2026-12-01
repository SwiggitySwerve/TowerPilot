"""Leave a known info popup a stray tap opened over the live battle (All Coins Bonuses, an Ultimate Weapon's info).

Nothing else owns the screen then: the routine that tapped has ended and the battle HUD is dimmed, so harvesting
waits and the run plays on unwatched. One menu tap closes the popup: a fresh ADB frame, the game in front, the popup
identified on that frame by screens.identify_battle_info_popup, its one allowlisted target validated, a 16px inset.
The post-condition is the battle HUD coming back; a popup still showing gets another bounded try.
"""
from __future__ import annotations

import numpy as np

from towerpilot import detectors, gates, ocr, screens
from towerpilot.runtime.status import _OFF_BATTLE_SCREENS

_POPUP_SETTLE_SEC = 4.0  # let a closing overlay finish before reading the screen
_POPUP_CHECK_SEC = 5.0  # one full-frame OCR per this many seconds while the episode lasts
_POPUP_WATCH_SEC = 600.0  # an obscured spell longer than this is not a stray popup; stop reading
_POPUP_MAX_TAPS = 3
_MENU_TAP_INSET_PX = 16
_KNOWN_SCREENS = _OFF_BATTLE_SCREENS | {"game_stats"}  # screens nav recognises: not a popup over the battle


class PopupEscapeMixin:
    """Collector step that closes a known info popup over the battle; see the module docstring."""

    def _track_popup_watch(self, in_battle_hud: bool, now: float) -> None:
        """An obscured spell that starts right after the battle HUD was on screen may be a stray popup."""
        if in_battle_hud:
            self._popup_watch_from = None
            self._popup_taps = 0
        elif self._popup_watch_from is None and self._popup_last_hud:
            self._popup_watch_from = now
            self._popup_next_check_at = now + _POPUP_SETTLE_SEC
        self._popup_last_hud = in_battle_hud

    def _tick_info_popup(self, frame: np.ndarray, now: float) -> bool:
        """Close a known info popup over the battle with one verified menu tap; True when it tapped."""
        _ = frame  # the decision is made on a fresh ADB frame, never on the preview
        start = self._popup_watch_from
        if start is not None and self._nav.current_screen in _KNOWN_SCREENS:
            self._popup_watch_from = None  # the run ended or the game is on a menu: not a popup over the battle
            return False
        if not self.running or start is None or now < self._popup_next_check_at:
            return False
        if now - start > _POPUP_WATCH_SEC or self._popup_taps >= _POPUP_MAX_TAPS:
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
        pt = detectors.sample_interior_point(target.rect, inset_px=_MENU_TAP_INSET_PX, rng=self._rng)
        res = self._dispatch_menu_tap(pt, fresh, reason=f"popup_escape:{popup.name}", input_display=got.input_display)
        if res is None:
            return False
        self._popup_taps += 1
        title = popup.facts.get("title", popup.name)
        self.log(
            f"Closed a stray '{title}' popup over the battle (tap {self._popup_taps}/{_POPUP_MAX_TAPS})",
            event="info_popup_closed",
            popup=popup.name,
            title=title,
            attempt=self._popup_taps,
            x=res["x"],
            y=res["y"],
        )
        if self._popup_taps >= _POPUP_MAX_TAPS:
            self._notify(f"A '{title}' popup over the battle did not close after {_POPUP_MAX_TAPS} taps; harvesting waits")
        return True
