"""Shared pytest fixtures keeping offline tests isolated from live runtime directories."""
from __future__ import annotations

import pytest

from towerpilot import ocr, reference_frames


@pytest.fixture(autouse=True)
def _isolate_reference_frame_captures(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Redirect reference frame saves out of live ``logs/captures/`` during tests."""
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")


@pytest.fixture(autouse=True)
def _healthy_ocr(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OCR health record is process-wide: start every test with no failed reads, and no real probe read."""
    ocr._note_ok()
    ocr._health["ok_at"] = None
    monkeypatch.setattr(ocr, "probe", lambda: None)
    monkeypatch.setattr(ocr, "_shut_down", False)  # an app shutdown in an earlier test ends OCR for the process
