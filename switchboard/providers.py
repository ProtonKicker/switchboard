"""M1.1 — the provider record: schema, validation, env-only key resolution.

A provider is described by the four axes the router needs (README.md "Model"):
what it *is* (name, kind, base_url), what it *serves* (models + capability
classes), what it *costs* (tier), and *how it authenticates* (an env var name).

Design rules this module enforces:

* **Fail closed.** A malformed record raises ``ValidationError`` naming every
  problem. Nothing is defaulted, nothing is guessed, no half-loaded pool.
* **No unknown fields.** A typo in a config key is an error, not a silent
  no-op that quietly drops a provider's price tier.
* **Keys are names, never values.** A record carries ``key_env`` — the *name*
  of an environment variable. Resolution reads ``os.environ`` (or an injected
  mapping) at call time; nothing here reads or writes a key file, and no
  resolved key is ever stored on a provider, returned in a repr, or logged.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

KIND_LOCAL = "local"
KIND_REMOTE = "remote"
# A local CLI agent run as a subprocess (see exec_upstream.py): no HTTP
# endpoint, so it carries ``command`` instead of ``base_url``.
KIND_EXEC = "exec"
KINDS = frozenset({KIND_LOCAL, KIND_REMOTE, KIND_EXEC})

# The capability classes a model may declare. Fixed set: routing matches
# requirements against these names, so an unknown class is a config bug.
CAPABILITY_CLASSES = frozenset({"text", "vision", "long", "fast", "default"})

# Cost tiers, ordered cheapest first. Routing compares tiers; it never invents
# a price for a model the sheet does not name.
COST_TIERS = ("free", "cheap", "mid", "premium")

# Output contract for exec providers (local CLI agents). ``text`` keeps the
# historical stdout-scraping behaviour; ``json``/``ndjson`` let the CLI emit
# structured events so reasoning and tool chatter can be excluded cleanly.
EXEC_OUTPUT_FORMATS = frozenset({"text", "json", "ndjson"})
EXEC_THINKING_MODES = frozenset({"strip", "error"})
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ANSWER_PATH_PART = re.compile(r"^[A-Za-z0-9_]+$")
_MAX_STRIP_PATTERNS = 16
_MAX_STRIP_PATTERN_LENGTH = 500

_EXEC_FIELDS = frozenset(
    {
        "output",
        "answer_path",
        "thinking",
        "strip_patterns",
        "answer_delimiter",
        "env_allowlist",
    }
)
_PROVIDER_FIELDS = frozenset(
    {
        "name",
        "kind",
        "base_url",
        "command",
        "models_command",
        "models",
        "cost_tier",
        "key_env",
        "key_envs",
        "api_key",
    }
    | _EXEC_FIELDS
)
_MODEL_FIELDS = frozenset(
    {"name", "capabilities", "context_window", "rank", "enabled", "cost_tier"}
)
# base_url (HTTP kinds) and command (exec kind) are required conditionally;
# _parse_provider checks the combination.
_BASE_PROVIDER_FIELDS = frozenset({"name", "kind", "models", "cost_tier"})


class ValidationError(ValueError):
    """A provider record (or a whole file of them) does not match the schema."""


_ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")


def substitute_env(value: object, env: Mapping[str, str]) -> object:
    """Recursively resolve ``${NAME}`` references in strings from ``env``.

    Fail closed: a referenced variable that is unset or empty raises
    ``ValidationError`` naming it. A substituted value may become a provider
    ``api_key``; ``key_env`` (a variable *name*) is left untouched. Non-string
    scalars and collections without references pass through unchanged.
    """
    if isinstance(value, str):
        return _substitute_string(value, env)
    if isinstance(value, dict):
        return {key: substitute_env(item, env) for key, item in value.items()}
    if isinstance(value, list):
        return [substitute_env(item, env) for item in value]
    return value


def _substitute_string(text: str, env: Mapping[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        name = match.group(1)
        resolved = env.get(name)
        if resolved is None or not resolved.strip():
            raise ValidationError(
                f"config references ${{{name}}} but env var {name!r} is unset or empty"
            )
        return resolved

    return _ENV_REF.sub(replace, text)


def _is_str(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


@dataclass(frozen=True)
class Model:
    """One model a provider serves, with the classes it can satisfy.

    ``rank`` is the operator-set capability score (higher = more capable,
    default 0). Routing orders candidates within a cost tier by rank
    descending, so the most capable free model is tried first and a small
    specialist model (e.g. NVIDIA's Bolt) naturally falls to the back of its
    tier — the last-resort free fallback.
    """

    name: str
    capabilities: frozenset[str] = frozenset({"default"})
    context_window: int | None = None
    rank: int = 0
    # When False the model is excluded from routing and the public /v1/models
    # listing, but remains visible (with its on/off state) to the management
    # API and dashboard so operators can re-enable it.
    enabled: bool = True
    # Per-model cost tier overriding the provider's. A provider that serves
    # both paid and free models (a CLI whose lineup mixes :free ids with paid
    # ones) declares one tier per model so routing can prefer the free ones.
    cost_tier: str | None = None

    def __post_init__(self) -> None:
        if not _is_str(self.name):
            raise ValidationError(f"model: name must be a non-empty string, got {self.name!r}")
        if not isinstance(self.capabilities, frozenset):
            raise ValidationError(
                f"model {self.name!r}: capabilities must be a frozenset of classes, "
                f"got {type(self.capabilities).__name__}"
            )
        if not self.capabilities:
            raise ValidationError(f"model {self.name!r}: capabilities must name at least one class")
        unknown = sorted(self.capabilities - CAPABILITY_CLASSES)
        if unknown:
            raise ValidationError(
                f"model {self.name!r}: unknown capability class(es) {unknown}; "
                f"allowed: {sorted(CAPABILITY_CLASSES)}"
            )
        if self.context_window is not None and (
            not isinstance(self.context_window, int)
            or isinstance(self.context_window, bool)
            or self.context_window <= 0
        ):
            raise ValidationError(
                f"model {self.name!r}: context_window must be a positive integer, "
                f"got {self.context_window!r}"
            )
        if not isinstance(self.rank, int) or isinstance(self.rank, bool) or self.rank < 0:
            raise ValidationError(
                f"model {self.name!r}: rank must be a non-negative integer, got {self.rank!r}"
            )
        if not isinstance(self.enabled, bool):
            raise ValidationError(
                f"model {self.name!r}: enabled must be a boolean, got {self.enabled!r}"
            )
        if self.cost_tier is not None and self.cost_tier not in COST_TIERS:
            raise ValidationError(
                f"model {self.name!r}: cost_tier must be one of {list(COST_TIERS)} "
                f"or null, got {self.cost_tier!r}"
            )

    def has(self, capability: str) -> bool:
        """True when this model can serve a request in ``capability``."""
        return capability in self.capabilities


def _validate_exec_output_fields(provider: Provider) -> None:
    """Validate the exec-only output and env-isolation fields."""
    where = f"provider {provider.name!r}"
    defaults = {
        "output": "text",
        "answer_path": None,
        "thinking": "strip",
        "strip_patterns": (),
        "answer_delimiter": None,
        "env_allowlist": (),
    }
    if provider.kind != KIND_EXEC:
        for field_name, default in defaults.items():
            if getattr(provider, field_name) != default:
                raise ValidationError(f"{where}: {field_name!r} is only valid for kind 'exec'")
        return
    if provider.output not in EXEC_OUTPUT_FORMATS:
        raise ValidationError(
            f"{where}: 'output' must be one of {sorted(EXEC_OUTPUT_FORMATS)}, "
            f"got {provider.output!r}"
        )
    if provider.thinking not in EXEC_THINKING_MODES:
        raise ValidationError(
            f"{where}: 'thinking' must be one of {sorted(EXEC_THINKING_MODES)}, "
            f"got {provider.thinking!r}"
        )
    if provider.answer_path is not None:
        if not _is_str(provider.answer_path) or not all(
            _ANSWER_PATH_PART.match(part) for part in provider.answer_path.split(".")
        ):
            raise ValidationError(
                f"{where}: 'answer_path' must be a dot-separated path of names/indices, "
                f"got {provider.answer_path!r}"
            )
        if provider.output == "text":
            raise ValidationError(f"{where}: 'answer_path' requires output 'json' or 'ndjson'")
    if provider.answer_delimiter is not None and not _is_str(provider.answer_delimiter):
        raise ValidationError(f"{where}: 'answer_delimiter' must be a non-empty string or null")
    if not isinstance(provider.strip_patterns, tuple):
        raise ValidationError(f"{where}: 'strip_patterns' must be a list of regex strings")
    if len(provider.strip_patterns) > _MAX_STRIP_PATTERNS:
        raise ValidationError(
            f"{where}: 'strip_patterns' allows at most {_MAX_STRIP_PATTERNS} entries"
        )
    for pattern in provider.strip_patterns:
        if not isinstance(pattern, str) or not pattern or len(pattern) > _MAX_STRIP_PATTERN_LENGTH:
            raise ValidationError(
                f"{where}: 'strip_patterns' entries must be non-empty strings "
                f"of at most {_MAX_STRIP_PATTERN_LENGTH} characters"
            )
        try:
            re.compile(pattern)
        except re.error as exc:
            raise ValidationError(f"{where}: invalid strip pattern {pattern!r}: {exc}") from exc
    if not isinstance(provider.env_allowlist, tuple):
        raise ValidationError(f"{where}: 'env_allowlist' must be a list of env var names")
    for name in provider.env_allowlist:
        if not isinstance(name, str) or not ENV_NAME.match(name):
            raise ValidationError(
                f"{where}: 'env_allowlist' entries must be plain env var names, got {name!r}"
            )


@dataclass(frozen=True)
class Provider:
    """A validated upstream: what it is, what it serves, what it costs.

    ``key_env`` is the *name* of the environment variable holding this
    provider's API key. The key itself is never a field, so it cannot leak
    through ``repr``, ``asdict``, a log line, or a ``.yaml`` dump.
    """

    name: str
    kind: str
    base_url: str | None
    models: tuple[Model, ...]
    cost_tier: str
    key_env: str | None = None
    api_key: str | None = field(default=None, repr=False, compare=False)
    # exec kind only: argv template. ``{prompt}`` (and ``{model}``) are
    # substituted; when no element carries ``{prompt}`` the prompt is piped
    # to stdin instead.
    command: tuple[str, ...] | None = None
    # exec kind only: argv that prints the CLI's model lineup, one per line.
    # ``switchboard sync-free`` runs it to keep the free models current.
    models_command: tuple[str, ...] | None = None
    # exec kind only: how to read the CLI's answer (see exec_output.py).
    output: str = "text"
    answer_path: str | None = None
    thinking: str = "strip"
    strip_patterns: tuple[str, ...] = ()
    answer_delimiter: str | None = None
    env_allowlist: tuple[str, ...] = ()
    # Additional env var names holding fallback keys for the same upstream.
    # On a key-shaped failure (401 auth, 402 credits, 429 rate limit) the
    # router parks the failed key, advances the cursor, and retries the next
    # key of the SAME provider before it fails over to another provider.
    # `key_env` remains the primary; entries here are the rotation pool.
    key_envs: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValidationError(f"provider: name must be a non-empty string, got {self.name!r}")
        if self.kind not in KINDS:
            raise ValidationError(
                f"provider {self.name!r}: kind must be one of {sorted(KINDS)}, got {self.kind!r}"
            )
        if self.kind == KIND_EXEC:
            if not isinstance(self.command, tuple) or not self.command:
                raise ValidationError(
                    f"provider {self.name!r}: exec providers require a non-empty 'command'"
                )
            if not all(isinstance(part, str) for part in self.command) or not self.command[0]:
                raise ValidationError(
                    f"provider {self.name!r}: 'command' must be argv strings starting "
                    "with the binary"
                )
            if self.base_url is not None:
                raise ValidationError(
                    f"provider {self.name!r}: exec providers take 'command', not 'base_url'"
                )
            if self.models_command is not None and (
                not isinstance(self.models_command, tuple) or not self.models_command
            ):
                raise ValidationError(
                    f"provider {self.name!r}: 'models_command' must be a non-empty argv list"
                )
            if self.models_command is not None and (
                not all(isinstance(part, str) for part in self.models_command)
                or not self.models_command[0]
            ):
                raise ValidationError(
                    f"provider {self.name!r}: 'models_command' must be argv strings "
                    "starting with the binary"
                )
            if self.key_env is not None or self.api_key is not None or self.key_envs:
                raise ValidationError(f"provider {self.name!r}: exec providers do not use API keys")
        else:
            if not isinstance(self.base_url, str) or not self.base_url.strip():
                raise ValidationError(
                    f"provider {self.name!r}: base_url must be a non-empty string"
                )
            if self.command is not None:
                raise ValidationError(
                    f"provider {self.name!r}: 'command' is only valid for kind 'exec'"
                )
            if self.models_command is not None:
                raise ValidationError(
                    f"provider {self.name!r}: 'models_command' is only valid for kind 'exec'"
                )
        _validate_exec_output_fields(self)
        if not isinstance(self.models, tuple) or not self.models:
            raise ValidationError(f"provider {self.name!r}: models must be a non-empty list")
        if not all(isinstance(model, Model) for model in self.models):
            raise ValidationError(f"provider {self.name!r}: models must contain Model entries")
        if self.cost_tier not in COST_TIERS:
            raise ValidationError(
                f"provider {self.name!r}: cost_tier must be one of {list(COST_TIERS)}, "
                f"got {self.cost_tier!r}"
            )
        if self.key_env is not None and (
            not isinstance(self.key_env, str) or not self.key_env.strip()
        ):
            raise ValidationError(
                f"provider {self.name!r}: key_env must be a non-empty env var name or null"
            )
        if self.api_key is not None and (not isinstance(self.api_key, str) or not self.api_key):
            raise ValidationError(
                f"provider {self.name!r}: api_key must be a non-empty string or null"
            )
        if not isinstance(self.key_envs, tuple) or any(
            not isinstance(name, str) or ENV_NAME.fullmatch(name) is None for name in self.key_envs
        ):
            raise ValidationError(
                f"provider {self.name!r}: key_envs must be a list of env var names"
            )
        if len(self.key_envs) != len(set(self.key_envs)):
            raise ValidationError(f"provider {self.name!r}: key_envs must not repeat a name")
        if self.key_env is not None and self.key_env in self.key_envs:
            raise ValidationError(
                f"provider {self.name!r}: key_env must not repeat an entry of key_envs"
            )

    def model(self, name: str) -> Model | None:
        """The model with this exact name, or None."""
        for model in self.models:
            if model.name == name:
                return model
        return None

    def tier_of(self, model: Model) -> str:
        """The cost tier routing uses for ``model``: its own, else the provider's."""
        return model.cost_tier or self.cost_tier

    def resolve_keys(self, env: Mapping[str, str] | None = None) -> list[str]:
        """All configured API keys for this provider, primary first.

        An inline ``api_key`` (already resolved from ``${VAR}`` at load time)
        is the whole list — it is an alternate to ``key_env``/``key_envs``, not
        an additional one. Otherwise ``key_env`` names the primary environment
        variable and ``key_envs`` the rotation pool, each read at call time.
        Empty when nothing is configured: the caller must treat that as
        "unusable", never as "no auth needed". Key material is returned to the
        caller and stored nowhere.
        """
        if self.api_key:
            return [self.api_key]
        source = os.environ if env is None else env
        keys: list[str] = []
        if self.key_env:
            primary = source.get(self.key_env)
            if primary:
                keys.append(primary)
        for name in self.key_envs:
            value = source.get(name)
            if value:
                keys.append(value)
        return keys

    def resolve_key(self, env: Mapping[str, str] | None = None) -> str | None:
        """The primary API key for this provider, or None when unset.

        Equivalent to ``resolve_keys(env)[0]``; kept for callers that need a
        single key (single-key providers behave exactly as before).
        """
        keys = self.resolve_keys(env)
        return keys[0] if keys else None


def _parse_model(raw: object, where: str) -> Model:
    if not isinstance(raw, dict):
        raise ValidationError(f"{where}: model entry must be a mapping, got {type(raw).__name__}")
    unknown = sorted(set(raw) - _MODEL_FIELDS)
    if unknown:
        raise ValidationError(f"{where}: unknown model field(s) {unknown}")
    if "name" not in raw:
        raise ValidationError(f"{where}: missing required field 'name'")
    name = raw["name"]
    if not _is_str(name):
        raise ValidationError(f"{where}: 'name' must be a non-empty string, got {name!r}")
    caps_raw = raw.get("capabilities", ["default"])
    if isinstance(caps_raw, str) or not isinstance(caps_raw, list):
        raise ValidationError(f"{where}: 'capabilities' must be a list of classes")
    if not caps_raw:
        raise ValidationError(f"{where}: 'capabilities' must not be empty")
    caps: set[str] = set()
    for cap in caps_raw:
        if not isinstance(cap, str):
            raise ValidationError(f"{where}: capability entries must be strings, got {cap!r}")
        if cap not in CAPABILITY_CLASSES:
            raise ValidationError(
                f"{where}: unknown capability class {cap!r}; allowed: {sorted(CAPABILITY_CLASSES)}"
            )
        caps.add(cap)
    ctx_raw = raw.get("context_window")
    context_window: int | None = None
    if ctx_raw is not None:
        if not isinstance(ctx_raw, int) or isinstance(ctx_raw, bool) or ctx_raw <= 0:
            raise ValidationError(
                f"{where}: 'context_window' must be a positive integer, got {ctx_raw!r}"
            )
        context_window = ctx_raw
    rank_raw = raw.get("rank", 0)
    if not isinstance(rank_raw, int) or isinstance(rank_raw, bool) or rank_raw < 0:
        raise ValidationError(f"{where}: 'rank' must be a non-negative integer, got {rank_raw!r}")
    tier_raw = raw.get("cost_tier")
    if tier_raw is not None and tier_raw not in COST_TIERS:
        raise ValidationError(
            f"{where}: 'cost_tier' must be one of {list(COST_TIERS)} or null, got {tier_raw!r}"
        )
    return Model(
        name,
        frozenset(caps),
        context_window=context_window,
        rank=rank_raw,
        enabled=raw.get("enabled", True),
        cost_tier=tier_raw,
    )


def _parse_provider(raw: object, where: str) -> Provider:
    if not isinstance(raw, dict):
        raise ValidationError(
            f"{where}: provider entry must be a mapping, got {type(raw).__name__}"
        )
    unknown = sorted(set(raw) - _PROVIDER_FIELDS)
    if unknown:
        raise ValidationError(f"{where}: unknown field(s) {unknown}")
    missing = sorted(_BASE_PROVIDER_FIELDS - set(raw))
    kind = raw.get("kind")
    if kind == KIND_EXEC:
        if "command" not in raw:
            missing.append("command")
    elif "base_url" not in raw:
        missing.append("base_url")
    if missing:
        raise ValidationError(f"{where}: missing required field(s) {missing}")

    name = raw["name"]
    if not _is_str(name):
        raise ValidationError(f"{where}: 'name' must be a non-empty string, got {name!r}")
    if not isinstance(kind, str):
        raise ValidationError(f"{where}: 'kind' must be a string, got {kind!r}")
    base_url = raw.get("base_url")
    if base_url is not None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValidationError(
                f"{where}: 'base_url' must be a non-empty string, got {base_url!r}"
            )
        base_url = base_url.strip()
    elif kind != KIND_EXEC:
        raise ValidationError(f"{where}: 'base_url' must be a non-empty string, got {base_url!r}")
    command_raw = raw.get("command")
    command: tuple[str, ...] | None = None
    if command_raw is not None:
        if not isinstance(command_raw, list) or not command_raw:
            raise ValidationError(f"{where}: 'command' must be a non-empty list of strings")
        for index, part in enumerate(command_raw):
            if not isinstance(part, str) or (index == 0 and not part):
                raise ValidationError(
                    f"{where}: 'command' must be argv strings starting with the binary, "
                    f"got {part!r}"
                )
        command = tuple(command_raw)
    models_command_raw = raw.get("models_command")
    models_command: tuple[str, ...] | None = None
    if models_command_raw is not None:
        if not isinstance(models_command_raw, list) or not models_command_raw:
            raise ValidationError(f"{where}: 'models_command' must be a non-empty list of strings")
        for index, part in enumerate(models_command_raw):
            if not isinstance(part, str) or (index == 0 and not part):
                raise ValidationError(
                    f"{where}: 'models_command' must be argv strings starting with the "
                    f"binary, got {part!r}"
                )
        models_command = tuple(models_command_raw)
    cost_tier = raw["cost_tier"]
    if not isinstance(cost_tier, str):
        raise ValidationError(f"{where}: 'cost_tier' must be a string, got {cost_tier!r}")

    models_raw = raw["models"]
    if not isinstance(models_raw, list):
        raise ValidationError(f"{where}: 'models' must be a list, got {type(models_raw).__name__}")
    if not models_raw:
        raise ValidationError(f"{where}: 'models' must not be empty")
    models = tuple(
        _parse_model(entry, f"{where} models[{index}]") for index, entry in enumerate(models_raw)
    )

    key_env = raw.get("key_env")
    if key_env is not None and (not isinstance(key_env, str) or not key_env.strip()):
        raise ValidationError(f"{where}: 'key_env' must be a non-empty env var name or null")
    key_envs_raw = raw.get("key_envs")
    if key_envs_raw is None:
        key_envs = ()
    elif not isinstance(key_envs_raw, list) or any(
        not isinstance(name, str) or not name.strip() for name in key_envs_raw
    ):
        raise ValidationError(f"{where}: 'key_envs' must be a list of env var names")
    else:
        key_envs = tuple(key_envs_raw)

    api_key = raw.get("api_key")
    if api_key is not None and (not isinstance(api_key, str) or not api_key):
        raise ValidationError(f"{where}: 'api_key' must be a non-empty string or null")

    def _string_list(key: str) -> tuple[str, ...]:
        value = raw.get(key)
        if value is None:
            return ()
        if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
            raise ValidationError(f"{where}: {key!r} must be a list of strings")
        return tuple(value)

    return Provider(
        name=name,
        kind=kind,
        base_url=base_url,
        models=models,
        cost_tier=cost_tier,
        key_env=key_env,
        key_envs=key_envs,
        api_key=api_key,
        command=command,
        models_command=models_command,
        output=raw.get("output", "text"),
        answer_path=raw.get("answer_path"),
        thinking=raw.get("thinking", "strip"),
        strip_patterns=_string_list("strip_patterns"),
        answer_delimiter=raw.get("answer_delimiter"),
        env_allowlist=_string_list("env_allowlist"),
    )


def parse_providers(raw: object) -> list[Provider]:
    """Validate a provider collection (mapping or list) into ``Provider``s.

    Accepts either the file shape (``{"providers": [...]}``) or a bare list.
    Every problem is collected before raising, so one run names all of them.
    """
    if isinstance(raw, dict):
        if set(raw) - {"providers"}:
            raise ValidationError(f"unknown top-level field(s) {sorted(set(raw) - {'providers'})}")
        raw = raw.get("providers")
    if not isinstance(raw, list):
        raise ValidationError(f"providers must be a list, got {type(raw).__name__}")

    errors: list[str] = []
    providers: list[Provider] = []
    seen: dict[str, int] = {}
    for index, entry in enumerate(raw):
        where = f"providers[{index}]"
        try:
            provider = _parse_provider(entry, where)
        except ValidationError as error:
            errors.append(str(error))
            continue
        if provider.name in seen:
            errors.append(
                f"{where}: duplicate provider name {provider.name!r} "
                f"(first seen at providers[{seen[provider.name]}])"
            )
            continue
        seen[provider.name] = index
        providers.append(provider)
    if errors:
        raise ValidationError("; ".join(errors))
    return providers


def load_providers(path: Path | str) -> list[Provider]:
    """Read and validate a provider YAML file. Never partially loads."""
    text = Path(path).read_text()
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ValidationError(f"{path}: invalid YAML: {error}") from error
    return parse_providers(raw)


def pool_context_window(providers: Sequence[Provider]) -> dict[str, Any]:
    """The largest context window most of the pool can actually serve.

    Sorts the declared windows of enabled models descending and takes the
    value at the majority position: the biggest size at which *most*
    models still fit. Undeclared (unknown) windows are excluded from the
    vote rather than assumed, and ``declared``/``models`` report the
    coverage so a thin data set is visible instead of silently inflating
    the number. Returns ``window: None`` when nothing is declared.
    """
    declared = sorted(
        (
            model.context_window
            for provider in providers
            for model in provider.models
            if model.enabled and model.context_window
        ),
        reverse=True,
    )
    total = sum(len(provider.models) for provider in providers)
    if not declared:
        return {"window": None, "declared": 0, "models": total}
    # Strict majority: the size must be servable by more than half of the
    # models that declared a window, so an even split can't inflate it.
    majority = len(declared) // 2 + 1
    return {"window": declared[majority - 1], "declared": len(declared), "models": total}
