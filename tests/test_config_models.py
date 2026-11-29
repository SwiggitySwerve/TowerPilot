"""The pydantic config implementation (towerpilot.schema.config) must equal the legacy validator.

Same tables as tests/test_config_contract.py, plus a derandomised hypothesis differential test over
config-like dicts. Nothing imports towerpilot.schema.config except this file.
"""
from __future__ import annotations

import copy
import math
from typing import Any

import pytest
import yaml
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from towerpilot import config
from towerpilot.config import DEFAULT_CONFIG
from towerpilot.schema import config as schema_config
from towerpilot.schema.config import MODELS, validate_config_pydantic

from tests.test_config_contract import CASES_FIRST_ERROR, CASES_OK, CASES_REJECT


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


@settings(
    max_examples=DIFFERENTIAL_EXAMPLES,
    derandomize=True,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(_config_like())
def test_differential_matches_legacy(raw):
    legacy = _run(config.validate_config, raw)
    new = _run(validate_config_pydantic, raw)
    assert legacy[0] == new[0]
    if legacy[0] == "err":
        assert legacy[1] == new[1]
    else:
        assert _same(legacy[1], new[1])
        legacy_yaml = yaml.safe_dump(legacy[1], sort_keys=False, default_flow_style=False)
        new_yaml = yaml.safe_dump(new[1], sort_keys=False, default_flow_style=False)
        assert legacy_yaml.encode("utf-8") == new_yaml.encode("utf-8")


def test_yaml_bytes_identical_for_contract_cases():
    for _, raw, _expected in CASES_OK:
        a = yaml.safe_dump(config.validate_config(copy.deepcopy(raw)), sort_keys=False, default_flow_style=False)
        b = yaml.safe_dump(validate_config_pydantic(copy.deepcopy(raw)), sort_keys=False, default_flow_style=False)
        assert a.encode("utf-8") == b.encode("utf-8")
