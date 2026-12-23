"""The operating-system hooks: file safety, the instance lock, and which class each OS gets."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from towerpilot import platforms
from towerpilot.platforms.posix import LinuxPlatform

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="symlinks and directory descriptors")


def test_this_machine_has_its_own_hooks():
    assert platforms.current().id == sys.platform


def test_an_unlisted_posix_system_gets_the_posix_hooks(monkeypatch):
    monkeypatch.setattr(sys, "platform", "freebsd14")
    platforms.current.cache_clear()
    try:
        assert isinstance(platforms.current(), LinuxPlatform)
    finally:
        platforms.current.cache_clear()


def test_a_new_file_is_written_inside_its_folder_and_never_over_another(tmp_path: Path):
    host, anchor = platforms.current(), tmp_path.resolve()
    target = anchor / "a.png"
    assert host.write_new_inside(target, b"one", anchor) is True
    with pytest.raises(OSError):
        host.write_new_inside(target, b"two", anchor)
    assert target.read_bytes() == b"one"
    assert host.delete_inside(target, anchor) is True and not target.exists()


@posix_only
def test_a_folder_that_is_a_symlink_moves_no_write_or_delete_outside(tmp_path: Path):
    host = platforms.current()
    outside, inside = tmp_path / "outside", tmp_path / "logs"
    outside.mkdir()
    inside.mkdir()
    (outside / "keep.png").write_bytes(b"x")
    (inside / "captures").symlink_to(outside, target_is_directory=True)
    assert host.write_new_inside(inside / "captures" / "new.png", b"y", inside.resolve()) is False
    assert host.delete_inside(inside / "captures" / "keep.png", inside.resolve()) is False
    assert [p.name for p in outside.iterdir()] == ["keep.png"]


@posix_only
def test_a_folder_swapped_for_a_symlink_after_the_check_fails_the_open(tmp_path: Path, monkeypatch):
    outside, folder = tmp_path / "outside", tmp_path / "captures"
    outside.mkdir()
    (outside / "keep.png").write_bytes(b"x")
    folder.symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(Path, "resolve", lambda self, strict=False: self)  # the check saw the folder before the swap
    host = platforms.current()
    with pytest.raises(OSError):
        host.write_new_inside(folder / "new.png", b"y", folder)
    with pytest.raises(OSError):
        host.delete_inside(folder / "keep.png", folder)
    assert [p.name for p in outside.iterdir()] == ["keep.png"]


def test_the_lock_is_refused_to_another_process_and_free_after_it_exits(tmp_path: Path):
    lock = tmp_path / "tray.lock"
    code = (
        "import sys; from towerpilot import platforms\n"
        f"h = open({str(lock)!r}, 'a+'); print(platforms.current().try_lock(h), flush=True); sys.stdin.read()"
    )
    root = Path(__file__).resolve().parents[1]
    holder = subprocess.Popen([sys.executable, "-c", code], cwd=root, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert holder.stdout.readline().strip() == "True"
        with open(lock, "a+") as handle:
            assert platforms.current().try_lock(handle) is False
        holder.communicate("", timeout=10)
        with open(lock, "a+") as handle:
            assert platforms.current().try_lock(handle) is True
    finally:
        holder.kill()
        holder.wait()
