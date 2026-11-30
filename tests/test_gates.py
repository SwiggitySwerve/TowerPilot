import ast
import threading
from pathlib import Path

import pytest

from towerpilot import gates
from towerpilot.gates import FrameRefusal, VerifiedFrame, verified_frame


def _recorders(grab_result=("frame", 7), fg_result=(True, ""), grab_exc=None, fg_exc=None):
    calls = []

    def grab():
        calls.append("grab")
        if grab_exc:
            raise grab_exc
        return grab_result

    def fg(display):
        calls.append(("fg", display))
        if fg_exc:
            raise fg_exc
        return fg_result

    return calls, grab, fg


def test_success_pairs_frame_and_display():
    calls, grab, fg = _recorders()
    res = verified_frame(grab, fg, threading.Event())
    assert res == VerifiedFrame("frame", 7)
    assert calls == ["grab", ("fg", 7)]


def test_none_display_passes_through():
    calls, grab, fg = _recorders(grab_result=("f", None))
    res = verified_frame(grab, fg, threading.Event())
    assert res == VerifiedFrame("f", None)
    assert calls == ["grab", ("fg", None)]


def test_stopped_skips_grab_and_foreground():
    calls, grab, fg = _recorders()
    ev = threading.Event()
    ev.set()
    res = verified_frame(grab, fg, ev)
    assert isinstance(res, FrameRefusal) and res.kind == "stopped"
    assert calls == []


def test_capture_failed_keeps_exception_and_skips_foreground():
    exc = RuntimeError("boom")
    calls, grab, fg = _recorders(grab_exc=exc)
    res = verified_frame(grab, fg, threading.Event())
    assert isinstance(res, FrameRefusal)
    assert res.kind == "capture_failed"
    assert res.detail == "boom"
    assert res.error is exc
    assert calls == ["grab"]


def test_foreground_blocked_carries_reason():
    calls, grab, fg = _recorders(fg_result=(False, "dialog in front"))
    res = verified_frame(grab, fg, threading.Event())
    assert isinstance(res, FrameRefusal)
    assert res.kind == "foreground_blocked"
    assert res.detail == "dialog in front"
    assert res.error is None


def test_foreground_exception_propagates_unchanged():
    exc = ValueError("fg broke")
    _, grab, fg = _recorders(fg_exc=exc)
    with pytest.raises(ValueError) as info:
        verified_frame(grab, fg, threading.Event())
    assert info.value is exc


def test_results_are_frozen():
    res = VerifiedFrame("f", 1)
    with pytest.raises(Exception):
        res.frame = "g"  # type: ignore[misc]


def test_gates_imports_nothing_from_towerpilot():
    tree = ast.parse(Path(gates.__file__).read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            assert node.level == 0
            assert not (node.module or "").startswith("towerpilot")
        elif isinstance(node, ast.Import):
            assert not any(a.name.startswith("towerpilot") for a in node.names)


def test_after_capture_string_refuses_and_skips_foreground():
    calls, grab, fg = _recorders()
    res = verified_frame(grab, fg, threading.Event(), after_capture=lambda frame: "battle_live")
    assert isinstance(res, FrameRefusal)
    assert res.kind == "after_capture"
    assert res.detail == "battle_live"
    assert calls == ["grab"]


def test_after_capture_none_runs_foreground_and_returns_frame():
    seen = []
    calls, grab, fg = _recorders()
    res = verified_frame(grab, fg, threading.Event(), after_capture=lambda frame: seen.append(frame))
    assert isinstance(res, VerifiedFrame)
    assert seen == [res.frame]
    assert calls == ["grab", ("fg", 7)]
