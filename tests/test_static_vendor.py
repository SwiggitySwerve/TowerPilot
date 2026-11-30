"""Vendored frontend libraries: pinned hashes, a closed import map, served by Flask, nothing fetched from the network."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest

from tests.support.fakes import make_app

VENDOR = Path(__file__).resolve().parents[1] / "towerpilot" / "static" / "vendor"
EXPECTED_FILES = {"preact.js", "preact-hooks.js", "signals-core.js", "signals.js", "htm.js"}

# `import x from "spec"`, `import "spec"`, `export ... from "spec"`, and minified `from"spec"`.
_FROM_RE = re.compile(r'\bfrom\s*["\']([^"\']+)["\']')
_BARE_IMPORT_RE = re.compile(r'\bimport\s*["\']([^"\']+)["\']')
_DYNAMIC_IMPORT_RE = re.compile(r'\bimport\s*\(\s*["\']([^"\']+)["\']')
_REMOTE_LOAD_RE = re.compile(
    r"""(?:\bfrom\s*|\bimport\s*\(?\s*|\bfetch\s*\(\s*|importScripts\s*\(\s*|\bsrc\s*=\s*|\bnew\s+(?:Worker|EventSource|WebSocket)\s*\(\s*)["'`]\s*(?:https?:|wss?:)?//"""
)


def _manifest() -> dict[str, dict[str, str]]:
    """File name -> {package, version, url, path, sha256}, parsed from the VERSIONS.md table."""
    rows: dict[str, dict[str, str]] = {}
    for line in (VENDOR / "VERSIONS.md").read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 6 and cells[0].endswith(".js"):
            rows[cells[0]] = dict(zip(("file", "package", "version", "url", "path", "sha256"), cells))
    return rows


def _sha256(path: Path) -> str:
    # Normalise CRLF so a Windows checkout with autocrlf cannot change the hash.
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def _specifiers(text: str) -> set[str]:
    return set(_FROM_RE.findall(text)) | set(_BARE_IMPORT_RE.findall(text)) | set(_DYNAMIC_IMPORT_RE.findall(text))


def test_versions_lists_all_five_files_with_version_url_and_hash():
    rows = _manifest()
    assert set(rows) == EXPECTED_FILES
    for name, row in rows.items():
        assert re.fullmatch(r"\d+\.\d+\.\d+", row["version"]), name
        assert row["url"].startswith("https://registry.npmjs.org/"), name
        assert re.fullmatch(r"[0-9a-f]{64}", row["sha256"]), name


def test_versions_states_the_preact_major_chosen():
    text = (VENDOR / "VERSIONS.md").read_text(encoding="utf-8")
    assert "Preact major chosen" in text
    assert _manifest()["preact.js"]["version"].split(".")[0] in {"10", "11"}


@pytest.mark.parametrize("name", sorted(EXPECTED_FILES))
def test_vendored_file_exists_and_matches_pinned_sha256(name):
    path = VENDOR / name
    assert path.is_file()
    assert _sha256(path) == _manifest()[name]["sha256"]


def test_every_package_has_a_licence_file():
    licences = {p.name for p in VENDOR.glob("LICENSE-*.txt")}
    assert {"LICENSE-preact.txt", "LICENSE-preact-signals.txt", "LICENSE-preact-signals-core.txt", "LICENSE-htm.txt"} <= licences


def test_every_bare_specifier_is_an_import_map_key():
    imports = json.loads((VENDOR / "importmap.json").read_text(encoding="utf-8"))["imports"]
    found: set[str] = set()
    for name in EXPECTED_FILES:
        for spec in _specifiers((VENDOR / name).read_text(encoding="utf-8")):
            if not spec.startswith((".", "/")):
                found.add(spec)
                assert spec in imports, f"{name} imports {spec!r} which the import map does not resolve"
    assert found, "expected the vendored files to import at least preact"


def test_import_map_targets_are_the_vendored_files():
    imports = json.loads((VENDOR / "importmap.json").read_text(encoding="utf-8"))["imports"]
    assert set(imports) == {"preact", "preact/hooks", "@preact/signals-core", "@preact/signals", "htm"}
    for target in imports.values():
        assert target.startswith("/static/vendor/")
        assert (VENDOR / target.rsplit("/", 1)[1]).is_file()


def test_no_vendored_file_loads_code_from_a_remote_url():
    for name in EXPECTED_FILES:
        text = (VENDOR / name).read_text(encoding="utf-8")
        assert not _REMOTE_LOAD_RE.search(text), name
        for spec in _specifiers(text):
            assert not spec.startswith(("http:", "https:", "//")), f"{name} imports {spec}"


def test_vendored_files_are_served_with_200_and_a_javascript_type(tmp_path):
    app = make_app(tmp_path)
    try:
        client = app.test_client()
        for name in sorted(EXPECTED_FILES):
            res = client.get(f"/static/vendor/{name}")
            assert res.status_code == 200, name
            assert "javascript" in res.mimetype, (name, res.mimetype)
            assert res.get_data() == (VENDOR / name).read_bytes()
        assert client.get("/static/vendor/importmap.json").status_code == 200
    finally:
        app.extensions["towerpilot"]["shutdown"]()
