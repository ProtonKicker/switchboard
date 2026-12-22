"""Pure helpers for the Control Panel backend.

Everything here is sanitized: provider API keys are read from the environment
as *names* only, never values, and no route returns a key or a full provider
argv / URL that might carry credentials. Config mutations live in
``configfile.py``; this module supplies read-only snapshots, the preview/confirm
nonce store, and the free-model sync planner.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from switchboard import cli, configfile
from switchboard.config import load_config
from switchboard.free_models import plan_sync
from switchboard.providers import ValidationError
from switchboard.server import ProxyConfig

Clock = Callable[[], float]

_DESTRUCTIVE_ACTIONS = frozenset(
    {"remove_provider", "remove_model", "keys_revoke", "sync_free_apply"}
)
_PREVIEW_TTL_S = 120.0
_PREVIEW_LIMIT = 16


class ControlError(ValueError):
    """A control-plane request is invalid or missing a required confirmation."""


def raw_key_status(raw: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    """Describe where a provider's key comes from — never the value itself.

    ``keys_configured`` counts how many distinct accounts are available
    (primary + configured ``key_envs`` fallbacks); >1 signals multi-key
    rotation is armed.
    """
    if raw.get("kind") == "exec":
        return {"source": "not_used", "name": None, "configured": False, "keys_configured": 0}
    api_key = raw.get("api_key")
    if isinstance(api_key, str) and api_key.startswith("${") and api_key.endswith("}"):
        name = api_key[2:-1]
        return {
            "source": "api_key_env_ref",
            "name": name,
            "configured": bool(env.get(name)),
            "keys_configured": 1 if env.get(name) else 0,
        }
    if isinstance(api_key, str) and api_key:
        return {
            "source": "inline",
            "name": None,
            "configured": True,
            "warning": "inline key in config",
            "keys_configured": 1,
        }
    key_env = raw.get("key_env")
    configured = 0
    if isinstance(key_env, str) and key_env and env.get(key_env):
        configured += 1
    fallbacks = raw.get("key_envs") or []
    if isinstance(fallbacks, list):
        configured += sum(
            1 for name in fallbacks if isinstance(name, str) and name and bool(env.get(name))
        )
    if isinstance(key_env, str) and key_env:
        return {
            "source": "key_env",
            "name": key_env,
            "configured": bool(env.get(key_env)),
            "keys_configured": configured,
        }
    return {"source": "none", "name": None, "configured": False, "keys_configured": configured}


def _raw_provider_view(raw: Mapping[str, Any], env: Mapping[str, str]) -> dict[str, Any]:
    kind = str(raw.get("kind") or "")
    if kind == "exec":
        command = raw.get("command") or []
        endpoint = Path(command[0]).name if command and isinstance(command[0], str) else "cli"
    else:
        parsed = urlsplit(str(raw.get("base_url") or ""))
        hostname = parsed.hostname or ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        try:
            port = parsed.port
        except ValueError:
            port = None
        endpoint = f"{hostname}:{port}" if port is not None else hostname
    allowlist = raw.get("env_allowlist") or []
    return {
        "name": str(raw.get("name") or ""),
        "kind": kind,
        "endpoint": endpoint,
        "cost_tier": str(raw.get("cost_tier") or "free"),
        "key_status": raw_key_status(raw, env),
        "output": str(raw.get("output") or "text"),
        "answer_path": raw.get("answer_path"),
        "thinking": str(raw.get("thinking") or "strip"),
        "has_answer_delimiter": bool(raw.get("answer_delimiter")),
        "strip_pattern_count": len(raw.get("strip_patterns") or []),
        "env_allowlist": [
            {"name": name, "configured": bool(env.get(name))}
            for name in allowlist
            if isinstance(name, str)
        ],
        "models": [
            {
                "name": str(model.get("name") or ""),
                "capabilities": list(model.get("capabilities") or ["default"]),
                "context_window": model.get("context_window"),
                "rank": model.get("rank", 0),
                "enabled": bool(model.get("enabled", True)),
                "cost_tier": model.get("cost_tier"),
            }
            for model in (raw.get("models") or [])
            if isinstance(model, Mapping)
        ],
    }


def pool_snapshot(config: ProxyConfig, env: Mapping[str, str]) -> dict[str, Any]:
    """Sanitized pool + settings for the Control Panel."""
    raw_doc: dict[str, Any] | None = None
    if config.config_path:
        try:
            raw_doc = configfile.read_doc(config.config_path)
        except ValidationError:
            raw_doc = None
    if raw_doc is not None and isinstance(raw_doc.get("providers"), list):
        providers = [
            _raw_provider_view(entry, env)
            for entry in raw_doc["providers"]
            if isinstance(entry, Mapping)
        ]
    else:
        providers = []
    return {
        "config_path": config.config_path or "",
        "auth_mode": config.auth_mode,
        "providers": providers,
        "settings": {
            "ceiling_usd": config.ceiling_usd,
            "window_s": config.window_s,
            "expose_models": config.expose_models,
            "allow_model_pinning": config.allow_model_pinning,
            "rotation_enabled": config.rotation_enabled,
            "rotation_weighted": config.rotation_weighted,
            "rotation_backoff_s": config.rotation_backoff_s,
        },
    }


class PreviewStore:
    """Single-use, short-lived confirmation codes for destructive actions."""

    def __init__(self, clock: Clock = time.time, ttl_s: float = _PREVIEW_TTL_S) -> None:
        self._clock = clock
        self._ttl_s = ttl_s
        self._entries: dict[str, dict[str, Any]] = {}

    def create(self, action: str, target: str, summary: str, changes: Any) -> str:
        if action not in _DESTRUCTIVE_ACTIONS:
            raise ControlError(f"action {action!r} does not require a preview")
        now = self._clock()
        self._entries = {
            key: value
            for key, value in self._entries.items()
            if now - value["created"] <= self._ttl_s
        }
        while len(self._entries) >= _PREVIEW_LIMIT:
            oldest = min(self._entries, key=lambda key: self._entries[key]["created"])
            del self._entries[oldest]
        preview_id = secrets.token_urlsafe(12)
        self._entries[preview_id] = {
            "action": action,
            "target": target,
            "summary": summary,
            "changes": changes,
            "created": now,
        }
        return preview_id

    def consume(self, preview_id: object, action: str, target: str) -> dict[str, Any]:
        if not isinstance(preview_id, str) or preview_id not in self._entries:
            raise ControlError("missing, expired, or already-used preview_id")
        entry = self._entries[preview_id]
        if self._clock() - entry["created"] > self._ttl_s:
            del self._entries[preview_id]
            raise ControlError("preview expired")
        if entry["action"] != action or entry["target"] != target:
            raise ControlError("preview does not match this action")
        return self._entries.pop(preview_id)


def sync_free_plan(
    config: ProxyConfig,
    env: Mapping[str, str],
    *,
    disable_missing: bool = False,
    provider_filter: Sequence[str] | None = None,
    include_all: bool = False,
    timeout: float = 10.0,
) -> dict[str, Any]:
    """Dry-run diff of the free model lineup (no writes)."""
    providers = list(config.providers)
    if provider_filter:
        wanted = set(provider_filter)
        providers = [provider for provider in providers if provider.name in wanted]
    ignore_patterns: list[str] = []
    if config.config_path:
        try:
            doc = configfile.read_doc(config.config_path)
            ignore_patterns = list(doc.get("sync_ignore_models") or [])
        except (ValidationError, OSError, TypeError):
            ignore_patterns = []
    listings, errors = cli._collect_listings(providers, timeout, include_all=include_all, env=env)
    plans = [asdict(plan) for plan in plan_sync(providers, listings, ignore_patterns)]
    return {
        "plans": plans,
        "errors": errors,
        "disable_missing": disable_missing,
        "summary": {
            "to_add": sum(len(plan["add"]) for plan in plans),
            "to_disable": sum(len(plan["missing"]) for plan in plans) if disable_missing else 0,
        },
    }


def reload_config(config: ProxyConfig, env: Mapping[str, str]) -> ProxyConfig:
    """Re-read the config file in place, updating the live ProxyConfig fields."""
    if not config.config_path:
        return config
    loaded = load_config(config.config_path, env=env)
    config.providers = loaded.providers
    config.sheet = loaded.sheet
    config.ceiling_usd = loaded.ceiling_usd
    config.window_s = loaded.window_s
    config.expose_models = loaded.expose_models
    config.allow_model_pinning = loaded.allow_model_pinning
    config.rotation_enabled = loaded.rotation_enabled
    config.rotation_weighted = loaded.rotation_weighted
    config.rotation_backoff_s = loaded.rotation_backoff_s
    config.breaker_failure_threshold = loaded.breaker_failure_threshold
    config.breaker_cooldown_s = loaded.breaker_cooldown_s
    config.timeout_budgets = loaded.timeout_budgets
    config.exec_max_concurrent = loaded.exec_max_concurrent
    config.exec_queue_timeout_s = loaded.exec_queue_timeout_s
    return config


def sanitize_path(path: Path | str | None) -> str:
    """Never render an absolute home path or key material in error messages."""
    if path is None:
        return ""
    return Path(path).name
