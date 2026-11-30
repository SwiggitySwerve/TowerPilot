"""Minimal YAML configuration loader/saver with safe defaults and validation."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

from towerpilot.routines import registry
from towerpilot.schema.config import validate_config_pydantic
from towerpilot.storage import atomic_write_text

ROOT = Path(__file__).resolve().parents[1]
CONFIG_PATH = ROOT / "config.yaml"
LEGACY_CONFIG_PATH = ROOT / "backend" / "config.yaml"

VALID_MODES = ("ocr", "timer")
VALID_BACKENDS = ("auto", "mumu", "adb")

DEFAULT_CONFIG: dict[str, Any] = {
    "running": False,
    "mode": "ocr",
    "ad_gems": {
        "enabled": True,
        "timer_interval_sec": 900.0,
    },
    "floating_gems": {
        "enabled": True,
        "timer_interval_sec": 300.0,
    },
    "run_flow": {
        "auto_home": False,
        "auto_battle": False,
        "auto_retry": False,
        "auto_resume": False,
    },
    "run_rules": {
        "profile_name": "",
        "finish_and_stop": False,
        "max_runs": 0,
        "expected_tier": 0,
        "no_start_enabled": False,
        "no_start_from": "23:00",
        "no_start_until": "07:00",
        "freeze_timeout_min": 10,
        "notify_on_death": True,
    },
    "routines": registry.config_defaults(),
    "safety": {
        "battle_only": True,
    },
    "adb": {
        "serial": "127.0.0.1:16384",
        "exe": "",
    },
    "stream": {
        "backend": "auto",
        "fps": 10.0,
        "quality": 80,
        "mumu_install_dir": "",
        "mumu_index": -1,
    },
    "screen": {
        "width": 1080,
        "height": 2560,
    },
}


def deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Return a new dict merging override recursively onto base."""
    out = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def _seed_from_legacy(legacy_path: Path) -> dict[str, Any]:
    """Extract only connection basics if an old backend/config.yaml exists locally."""
    if not legacy_path.is_file():
        return {}
    try:
        raw = yaml.safe_load(legacy_path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    if not isinstance(raw, dict):
        return {}

    seeded: dict[str, Any] = {}
    adb_raw = raw.get("adb")
    adb_exe = adb_raw.get("exe") if isinstance(adb_raw, dict) else ""

    active = raw.get("active_instance")
    instances = raw.get("instances") if isinstance(raw.get("instances"), dict) else {}
    inst = instances.get(active) if active in instances else next(iter(instances.values()), None)
    if isinstance(inst, dict):
        if inst.get("serial"):
            seeded.setdefault("adb", {})["serial"] = str(inst["serial"])
        preview = inst.get("preview") if isinstance(inst.get("preview"), dict) else {}
        mumu = preview.get("mumu") if isinstance(preview.get("mumu"), dict) else {}
        if mumu.get("install_dir"):
            seeded.setdefault("stream", {})["mumu_install_dir"] = str(mumu["install_dir"])
        if isinstance(mumu.get("index"), int) and not isinstance(mumu.get("index"), bool):
            seeded.setdefault("stream", {})["mumu_index"] = mumu["index"]
    if adb_exe:
        seeded.setdefault("adb", {})["exe"] = str(adb_exe)

    screen = raw.get("screen") if isinstance(raw.get("screen"), dict) else {}
    if (
        isinstance(screen.get("width"), int)
        and not isinstance(screen.get("width"), bool)
        and isinstance(screen.get("height"), int)
        and not isinstance(screen.get("height"), bool)
    ):
        seeded["screen"] = {"width": screen["width"], "height": screen["height"]}
    return seeded


def validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize into the minimal schema; raise ValueError on invalid fields."""
    return validate_config_pydantic(cfg)


def load_config(path: Path = CONFIG_PATH, *, legacy_path: Path = LEGACY_CONFIG_PATH) -> dict[str, Any]:
    """Load config.yaml (seeding from legacy backend/config.yaml if present)."""
    if path.is_file():
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(raw, dict):
            raise ValueError(f"{path} must contain a YAML mapping")
        return validate_config(raw)
    seeded = _seed_from_legacy(legacy_path)
    cfg = validate_config(seeded)
    try:
        save_config(cfg, path)
    except OSError:
        pass
    return cfg


def save_config(cfg: dict[str, Any], path: Path = CONFIG_PATH) -> dict[str, Any]:
    """Validate and atomically save config.yaml."""
    normalized = validate_config(cfg)
    text = yaml.safe_dump(normalized, sort_keys=False, default_flow_style=False)
    atomic_write_text(path, text, prefix=".config_")
    return normalized
