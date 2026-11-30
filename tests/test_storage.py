import json
import os

import pytest

from towerpilot import storage
from towerpilot.storage import atomic_write_json, atomic_write_text


def test_writes_exact_content(tmp_path):
    target = tmp_path / "out.txt"
    atomic_write_text(target, "héllo\nworld", prefix=".t_")
    assert target.read_bytes() == "héllo\nworld".replace("\n", os.linesep).encode("utf-8")
    assert [p.name for p in tmp_path.iterdir()] == ["out.txt"]


def test_creates_missing_parent(tmp_path):
    target = tmp_path / "a" / "b" / "out.txt"
    atomic_write_text(target, "x", prefix=".t_")
    assert target.read_text(encoding="utf-8") == "x"


def test_failure_before_replace_keeps_existing_and_leaves_no_temp(tmp_path, monkeypatch):
    target = tmp_path / "out.txt"
    target.write_text("old", encoding="utf-8")

    def boom(src, dst):
        raise OSError("simulated")

    monkeypatch.setattr(storage.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_text(target, "new", prefix=".t_")
    assert target.read_text(encoding="utf-8") == "old"
    assert [p.name for p in tmp_path.iterdir()] == ["out.txt"]


def test_temp_file_created_in_target_directory(tmp_path, monkeypatch):
    target = tmp_path / "sub" / "out.txt"
    seen = {}
    real_replace = os.replace

    def spy(src, dst):
        seen["src"] = src
        assert os.path.exists(src)
        real_replace(src, dst)

    monkeypatch.setattr(storage.os, "replace", spy)
    atomic_write_text(target, "x", prefix=".mine_")
    assert os.path.dirname(seen["src"]) == str(target.parent)
    assert os.path.basename(seen["src"]).startswith(".mine_")
    assert seen["src"].endswith(".tmp")


def test_json_kwargs_pass_through(tmp_path):
    target = tmp_path / "d.json"
    obj = {"b": 1, "a": "é"}
    atomic_write_json(target, obj, prefix=".j_", ensure_ascii=False, indent=2)
    expected = json.dumps(obj, ensure_ascii=False, indent=2).replace("\n", os.linesep)
    assert target.read_bytes() == expected.encode("utf-8")

    atomic_write_json(target, obj, prefix=".j_", indent=2, sort_keys=True)
    text = target.read_text(encoding="utf-8")
    assert json.loads(text) == obj
    assert text.index('"a"') < text.index('"b"')
    assert "\\u00e9" in text
