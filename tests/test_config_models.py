"""The pydantic config implementation (towerpilot.schema.config) must equal the frozen legacy validator.

Same tables as tests/test_config_contract.py, plus a derandomised hypothesis differential test over
config-like dicts. The legacy oracle below is the pre-switch hand-written validator, copied verbatim and never edited.
"""
from __future__ import annotations

import copy
import math
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, seed, settings
from hypothesis import strategies as st

from towerpilot import config
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.schema import config as schema_config
from towerpilot.schema.config import MODELS, validate_config_pydantic

from tests.test_config_contract import CASES_FIRST_ERROR, CASES_OK, CASES_REJECT


# --- frozen legacy oracle: the hand-written validator exactly as it was before the pydantic switch ---

VALID_MODES = ("ocr", "timer")
VALID_BACKENDS = ("auto", "mumu", "adb")

_LEGACY_DEFAULTS: dict[str, Any] = {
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
    "routines": {
        "auto_sync_history": False,
        "auto_claim_daily": False,
        "auto_claim_guild": False,
        "auto_claim_event": False,
        "auto_claim_store": False,
        "history_interval_min": 60,
        "daily_interval_min": 30,
        "guild_interval_min": 60,
        "event_interval_min": 30,
        "store_interval_min": 60,
    },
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


def _require_bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a boolean")
    return value


def _require_number(value: Any, name: str, lo: float, hi: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    num = float(value)
    if not math.isfinite(num) or not (lo <= num <= hi):
        raise ValueError(f"{name} must be between {lo:g} and {hi:g}")
    return num


def _require_int(value: Any, name: str, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not (lo <= value <= hi):
        raise ValueError(f"{name} must be between {lo} and {hi}")
    return value


def _section(raw: dict[str, Any], key: str) -> dict[str, Any]:
    val = raw.get(key)
    if val is None:
        return {}
    if not isinstance(val, dict):
        raise ValueError(f"{key} must be a mapping")
    return val


def legacy_validate_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Validate and normalize into the minimal schema; raise ValueError on invalid fields."""
    if not isinstance(cfg, dict):
        raise ValueError("config must be a mapping")

    mode = cfg.get("mode", _LEGACY_DEFAULTS["mode"])
    if not isinstance(mode, str) or mode not in VALID_MODES:
        raise ValueError(f"mode must be one of {VALID_MODES}")

    ad_raw = _section(cfg, "ad_gems")
    fg_raw = _section(cfg, "floating_gems")
    flow_raw = _section(cfg, "run_flow")
    rules_raw = _section(cfg, "run_rules")
    routines_raw = _section(cfg, "routines")
    safety_raw = _section(cfg, "safety")
    adb_raw = _section(cfg, "adb")
    stream_raw = _section(cfg, "stream")
    screen_raw = _section(cfg, "screen")

    backend = stream_raw.get("backend", _LEGACY_DEFAULTS["stream"]["backend"])
    if not isinstance(backend, str) or backend.lower() not in VALID_BACKENDS:
        raise ValueError(f"stream.backend must be one of {VALID_BACKENDS}")

    from towerpilot.run_rules import valid_hhmm

    profile_raw = rules_raw.get("profile_name", _LEGACY_DEFAULTS["run_rules"]["profile_name"])
    if not isinstance(profile_raw, str):
        raise ValueError("run_rules.profile_name must be a string")
    profile_name = profile_raw.strip()
    if len(profile_name) > 40:
        raise ValueError("run_rules.profile_name must be at most 40 characters")

    no_start_from = str(
        rules_raw.get("no_start_from", _LEGACY_DEFAULTS["run_rules"]["no_start_from"])
    ).strip()
    no_start_until = str(
        rules_raw.get("no_start_until", _LEGACY_DEFAULTS["run_rules"]["no_start_until"])
    ).strip()
    if not valid_hhmm(no_start_from):
        raise ValueError("run_rules.no_start_from must be HH:MM (00:00-23:59)")
    if not valid_hhmm(no_start_until):
        raise ValueError("run_rules.no_start_until must be HH:MM (00:00-23:59)")

    return {
        "running": _require_bool(cfg.get("running", _LEGACY_DEFAULTS["running"]), "running"),
        "mode": mode,
        "ad_gems": {
            "enabled": _require_bool(ad_raw.get("enabled", _LEGACY_DEFAULTS["ad_gems"]["enabled"]), "ad_gems.enabled"),
            "timer_interval_sec": _require_number(
                ad_raw.get("timer_interval_sec", _LEGACY_DEFAULTS["ad_gems"]["timer_interval_sec"]),
                "ad_gems.timer_interval_sec",
                5.0,
                86400.0,
            ),
        },
        "floating_gems": {
            "enabled": _require_bool(
                fg_raw.get("enabled", _LEGACY_DEFAULTS["floating_gems"]["enabled"]),
                "floating_gems.enabled",
            ),
            "timer_interval_sec": _require_number(
                fg_raw.get("timer_interval_sec", _LEGACY_DEFAULTS["floating_gems"]["timer_interval_sec"]),
                "floating_gems.timer_interval_sec",
                5.0,
                86400.0,
            ),
        },
        "run_flow": {
            "auto_home": _require_bool(
                flow_raw.get("auto_home", _LEGACY_DEFAULTS["run_flow"]["auto_home"]),
                "run_flow.auto_home",
            ),
            "auto_battle": _require_bool(
                flow_raw.get("auto_battle", _LEGACY_DEFAULTS["run_flow"]["auto_battle"]),
                "run_flow.auto_battle",
            ),
            "auto_retry": _require_bool(
                flow_raw.get("auto_retry", _LEGACY_DEFAULTS["run_flow"]["auto_retry"]),
                "run_flow.auto_retry",
            ),
            "auto_resume": _require_bool(
                flow_raw.get("auto_resume", _LEGACY_DEFAULTS["run_flow"]["auto_resume"]),
                "run_flow.auto_resume",
            ),
        },
        "run_rules": {
            "profile_name": profile_name,
            "finish_and_stop": _require_bool(
                rules_raw.get("finish_and_stop", _LEGACY_DEFAULTS["run_rules"]["finish_and_stop"]),
                "run_rules.finish_and_stop",
            ),
            "max_runs": _require_int(
                rules_raw.get("max_runs", _LEGACY_DEFAULTS["run_rules"]["max_runs"]),
                "run_rules.max_runs",
                0,
                9999,
            ),
            "expected_tier": _require_int(
                rules_raw.get("expected_tier", _LEGACY_DEFAULTS["run_rules"]["expected_tier"]),
                "run_rules.expected_tier",
                0,
                24,
            ),
            "no_start_enabled": _require_bool(
                rules_raw.get("no_start_enabled", _LEGACY_DEFAULTS["run_rules"]["no_start_enabled"]),
                "run_rules.no_start_enabled",
            ),
            "no_start_from": no_start_from,
            "no_start_until": no_start_until,
            "freeze_timeout_min": _require_int(
                rules_raw.get("freeze_timeout_min", _LEGACY_DEFAULTS["run_rules"]["freeze_timeout_min"]),
                "run_rules.freeze_timeout_min",
                0,
                180,
            ),
            "notify_on_death": _require_bool(
                rules_raw.get("notify_on_death", _LEGACY_DEFAULTS["run_rules"]["notify_on_death"]),
                "run_rules.notify_on_death",
            ),
        },
        "routines": {
            "auto_sync_history": _require_bool(
                routines_raw.get("auto_sync_history", _LEGACY_DEFAULTS["routines"]["auto_sync_history"]),
                "routines.auto_sync_history",
            ),
            "auto_claim_daily": _require_bool(
                routines_raw.get("auto_claim_daily", _LEGACY_DEFAULTS["routines"]["auto_claim_daily"]),
                "routines.auto_claim_daily",
            ),
            "auto_claim_guild": _require_bool(
                routines_raw.get("auto_claim_guild", _LEGACY_DEFAULTS["routines"]["auto_claim_guild"]),
                "routines.auto_claim_guild",
            ),
            "auto_claim_event": _require_bool(
                routines_raw.get("auto_claim_event", _LEGACY_DEFAULTS["routines"]["auto_claim_event"]),
                "routines.auto_claim_event",
            ),
            "auto_claim_store": _require_bool(
                routines_raw.get("auto_claim_store", _LEGACY_DEFAULTS["routines"]["auto_claim_store"]),
                "routines.auto_claim_store",
            ),
            "history_interval_min": _require_int(
                routines_raw.get("history_interval_min", _LEGACY_DEFAULTS["routines"]["history_interval_min"]),
                "routines.history_interval_min",
                5,
                1440,
            ),
            "daily_interval_min": _require_int(
                routines_raw.get("daily_interval_min", _LEGACY_DEFAULTS["routines"]["daily_interval_min"]),
                "routines.daily_interval_min",
                5,
                1440,
            ),
            "guild_interval_min": _require_int(
                routines_raw.get("guild_interval_min", _LEGACY_DEFAULTS["routines"]["guild_interval_min"]),
                "routines.guild_interval_min",
                5,
                1440,
            ),
            "event_interval_min": _require_int(
                routines_raw.get("event_interval_min", _LEGACY_DEFAULTS["routines"]["event_interval_min"]),
                "routines.event_interval_min",
                5,
                1440,
            ),
            "store_interval_min": _require_int(
                routines_raw.get("store_interval_min", _LEGACY_DEFAULTS["routines"]["store_interval_min"]),
                "routines.store_interval_min",
                5,
                1440,
            ),
        },
        "safety": {
            "battle_only": _require_bool(
                safety_raw.get("battle_only", _LEGACY_DEFAULTS["safety"]["battle_only"]),
                "safety.battle_only",
            ),
        },
        "adb": {
            "serial": str(adb_raw.get("serial", _LEGACY_DEFAULTS["adb"]["serial"])).strip(),
            "exe": str(adb_raw.get("exe", _LEGACY_DEFAULTS["adb"]["exe"])).strip(),
        },
        "stream": {
            "backend": backend.lower(),
            "fps": _require_number(
                stream_raw.get("fps", _LEGACY_DEFAULTS["stream"]["fps"]),
                "stream.fps",
                0.5,
                30.0,
            ),
            "quality": _require_int(
                stream_raw.get("quality", _LEGACY_DEFAULTS["stream"]["quality"]),
                "stream.quality",
                30,
                95,
            ),
            "mumu_install_dir": str(
                stream_raw.get("mumu_install_dir", _LEGACY_DEFAULTS["stream"]["mumu_install_dir"])
            ).strip(),
            "mumu_index": _require_int(
                stream_raw.get("mumu_index", _LEGACY_DEFAULTS["stream"]["mumu_index"]),
                "stream.mumu_index",
                -1,
                1024,
            ),
        },
        "screen": {
            "width": _require_int(
                screen_raw.get("width", _LEGACY_DEFAULTS["screen"]["width"]),
                "screen.width",
                200,
                8192,
            ),
            "height": _require_int(
                screen_raw.get("height", _LEGACY_DEFAULTS["screen"]["height"]),
                "screen.height",
                200,
                8192,
            ),
        },
    }


def _id(case: tuple) -> str:
    return case[0]


@pytest.mark.parametrize("case", CASES_OK, ids=_id)
def test_contract_accepts_with_exact_output(case):
    _, raw, expected = case
    raw_copy = copy.deepcopy(raw)
    out = validate_config_pydantic(raw)
    assert out == expected
    assert list(out) == list(expected)
    assert raw == raw_copy, "validator must not mutate its input"


@pytest.mark.parametrize("case", CASES_REJECT + CASES_FIRST_ERROR, ids=_id)
def test_contract_rejects_with_exact_message(case):
    _, raw, message = case
    with pytest.raises(ValueError) as exc:
        validate_config_pydantic(raw)
    assert type(exc.value) is ValueError
    assert str(exc.value) == message


def test_defaults_equal_default_config_and_key_order():
    out = validate_config_pydantic({})
    assert out == DEFAULT_CONFIG
    for section in DEFAULT_CONFIG:
        if isinstance(DEFAULT_CONFIG[section], dict):
            assert list(out[section]) == list(DEFAULT_CONFIG[section])
    assert list(out) == list(DEFAULT_CONFIG)


def test_output_types_match_legacy():
    raw = {"ad_gems": {"timer_interval_sec": 120}, "stream": {"fps": 5}}
    out = validate_config_pydantic(raw)
    assert type(out["ad_gems"]["timer_interval_sec"]) is float
    assert type(out["stream"]["fps"]) is float
    assert type(out["stream"]["quality"]) is int
    assert type(out["running"]) is bool


def test_no_tapper_safety_keys_in_any_model():
    forbidden = {"allow_taps", "dry_run", "jitter_px", "press_ms", "max_taps_per_sec"}

    def walk(model: Any, seen: set) -> None:
        if model in seen:
            return
        seen.add(model)
        assert not (forbidden & set(model.model_fields)), model.__name__
        for info in model.model_fields.values():
            ann = info.annotation
            if isinstance(ann, type) and hasattr(ann, "model_fields"):
                walk(ann, seen)

    seen: set = set()
    for model in MODELS:
        walk(model, seen)
    assert set(schema_config.SafetyModel.model_fields) == {"battle_only"}
    assert schema_config.SafetyModel().battle_only is True


# --- differential test against the legacy validator ---------------------------------

_LEAF_PATHS: list[tuple[str, ...]] = []


def _collect(d: dict, prefix: tuple[str, ...] = ()) -> None:
    for k, v in d.items():
        if isinstance(v, dict):
            _collect(v, prefix + (k,))
        else:
            _LEAF_PATHS.append(prefix + (k,))


_collect(DEFAULT_CONFIG)

_scalars = st.one_of(
    st.none(),
    st.booleans(),
    st.integers(min_value=-5000, max_value=10000),
    st.floats(allow_nan=True, allow_infinity=True, width=32),
    st.sampled_from([0, 1, 5, 24, 30, 95, 180, 200, 1024, 1440, 8192, 9999, 0.5, 5.0, 30.0, 86400, -1]),
    st.sampled_from(["", " ", "ocr", "timer", "OCR", "auto", "MuMu", "ADB", "scrcpy", "yes", "10", "07:00", " 9:00 ", "23:59", "24:00", "07:60"]),
    st.text(max_size=45),
    st.lists(st.integers(), max_size=2),
    st.just({}),
)

_extra_keys = st.dictionaries(
    st.sampled_from(["bogus", "allow_taps", "dry_run", "jitter_px", "mode2", "extra"]),
    _scalars,
    max_size=3,
)


@st.composite
def _config_like(draw: st.DrawFn) -> Any:
    top = draw(st.integers(min_value=0, max_value=40))
    if top == 0:
        return draw(_scalars)  # non-mapping top level
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    # drop random keys and sections so defaults fill in
    for key in list(cfg):
        if draw(st.integers(0, 4)) == 0:
            del cfg[key]
    for path in draw(st.lists(st.sampled_from(_LEAF_PATHS), max_size=6)):
        node: Any = cfg
        for part in path[:-1]:
            node = node.get(part)
            if not isinstance(node, dict):
                break
        else:
            if draw(st.booleans()):
                node.pop(path[-1], None)
            else:
                node[path[-1]] = draw(_scalars)
    for key in draw(st.lists(st.sampled_from(list(DEFAULT_CONFIG)), max_size=2)):
        cfg[key] = draw(_scalars)  # may break sections (non-dict) or top-level scalars
    cfg.update(draw(_extra_keys))
    for key in list(cfg):
        if isinstance(cfg[key], dict) and draw(st.integers(0, 6)) == 0:
            cfg[key].update(draw(_extra_keys))
    return cfg


def _run(fn, raw):
    try:
        return "ok", fn(copy.deepcopy(raw))
    except ValueError as exc:
        return "err", (type(exc), str(exc))


def _same(a: Any, b: Any) -> bool:
    """Equality that also pins Python types and treats NaN-free output exactly."""
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return list(a) == list(b) and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, float) and math.isnan(a):
        return math.isnan(b)
    return a == b


DIFFERENTIAL_EXAMPLES = 3000
# The examples run as chunks with their own fixed seeds, so xdist spreads them over workers. Each chunk needs a
# distinct seed: derandomize would give every chunk the same examples. Two chunks in one worker can draw slightly
# different examples than each alone (the module-level strategies keep state), so a failure is reproduced from the
# blob Hypothesis prints, not by rerunning the chunk.
DIFFERENTIAL_CHUNKS = 6


def _differential_matches_legacy(raw):
    legacy = _run(legacy_validate_config, raw)
    new = _run(validate_config_pydantic, raw)
    assert legacy[0] == new[0]
    if legacy[0] == "err":
        assert legacy[1] == new[1]
    else:
        assert _same(legacy[1], new[1])
        legacy_yaml = yaml.safe_dump(legacy[1], sort_keys=False, default_flow_style=False)
        new_yaml = yaml.safe_dump(new[1], sort_keys=False, default_flow_style=False)
        assert legacy_yaml.encode("utf-8") == new_yaml.encode("utf-8")


for _chunk in range(DIFFERENTIAL_CHUNKS):
    globals()[f"test_differential_matches_legacy_{_chunk}"] = seed(_chunk)(
        settings(
            max_examples=DIFFERENTIAL_EXAMPLES // DIFFERENTIAL_CHUNKS,
            deadline=None,
            suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
        )(given(_config_like())(_differential_matches_legacy))
    )


def test_yaml_bytes_identical_for_contract_cases():
    for _, raw, _expected in CASES_OK:
        a = yaml.safe_dump(legacy_validate_config(copy.deepcopy(raw)), sort_keys=False, default_flow_style=False)
        b = yaml.safe_dump(validate_config_pydantic(copy.deepcopy(raw)), sort_keys=False, default_flow_style=False)
        assert a.encode("utf-8") == b.encode("utf-8")


# --- wiring: config.py runs on the pydantic models and the registry ---------------------


def test_validate_config_delegates_to_pydantic():
    assert config.validate_config is not legacy_validate_config
    raw = {"routines": {"auto_claim_daily": True, "daily_interval_min": 45}}
    assert config.validate_config(copy.deepcopy(raw)) == validate_config_pydantic(copy.deepcopy(raw))


def test_default_routines_come_from_registry_and_match_legacy_literal():
    from towerpilot.routines import registry

    assert config.DEFAULT_CONFIG["routines"] == registry.config_defaults()
    assert list(config.DEFAULT_CONFIG["routines"]) == list(_LEGACY_DEFAULTS["routines"])
    assert config.DEFAULT_CONFIG == _LEGACY_DEFAULTS


def test_example_yaml_loads_and_routines_equal_defaults(tmp_path):
    from pathlib import Path

    example = Path(__file__).resolve().parents[1] / "config.example.yaml"
    target = tmp_path / "config.yaml"
    target.write_text(example.read_text(encoding="utf-8"), encoding="utf-8")
    assert "routines" in yaml.safe_load(example.read_text(encoding="utf-8"))
    loaded = config.load_config(target, legacy_path=tmp_path / "none.yaml")
    assert loaded["routines"] == DEFAULT_CONFIG["routines"]
    assert loaded == DEFAULT_CONFIG


def test_importing_config_does_not_import_battle_menu_or_collector():
    import os
    import subprocess
    import sys
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    code = (
        "import sys, towerpilot.config;"
        "bad = [m for m in ('towerpilot.battle_menu', 'towerpilot.collector') if m in sys.modules];"
        "print(bad); raise SystemExit(1 if bad else 0)"
    )
    env = {**os.environ, "PYTHONPATH": str(root)}
    res = subprocess.run([sys.executable, "-c", code], cwd=root, env=env, capture_output=True, text=True)
    assert res.returncode == 0, res.stdout + res.stderr
