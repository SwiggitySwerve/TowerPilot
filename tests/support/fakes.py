"""Shared offline fakes for new tests (synthetic frames only, never a real ADB socket).

Import with ``from tests.support.fakes import ...`` (same convention as ``from tests.test_nav import ...``).
"""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import cv2
import numpy as np

from app import create_app
from tests.test_nav import (
    _make_cards_screen,
    _make_game_stats_screen,
    _make_home_screen,
    _make_modules_screen,
)
from towerpilot import adb, detectors, screens
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG, deep_merge, save_config
from towerpilot.input import TapRefused

_SHAPE = (2560, 1080, 3)


def blank_frame() -> np.ndarray:
    """All-black frame: battle HUD not visible."""
    return np.zeros(_SHAPE, dtype=np.uint8)


def battle_frame() -> np.ndarray:
    """Frame with the side-menu toggle drawn, so detectors.menu_toggle_visible is true."""
    frame = blank_frame()
    x, y, w, h = detectors.REF_SIDE_MENU_TOGGLE
    cv2.rectangle(frame, (x + 2, y + 2), (x + w - 3, y + h - 3), (250, 250, 250), 2)
    for by in (22, 43, 64):
        cv2.rectangle(frame, (x + 20, y + by), (x + w - 20, y + by + 7), (250, 250, 250), -1)
    return frame


class FakeFrames:
    """FrameSource stand-in: serves one frame (swap with set_frame) and counts ADB grabs."""

    def __init__(self, frame: np.ndarray | None = None, *, backend: str = "adb") -> None:
        self.active_backend = backend
        self.last_error = None
        self.input_display = None
        self.adb_grabs = 0
        self.set_frame(frame if frame is not None else blank_frame())

    def set_frame(self, frame: np.ndarray) -> None:
        self.frame = frame
        self.last_frame = frame
        self.last_frame_size = (frame.shape[1], frame.shape[0])

    def latest_or_grab(self, max_age_sec: float = 1.2):
        return self.frame.copy(), self.active_backend

    def grab_adb(self):
        self.adb_grabs += 1
        return self.frame.copy()

    def read_frame(self, *, prefer_preview: bool = True):
        return self.frame.copy(), self.active_backend

    def close(self) -> None:
        pass


class SpyTapper:
    """Records every tap call; on_tap(rec) can drive simulated screen transitions."""

    def __init__(self, on_tap=None) -> None:
        self.calls: list[dict[str, Any]] = []
        self._on_tap = on_tap

    def tap(self, serial, x, y, *, cfg, input_display=None, reason="", frame_size=None, stop_event=None):
        rec = {"serial": serial, "x": int(x), "y": int(y), "reason": reason, "input_display": input_display}
        self.calls.append(rec)
        if self._on_tap is not None:
            self._on_tap(rec)
        return rec


def lose_tap_reply(routine: Any, reason: str, *, sent: bool = True) -> list[str]:
    """The routine's first tap for exactly `reason` fails past its gate, as the collector's dispatcher raises it: with
    `sent` the tap reached the game and only its ADB reply was lost (TapRefused, sent; AdbCommandUnconfirmed), without
    it the command was never written and the game sees nothing. Returns the reasons that failed, for assertions."""
    real, failed = routine._tap, []

    def tap(pt, frame, **kw):
        if failed or kw.get("reason") != reason:
            return real(pt, frame, **kw)
        failed.append(reason)
        if sent:
            real(pt, frame, **kw)
            raise TapRefused("ADB tap failed: reply timed out", sent=True)
        raise TapRefused("ADB tap failed: adb server down", sent=False)

    routine._tap = tap
    return failed


def record_adb_taps(monkeypatch) -> list[str]:
    """Patch adb.shell / adb.visible_windows so no socket opens; returns the shell commands sent."""
    sent: list[str] = []
    monkeypatch.setattr(adb, "shell", lambda serial, cmd, **kw: sent.append(cmd) or b"")
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    return sent


def _cfg(cfg_overrides: dict[str, Any] | None) -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    return deep_merge(cfg, cfg_overrides) if cfg_overrides else cfg


def make_collector(
    cfg_overrides: dict[str, Any] | None = None, frame: np.ndarray | None = None
) -> tuple[GemCollector, FakeFrames]:
    """Collector over FakeFrames. Patch adb first (see record_adb_taps) in any test that steps it."""
    frames = FakeFrames(frame if frame is not None else battle_frame())
    return GemCollector(frames, _cfg(cfg_overrides), max_taps_per_sec=100.0), frames


def make_app(tmp_path: Path, frame_source: Any = None, cfg_overrides: dict[str, Any] | None = None):
    """Flask app over tmp_path/config.yaml; config overrides are saved there before the app loads."""
    config_path = tmp_path / "config.yaml"
    if cfg_overrides:
        save_config(_cfg(cfg_overrides), config_path)
    return create_app(config_path=config_path, frame_source=frame_source or FakeFrames(battle_frame()))


def tick_now(collector: GemCollector) -> None:
    collector.flow_cooldown_until = 0.0
    collector.flow_last_scan = 0.0
    collector.step_once()


def fake_identify(monkeypatch, sim: dict[str, Any]) -> None:
    """Patch screens.identify to render sim['screen'] (game_stats/home/cards/modules; anything else is battle).

    sim keys: screen, and optionally tier, cards_preset, modules_preset.
    """

    def identify(_frame: np.ndarray) -> screens.Screen:
        cur = sim["screen"]
        tier = sim.get("tier", 9)
        if cur == "game_stats":
            return _make_game_stats_screen(tier=tier)
        if cur == "home":
            return _make_home_screen(tier=tier)
        if cur == "cards":
            return _make_cards_screen(active_preset=sim.get("cards_preset", "Preset 1"))
        if cur == "modules":
            return _make_modules_screen(active_preset=sim.get("modules_preset", "Preset 1"))
        return screens.Screen("battle", {"menu_state": "closed"}, {})

    monkeypatch.setattr(screens, "identify", identify)


# Event CLAIM button, measured on the live h1_event capture (1080x2560; label "CLAIM 20 A" OCR top-left (395,1944)):
# dark fill (19,6,6) with dark-magenta stripe rows (~(35,7,25)) spanning (166,1955,728,42), i.e. 11px below the label
# top; a magenta glow border (~(169,39,113)) with a white core ~22px outside the fill; mission card behind (83,32,33).
_CARD_BGR = (83, 32, 33)


def _draw_event_claim_button(frame: np.ndarray, label_y: int, k: float = 1.0) -> None:
    s = lambda v: int(round(v * k))  # noqa: E731
    x0, x1 = s(166), s(166 + 728)
    y0 = label_y + s(11)
    y1 = y0 + s(42)
    frame[y0 - s(22) : y1 + s(22), x0 - s(22) : x1 + s(22)] = (255, 255, 255)  # white core
    frame[y0 - s(18) : y1 + s(18), x0 - s(18) : x1 + s(18)] = (169, 39, 113)  # magenta glow
    frame[y0:y1, x0:x1] = (19, 6, 6)
    for yy in range(y0 + 3, y1, 8):
        frame[yy : min(yy + 4, y1), x0:x1] = (35, 7, 25)
    for gx in range(s(400), s(650), s(28)):  # label glyphs cut the fill into pieces
        frame[label_y : label_y + s(36), gx : gx + s(20)] = (255, 255, 255)


# --- the battle Side Menu's icons, drawn without game art ---------------------------------------------------------

NORMAL_MENU = {"daily_quests": (864, 124), "cards": (864, 229), "modules": (969, 334), "event_missions": (864, 439),
               "history": (864, 544), "guild_rewards": (969, 544)}
TOURNAMENT_MENU = {**NORMAL_MENU, "guild_rewards": (864, 544), "history": (969, 649)}  # Trophy beside Guild
HEAT_MENU = {**NORMAL_MENU, "history": (864, 649), "guild_rewards": (969, 649)}  # Heat and Trophy above them


def draw_framed_icon(frame: np.ndarray, x: int, y: int, bars: int = 3, hands: bool = True) -> None:
    """A white-framed side menu icon drawn like History's: a clock arc open at its lower right, hands up and left from
    its centre, and `bars` bars in its lower right (History has three)."""
    white = (255, 255, 255)
    cv2.rectangle(frame, (x + 2, y + 2), (x + 89, y + 89), white, 4)
    cx, cy = x + 48, y + 44
    cv2.ellipse(frame, (cx, cy), (33, 33), 0, 100, 360, white, 5)
    if hands:
        cv2.line(frame, (cx, cy - 20), (cx, cy), white, 5)
        cv2.line(frame, (cx - 16, cy), (cx, cy), white, 5)
    for i in range(bars):
        frame[y + 58 + 10 * i : y + 64 + 10 * i, x + 52 : x + 84] = 255


def draw_menu_icon(frame: np.ndarray, task: str, x: int, y: int, *, badge: bool = False) -> None:
    """A routine's icon at reference position (x, y): History's clock, or a frame around its shape's grid of cells."""
    from towerpilot.routines import geometry

    frame[y : y + 92, x : x + 92] = (45, 20, 25)
    if task == "history":
        draw_framed_icon(frame, x, y)
    else:
        cv2.rectangle(frame, (x + 2, y + 2), (x + 89, y + 89), (255, 255, 255), 4)
        edges = np.linspace(14, 78, 11).round().astype(int)
        for r, row in enumerate(geometry._ICON_SHAPES[task]):
            for c, white in enumerate(row):
                y0, y1, x0, x1 = edges[r], edges[r + 1], edges[c], edges[c + 1]
                frame[y + y0 : y + y0 + round((y1 - y0) * int(white) / 9), x + x0 : x + x1] = 255
    if badge:
        cv2.circle(frame, (x + 9, y + 14), 17, (0, 0, 220), -1)


def draw_menu(frame: np.ndarray, places: dict[str, tuple[int, int]] = NORMAL_MENU) -> np.ndarray:
    for task, (x, y) in places.items():
        draw_menu_icon(frame, task, x, y)
    return frame
