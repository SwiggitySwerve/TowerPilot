"""The dashboard's FALLBACK_CATALOG (shown until the first status) must agree with the routine registry."""
from __future__ import annotations

import re
from pathlib import Path

from towerpilot.routines import registry

ROUTINES_JS = Path(__file__).resolve().parents[1] / "towerpilot" / "static" / "panels" / "routines.js"
KEYS = ("id", "name", "group", "hint", "auto_key", "interval_key")


def _fallback_entries() -> list[dict[str, str | None]]:
    text = ROUTINES_JS.read_text(encoding="utf-8")
    block = re.search(r"const FALLBACK_CATALOG = \[(.*?)\n\];", text, re.S)
    assert block, "FALLBACK_CATALOG literal not found in routines.js"
    entries = []
    for line in re.findall(r"\{[^{}]*\}", block.group(1)):
        pairs = re.findall(r'(\w+):\s*(?:"((?:[^"\\]|\\.)*)"|(null))', line)
        entries.append({key: (None if null else value) for key, value, null in pairs})
    return entries


def test_fallback_catalog_is_not_empty():
    assert len(_fallback_entries()) >= 1


def test_every_fallback_entry_matches_the_registry():
    by_id = {entry["id"]: entry for entry in registry.catalog()}
    for fallback in _fallback_entries():
        assert set(KEYS) <= set(fallback), fallback
        live = by_id.get(fallback["id"])
        assert live is not None, f"fallback routine {fallback['id']!r} is not in the registry"
        for key in KEYS:
            assert fallback[key] == live[key], f"{fallback['id']}.{key}: {fallback[key]!r} != {live[key]!r}"
