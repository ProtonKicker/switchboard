"""PLAN 2.1 — OpenAI-compatible proxy (non-streaming).

Deterministic, no live network: the upstream HTTP call is injected as a
transport callable. The server runs on a local ephemeral port in a thread.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from switchboard.availability import BreakerState
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.routing import Candidate
from switchboard.server import (
    LATENCY_WINDOW_SIZE,
    ProxyConfig,
    _filter_by_context,
    _http_transport,
    _select_candidate,
    _SSEStream,
    latency_percentiles,
    make_server,
)


def test_latency_percentiles_table() -> None:
    cases = [
        ([], {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}),
        ([7.0], {"p50": 7.0, "p95": 7.0, "p99": 7.0, "n": 1}),
        ([1.0, 2.0, 3.0, 4.0, 5.0], {"p50": 3.0, "p95": 4.8, "p99": 4.96, "n": 5}),
    ]
    for samples, expected in cases:
        assert latency_percentiles(samples) == expected


def test_latency_window_evicts_oldest_and_is_per_model() -> None:
    from collections import deque

    windows = {
        "alpha/model-a": deque(range(LATENCY_WINDOW_SIZE + 1), maxlen=LATENCY_WINDOW_SIZE),
        "bravo/model-a": deque([900.0], maxlen=LATENCY_WINDOW_SIZE),
    }
    windows["alpha/model-a"].append(101.0)
    assert len(windows["alpha/model-a"]) == LATENCY_WINDOW_SIZE
    assert windows["alpha/model-a"][0] == 2
    assert latency_percentiles(windows["bravo/model-a"]) == {
        "p50": 900.0,
        "p95": 900.0,
        "p99": 900.0,
        "n": 1,
    }


AUTH_TOKEN = "sk-secret-token-123"

SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
    "pricey-model": Price(10.00, 30.00, "published", "https://example/pricing", "2026-12-04"),
}


def _provider(name: str, tier: str, models: list[tuple[str, frozenset[str]]]) -> Provider:
    return Provider(
        name=name,
        kind="remote",
        base_url=f"https://{name}.example/v1",
        models=tuple(Model(model_name, caps) for model_name, caps in models),
        cost_tier=tier,
        key_env=f"{name.upper()}_KEY",
    )


POOL = [
    _provider("bravo", "free", [("cheap-model", frozenset({"text", "fast"}))]),
    _provider("alpha", "premium", [("pricey-model", frozenset({"text", "vision", "long"}))]),
]


@dataclass
class Call:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[Call] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(Call(url=url, headers=dict(headers), body=dict(body)))
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        return self.responses.pop(0)


def _start_server(**kwargs: Any):
    config = ProxyConfig(
        providers=kwargs.pop("providers", POOL),
        sheet=kwargs.pop("sheet", SHEET),
        ceiling_usd=kwargs.pop("ceiling_usd", 10.0),
        window_s=kwargs.pop("window_s", 3600.0),
        now=kwargs.pop("now", lambda: 1000.0),
        rng=kwargs.pop("rng", __import__("random").Random(0)),
        env=kwargs.pop(
            "env",
            {
                "SWITCHBOARD_AUTH_TOKEN": AUTH_TOKEN,
                "BRAVO_KEY": "sk-bravo",
                "ALPHA_KEY": "sk-alpha",
            },
        ),
        timeout_s=kwargs.pop("timeout_s", 10.0),
        breaker_failure_threshold=kwargs.pop("breaker_failure_threshold", 3),
    )
    server = make_server(("127.0.0.1", 0), config, transport=kwargs.pop("transport"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"
    return server, base


def _request(
    method: str,
    url: str,
    body: dict[str, Any] | None = None,
    *,
    extra_headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {AUTH_TOKEN}"}
    headers.update(extra_headers or {})
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_models_lists_pool() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request("GET", f"{base}/v1/models")
        assert status == 200
        assert payload["object"] == "list"
        ids = [item["id"] for item in payload["data"]]
        assert ids == ["cheap-model", "pricey-model"]
        assert all(item["object"] == "model" for item in payload["data"])
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("upstream_status", [400, 429, 502])
def test_no_breaker_header_preserves_states_on_failures(upstream_status: int) -> None:
    from switchboard.server import _model_breaker_key

    transport = FakeTransport([(upstream_status, {"error": {"message": "probe failure"}})])
    server, base = _start_server(transport=transport, providers=POOL[1:])
    try:
        candidate = Candidate("alpha", "premium", POOL[1].models[0])
        initial = {
            "alpha": BreakerState("closed", 2, 900.0),
            _model_breaker_key(candidate): BreakerState("closed", 2, 900.0),
        }
        server.proxy_config.breaker_states.update(initial)
        status, _ = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "pricey-model", "messages": [{"role": "user", "content": "hi"}]},
            extra_headers={"X-Switchboard-No-Breaker": "1"},
        )
        assert status == upstream_status
        assert server.proxy_config.breaker_states == initial
    finally:
        server.shutdown()
        server.server_close()


def test_no_breaker_header_success_does_not_close_or_change_states() -> None:
    from switchboard.server import _model_breaker_key

    transport = FakeTransport([(200, {"id": "ok", "choices": [], "usage": {}})])
    server, base = _start_server(transport=transport, providers=POOL[1:])
    try:
        candidate = Candidate("alpha", "premium", POOL[1].models[0])
        initial = {
            "alpha": BreakerState("closed", 2, 900.0),
            _model_breaker_key(candidate): BreakerState("closed", 2, 900.0),
        }
        server.proxy_config.breaker_states.update(initial)
        status, _ = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "pricey-model", "messages": [{"role": "user", "content": "hi"}]},
            extra_headers={"X-Switchboard-No-Breaker": "1"},
        )
        assert status == 200
        assert server.proxy_config.breaker_states == initial
    finally:
        server.shutdown()
        server.server_close()


def test_chat_completions_routes_and_forwards() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-1",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hi"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                },
            )
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "cheap-model", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "hi"
        assert len(transport.calls) == 1
        call = transport.calls[0]
        assert call.url == "https://bravo.example/v1/chat/completions"
        auth = call.headers.get("Authorization") or call.headers.get("authorization")
        assert auth == "Bearer sk-bravo"
        assert call.body["model"] == "cheap-model"
        assert call.body["messages"][0]["content"] == "hello"
    finally:
        server.shutdown()
        server.server_close()


def test_chat_completions_selects_by_capability_class() -> None:
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-v",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "seen"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {
                "model": "auto",
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "what is this"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,abc"},
                            },
                        ],
                    }
                ],
            },
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "seen"
        assert transport.calls[0].body["model"] == "pricey-model"
        assert transport.calls[0].url == "https://alpha.example/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()


def test_unroutable_request_fails_closed() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "x_switchboard_class": "audio",
            },
        )
        assert status == 400
        assert payload["error"]["type"] == "routing_error"
        assert "audio" in payload["error"]["message"]
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_no_capable_model_fails_closed() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {
                "model": "auto",
                "messages": [{"role": "user", "content": "hi"}],
                "x_switchboard_class": "default",
            },
        )
        assert status == 503
        assert payload["error"]["type"] == "routing_error"
        assert transport.calls == []
    finally:
        server.shutdown()


def test_explicit_model_name_ignored_auto_routes_by_class() -> None:
    # With auto-only routing, any explicit model name is ignored.
    # Sending model="cheap-model" (text+fast) with vision class must still
    # route to the vision-capable model (pricey-model).
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-v",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "seen"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {
                "model": "cheap-model",  # ignored
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": "what is this"},
                            {
                                "type": "image_url",
                                "image_url": {"url": "data:image/png;base64,abc"},
                            },
                        ],
                    }
                ],
            },
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "seen"
        # Auto-routing picked pricey-model (only vision-capable), not cheap-model
        assert transport.calls[0].body["model"] == "pricey-model"
        assert transport.calls[0].url == "https://alpha.example/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()


def test_auto_failover_when_top_ranked_provider_trips_breaker() -> None:
    # Auto-only routing: the top-ranked model (pricey-model/alpha) is tried
    # first on every request. After its breaker trips, later requests must
    # fail over to the next candidate (cheap-model/bravo) instead of 503ing
    # on a model name the client never pinned — any name routes to auto.
    pool = [
        Provider(
            name="alpha",
            kind="remote",
            base_url="https://alpha.example/v1",
            models=(Model("pricey-model", frozenset({"text", "vision", "long"}), rank=50),),
            cost_tier="premium",
            key_env="ALPHA_KEY",
        ),
        Provider(
            name="bravo",
            kind="remote",
            base_url="https://bravo.example/v1",
            models=(Model("cheap-model", frozenset({"text", "fast"}), rank=10),),
            cost_tier="premium",
            key_env="BRAVO_KEY",
        ),
    ]
    bad = (502, {"error": {"message": "bad gateway", "type": "upstream_error"}})
    ok = (200, {"id": "x", "object": "chat.completion", "choices": [], "usage": {}})
    transport = FakeTransport([bad, ok, bad, ok, bad, ok, ok, ok])
    server, base = _start_server(providers=pool, transport=transport, breaker_failure_threshold=3)
    try:
        statuses = []
        for _ in range(4):
            status, _payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            statuses.append(status)
        assert statuses == [200, 200, 200, 200]
        # Alpha served the first 3 requests, then its breaker opened and it
        # was dropped from the ranking; bravo served every request and the
        # last one alone.
        alpha_url = "https://alpha.example/v1/chat/completions"
        bravo_url = "https://bravo.example/v1/chat/completions"
        assert sum(1 for c in transport.calls if c.url == alpha_url) == 3
        assert sum(1 for c in transport.calls if c.url == bravo_url) == 4
        assert transport.calls[-1].url == bravo_url
        assert transport.calls[-1].body["model"] == "cheap-model"
        assert server.proxy_config.breaker_states["alpha"].mode == "open"
    finally:
        server.shutdown()
        server.server_close()


def test_auto_breaker_recovers_after_cooldown() -> None:
    # An open breaker is not a death sentence: once cooldown elapses the
    # top-ranked auto candidate is probed again, a success closes the
    # breaker, and the model is routable under auto routing.
    pool = [
        Provider(
            name="alpha",
            kind="remote",
            base_url="https://alpha.example/v1",
            models=(Model("pricey-model", frozenset({"text", "vision", "long"}), rank=50),),
            cost_tier="premium",
            key_env="ALPHA_KEY",
        ),
        Provider(
            name="bravo",
            kind="remote",
            base_url="https://bravo.example/v1",
            models=(Model("cheap-model", frozenset({"text", "fast"}), rank=10),),
            cost_tier="premium",
            key_env="BRAVO_KEY",
        ),
    ]
    bad = (502, {"error": {"message": "bad gateway", "type": "upstream_error"}})
    ok = (200, {"id": "x", "object": "chat.completion", "choices": [], "usage": {}})
    transport = FakeTransport([bad, ok, bad, ok, bad, ok, ok])
    clock = [1000.0]
    server, base = _start_server(
        providers=pool,
        transport=transport,
        now=lambda: clock[0],
        breaker_failure_threshold=3,
    )
    try:
        for _ in range(3):
            status, _payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 200
        assert server.proxy_config.breaker_states["alpha"].mode == "open"

        # Cooldown (30s default) elapses; the next request probes alpha
        # again and a success closes the breaker.
        clock[0] += 100.0
        status, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        assert transport.calls[-1].url == "https://alpha.example/v1/chat/completions"
        status, payload = _request("GET", f"{base}/health")
        assert payload["breakers"]["alpha"] == "closed"
    finally:
        server.shutdown()
        server.server_close()


def test_exec_queue_saturation_does_not_trip_breakers(monkeypatch: pytest.MonkeyPatch) -> None:
    import switchboard.server as server_module

    providers = [_provider("alpha", "premium", [("pricey-model", frozenset({"text"}))])]
    monkeypatch.setattr(
        server_module,
        "call_upstream",
        lambda *_args, **_kwargs: (
            503,
            {"error": {"message": "exec queue saturated", "type": "upstream_error"}},
        ),
    )
    server, base = _start_server(
        providers=providers,
        transport=FakeTransport(),
        breaker_failure_threshold=2,
    )
    try:
        for _ in range(3):
            status, payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 503
            assert payload["error"]["type"] == "routing_error"
        assert server.proxy_config.breaker_states == {}
    finally:
        server.shutdown()
        server.server_close()


def test_upstream_503_still_trips_breaker() -> None:
    providers = [_provider("alpha", "premium", [("pricey-model", frozenset({"text"}))])]
    transport = FakeTransport(
        [(503, {"error": {"message": "upstream unavailable", "type": "upstream_error"}})] * 2
    )
    server, base = _start_server(
        providers=providers,
        transport=transport,
        breaker_failure_threshold=2,
    )
    try:
        for _ in range(2):
            status, _payload = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
            )
            assert status == 503
        assert server.proxy_config.breaker_states["alpha"].mode == "open"
        assert server.proxy_config.breaker_states["alpha/pricey-model"].mode == "open"
    finally:
        server.shutdown()
        server.server_close()


def test_cost_gate_rejects_before_upstream() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport, ceiling_usd=0.0)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "cheap-model", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 429
        assert payload["error"]["type"] == "cost_limit"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_upstream_error_passed_through() -> None:
    # Failover retries candidates, but every candidate failing surfaces a
    # wrapped error to the client (OpenRouter-compatible metadata so the
    # client classifier can tell upstream failure from switchboard throttle).
    transport = FakeTransport(
        [(502, {"error": {"message": "bad gateway", "type": "upstream_error"}})] * 3
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "cheap-model", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 502
        assert payload["error"]["message"] == "Provider returned error"
        assert "bad gateway" in payload["error"]["metadata"]["raw"]
        assert len(transport.calls) >= 1
    finally:
        server.shutdown()
        server.server_close()


def test_failover_on_429_then_success() -> None:
    # First candidate rate-limits (429); hub retries the next candidate and
    # the client sees a successful response from the second upstream.
    transport = FakeTransport(
        [
            (
                429,
                {"error": {"message": "rate limited", "type": "rate_limit_error"}},
            ),
            (
                200,
                {
                    "id": "chatcmpl-2",
                    "object": "chat.completion",
                    "model": "pricey-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                },
            ),
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["model"] in {"cheap-model", "pricey-model"}
        assert len(transport.calls) >= 2
    finally:
        server.shutdown()
        server.server_close()


def test_failover_on_402_billing_exhausted() -> None:
    # An upstream billing failure (402, e.g. prepaid balance exhausted) is
    # chronic upstream-side breakage: the hub retries the next candidate
    # and opens the breaker instead of bouncing every request.
    transport = FakeTransport(
        [
            (
                402,
                {
                    "error": {
                        "code": "prepaid_balance_exhausted",
                        "message": "This organization has no prepaid balance.",
                    }
                },
            ),
            (
                200,
                {
                    "id": "chatcmpl-3",
                    "object": "chat.completion",
                    "model": "pricey-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                },
            ),
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["model"] in {"cheap-model", "pricey-model"}
        assert len(transport.calls) >= 2
    finally:
        server.shutdown()
        server.server_close()


def test_account_quota_skips_provider_models_and_reaches_other_provider() -> None:
    openrouter = Provider(
        name="openrouter",
        kind="remote",
        base_url="https://openrouter.example/v1",
        models=tuple(Model(f"or-{i}", frozenset({"text"}), rank=50 - i) for i in range(8)),
        cost_tier="free",
        key_env="OPENROUTER_KEY",
    )
    kilo = Provider(
        name="kilo",
        kind="remote",
        base_url="https://kilo.example/v1",
        models=(Model("kilo-model", frozenset({"text"}), rank=1),),
        cost_tier="free",
        key_env="KILO_KEY",
    )
    transport = FakeTransport(
        [
            (429, {"error": {"message": "free-models-per-day quota exceeded"}}),
            (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}),
        ]
    )
    server, base = _start_server(providers=[openrouter, kilo], transport=transport)
    try:
        status, _payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        assert len(transport.calls) == 2
        assert "openrouter.example" in transport.calls[0].url
        assert "kilo.example" in transport.calls[1].url
    finally:
        server.shutdown()
        server.server_close()


def test_failover_order_tries_distinct_providers_first() -> None:
    providers = [
        _provider(name, "free", [(f"{name}-{i}", frozenset({"text"})) for i in range(2)])
        for name in ("alpha", "bravo", "charlie")
    ]
    bad = (502, {"error": {"message": "bad gateway"}})
    transport = FakeTransport([bad] * 5)
    server, base = _start_server(providers=providers, transport=transport)
    try:
        _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        first_three = [call.url.split("/")[2] for call in transport.calls[:3]]
        assert len(set(first_three)) == 3
    finally:
        server.shutdown()
        server.server_close()


def test_model_not_found_breaker_keeps_healthy_sibling_available() -> None:
    provider = _provider(
        "nim",
        "free",
        [("dead-model", frozenset({"text"})), ("healthy-model", frozenset({"text"}))],
    )
    sheet = {
        "dead-model": Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04"),
        "healthy-model": Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04"),
    }
    transport = FakeTransport(
        [
            (404, {"error": {"message": "model-not-found: dead-model"}}),
            (200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]}),
        ]
    )
    server, base = _start_server(providers=[provider], sheet=sheet, transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["model"] == "healthy-model"
        assert [call.body["model"] for call in transport.calls] == ["dead-model", "healthy-model"]
        states = server.proxy_config.breaker_states
        assert states["nim/dead-model"].consecutive_failures == 1
        assert states["nim"].consecutive_failures == 0
    finally:
        server.shutdown()
        server.server_close()


def test_401_does_not_fail_over() -> None:
    transport = FakeTransport(
        [
            (401, {"error": {"message": "Invalid API key", "type": "authentication_error"}}),
            (200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]}),
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 401
        assert payload["error"]["message"] == "Invalid API key"
        assert len(transport.calls) == 1
        assert server.proxy_config.provider_failures["bravo"]["classification"] == "needs_auth"
        assert "bravo/cheap-model" not in server.proxy_config.provider_failures
    finally:
        server.shutdown()
        server.server_close()


def test_open_model_breaker_is_skipped_while_sibling_routes() -> None:
    provider = _provider(
        "nim",
        "free",
        [("flaky-model", frozenset({"text"})), ("healthy-model", frozenset({"text"}))],
    )
    sheet = {
        name: Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04")
        for name in ("flaky-model", "healthy-model")
    }
    transport = FakeTransport(
        [
            (200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]}),
            (200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]}),
        ]
    )
    server, base = _start_server(
        providers=[provider],
        sheet=sheet,
        transport=transport,
        breaker_failure_threshold=1,
        breaker_cooldown_s=60,
    )
    server.proxy_config.breaker_states["nim/flaky-model"] = BreakerState(
        "open", consecutive_failures=1, opened_at=server.proxy_config.now()
    )
    try:
        request = {"model": "auto", "messages": [{"role": "user", "content": "hello"}]}
        status, payload = _request("POST", f"{base}/v1/chat/completions", request)
        assert status == 200
        assert payload["model"] == "healthy-model"
        status, payload = _request("POST", f"{base}/v1/chat/completions", request)
        assert status == 200
        assert payload["model"] == "healthy-model"
        assert [call.body["model"] for call in transport.calls] == [
            "healthy-model",
            "healthy-model",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_empty_availability_decision_falls_back_to_closed_ranked_candidate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider = _provider(
        "nim", "premium", [("decision-model", frozenset({"text"})), ("backup", frozenset({"text"}))]
    )
    server, base = _start_server(
        providers=[provider],
        sheet={},
        transport=FakeTransport(
            [(200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]})]
        ),
    )
    server.proxy_config.breaker_states["nim/decision-model"] = BreakerState(
        "open", consecutive_failures=2, opened_at=server.proxy_config.now()
    )
    # The paid-lane availability decision has no selection; static ranking
    # among the breaker-closed candidates must still produce a route.
    monkeypatch.setattr(
        "switchboard.server.choose", lambda *args, **kwargs: SimpleNamespace(chosen=None)
    )
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        assert payload["model"] == "backup"
    finally:
        server.shutdown()
        server.server_close()


def test_all_candidates_open_still_fails_closed() -> None:
    provider = _provider("nim", "premium", [("one", frozenset({"text"}))])
    server, base = _start_server(providers=[provider], sheet={}, transport=FakeTransport([]))
    server.proxy_config.breaker_states["nim"] = BreakerState(
        "open", consecutive_failures=2, opened_at=server.proxy_config.now()
    )
    server.proxy_config.breaker_states["nim/one"] = BreakerState(
        "open", consecutive_failures=2, opened_at=server.proxy_config.now()
    )
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 503
        assert payload["error"]["type"] == "routing_error"
    finally:
        server.shutdown()
        server.server_close()


def test_auto_prefers_most_capable_free_model() -> None:
    # The free tier has two healthy candidates: Bolt (rank 10) and Lightning
    # (rank 50). The auto request must deterministically pick Lightning, not
    # consult the decider and not default to Bolt.
    free_models = (
        Model("nvidia/nemotron-3.5-bolt-e4b", frozenset({"text"}), rank=10),
        Model("nvidia/nemotron-3.5-lightning-30b-a3b", frozenset({"text"}), rank=50),
    )
    pool = [
        Provider(
            name="nvid",
            kind="remote",
            base_url="https://nvid.example/v1",
            models=free_models,
            cost_tier="free",
            key_env="BRAVO_KEY",
        ),
    ]
    transport = FakeTransport(
        [
            (
                200,
                {
                    "id": "chatcmpl-f",
                    "object": "chat.completion",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "ok"},
                            "finish_reason": "stop",
                        }
                    ],
                },
            )
        ]
    )
    server, base = _start_server(providers=pool, transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "ok"
        assert transport.calls[0].body["model"] == "nvidia/nemotron-3.5-lightning-30b-a3b"
        assert transport.calls[0].url == "https://nvid.example/v1/chat/completions"
    finally:
        server.shutdown()
        server.server_close()


def test_provider_breaker_opens_after_all_models_fail() -> None:
    provider = _provider(
        "nim",
        "free",
        [("model-a", frozenset({"text"})), ("model-b", frozenset({"text"}))],
    )
    sheet = {
        name: Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04")
        for name in ("model-a", "model-b")
    }
    transport = FakeTransport([(400, {"error": {"message": "model-not-found"}}) for _ in range(6)])
    server, base = _start_server(
        providers=[provider], sheet=sheet, transport=transport, breaker_failure_threshold=2
    )
    try:
        statuses = []
        for _ in range(3):
            status, _ = _request(
                "POST",
                f"{base}/v1/chat/completions",
                {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
            )
            statuses.append(status)
        # Each request fails over across both models inside the same request, so
        # two requests open both model breakers and the third fails closed.
        assert statuses == [400, 400, 503]
        assert server.proxy_config.breaker_states["nim"].mode == "open"
        assert server.proxy_config.breaker_states["nim/model-a"].mode == "open"
        assert server.proxy_config.breaker_states["nim/model-b"].mode == "open"
        assert len(transport.calls) == 4
    finally:
        server.shutdown()
        server.server_close()


def test_explicit_select_candidate_respects_model_breaker_but_not_provider_aggregate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The explicit-model path of _select_candidate must report WHY a named
    # model is unroutable: an open MODEL breaker says "model breaker open",
    # an open PROVIDER breaker says "provider ... breaker open" — never the
    # generic "no model available" (which reads like a capability lie).
    # Production routes auto-only, so the explicit name is monkeypatched in.
    provider = _provider("nim", "free", [("model-a", frozenset({"text"}))])
    sheet = {"model-a": Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04")}
    now = 1000.0
    monkeypatch.setattr("switchboard.server._resolve_model_name", lambda _payload: "model-a")

    def make_config() -> ProxyConfig:
        return ProxyConfig(
            providers=[provider],
            sheet=sheet,
            now=lambda: now,
            breaker_failure_threshold=3,
            breaker_cooldown_s=60,
        )

    payload = {"messages": [{"role": "user", "content": "hello"}]}

    # 1) healthy -> selects model-a
    cfg = make_config()
    cand = _select_candidate(cfg, payload)
    assert cand.model.name == "model-a"

    # 2) model breaker open -> "model breaker open"
    cfg = make_config()
    cfg.breaker_states["nim/model-a"] = BreakerState("open", consecutive_failures=1, opened_at=now)
    with pytest.raises(LookupError) as excinfo:
        _select_candidate(cfg, payload)
    assert "model breaker open" in str(excinfo.value)

    # Provider state aggregates health and cannot exclude a healthy model.
    cfg = make_config()
    cfg.breaker_states["nim"] = BreakerState("open", consecutive_failures=1, opened_at=now)
    assert _select_candidate(cfg, payload).model.name == "model-a"


def test_open_provider_breaker_does_not_exclude_healthy_sibling_and_recovers() -> None:
    provider = _provider(
        "nim", "free", [("model-a", frozenset({"text"})), ("model-b", frozenset({"text"}))]
    )
    server, base = _start_server(
        providers=[provider],
        sheet={},
        transport=FakeTransport(
            [(200, {"id": "ok", "choices": [{"index": 0, "message": {"content": "alive"}}]})]
        ),
    )
    server.proxy_config.breaker_states["nim"] = BreakerState(
        "open",
        consecutive_failures=3,
        opened_at=server.proxy_config.now() - server.proxy_config.breaker_cooldown_s - 1.0,
    )
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["model"] == "model-a"
        # After cooldown the healthy success closes the provider aggregate.
        assert server.proxy_config.breaker_states["nim"].mode == "closed"
    finally:
        server.shutdown()
        server.server_close()


def test_failover_forwards_chosen_model_name() -> None:
    # When failover moves to another candidate, the forward body must carry
    # the CHOSEN model — a stale pre-loop model name makes strict upstreams
    # (meridian/azure) reject the request (400 Model must be one of...).
    transport = FakeTransport(
        [
            (
                429,
                {"error": {"message": "rate limited", "type": "rate_limit_error"}},
            ),
            (
                200,
                {
                    "id": "chatcmpl-4",
                    "object": "chat.completion",
                    "model": "pricey-model",
                    "choices": [{"index": 0, "message": {"role": "assistant", "content": "ok"}}],
                },
            ),
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request(
            "POST",
            f"{base}/v1/chat/completions",
            {"model": "auto", "messages": [{"role": "user", "content": "hello"}]},
        )
        assert status == 200
        assert payload["model"] == "pricey-model"
        # The second upstream must receive ITS model name, not the first's.
        assert len(transport.calls) >= 2
        assert transport.calls[1].body["model"] == "pricey-model"
    finally:
        server.shutdown()
        server.server_close()


def test_malformed_json_fails_closed() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=b"{not json",
            headers={
                "Content-Type": "application/json",
                "Authorization": f"Bearer {AUTH_TOKEN}",
            },
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=5)  # noqa: S310
            raise AssertionError("expected HTTPError")
        except urllib.error.HTTPError as e:
            status = e.code
            payload = json.loads(e.read().decode())
        assert status == 400
        assert payload["error"]["type"] == "invalid_request_error"
        assert transport.calls == []
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_path_404() -> None:
    transport = FakeTransport()
    server, base = _start_server(transport=transport)
    try:
        status, payload = _request("GET", f"{base}/nope")
        assert status == 404
        assert payload["error"]["type"] == "not_found"
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# SLICE: streaming SSE relay + capacity-aware 4xx failover (2026-12-05)
# ---------------------------------------------------------------------------


def _sse_body() -> bytes:
    return (
        b'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
        b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
        b"data: [DONE]\n\n"
    )


def test_stream_true_relays_sse_bytes() -> None:
    transport = FakeTransport([(200, _sse_body())])  # type: ignore[arg-type]
    server, base = _start_server(transport=transport)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}], "stream": True}
            ).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert resp.headers["Content-Type"] == "text/event-stream"
            assert "no-cache" in resp.headers.get("Cache-Control", "")
            raw = resp.read()
        assert b"data: {" in raw and b"[DONE]" in raw
        assert transport.calls[0].body["stream"] is True
    finally:
        server.shutdown()
        server.server_close()


def test_stream_true_fails_over_before_first_byte() -> None:
    # Alpha 413s (payload too big for it) -> switchboard must NOT relay
    # the error; it retries beta and relays beta's SSE stream.
    transport = FakeTransport(
        [(413, {"error": {"message": "max tokens exceeded"}}), (200, _sse_body())]
    )  # type: ignore[arg-type]
    server, base = _start_server(transport=transport)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}], "stream": True}
            ).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert resp.headers["Content-Type"] == "text/event-stream"
            assert b"[DONE]" in resp.read()
        assert len(transport.calls) == 2
        assert transport.calls[0].body["model"] != transport.calls[1].body["model"]
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("read_fails", [True, False])
def test_sse_body_result_updates_provider_and_model_breakers(read_fails: bool) -> None:
    provider = _provider(
        "nim",
        "free",
        [
            ("flaky-model", frozenset({"text"})),
            ("healthy-model", frozenset({"text"})),
        ],
    )
    sheet = {
        name: Price(0.1, 0.4, "published", "https://example/pricing", "2026-12-04")
        for name in ("flaky-model", "healthy-model")
    }

    class Response:
        def __init__(self) -> None:
            self.reads = 0

        def read1(self, _size: int) -> bytes:
            self.reads += 1
            if self.reads == 1:
                return b'data: {"choices": []}\n\n'
            if read_fails:
                raise TimeoutError("read operation timed out")
            return b""

        def close(self) -> None:
            pass

    class StreamTransport:
        def __init__(self) -> None:
            self.calls: list[Call] = []

        def __call__(self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float):
            self.calls.append(Call(url, dict(headers), dict(body)))
            if len(self.calls) == 1:
                return 200, _SSEStream(Response())
            return 200, _sse_body()

    transport = StreamTransport()
    server, base = _start_server(
        providers=[provider], sheet=sheet, transport=transport, breaker_failure_threshold=2
    )
    server.proxy_config.breaker_states["nim/flaky-model"] = BreakerState(
        "closed", consecutive_failures=1
    )
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                }
            ).encode(),
            headers={
                "Authorization": f"Bearer {AUTH_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            resp.read()
        states = server.proxy_config.breaker_states
        if read_fails:
            assert states["nim"].consecutive_failures == 1
            assert states["nim/flaky-model"].mode == "open"
            assert states["nim/flaky-model"].consecutive_failures == 2
            # The next auto request must skip the failed model and use its sibling.
            req2 = urllib.request.Request(  # noqa: S310
                f"{base}/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "auto",
                        "messages": [{"role": "user", "content": "hi"}],
                        "stream": True,
                    }
                ).encode(),
                headers={
                    "Authorization": f"Bearer {AUTH_TOKEN}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            with urllib.request.urlopen(req2, timeout=10) as resp:  # noqa: S310
                resp.read()
            assert transport.calls[-1].body["model"] == "healthy-model"
        else:
            assert states["nim"].consecutive_failures == 0
            assert states["nim/flaky-model"].consecutive_failures == 0
            assert states["nim/flaky-model"].mode == "closed"
    finally:
        server.shutdown()
        server.server_close()


def test_empty_sse_probe_502_fails_over_and_counts_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class EmptyResponse:
        def __init__(self) -> None:
            self.status = 200
            self.headers = {"Content-Type": "text/event-stream"}

        def read1(self, _size: int) -> bytes:
            return b""

        def close(self) -> None:
            pass

    class NonEmptyResponse:
        def __init__(self) -> None:
            self.status = 200
            self.headers = {"Content-Type": "text/event-stream"}
            self.reads = 0

        def read1(self, _size: int) -> bytes:
            self.reads += 1
            return _sse_body() if self.reads == 1 else b""

        def close(self) -> None:
            pass

    responses = [EmptyResponse(), NonEmptyResponse()]
    monkeypatch.setattr(
        "switchboard.server.urlrequest",
        SimpleNamespace(urlopen=lambda *_a, **_k: responses.pop(0), Request=urllib.request.Request),
    )

    def transport(url: str, headers: dict[str, str], body: dict[str, Any], timeout: float):
        return _http_transport(url, headers, body, timeout)

    server, base = _start_server(transport=transport, breaker_failure_threshold=3)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {
                    "model": "auto",
                    "messages": [{"role": "user", "content": "hi"}],
                    "stream": True,
                }
            ).encode(),
            headers={
                "Authorization": f"Bearer {AUTH_TOKEN}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert b"[DONE]" in resp.read()
        states = server.proxy_config.breaker_states
        failed_model = next(
            key for key, state in states.items() if "/" in key and state.consecutive_failures
        )
        assert states[failed_model].consecutive_failures == 1
        assert states[failed_model.split("/", 1)[0]].consecutive_failures == 1
        assert len(responses) == 0
    finally:
        server.shutdown()
        server.server_close()


def test_capacity_4xx_fails_over_non_stream() -> None:
    # 413 from alpha (capacity) fails over to beta and succeeds; a
    # genuine 400 client error still passes through untouched.
    transport = FakeTransport(
        [
            (413, {"error": {"message": "request entity too large"}}),
            (200, {"choices": [{"message": {"content": "ok"}}], "usage": {}}),
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
            ).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
            assert json.load(resp)["choices"][0]["message"]["content"] == "ok"
        assert len(transport.calls) == 2
    finally:
        server.shutdown()
        server.server_close()


def test_genuine_client_error_passes_through() -> None:
    # 400 with non-capacity wording must NOT fail over — retrying a bad
    # request elsewhere is futile and burns quota.
    transport = FakeTransport(
        [
            (
                400,
                {
                    "error": {
                        "message": "messages: cannot be empty",
                        "type": "invalid_request_error",
                    }
                },
            )
        ]
    )
    server, base = _start_server(transport=transport)
    try:
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(
                {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
            ).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        try:
            urllib.request.urlopen(req, timeout=10)  # noqa: S310
            raise AssertionError("expected 400 pass-through")
        except urllib.error.HTTPError as exc:
            assert exc.code == 400
            assert "cannot be empty" in exc.read().decode()
        assert len(transport.calls) == 1
    finally:
        server.shutdown()
        server.server_close()


# ---------------------------------------------------------------------------
# SLICE: context-window-aware routing (2026-12-05)
# ---------------------------------------------------------------------------


def _model(name: str, caps: frozenset[str], ctx: int | None):
    return Model(name=name, capabilities=caps, context_window=ctx)


def test_large_payload_skips_small_context_model() -> None:
    # alpha: 8k window; beta: 128k window. 60k-token payload must land on beta.
    providers = [
        Provider(
            name="alpha",
            kind="remote",
            base_url="https://alpha.example",
            models=(_model("small-model", frozenset({"text"}), 8_000),),
            cost_tier="cheap",
        ),
        Provider(
            name="beta",
            kind="remote",
            base_url="https://beta.example",
            models=(_model("big-model", frozenset({"text"}), 128_000),),
            cost_tier="mid",
        ),
    ]
    transport = FakeTransport([(200, {"choices": [{"message": {"content": "ok"}}], "usage": {}})])
    server, base = _start_server(providers=providers, transport=transport)
    try:
        payload = {
            "model": "auto",
            "messages": [{"role": "user", "content": "x" * 240_000}],  # ~60k tokens
        }
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
        assert transport.calls[0].body["model"] == "big-model"
    finally:
        server.shutdown()
        server.server_close()


def test_all_models_too_small_still_attempted() -> None:
    # Every model fits worse than the payload -> routing must NOT dead-end;
    # keep all candidates and let the upstream answer honestly.
    providers = [
        Provider(
            name="alpha",
            kind="remote",
            base_url="https://alpha.example",
            models=(_model("small-model", frozenset({"text"}), 8_000),),
            cost_tier="cheap",
        ),
    ]
    transport = FakeTransport([(200, {"choices": [{"message": {"content": "ok"}}], "usage": {}})])
    server, base = _start_server(providers=providers, transport=transport)
    try:
        payload = {
            "model": "auto",
            "messages": [{"role": "user", "content": "x" * 240_000}],
        }
        req = urllib.request.Request(  # noqa: S310
            f"{base}/v1/chat/completions",
            data=json.dumps(payload).encode(),
            headers={"Authorization": f"Bearer {AUTH_TOKEN}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:  # noqa: S310
            assert resp.status == 200
        assert transport.calls[0].body["model"] == "small-model"
    finally:
        server.shutdown()
        server.server_close()


def test_unknown_context_window_always_fits() -> None:
    candidates = [
        Candidate(provider="p", cost_tier="cheap", model=_model("m", frozenset({"text"}), None))
    ]
    assert _filter_by_context(candidates, 999_999_999) == candidates


def test_model_pinning_is_opt_in() -> None:
    fake = FakeTransport(
        [
            (200, {"choices": [{"message": {"content": "ok"}}]}),
            (200, {"choices": [{"message": {"content": "ok"}}]}),
        ]
    )
    server, base = _start_server(transport=fake)
    try:
        payload = {"model": "pricey-model", "messages": [{"role": "user", "content": "hi"}]}
        _request("POST", f"{base}/v1/chat/completions", payload)
        assert fake.calls[0].body["model"] == "cheap-model"
        server.proxy_config.allow_model_pinning = True
        _request("POST", f"{base}/v1/chat/completions", payload)
        assert fake.calls[1].body["model"] == "pricey-model"
    finally:
        server.shutdown()
        server.server_close()
