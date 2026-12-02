"""Hourly capture cleanup: screen captures older than 48 hours are deleted, everything else is kept."""
from __future__ import annotations

import os
import sys
import threading
import time
from pathlib import Path

import pytest

from towerpilot.runtime import maintenance

_HOUR = 3600.0


def _png(path: Path, age_hours: float, now: float) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"png")
    os.utime(path, (now - age_hours * _HOUR, now - age_hours * _HOUR))
    return path


def test_captures_older_than_48_hours_are_deleted(tmp_path: Path):
    now = time.time()
    captures, temp = tmp_path / "captures", tmp_path / "temp"
    old = _png(captures / "tournament" / "a_unidentified.png", 49, now)
    fresh = _png(captures / "tournament" / "b_unidentified.png", 47, now)
    nested_old = _png(captures / "other" / "deep" / "c.png", 100, now)
    not_png = captures / "notes.txt"
    not_png.write_text("keep")
    os.utime(not_png, (now - 100 * _HOUR, now - 100 * _HOUR))
    stale_ocr = _png(temp / "tp_ocr_abc.png", 49, now)
    fresh_ocr = _png(temp / "tp_ocr_def.png", 1, now)
    foreign = _png(temp / "someone_else.png", 100, now)

    assert maintenance.prune_old_captures(captures, temp_dir=temp, now=now) == 3

    assert not old.exists() and not nested_old.exists() and not stale_ocr.exists()
    assert fresh.exists() and fresh_ocr.exists() and not_png.exists() and foreign.exists()


def test_missing_folders_are_fine(tmp_path: Path):
    assert maintenance.prune_old_captures(tmp_path / "none", temp_dir=tmp_path / "nothing") == 0


def test_the_cleanup_runs_at_start_and_then_every_interval(tmp_path: Path):
    calls: list[int] = []
    stop = threading.Event()
    done = threading.Event()

    def fake_prune(*_a, **_kw) -> int:
        calls.append(1)
        if len(calls) == 2:
            done.set()
        return 0

    thread = maintenance.start_capture_cleanup(tmp_path, stop, interval_sec=0.01, prune=fake_prune)
    assert done.wait(5)
    stop.set()
    thread.join(5)
    assert not thread.is_alive() and len(calls) >= 2


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_junctions_are_never_followed(tmp_path: Path):
    import _winapi

    now = time.time()
    outside = tmp_path / "outside"
    victim = _png(outside / "precious.png", 100, now)
    captures = tmp_path / "captures"
    captures.mkdir()
    _winapi.CreateJunction(str(outside), str(captures / "linked"))  # a junction inside the capture folder
    root_link = tmp_path / "root_link"
    _winapi.CreateJunction(str(outside), str(root_link))  # and a capture folder that is itself a junction

    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 0
    assert maintenance.prune_old_captures(root_link, temp_dir=tmp_path / "none", now=now) == 0
    assert victim.exists()


def test_a_missing_temp_folder_still_prunes_the_captures(tmp_path: Path, monkeypatch):
    now = time.time()
    old = _png(tmp_path / "captures" / "a.png", 49, now)

    def broken() -> str:
        raise OSError("no usable temporary directory")

    monkeypatch.setattr(maintenance.tempfile, "gettempdir", broken)
    assert maintenance.prune_old_captures(tmp_path / "captures", now=now) == 1
    assert not old.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_a_folder_swapped_for_a_junction_after_the_walk_is_not_followed(tmp_path: Path, monkeypatch):
    import _winapi
    import shutil

    now = time.time()
    victim = _png(tmp_path / "outside" / "sub" / "precious.png", 100, now)
    captures = tmp_path / "captures"
    _png(captures / "sub" / "precious.png", 100, now)  # the walk finds this one...
    real_walk = maintenance._own_pngs

    def walk_then_swap(root: Path) -> list[Path]:
        found = real_walk(root)
        shutil.rmtree(captures / "sub")  # ...then its folder becomes a junction to the outside before the delete
        _winapi.CreateJunction(str(tmp_path / "outside" / "sub"), str(captures / "sub"))
        return found

    monkeypatch.setattr(maintenance, "_own_pngs", walk_then_swap)
    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 0
    assert victim.exists()


def test_an_unreadable_entry_does_not_stop_the_pass(tmp_path: Path, monkeypatch):
    now = time.time()
    old = _png(tmp_path / "captures" / "a.png", 49, now)
    bad = _png(tmp_path / "captures" / "b.png", 49, now)
    real_is_link = maintenance._is_link

    def flaky_is_link(path: Path) -> bool:
        if path.name == "b.png":
            raise PermissionError("denied")
        return real_is_link(path)

    monkeypatch.setattr(maintenance, "_is_link", flaky_is_link)
    assert maintenance.prune_old_captures(tmp_path / "captures", temp_dir=tmp_path / "none", now=now) == 1
    assert not old.exists() and bad.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_the_capture_folder_itself_swapped_for_a_junction_after_the_walk(tmp_path: Path, monkeypatch):
    import _winapi
    import shutil

    now = time.time()
    victim = _png(tmp_path / "outside" / "precious.png", 100, now)
    captures = tmp_path / "captures"
    _png(captures / "precious.png", 100, now)
    real_walk = maintenance._own_pngs

    def walk_then_swap(root: Path) -> list[Path]:
        found = real_walk(root)
        shutil.rmtree(captures)  # the capture folder itself becomes a junction to the outside before the delete
        _winapi.CreateJunction(str(tmp_path / "outside"), str(captures))
        return found

    monkeypatch.setattr(maintenance, "_own_pngs", walk_then_swap)
    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 0
    assert victim.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_a_swap_after_the_file_is_opened_cannot_redirect_the_delete(tmp_path: Path, monkeypatch):
    import _winapi

    now = time.time()
    victim = _png(tmp_path / "outside" / "sub" / "precious.png", 100, now)
    captures = tmp_path / "captures"
    inside = _png(captures / "sub" / "precious.png", 100, now)
    swaps: list[bool] = []

    def swap_while_open(real: Path) -> Path:
        try:  # the folder holding the open file is moved aside and replaced by a junction to the outside
            os.rename(captures / "sub", tmp_path / "moved")
            _winapi.CreateJunction(str(tmp_path / "outside" / "sub"), str(captures / "sub"))
            swaps.append(True)
        except OSError:
            swaps.append(False)  # Windows refused to move a folder with an open file inside: also safe
        return real

    monkeypatch.setattr(maintenance, "_handle_path_hook", swap_while_open)
    deleted = maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now)
    assert swaps and victim.exists()
    if swaps[0]:
        assert deleted == 1 and not (tmp_path / "moved" / "precious.png").exists()  # the opened file went, not the victim
    else:
        assert deleted == 1 and not inside.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file handles")
def test_the_open_file_itself_cannot_be_moved_out_before_the_delete(tmp_path: Path, monkeypatch):
    now = time.time()
    captures = tmp_path / "captures"
    inside = _png(captures / "a.png", 100, now)
    (tmp_path / "outside").mkdir()
    moved: list[bool] = []

    def move_while_open(real: Path) -> Path:
        try:
            os.rename(inside, tmp_path / "outside" / "a.png")
            moved.append(True)
        except OSError:
            moved.append(False)
        return real

    monkeypatch.setattr(maintenance, "_handle_path_hook", move_while_open)
    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 1
    assert moved == [False]  # the handle locks the file against moves until it is deleted
    assert not inside.exists() and not (tmp_path / "outside" / "a.png").exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows file handles")
def test_a_sibling_folder_differing_only_by_case_is_outside(tmp_path: Path, monkeypatch):
    now = time.time()
    captures = tmp_path / "captures"
    inside = _png(captures / "a.png", 100, now)
    # as if a case-sensitive parent held a distinct "Captures" sibling the handle really points into
    monkeypatch.setattr(maintenance, "_handle_path_hook", lambda real: real.parent.parent / "Captures" / real.name)
    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 0
    assert inside.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="NTFS junctions")
def test_a_capture_folder_that_is_a_junction_deletes_nothing_even_if_every_link_check_is_fooled(tmp_path: Path, monkeypatch):
    import _winapi

    now = time.time()
    victim = _png(tmp_path / "outside" / "precious.png", 100, now)
    captures = tmp_path / "captures"
    _winapi.CreateJunction(str(tmp_path / "outside"), str(captures))
    # every link check races and loses: the anchor alone must keep the delete inside the capture folder
    monkeypatch.setattr(maintenance, "_is_link", lambda _path: False)
    assert maintenance.prune_old_captures(captures, temp_dir=tmp_path / "none", now=now) == 0
    assert victim.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive Windows folders")
def test_folders_named_with_another_case_are_still_pruned(tmp_path: Path):
    now = time.time()
    old = _png(tmp_path / "Captures" / "a.png", 49, now)
    stale_ocr = _png(tmp_path / "Temp" / "tp_ocr_abc.png", 49, now)
    assert maintenance.prune_old_captures(tmp_path / "captures", temp_dir=tmp_path / "TEMP", now=now) == 2
    assert not old.exists() and not stale_ocr.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="case-insensitive Windows folders")
def test_the_anchor_is_the_folder_itself_not_a_sibling_that_folds_to_the_same_name(tmp_path: Path):
    real = tmp_path / "Straße"
    real.mkdir()
    (tmp_path / "STRASSE").mkdir()  # a distinct folder that full case folding would also match
    assert maintenance._anchor(tmp_path / "straße") == tmp_path.resolve() / "Straße"


def test_a_drive_root_anchors_to_itself():
    root = Path(Path.cwd().anchor)
    assert maintenance._anchor(root) == root.resolve()


@pytest.mark.skipif(sys.platform != "win32", reason="reference frames are saved on Windows only")
def test_reference_frames_write_a_png_under_a_unicode_path(tmp_path: Path, monkeypatch):
    import numpy as np

    from towerpilot import reference_frames

    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs \u00e9\u6f22" / "captures")
    path = reference_frames.save_reference_frame(np.zeros((8, 8, 3), dtype=np.uint8), "unidentified")
    assert path is not None and path.read_bytes()[:4] == b"\x89PNG"

    (tmp_path / "file.txt").write_text("not a folder")
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "file.txt" / "captures")
    assert reference_frames.save_reference_frame(np.zeros((8, 8, 3), dtype=np.uint8), "unidentified") is None


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_reference_frames_never_write_through_a_junction(tmp_path: Path, monkeypatch):
    import _winapi

    import numpy as np

    from towerpilot import reference_frames

    frame = np.zeros((8, 8, 3), dtype=np.uint8)
    outside = tmp_path / "outside"
    outside.mkdir()
    for linked in ("logs", "logs/captures", "logs/captures/unidentified"):  # each level in turn
        base = tmp_path / linked.replace("/", "_")
        real = base / "logs" / "captures" / "unidentified"
        link_at = base / linked
        link_at.parent.mkdir(parents=True, exist_ok=True)
        _winapi.CreateJunction(str(outside), str(link_at))
        monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", base / "logs" / "captures")
        assert reference_frames.save_reference_frame(frame, "unidentified") is None, linked
        assert not real.exists() or not any(real.glob("*.png"))
    assert list(outside.rglob("*")) == []


@pytest.mark.skipif(sys.platform != "win32", reason="the handle check is the Windows path")
def test_a_folder_swapped_after_the_checks_cannot_redirect_the_write(tmp_path: Path, monkeypatch):
    """The open file's real path is read from its handle before a byte is written: one that lands outside (a folder
    swapped for a junction after the checks, simulated through the handle-path seam) is deleted, not written."""
    import numpy as np

    from towerpilot import reference_frames

    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")
    monkeypatch.setattr(maintenance, "_handle_path_hook", lambda real: tmp_path / "outside" / real.name)
    assert reference_frames.save_reference_frame(np.zeros((8, 8, 3), dtype=np.uint8), "unidentified") is None
    assert list((tmp_path / "logs" / "captures" / "unidentified").iterdir()) == []


@pytest.mark.skipif(sys.platform != "win32", reason="junctions are Windows-only")
def test_a_parent_swapped_for_a_junction_after_the_checks_cannot_redirect_the_write(tmp_path: Path, monkeypatch):
    """`logs` turned into a junction after the folder checks (simulated by letting the checks pass on a junction
    already in place): the created file's real path is outside the literal capture path, so it is deleted unwritten."""
    import _winapi

    import numpy as np

    from towerpilot import reference_frames

    outside = tmp_path / "outside"
    outside.mkdir()
    _winapi.CreateJunction(str(outside), str(tmp_path / "logs"))
    monkeypatch.setattr(reference_frames, "CAPTURE_ROOT", tmp_path / "logs" / "captures")
    monkeypatch.setattr(reference_frames, "_real_folder", lambda folder: folder.mkdir(exist_ok=True) or True)
    assert reference_frames.save_reference_frame(np.zeros((8, 8, 3), dtype=np.uint8), "unidentified") is None
    assert list(outside.rglob("*.png")) == []
