"""PLAN 4.1 — config schema completion tests.

Table-driven, deterministic, no network: every case is an in-memory mapping or
a tmp_path YAML file. Env vars come from an injected mapping, never the real
environment.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from switchboard.config import load_config
from switchboard.configfile import set_model_context_window
from switchboard.providers import ValidationError

AUTH_ENV = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}

VALID = {
    "providers": [
        {
            "name": "local",
            "kind": "local",
            "base_url": "http://localhost:11434/v1",
            "models": [{"name": "model-a", "capabilities": ["text"]}],
            "cost_tier": "free",
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 3.0, "window_s": 3600},
}


def _write(tmp_path: Path, config: object) -> Path:
    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(config))
    return path


def _load(tmp_path: Path, config: object, env: dict[str, str] | None = None) -> object:
    return load_config(_write(tmp_path, config), env=AUTH_ENV if env is None else env)


def test_happy_load(tmp_path: Path) -> None:
    config = _load(tmp_path, VALID)

    assert [provider.name for provider in config.providers] == ["local"]
    assert config.ceiling_usd == 3.0
    assert config.window_s == 3600.0
    assert config.env == AUTH_ENV
    assert config.decider_model == "perplexity/pplx-decider-v1.3:free"
    assert config.exec_max_concurrent == 3
    assert config.exec_queue_timeout_s == 30.0


def test_exec_concurrency_config_loads(tmp_path: Path) -> None:
    config = _load(tmp_path, {**VALID, "exec_max_concurrent": 1, "exec_queue_timeout_s": 4})
    assert config.exec_max_concurrent == 1
    assert config.exec_queue_timeout_s == 4.0


def test_provider_failure_ttl_config_loads(tmp_path: Path) -> None:
    config = _load(tmp_path, {**VALID, "provider_failure_ttl_s": 42})
    assert config.provider_failure_ttl_s == 42.0


def test_decider_model_can_be_configured(tmp_path: Path) -> None:
    config = _load(tmp_path, {**VALID, "decider_model": "vendor/model"})
    assert config.decider_model == "vendor/model"


@pytest.mark.parametrize("model", [None, "", "  ", 3])
def test_decider_model_must_be_non_empty_slug(tmp_path: Path, model: object) -> None:
    with pytest.raises(ValidationError, match="decider_model must be a non-empty model slug"):
        _load(tmp_path, {**VALID, "decider_model": model})


def test_class_timeout_budgets_and_breaker_config_load(tmp_path: Path) -> None:
    configured = {
        **VALID,
        "timeouts": {"text": 4, "vision": 8, "long": 20, "fast": 2, "default": 5},
        "circuit_breaker": {"failure_threshold": 4, "cooldown_s": 45},
    }
    loaded = _load(tmp_path, configured)
    assert loaded.timeout_budgets == {
        "text": 4.0,
        "vision": 8.0,
        "long": 20.0,
        "fast": 2.0,
        "default": 5.0,
    }
    assert loaded.breaker_failure_threshold == 4
    assert loaded.breaker_cooldown_s == 45.0


def test_loaded_config_runs_a_live_clock(tmp_path: Path) -> None:
    # Regression: load_config used to leave the frozen default (now=0.0), so a
    # tripped breaker's cooldown never elapsed and the provider stayed
    # excluded forever. A loaded config must read a real, advancing clock.
    import time

    config = _load(tmp_path, VALID)
    first = config.now()
    assert first > 0.0
    time.sleep(0.01)
    assert config.now() > first


def test_missing_class_timeout_is_rejected(tmp_path: Path) -> None:
    config = {**VALID, "timeouts": {"text": 4}}
    with pytest.raises(ValidationError, match="timeouts must define"):
        _load(tmp_path, config)


def test_unknown_top_level_field_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="unknown top-level field"):
        _load(tmp_path, {**VALID, "typo": True})


def test_allow_model_pinning_defaults_off_and_is_validated(tmp_path: Path) -> None:
    assert _load(tmp_path, VALID).allow_model_pinning is False
    enabled = _load(tmp_path, {**VALID, "allow_model_pinning": True})
    assert enabled.allow_model_pinning is True
    with pytest.raises(ValidationError, match="allow_model_pinning must be a boolean"):
        _load(tmp_path, {**VALID, "allow_model_pinning": "yes"})


def test_auth_keys_mode_loads_with_usable_file(tmp_path: Path) -> None:
    key_path = tmp_path / "keys.sqlite"
    config = {
        **VALID,
        "auth": {"mode": "keys", "keys_file": str(key_path)},
    }
    loaded = _load(tmp_path, config, env={})

    assert loaded.auth_mode == "keys"
    assert loaded.keys_file == str(key_path)


@pytest.mark.parametrize("mode", ["none", "multi"])
def test_auth_mode_rejected_unless_single_or_keys(tmp_path: Path, mode: str) -> None:
    with pytest.raises(ValidationError):
        _load(tmp_path, {**VALID, "auth": {"mode": mode}})


def test_auth_single_requires_token(tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="SWITCHBOARD_AUTH_TOKEN must be set"):
        _load(tmp_path, VALID, env={})


def test_spend_caps_required_fields(tmp_path: Path) -> None:
    config = {**VALID, "spend_caps": {"ceiling_usd": 1.0}}
    with pytest.raises(ValidationError, match="spend_caps must define"):
        _load(tmp_path, config)


@pytest.mark.parametrize("field", ["ceiling_usd", "window_s"])
@pytest.mark.parametrize("bad", [0, -1, "many", True])
def test_spend_caps_positive(tmp_path: Path, field: str, bad: object) -> None:
    caps = dict(VALID["spend_caps"])
    caps[field] = bad
    with pytest.raises(ValidationError, match=f"spend_caps.{field} must be"):
        _load(tmp_path, {**VALID, "spend_caps": caps})


def test_env_substitution_becomes_api_key(tmp_path: Path) -> None:
    config = {
        **VALID,
        "providers": [
            {
                "name": "remote",
                "kind": "remote",
                "base_url": "https://api.example.com/v1",
                "cost_tier": "mid",
                "api_key": "${SWITCHBOARD_KEY_X}",
                "models": [{"name": "m", "capabilities": ["text"]}],
            }
        ],
    }
    env = {**AUTH_ENV, "SWITCHBOARD_KEY_X": "sk-secret"}

    loaded = _load(tmp_path, config, env=env)

    provider = loaded.providers[0]
    assert provider.api_key == "sk-secret"
    assert provider.resolve_key(env) == "sk-secret"
    assert "sk-secret" not in repr(provider)


def test_env_substitution_fail_closed_when_unset(tmp_path: Path) -> None:
    config = {
        **VALID,
        "providers": [
            {
                "name": "remote",
                "kind": "remote",
                "base_url": "https://api.example.com/v1",
                "cost_tier": "mid",
                "api_key": "${SWITCHBOARD_KEY_MISSING}",
                "models": [{"name": "m", "capabilities": ["text"]}],
            }
        ],
    }
    with pytest.raises(ValidationError, match="SWITCHBOARD_KEY_MISSING"):
        _load(tmp_path, config, env=AUTH_ENV)


def test_key_env_still_resolves(tmp_path: Path) -> None:
    config = {
        **VALID,
        "providers": [
            {
                "name": "remote",
                "kind": "remote",
                "base_url": "https://api.example.com/v1",
                "cost_tier": "mid",
                "key_env": "MY_KEY",
                "models": [{"name": "m", "capabilities": ["text"]}],
            }
        ],
    }
    loaded = _load(tmp_path, config, env={**AUTH_ENV, "MY_KEY": "sk-env"})

    provider = loaded.providers[0]
    assert provider.key_env == "MY_KEY"
    assert provider.api_key is None
    assert provider.resolve_key({**AUTH_ENV, "MY_KEY": "sk-env"}) == "sk-env"


def test_duplicate_provider_name_rejected(tmp_path: Path) -> None:
    config = {**VALID, "providers": [VALID["providers"][0], VALID["providers"][0]]}
    with pytest.raises(ValidationError, match="duplicate provider name"):
        _load(tmp_path, config)


def test_non_mapping_config_rejected(tmp_path: Path) -> None:
    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(["not", "a", "mapping"]))
    with pytest.raises(ValidationError, match="config must be a mapping"):
        load_config(path, env=AUTH_ENV)


def test_set_model_context_window_writes_and_clears(tmp_path: Path) -> None:
    path = _write(tmp_path, VALID)
    set_model_context_window(path, "local", "model-a", 131072)
    model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
    assert model["context_window"] == 131072

    set_model_context_window(path, "local", "model-a", None)
    model = yaml.safe_load(path.read_text())["providers"][0]["models"][0]
    assert "context_window" not in model


def test_set_model_context_window_rejects_bad_values(tmp_path: Path) -> None:
    path = _write(tmp_path, VALID)
    for bad in (0, -1, True, "128k"):
        with pytest.raises(ValidationError, match="positive integer or null"):
            set_model_context_window(path, "local", "model-a", bad)  # type: ignore[arg-type]
    with pytest.raises(ValidationError, match="not found"):
        set_model_context_window(path, "local", "nope", 1000)
