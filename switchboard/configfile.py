"""Read/write the on-disk switchboard YAML config.

This module is the bridge between the agent-friendly CLI (and the management
API) and the config file on disk. It mutates a YAML document in place, then
validates the *providers* section against the same schema the server boot
uses, so a mutation can never leave the file in a state the server would
refuse to load.

Only the ``providers`` section is touched here. The rest of the document
(auth, spend caps, breakers, …) is loaded, preserved verbatim, and written
back unchanged, including ``${ENV}`` references — nothing is resolved or
substituted by this module. Secrets stay out of this file's handling because
``key_env`` (a variable *name*) is what it stores, never key material.
"""

from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import yaml

from switchboard.providers import ValidationError, parse_providers


def read_doc(path: Path | str) -> dict[str, Any]:
    """Load the YAML config as a plain dict, or raise ValidationError."""
    p = Path(path)
    try:
        text = p.read_text()
    except OSError as exc:
        raise ValidationError(f"cannot read config {p}: {exc}") from exc
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValidationError(f"{p}: invalid YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise ValidationError("config must be a mapping of top-level sections")
    return doc


def write_doc(path: Path | str, doc: dict[str, Any]) -> None:
    """Persist a config document atomically, preserving section order."""
    target = Path(path)
    text = yaml.safe_dump(
        doc,
        sort_keys=False,
        default_flow_style=False,
        allow_unicode=True,
    )
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _providers(doc: dict[str, Any]) -> list[Any]:
    providers = doc.get("providers")
    if not isinstance(providers, list):
        raise ValidationError("config.providers must be a list")
    return providers


def _validate_providers(doc: dict[str, Any]) -> None:
    """Raise ValidationError if the providers section is malformed."""
    # parse_providers rejects unknown fields, missing required fields, bad
    # kinds/tiers/ranks/capabilities — the same gate the server boot uses.
    parse_providers({"providers": doc.get("providers")})


def add_provider(path: Path | str, provider: dict[str, Any]) -> None:
    """Append a provider to the config and persist it."""
    doc = read_doc(path)
    providers = _providers(doc)
    name = provider.get("name")
    if not isinstance(name, str) or not name.strip():
        raise ValidationError("provider 'name' must be a non-empty string")
    if any(isinstance(p, dict) and p.get("name") == name for p in providers):
        raise ValidationError(f"provider {name!r} already exists")
    providers.append(provider)
    _validate_providers(doc)
    write_doc(path, doc)


def remove_provider(path: Path | str, name: str) -> None:
    """Remove a provider by name and persist the result."""
    doc = read_doc(path)
    providers = _providers(doc)
    kept = [p for p in providers if not (isinstance(p, dict) and p.get("name") == name)]
    if len(kept) == len(providers):
        raise ValidationError(f"provider {name!r} not found")
    doc["providers"] = kept
    _validate_providers(doc)
    write_doc(path, doc)


def remove_model(path: Path | str, provider: str, model: str) -> None:
    """Remove one model from a provider and persist the result.

    A provider must keep at least one model, so removing the last one is
    rejected with a hint to remove the provider instead.
    """
    doc = read_doc(path)
    found = _find_model(doc, provider, model)
    if found is None:
        raise ValidationError(f"model {model!r} not found under provider {provider!r}")
    p, _ = found
    models = [
        m for m in p.get("models") or [] if not (isinstance(m, dict) and m.get("name") == model)
    ]
    if not models:
        raise ValidationError(
            f"provider {provider!r} would have no models left; remove the provider instead"
        )
    p["models"] = models
    _validate_providers(doc)
    write_doc(path, doc)


def _find_model(
    doc: dict[str, Any], provider: str, model: str
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    for p in _providers(doc):
        if isinstance(p, dict) and p.get("name") == provider:
            for m in p.get("models") or []:
                if isinstance(m, dict) and m.get("name") == model:
                    return p, m
    return None


def set_model_enabled(path: Path | str, provider: str, model: str, enabled: bool) -> None:
    """Set a model's enabled flag and persist the config."""
    doc = read_doc(path)
    found = _find_model(doc, provider, model)
    if found is None:
        raise ValidationError(f"model {model!r} not found under provider {provider!r}")
    _, m = found
    m["enabled"] = enabled
    _validate_providers(doc)
    write_doc(path, doc)


def apply_quarantine(path: Path | str, model_keys: list[str]) -> list[str]:
    """Disable listed ``provider/model`` pairs, with a backup and atomic write."""
    target = Path(path)
    doc = read_doc(target)
    changed: list[str] = []
    for key in model_keys:
        provider, separator, model = key.partition("/")
        if not separator or not provider or not model:
            continue
        found = _find_model(doc, provider, model)
        if found is not None:
            _, entry = found
            if entry.get("enabled", True) is not False:
                entry["enabled"] = False
                changed.append(key)
    if not changed:
        return changed
    _validate_providers(doc)
    payload = yaml.safe_dump(doc, sort_keys=False, default_flow_style=False, allow_unicode=True)
    backup = target.with_suffix(target.suffix + ".bak")
    shutil.copy2(target, backup)
    fd, temporary = tempfile.mkstemp(prefix=f".{target.name}.", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return changed


def set_model_context_window(
    path: Path | str, provider: str, model: str, context_window: int | None
) -> None:
    """Set a model's declared context window and persist the config.

    ``None`` clears the declaration. Routing then treats the window as
    unknown and never excludes the model on context (the historical
    behaviour), while the dashboard shows the gap explicitly.
    """
    if context_window is not None and (
        not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or context_window <= 0
    ):
        raise ValidationError(
            f"context_window must be a positive integer or null, got {context_window!r}"
        )
    doc = read_doc(path)
    found = _find_model(doc, provider, model)
    if found is None:
        raise ValidationError(f"model {model!r} not found under provider {provider!r}")
    _, m = found
    if context_window is None:
        m.pop("context_window", None)
    else:
        m["context_window"] = context_window
    _validate_providers(doc)
    write_doc(path, doc)


def apply_free_models(
    path: Path | str, plans: list[Any], disable_missing: bool = False
) -> dict[str, int]:
    """Apply a free-model sync plan to the config and persist it.

    ``plans`` are ``switchboard.free_models.ProviderPlan`` entries; the
    mutated document is validated against the provider schema before it is
    written, so a bad plan leaves the file untouched.
    """
    from switchboard.free_models import apply_sync

    doc = read_doc(path)
    counts = apply_sync(doc, plans, disable_missing=disable_missing)
    _validate_providers(doc)
    write_doc(path, doc)
    return counts


def _find_provider(doc: dict[str, Any], name: str) -> dict[str, Any]:
    for provider in _providers(doc):
        if isinstance(provider, dict) and provider.get("name") == name:
            return provider
    raise ValidationError(f"provider {name!r} not found")


_ALLOWED_PROVIDER_FIELDS = frozenset(
    {
        "cost_tier",
        "base_url",
        "command",
        "models_command",
        "key_env",
        "key_envs",
        "output",
        "answer_path",
        "thinking",
        "strip_patterns",
        "answer_delimiter",
        "env_allowlist",
    }
)
_ALLOWED_MODEL_FIELDS = frozenset(
    {"cost_tier", "rank", "capabilities", "enabled", "context_window"}
)


def update_provider(path: Path | str, name: str, fields: dict[str, Any]) -> None:
    """Edit allowed provider fields; validation rejects bad kinds/field combos."""
    unknown = sorted(set(fields) - _ALLOWED_PROVIDER_FIELDS)
    if unknown:
        raise ValidationError(f"provider update: unknown field(s) {unknown}")
    doc = read_doc(path)
    provider = _find_provider(doc, name)
    provider.update(fields)
    _validate_providers(doc)
    write_doc(path, doc)


def set_model_fields(path: Path | str, provider: str, model: str, fields: dict[str, Any]) -> None:
    """Edit allowed model fields (cost tier, rank, capabilities, context, enabled)."""
    unknown = sorted(set(fields) - _ALLOWED_MODEL_FIELDS)
    if unknown:
        raise ValidationError(f"model update: unknown field(s) {unknown}")
    doc = read_doc(path)
    found = _find_model(doc, provider, model)
    if found is None:
        raise ValidationError(f"model {model!r} not found under provider {provider!r}")
    _, entry = found
    for key, value in fields.items():
        if key == "context_window" and value is None:
            entry.pop("context_window", None)
        else:
            entry[key] = value
    _validate_providers(doc)
    write_doc(path, doc)


def set_top_level_fields(path: Path | str, fields: dict[str, Any]) -> None:
    """Edit top-level settings such as ``spend_caps`` and ``allow_model_pinning``."""
    allowed = {"spend_caps", "allow_model_pinning", "expose_models", "rotation"}
    unknown = sorted(set(fields) - allowed)
    if unknown:
        raise ValidationError(f"settings update: unknown field(s) {unknown}")
    doc = read_doc(path)
    for key, value in fields.items():
        if key == "spend_caps":
            if not isinstance(value, dict) or set(value) != {"ceiling_usd", "window_s"}:
                raise ValidationError("spend_caps must define ceiling_usd and window_s")
            for name in ("ceiling_usd", "window_s"):
                num = value[name]
                if isinstance(num, bool) or not isinstance(num, (int, float)) or float(num) <= 0:
                    raise ValidationError(f"spend_caps.{name} must be a positive number")
        elif key == "rotation":
            if not isinstance(value, dict):
                raise ValidationError("rotation must be a mapping")
        elif not isinstance(value, bool):
            raise ValidationError(f"{key} must be a boolean")
        doc[key] = value
    write_doc(path, doc)
