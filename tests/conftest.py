"""Shared pytest fixtures keeping offline tests isolated from live runtime directories."""
from __future__ import annotations

import os

import pytest

from tests.support.sharding import parse_shard, shard_items
from towerpilot import app_updater, collector, ocr, reference_frames
from towerpilot.runtime import touch_watch


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """CI splits a suite over parallel jobs with TP_SHARD="k/n". This runs after the -m filter, and every xdist
    worker collects the same items in the same order, so all workers of a job keep the same share."""
    spec = os.environ.get("TP_SHARD")
    if not spec:
        return
    kept, dropped = shard_items(items, *parse_shard(spec))
    config.hook.pytest_deselected(items=dropped)
    items[:] = kept


@pytest.fixture(autouse=True)
def _isolate_reference_frame_captures(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect reference frame saves out of live ``logs/captures/`` during tests."""
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")


@pytest.fixture(autouse=True)
def _no_home_start_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Live, a battle start waits 30 s on Home; tests that are not about that wait start at the usual flow delay.
    tests/test_nav.py pins the 30 s wait by passing home_start_delay_sec explicitly."""
    monkeypatch.setattr(collector, "_HOME_START_DELAY_SEC", 0.0)


@pytest.fixture(autouse=True)
def _healthy_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OCR health record is process-wide: start every test with no failed reads, and no real probe read."""
    ocr._note_ok()
    ocr._health["ok_at"] = None
    monkeypatch.setattr(ocr, "probe", lambda: None)
    monkeypatch.setattr(ocr, "_shut_down", False)  # an app shutdown in an earlier test ends OCR for the process


@pytest.fixture(autouse=True)
def _no_live_touch_watch(monkeypatch: pytest.MonkeyPatch) -> None:
    """A collector's start() never reads the real emulator's touchscreen in tests (tests/test_user_hold.py drives the
    reader and the hold with fakes)."""
    monkeypatch.setattr(touch_watch.TouchWatch, "start", lambda self: None)


@pytest.fixture(autouse=True)
def _no_live_app_update(monkeypatch: pytest.MonkeyPatch) -> None:
    """No test opens the Play Store on the real emulator, which the default config's serial names
    (tests/test_app_updater.py runs the updater on a scripted device)."""
    monkeypatch.setattr(app_updater.AppUpdater, "start", lambda self, confirm: False)
