"""The version moves on each merge by its pull request's conventional-commit title (.github/scripts/version_bump.py,
run by .github/workflows/version.yml)."""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

import pytest

from towerpilot import __version__

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("version_bump", ROOT / ".github" / "scripts" / "version_bump.py")
version_bump = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(version_bump)


@pytest.mark.parametrize(("title", "body", "kind"), [
    ("feat(telemetry): a live ledger row for each tournament", "", "minor"),
    ("feat: close the UPDATE AVAILABLE dialog", "", "minor"),
    ("fix(collector): read a run end under the touch hold", "", "patch"),
    ("fix: attribute gems to their own run", "", "patch"),
    ("perf(ocr): warm the reader once", "", "patch"),
    ("refactor(nav): split the entry episode", "", "patch"),
    ("revert: feat(nav): something", "", "patch"),
    ("feat(api)!: drop the v1 status fields", "", "major"),
    ("fix!: change the config layout", "", "major"),
    ("feat(ui): new panel", "Notes.\n\nBREAKING CHANGE: the old panel is gone", "major"),
    ("chore: version 2.3.0", "", None),
    ("docs: explain the touch hold", "", None),
    ("test: cover the ledger", "", None),
    ("ci: run the Windows suite", "", None),
    ("Update README", "", None),
])
def test_the_bump_follows_the_pull_requests_title(title, body, kind):
    assert version_bump.bump_kind(title, body) == kind


@pytest.mark.parametrize(("kind", "new"), [("major", "3.0.0"), ("minor", "2.3.0"), ("patch", "2.2.2")])
def test_a_bump_resets_the_lower_parts(kind, new):
    assert version_bump.bumped("2.2.1", kind) == new


def test_the_version_files_agree():
    """VERSION, pyproject.toml and towerpilot/__init__.py move together."""
    assert version_bump.read_versions(ROOT) == {path: __version__ for path in version_bump.VERSION_FILES}


def test_writing_a_version_moves_every_file(tmp_path):
    for rel in version_bump.VERSION_FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    version_bump.write_version(tmp_path, "9.8.7")
    assert set(version_bump.read_versions(tmp_path).values()) == {"9.8.7"}
    assert (tmp_path / "pyproject.toml").read_text(encoding="utf-8").count('version = "9.8.7"') == 1


def test_main_prints_the_new_version_or_nothing(tmp_path, capsys):
    for rel in version_bump.VERSION_FILES:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, tmp_path / rel)
    old = version_bump.read_versions(tmp_path)["VERSION"]
    assert version_bump.main(root=tmp_path, title="docs: a note", body="") == 0
    assert capsys.readouterr().out == "" and version_bump.read_versions(tmp_path)["VERSION"] == old
    assert version_bump.main(root=tmp_path, title="feat: a thing", body="") == 0
    new = capsys.readouterr().out.strip()
    assert new == version_bump.bumped(old, "minor") == version_bump.read_versions(tmp_path)["VERSION"]


def _copy_version_files(dst: Path) -> None:
    for rel in version_bump.VERSION_FILES:
        (dst / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / rel, dst / rel)


def test_main_refuses_version_files_that_disagree(tmp_path):
    _copy_version_files(tmp_path)
    (tmp_path / "VERSION").write_text("9.9.9\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        version_bump.main(root=tmp_path, title="fix: a thing", body="")
    assert (tmp_path / "VERSION").read_text(encoding="utf-8") == "9.9.9\n"


def test_only_the_project_tables_version_is_read_and_moved(tmp_path):
    """Neon (PR #142): a version line in another table, above [project] or below it, is never the package's."""
    _copy_version_files(tmp_path)
    path = tmp_path / "pyproject.toml"
    text = path.read_text(encoding="utf-8")
    current = version_bump.read_versions(tmp_path)["VERSION"]
    path.write_text('[tool.before]\nversion = "1.2.3"\n\n' + text + '\n[tool.after]\nversion = "4.5.6"\n', encoding="utf-8")
    assert version_bump.read_versions(tmp_path)["pyproject.toml"] == current
    version_bump.write_version(tmp_path, "9.8.7")
    moved = path.read_text(encoding="utf-8")
    assert 'version = "1.2.3"' in moved and 'version = "4.5.6"' in moved and moved.count('version = "9.8.7"') == 1
