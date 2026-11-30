"""Characterization of towerpilot.config validation and file behaviour.

The tables CASES_OK / CASES_REJECT are module-level data. Each test runs them
against every validator in VALIDATORS, so the same tables can be pointed at a
different implementation by adding it there (or by importing the tables).

Reject branch count (each is a row group below):
  top-level not a mapping (1), mode (1), section not a mapping (9 sections),
  stream.backend (1), run_rules.profile_name type + length (2),
  no_start_from / no_start_until HH:MM (2), strict bool (15 keys, each with
  wrong-type and bool-vs-str rows), number (3 keys x type/bool/range/non-finite),
  int (11 keys x type/bool/float/range).
"""
from __future__ import annotations

import copy
import math
from pathlib import Path
from typing import Any, Callable

import pytest
import yaml

from towerpilot import config
from towerpilot.config import DEFAULT_CONFIG, deep_merge

Validator = Callable[[dict], dict]

# Implementations under test. Append another validator to run the tables on it.
VALIDATORS: list[Validator] = [config.validate_config]


def _set(path: str, value: Any) -> dict:
    """Build a nested override dict from a dotted path."""
    parts = path.split(".")
    out: dict = {parts[-1]: value}
    for p in reversed(parts[:-1]):
        out = {p: out}
    return out


def _expected(path: str, value: Any) -> dict:
    return deep_merge(DEFAULT_CONFIG, _set(path, value))


# --- accepted values: (id, input, exact normalised output) ----------------------

_OK_LEAVES: list[tuple[str, Any, Any]] = [
    # (dotted key, input value, normalised value)
    ("running", True, True),
    ("mode", "timer", "timer"),
    ("ad_gems.enabled", False, False),
    ("ad_gems.timer_interval_sec", 120, 120.0),
    ("floating_gems.enabled", False, False),
    ("floating_gems.timer_interval_sec", 86400, 86400.0),
    ("run_flow.auto_home", True, True),
    ("run_flow.auto_battle", True, True),
    ("run_flow.auto_retry", True, True),
    ("run_flow.auto_resume", True, True),
    ("run_rules.profile_name", "  Farm  ", "Farm"),
    ("run_rules.finish_and_stop", True, True),
    ("run_rules.max_runs", 9999, 9999),
    ("run_rules.expected_tier", 24, 24),
    ("run_rules.no_start_enabled", True, True),
    ("run_rules.no_start_from", " 22:30 ", "22:30"),
    ("run_rules.no_start_until", "06:05", "06:05"),
    ("run_rules.freeze_timeout_min", 180, 180),
    ("run_rules.notify_on_death", False, False),
    ("routines.auto_sync_history", True, True),
    ("routines.auto_claim_daily", True, True),
    ("routines.auto_claim_guild", True, True),
    ("routines.auto_claim_event", True, True),
    ("routines.history_interval_min", 5, 5),
    ("routines.daily_interval_min", 1440, 1440),
    ("routines.guild_interval_min", 15, 15),
    ("routines.event_interval_min", 90, 90),
    ("routines.auto_dry_run_probe", True, True),
    ("routines.dry_run_probe_interval_min", 90, 90),
    ("safety.battle_only", False, False),
    ("adb.serial", "  emulator-5554 ", "emulator-5554"),
    ("adb.exe", " C:\\adb\\adb.exe ", "C:\\adb\\adb.exe"),
    ("stream.backend", "MuMu", "mumu"),
    ("stream.fps", 30, 30.0),
    ("stream.quality", 95, 95),
    ("stream.mumu_install_dir", " C:\\MuMu ", "C:\\MuMu"),
    ("stream.mumu_index", 1024, 1024),
    ("screen.width", 720, 720),
    ("screen.height", 8192, 8192),
]

CASES_OK: list[tuple[str, Any, dict]] = [
    (f"leaf:{key}", _set(key, raw), _expected(key, norm)) for key, raw, norm in _OK_LEAVES
] + [
    ("empty-dict-gives-defaults", {}, copy.deepcopy(DEFAULT_CONFIG)),
    ("defaults-roundtrip", copy.deepcopy(DEFAULT_CONFIG), copy.deepcopy(DEFAULT_CONFIG)),
    ("none-section-is-empty", {"ad_gems": None, "stream": None}, copy.deepcopy(DEFAULT_CONFIG)),
    ("backend-uppercase-lowercased", {"stream": {"backend": "ADB"}}, _expected("stream.backend", "adb")),
    ("int-for-number-becomes-float", {"stream": {"fps": 5}}, _expected("stream.fps", 5.0)),
    ("number-lower-bound", {"stream": {"fps": 0.5}}, _expected("stream.fps", 0.5)),
    ("mumu-index-lower-bound", {"stream": {"mumu_index": -1}}, copy.deepcopy(DEFAULT_CONFIG)),
    # str() coercion of non-string adb / stream strings is current behaviour
    ("adb-serial-coerced-with-str", {"adb": {"serial": 5555}}, _expected("adb.serial", "5555")),
    ("adb-exe-none-becomes-None-string", {"adb": {"exe": None}}, _expected("adb.exe", "None")),
    # unknown keys dropped silently, top level and nested
    (
        "unknown-keys-dropped",
        {
            "bogus": 1,
            "mode": "timer",
            "ad_gems": {"mode": "both", "enabled": False, "extra": [1]},
            "safety": {"allow_taps": False, "dry_run": True, "battle_only": True},
            "adb": {"serial": "x", "nope": 1},
        },
        deep_merge(
            DEFAULT_CONFIG,
            {"mode": "timer", "ad_gems": {"enabled": False}, "adb": {"serial": "x"}},
        ),
    ),
    # partial sections take defaults for the rest
    (
        "partial-section-fills-defaults",
        {"run_rules": {"max_runs": 3}},
        _expected("run_rules.max_runs", 3),
    ),
]


# --- rejected values: (id, input, exact ValueError text) ------------------------

_BOOL_KEYS = [
    "running",
    "ad_gems.enabled",
    "floating_gems.enabled",
    "run_flow.auto_home",
    "run_flow.auto_battle",
    "run_flow.auto_retry",
    "run_flow.auto_resume",
    "run_rules.finish_and_stop",
    "run_rules.no_start_enabled",
    "run_rules.notify_on_death",
    "routines.auto_sync_history",
    "routines.auto_claim_daily",
    "routines.auto_claim_guild",
    "routines.auto_claim_event",
    "routines.auto_dry_run_probe",
    "safety.battle_only",
]
_NUMBER_KEYS = [
    ("ad_gems.timer_interval_sec", 5.0, 86400.0, "5", "86400"),
    ("floating_gems.timer_interval_sec", 5.0, 86400.0, "5", "86400"),
    ("stream.fps", 0.5, 30.0, "0.5", "30"),
]
_INT_KEYS = [
    ("run_rules.max_runs", 0, 9999),
    ("run_rules.expected_tier", 0, 24),
    ("run_rules.freeze_timeout_min", 0, 180),
    ("routines.history_interval_min", 5, 1440),
    ("routines.daily_interval_min", 5, 1440),
    ("routines.guild_interval_min", 5, 1440),
    ("routines.event_interval_min", 5, 1440),
    ("routines.dry_run_probe_interval_min", 5, 1440),
    ("stream.quality", 30, 95),
    ("stream.mumu_index", -1, 1024),
    ("screen.width", 200, 8192),
    ("screen.height", 200, 8192),
]
_SECTIONS = [
    "ad_gems",
    "floating_gems",
    "run_flow",
    "run_rules",
    "routines",
    "safety",
    "adb",
    "stream",
    "screen",
]

CASES_REJECT: list[tuple[str, Any, str]] = [
    ("top-level-not-mapping-list", [], "config must be a mapping"),
    ("top-level-not-mapping-str", "mode: ocr", "config must be a mapping"),
    ("top-level-not-mapping-none", None, "config must be a mapping"),
    ("mode-invalid", {"mode": "both"}, "mode must be one of ('ocr', 'timer')"),
    ("mode-not-string", {"mode": 1}, "mode must be one of ('ocr', 'timer')"),
    ("mode-wrong-case", {"mode": "OCR"}, "mode must be one of ('ocr', 'timer')"),
    ("backend-invalid", {"stream": {"backend": "scrcpy"}}, "stream.backend must be one of ('auto', 'mumu', 'adb')"),
    ("backend-not-string", {"stream": {"backend": 3}}, "stream.backend must be one of ('auto', 'mumu', 'adb')"),
    ("profile-name-not-string", {"run_rules": {"profile_name": 5}}, "run_rules.profile_name must be a string"),
    (
        "profile-name-too-long",
        {"run_rules": {"profile_name": "x" * 41}},
        "run_rules.profile_name must be at most 40 characters",
    ),
    (
        "no-start-from-bad",
        {"run_rules": {"no_start_from": "24:00"}},
        "run_rules.no_start_from must be HH:MM (00:00-23:59)",
    ),
    (
        "no-start-from-not-hhmm",
        {"run_rules": {"no_start_from": "9:00"}},
        "run_rules.no_start_from must be HH:MM (00:00-23:59)",
    ),
    (
        "no-start-from-int-coerced-then-invalid",
        {"run_rules": {"no_start_from": 2300}},
        "run_rules.no_start_from must be HH:MM (00:00-23:59)",
    ),
    (
        "no-start-until-bad-minutes",
        {"run_rules": {"no_start_until": "07:60"}},
        "run_rules.no_start_until must be HH:MM (00:00-23:59)",
    ),
    (
        "no-start-until-empty",
        {"run_rules": {"no_start_until": ""}},
        "run_rules.no_start_until must be HH:MM (00:00-23:59)",
    ),
]
for _sec in _SECTIONS:
    CASES_REJECT.append((f"section-not-mapping:{_sec}", {_sec: 5}, f"{_sec} must be a mapping"))
    CASES_REJECT.append((f"section-list:{_sec}", {_sec: []}, f"{_sec} must be a mapping"))
for _k in _BOOL_KEYS:
    CASES_REJECT.append((f"bool-str:{_k}", _set(_k, "yes"), f"{_k} must be a boolean"))
    CASES_REJECT.append((f"bool-int:{_k}", _set(_k, 1), f"{_k} must be a boolean"))
    CASES_REJECT.append((f"bool-none:{_k}", _set(_k, None), f"{_k} must be a boolean"))
for _k, _lo, _hi, _los, _his in _NUMBER_KEYS:
    _range = f"{_k} must be between {_los} and {_his}"
    CASES_REJECT.append((f"number-str:{_k}", _set(_k, "10"), f"{_k} must be a number"))
    CASES_REJECT.append((f"number-bool:{_k}", _set(_k, True), f"{_k} must be a number"))
    CASES_REJECT.append((f"number-none:{_k}", _set(_k, None), f"{_k} must be a number"))
    CASES_REJECT.append((f"number-below:{_k}", _set(_k, _lo - 0.1), _range))
    CASES_REJECT.append((f"number-above:{_k}", _set(_k, _hi + 1), _range))
    CASES_REJECT.append((f"number-nan:{_k}", _set(_k, math.nan), _range))
    CASES_REJECT.append((f"number-inf:{_k}", _set(_k, math.inf), _range))
    CASES_REJECT.append((f"number-neg-inf:{_k}", _set(_k, -math.inf), _range))
for _k, _lo, _hi in _INT_KEYS:
    _range = f"{_k} must be between {_lo} and {_hi}"
    CASES_REJECT.append((f"int-str:{_k}", _set(_k, "10"), f"{_k} must be an integer"))
    CASES_REJECT.append((f"int-bool:{_k}", _set(_k, True), f"{_k} must be an integer"))
    CASES_REJECT.append((f"int-float:{_k}", _set(_k, 10.0), f"{_k} must be an integer"))
    CASES_REJECT.append((f"int-none:{_k}", _set(_k, None), f"{_k} must be an integer"))
    CASES_REJECT.append((f"int-below:{_k}", _set(_k, _lo - 1), _range))
    CASES_REJECT.append((f"int-above:{_k}", _set(_k, _hi + 1), _range))


# Inputs with two bad keys: the error raised is the first one current code reaches.
# Order: top-level shape, mode, section shapes (listed order), stream.backend,
# profile_name type, profile_name length, no_start_from, no_start_until, then the
# normalised dict in field order (running, ad_gems, floating_gems, run_flow,
# run_rules, routines, safety, stream, screen).
CASES_FIRST_ERROR: list[tuple[str, Any, str]] = [
    ("mode-before-section", {"mode": "x", "ad_gems": 5}, "mode must be one of ('ocr', 'timer')"),
    ("mode-before-running", {"mode": "x", "running": "y"}, "mode must be one of ('ocr', 'timer')"),
    (
        "section-shape-before-backend",
        {"stream": {"backend": "zzz"}, "screen": 5},
        "screen must be a mapping",
    ),
    (
        "section-shape-order-ad-gems-first",
        {"screen": 5, "ad_gems": 5},
        "ad_gems must be a mapping",
    ),
    (
        "backend-before-running",
        {"running": "y", "stream": {"backend": "zzz"}},
        "stream.backend must be one of ('auto', 'mumu', 'adb')",
    ),
    (
        "backend-before-profile",
        {"run_rules": {"profile_name": 5}, "stream": {"backend": "zzz"}},
        "stream.backend must be one of ('auto', 'mumu', 'adb')",
    ),
    (
        "profile-type-before-hhmm",
        {"run_rules": {"profile_name": 5, "no_start_from": "bad"}},
        "run_rules.profile_name must be a string",
    ),
    (
        "profile-length-before-hhmm",
        {"run_rules": {"profile_name": "x" * 41, "no_start_from": "bad"}},
        "run_rules.profile_name must be at most 40 characters",
    ),
    (
        "hhmm-from-before-until",
        {"run_rules": {"no_start_until": "bad", "no_start_from": "bad"}},
        "run_rules.no_start_from must be HH:MM (00:00-23:59)",
    ),
    (
        "hhmm-before-running",
        {"running": "y", "run_rules": {"no_start_until": "bad"}},
        "run_rules.no_start_until must be HH:MM (00:00-23:59)",
    ),
    (
        "running-before-ad-gems",
        {"ad_gems": {"enabled": "y"}, "running": "y"},
        "running must be a boolean",
    ),
    (
        "ad-enabled-before-ad-timer",
        {"ad_gems": {"timer_interval_sec": 1, "enabled": "y"}},
        "ad_gems.enabled must be a boolean",
    ),
    (
        "ad-gems-before-floating-gems",
        {"floating_gems": {"enabled": "y"}, "ad_gems": {"timer_interval_sec": 1}},
        "ad_gems.timer_interval_sec must be between 5 and 86400",
    ),
    (
        "floating-before-run-flow",
        {"run_flow": {"auto_home": "y"}, "floating_gems": {"enabled": "y"}},
        "floating_gems.enabled must be a boolean",
    ),
    (
        "run-flow-before-run-rules",
        {"run_rules": {"max_runs": -1}, "run_flow": {"auto_resume": "y"}},
        "run_flow.auto_resume must be a boolean",
    ),
    (
        "run-rules-before-routines",
        {"routines": {"auto_sync_history": "y"}, "run_rules": {"notify_on_death": "y"}},
        "run_rules.notify_on_death must be a boolean",
    ),
    (
        "run-rules-field-order",
        {"run_rules": {"freeze_timeout_min": 999, "max_runs": -1}},
        "run_rules.max_runs must be between 0 and 9999",
    ),
    (
        "routines-before-safety",
        {"safety": {"battle_only": "y"}, "routines": {"event_interval_min": 1}},
        "routines.event_interval_min must be between 5 and 1440",
    ),
    (
        "safety-before-stream",
        {"stream": {"fps": 99}, "safety": {"battle_only": "y"}},
        "safety.battle_only must be a boolean",
    ),
    (
        "stream-before-screen",
        {"screen": {"width": 1}, "stream": {"mumu_index": 5000}},
        "stream.mumu_index must be between -1 and 1024",
    ),
    (
        "stream-field-order-fps-before-quality",
        {"stream": {"quality": 1, "fps": 99}},
        "stream.fps must be between 0.5 and 30",
    ),
    (
        "screen-width-before-height",
        {"screen": {"height": 1, "width": 1}},
        "screen.width must be between 200 and 8192",
    ),
]


def _id(case: tuple) -> str:
    return case[0]


@pytest.mark.parametrize("validator", VALIDATORS, ids=lambda v: getattr(v, "__module__", "v"))
class TestValidatorTables:
    @pytest.mark.parametrize("case", CASES_OK, ids=_id)
    def test_accepts_with_exact_output(self, validator: Validator, case):
        _, raw, expected = case
        raw_copy = copy.deepcopy(raw)
        assert validator(raw) == expected
        assert raw == raw_copy, "validator must not mutate its input"

    @pytest.mark.parametrize("case", CASES_REJECT + CASES_FIRST_ERROR, ids=_id)
    def test_rejects_with_exact_message(self, validator: Validator, case):
        _, raw, message = case
        with pytest.raises(ValueError) as exc:
            validator(raw)
        assert str(exc.value) == message

    @pytest.mark.parametrize("case", CASES_OK, ids=_id)
    def test_idempotent(self, validator: Validator, case):
        once = validator(copy.deepcopy(case[1]))
        assert validator(copy.deepcopy(once)) == once

    def test_bool_is_not_accepted_as_int_or_number(self, validator: Validator):
        for key, _lo, _hi in _INT_KEYS:
            with pytest.raises(ValueError, match="must be an integer"):
                validator(_set(key, False))
        for key, *_ in _NUMBER_KEYS:
            with pytest.raises(ValueError, match="must be a number"):
                validator(_set(key, False))

    def test_profile_name_is_stripped_and_length_checked_after_strip(self, validator: Validator):
        out = validator({"run_rules": {"profile_name": "  " + "x" * 40 + "  "}})
        assert out["run_rules"]["profile_name"] == "x" * 40

    def test_safety_section_holds_only_battle_only_default_true(self, validator: Validator):
        assert validator({})["safety"] == {"battle_only": True}
        assert validator({"safety": {"battle_only": True, "allow_taps": True}})["safety"] == {"battle_only": True}
        for bad in (0, 1, "false", "true", None, 0.0):
            with pytest.raises(ValueError) as exc:
                validator({"safety": {"battle_only": bad}})
            assert str(exc.value) == "safety.battle_only must be a boolean"

    def test_missing_sections_take_default_config_values(self, validator: Validator):
        assert validator({"mode": "ocr"}) == DEFAULT_CONFIG
        # returned dict is independent of DEFAULT_CONFIG
        out = validator({})
        out["ad_gems"]["enabled"] = False
        assert DEFAULT_CONFIG["ad_gems"]["enabled"] is True


def _leaves(d: dict, prefix: str = "") -> list[str]:
    out: list[str] = []
    for k, v in d.items():
        path = f"{prefix}{k}"
        out.extend(_leaves(v, path + ".") if isinstance(v, dict) else [path])
    return out


def test_every_default_config_key_has_an_accept_case_and_reject_coverage():
    accept_keys = {key for key, _, _ in _OK_LEAVES}
    leaves = set(_leaves(DEFAULT_CONFIG))
    assert leaves == accept_keys
    typed = {k for k in _BOOL_KEYS} | {k for k, *_ in _NUMBER_KEYS} | {k for k, *_ in _INT_KEYS}
    free_form = {
        "mode",
        "run_rules.profile_name",
        "run_rules.no_start_from",
        "run_rules.no_start_until",
        "adb.serial",
        "adb.exe",
        "stream.backend",
        "stream.mumu_install_dir",
    }
    assert leaves == typed | free_form
    assert not (typed & free_form)


def test_default_config_is_itself_valid_and_stable():
    assert config.validate_config(copy.deepcopy(DEFAULT_CONFIG)) == DEFAULT_CONFIG
    assert DEFAULT_CONFIG["safety"] == {"battle_only": True}


def test_example_yaml_validates_to_full_config():
    example = Path(config.ROOT) / "config.example.yaml"
    raw = yaml.safe_load(example.read_text(encoding="utf-8")) or {}
    out = config.validate_config(raw)
    # example holds generic defaults only; every key it sets must normalise to a valid config
    assert set(out) == set(DEFAULT_CONFIG)
    assert out["safety"] == {"battle_only": True}


# --- file behaviour --------------------------------------------------------------


def test_save_then_load_round_trips_and_second_save_is_byte_identical(tmp_path: Path):
    path = tmp_path / "config.yaml"
    cfg = deep_merge(
        DEFAULT_CONFIG,
        {"mode": "timer", "run_rules": {"profile_name": "  Farm "}, "stream": {"fps": 12, "backend": "ADB"}},
    )
    saved = config.save_config(cfg, path)
    first_bytes = path.read_bytes()
    loaded = config.load_config(path, legacy_path=tmp_path / "missing.yaml")
    assert loaded == saved
    assert loaded["run_rules"]["profile_name"] == "Farm"
    assert loaded["stream"] == {**DEFAULT_CONFIG["stream"], "fps": 12.0, "backend": "adb"}
    config.save_config(loaded, path)
    assert path.read_bytes() == first_bytes
    assert not list(tmp_path.glob(".config_*.tmp"))


def test_save_config_rejects_invalid_and_leaves_existing_file(tmp_path: Path):
    path = tmp_path / "config.yaml"
    config.save_config(DEFAULT_CONFIG, path)
    before = path.read_bytes()
    with pytest.raises(ValueError) as exc:
        config.save_config({"mode": "nope"}, path)
    assert str(exc.value) == "mode must be one of ('ocr', 'timer')"
    assert path.read_bytes() == before


def test_load_config_strips_stale_keys(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text(
        "mode: timer\n"
        "bogus_top: 1\n"
        "safety:\n  allow_taps: false\n  dry_run: true\n  battle_only: true\n"
        "ad_gems:\n  mode: both\n  enabled: false\n  timer_interval_sec: 120\n",
        encoding="utf-8",
    )
    cleaned = config.load_config(path, legacy_path=tmp_path / "missing.yaml")
    assert cleaned["mode"] == "timer"
    assert cleaned["ad_gems"] == {"enabled": False, "timer_interval_sec": 120.0}
    assert cleaned["safety"] == {"battle_only": True}
    assert "bogus_top" not in cleaned
    assert set(cleaned) == set(DEFAULT_CONFIG)


def test_load_config_empty_file_gives_defaults(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text("", encoding="utf-8")
    assert config.load_config(path, legacy_path=tmp_path / "missing.yaml") == DEFAULT_CONFIG


def test_load_config_non_mapping_yaml_raises(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        config.load_config(path, legacy_path=tmp_path / "missing.yaml")
    assert str(exc.value) == f"{path} must contain a YAML mapping"


def test_load_config_without_file_writes_defaults(tmp_path: Path):
    path = tmp_path / "config.yaml"
    out = config.load_config(path, legacy_path=tmp_path / "missing.yaml")
    assert out == DEFAULT_CONFIG
    assert yaml.safe_load(path.read_text(encoding="utf-8")) == DEFAULT_CONFIG


def test_load_config_rejects_non_bool_battle_only_from_file(tmp_path: Path):
    path = tmp_path / "config.yaml"
    path.write_text("safety:\n  battle_only: 'false'\n", encoding="utf-8")
    with pytest.raises(ValueError) as exc:
        config.load_config(path, legacy_path=tmp_path / "missing.yaml")
    assert str(exc.value) == "safety.battle_only must be a boolean"
