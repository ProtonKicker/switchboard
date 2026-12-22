"""PLAN 11 — multi-key rotation.

A provider may declare ``key_env`` (primary) plus ``key_envs`` (fallback
rotation pool). On a key-shaped upstream failure (401 auth, 402 credits,
429 rate limit) the router parks the failed key, advances the per-provider
cursor, and retries the SAME provider with the next key before it fails over
to another provider. Single-key providers take the historical path untouched.

Deterministic, no live network: the upstream HTTP call is injected as a
transport callable (same pattern as test_server_proxy).
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

import pytest

from switchboard.prices import Price
from switchboard.providers import Model, Provider, ValidationError, parse_providers
from switchboard.server import ProxyConfig, make_server

AUTH_TOKEN = "sk-secret-token-123"

SHEET = {
    "cheap-model": Price(0.10, 0.40, "published", "https://example/pricing", "2026-12-04"),
}

_OK_COMPLETION = {
    "id": "chatcmpl-ok",
    "object": "chat.completion",
    "choices": [
        {
            "index": 0,
            "message": {"role": "assistant", "content": "hi"},
            "finish_reason": "stop",
        }
    ],
    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
}


def _provider(*, key_envs: tuple[str, ...] = ()) -> Provider:
    return Provider(
        name="bravo",
        kind="remote",
        base_url="https://bravo.example/v1",
        models=(Model("cheap-model", frozenset({"text"})),),
        cost_tier="free",
        key_env="BRAVO_KEY",
        key_envs=key_envs,
    )


@dataclass
class Call:
    url: str
    headers: dict[str, str]
    body: dict[str, Any]


class FakeTransport:
    def __init__(self, responses: list[tuple[int, dict[str, Any]]]) -> None:
        self.responses = list(responses)
        self.calls: list[Call] = []

    def __call__(
        self, url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
    ) -> tuple[int, dict[str, Any]]:
        self.calls.append(Call(url=url, headers=dict(headers), body=dict(body)))
        if not self.responses:
            raise AssertionError("unexpected upstream call")
        return self.responses.pop(0)


def _start_server(transport: FakeTransport, *, providers: list[Provider], clock: dict[str, float]):
    config = ProxyConfig(
        providers=providers,
        sheet=SHEET,
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: clock["t"],
        rng=__import__("random").Random(0),
        env={
            "SWITCHBOARD_AUTH_TOKEN": AUTH_TOKEN,
            "BRAVO_KEY": "sk-bravo-1",
            "BRAVO_KEY_2": "sk-bravo-2",
        },
        timeout_s=10.0,
        breaker_failure_threshold=3,
    )
    server = make_server(("127.0.0.1", 0), config, transport=transport)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, f"http://{host}:{port}"


def _chat(base: str, *, model: str = "cheap-model") -> tuple[int, dict[str, Any]]:
    body = json.dumps({"model": model, "messages": [{"role": "user", "content": "hello"}]}).encode()
    req = urllib.request.Request(  # noqa: S310 - test-only local listener
        base + "/v1/chat/completions",
        data=body,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {AUTH_TOKEN}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def test_resolve_keys_prefers_api_key_and_skips_unset_vars() -> None:
    provider = Provider(
        name="p",
        kind="remote",
        base_url="https://p.example/v1",
        models=(Model("m", frozenset({"text"})),),
        cost_tier="free",
        key_env="PRIMARY",
        key_envs=("FALLBACK", "UNSET"),
    )
    env = {"PRIMARY": "key-0", "FALLBACK": "key-1", "UNSET": ""}
    assert provider.resolve_keys(env) == ["key-0", "key-1"]
    # api_key is an alternate to key_env/key_envs, not an addition.
    inline = Provider(
        name="p",
        kind="remote",
        base_url="https://p.example/v1",
        models=(Model("m", frozenset({"text"})),),
        cost_tier="free",
        api_key="sk-inline",
        key_env="PRIMARY",
        key_envs=("FALLBACK",),
    )
    assert inline.resolve_keys(env) == ["sk-inline"]
    assert inline.resolve_key(env) == "sk-inline"
    # resolve_key is resolve_keys[0]; single-key behaviour is unchanged.
    single = Provider(
        name="p",
        kind="remote",
        base_url="https://p.example/v1",
        models=(Model("m", frozenset({"text"})),),
        cost_tier="free",
        key_env="PRIMARY",
    )
    assert single.resolve_key({"PRIMARY": "key-0"}) == "key-0"
    assert single.resolve_keys({"PRIMARY": "key-0"}) == ["key-0"]


def test_parse_accepts_key_envs_and_rejects_bad_shapes() -> None:
    good = parse_providers(
        [
            {
                "name": "p",
                "kind": "remote",
                "base_url": "https://p.example/v1",
                "cost_tier": "free",
                "models": [{"name": "m", "capabilities": ["text"]}],
                "key_env": "PRIMARY",
                "key_envs": ["FALLBACK_1", "FALLBACK_2"],
            }
        ]
    )
    assert good[0].key_envs == ("FALLBACK_1", "FALLBACK_2")

    def _bad(key_envs: object) -> None:
        with pytest.raises(ValidationError):
            parse_providers(
                [
                    {
                        "name": "p",
                        "kind": "remote",
                        "base_url": "https://p.example/v1",
                        "cost_tier": "free",
                        "models": [{"name": "m", "capabilities": ["text"]}],
                        "key_envs": key_envs,
                    }
                ]
            )

    _bad("PRIMARY")  # not a list
    _bad(["contains space", "FALLBACK_1"])  # not an env var name
    _bad([""])
    _bad(["PRIMARY", "PRIMARY"])  # duplicate
    with pytest.raises(ValidationError):
        parse_providers(
            [
                {
                    "name": "cli",
                    "kind": "exec",
                    "command": ["/bin/echo", "{prompt}"],
                    "cost_tier": "free",
                    "models": [{"name": "m", "capabilities": ["text"]}],
                    "key_envs": ["CLI_KEY"],
                }
            ]
        )


def test_key_env_repeating_key_envs_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Provider(
            name="p",
            kind="remote",
            base_url="https://p.example/v1",
            models=(Model("m", frozenset({"text"})),),
            cost_tier="free",
            key_env="PRIMARY",
            key_envs=("PRIMARY",),
        )


def test_ratelimited_primary_fails_over_to_next_key_same_provider() -> None:
    transport = FakeTransport(
        [
            (429, {"error": {"message": "rate limit exceeded", "type": "rate_limit"}}),
            (200, _OK_COMPLETION),
        ]
    )
    clock = {"t": 1000.0}
    server, base = _start_server(
        transport, providers=[_provider(key_envs=("BRAVO_KEY_2",))], clock=clock
    )
    try:
        status, payload = _chat(base)
        assert status == 200
        assert payload["choices"][0]["message"]["content"] == "hi"
        assert [c.headers.get("Authorization") for c in transport.calls] == [
            "Bearer sk-bravo-1",
            "Bearer sk-bravo-2",
        ]
        config = server.proxy_config
        assert config.key_backoff[("bravo", "sk-bravo-1")] == 1030.0
        assert ("bravo", "sk-bravo-2") not in config.key_backoff
        assert config.key_cursors["bravo"] == 2
        # provider-level throttle from the LAST attempt is absent after a success
        assert config.throttled_until == {}
    finally:
        server.shutdown()
        server.server_close()


def test_unauthorized_primary_advances_to_second_key() -> None:
    transport = FakeTransport(
        [
            (401, {"error": {"message": "invalid api key"}}),
            (200, _OK_COMPLETION),
        ]
    )
    clock = {"t": 1000.0}
    server, base = _start_server(
        transport, providers=[_provider(key_envs=("BRAVO_KEY_2",))], clock=clock
    )
    try:
        status, _ = _chat(base)
        assert status == 200
        assert [c.headers.get("Authorization") for c in transport.calls] == [
            "Bearer sk-bravo-1",
            "Bearer sk-bravo-2",
        ]
        assert server.proxy_config.key_backoff[("bravo", "sk-bravo-1")] == 1030.0
    finally:
        server.shutdown()
        server.server_close()


def test_healthy_key_is_preferred_on_next_request_while_primary_parked() -> None:
    transport = FakeTransport([(200, _OK_COMPLETION)])
    clock = {"t": 1000.0}
    server, base = _start_server(
        transport, providers=[_provider(key_envs=("BRAVO_KEY_2",))], clock=clock
    )
    config = server.proxy_config
    config.key_cursors["bravo"] = 1
    config.key_backoff[("bravo", "sk-bravo-1")] = 1030.0  # primary parked until 1030
    try:
        status, _ = _chat(base)
        assert status == 200
        # Only the healthy second key is tried; the parked primary is skipped.
        assert [c.headers.get("Authorization") for c in transport.calls] == ["Bearer sk-bravo-2"]
    finally:
        server.shutdown()
        server.server_close()


def test_parked_key_returns_after_backoff_window() -> None:
    transport = FakeTransport([(200, _OK_COMPLETION), (200, _OK_COMPLETION)])
    clock = {"t": 1000.0}
    server, base = _start_server(
        transport, providers=[_provider(key_envs=("BRAVO_KEY_2",))], clock=clock
    )
    config = server.proxy_config
    config.key_cursors["bravo"] = 0
    config.key_backoff[("bravo", "sk-bravo-1")] = 1030.0  # primary parked until 1030
    try:
        # While parked: the rotation pool starts at the healthy key.
        status, _ = _chat(base)
        assert status == 200
        assert [c.headers.get("Authorization") for c in transport.calls] == ["Bearer sk-bravo-2"]
        # After the backoff window: the primary is eligible again.
        config.key_cursors["bravo"] = 0
        clock["t"] = 1030.1
        status, _ = _chat(base)
        assert status == 200
        assert [c.headers.get("Authorization") for c in transport.calls] == [
            "Bearer sk-bravo-2",
            "Bearer sk-bravo-1",
        ]
    finally:
        server.shutdown()
        server.server_close()


def test_whole_key_pool_exhausted_then_provider_parks() -> None:
    transport = FakeTransport(
        [
            (429, {"error": {"message": "rate limit exceeded", "type": "rate_limit"}}),
            (429, {"error": {"message": "rate limit exceeded", "type": "rate_limit"}}),
        ]
    )
    clock = {"t": 1000.0}
    server, base = _start_server(
        transport, providers=[_provider(key_envs=("BRAVO_KEY_2",))], clock=clock
    )
    try:
        status, _ = _chat(base)
        assert status == 429
        config = server.proxy_config
        assert config.key_backoff[("bravo", "sk-bravo-1")] == 1030.0
        assert config.key_backoff[("bravo", "sk-bravo-2")] == 1030.0
        assert config.throttled_until["bravo"] == 1030.0
    finally:
        server.shutdown()
        server.server_close()
