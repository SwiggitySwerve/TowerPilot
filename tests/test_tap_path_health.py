"""A verified tap path that keeps failing (ADB capture, the window list, the game out of front) is reported once,
however healthy the MuMu preview looks, and its recovery is logged."""
from __future__ import annotations

import copy

import numpy as np
import pytest

from towerpilot import adb
from towerpilot.capture import CaptureError
from towerpilot.collector import GemCollector
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.runtime import tap_gates
from tests.support.fakes import FakeFrames, battle_frame, blank_frame


class Frames(FakeFrames):
    """The shared fake, with an ADB grab that can fail or show a frame other than the preview."""

    def __init__(self) -> None:
        super().__init__(backend="mumu")
        self.fail: Exception | None = None
        self.adb_frame: np.ndarray | None = None

    def grab_adb(self):
        if self.fail is not None:
            raise self.fail
        return (self.adb_frame if self.adb_frame is not None else self.frame).copy()


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(tap_gates.time, "monotonic", lambda: now["t"])
    return now


@pytest.fixture
def col(tmp_path):
    c = GemCollector(Frames(), copy.deepcopy(DEFAULT_CONFIG), event_log_path=tmp_path / "events.jsonl")
    c.events, c.notices = [], []
    c.log = lambda msg, *, event="info", **data: c.events.append((event, data))
    c.set_notifier(lambda msg, title="": c.notices.append(msg))
    return c


def _events(c, name):
    return [d for e, d in c.events if e == name]


def _grab(c) -> None:
    try:
        c._grab_verified_frame()
    except Exception:
        pass


def test_a_capture_that_keeps_failing_is_reported_once_and_its_recovery_logged(col, clock, monkeypatch):
    col._frames.fail = CaptureError("adb socket closed")
    for _ in range(tap_gates._TAP_PATH_FAILS + 3):
        _grab(col)
        clock["t"] += 30.0
    assert len(col.notices) == 1 and "ADB capture failing: adb socket closed" in col.notices[0]
    assert len(_events(col, "tap_path_failing")) == 1

    col._frames.fail = None
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: [f"{adb.GAME_PKG}/Activity"])
    _grab(col)
    assert col._check_foreground(None) == (True, "ok")
    assert len(_events(col, "tap_path_recovered")) == 1
    assert col._tap_path_failures == 0


def test_a_few_failures_or_a_short_spell_are_not_reported(col, clock):
    col._frames.fail = CaptureError("busy")
    for _ in range(tap_gates._TAP_PATH_FAILS + 5):  # many, but within the window
        _grab(col)
        clock["t"] += 1.0
    assert col.notices == []
    for _ in range(2):  # long, but few: start over
        col._note_tap_path(None)
        _grab(col)
        clock["t"] += tap_gates._TAP_PATH_SEC
    assert col.notices == []


@pytest.mark.parametrize(
    ("windows", "expect"),
    [
        (lambda *a, **kw: ["com.android.chrome/Main"], "game not in front"),
        (lambda *a, **kw: (_ for _ in ()).throw(OSError("dumpsys")), "window list unreadable (OSError)"),
    ],
)
def test_a_foreground_check_that_keeps_failing_is_reported(col, clock, monkeypatch, windows, expect):
    monkeypatch.setattr(adb, "visible_windows", windows)
    for _ in range(tap_gates._TAP_PATH_FAILS):
        col._check_foreground(None)
        clock["t"] += 40.0
    assert len(col.notices) == 1 and expect in col.notices[0]


def test_an_app_over_the_game_is_counted_while_the_preview_shows_the_battle(col, clock, monkeypatch):
    """The fresh ADB frame has no HUD (an app covers the game), the MuMu preview still shows the battle: the harvest
    attempts refuse on the HUD and still check the foreground, so the tap path watch reports it."""
    col._frames.set_frame(battle_frame())  # the preview
    col._frames.adb_frame = blank_frame()  # what ADB actually sees
    monkeypatch.setattr(adb, "visible_windows", lambda *a, **kw: ["com.android.chrome/Main"])
    for _ in range(tap_gates._TAP_PATH_FAILS + 1):
        col.ad_cooldown_until = 0.0
        assert col._collect_ad_gem(trigger="timer") is False
        clock["t"] += 30.0
    assert len(col.notices) == 1 and "game not in front" in col.notices[0]
