"""Pydantic implementation of the config.yaml validator, proven identical to towerpilot.config.validate_config.

Wired in: towerpilot.config.validate_config delegates here. It reproduces the legacy output (keys, key order, types) and the
legacy ValueError text for the first failing key in legacy check order. Strict types are mandatory: lax
coercion would let a malformed PATCH flip a flag or safety.battle_only.

The safety section holds only battle_only. The Tapper safety dict (allow_taps, dry_run, jitter_px, press_ms,
max_taps_per_sec) is built in collector._tap_cfg and must never appear in any model here.
"""
from typing import Annotated, Any, Sequence

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictBool, ValidationError, create_model
from pydantic import field_validator

from towerpilot import emulators
from towerpilot.routines import registry

VALID_MODES = ("ocr", "timer")
VALID_BACKENDS = ("auto", *emulators.preview_backends(), "adb")

# (flag_key, default_enabled, interval_key, default_interval_min, min, max), one tuple per auto routine.
AutoSpec = tuple[str, bool, str, int, int, int]

def _registry_auto_specs() -> tuple[AutoSpec, ...]:
    return tuple(
        (r.auto.flag_key, r.auto.default_enabled, r.auto.interval_key, r.auto.default_interval_min,
         r.auto.min_interval_min, r.auto.max_interval_min)
        for r in registry.auto_specs()
    )


_SECTION_ORDER = (
    "ad_gems",
    "floating_gems",
    "run_flow",
    "run_rules",
    "routines",
    "safety",
    "adb",
    "stream",
    "screen",
)


def _int(default: int, lo: int, hi: int) -> Any:
    return Field(default=default, strict=True, ge=lo, le=hi)


def _num(default: float, lo: float, hi: float) -> Any:
    return Field(default=default, strict=True, ge=lo, le=hi, allow_inf_nan=False)


def _strip_str(value: Any) -> str:
    return str(value).strip()


_Stripped = Annotated[Any, BeforeValidator(_strip_str)]


class _Section(BaseModel):
    model_config = ConfigDict(extra="ignore")


class AdGemsModel(_Section):
    enabled: StrictBool = True
    timer_interval_sec: float = _num(900.0, 5.0, 86400.0)


class FloatingGemsModel(_Section):
    enabled: StrictBool = True
    timer_interval_sec: float = _num(300.0, 5.0, 86400.0)


class RunFlowModel(_Section):
    auto_home: StrictBool = False
    auto_battle: StrictBool = False
    auto_retry: StrictBool = False
    auto_resume: StrictBool = False


class RunRulesModel(_Section):
    profile_name: Any = ""
    finish_and_stop: StrictBool = False
    max_runs: int = _int(0, 0, 9999)
    expected_tier: int = _int(0, 0, 24)
    no_start_enabled: StrictBool = False
    no_start_from: _Stripped = "23:00"
    no_start_until: _Stripped = "07:00"
    freeze_timeout_min: int = _int(10, 0, 180)
    notify_on_death: StrictBool = True

    @field_validator("profile_name", mode="before")
    @classmethod
    def _profile_name(cls, value: Any) -> str:
        if not isinstance(value, str):
            raise ValueError("run_rules.profile_name must be a string")
        value = value.strip()
        if len(value) > 40:
            raise ValueError("run_rules.profile_name must be at most 40 characters")
        return value

    @field_validator("no_start_from", "no_start_until", mode="after")
    @classmethod
    def _hhmm(cls, value: str, info: Any) -> str:
        from towerpilot.run_rules import valid_hhmm  # lazy, as in the legacy validator

        if not valid_hhmm(value):
            raise ValueError(f"run_rules.{info.field_name} must be HH:MM (00:00-23:59)")
        return value


def build_routines_model(auto_specs: Sequence[AutoSpec]) -> type[BaseModel]:
    """Routines section: every flag first, then every interval (the legacy check order)."""
    fields: dict[str, Any] = {}
    for flag, default_on, _ikey, _idef, _lo, _hi in auto_specs:
        fields[flag] = (StrictBool, default_on)
    for _flag, _on, ikey, idef, lo, hi in auto_specs:
        fields[ikey] = (int, _int(idef, lo, hi))
    return create_model("RoutinesModel", __base__=_Section, **fields)


class SafetyModel(_Section):
    battle_only: StrictBool = True


class AdbModel(_Section):
    serial: _Stripped = "127.0.0.1:16384"
    exe: _Stripped = ""


class StreamModel(_Section):
    backend: Any = "auto"
    fps: float = _num(10.0, 0.5, 30.0)
    quality: int = _int(80, 30, 95)
    mumu_install_dir: _Stripped = ""
    mumu_index: int = _int(-1, -1, 1024)

    @field_validator("backend", mode="before")
    @classmethod
    def _backend(cls, value: Any) -> str:
        if not isinstance(value, str) or value.lower() not in VALID_BACKENDS:
            raise ValueError(f"stream.backend must be one of {VALID_BACKENDS}")
        return value.lower()


class ScreenModel(_Section):
    width: int = _int(1080, 200, 8192)
    height: int = _int(2560, 200, 8192)


class _ConfigBase(_Section):
    running: StrictBool = False
    mode: Any = "ocr"

    @field_validator("mode", mode="before")
    @classmethod
    def _mode(cls, value: Any) -> str:
        if not isinstance(value, str) or value not in VALID_MODES:
            raise ValueError(f"mode must be one of {VALID_MODES}")
        return value


def build_config_model(auto_specs: Sequence[AutoSpec]) -> type[BaseModel]:
    routines = build_routines_model(auto_specs)
    return create_model(
        "ConfigModel",
        __base__=_ConfigBase,
        ad_gems=(AdGemsModel, Field(default_factory=AdGemsModel)),
        floating_gems=(FloatingGemsModel, Field(default_factory=FloatingGemsModel)),
        run_flow=(RunFlowModel, Field(default_factory=RunFlowModel)),
        run_rules=(RunRulesModel, Field(default_factory=RunRulesModel)),
        routines=(routines, Field(default_factory=routines)),
        safety=(SafetyModel, Field(default_factory=SafetyModel)),
        adb=(AdbModel, Field(default_factory=AdbModel)),
        stream=(StreamModel, Field(default_factory=StreamModel)),
        screen=(ScreenModel, Field(default_factory=ScreenModel)),
    )


ROUTINES_MODEL = build_routines_model(_registry_auto_specs())
CONFIG_MODEL = build_config_model(_registry_auto_specs())

MODELS: tuple[type[BaseModel], ...] = (
    CONFIG_MODEL,
    AdGemsModel,
    FloatingGemsModel,
    RunFlowModel,
    RunRulesModel,
    ROUTINES_MODEL,
    SafetyModel,
    AdbModel,
    StreamModel,
    ScreenModel,
)


def _field_info(model: type[BaseModel], loc: tuple[Any, ...]) -> Any:
    for part in loc[:-1]:
        model = model.model_fields[part].annotation
    return model.model_fields[loc[-1]]


def _bounds(info: Any) -> tuple[Any, Any]:
    lo = hi = None
    for meta in info.metadata:
        lo = getattr(meta, "ge", lo)
        hi = getattr(meta, "le", hi)
    return lo, hi


def _legacy_message(model: type[BaseModel], err: Any) -> str:
    """Map one pydantic error to the exact text the legacy _require_* helpers raise."""
    ctx_error = (err.get("ctx") or {}).get("error")
    if err["type"] == "value_error" and ctx_error is not None:
        return str(ctx_error)
    loc = tuple(err["loc"])
    name = ".".join(str(p) for p in loc)
    info = _field_info(model, loc)
    if info.annotation is bool:
        return f"{name} must be a boolean"
    lo, hi = _bounds(info)
    if info.annotation is int:
        if err["type"] == "int_type":
            return f"{name} must be an integer"
        return f"{name} must be between {lo} and {hi}"
    if err["type"] == "float_type":
        return f"{name} must be a number"
    return f"{name} must be between {lo:g} and {hi:g}"


# Errors raised by the legacy validator before it builds the output dict, in the order it reaches them.
_PRE_ORDER = (
    "mode must be one of",
    "stream.backend must be one of",
    "run_rules.profile_name must be a string",
    "run_rules.profile_name must be at most",
    "run_rules.no_start_from must be HH:MM",
    "run_rules.no_start_until must be HH:MM",
)


def _rank(message: str) -> int:
    for i, prefix in enumerate(_PRE_ORDER):
        if message.startswith(prefix):
            return i
    return len(_PRE_ORDER)


def validate_config_pydantic(raw: dict) -> dict:
    """Same contract as towerpilot.config.validate_config: normalised dict or ValueError with the legacy text."""
    if not isinstance(raw, dict):
        raise ValueError("config must be a mapping")

    data = dict(raw)
    shape_error: str | None = None
    for key in _SECTION_ORDER:
        val = data.get(key)
        if val is None:
            data[key] = {}
        elif not isinstance(val, dict):
            shape_error = shape_error or f"{key} must be a mapping"
            data[key] = {}

    try:
        model = CONFIG_MODEL.model_validate(data)
    except ValidationError as exc:
        messages = [_legacy_message(CONFIG_MODEL, err) for err in exc.errors()]
        mode_errors = [m for m in messages if m.startswith(_PRE_ORDER[0])]
        if mode_errors:
            raise ValueError(mode_errors[0]) from None
        if shape_error:
            raise ValueError(shape_error) from None
        # stable: field order within equal rank is the legacy order
        raise ValueError(min(messages, key=_rank)) from None
    if shape_error:
        raise ValueError(shape_error)
    return model.model_dump()
