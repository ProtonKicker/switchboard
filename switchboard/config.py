"""Boot-time validation and loading for the switchboard proxy configuration."""

from __future__ import annotations

import math
import os
import time
from collections.abc import Mapping
from pathlib import Path

import yaml

from switchboard.auth import AuthKeyError, validate_auth
from switchboard.cost import CostError
from switchboard.prices import DEFAULT_SHEET, load_sheet
from switchboard.providers import ValidationError, parse_providers, substitute_env
from switchboard.routing import MODES
from switchboard.server import ProxyConfig

_TOP_LEVEL_FIELDS = {
    "providers",
    "auth",
    "spend_caps",
    "timeouts",
    "circuit_breaker",
    "decision_model",
    "decider_model",
    "free_epsilon",
    "routing_mode",
    "rotation",
    "expose_models",
    "allow_model_pinning",
    "exec_max_concurrent",
    "exec_queue_timeout_s",
    "provider_failure_ttl_s",
    "sync_ignore_models",
}
_AUTH_FIELDS = {"mode", "keys_file"}
_DECISION_MODEL_FIELDS = {"model", "provider", "enabled"}
_CLASSES = {"text", "vision", "long", "fast", "default"}


def _positive_number(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValidationError(f"{label} must be a positive number")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise ValidationError(f"{label} must be a positive finite number")
    return number


def _load_yaml(path: Path) -> object:
    try:
        return yaml.safe_load(path.read_text())
    except OSError as exc:
        raise ValidationError(f"cannot read config {path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise ValidationError(f"{path}: invalid YAML: {exc}") from exc


def _load_decision_model(raw: dict[str, object]) -> dict[str, object] | None:
    """Validate the optional ``decision_model`` config, or return ``None``.

    The mapping, when present, must define exactly ``model``, ``provider``,
    and ``enabled``. ``enabled`` must be a boolean; ``model`` and
    ``provider`` must be non-empty strings.
    """
    decision_model = raw.get("decision_model")
    if decision_model is None:
        return None
    if not isinstance(decision_model, dict):
        raise ValidationError("decision_model must be a mapping")
    unknown = sorted(set(decision_model) - _DECISION_MODEL_FIELDS)
    if unknown:
        raise ValidationError(f"decision_model: unknown field(s) {unknown}")
    missing = sorted(_DECISION_MODEL_FIELDS - set(decision_model))
    if missing:
        raise ValidationError(f"decision_model must define {missing}")
    if not isinstance(decision_model["enabled"], bool):
        raise ValidationError("decision_model.enabled must be a boolean")
    if not isinstance(decision_model["model"], str) or not decision_model["model"].strip():
        raise ValidationError("decision_model.model must be a non-empty string")
    if not isinstance(decision_model["provider"], str) or not decision_model["provider"].strip():
        raise ValidationError("decision_model.provider must be a non-empty string")
    return decision_model


def load_config(
    path: Path | str,
    *,
    env: Mapping[str, str] | None = None,
    sheet_path: Path | str = DEFAULT_SHEET,
) -> ProxyConfig:
    """Load and validate a complete runtime config; reject partial boot state."""
    config_path = Path(path)
    raw = _load_yaml(config_path)
    if not isinstance(raw, dict):
        raise ValidationError("config must be a mapping")

    environment = os.environ if env is None else env
    raw = substitute_env(raw, environment)
    if not isinstance(raw, dict):
        raise ValidationError("config must be a mapping")

    unknown = sorted(set(raw) - _TOP_LEVEL_FIELDS)
    if unknown:
        raise ValidationError(f"unknown top-level field(s) {unknown}")
    ignore_models = raw.get("sync_ignore_models", [])
    if not isinstance(ignore_models, list) or any(
        not isinstance(pattern, str) or not pattern.strip() for pattern in ignore_models
    ):
        raise ValidationError("sync_ignore_models must be a list of non-empty strings")

    providers = parse_providers({"providers": raw.get("providers")})
    if not providers:
        raise ValidationError("providers must not be empty")

    auth = raw.get("auth")
    if not isinstance(auth, dict):
        raise ValidationError("auth must be a mapping with a 'mode' field")
    unknown_auth = sorted(set(auth) - _AUTH_FIELDS)
    if unknown_auth:
        raise ValidationError(f"auth: unknown field(s) {unknown_auth}")
    keys_file = auth.get("keys_file")
    if keys_file is not None and (not isinstance(keys_file, str) or not keys_file.strip()):
        raise ValidationError("auth.keys_file must be a non-empty path string or null")
    try:
        mode = validate_auth(
            {"mode": auth.get("mode")},
            environment,
            keys_file=keys_file,
        )
    except AuthKeyError as exc:
        raise ValidationError(str(exc)) from exc

    caps = raw.get("spend_caps")
    if not isinstance(caps, dict) or set(caps) != {"ceiling_usd", "window_s"}:
        raise ValidationError("spend_caps must define ceiling_usd and window_s")
    ceiling = _positive_number(caps["ceiling_usd"], "spend_caps.ceiling_usd")
    window = _positive_number(caps["window_s"], "spend_caps.window_s")
    timeouts = raw.get("timeouts", {name: 30.0 for name in _CLASSES})
    if not isinstance(timeouts, dict) or set(timeouts) != _CLASSES:
        raise ValidationError("timeouts must define a positive budget for every capability class")
    timeout_budgets = {
        name: _positive_number(timeouts[name], f"timeouts.{name}") for name in _CLASSES
    }
    breaker = raw.get("circuit_breaker", {"failure_threshold": 3, "cooldown_s": 30.0})
    if not isinstance(breaker, dict) or set(breaker) != {"failure_threshold", "cooldown_s"}:
        raise ValidationError("circuit_breaker must define failure_threshold and cooldown_s")
    threshold = breaker["failure_threshold"]
    if not isinstance(threshold, int) or isinstance(threshold, bool) or threshold < 1:
        raise ValidationError("circuit_breaker.failure_threshold must be a positive integer")
    cooldown = _positive_number(breaker["cooldown_s"], "circuit_breaker.cooldown_s")
    decision_model = _load_decision_model(raw)
    decider_model = raw.get("decider_model", "perplexity/pplx-decider-v1.3:free")
    if not isinstance(decider_model, str) or not decider_model.strip():
        raise ValidationError("decider_model must be a non-empty model slug")
    free_epsilon = raw.get("free_epsilon", 0.1)
    if not isinstance(free_epsilon, (int, float)) or isinstance(free_epsilon, bool):
        raise ValidationError("free_epsilon must be a number")
    if not 0.0 <= float(free_epsilon) <= 1.0:
        raise ValidationError("free_epsilon must be in [0, 1]")
    routing_mode = raw.get("routing_mode", "balanced")
    if routing_mode not in set(MODES):
        raise ValidationError(f"routing_mode must be one of {sorted(MODES)}")
    rotation_raw = raw.get("rotation")
    rotation_enabled = True
    rotation_weighted = True
    rotation_backoff_s = 30.0
    if rotation_raw is not None:
        if not isinstance(rotation_raw, dict):
            raise ValidationError("rotation must be a mapping")
        unknown_r = sorted(set(rotation_raw) - {"enabled", "weighted", "backoff_s"})
        if unknown_r:
            raise ValidationError(f"rotation: unknown field(s) {unknown_r}")
        rotation_enabled = rotation_raw.get("enabled", True)
        rotation_weighted = rotation_raw.get("weighted", True)
        rotation_backoff_s = rotation_raw.get("backoff_s", 30.0)
        if not isinstance(rotation_enabled, bool):
            raise ValidationError("rotation.enabled must be a boolean")
        if not isinstance(rotation_weighted, bool):
            raise ValidationError("rotation.weighted must be a boolean")
        rotation_backoff_s = _positive_number(rotation_backoff_s, "rotation.backoff_s")
    expose_models = raw.get("expose_models", True)
    if not isinstance(expose_models, bool):
        raise ValidationError("expose_models must be a boolean")
    allow_model_pinning = raw.get("allow_model_pinning", False)
    if not isinstance(allow_model_pinning, bool):
        raise ValidationError("allow_model_pinning must be a boolean")
    exec_max_concurrent = raw.get("exec_max_concurrent", 3)
    if (
        not isinstance(exec_max_concurrent, int)
        or isinstance(exec_max_concurrent, bool)
        or exec_max_concurrent < 1
    ):
        raise ValidationError("exec_max_concurrent must be a positive integer")
    exec_queue_timeout_s = _positive_number(
        raw.get("exec_queue_timeout_s", 30.0), "exec_queue_timeout_s"
    )
    provider_failure_ttl_s = _positive_number(
        raw.get("provider_failure_ttl_s", 900.0), "provider_failure_ttl_s"
    )
    try:
        sheet = load_sheet(Path(sheet_path))
    except (OSError, CostError, ValueError) as exc:
        raise ValidationError(f"cannot load price sheet: {exc}") from exc
    return ProxyConfig(
        providers=providers,
        sheet=sheet,
        ceiling_usd=ceiling,
        window_s=window,
        # A live clock is mandatory: with the frozen default (now=0.0) a
        # tripped breaker's cooldown never elapses, so the provider stays
        # excluded forever and explicit-model requests fail on every retry.
        now=time.time,
        config_path=str(config_path),
        env={"SWITCHBOARD_AUTH_TOKEN": environment["SWITCHBOARD_AUTH_TOKEN"]}
        if mode == "single"
        else {},
        auth_mode=mode,
        keys_file=keys_file,
        timeout_budgets=timeout_budgets,
        breaker_failure_threshold=threshold,
        breaker_cooldown_s=cooldown,
        decision_model=decision_model,
        decider_model=decider_model.strip(),
        free_epsilon=free_epsilon,
        routing_mode=routing_mode,
        rotation_enabled=rotation_enabled,
        rotation_weighted=rotation_weighted,
        rotation_backoff_s=rotation_backoff_s,
        expose_models=expose_models,
        allow_model_pinning=allow_model_pinning,
        exec_max_concurrent=exec_max_concurrent,
        exec_queue_timeout_s=exec_queue_timeout_s,
        provider_failure_ttl_s=provider_failure_ttl_s,
    )
