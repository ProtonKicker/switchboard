"""Data layer for the viewing dashboard and control panel.

Reads the JSON-lines request log (one JSON object per served request, written
by the hub's request logger; the path comes from ``SWITCHBOARD_LOG_FILE``,
defaulting to ``server.log`` in the cwd) plus breaker states, and builds an
aggregate snapshot. Stdlib only; every clock is injected; malformed lines are
skipped; no credentials, hashes, or request ids are ever carried forward.
"""

from __future__ import annotations

import json
import math
import os
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from switchboard.availability import BreakerState, breaker_transition
from switchboard.providers import (
    CAPABILITY_CLASSES,
    KIND_EXEC,
    Model,
    Provider,
    pool_context_window,
)
from switchboard.routing_log import OUTCOMES

LOG_PATH_ENV = "SWITCHBOARD_LOG_FILE"
DEFAULT_LOG_PATH = Path("server.log")

RECENT_REQUEST_LIMIT = 50
MODEL_HEALTH_WINDOW = 100

Clock = Callable[[], float]


@dataclass(frozen=True)
class RequestRecord:
    """One kept JSON-lines request record.

    Only the fields the dashboard aggregates survive parsing: ``ts``,
    ``klass``, the chosen provider/model, ``latency_ms``, ``outcome``,
    ``spend_usd``, token counts, ``stream``, ``upstream_status`` and a
    redacted ``error_body`` snippet. Request ids and every credential-shaped
    field are dropped here, never carried forward.
    """

    ts: float
    klass: str
    model: str
    latency_ms: float
    outcome: str
    spend_usd: float
    tokens_in: int = 0
    tokens_out: int = 0
    provider: str = ""
    stream: bool = False
    upstream_status: int | None = None
    error_body: str = ""


_CREDENTIAL_PATTERNS = (
    re.compile(r"(?i)bearer\s+[A-Za-z0-9._~+/=-]+"),
    re.compile(r"\bsk-[A-Za-z0-9._~+/=-]{6,}"),
    re.compile(r"(?i)(api[_-]?key|token|secret)\s*[:=]\s*[^\s,;\"']+"),
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
)


def _safe_error_snippet(raw: object, limit: int = 120) -> str:
    """Redact credential-shaped text from upstream error diagnostics."""
    if not isinstance(raw, str):
        return ""
    text = raw.strip()
    for pattern in _CREDENTIAL_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text[:limit]


def _finite_number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if not math.isfinite(number):
        return None
    return number


def _latency_percentiles(records: Sequence[RequestRecord]) -> dict[str, float | int]:
    values = sorted(record.latency_ms for record in records)

    def at(fraction: float) -> float:
        if not values:
            return 0.0
        pos = (len(values) - 1) * fraction
        lo = int(pos)
        hi = min(lo + 1, len(values) - 1)
        return float(values[lo] + (values[hi] - values[lo]) * (pos - lo))

    return {"p50": at(0.5), "p95": at(0.95), "p99": at(0.99), "n": len(values)}


def parse_request_record(raw: object) -> RequestRecord | None:
    """Parse one log line's JSON value; ``None`` when the line is skipped.

    A record is kept only when it is a JSON object with a usable
    ``chosen_model`` (the model the request was routed to) and valid
    ``ts``, ``klass``, ``latency_ms`` and ``outcome``; ``spend_usd``
    defaults to ``0.0`` when absent.
    """
    if not isinstance(raw, Mapping):
        return None
    model = raw.get("chosen_model")
    if not isinstance(model, str) or not model.strip():
        return None
    ts = _finite_number(raw.get("ts"))
    if ts is None:
        return None
    klass = raw.get("klass")
    if not isinstance(klass, str) or klass not in CAPABILITY_CLASSES:
        return None
    latency_ms = _finite_number(raw.get("latency_ms"))
    if latency_ms is None or latency_ms < 0.0:
        return None
    outcome = raw.get("outcome")
    if not isinstance(outcome, str) or outcome not in OUTCOMES:
        return None
    spend_usd = _finite_number(raw.get("spend_usd", 0.0))
    if spend_usd is None or spend_usd < 0.0:
        return None
    tokens_in = raw.get("tokens_in", 0)
    tokens_out = raw.get("tokens_out", 0)
    if (
        isinstance(tokens_in, bool)
        or not isinstance(tokens_in, int)
        or tokens_in < 0
        or isinstance(tokens_out, bool)
        or not isinstance(tokens_out, int)
        or tokens_out < 0
    ):
        return None
    provider = raw.get("chosen_provider")
    status = raw.get("upstream_status")
    return RequestRecord(
        ts=ts,
        klass=klass,
        model=model,
        latency_ms=latency_ms,
        outcome=outcome,
        spend_usd=spend_usd,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
        provider=provider if isinstance(provider, str) else "",
        stream=bool(raw.get("stream", False)),
        upstream_status=(
            status if isinstance(status, int) and not isinstance(status, bool) else None
        ),
        error_body=_safe_error_snippet(raw.get("error_body")),
    )


def resolve_log_path() -> Path:
    """The request-log path: the env override, else ``server.log``."""
    override = os.environ.get(LOG_PATH_ENV)
    if override:
        return Path(override)
    return DEFAULT_LOG_PATH


def load_rows(log_path: Path | str | None = None) -> list[RequestRecord]:
    """Read every kept request record from the JSON-lines log.

    A missing or unreadable file yields ``[]``. Each line is parsed as
    JSON; blank lines and lines that are not JSON objects, or that fail
    :func:`parse_request_record`, are skipped.
    """
    path = resolve_log_path() if log_path is None else Path(log_path)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    records: list[RequestRecord] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        try:
            raw = json.loads(line)
        except json.JSONDecodeError:
            continue
        record = parse_request_record(raw)
        if record is not None:
            records.append(record)
    return records


def _resolve_now(now: Clock | float) -> float:
    current = now() if callable(now) else now
    return float(current)


def breaker_state_label(
    state: BreakerState,
    now: float,
    *,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
) -> str:
    """Map a breaker state to the dashboard label: healthy/open/degraded.

    An ``open`` breaker whose cooldown has elapsed resolves to ``half-open``
    (degraded); an unexpired ``open`` stays open.
    """
    resolved = breaker_transition(
        state,
        now=now,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
    )
    if resolved.mode == "open":
        return "open"
    if resolved.mode == "half-open":
        return "degraded"
    return "healthy"


def _usd_to_cny() -> float:
    """USD→CNY rate for the dashboard's default CNY display.

    Resolution order: an explicit ``SWITCHBOARD_USD_TO_CNY`` env override, then
    a live fetch from open.er-api.com when ``SWITCHBOARD_LIVE_RATE`` is set
    (production), else the fixed 7.2 fallback. Tests stay hermetic by default.
    """
    override = os.environ.get("SWITCHBOARD_USD_TO_CNY")
    if override:
        try:
            value = float(override)
            if 1.0 < value < 30.0:
                return value
        except ValueError:
            pass
    if not os.environ.get("SWITCHBOARD_LIVE_RATE"):
        return 7.2
    import urllib.request

    with suppress(Exception):
        with urllib.request.urlopen("https://open.er-api.com/v6/latest/USD", timeout=2.5) as resp:
            body = json.load(resp)
        rate = float(body["rates"]["CNY"])
        if 1.0 < rate < 30.0:
            return rate
    return 7.2


def _endpoint_label(provider: Provider) -> str:
    """Short, secret-free label for where a provider sends traffic.

    HTTP providers render as their host (never the full URL, which could
    carry credentials in a query string); CLI providers as the executable's
    name (never the argv, which could carry flags or keys).
    """
    if provider.kind == KIND_EXEC:
        command = provider.command or ()
        return Path(command[0]).name if command else "cli"
    base_url = provider.base_url or ""
    return urlsplit(base_url).netloc or base_url


def _request_row(record: RequestRecord) -> dict[str, Any]:
    """One call-history row (never request ids or credentials)."""
    return {
        "ts": record.ts,
        "klass": record.klass,
        "model": record.model,
        "provider": record.provider,
        "latency_ms": record.latency_ms,
        "outcome": record.outcome,
        "spend_usd": record.spend_usd,
        "tokens_in": record.tokens_in,
        "tokens_out": record.tokens_out,
        "stream": record.stream,
        "upstream_status": record.upstream_status,
        "error_body": record.error_body,
    }


def history_page(
    records: Iterable[RequestRecord], *, offset: int = 0, limit: int = 10
) -> dict[str, Any]:
    """One newest-first page of the call history, plus the total count.

    The page in the dashboard polls is capped at ``RECENT_REQUEST_LIMIT``
    so the 5s stats poll stays light; older requests are served page by
    page through here (``GET /dashboard/history``), which the call-history
    pager fetches on demand instead of shipping the whole log every poll.
    """
    ordered = sorted(records, key=lambda item: item.ts, reverse=True)
    total = len(ordered)
    start = max(0, offset)
    stop = start + max(0, limit)
    return {
        "total": total,
        "offset": start,
        "limit": max(0, limit),
        "requests": [_request_row(record) for record in ordered[start:stop]],
    }


def build_dashboard_data(
    records: Iterable[RequestRecord],
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    health_payload: Mapping[str, Any] | None = None,
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
    ceiling_usd: float = 50.0,
) -> dict[str, Any]:
    """Aggregate request records into the dashboard snapshot."""
    current = _resolve_now(now)
    record_list = list(records)

    cutoff_1h = current - 3600.0
    cutoff_24h = current - 86400.0
    requests_last_1h = sum(1 for record in record_list if record.ts >= cutoff_1h)
    requests_last_24h = sum(1 for record in record_list if record.ts >= cutoff_24h)
    day_start = current - (current % 86400.0)
    spend_today = float(sum(record.spend_usd for record in record_list if record.ts >= day_start))

    # Token usage tallies (in + out), per window.
    def _tokens(recs: list[RequestRecord]) -> tuple[int, int]:
        return (
            sum(record.tokens_in for record in recs),
            sum(record.tokens_out for record in recs),
        )

    recs_1h = [record for record in record_list if record.ts >= cutoff_1h]
    recs_24h = [record for record in record_list if record.ts >= cutoff_24h]
    recs_day = [record for record in record_list if record.ts >= day_start]
    tokens_in_1h, tokens_out_1h = _tokens(recs_1h)
    tokens_in_24h, tokens_out_24h = _tokens(recs_24h)
    tokens_in_day, tokens_out_day = _tokens(recs_day)

    # Full configured pool, with provider context per model. Models that appear
    # in the log but are no longer configured are intentionally hidden — the
    # dashboard reflects what the router can serve today, not stale traffic.
    pool: list[tuple[Provider, Model]] = []
    seen: set[str] = set()
    for provider in providers:
        for model in provider.models:
            if model.name not in seen:
                seen.add(model.name)
                pool.append((provider, model))

    models: list[dict[str, Any]] = []
    all_models: list[dict[str, Any]] = []
    for provider, model in pool:
        name = model.name
        group = [record for record in record_list if record.model == name]
        recent_model = sorted(group, key=lambda record: record.ts, reverse=True)[
            :MODEL_HEALTH_WINDOW
        ]
        requests = len(group)
        group_tokens_in = sum(record.tokens_in for record in group)
        group_tokens_out = sum(record.tokens_out for record in group)
        if requests:
            avg_latency_ms = sum(record.latency_ms for record in group) / requests
            ok_count = sum(1 for record in group if record.outcome == "ok")
            measured = sum(1 for record in group if record.outcome != "client_disconnect")
            success_rate = ok_count / measured if measured else 0.0
        else:
            avg_latency_ms = 0.0
            success_rate = 0.0
        models.append(
            {
                "model": name,
                "requests": requests,
                "avg_latency_ms": avg_latency_ms,
                "success_rate": success_rate,
                "tokens": group_tokens_in + group_tokens_out,
            }
        )
        all_models.append(
            {
                "model": name,
                "provider": provider.name,
                "kind": provider.kind,
                "tier": provider.tier_of(model),
                "rank": int(getattr(model, "rank", 0) or 0),
                "capabilities": sorted(getattr(model, "capabilities", ())),
                "context_window": getattr(model, "context_window", None),
                "enabled": bool(getattr(model, "enabled", True)),
                "requests": requests,
                "avg_latency_ms": avg_latency_ms,
                "success_rate": success_rate,
                "tokens": group_tokens_in + group_tokens_out,
                "tokens_in": group_tokens_in,
                "tokens_out": group_tokens_out,
                "spend_usd": float(sum(record.spend_usd for record in group)),
                "health": (
                    "unknown"
                    if not recent_model
                    else "healthy"
                    if all(
                        r.outcome == "ok" for r in recent_model if r.outcome != "client_disconnect"
                    )
                    and any(r.outcome != "client_disconnect" for r in recent_model)
                    else "degraded"
                ),
                "latency_ms": _latency_percentiles(recent_model),
            }
        )

    classes: list[dict[str, Any]] = []
    for klass in sorted(CAPABILITY_CLASSES):
        count = sum(1 for record in record_list if record.klass == klass)
        classes.append({"class": klass, "requests": count})

    # Time series: 24 hourly buckets aligned to hour boundaries (24h window).
    hour_start = current - (current % 3600.0)
    series_24h: list[dict[str, Any]] = []
    for i in range(24, 0, -1):
        start = hour_start - i * 3600.0
        end = hour_start - (i - 1) * 3600.0
        group = [record for record in record_list if start <= record.ts < end]
        series_24h.append(
            {
                "ts": start,
                "requests": len(group),
                "avg_latency_ms": (sum(record.latency_ms for record in group) / len(group))
                if group
                else 0.0,
                "success_rate": (
                    sum(1 for record in group if record.outcome == "ok")
                    / sum(1 for record in group if record.outcome != "client_disconnect")
                )
                if any(record.outcome != "client_disconnect" for record in group)
                else 0.0,
            }
        )
    # Current (partial) hour so the chart shows the latest traffic.
    if hour_start < current:
        group = [record for record in record_list if hour_start <= record.ts < current]
        series_24h.append(
            {
                "ts": hour_start,
                "requests": len(group),
                "avg_latency_ms": (sum(record.latency_ms for record in group) / len(group))
                if group
                else 0.0,
                "success_rate": (
                    sum(1 for record in group if record.outcome == "ok")
                    / sum(1 for record in group if record.outcome != "client_disconnect")
                )
                if any(record.outcome != "client_disconnect" for record in group)
                else 0.0,
            }
        )

    # Breakers: one entry per configured upstream provider (ignore model-level keys).
    # Every configured provider is listed even when a probe quarantined all of
    # its models, so an unconfigured-looking blank in the Providers grid always
    # means "not in the config", never "configured but unhealthy".
    breakers: list[dict[str, Any]] = []
    for provider in providers:
        state = breaker_states.get(provider.name, BreakerState())
        provider_models = list(provider.models)
        routable = sum(1 for model in provider_models if getattr(model, "enabled", True))
        breakers.append(
            {
                "provider": provider.name,
                "kind": provider.kind,
                "endpoint": _endpoint_label(provider),
                "models_total": len(provider_models),
                "models_routable": routable,
                "all_quarantined": bool(provider_models) and routable == 0,
                "state": breaker_state_label(
                    state,
                    current,
                    failure_threshold=failure_threshold,
                    cooldown_s=cooldown_s,
                ),
            }
        )

    # Call history: newest first, capped; no request ids or credentials.
    recent_requests: list[dict[str, Any]] = [
        _request_row(record)
        for record in sorted(record_list, key=lambda item: item.ts, reverse=True)[
            :RECENT_REQUEST_LIMIT
        ]
    ]

    outcomes_24h = {
        name: sum(1 for record in recs_24h if record.outcome == name)
        for name in ("ok", "error", "denied", "client_disconnect")
    }
    latency_overall = _latency_percentiles(recs_24h)
    latency_by_class = {
        klass: _latency_percentiles([record for record in recs_24h if record.klass == klass])
        for klass in sorted(CAPABILITY_CLASSES)
    }
    recent_errors = [
        _request_row(record)
        for record in sorted(
            (record for record in recs_24h if record.outcome == "error"),
            key=lambda item: item.ts,
            reverse=True,
        )[:10]
    ]
    provider_failures_summary = list((health_payload or {}).get("provider_failures") or [])

    return {
        "auth_mode": auth_mode,
        "outcomes_24h": outcomes_24h,
        "latency_overall": latency_overall,
        "latency_by_class": latency_by_class,
        "recent_errors": recent_errors,
        "provider_failures_summary": provider_failures_summary,
        "requests_last_1h": requests_last_1h,
        "requests_last_24h": requests_last_24h,
        "recent_requests": recent_requests,
        "recent_requests_total": len(record_list),
        "series_24h": series_24h,
        "tokens_in_1h": tokens_in_1h,
        "tokens_out_1h": tokens_out_1h,
        "tokens_total_1h": tokens_in_1h + tokens_out_1h,
        "tokens_in_24h": tokens_in_24h,
        "tokens_out_24h": tokens_out_24h,
        "tokens_total_24h": tokens_in_24h + tokens_out_24h,
        "tokens_in_today": tokens_in_day,
        "tokens_out_today": tokens_out_day,
        "tokens_total_today": tokens_in_day + tokens_out_day,
        "models": models,
        "all_models": all_models,
        "classes": classes,
        "breakers": breakers,
        "lanes": list((health_payload or {}).get("lanes") or []),
        "pool_context": pool_context_window(providers),
        "spend_today": spend_today,
        "currency": "CNY",
        "usd_to_cny": _usd_to_cny(),
        "ceiling_usd": ceiling_usd,
    }


def collect_dashboard_data(
    log_path: Path | str | None = None,
    *,
    providers: Sequence[Provider],
    breaker_states: Mapping[str, BreakerState],
    health_payload: Mapping[str, Any] | None = None,
    auth_mode: str,
    now: Clock | float,
    failure_threshold: int = 3,
    cooldown_s: float = 30.0,
    ceiling_usd: float = 50.0,
) -> dict[str, Any]:
    """Load the request log (if any) and aggregate the snapshot."""
    records = load_rows(log_path)
    return build_dashboard_data(
        records,
        providers=providers,
        breaker_states=breaker_states,
        health_payload=health_payload,
        auth_mode=auth_mode,
        now=now,
        failure_threshold=failure_threshold,
        cooldown_s=cooldown_s,
        ceiling_usd=ceiling_usd,
    )


def _model_rows(models: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in models:
        rows.append(
            "<tr>"
            f"<td>{escape(str(entry['model']))}</td>"
            f"<td>{int(entry['requests'])}</td>"
            f"<td>{float(entry['avg_latency_ms']):.1f}</td>"
            f"<td>{float(entry['success_rate']):.0%}</td>"
            "</tr>"
        )
    return rows


def _class_rows(classes: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in classes:
        rows.append(
            f'<span class="chip"><span class="k">{escape(str(entry["class"]))}</span>'
            f'<span class="v">{int(entry["requests"])}</span></span>'
        )
    return rows


def _breaker_rows(breakers: Sequence[Mapping[str, Any]]) -> list[str]:
    rows: list[str] = []
    for entry in breakers:
        rows.append(
            "<tr>"
            f"<td>{escape(str(entry['provider']))}</td>"
            f"<td>{escape(str(entry['state']))}</td>"
            "</tr>"
        )
    return rows


def _fmt_tok(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}k"
    return str(n)


def _all_model_rows(all_models: Sequence[Mapping[str, Any]]) -> list[str]:
    """Server-rendered rows for the ALL MODELS table (full configured pool)."""
    rows: list[str] = []
    for entry in sorted(all_models, key=lambda m: (str(m["provider"]), -int(m.get("rank") or 0))):
        ctx = entry.get("context_window") or "—"
        if isinstance(ctx, int):
            ctx = f"{ctx:,}"
        caps = ", ".join(entry.get("capabilities") or []) or "—"
        health = str(entry.get("health") or "healthy")
        hcls = "ok" if health == "healthy" else ("bad" if health == "open" else "warn")
        rows.append(
            "<div class='amrow'>"
            f"<span class='am-name' title='{escape(str(entry['model']))}'>"
            f"{escape(str(entry['model']))}</span>"
            f"<span class='am-prov'>{escape(str(entry['provider']))}</span>"
            f"<span class='am-tier {escape(str(entry['tier']))}'>"
            f"{escape(str(entry['tier']))}</span>"
            f"<span class='am-rank'>{int(entry['rank'])}</span>"
            f"<span class='am-caps'>{escape(caps)}</span>"
            f"<span class='am-ctx'>{escape(str(ctx))}</span>"
            f"<span class='am-runs'>{int(entry['requests'])}</span>"
            f"<span class='am-tok'>{_fmt_tok(int(entry['tokens']))}</span>"
            f"<span class='am-success'>{float(entry['success_rate']):.0%}</span>"
            f"<span class='am-health {hcls}'>{health}</span>"
            "</div>"
        )
    return rows
