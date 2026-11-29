"""Scenario payloads for the dashboard UI harness (synthetic, offline, no real account data).

``load("base")`` reads ``tests/ui/scenarios/base/*.json``. Any other name is an overlay,
``tests/ui/scenarios/overlays/<name>.json``: a small object ``{status?, profiles?, metrics?, runs?, account?, wiki?,
routes?}`` deep-merged over base (dicts merge, lists and scalars replace), so a later status-key change edits base only.
``routes`` maps an API path to ``"abort"`` (connection failure, the offline case) or an HTTP status code.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

_ROOT = Path(__file__).parent / "scenarios"
_BASE = _ROOT / "base"
_OVERLAYS = _ROOT / "overlays"
PAYLOADS = ("status", "profiles", "metrics", "runs", "account", "wiki")


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _merge(base: Any, over: Any) -> Any:
    if isinstance(base, dict) and isinstance(over, dict):
        merged = {k: copy.deepcopy(v) for k, v in base.items()}
        for key, value in over.items():
            merged[key] = _merge(base[key], value) if key in base else copy.deepcopy(value)
        return merged
    return copy.deepcopy(over)


def names() -> list[str]:
    overlays = sorted(p.stem for p in _OVERLAYS.glob("*.json")) if _OVERLAYS.is_dir() else []
    return ["base", *overlays]


def load(name: str = "base") -> dict[str, Any]:
    """The six payloads plus ``routes`` (empty unless an overlay sets it), as fresh copies."""
    scenario: dict[str, Any] = {key: _read(_BASE / f"{key}.json") for key in PAYLOADS}
    scenario["routes"] = {}
    if name != "base":
        path = _OVERLAYS / f"{name}.json"
        if not path.is_file():
            raise KeyError(f"unknown scenario {name!r}; known: {names()}")
        scenario = _merge(scenario, _read(path))
    return scenario
