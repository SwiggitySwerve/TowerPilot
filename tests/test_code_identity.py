"""The running and checkout commits, read from .git directly (live 2026-12-03: a merge under a running tray went unseen)."""
from __future__ import annotations

from pathlib import Path

import pytest

from towerpilot import code_identity

A, B = "a" * 40, "b" * 40


def _repo(tmp_path: Path, head: str, refs: dict[str, str] | None = None, packed: str | None = None) -> Path:
    git = tmp_path / "repo" / ".git"
    git.mkdir(parents=True)
    (git / "HEAD").write_text(head + "\n", encoding="utf-8")
    for name, sha in (refs or {}).items():
        (git / name).parent.mkdir(parents=True, exist_ok=True)
        (git / name).write_text(sha + "\n", encoding="utf-8")
    if packed is not None:
        (git / "packed-refs").write_text(packed, encoding="utf-8")
    return git.parent


def test_a_branch_ref_a_packed_ref_and_a_detached_head_are_read(tmp_path):
    assert code_identity.head_commit(_repo(tmp_path / "1", "ref: refs/heads/master", {"refs/heads/master": A})) == A
    packed = f"# pack-refs with: peeled\n{B} refs/heads/master\n"
    assert code_identity.head_commit(_repo(tmp_path / "2", "ref: refs/heads/master", packed=packed)) == B
    assert code_identity.head_commit(_repo(tmp_path / "3", A)) == A


def test_a_worktree_reads_its_head_and_the_main_repositorys_refs(tmp_path):
    main = _repo(tmp_path, "ref: refs/heads/master", {"refs/heads/master": A, "refs/heads/feat": B})
    wt_git = main / ".git" / "worktrees" / "wt"
    wt_git.mkdir(parents=True)
    (wt_git / "HEAD").write_text("ref: refs/heads/feat\n", encoding="utf-8")
    (wt_git / "commondir").write_text("../..\n", encoding="utf-8")
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert code_identity.head_commit(wt) == B


@pytest.mark.parametrize("head", ["ref: refs/heads/missing", "not a sha", ""])
def test_anything_unreadable_is_none_never_a_guess(tmp_path, head):
    assert code_identity.head_commit(_repo(tmp_path, head)) is None
    assert code_identity.head_commit(tmp_path / "nowhere") is None


def test_malformed_git_metadata_is_none_not_a_crash(tmp_path):
    """Sol S1: invalid UTF-8 in .git/HEAD, or a NUL in a gitdir / commondir pointer, must not abort the app import or
    the status poll."""
    repo = _repo(tmp_path / "utf8", "ref: refs/heads/master")
    (repo / ".git" / "HEAD").write_bytes(b"ref: refs/heads/\xff\xfe\n")
    assert code_identity.head_commit(repo) is None
    wt = tmp_path / "gitdir"
    wt.mkdir()
    (wt / ".git").write_text("gitdir: bad\x00path\n", encoding="utf-8")
    assert code_identity.head_commit(wt) is None
    main = _repo(tmp_path / "commondir", "ref: refs/heads/master", {"refs/heads/master": A})
    wt_git = main / ".git" / "worktrees" / "wt"
    wt_git.mkdir(parents=True)
    (wt_git / "HEAD").write_text("ref: refs/heads/feat\n", encoding="utf-8")
    (wt_git / "commondir").write_text("../\x00..\n", encoding="utf-8")
    wt2 = tmp_path / "wt2"
    wt2.mkdir()
    (wt2 / ".git").write_text(f"gitdir: {wt_git}\n", encoding="utf-8")
    assert code_identity.head_commit(wt2) is None


def test_status_is_stale_only_when_both_commits_are_known_and_differ(monkeypatch):
    monkeypatch.setattr(code_identity, "_checkout_cache", None)
    monkeypatch.setattr(code_identity, "RUNNING_COMMIT", A)
    monkeypatch.setattr(code_identity, "head_commit", lambda *_a: B)
    assert code_identity.status()["stale"] is True
    monkeypatch.setattr(code_identity, "_checkout_cache", None)
    monkeypatch.setattr(code_identity, "head_commit", lambda *_a: A)
    assert code_identity.status()["stale"] is False
    monkeypatch.setattr(code_identity, "_checkout_cache", None)
    monkeypatch.setattr(code_identity, "head_commit", lambda *_a: None)
    assert code_identity.status()["stale"] is None


def test_this_checkout_is_read():
    assert code_identity.RUNNING_COMMIT is None or len(code_identity.RUNNING_COMMIT) == 40
