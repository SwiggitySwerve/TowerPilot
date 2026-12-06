"""Shared pytest fixtures keeping offline tests isolated from live runtime directories."""
from __future__ import annotations

import pytest

from towerpilot import collector, ocr, reference_frames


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
