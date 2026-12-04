"""Which commit this process runs, and which one the checkout is on now.

A merge or a branch checkout changes the code on disk under a running tray. Python already imported stays old, but
anything read from disk later (the OCR worker script, dashboard files) is new; that skew broke every OCR read for 13 h
on 2026-12-03/04. /api/status reports both commits and the tray says once per new checkout that a restart is due.
The .git files are read directly (no git subprocess, no console window); anything unreadable is None, never a guess.
"""
from __future__ import annotations

import re
import threading
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
_CHECK_EVERY_SEC = 10.0  # the checkout is re-read at most this often (/api/status is polled every second)
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def _git_dir(root: Path) -> Path | None:
    dot = root / ".git"
    if dot.is_dir():
        return dot
    if dot.is_file():  # a worktree: "gitdir: <path>"
        text = dot.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            path = Path(text[len("gitdir:"):].strip())
            return path if path.is_absolute() else (root / path).resolve()
    return None


def head_commit(root: Path = REPO_ROOT) -> str | None:
    """The commit HEAD points at in `root`'s checkout, or None when it cannot be read."""
    try:
        git_dir = _git_dir(root)
        if git_dir is None:
            return None
        head = (git_dir / "HEAD").read_text(encoding="utf-8").strip()
        if not head.startswith("ref:"):
            return head if _SHA_RE.match(head) else None  # detached
        ref = head[len("ref:"):].strip()
        common = git_dir
        commondir = git_dir / "commondir"
        if commondir.is_file():  # a worktree's branches live in the main repository
            common = (git_dir / commondir.read_text(encoding="utf-8").strip()).resolve()
        for base in (git_dir, common):
            loose = base / ref
            if loose.is_file():
                sha = loose.read_text(encoding="utf-8").strip()
                return sha if _SHA_RE.match(sha) else None
        packed = common / "packed-refs"
        if packed.is_file():
            for line in packed.read_text(encoding="utf-8").splitlines():
                sha, _, name = line.partition(" ")
                if name.strip() == ref and _SHA_RE.match(sha):
                    return sha
    except (OSError, ValueError):  # unreadable or malformed git metadata (bad UTF-8, a NUL in a path): unknown
        return None
    return None


RUNNING_COMMIT = head_commit()
STARTED_AT = time.time()
_checkout_cache: tuple[float, str | None] | None = None
_cache_lock = threading.Lock()


def status() -> dict[str, Any]:
    """{running, checkout, stale, started_at}; `stale` is None when either commit is unknown."""
    global _checkout_cache
    with _cache_lock:  # the status poll and the tray watch share one read per _CHECK_EVERY_SEC
        now = time.monotonic()
        if _checkout_cache is None or now - _checkout_cache[0] >= _CHECK_EVERY_SEC:
            _checkout_cache = (now, head_commit())
        checkout = _checkout_cache[1]
    stale = None if RUNNING_COMMIT is None or checkout is None else checkout != RUNNING_COMMIT
    return {"running": RUNNING_COMMIT, "checkout": checkout, "stale": stale, "started_at": STARTED_AT}
