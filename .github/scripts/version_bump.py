"""Bump Tower Pilot's version from a merged pull request's conventional-commit title (run by
.github/workflows/version.yml on every merge to master).

    feat                          -> minor
    fix, perf, refactor, revert   -> patch
    a "!" after the type, or "BREAKING CHANGE" in the body -> major
    anything else (chore, docs, test, ci, build, style, no type) -> no bump

VERSION, pyproject.toml and towerpilot/__init__.py carry the version and move together. Usage: PR_TITLE and PR_BODY
in the environment; prints the new version, or nothing when the title calls for no bump.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
_PATTERNS = {
    "VERSION": re.compile(r"^(\d+\.\d+\.\d+)\s*$"),
    "pyproject.toml": re.compile(r'^version = "(\d+\.\d+\.\d+)"$', re.MULTILINE),
    "towerpilot/__init__.py": re.compile(r'^__version__ = "(\d+\.\d+\.\d+)"$', re.MULTILINE),
}
VERSION_FILES = tuple(_PATTERNS)
_TABLE_RE = re.compile(r"^\[[^\]]+\]\s*$", re.MULTILINE)
_TITLE_RE = re.compile(r"^(?P<type>[a-z]+)(?:\([^)]*\))?(?P<bang>!)?:\s")
_MINOR = frozenset({"feat"})
_PATCH = frozenset({"fix", "perf", "refactor", "revert"})


def bump_kind(title: str, body: str = "") -> str | None:
    m = _TITLE_RE.match(title.strip())
    if m is None:
        return None
    if m.group("bang") or re.search(r"^BREAKING[ -]CHANGE:", body or "", re.MULTILINE):
        return "major"
    if m.group("type") in _MINOR:
        return "minor"
    if m.group("type") in _PATCH:
        return "patch"
    return None


def bumped(version: str, kind: str) -> str:
    major, minor, patch = (int(p) for p in version.split("."))
    if kind == "major":
        return f"{major + 1}.0.0"
    if kind == "minor":
        return f"{major}.{minor + 1}.0"
    return f"{major}.{minor}.{patch + 1}"


def _version_match(rel: str, text: str) -> re.Match[str]:
    """The version in `text`; in pyproject.toml only the [project] table's (another table may carry a version)."""
    start, end = 0, len(text)
    if rel == "pyproject.toml":
        head = re.search(r"^\[project\]\s*$", text, re.MULTILINE)
        if head is None:
            raise ValueError("no [project] table in pyproject.toml")
        start = head.end()
        nxt = _TABLE_RE.search(text, start)
        end = nxt.start() if nxt else len(text)
    m = _PATTERNS[rel].search(text, start, end)
    if m is None:
        raise ValueError(f"no version in {rel}")
    return m


def read_versions(root: Path) -> dict[str, str]:
    return {rel: _version_match(rel, (root / rel).read_text(encoding="utf-8")).group(1) for rel in _PATTERNS}


def write_version(root: Path, version: str) -> None:
    for rel in _PATTERNS:
        path = root / rel
        text = path.read_text(encoding="utf-8")
        m = _version_match(rel, text)
        path.write_text(text[: m.start(1)] + version + text[m.end(1):], encoding="utf-8", newline="")


def main(*, root: Path = ROOT, title: str, body: str) -> int:
    versions = read_versions(root)
    if len(set(versions.values())) != 1:
        raise SystemExit(f"version files disagree: {versions}")
    kind = bump_kind(title, body)
    if kind is None:
        return 0
    new = bumped(versions["VERSION"], kind)
    write_version(root, new)
    print(new)
    return 0


if __name__ == "__main__":
    sys.exit(main(title=os.environ.get("PR_TITLE", ""), body=os.environ.get("PR_BODY", "")))
