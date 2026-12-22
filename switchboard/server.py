"""PLAN 2.1 — OpenAI-compatible proxy (non-streaming).

stdlib-only ``http.server``. Routes:
- GET  /v1/models          -> OpenAI-style model list from the loaded pool
- POST /v1/chat/completions -> select a provider, cost-gate, forward, return JSON

Routing uses M1.2 capability selection and M1.3 availability choice. Cost uses
M1.4 and fails closed: an unroutable or over-ceiling request is rejected before
any upstream call is made. Upstream HTTP is injected for tests; no live network
is required by the unit tests.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast
from urllib import error as urlerror
from urllib import request as urlrequest
from urllib.parse import parse_qs, urlsplit, urlunsplit

from switchboard.anthropic import AnthropicConfig, process_messages
from switchboard.auth import (
    AUTH_MODE_KEYS,
    AUTH_MODE_SINGLE,
    AuthKeyError,
    KeyStore,
    load_store,
)
from switchboard.availability import (
    DEFAULT_EPSILON,
    DEFAULT_HEALTH_FLOOR,
    BreakerState,
    Member,
    breaker_transition,
    choose,
)
from switchboard.canary import CanaryMonitor
from switchboard.configfile import (
    set_model_enabled,
    set_model_fields,
)
from switchboard.cost import (
    UserSpendError,
    Window,
    estimate_tokens,
    expected_cost,
    gate,
    user_gate,
)
from switchboard.dashboard import (
    collect_dashboard_data,
    history_page,
    load_rows,
    render_dashboard_html,
)
from switchboard.exec_upstream import call_upstream, classify_exec_failure
from switchboard.logging import default_logger
from switchboard.price_overrides import (
    effective_sheet,
    resolve_overrides_path,
    save_overrides,
)
from switchboard.prices import Price
from switchboard.providers import Provider, ValidationError, pool_context_window
from switchboard.routing import (
    Candidate,
    RoutingError,
    required_class,
    select_models,
    sort_by_mode,
)

Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, Any]]
Clock = Callable[[], float]
Rng = Any  # object with random() -> float, like random.Random
LATENCY_WINDOW_SIZE = 100

# Minimum samples before a model's latency participates in the balanced
# tiebreak. A single attempt is mostly jitter and queue position; once a
# model has measured a full handful of requests its p50 is worth trusting.
LATENCY_MIN_SAMPLES = 5


class _SSEStream:
    """A live SSE response body, consumed incrementally by the proxy handler."""

    def __init__(self, response: Any, first: bytes | None = None):
        self.response = response
        # ``first`` is a chunk already consumed by the transport's liveness
        # probe (see _http_transport); re-emit it before the live stream.
        self._pending = first
        self.received = bytearray(first or b"")

    def __iter__(self) -> Iterator[bytes]:
        if self._pending is not None:
            yield self._pending
            self._pending = None
        while True:
            read = getattr(self.response, "read1", None) or self.response.read
            chunk = read(8192)
            if not chunk:
                return
            self.received.extend(chunk)
            yield chunk

    def close(self) -> None:
        self.response.close()


class _SSEClientDisconnect(Exception):
    """The downstream client stopped accepting relayed SSE bytes."""


# Capacity-shaped 4xx: upstream too busy, request too large for that model.
# These are retryable against a different ranked candidate; a genuine
# client error (auth, bad payload) still passes through untouched.
_CAPACITY_RE = re.compile(
    r"rate limit|too many requests|overloaded|capacity|context length|"
    r"maximum context|payload too large|token limit|resource exhausted",
    re.IGNORECASE,
)


def latency_percentiles(samples: Sequence[float]) -> dict[str, float | int]:
    """Summarize samples using linearly interpolated percentiles."""
    if not samples:
        return {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}
    ordered = sorted(samples)

    def percentile(fraction: float) -> float:
        position = (len(ordered) - 1) * fraction
        lower = int(position)
        upper = min(lower + 1, len(ordered) - 1)
        return float(ordered[lower] + (ordered[upper] - ordered[lower]) * (position - lower))

    return {
        "p50": percentile(0.5),
        "p95": percentile(0.95),
        "p99": percentile(0.99),
        "n": len(ordered),
    }


def _health_label(ok: int, total: int) -> str:
    """Map a request log's success ratio to a health label.

    ``healthy`` when every logged request succeeded, ``degraded`` when some
    failed, ``unknown`` when nothing has been logged for the model yet.
    """
    if total <= 0:
        return "unknown"
    return "healthy" if ok == total else "degraded"


def model_health_over_log(
    providers: Sequence[Provider], log_path: Path | str | None = None
) -> list[dict[str, Any]]:
    """Per-model health and latency percentiles computed over the request log.

    Reads the JSON-lines request log (the same ``server.log`` the dashboard
    reads, resolved from ``SWITCHBOARD_LOG_FILE`` when ``log_path`` is omitted)
    and groups kept records by the model the request was routed to. Each entry
    reports the configured provider, the observed request count, success rate,
    latency percentiles (:func:`latency_percentiles`) and a ``health`` label
    derived from the success ratio. Models are listed in pool order; a model
    with no log records is reported as ``unknown`` with zeroed counters so the
    surface is stable across restarts. A missing or unreadable log yields the
    zeroed view for every configured model.
    """
    rows = load_rows(log_path)
    by_model: dict[str, list[Any]] = {}
    for record in rows:
        by_model.setdefault(record.model, []).append(record)

    seen: set[str] = set()
    health: list[dict[str, Any]] = []
    for provider in providers:
        for model in provider.models:
            name = model.name
            if name in seen:
                continue
            seen.add(name)
            group = sorted(by_model.get(name, []), key=lambda record: record.ts, reverse=True)[:100]
            total = len(group)
            ok = sum(1 for record in group if record.outcome == "ok")
            measured = sum(1 for record in group if record.outcome != "client_disconnect")
            samples = [record.latency_ms for record in group]
            percentiles = latency_percentiles(samples)
            health.append(
                {
                    "model": name,
                    "provider": provider.name,
                    "requests": total,
                    "success_rate": (ok / measured) if measured else 0.0,
                    "health": _health_label(ok, measured),
                    "latency_ms": percentiles,
                }
            )
    return health


class _DeterministicRng:
    def random(self) -> float:
        return 0.99


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass
class ProxyConfig:
    providers: Sequence[Provider]
    sheet: Mapping[str, Price]
    ceiling_usd: float = 1.0
    window_s: float = 3600.0
    now: Clock = lambda: 0.0
    rng: Rng = None
    env: Mapping[str, str] = field(default_factory=dict)
    timeout_s: float = 30.0
    provider_failure_ttl_s: float = 900.0
    timeout_budgets: Mapping[str, float] = field(default_factory=dict)
    exec_max_concurrent: int = 3
    exec_queue_timeout_s: float = 30.0
    exec_semaphore: threading.BoundedSemaphore = field(init=False, repr=False, compare=False)
    breaker_failure_threshold: int = 3
    breaker_cooldown_s: float = 30.0
    breaker_states: dict[str, BreakerState] = field(default_factory=dict, repr=False)
    provider_failures: dict[str, dict[str, Any]] = field(default_factory=dict, repr=False)
    latency_windows: dict[str, deque[float]] = field(default_factory=dict, repr=False)
    health_floor: float = DEFAULT_HEALTH_FLOOR
    epsilon: float = DEFAULT_EPSILON
    # PLAN 9.1: ε-greedy exploration rate for free-tier models.
    # Default 0.1 means ~10% of free-tier requests explore among capable models.
    free_epsilon: float = 0.1
    # Cost/speed routing: "balanced" keeps the cost-tier order and, within a
    # tier, prefers the observed-fastest model (latency_windows feed the
    # tiebreak); "cost" ignores latency and uses the historical M1.2 ranking
    # only. With no observed latency the two modes behave identically, so
    # "balanced" is a safe default.
    routing_mode: str = "balanced"
    # PLAN 10.1: provider rotation. When enabled, the free tier cycles
    # through equal-tier candidates (weighted by rank) instead of always
    # picking the top one, and a 429 from an upstream parks that provider in
    # ``throttled_until`` for ``rotation_backoff_s`` so bursty limits are
    # spread across the pool instead of hammering one upstream.
    rotation_enabled: bool = True
    rotation_weighted: bool = True
    rotation_backoff_s: float = 30.0
    rotation_cursors: dict[tuple[str, str], int] = field(default_factory=dict, repr=False)
    throttled_until: dict[str, float] = field(default_factory=dict, repr=False)
    # PLAN 11: multi-key rotation. ``key_cursors`` holds a per-provider index
    # of which fallback key the NEXT request should start from (round-robin
    # across requests); ``key_backoff`` parks a (provider, key) pair that just
    # failed with 401/402/429 until ``now + rotation_backoff_s`` so bursty
    # limits spread across the pool of keys instead of hammering one account.
    key_cursors: dict[str, int] = field(default_factory=dict, repr=False)
    key_backoff: dict[tuple[str, str], float] = field(default_factory=dict, repr=False)
    # in-memory spend ledger: {"model","tokens_in","tokens_out","ts"}
    ledger: list[dict[str, object]] = field(default_factory=list)
    # PLAN 5.2: per-user ceiling + window, from config auth.caps_per_user.
    # ``None`` disables per-user enforcement (single mode keeps the shared
    # budget above, behaviour unchanged). Both must be positive when set.
    per_user_ceiling_usd: float | None = None
    per_user_window_s: float | None = None
    # in-memory per-user spend ledger: {"user","model","tokens_in","tokens_out","ts"}
    user_ledger: list[dict[str, object]] = field(default_factory=list)
    # PLAN 5.1: "single" (shared bearer token, default) or "keys" (per-user
    # store). Fail closed: anything else resolves to no authenticated user.
    auth_mode: str = AUTH_MODE_SINGLE
    # path to the on-disk config file (set by load_config); used by the
    # management API to persist provider/model edits
    config_path: str | None = None
    # path to the per-user key store; only meaningful when auth_mode == "keys"
    keys_file: str | None = None
    # injected key store (tests); when None in keys mode the server opens
    # keys_file lazily on first use, so a missing file is a 401, not a crash
    key_store: KeyStore | None = field(default=None, repr=False, compare=False)
    # authenticated user for the request being served; set by the auth layer
    # before the handler runs, never logged
    current_user: str | None = field(default=None, repr=False, compare=False)
    canary: Mapping[str, Any] = field(default_factory=dict)
    canary_monitor: CanaryMonitor | None = field(default=None, repr=False, compare=False)
    # PLAN 8.2: optional decision model config {model, provider, enabled};
    # ``None`` disables the decision model plug-in.
    decision_model: Mapping[str, object] | None = None
    decider_model: str = "perplexity/pplx-decider-v1.3:free"
    # Whether GET /v1/models reveals the pool. When False the endpoint answers
    # with the routing pseudo-model "auto" only, so clients cannot enumerate
    # upstream models while the router still ignores explicit model names.
    expose_models: bool = True
    # opt-in: let clients name an exact model; default is auto-only routing.
    allow_model_pinning: bool = False

    def __post_init__(self) -> None:
        self.exec_semaphore = threading.BoundedSemaphore(self.exec_max_concurrent)
        if self.rng is None:
            self.rng = _DeterministicRng()
        if not self.timeout_budgets:
            self.timeout_budgets = {
                name: self.timeout_s for name in ("text", "vision", "long", "fast", "default")
            }
        if self.canary.get("enabled") and self.canary_monitor is None:
            self.canary_monitor = CanaryMonitor(
                p95_ms=float(self.canary["p95_ms"]),
                success_min=float(self.canary["success_min"]),
            )


def _json_error(message: str, type_: str, code: str | None = None) -> dict[str, Any]:
    err: dict[str, Any] = {"message": message, "type": type_}
    if code is not None:
        err["code"] = code
    return {"error": err}


_AUTH_ENV = "SWITCHBOARD_AUTH_TOKEN"
_BEARER_PREFIX = "Bearer "


def _expected_token(env: Mapping[str, str]) -> str:
    """Return the configured bearer token, or "" when unset/empty (fail-closed).

    The token is read from the injected ``env`` mapping (tests) and falls back
    to the process environment so ``SWITCHBOARD_AUTH_TOKEN`` works at runtime.
    The value is never hardcoded, committed, or logged.
    """
    token = env.get(_AUTH_ENV)
    if token is None:
        token = os.environ.get(_AUTH_ENV, "")
    return token or ""


def _extract_bearer(header: str | None) -> str | None:
    """Return the token from an ``Authorization: Bearer <token>`` header.

    Returns ``None`` when the header is missing, uses the wrong scheme, or
    carries an empty token.
    """
    if header is None:
        return None
    if not header.startswith(_BEARER_PREFIX):
        return None
    token = header[len(_BEARER_PREFIX) :]
    if not token:
        return None
    return token


def _query_token(path: str) -> str | None:
    """Return the ``token`` query parameter from a request path, if present.

    Only the first ``token`` value is used. The value is for authentication
    only; it is never logged or echoed back.
    """
    params = parse_qs(urlsplit(path).query)
    values = params.get("token")
    if values:
        return values[0]
    return None


def _query_param(path: str, key: str, default: str = "") -> str:
    """First value of a query parameter, or ``default`` when absent."""
    values = parse_qs(urlsplit(path).query).get(key)
    if values:
        return values[0]
    return default


def _token_matches(presented: str, expected: str) -> bool:
    """Constant-time token comparison; never uses ``==``."""
    if not expected:
        return False
    return hmac.compare_digest(presented, expected)


def _auth_mode_label(config: ProxyConfig) -> str:
    """The /health auth label. Never discloses key material or key counts."""
    if config.auth_mode == AUTH_MODE_KEYS:
        return "keys"
    return "bearer" if _expected_token(config.env) else "disabled"


def _active_provider_failures(config: ProxyConfig) -> dict[str, dict[str, Any]]:
    now = config.now()
    active: dict[str, dict[str, Any]] = {}
    for name, failure in config.provider_failures.items():
        age_s = now - float(failure.get("timestamp", now))
        if age_s <= config.provider_failure_ttl_s:
            active[name] = {
                **failure,
                "age_ms": max(0.0, age_s * 1000),
                "ttl_s": config.provider_failure_ttl_s,
            }
    return active


def _health_lanes(
    providers: Sequence[Provider],
    models: Sequence[Mapping[str, Any]],
    failures: Mapping[str, Mapping[str, Any]],
    breakers: Mapping[str, str],
    failure_ttl_s: float,
) -> list[dict[str, Any]]:
    """Compact provider summary derived only from /health's existing signals."""
    rows_by_provider: dict[str, list[Mapping[str, Any]]] = {}
    for row in models:
        rows_by_provider.setdefault(str(row.get("provider", "")), []).append(row)
    lanes = []
    for provider in providers:
        rows = rows_by_provider.get(provider.name, [])
        healthy = sum(row.get("health") == "healthy" for row in rows)
        state = "ok"
        retry = 0
        # Model failures quarantine only that model; report a lane quarantine
        # while any configured model remains quarantined.
        quarantines = []
        for model in provider.models:
            key = f"{provider.name}/{model.name}"
            if breakers.get(key) == "open":
                quarantines.append(("quarantined", 0))
            failure = failures.get(key)
            if failure:
                remaining = max(0, int(failure_ttl_s - float(failure.get("age_ms", 0)) / 1000))
                if remaining:
                    quarantines.append(("quarantined", remaining))
        provider_failure = failures.get(provider.name)
        if provider_failure:
            classification = str(provider_failure.get("classification", "transient"))
            if classification in {
                "needs_auth",
                "out_of_credits",
                "rate_limited",
                "timeout",
                "transient",
            }:
                # An open provider breaker is the stronger operational signal
                # for transient/timeout failures; auth/credit/rate-limit
                # classifications remain the more actionable explanation.
                if (
                    classification in {"transient", "timeout"}
                    and breakers.get(provider.name) == "open"
                ):
                    state = "open_breaker"
                else:
                    state = classification
        elif breakers.get(provider.name) == "open":
            state = "open_breaker"
        elif quarantines:
            state = "quarantined"
            retry = max(rem for _, rem in quarantines)
        lanes.append(
            {
                "name": provider.name,
                "state": state,
                "retry_in_s": retry,
                "healthy_models": healthy,
                "total_models": len(provider.models),
            }
        )
    return lanes


MAX_JSON_BODY_BYTES = 262_144


def _read_json_body(handler: BaseHTTPRequestHandler) -> dict[str, Any]:
    try:
        length = int(handler.headers.get("Content-Length", "0") or "0")
    except ValueError as exc:
        raise ValueError("invalid Content-Length") from exc
    if length < 0:
        raise ValueError("invalid Content-Length")
    if length > MAX_JSON_BODY_BYTES:
        raise ValueError("request body exceeds 256 KB limit")
    raw = handler.rfile.read(length) if length > 0 else b""
    if not raw:
        raise ValueError("request body is required")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("invalid JSON body") from exc
    if not isinstance(payload, dict):
        raise ValueError("request body must be a JSON object")
    return payload


def _infer_class(payload: Mapping[str, Any]) -> str:
    explicit = payload.get("x_switchboard_class")
    if explicit is not None:
        if not isinstance(explicit, str):
            raise RoutingError("x_switchboard_class must be a string")
        return required_class({"class": explicit})
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and part.get("type") == "image_url":
                        return "vision"
    # default to text; routing requires an explicit class
    return "text"


def _resolve_model_name(payload: Mapping[str, Any]) -> str | None:
    """An explicit model request, or None for auto routing."""
    model = payload.get("model")
    if isinstance(model, str) and model.strip() and model.strip().lower() != "auto":
        return model.strip()
    return None


def _provider_for_model(providers: Sequence[Provider], model_name: str) -> Candidate | None:
    for provider in providers:
        model = provider.model(model_name)
        if model is not None:
            return Candidate(provider=provider.name, cost_tier=provider.tier_of(model), model=model)
    return None


def _candidates_for_class(providers: Sequence[Provider], class_name: str) -> list[Candidate]:
    return select_models(providers, {"class": class_name})


def _latency_p50_map(config: ProxyConfig) -> dict[tuple[str, str], float]:
    """Observed p50 latency per (provider, model) for the balanced tiebreak.

    Built from the in-memory ``latency_windows`` that every upstream attempt
    feeds (:meth:`_Handler._record_latency`). A model is included only once it
    has :data:`LATENCY_MIN_SAMPLES` samples — a cold model or one with a
    single lucky/unlucky attempt does not move the ranking. Everything else is
    simply absent; ``sort_by_mode`` treats it as "sort last within its tier".
    """
    if not config.latency_windows:
        return {}
    observed: dict[tuple[str, str], float] = {}
    for provider in config.providers:
        for model in provider.models:
            samples = config.latency_windows.get(f"{provider.name}/{model.name}")
            if samples and len(samples) >= LATENCY_MIN_SAMPLES:
                observed[(provider.name, model.name)] = latency_percentiles(samples)["p50"]
    return observed


def _model_breaker_key(candidate: Candidate) -> str:
    return f"{candidate.provider}/{candidate.model.name}"


def _estimate_tokens(payload: Mapping[str, Any]) -> int:
    """Rough input-token estimate for pre-flight context sizing.

    Chat messages dominate the payload; sum message text at ~4 chars/token
    (CJK-heavy text under-counts, which is safe: it biases toward
    smaller models being filtered out only when clearly too small).
    """
    total = 0
    messages = payload.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if isinstance(msg, dict) and isinstance(msg.get("content"), str):
                total += len(msg["content"])
            elif isinstance(msg, str):
                total += len(msg)
    estimate = max(1, total // 4 + 8)
    # Tool/function schemas live outside messages and can be large.
    tools = payload.get("tools") or payload.get("functions")
    if isinstance(tools, list):
        estimate += len(json.dumps(tools, default=str)) // 8
    return estimate


def _context_fits(candidate: Candidate, est_tokens: int) -> bool:
    """True when the candidate's declared context window can hold the request.

    Unknown windows always fit (never exclude on missing data); a declared
    window that is too small fails, but only as a preference — see
    ``_filter_by_context``.
    """
    window = candidate.model.context_window
    if window is None:
        return True
    return est_tokens <= window


def _filter_by_context(candidates: list[Candidate], est_tokens: int) -> list[Candidate]:
    """Drop too-small models only when a fitting alternative exists.

    Routing must not dead-end: if every capable model is too small, keep
    them all and let the upstream return its honest error.
    """
    fitting = [c for c in candidates if _context_fits(c, est_tokens)]
    return fitting or candidates


def _filter_throttled(
    candidates: list[Candidate], throttled_until: Mapping[str, float], now: float
) -> list[Candidate]:
    """Drop providers currently cooling down from a 429 (fail-open).

    If every candidate is throttled the input is returned unchanged: a
    throttle is a congestion signal, not proof the task cannot be served,
    so routing never dead-ends on a fully-throttled pool.
    """
    if not throttled_until:
        return candidates
    active = [c for c in candidates if throttled_until.get(c.provider, 0.0) <= now]
    return active or candidates


def _rotation_pick(
    candidates: list[Candidate], cursor: int, weighted: bool
) -> tuple[Candidate, int]:
    """Weighted round-robin pick across a tier, returning (chosen, next_cursor).

    Each candidate occupies ``weight`` slots in the cycle (rank, clamped to
    [1, 8], or 1 when ``weighted`` is off) so higher-ranked models see more
    traffic while every candidate is still visited each orbit. The cursor
    advances one slot per call, so consecutive requests spread across the
    pool instead of hammering a single upstream.
    """
    weights: list[int] = []
    for candidate in candidates:
        rank = int(getattr(candidate.model, "rank", 0) or 0)
        weights.append(max(1, min(8, rank)) if weighted else 1)
    total = sum(weights)
    slot = cursor % total
    for index, weight in enumerate(weights):
        if slot < weight:
            return candidates[index], cursor + 1
        slot -= weight
    return candidates[0], cursor + 1


def _select_candidate(
    config: ProxyConfig, payload: Mapping[str, Any], *, update_breakers: bool = True
) -> Candidate:
    class_name = _infer_class(payload)
    requested = _resolve_model_name(payload)
    now = config.now()
    ranked = _filter_by_context(
        _candidates_for_class(config.providers, class_name), _estimate_tokens(payload)
    )
    # Balanced (default): re-rank within each cost tier by observed latency so
    # a cheap-but-slow model no longer crowds out a fast sibling. Cost mode
    # leaves the historical M1.2 order untouched. With no telemetry yet there
    # is nothing to re-rank, and balanced degrades to exactly the cost order.
    ranked = sort_by_mode(
        ranked,
        mode=config.routing_mode,
        latency=_latency_p50_map(config),
    )
    available: list[Candidate] = []
    for candidate in ranked:
        provider_state = breaker_transition(
            config.breaker_states.get(candidate.provider, BreakerState()),
            now=now,
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
        )
        model_state = breaker_transition(
            config.breaker_states.get(_model_breaker_key(candidate), BreakerState()),
            now=now,
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
        )
        # Provider breakers are an aggregate signal for health reporting.
        # Routing is isolated per model so one exhausted quota cannot hide a
        # healthy sibling from the same provider.
        if model_state.mode != "open" and not model_state.probe_in_flight:
            available.append(candidate)
    if requested is None:
        # Throttle (429 backoff) applies to implicit routing only; an
        # explicit model request still tries that provider so a throttled
        # provider is never silently swapped for a different model.
        available = _filter_throttled(available, config.throttled_until, now)
    ranked = available
    if requested is not None:
        # Match against the capability-filtered ranking BEFORE the breaker
        # filter, so "does not satisfy class" only fires for a real
        # capability mismatch — never for a breaker exclusion (which must
        # say so instead of lying about capabilities).
        all_matches = [
            c
            for c in _candidates_for_class(config.providers, class_name)
            if c.model.name == requested
        ]
        if not all_matches:
            # model exists but doesn't satisfy class? fail closed
            exists = _provider_for_model(config.providers, requested) is not None
            if exists:
                raise LookupError(f"model {requested!r} does not satisfy class {class_name!r}")
            raise LookupError(f"no model available for request (model={requested!r})")
        ranked = [c for c in available if c.model.name == requested]
        if not ranked:
            match = all_matches[0]
            provider_state = breaker_transition(
                config.breaker_states.get(match.provider, BreakerState()),
                now=now,
                failure_threshold=config.breaker_failure_threshold,
                cooldown_s=config.breaker_cooldown_s,
            )
            model_state = breaker_transition(
                config.breaker_states.get(_model_breaker_key(match), BreakerState()),
                now=now,
                failure_threshold=config.breaker_failure_threshold,
                cooldown_s=config.breaker_cooldown_s,
            )
            if model_state.mode == "open":
                raise LookupError(
                    f"model {requested!r} is temporarily unavailable (model breaker open)"
                )
            if provider_state.mode == "open":
                raise LookupError(
                    f"model {requested!r} is temporarily unavailable "
                    f"(provider {match.provider!r} breaker open)"
                )
            raise LookupError(f"no model available for request (model={requested!r})")
    if not ranked:
        raise LookupError(f"no model available for class {class_name!r}")

    # Implicit requests rotate across all healthy, non-quarantined candidates.
    # Interleave providers before sibling models so the cycle spreads across
    # independent upstream lanes. Explicit model requests remain pinned above.
    if requested is None and len(ranked) >= 2 and getattr(config, "rotation_enabled", True):
        first_by_provider: list[Candidate] = []
        remaining: list[Candidate] = []
        seen_providers: set[str] = set()
        for candidate in ranked:
            if candidate.provider not in seen_providers:
                first_by_provider.append(candidate)
                seen_providers.add(candidate.provider)
            else:
                remaining.append(candidate)
        rotation_pool = first_by_provider + remaining
        key = ("all", class_name)
        cursor = config.rotation_cursors.get(key, 0)
        chosen, nxt = _rotation_pick(
            rotation_pool, cursor, getattr(config, "rotation_weighted", True)
        )
        config.rotation_cursors[key] = nxt
    elif ranked:
        chosen = ranked[0]
    else:
        members = [Member(candidate=c) for c in ranked]
        decision = choose(
            members,
            now=config.now,
            rng=config.rng,
            health_floor=config.health_floor,
            epsilon=config.epsilon,
        )
        if decision.chosen is None:
            # Availability scores can temporarily have no healthy sample even
            # though breaker filtering left routable candidates. Keep routing
            # on the static rank order in that case.
            chosen = ranked[0]
        else:
            chosen = cast(Candidate, decision.chosen.candidate)
    assert isinstance(chosen, Candidate)
    state = breaker_transition(
        config.breaker_states.get(chosen.provider, BreakerState()),
        now=now,
        failure_threshold=config.breaker_failure_threshold,
        cooldown_s=config.breaker_cooldown_s,
    )
    if update_breakers and state.mode == "half-open":
        # Record the cooldown→probe transition so /health reports it and the
        # breaker history survives; the probe itself must run in THIS request,
        # so the state stays selectable (probe_in_flight must not exclude the
        # very request that initiated the probe — that deadlocks recovery).
        config.breaker_states[chosen.provider] = state
    model_state = breaker_transition(
        config.breaker_states.get(_model_breaker_key(chosen), BreakerState()),
        now=now,
        failure_threshold=config.breaker_failure_threshold,
        cooldown_s=config.breaker_cooldown_s,
    )
    if update_breakers and model_state.mode == "half-open":
        # Same no-probe-flag rule as the provider breaker above: the probe runs
        # in THIS request, so the state stays selectable.
        config.breaker_states[_model_breaker_key(chosen)] = model_state
    return chosen


def _estimate_request_cost(
    config: ProxyConfig, payload: Mapping[str, Any], model_name: str
) -> tuple[int, int, float]:
    max_tokens = payload.get("max_tokens", 256)
    if not _is_number(max_tokens) or float(max_tokens) < 0:
        raise ValueError("max_tokens must be a non-negative number")
    tokens_out = int(float(max_tokens))
    # estimate input tokens from messages/prompt
    text_parts: list[str] = []
    messages = payload.get("messages")
    if isinstance(messages, list):
        for message in messages:
            if not isinstance(message, Mapping):
                continue
            content = message.get("content")
            if isinstance(content, str):
                text_parts.append(content)
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, Mapping) and isinstance(part.get("text"), str):
                        text_parts.append(str(part["text"]))
    prompt = payload.get("prompt")
    if isinstance(prompt, str):
        text_parts.append(prompt)
    tokens_in = estimate_tokens("\n".join(text_parts)) if text_parts else 1
    cost = expected_cost(tokens_in, tokens_out, model_name, sheet=effective_sheet(config.sheet))
    return tokens_in, tokens_out, cost


def _check_cost_gate(
    config: ProxyConfig, payload: Mapping[str, Any], model_name: str
) -> tuple[int, int, float, float]:
    tokens_in, tokens_out, projected = _estimate_request_cost(config, payload, model_name)
    now = config.now()
    window = Window(start=now - config.window_s, end=now, now=now)
    # include this request in the projection
    request_record = {
        "model": model_name,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "ts": now,
    }
    allowed, total = gate(
        [*config.ledger, request_record], config.ceiling_usd, window, sheet=config.sheet
    )
    if not allowed:
        raise PermissionError(
            f"spend ceiling exceeded: projected ${total:.6f} > ${float(config.ceiling_usd):.6f}"
        )
    return tokens_in, tokens_out, projected, total


def _per_user_cap(config: ProxyConfig) -> tuple[float, float] | None:
    """The ``(ceiling_usd, window_s)`` per-user cap, or ``None`` when disabled.

    Enforcement is on only when both fields are set (config validation keeps
    them paired); anything else resolves to ``None`` so single mode is
    unchanged.
    """
    ceiling = config.per_user_ceiling_usd
    window = config.per_user_window_s
    if ceiling is None or window is None:
        return None
    return float(ceiling), float(window)


def _check_user_spend_gate(
    config: ProxyConfig,
    payload: Mapping[str, Any],
    model_name: str,
    tokens_in: int,
    tokens_out: int,
) -> None:
    """Fail closed with :class:`UserSpendError` when a user is over budget.

    No-op when per-user caps are unset or the request has no authenticated
    user (single mode). The offending request is included in the projection so
    a request that would cross the ceiling is rejected before any upstream call.
    """
    cap = _per_user_cap(config)
    user = config.current_user
    if cap is None or user is None:
        return
    ceiling, window_s = cap
    now = config.now()
    window = Window(start=now - window_s, end=now, now=now)
    request_record = {
        "user": user,
        "model": model_name,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "ts": now,
    }
    allowed, total, retry = user_gate(
        [*config.user_ledger, request_record], user, ceiling, window, sheet=config.sheet
    )
    if not allowed:
        raise UserSpendError(
            f"per-user spend ceiling exceeded: projected ${total:.6f} > "
            f"${ceiling:.6f}; retry in {retry:.0f}s",
            retry,
        )


def _provider_by_name(providers: Sequence[Provider], name: str) -> Provider:
    for provider in providers:
        if provider.name == name:
            return provider
    raise LookupError(f"unknown provider {name!r}")


def _http_transport(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
) -> tuple[int, dict[str, Any] | _SSEStream]:
    # Upstream compat: stream_options is only valid with stream:true
    # (e.g. SiliconFlow 400s without it). Strip on non-stream requests.
    if not body.get("stream"):
        body.pop("stream_options", None)
    # Azure rejects max_tokens on newer models (wants
    # max_completion_tokens) — translate for azure endpoints.
    if "azure" in url and "max_tokens" in body and "max_completion_tokens" not in body:
        body["max_completion_tokens"] = body.pop("max_tokens")
    # Mercury 3's current API contract uses max_completion_tokens. Sending the
    # legacy max_tokens field is accepted by some compatibility layers but
    # falls back to the API's 256-token default, which truncates streamed
    # completions even when the caller requested a larger budget.
    if "inceptionlabs.ai" in url.lower() and body.get("model") == "mercury-3":
        # The API's implicit output limit is only 256 tokens. Set a useful
        # default for callers that omit a limit, and honor the legacy field
        # when they do provide one.
        if "max_completion_tokens" not in body:
            body["max_completion_tokens"] = body.pop("max_tokens", 4096)
        else:
            body.pop("max_tokens", None)
        # Mercury 3 rejects reasoning_effort outside {instant, low, medium, high}
        # with HTTP 400 (validation error, no suggestion), so Hermes's max/ultra
        # values cost a full round trip each before the fallback chain rescues the
        # turn. Downgrade unsupported values instead of letting them 400.
        if body.get("reasoning_effort") in ("max", "ultra"):
            body["reasoning_effort"] = "high"
    data = json.dumps(body).encode("utf-8")
    req = urlrequest.Request(url, data=data, headers=headers, method="POST")  # noqa: S310
    try:
        resp = urlrequest.urlopen(req, timeout=timeout)  # noqa: S310
        # Streaming path: keep the response open until the handler has
        # consumed it. Non-SSE bodies keep the buffered JSON behavior.
        response_headers = getattr(resp, "headers", {})
        content_type = response_headers.get("Content-Type", "")
        if body.get("stream") and "text/event-stream" in content_type.lower():
            # Read the first chunk eagerly. An upstream that answers 200 with
            # an event-stream but sends zero bytes before closing would
            # otherwise be relayed as a successful empty stream: the client
            # sees "HTTP 200, 0 bytes" and raises EmptyStreamError instead of
            # the router failing over to the next candidate. Probing here
            # keeps the empty-stream case retryable.
            read = getattr(resp, "read1", None) or resp.read
            first = read(8192)
            if not first:
                resp.close()
                return 502, {
                    "error": {
                        "message": "upstream returned an empty event stream",
                        "type": "upstream_error",
                    }
                }
            return resp.status, _SSEStream(resp, first)
        with resp:
            payload = json.loads(resp.read().decode("utf-8"))
            if not isinstance(payload, dict):
                return resp.status, {
                    "error": {
                        "message": "upstream returned non-object JSON",
                        "type": "upstream_error",
                    }
                }
            return resp.status, payload
    except urlerror.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {
                "error": {
                    "message": raw or str(exc),
                    "type": "upstream_error",
                    "code": str(exc.code),
                }
            }
        if not isinstance(payload, dict):
            payload = {
                "error": {
                    "message": raw or str(exc),
                    "type": "upstream_error",
                    "code": str(exc.code),
                }
            }
        return exc.code, payload
    except (urlerror.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        return 502, {"error": {"message": str(exc)[:500], "type": "upstream_error"}}


def _extract_sse_usage(raw: bytes, fallback_in: int, fallback_out: int) -> tuple[int, int]:
    """Best-effort token tally from a relayed SSE body.

    Streaming responses relay upstream bytes verbatim, so switchboard never
    sees the final ``usage`` chunk. The models the SSE ``data:`` events and
    returns the last usage seen (typically the terminal usage chunk emitted
    when ``stream_options.include_usage`` is set). Falls back to the pre-flight
    estimates when no usage is present.
    """
    tok_in, tok_out = int(fallback_in), int(fallback_out)
    if raw:
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                # malformed SSE chunk — skip
                continue
            if not isinstance(obj, dict):
                continue
            usage = obj.get("usage")
            if isinstance(usage, dict):
                pin = usage.get("prompt_tokens")
                pout = usage.get("completion_tokens")
                if isinstance(pin, int) and not isinstance(pin, bool):
                    tok_in = pin
                if isinstance(pout, int) and not isinstance(pout, bool):
                    tok_out = pout
    return tok_in, tok_out


def _upstream_error_body(upstream: object) -> object:
    """The upstream error body to echo into the route log, or ``None``.

    For a dict upstream the ``error`` member is preferred (its message/type is
    the upstream's own error class); the whole dict is the fallback. For a
    bytes upstream (a relayed SSE stream that failed) the raw bytes are
    decoded so a mid-stream truncation is still diagnosable. Credential-shaped
    values are never expected here — the upstream body is provider output, and
    the logger re-checks the finished record before writing.
    """
    if isinstance(upstream, dict):
        error = upstream.get("error")
        return error if error is not None else upstream
    if isinstance(upstream, bytes):
        return upstream.decode("utf-8", "replace")
    return None


def _normalize_upstream_response(payload: dict[str, Any], model_name: str) -> dict[str, Any]:
    # Ensure minimal OpenAI-shaped response fields exist.
    out = dict(payload)
    out.setdefault("object", "chat.completion")
    out.setdefault("model", model_name)
    choices = out.get("choices")
    if not isinstance(choices, list):
        out["choices"] = []
    return out


def _wrap_for_client(
    upstream: dict[str, Any],
    *,
    provider_name: str,
    status: int,
) -> dict[str, Any]:
    """Wrap a terminal upstream failure in OpenRouter-compatible metadata.

    When every failover candidate is exhausted the switchboard must tell
    the client *why* it cannot serve the request.  Hermes' error classifier
    checks for the OpenRouter ``"Provider returned error"`` message plus a
    ``metadata`` dict containing ``raw`` / ``provider_name`` to classify the
    failure as ``upstream_rate_limit`` (immediate model fallback) instead
    of ``rate_limit`` (backoff-retry the same route).  Without this wrapper
    a 429 from the switchboard is indistinguishable from a switchboard-side
    throttle and the client burns ~60 s backing off before retrying.
    """
    raw_error = upstream.get("error") if isinstance(upstream, dict) else None
    if not isinstance(raw_error, dict):
        raw_error = {"message": str(upstream), "type": "upstream_error"}
    return {
        "error": {
            "message": "Provider returned error",
            "type": "upstream_error",
            "code": str(status),
            "metadata": {
                "raw": json.dumps(raw_error, default=str),
                "provider_name": provider_name,
            },
        }
    }


class _Handler(BaseHTTPRequestHandler):
    server_version = "switchboard/0.1"
    sys_version = ""

    # per-request logging state; set in _begin_request at the top of do_GET/do_POST
    _request_id: str | None = None

    @property
    def config(self) -> ProxyConfig:
        server = self.server
        assert isinstance(server, ProxyServer)
        return server.proxy_config

    @property
    def transport(self) -> Transport:
        server = self.server
        assert isinstance(server, ProxyServer)
        return server.transport

    def log_message(self, fmt: str, *args: Any) -> None:
        # keep tests quiet; no secrets
        return

    def _begin_request(self) -> str:
        request_id = default_logger().begin_request()
        self._request_id = request_id
        return request_id

    def _log_request(
        self,
        *,
        klass: str,
        outcome: str,
        chosen_provider: str | None = None,
        chosen_model: str | None = None,
        spend_usd: float = 0.0,
        tokens_in: int = 0,
        tokens_out: int = 0,
        stream: bool = False,
        upstream_status: int | None = None,
        error_body: object = None,
        denied_reason: str | None = None,
    ) -> None:
        if self._request_id is None:
            return
        default_logger().emit(
            self._request_id,
            klass=klass,
            outcome=outcome,
            chosen_provider=chosen_provider,
            chosen_model=chosen_model,
            spend_usd=spend_usd,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            stream=stream,
            upstream_status=upstream_status,
            error_body=error_body,
            denied_reason=denied_reason,
            request_path=self.path.split("?", 1)[0] if outcome == "denied" else None,
            client_ip=str(self.client_address[0]) if outcome == "denied" else None,
        )

    def _log_denied(self, reason: str = "invalid_api_key") -> None:
        self._log_request(klass="text", outcome="denied", denied_reason=reason)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        self.wfile.write(raw)

    def _send_stream_bytes(self, raw: bytes) -> None:
        """Relay an upstream SSE stream verbatim to the client."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        self.wfile.write(raw)

    def _send_sse_stream(
        self,
        stream: _SSEStream,
        *,
        model_name: str | None = None,
        tokens_in: int = 0,
        tokens_out: int = 0,
    ) -> bytes:
        """Send SSE chunks as read and collect them for usage accounting."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Accel-Buffering", "no")
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        chunks = []
        try:
            for chunk in stream:
                try:
                    self.wfile.write(chunk)
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError) as exc:
                    raise _SSEClientDisconnect from exc
                chunks.append(chunk)
        finally:
            stream.close()
        raw = b"".join(chunks)
        # Terminal-frame guarantee: when an upstream delivers real content but
        # ends without ever signaling a finish_reason or usage (and without a
        # clean [DONE]), the client treats the clean EOF as a truncation and
        # re-requests — a storm of expensive retries. Emit a synthetic terminal
        # chunk so the client closes the turn normally. Only done when the
        # stream actually produced content; a stream with no content deltas is
        # left alone (the transport's empty-stream probe already failed that
        # over, or the client reports an empty stream, correctly).
        if raw and not self._stream_has_terminal(raw):
            frame = self._synthetic_terminal_frame(model_name, tokens_in, tokens_out)
            try:
                self.wfile.write(frame)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError) as exc:
                raise _SSEClientDisconnect from exc
            raw += frame
        return raw

    @staticmethod
    def _stream_has_terminal(raw: bytes) -> bool:
        """True if any `data:` payload carries a finish_reason or usage."""
        for line in raw.split(b"\n"):
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                continue
            try:
                obj = json.loads(data)
            except json.JSONDecodeError:
                continue
            if not isinstance(obj, dict):
                continue
            choices = obj.get("choices")
            if isinstance(choices, list) and any(
                isinstance(c, dict) and c.get("finish_reason") for c in choices
            ):
                return True
            if obj.get("usage"):
                return True
        return False

    @staticmethod
    def _synthetic_terminal_frame(
        model_name: str | None,
        tok_in: int,
        tok_out: int,
    ) -> bytes:
        """A `data:` chunk marking clean completion for the client parse loop."""
        terminal = {
            "id": f"chatcmpl-switchboard-{int(time.time() * 1000)}",
            "object": "chat.completion.chunk",
            "created": int(time.time()),
            "model": model_name,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
            "usage": {
                "prompt_tokens": int(tok_in),
                "completion_tokens": int(tok_out),
                "total_tokens": int(tok_in) + int(tok_out),
            },
        }
        return b"data: " + json.dumps(terminal).encode("utf-8") + b"\n\n"

    def _record_latency(self, candidate: Candidate, latency_ms: float) -> None:
        key = _model_breaker_key(candidate)
        samples = self.config.latency_windows.get(key)
        if samples is None:
            samples = deque(maxlen=LATENCY_WINDOW_SIZE)
            self.config.latency_windows[key] = samples
        samples.append(latency_ms)

    def _rotation_keys(self, provider: Provider) -> list[str]:
        """Ordered keys for one provider's next request: cursor-rotated, parked keys last.

        Single-key and keyless providers return their plain list ([] or one
        element) so the historical path runs untouched. With >= 2 configured
        keys the list starts at the persistent cursor so successive requests
        round-robin across the rotation pool instead of all starting on the
        primary account. Parked keys (recent 401/402/429) are moved after the
        active ones, so an exhausted account stops being the fallback until its
        backoff window expires.
        """
        keys = provider.resolve_keys(dict(self.config.env))
        if len(keys) < 2:
            return keys
        now = self.config.now()
        cursor = self.config.key_cursors.get(provider.name, 0) % len(keys)
        rotated = keys[cursor:] + keys[:cursor]
        parked = [
            key for key in rotated if self.config.key_backoff.get((provider.name, key), 0.0) > now
        ]
        if parked:
            active = [key for key in rotated if key not in parked]
            return active + parked
        return rotated

    def _call_with_key_rotation(
        self,
        provider: Provider,
        forward: Mapping[str, Any],
        timeout: float,
        keys: Sequence[str],
    ) -> tuple[int, Any]:
        """Try a provider's keys in order for one attempt; the first success wins.

        A key-shaped failure (401 auth / 402 credits / 429 rate limit) parks
        the failed key for ``rotation_backoff_s`` and advances the per-provider
        cursor before the next key tries the same provider. Other failures
        (5xx, bad body) return immediately: they describe the provider, not
        the account, so provider-level failover should decide. At least one key
        is always attempted — never returns a "no key" placeholder.
        """
        base = self.config.key_cursors.get(provider.name, 0)
        result: tuple[int, Any] = (500, {"error": {"message": "no key attempted"}})
        for index, key in enumerate(keys):
            result = call_upstream(
                provider,
                dict(forward),
                timeout,
                self.transport,
                self.config.env,
                self.config.exec_semaphore,
                self.config.exec_queue_timeout_s,
                key_override=key,
            )
            self.config.key_cursors[provider.name] = base + index + 1
            status, _upstream = result
            if status >= 400 and classify_exec_failure(status, _upstream) in {
                "needs_auth",
                "out_of_credits",
                "rate_limited",
            }:
                self.config.key_backoff[(provider.name, key)] = self.config.now() + float(
                    self.config.rotation_backoff_s
                )
                if index + 1 < len(keys):
                    continue
            break
        return result

    def _send_html(self, status: int, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        self.wfile.write(raw)

    def _dashboard_data(self) -> dict[str, Any]:
        """Collect the dashboard snapshot: routing log rows + breaker state."""
        config = self.config
        health_models = model_health_over_log(config.providers)
        health_breakers = {name: state.mode for name, state in config.breaker_states.items()}
        active_failures = _active_provider_failures(config)
        health_payload = {
            "lanes": _health_lanes(
                config.providers,
                health_models,
                active_failures,
                health_breakers,
                config.provider_failure_ttl_s,
            ),
            "provider_failures": active_failures,
        }
        return collect_dashboard_data(
            log_path=None,
            providers=config.providers,
            breaker_states=config.breaker_states,
            health_payload=health_payload,
            auth_mode=_auth_mode_label(config),
            now=config.now(),
            failure_threshold=config.breaker_failure_threshold,
            cooldown_s=config.breaker_cooldown_s,
            ceiling_usd=config.ceiling_usd,
        )

    def _send_rate_limit(self, exc: UserSpendError) -> None:
        """Emit ``429`` with ``Retry-After`` and a ``rate_limit_error`` body.

        The retry hint is the whole number of seconds until the user's window
        rolls, in both the header and the JSON body. No upstream is called.
        """
        retry = max(0, round(exc.retry_after))
        payload = _json_error(str(exc), "rate_limit_error")
        payload["error"]["retry_after"] = retry
        raw = json.dumps(payload).encode("utf-8")
        self.send_response(HTTPStatus.TOO_MANY_REQUESTS)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Retry-After", str(retry))
        if self._request_id is not None:
            self.send_header("X-Request-ID", self._request_id)
        self.end_headers()
        self.wfile.write(raw)

    def _store(self) -> KeyStore | None:
        """The per-user key store for keys mode, opened lazily. None = unusable.

        An injected store wins (tests). Otherwise ``keys_file`` is opened on
        first use; any failure yields ``None`` so the request fails closed
        with a 401 instead of raising or reaching an upstream.
        """
        config = self.config
        if config.key_store is not None:
            return config.key_store
        if not config.keys_file:
            return None
        try:
            store = load_store(config.keys_file)
        except AuthKeyError:
            return None
        config.key_store = store
        server = self.server
        if isinstance(server, ProxyServer):
            server.opened_key_store = store
        return store

    def _authorized(self, presented: str | None = None) -> bool:
        """Authenticate the request; fail closed with a 401 on any doubt.

        ``presented`` overrides the token extracted from the
        ``Authorization: Bearer`` header; ``None`` extracts the bearer
        token from the header as before.

        ``single`` mode keeps the historical constant-time bearer check.
        ``keys`` mode resolves the presented key to a user id through the
        store; unknown, revoked, or absent keys are a 401. The presented
        secret never appears in the response body or in a log line, and no
        upstream call is made unless this returns ``True``.
        """
        if presented is None:
            presented = _extract_bearer(self.headers.get("Authorization"))
        if self.config.auth_mode == AUTH_MODE_KEYS:
            store = self._store()
            user = None if store is None or presented is None else store.resolve(presented)
            if user is None:
                self._send_json(
                    HTTPStatus.UNAUTHORIZED,
                    _json_error(
                        "missing or invalid API key",
                        "invalid_request_error",
                        code="invalid_api_key",
                    ),
                )
                return False
            self.config.current_user = user
            return True

        expected = _expected_token(self.config.env)
        if presented is None or not _token_matches(presented, expected):
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                _json_error(
                    "missing or invalid API key",
                    "invalid_request_error",
                    code="invalid_api_key",
                ),
            )
            return False
        return True

    def do_GET(self) -> None:
        self._begin_request()
        self._maybe_reload_providers()
        if self.path.split("?", 1)[0].rstrip("/") == "/health":
            upstreams = []
            for provider in self.config.providers:
                if provider.base_url is None:  # exec providers have no endpoint
                    upstreams.append(
                        {
                            "name": provider.name,
                            "kind": provider.kind,
                            "base_url": "",
                            "model_count": len(provider.models),
                        }
                    )
                    continue
                parts = urlsplit(provider.base_url)
                # Health is public metadata: discard URL credentials, query parameters,
                # and fragments so endpoint URLs cannot disclose key material.
                host = parts.hostname or ""
                if ":" in host:
                    host = f"[{host}]"
                if parts.port is not None:
                    host = f"{host}:{parts.port}"
                safe_url = urlunsplit((parts.scheme, host, parts.path, "", ""))
                upstreams.append(
                    {
                        "name": provider.name,
                        "kind": provider.kind,
                        "base_url": safe_url,
                        "model_count": len(provider.models),
                    }
                )
            health_models = model_health_over_log(self.config.providers)
            health_breakers = {
                name: state.mode for name, state in self.config.breaker_states.items()
            }
            active_failures = _active_provider_failures(self.config)
            self._send_json(
                HTTPStatus.OK,
                {
                    "status": "ok",
                    "upstreams": upstreams,
                    "pool_context": pool_context_window(self.config.providers),
                    "auth_mode": _auth_mode_label(self.config),
                    "spend_caps": {
                        "ceiling_usd": self.config.ceiling_usd,
                        "window_s": self.config.window_s,
                    },
                    # Breaker visibility: uptime monitors and the dashboard
                    # can see which upstreams are tripped without guessing
                    # from latency spikes. mode "closed" = healthy,
                    # "open" = failing fast, "half_open" = probing.
                    "breakers": health_breakers,
                    "provider_failures": active_failures,
                    "latency_ms": {
                        name: latency_percentiles(samples)
                        for name, samples in self.config.latency_windows.items()
                        if samples
                    },
                    # Per-model health + latency percentiles over the request
                    # log (server.log). Survives restarts, unlike the in-memory
                    # latency_ms window above, so uptime monitors see history.
                    "models": health_models,
                    "lanes": _health_lanes(
                        self.config.providers,
                        health_models,
                        active_failures,
                        health_breakers,
                        self.config.provider_failure_ttl_s,
                    ),
                },
            )
            self._log_request(klass="text", outcome="ok")
            return
        path = self.path.split("?", 1)[0].rstrip("/")
        presented: str | None = None
        authorized = False
        if path in (
            "/dashboard",
            "/dashboard/stats",
            "/dashboard/history",
            "/control",
            "/control/data",
        ) or path.startswith("/api/control/"):
            # PLAN 9.2: the dashboard routes also accept ?token=<key>;
            # a Bearer header takes precedence. In keys mode the admin
            # token is not a user key, so it is accepted directly here.
            header_token = _extract_bearer(self.headers.get("Authorization"))
            presented = header_token if header_token is not None else _query_token(self.path)
            if self.config.auth_mode == AUTH_MODE_KEYS:
                store = self._store()
                user = None if store is None or presented is None else store.resolve(presented)
                if (
                    user is None
                    and presented is not None
                    and _token_matches(presented, _expected_token(self.config.env))
                ):
                    user = "admin"
                self.config.current_user = user
                authorized = user is not None
                if not authorized:
                    self._send_json(
                        HTTPStatus.UNAUTHORIZED,
                        _json_error(
                            "missing or invalid API key",
                            "invalid_request_error",
                            code="invalid_api_key",
                        ),
                    )
            else:
                authorized = self._authorized(presented)
            if not authorized:
                self._log_denied()
                return
        elif not self._authorized(presented):
            self._log_denied()
            return
        if self.path.rstrip("/") == "/v1/models":
            if not self.config.expose_models:
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "object": "list",
                        "data": [{"id": "auto", "object": "model", "owned_by": "switchboard"}],
                    },
                )
                self._log_request(klass="text", outcome="ok")
                return
            data = []
            for provider in self.config.providers:
                for model in provider.models:
                    if not model.enabled:
                        continue
                    data.append(
                        {
                            "id": model.name,
                            "object": "model",
                            "owned_by": provider.name,
                            "capabilities": sorted(model.capabilities),
                            "context_window": model.context_window,
                            "rank": model.rank,
                        }
                    )
            self._send_json(
                HTTPStatus.OK,
                {
                    "object": "list",
                    "data": data,
                    # The largest request size most of the pool can serve;
                    # per-model truth stays in each entry's context_window.
                    "pool_context": pool_context_window(self.config.providers),
                },
            )
            self._log_request(klass="text", outcome="ok")
            return
        if path.startswith("/control") or path.startswith("/api/control/"):
            self._handle_control_get(path)
            return
        if path == "/dashboard":
            html = render_dashboard_html(self._dashboard_data(), host=self.headers.get("Host", ""))
            self._send_html(HTTPStatus.OK, html)
            return
        if path == "/dashboard/stats":
            self._send_json(HTTPStatus.OK, self._dashboard_data())
            return
        if path == "/dashboard/history":
            # One newest-first page of the full call log, so the pager can
            # reach older requests beyond the 50-row stats cap without
            # shipping the whole log on every 5s poll.
            try:
                offset = max(0, int(_query_param(self.path, "offset", "0")))
                limit = max(0, int(_query_param(self.path, "limit", "10")))
            except ValueError:
                offset, limit = 0, 10
            self._send_json(HTTPStatus.OK, history_page(load_rows(), offset=offset, limit=limit))
            return
        if path == "/api/providers":
            self._handle_api_providers_get()
            return
        m = re.match(r"^/api/providers/([^/]+)/models/([^/]+)$", path)
        if m and self.command == "PATCH":
            self._handle_api_model_patch(m.group(1), m.group(2))
            return
        self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        self._log_request(klass="text", outcome="error")

    def _handle_api_providers_get(self) -> None:
        """GET /api/providers: full provider/model registry in JSON."""
        data = []
        for provider in self.config.providers:
            data.append(
                {
                    "name": provider.name,
                    "kind": provider.kind,
                    "base_url": provider.base_url,
                    "cost_tier": provider.cost_tier,
                    "key_env": provider.key_env,
                    "models": [
                        {
                            "name": model.name,
                            "enabled": model.enabled,
                            "capabilities": sorted(model.capabilities),
                            "context_window": model.context_window,
                            "rank": model.rank,
                        }
                        for model in provider.models
                    ],
                }
            )
        self._send_json(HTTPStatus.OK, {"providers": data})

    def _handle_api_model_patch(self, provider_name: str, model_name: str) -> None:
        """PATCH /api/providers/<p>/models/<m>: edit a model's routing fields.

        Body: any of ``{"enabled": bool, "context_window": <positive int|null>}``
        (at least one). ``context_window: null`` clears the declaration, so
        routing treats the model as unbounded. Every field is validated before
        anything is written, then the edit is persisted to the on-disk config
        and the live provider pool reloads so routing reflects it without a
        restart.
        """
        try:
            payload = _read_json_body(self)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            return
        editable = {"enabled", "context_window", "cost_tier", "rank", "capabilities"}
        if not isinstance(payload, dict) or not editable & set(payload):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error(
                    'body must include at least one of "enabled", "context_window", '
                    '"cost_tier", "rank", "capabilities"',
                    "invalid_request_error",
                ),
            )
            return
        unknown = set(payload) - editable
        if unknown:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error(
                    f"unknown field(s) {sorted(unknown)}; editable: {sorted(editable)}",
                    "invalid_request_error",
                ),
            )
            return
        if "enabled" in payload and not isinstance(payload["enabled"], bool):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error('"enabled" must be a boolean', "invalid_request_error"),
            )
            return
        if "context_window" in payload:
            raw_context = payload["context_window"]
            if raw_context is not None and (
                not isinstance(raw_context, int)
                or isinstance(raw_context, bool)
                or raw_context <= 0
            ):
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    _json_error(
                        '"context_window" must be a positive integer or null',
                        "invalid_request_error",
                    ),
                )
                return
        if "rank" in payload and (
            not isinstance(payload["rank"], int)
            or isinstance(payload["rank"], bool)
            or payload["rank"] < 0
        ):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error('"rank" must be a non-negative integer', "invalid_request_error"),
            )
            return
        if "capabilities" in payload and (
            not isinstance(payload["capabilities"], list)
            or not payload["capabilities"]
            or any(not isinstance(cap, str) for cap in payload["capabilities"])
        ):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error(
                    '"capabilities" must be a non-empty list of strings', "invalid_request_error"
                ),
            )
            return
        if not self.config.config_path:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error(
                    "management API disabled: no config path is bound",
                    "invalid_request_error",
                ),
            )
            return
        try:
            set_model_fields(self.config.config_path, provider_name, model_name, payload)
        except ValidationError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            return
        # Reload the provider pool from disk so routing reflects the edit.
        try:
            self._reload_providers()
        except ValidationError as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, _json_error(str(exc), "server_error"))
            return
        self._send_json(
            HTTPStatus.OK, {"ok": True, "provider": provider_name, "model": model_name, **payload}
        )

    def _reload_providers(self) -> None:
        """Re-parse providers from the config file and swap the live pool."""
        from switchboard.config import load_config

        if self.config.config_path is None:
            raise ValueError("config_path is required to reload providers")
        cfg = load_config(Path(self.config.config_path))
        self.config.providers = cfg.providers

    def _maybe_reload_providers(self) -> None:
        """Reload providers when the config file changed on disk.

        This is what makes an external edit (``switchboard sync-free
        --write``, a hand-added CLI provider, ...) show up in the dashboard,
        ``/v1/models`` and routing without a restart. Costs one ``stat`` per
        request; a config that fails to parse keeps the last good pool so a
        half-written file can never take the server down.
        """
        path = self.config.config_path
        server = self.server
        if path is None or not isinstance(server, ProxyServer):
            return
        try:
            mtime = os.stat(path).st_mtime_ns
        except OSError:
            return
        if server.config_mtime == mtime:
            return
        server.config_mtime = mtime
        # Keep serving the last good pool if the new config does not parse;
        # the next edit changes mtime again and retries.
        with contextlib.suppress(Exception):
            self._reload_providers()

    def _handle_price_override(self) -> None:
        """Dashboard price editor: set one model's USD-in/out per 1M tokens.

        Body: ``{"model": str, "in": number, "out": number}`` (``usd_in`` /
        ``usd_out`` aliases accepted). Overrides take effect on the next
        pricing call without a restart: the overrides file is part of the
        effective price sheet.
        """
        try:
            payload = _read_json_body(self)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(klass="text", outcome="error")
            return
        model = payload.get("model")
        usd_in = payload.get("in", payload.get("usd_in"))
        usd_out = payload.get("out", payload.get("usd_out"))
        if not isinstance(model, str) or not model.strip():
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error("model must be a non-empty string", "invalid_request_error"),
            )
            self._log_request(klass="text", outcome="error")
            return
        try:
            in_val = float(usd_in) if usd_in is not None else 0.0
            out_val = float(usd_out) if usd_out is not None else 0.0
            overrides = save_overrides(resolve_overrides_path(), model, in_val, out_val)
        except (TypeError, ValueError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(klass="text", outcome="error")
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "model": model, "overrides": overrides})
        self._log_request(klass="text", outcome="ok")

    def _handle_dashboard_write(self) -> None:
        """Auth + dispatch for POST /dashboard/prices.

        Mirrors the dashboard GET routes' auth (PLAN 9.2): in keys mode the
        admin token is not a user key, so it is accepted directly, via
        Bearer header or ``?token=``; user keys also work.
        """
        presented = _extract_bearer(self.headers.get("Authorization"))
        token = presented if presented is not None else _query_token(self.path)
        if self.config.auth_mode == AUTH_MODE_KEYS:
            store = self._store()
            user = None if store is None or token is None else store.resolve(token)
            if (
                user is None
                and token is not None
                and _token_matches(token, _expected_token(self.config.env))
            ):
                user = "admin"
            self.config.current_user = user
            authorized = user is not None
        else:
            authorized = self._authorized(presented)
        if not authorized:
            self._log_denied()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                _json_error(
                    "missing or invalid API key",
                    "invalid_request_error",
                    code="invalid_api_key",
                ),
            )
            return
        self._handle_price_override()

    # ---- Control Panel API -------------------------------------------------

    def _control_auth(self, *, admin_required: bool = False) -> bool:
        """Authenticate a control-plane request; Bearer wins over ?token=."""
        presented = _extract_bearer(self.headers.get("Authorization"))
        token = presented if presented is not None else _query_token(self.path)
        expected = _expected_token(self.config.env)
        is_admin = token is not None and _token_matches(token, expected)
        if self.config.auth_mode == AUTH_MODE_KEYS:
            store = self._store()
            user = None if store is None or token is None else store.resolve(token)
            if is_admin:
                user = "admin"
            self.config.current_user = user
            authorized = user is not None and (not admin_required or is_admin)
        else:
            authorized = is_admin
        if not authorized:
            self._log_denied()
            self._send_json(
                HTTPStatus.UNAUTHORIZED,
                _json_error(
                    "missing or invalid API key",
                    "invalid_request_error",
                    code="invalid_api_key",
                ),
            )
            return False
        return True

    def _control_store(self) -> Any:
        from switchboard.control_api import PreviewStore

        server = self.server
        if isinstance(server, ProxyServer) and server.preview_store is None:
            server.preview_store = PreviewStore(clock=self.config.now)
        return server.preview_store if isinstance(server, ProxyServer) else None

    def _control_lock(self) -> Any:
        server = self.server
        return server.control_lock if isinstance(server, ProxyServer) else contextlib.nullcontext()

    def _control_error(self, exc: Exception) -> None:
        status = (
            HTTPStatus.BAD_REQUEST
            if isinstance(exc, ValueError)
            else HTTPStatus.INTERNAL_SERVER_ERROR
        )
        self._send_json(status, _json_error(str(exc), "invalid_request_error"))

    def _control_reload(self) -> None:
        from switchboard.control_api import reload_config

        with self._control_lock():
            reload_config(self.config, os.environ)
            server = self.server
            if self.config.config_path and isinstance(server, ProxyServer):
                with contextlib.suppress(OSError):
                    server.config_mtime = os.stat(self.config.config_path).st_mtime_ns

    def _handle_control_get(self, path: str) -> None:
        from switchboard.control_api import pool_snapshot

        if path == "/control":
            from switchboard.control_view import render_control_html

            snapshot = pool_snapshot(self.config, os.environ)
            html = render_control_html(snapshot, host=self.headers.get("Host", ""))
            self._send_html(HTTPStatus.OK, html)
            return
        if path == "/control/data":
            self._send_json(HTTPStatus.OK, pool_snapshot(self.config, os.environ))
            return
        if path == "/api/control/keys":
            if not self._control_auth(admin_required=True):
                return
            store = self._store()
            self._send_json(HTTPStatus.OK, {"keys": [] if store is None else store.list_keys()})
            return
        self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))

    def _handle_control_post(self, path: str) -> None:
        from switchboard import configfile
        from switchboard.control_api import ControlError, sync_free_plan
        from switchboard.free_models import ProviderPlan

        try:
            payload = _read_json_body(self)
        except ValueError as exc:
            self._control_error(exc)
            return
        try:
            if path == "/api/control/preview":
                action = payload.get("action")
                target = str(payload.get("target") or "")
                params = payload.get("params") or {}
                if not isinstance(params, dict):
                    raise ControlError("params must be an object")
                store = self._control_store()
                if action == "remove_provider":
                    summary = f"Delete provider {target!r} and all its models"
                    changes = {"provider": target}
                elif action == "remove_model":
                    provider, sep, model = target.partition("/")
                    if not sep:
                        raise ControlError("target must be 'provider/model'")
                    summary = f"Delete model {model!r} from provider {provider!r}"
                    changes = {"provider": provider, "model": model}
                elif action == "keys_revoke":
                    summary = f"Revoke user key {target!r}"
                    changes = {"key_id": target}
                elif action == "sync_free_apply":
                    plan = sync_free_plan(
                        self.config,
                        os.environ,
                        disable_missing=bool(params.get("disable_missing", False)),
                        provider_filter=params.get("providers"),
                        include_all=bool(params.get("include_all", False)),
                    )
                    summary = (
                        f"Add {plan['summary']['to_add']} free model(s), "
                        f"disable {plan['summary']['to_disable']} vanished model(s)"
                    )
                    changes = plan
                else:
                    raise ControlError(f"unknown destructive action {action!r}")
                preview_id = store.create(action, target, summary, changes)
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "preview_id": preview_id,
                        "action": action,
                        "target": target,
                        "summary": summary,
                    },
                )
                return
            if path == "/api/control/providers":
                if not self.config.config_path:
                    raise ControlError("no config path is bound")
                if "api_key" in payload:
                    raise ControlError(
                        "provider keys must be configured through an environment variable"
                    )
                with self._control_lock():
                    configfile.add_provider(self.config.config_path, payload)
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, "provider": payload.get("name")})
                return
            if path == "/api/control/keys":
                store = self._store()
                if store is None:
                    raise ControlError("per-user keys are only available in keys auth mode")
                issued = store.issue(payload.get("user_id"))
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "ok": True,
                        "key_id": issued.key_id,
                        "user_id": issued.user_id,
                        "key": issued.plaintext,
                    },
                )
                return
            if path == "/api/control/sync-free/preview":
                plan = sync_free_plan(
                    self.config,
                    os.environ,
                    disable_missing=bool(payload.get("disable_missing", False)),
                    provider_filter=payload.get("providers"),
                    include_all=bool(payload.get("include_all", False)),
                )
                self._send_json(HTTPStatus.OK, plan)
                return
            if path == "/api/control/sync-free/apply":
                store = self._control_store()
                entry = store.consume(payload.get("preview_id"), "sync_free_apply", "")
                plan = entry["changes"]
                plans = [ProviderPlan(**item) for item in plan["plans"]]
                if not self.config.config_path:
                    raise ControlError("no config path is bound")
                with self._control_lock():
                    counts = configfile.apply_free_models(
                        self.config.config_path, plans, disable_missing=plan["disable_missing"]
                    )
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, **counts})
                return
            if path == "/api/control/probe":
                from switchboard.probe import run_probe, summarize

                results = run_probe(
                    config_path=Path(self.config.config_path or "switchboard.yaml"),
                    out_path=Path(os.environ.get("SWITCHBOARD_PROBE_OUT", "data/probe.json")),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "summary": summarize(results)})
                return
            if path == "/api/control/capabilities":
                from switchboard.capabilities import run_capabilities

                cap_plan = run_capabilities(dry_run=True)
                self._send_json(HTTPStatus.OK, {"ok": True, "plan": cap_plan})
                return
            self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        except (ValueError, OSError) as exc:
            self._control_error(exc)

    def _handle_control_patch(self, path: str) -> None:
        from switchboard import configfile
        from switchboard.control_api import ControlError

        try:
            payload = _read_json_body(self)
        except ValueError as exc:
            self._control_error(exc)
            return
        try:
            m = re.match(r"^/api/control/providers/([^/]+)$", path)
            if m:
                if not self.config.config_path:
                    raise ControlError("no config path is bound")
                with self._control_lock():
                    configfile.update_provider(self.config.config_path, m.group(1), payload)
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, "provider": m.group(1)})
                return
            if path == "/api/control/settings":
                if not self.config.config_path:
                    raise ControlError("no config path is bound")
                with self._control_lock():
                    configfile.set_top_level_fields(self.config.config_path, payload)
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, "settings": payload})
                return
            self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        except (ValueError, OSError) as exc:
            self._control_error(exc)

    def _handle_control_delete(self, path: str) -> None:
        from switchboard import configfile
        from switchboard.control_api import ControlError
        from switchboard.price_overrides import clear_overrides, resolve_overrides_path

        try:
            payload = None
            if (self.headers.get("Content-Length") or "0") != "0":
                payload = _read_json_body(self)
            preview_id = (payload or {}).get("preview_id") or _query_param(self.path, "preview_id")
            if not self.config.config_path:
                raise ControlError("no config path is bound")
            store = self._control_store()
            m = re.match(r"^/api/control/providers/([^/]+)/models/([^/]+)$", path)
            if m:
                provider, model = m.group(1), m.group(2)
                store.consume(preview_id, "remove_model", f"{provider}/{model}")
                with self._control_lock():
                    configfile.remove_model(self.config.config_path, provider, model)
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, "provider": provider, "model": model})
                return
            m = re.match(r"^/api/control/providers/([^/]+)$", path)
            if m:
                provider = m.group(1)
                store.consume(preview_id, "remove_provider", provider)
                with self._control_lock():
                    configfile.remove_provider(self.config.config_path, provider)
                    self._control_reload()
                self._send_json(HTTPStatus.OK, {"ok": True, "provider": provider})
                return
            m = re.match(r"^/api/control/keys/([^/]+)$", path)
            if m:
                key_id = m.group(1)
                store.consume(preview_id, "keys_revoke", key_id)
                key_store = self._store()
                if key_store is None:
                    raise ControlError("per-user keys are only available in keys auth mode")
                key_store.revoke(key_id)
                self._send_json(HTTPStatus.OK, {"ok": True, "key_id": key_id})
                return
            m = re.match(r"^/api/control/prices/([^/]+)$", path)
            if m:
                overrides = clear_overrides(resolve_overrides_path(), m.group(1))
                self._send_json(HTTPStatus.OK, {"ok": True, "overrides": overrides})
                return
            self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        except (ValueError, OSError) as exc:
            self._control_error(exc)

    def do_PATCH(self) -> None:
        self._begin_request()
        self._maybe_reload_providers()
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/api/control/"):
            if not self._control_auth(admin_required=True):
                return
            self._handle_control_patch(path)
            return
        if path.startswith("/api/providers/"):
            if not self._control_auth(admin_required=True):
                return
            m = re.match(r"^/api/providers/([^/]+)/models/([^/]+)$", path)
            if m:
                self._handle_api_model_patch(m.group(1), m.group(2))
                return
            self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
            return
        if not self._authorized():
            self._log_denied()
            return
        m = re.match(r"^/api/providers/([^/]+)/models/([^/]+)$", path)
        if m:
            self._handle_api_model_patch(m.group(1), m.group(2))
            return
        self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        self._log_request(klass="text", outcome="error")

    def do_DELETE(self) -> None:
        self._begin_request()
        self._maybe_reload_providers()
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/api/control/"):
            if not self._control_auth(admin_required=True):
                return
            self._handle_control_delete(path)
            return
        self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
        self._log_request(klass="text", outcome="error")

    def _handle_messages(self) -> None:
        """Anthropic Messages surface, served on the same port as the OpenAI one."""
        try:
            body = _read_json_body(self)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(klass="text", outcome="error")
            return
        config = AnthropicConfig(
            providers=self.config.providers,
            sheet=self.config.sheet,
            ceiling_usd=self.config.ceiling_usd,
            window_s=self.config.window_s,
            now=self.config.now,
            rng=self.config.rng,
            env=self.config.env,
            timeout_s=self.config.timeout_budgets.get("text", self.config.timeout_s),
            breaker_failure_threshold=self.config.breaker_failure_threshold,
            breaker_cooldown_s=self.config.breaker_cooldown_s,
            breaker_states=self.config.breaker_states,
            ledger=self.config.ledger,
        )
        status, payload = process_messages(config, body, transport=self.transport)
        self._log_request(klass="text", outcome="ok" if status < 400 else "error")
        self._send_json(status, payload)

    def do_POST(self) -> None:
        self._begin_request()
        self._maybe_reload_providers()
        path = self.path.split("?", 1)[0].rstrip("/")
        if path.startswith("/api/control/"):
            if not self._control_auth(admin_required=True):
                return
            self._handle_control_post(path)
            return
        if path == "/dashboard/prices":
            self._handle_dashboard_write()
            return
        if not self._authorized():
            self._log_denied()
            return
        if self.path.split("?", 1)[0].rstrip("/") == "/v1/messages":
            self._handle_messages()
            return
        if self.path.rstrip("/") != "/v1/chat/completions":
            self._send_json(HTTPStatus.NOT_FOUND, _json_error("not found", "not_found"))
            self._log_request(klass="text", outcome="error")
            return
        try:
            payload = _read_json_body(self)
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(klass="text", outcome="error")
            return

        messages = payload.get("messages")
        if not isinstance(messages, list) or not all(isinstance(m, dict) for m in messages):
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                _json_error("messages must be a list of objects", "invalid_request_error"),
            )
            self._log_request(klass="text", outcome="error")
            return

        try:
            klass = _infer_class(payload)
        except Exception:
            klass = "text"

        timeout = self.config.timeout_budgets.get(klass)
        if timeout is None or not _is_number(timeout) or float(timeout) <= 0:
            self._send_json(
                HTTPStatus.SERVICE_UNAVAILABLE,
                _json_error(f"no timeout budget configured for class {klass!r}", "routing_error"),
            )
            self._log_request(klass=klass, outcome="error")
            return

        routing_payload = (
            payload
            if self.config.allow_model_pinning
            else {key: value for key, value in payload.items() if key != "model"}
        )
        try:
            no_breaker = self.headers.get("X-Switchboard-No-Breaker", "").strip() == "1"
            candidate = _select_candidate(
                self.config, routing_payload, update_breakers=not no_breaker
            )
        except RoutingError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "routing_error"))
            self._log_request(klass=klass, outcome="error")
            return
        except LookupError as exc:
            self._send_json(HTTPStatus.SERVICE_UNAVAILABLE, _json_error(str(exc), "routing_error"))
            self._log_request(klass=klass, outcome="error")
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(klass=klass, outcome="error")
            return

        canary_cfg = self.config.canary
        monitor = self.config.canary_monitor
        target = canary_cfg.get("target_provider")
        if canary_cfg.get("enabled") and target and monitor is not None and not monitor.degraded:
            matching = [
                c
                for c in _candidates_for_class(self.config.providers, klass)
                if c.provider == target
            ]
            requested_model = _resolve_model_name(routing_payload)
            if requested_model is not None:
                matching = [c for c in matching if c.model.name == requested_model]
            if matching:
                candidate = matching[0]
        model_name = candidate.model.name
        chosen_provider = candidate.provider
        chosen_model = model_name
        try:
            tokens_in, tokens_out, projected, _total = _check_cost_gate(
                self.config, payload, model_name
            )
        except PermissionError as exc:
            self._send_json(
                HTTPStatus.TOO_MANY_REQUESTS,
                _json_error(str(exc), "cost_limit", code="spend_ceiling_exceeded"),
            )
            self._log_request(
                klass=klass,
                outcome="error",
                chosen_provider=chosen_provider,
                chosen_model=chosen_model,
            )
            return
        except ValueError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, _json_error(str(exc), "invalid_request_error"))
            self._log_request(
                klass=klass,
                outcome="error",
                chosen_provider=chosen_provider,
                chosen_model=chosen_model,
            )
            return

        # PLAN 5.2: per-user ceiling, before any upstream call.
        try:
            _check_user_spend_gate(self.config, payload, model_name, tokens_in, tokens_out)
        except UserSpendError as exc:
            self._send_rate_limit(exc)
            self._log_request(
                klass=klass,
                outcome="error",
                chosen_provider=chosen_provider,
                chosen_model=chosen_model,
            )
            return

        # Intra-request failover: a rate-limited free tier (429), an
        # upstream billing failure (402), or a 5xx must not bounce the
        # client — retry the next ranked candidate. Other 4xx client
        # errors pass through untouched (retrying a bad request elsewhere
        # is futile).
        retry_candidates: list[Candidate] = []
        for candidate in _candidates_for_class(self.config.providers, klass):
            now = self.config.now()
            failures = (
                self.config.provider_failures.get(candidate.provider, {}),
                self.config.provider_failures.get(_model_breaker_key(candidate), {}),
            )
            if any(
                now - float(failure.get("timestamp", now)) <= self.config.provider_failure_ttl_s
                and failure.get("classification") in {"needs_auth", "out_of_credits"}
                for failure in failures
            ):
                continue
            breaker_transition(
                self.config.breaker_states.get(candidate.provider, BreakerState()),
                now=self.config.now(),
                failure_threshold=self.config.breaker_failure_threshold,
                cooldown_s=self.config.breaker_cooldown_s,
            )
            model_state = breaker_transition(
                self.config.breaker_states.get(_model_breaker_key(candidate), BreakerState()),
                now=self.config.now(),
                failure_threshold=self.config.breaker_failure_threshold,
                cooldown_s=self.config.breaker_cooldown_s,
            )
            if model_state.mode != "open" and not model_state.probe_in_flight:
                retry_candidates.append(candidate)
        # Context-window fit: don't send a 60k-token payload to a model
        # with a 16k window when a bigger-context sibling is available.
        est_tokens = _estimate_tokens(payload)
        retry_candidates = _filter_by_context(retry_candidates, est_tokens)
        retry_candidates.sort(key=lambda c: 0 if c.provider == chosen_provider else 1)
        # Give each provider one slot before trying sibling models. A single
        # exhausted account should not consume the whole failover budget.
        first_by_provider: list[Candidate] = []
        remaining: list[Candidate] = []
        seen_providers: set[str] = set()
        for candidate in retry_candidates:
            if candidate.provider not in seen_providers:
                first_by_provider.append(candidate)
                seen_providers.add(candidate.provider)
            else:
                remaining.append(candidate)
        retry_candidates = first_by_provider + remaining
        last_status: int = HTTPStatus.BAD_GATEWAY
        last_upstream: dict[str, Any] = {
            "error": {"message": "no upstream answered", "type": "upstream_error"}
        }
        skipped_providers: set[str] = set()
        skipped_models: set[str] = set()
        attempts = 0
        saturation_only = False
        attempted_candidates = 0
        for candidate in retry_candidates:
            if attempts >= 5:
                break
            if candidate.provider in skipped_providers:
                continue
            if _model_breaker_key(candidate) in skipped_models:
                continue
            attempts += 1
            attempted_candidates += 1
            chosen_provider = candidate.provider
            chosen_model = candidate.model.name
            # The forward body must carry the CHOSEN candidate's model —
            # a stale model_name from the pre-loop pick makes strict
            # upstreams (meridian, azure) reject the request with 400.
            model_name = candidate.model.name
            provider = _provider_by_name(self.config.providers, chosen_provider)

            forward = dict(payload)
            forward["model"] = model_name
            # Streaming: forward the client's stream flag so SSE is relayed
            # end-to-end; non-stream requests keep the transport's JSON path.
            forward["stream"] = bool(payload.get("stream"))
            # Ask upstreams to include usage in the terminal SSE chunk so the
            # router can record real token counts instead of pre-flight
            # estimates. OpenAI-compatible upstreams accept this on streams.
            if forward["stream"]:
                forward.setdefault("stream_options", {})["include_usage"] = True

            attempt_started = time.perf_counter()
            try:
                keys = self._rotation_keys(provider)
                if len(keys) < 2:
                    status, upstream = call_upstream(
                        provider,
                        forward,
                        float(timeout),
                        self.transport,
                        self.config.env,
                        self.config.exec_semaphore,
                        self.config.exec_queue_timeout_s,
                    )
                else:
                    status, upstream = self._call_with_key_rotation(
                        provider, forward, float(timeout), keys
                    )
            except Exception as exc:
                saturation_only = False
                self._record_latency(candidate, (time.perf_counter() - attempt_started) * 1000)
                if monitor is not None and canary_cfg.get("enabled") and chosen_provider == target:
                    monitor.add(
                        {
                            "ts": self.config.now(),
                            "latency_ms": (time.perf_counter() - attempt_started) * 1000,
                            "outcome": "error",
                        },
                        now=self.config.now(),
                    )
                if not no_breaker:
                    self.config.breaker_states[chosen_provider] = breaker_transition(
                        self.config.breaker_states.get(chosen_provider, BreakerState()),
                        now=self.config.now(),
                        success=False,
                        failure_threshold=self.config.breaker_failure_threshold,
                        cooldown_s=self.config.breaker_cooldown_s,
                    )
                    model_key = _model_breaker_key(candidate)
                    self.config.breaker_states[model_key] = breaker_transition(
                        self.config.breaker_states.get(model_key, BreakerState()),
                        now=self.config.now(),
                        success=False,
                        failure_threshold=self.config.breaker_failure_threshold,
                        cooldown_s=self.config.breaker_cooldown_s,
                    )
                last_status = HTTPStatus.BAD_GATEWAY
                last_upstream = _json_error(
                    f"upstream request failed: {type(exc).__name__}", "upstream_error"
                )
                continue

            self._record_latency(candidate, (time.perf_counter() - attempt_started) * 1000)

            # 429 rate limits, 402 billing exhaustion, missing models and
            # 5xx open the breaker; other 4xx client errors pass through untouched —
            # EXCEPT capacity-shaped 4xx (413, or 400/429 bodies saying
            # rate-limited/overloaded/context-too-big), which should retry
            # the next ranked candidate first: a model that is too small
            # or too busy is not proof the task cannot be served.
            error_value = upstream.get("error") if isinstance(upstream, dict) else None
            error_message = (
                str(error_value.get("message", "")).lower() if isinstance(error_value, dict) else ""
            )
            error_details = json.dumps(upstream, default=str).lower()
            classification = classify_exec_failure(status, upstream)
            error_text = json.dumps(upstream, default=str).lower()
            model_identity_present = candidate.model.name.lower() in error_text
            failure_key = (
                _model_breaker_key(candidate)
                if classification in {"needs_auth", "out_of_credits"} and model_identity_present
                else chosen_provider
            )
            if status >= 400:
                self.config.provider_failures[failure_key] = {
                    "classification": classification,
                    "timestamp": self.config.now(),
                }
            elif status < 400:
                self.config.provider_failures.pop(chosen_provider, None)
                self.config.provider_failures.pop(_model_breaker_key(candidate), None)
            account_quota_exhausted = status in (402, 429) and any(
                marker in error_details
                for marker in (
                    "free-models-per-day",
                    "prepaid_balance_exhausted",
                    "free usage limit reached",
                )
            )
            exec_saturated = (
                status == HTTPStatus.SERVICE_UNAVAILABLE and error_message == "exec queue saturated"
            )
            if exec_saturated:
                saturation_only = attempted_candidates == 1 or saturation_only
            else:
                saturation_only = False
            model_not_found = status == 404 or (
                status == 400
                and (
                    "model-not-found" in error_message
                    or "model not found" in error_message
                    or "model_not_found" in error_message
                )
            )
            capacity_4xx = status == 413 or _CAPACITY_RE.search(error_message) is not None
            failover_worthy = (
                status == 429 or status == 402 or status >= 500 or model_not_found or capacity_4xx
            )
            permanent_failure = classification in {"needs_auth", "out_of_credits"}
            model_key = _model_breaker_key(candidate)
            # A successful HTTP status is not a successful streaming request
            # until the response body has been consumed without error.
            if (
                not no_breaker
                and not exec_saturated
                and not permanent_failure
                and (
                    failover_worthy
                    or not (status < 400 and isinstance(upstream, (_SSEStream, bytes)))
                )
            ):
                self.config.breaker_states[chosen_provider] = breaker_transition(
                    self.config.breaker_states.get(chosen_provider, BreakerState()),
                    now=self.config.now(),
                    success=not failover_worthy,
                    failure_threshold=self.config.breaker_failure_threshold,
                    cooldown_s=self.config.breaker_cooldown_s,
                )
                self.config.breaker_states[model_key] = breaker_transition(
                    self.config.breaker_states.get(model_key, BreakerState()),
                    now=self.config.now(),
                    success=not failover_worthy,
                    failure_threshold=self.config.breaker_failure_threshold,
                    cooldown_s=self.config.breaker_cooldown_s,
                )
            if model_not_found and self.config.config_path is not None:
                try:
                    set_model_enabled(self.config.config_path, chosen_provider, chosen_model, False)
                    self._reload_providers()
                except ValidationError:
                    # Keep the request's failover behavior if quarantine cannot
                    # be persisted; the breaker still protects this process.
                    pass
            if status == 429 and getattr(self.config, "rotation_enabled", False):
                # Rotation: park the throttled upstream for the backoff window
                # so subsequent requests rotate to other providers instead of
                # hammering the one that just rate-limited.
                throttle_for = float(getattr(self.config, "rotation_backoff_s", 30.0))
                self.config.throttled_until[chosen_provider] = self.config.now() + throttle_for
            if failover_worthy:
                if account_quota_exhausted or permanent_failure:
                    if failure_key == _model_breaker_key(candidate):
                        skipped_models.add(failure_key)
                    else:
                        skipped_providers.add(chosen_provider)
                last_status = status
                last_upstream = (
                    upstream
                    if isinstance(upstream, dict)
                    else _json_error("upstream returned non-object JSON", "upstream_error")
                )
                continue

            # Streaming response: relay upstream SSE bytes verbatim with
            # SSE headers. Failover already happened before this point —
            # once bytes flow, a mid-stream upstream error is the
            # upstream's problem (clients see truncated SSE, breakers
            # record the outcome).
            self.config.throttled_until.pop(chosen_provider, None)
            if isinstance(upstream, (_SSEStream, bytes)):
                model_key = _model_breaker_key(candidate)
                if monitor is not None and canary_cfg.get("enabled") and chosen_provider == target:
                    monitor.add(
                        {
                            "ts": self.config.now(),
                            "latency_ms": (time.perf_counter() - attempt_started) * 1000,
                            "outcome": "ok" if status < 400 else "error",
                        },
                        now=self.config.now(),
                    )
                if isinstance(upstream, _SSEStream):
                    try:
                        raw_stream = self._send_sse_stream(
                            upstream,
                            model_name=model_name,
                            tokens_in=tokens_in,
                            tokens_out=tokens_out,
                        )
                    except Exception as exc:
                        if isinstance(exc, _SSEClientDisconnect):
                            self._log_request(
                                klass=klass,
                                outcome="client_disconnect",
                                chosen_provider=chosen_provider,
                                chosen_model=chosen_model,
                                spend_usd=projected,
                                tokens_in=tokens_in,
                                tokens_out=tokens_out,
                                stream=True,
                            )
                            return
                        # Headers may already be on the wire, so the client
                        # sees a truncated stream. Preserve the read failure
                        # in the route log rather than letting it skip logging.
                        error_body: object = {
                            "type": type(exc).__name__,
                            "message": str(exc),
                            "response_body": bytes(upstream.received).decode("utf-8", "replace"),
                        }
                        if not no_breaker:
                            self.config.breaker_states[chosen_provider] = breaker_transition(
                                self.config.breaker_states.get(chosen_provider, BreakerState()),
                                now=self.config.now(),
                                success=False,
                                failure_threshold=self.config.breaker_failure_threshold,
                                cooldown_s=self.config.breaker_cooldown_s,
                            )
                            self.config.breaker_states[model_key] = breaker_transition(
                                self.config.breaker_states.get(model_key, BreakerState()),
                                now=self.config.now(),
                                success=False,
                                failure_threshold=self.config.breaker_failure_threshold,
                                cooldown_s=self.config.breaker_cooldown_s,
                            )
                        self._log_request(
                            klass=klass,
                            outcome="error",
                            chosen_provider=chosen_provider,
                            chosen_model=chosen_model,
                            spend_usd=projected,
                            tokens_in=tokens_in,
                            tokens_out=tokens_out,
                            stream=True,
                            upstream_status=int(HTTPStatus.BAD_GATEWAY),
                            error_body=error_body,
                        )
                        return
                else:
                    raw_stream = upstream
                if isinstance(upstream, bytes):
                    self._send_stream_bytes(upstream)
                if not no_breaker:
                    self.config.breaker_states[chosen_provider] = breaker_transition(
                        self.config.breaker_states.get(chosen_provider, BreakerState()),
                        now=self.config.now(),
                        success=True,
                        failure_threshold=self.config.breaker_failure_threshold,
                        cooldown_s=self.config.breaker_cooldown_s,
                    )
                    self.config.breaker_states[model_key] = breaker_transition(
                        self.config.breaker_states.get(model_key, BreakerState()),
                        now=self.config.now(),
                        success=True,
                        failure_threshold=self.config.breaker_failure_threshold,
                        cooldown_s=self.config.breaker_cooldown_s,
                    )
                tok_in, tok_out = _extract_sse_usage(raw_stream, tokens_in, tokens_out)
                stream_outcome = "ok" if status < 400 else "error"
                self._log_request(
                    klass=klass,
                    outcome=stream_outcome,
                    chosen_provider=chosen_provider,
                    chosen_model=chosen_model,
                    spend_usd=projected,
                    tokens_in=tok_in,
                    tokens_out=tok_out,
                    stream=True,
                    upstream_status=status if stream_outcome == "error" else None,
                    error_body=_upstream_error_body(upstream),
                )
                return
            if not isinstance(upstream, dict):
                last_status = HTTPStatus.BAD_GATEWAY
                last_upstream = _json_error("upstream returned non-object JSON", "upstream_error")
                continue

            if monitor is not None and canary_cfg.get("enabled") and chosen_provider == target:
                monitor.add(
                    {
                        "ts": self.config.now(),
                        "latency_ms": (time.perf_counter() - attempt_started) * 1000,
                        "outcome": "ok" if status < 400 else "error",
                    },
                    now=self.config.now(),
                )

            # Record projected spend after a successful forward attempt.
            record = {
                "model": model_name,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "ts": self.config.now(),
            }
            self.config.ledger.append(record)
            user = self.config.current_user
            if user is not None and _per_user_cap(self.config) is not None:
                self.config.user_ledger.append({**record, "user": user})

            outcome = "error" if status >= 400 else "ok"
            # Token tally: prefer the upstream's own usage counts, fall back
            # to the pre-flight estimate when the upstream omitted usage.
            usage = upstream.get("usage") if isinstance(upstream, dict) else None
            if isinstance(usage, dict):
                tok_in = int(usage.get("prompt_tokens", tokens_in))
                tok_out = int(usage.get("completion_tokens", tokens_out))
            else:
                tok_in, tok_out = tokens_in, tokens_out
            # Log before the response goes out: a client that holds the
            # response is then guaranteed a matching log record, even if it
            # disconnects mid-write.
            self._log_request(
                klass=klass,
                outcome=outcome,
                chosen_provider=chosen_provider,
                chosen_model=chosen_model,
                spend_usd=projected,
                tokens_in=tok_in,
                tokens_out=tok_out,
                stream=bool(payload.get("stream")),
            )
            self._send_json(status, _normalize_upstream_response(upstream, model_name))
            return

        # Every candidate failed or was breaker-skipped.
        if saturation_only and attempted_candidates:
            last_upstream = _json_error("exec queue saturated", "routing_error")
        if "error" not in last_upstream:
            last_upstream = _json_error(str(last_upstream), "upstream_error")
        # Capture the upstream's own error body before wrapping so the route
        # log records the real upstream status + error class, not the
        # client-facing wrapper.
        error_body = _upstream_error_body(last_upstream)
        # Wrap the terminal error so clients (Hermes) recognise it as an
        # upstream failure, not a switchboard-side rate limit.  The
        # OpenRouter-compatible metadata shape lets the error classifier
        # route this to upstream_rate_limit → immediate fallback instead
        # of backoff-retry on the same route.
        last_upstream = _wrap_for_client(
            last_upstream,
            provider_name=chosen_provider,
            status=last_status,
        )
        if saturation_only and attempted_candidates:
            # Local capacity, not upstream ill-health: tell the client it is a
            # switchboard routing condition instead of wrapping it as an
            # upstream failure.
            last_upstream = _json_error("exec queue saturated", "routing_error")
        self._send_json(last_status, last_upstream)
        self._log_request(
            klass=klass,
            outcome="error",
            chosen_provider=chosen_provider,
            chosen_model=chosen_model,
            spend_usd=projected,
            stream=bool(payload.get("stream")),
            upstream_status=last_status,
            error_body=error_body,
        )
        return


class ProxyServer(ThreadingHTTPServer):
    def __init__(self, server_address: tuple[str, int], config: ProxyConfig, transport: Transport):
        super().__init__(server_address, _Handler)
        self.proxy_config = config
        self.transport = transport
        # The key store this server opened itself (never an injected one), so
        # server_close() can release exactly what it owns.
        self.opened_key_store: KeyStore | None = None
        # mtime_ns of the config file at the last provider reload, so each
        # request can pick up external edits with a single stat().
        self.config_mtime: int | None = None
        # Serialize control-plane config writes + reloads, and hold the
        # single-use confirmation codes for destructive actions.
        self.control_lock = threading.RLock()
        self.preview_store: Any = None

    def server_close(self) -> None:
        try:
            super().server_close()
        finally:
            if self.opened_key_store is not None:
                self.opened_key_store.close()
                self.opened_key_store = None


def make_server(
    server_address: tuple[str, int],
    config: ProxyConfig,
    *,
    transport: Transport | None = None,
) -> ProxyServer:
    return ProxyServer(server_address, config, transport or _http_transport)
