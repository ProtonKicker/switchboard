"""PLAN 9.1 — dashboard tests.

Table-free but deterministic: injected clock, tmp_path JSON-lines log,
no network. The cases assert behaviour: window counts, per-model/per-class
aggregates, breaker labels, missing-log zeros, malformed-line skipping,
the HTML contract (inline CSS/JS only, live 5s polling of /dashboard/stats),
auth on both routes, and no secret leakage.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from switchboard.availability import BreakerState
from switchboard.dashboard import (
    RequestRecord,
    breaker_state_label,
    build_dashboard_data,
    collect_dashboard_data,
    load_rows,
    render_dashboard_html,
)
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server

NOW = 1_700_000_000.0
TOKEN = "sk-dashboard-test-token-000"

PROVIDERS = [
    Provider(
        name="p1",
        kind="remote",
        base_url="https://p1.example/v1",
        models=(Model("m1", frozenset({"text"})),),
        cost_tier="free",
    )
]


def _rec(
    ts: float,
    klass: str,
    model: str,
    latency_ms: float,
    outcome: str,
    spend_usd: float = 0.0,
    tokens_in: int = 0,
    tokens_out: int = 0,
) -> RequestRecord:
    return RequestRecord(
        ts=ts,
        klass=klass,
        model=model,
        latency_ms=latency_ms,
        outcome=outcome,
        spend_usd=spend_usd,
        tokens_in=tokens_in,
        tokens_out=tokens_out,
    )


def _log_line(
    ts: float,
    klass: str,
    model: str | None,
    latency_ms: float,
    outcome: str,
    spend_usd: float = 0.0,
    request_id: str = "req-1",
    tokens_in: int = 0,
    tokens_out: int = 0,
) -> dict[str, object]:
    return {
        "request_id": request_id,
        "ts": ts,
        "klass": klass,
        "chosen_provider": "p1" if model is not None else None,
        "chosen_model": model,
        "latency_ms": latency_ms,
        "outcome": outcome,
        "spend_usd": spend_usd,
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
    }


def _sample_log_lines() -> list[object]:
    return [
        _log_line(NOW, "text", "m1", 10.0, "ok", 0.01, "req-1", tokens_in=60, tokens_out=40),
        _log_line(
            NOW - 10.0,
            "text",
            "m1",
            20.0,
            "error",
            0.02,
            "req-2",
            tokens_in=30,
            tokens_out=20,
        ),
        _log_line(NOW - 20.0, "text", None, 0.0, "denied", 0.0, "req-3"),
        "this line is not json",
        "{broken",
        json.dumps(["not", "an", "object"]),
        json.dumps({"request_id": "req-4"}),
    ]


def _sample_records() -> list[RequestRecord]:
    return [
        _rec(NOW, "text", "m1", 10.0, "ok", 0.01, tokens_in=60, tokens_out=40),
        _rec(NOW - 10.0, "text", "m1", 20.0, "error", 0.02, tokens_in=30, tokens_out=20),
        _rec(NOW - 100_000.0, "vision", "m2", 1.0, "ok", 0.03),
        _rec(NOW - 200_000.0, "text", "m2", 5.0, "ok", 0.04),
    ]


def _write_log(path: Path, lines: list[object]) -> None:
    with path.open("w", encoding="utf-8") as handle:
        for line in lines:
            if isinstance(line, str):
                handle.write(line + "\n")
            else:
                handle.write(json.dumps(line) + "\n")


def _snapshot(
    records: list[RequestRecord],
    *,
    providers=None,
    breaker_states=None,
    auth_mode: str = "bearer",
) -> dict:
    return build_dashboard_data(
        records,
        providers=providers if providers is not None else PROVIDERS,
        breaker_states=breaker_states if breaker_states is not None else {},
        auth_mode=auth_mode,
        now=NOW,
    )


def test_build_dashboard_data_windows_models_classes_breakers() -> None:
    data = _snapshot(_sample_records(), breaker_states={"p1": BreakerState("open", 3, NOW - 1.0)})
    assert data["requests_last_1h"] == 2
    assert data["requests_last_24h"] == 2
    assert data["auth_mode"] == "bearer"
    by_model = {entry["model"]: entry for entry in data["models"]}
    assert by_model["m1"] == {
        "model": "m1",
        "requests": 2,
        "avg_latency_ms": 15.0,
        "success_rate": 0.5,
        "tokens": 150,
    }
    # Log-only models (not in the configured pool) are hidden.
    assert "m2" not in by_model
    by_class = {entry["class"]: entry["requests"] for entry in data["classes"]}
    assert by_class == {"default": 0, "fast": 0, "long": 0, "text": 3, "vision": 1}
    # Every configured provider is listed with routable/total counts.
    assert data["breakers"] == [
        {
            "provider": "p1",
            "kind": "remote",
            "endpoint": "p1.example",
            "models_total": 1,
            "models_routable": 1,
            "all_quarantined": False,
            "state": "open",
        }
    ]
    assert data["spend_today"] == pytest.approx(0.03)


def test_breaker_rows_show_endpoint_and_kind() -> None:
    exec_provider = Provider(
        name="kilo",
        kind="exec",
        base_url=None,
        command=("/opt/homebrew/bin/kilo", "run", "-m", "kilo-auto/free", "{prompt}"),
        models=(Model("kilo-auto/free", frozenset({"text"})),),
        cost_tier="free",
    )
    data = _snapshot([], providers=[*PROVIDERS, exec_provider])
    rows = {row["provider"]: row for row in data["breakers"]}
    assert rows["p1"]["kind"] == "remote"
    assert rows["p1"]["endpoint"] == "p1.example"
    assert rows["kilo"]["kind"] == "exec"
    # CLI rows show the executable, never the argv (which can carry secrets).
    assert rows["kilo"]["endpoint"] == "kilo"
    assert "kilo-auto/free" not in json.dumps(rows["kilo"])


def test_every_configured_provider_appears_in_breakers() -> None:
    """Any future provider kind/state still gets a row: the grid is the pool."""
    local_provider = Provider(
        name="local-llm",
        kind="local",
        base_url="http://127.0.0.1:11434/v1",
        models=(Model("llama", frozenset({"text"})),),
        cost_tier="free",
    )
    parked = Provider(
        name="parked",
        kind="remote",
        base_url="https://parked.example/v1",
        models=(Model("gone", frozenset({"text"}), enabled=False),),
        cost_tier="free",
    )
    data = _snapshot([], providers=[*PROVIDERS, local_provider, parked])
    rows = {row["provider"]: row for row in data["breakers"]}
    assert set(rows) == {"p1", "local-llm", "parked"}
    assert rows["local-llm"]["kind"] == "local"
    assert rows["local-llm"]["endpoint"] == "127.0.0.1:11434"
    # A provider whose models are all parked is still listed, with 0 routable.
    assert rows["parked"]["models_total"] == 1
    assert rows["parked"]["models_routable"] == 0


def test_model_cost_tier_overrides_provider_tier() -> None:
    provider = Provider(
        name="mix",
        kind="remote",
        base_url="https://mix.example/v1",
        models=(
            Model("paid", frozenset({"text"}), cost_tier="premium"),
            Model("freebie", frozenset({"text"})),
        ),
        cost_tier="cheap",
    )
    data = _snapshot([], providers=[provider])
    tiers = {entry["model"]: entry["tier"] for entry in data["all_models"]}
    assert tiers == {"paid": "premium", "freebie": "cheap"}


def test_breaker_state_labels() -> None:
    assert breaker_state_label(BreakerState(), NOW) == "healthy"
    assert breaker_state_label(BreakerState("open", 3, NOW - 1.0), NOW) == "open"
    assert breaker_state_label(BreakerState("open", 3, NOW - 100.0), NOW) == "degraded"
    assert breaker_state_label(BreakerState("half-open", 3, NOW - 1.0), NOW) == "degraded"
    # A cooldown longer than the elapsed time keeps the breaker open.
    assert (
        breaker_state_label(BreakerState("open", 3, NOW - 100.0), NOW, cooldown_s=1000.0) == "open"
    )


def _collect(path: Path) -> dict:
    return collect_dashboard_data(
        path,
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="bearer",
        now=NOW,
    )


def test_missing_or_empty_log_renders_zeros(tmp_path: Path) -> None:
    missing = _collect(tmp_path / "missing.jsonl")
    assert missing["requests_last_1h"] == 0
    assert missing["requests_last_24h"] == 0
    assert missing["spend_today"] == 0.0
    assert missing["models"] == [
        {"model": "m1", "requests": 0, "avg_latency_ms": 0.0, "success_rate": 0.0, "tokens": 0}
    ]
    assert missing["breakers"] == [
        {
            "provider": "p1",
            "kind": "remote",
            "endpoint": "p1.example",
            "models_total": 1,
            "models_routable": 1,
            "all_quarantined": False,
            "state": "healthy",
        }
    ]
    assert all(entry["requests"] == 0 for entry in missing["classes"])
    model = missing["all_models"][0]
    assert model["health"] == "unknown"
    assert model["latency_ms"] == {"p50": 0.0, "p95": 0.0, "p99": 0.0, "n": 0}

    empty = tmp_path / "empty.jsonl"
    empty.write_text("", encoding="utf-8")
    data = _collect(empty)
    assert data["requests_last_1h"] == 0
    assert data["spend_today"] == 0.0
    assert data["models"] == [
        {"model": "m1", "requests": 0, "avg_latency_ms": 0.0, "success_rate": 0.0, "tokens": 0}
    ]


def test_load_rows_reads_jsonl_log(tmp_path: Path) -> None:
    path = tmp_path / "server.log"
    _write_log(path, _sample_log_lines())
    rows = load_rows(path)
    # The two routed records (one ok, one error) are kept; the denied
    # record has no chosen_model and every malformed line is skipped.
    assert len(rows) == 2
    assert rows[0].model == "m1"
    assert rows[0].klass == "text"
    assert rows[0].ts == NOW
    assert rows[0].outcome == "ok"
    assert rows[1].model == "m1"
    assert rows[1].outcome == "error"
    assert rows[1].latency_ms == 20.0
    assert rows[1].spend_usd == pytest.approx(0.02)
    assert all(row.model for row in rows)
    assert load_rows(tmp_path / "missing.jsonl") == []


def test_default_log_path_is_server_log_in_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SWITCHBOARD_LOG_FILE", raising=False)
    monkeypatch.chdir(tmp_path)
    _write_log(tmp_path / "server.log", _sample_log_lines())
    rows = load_rows(None)
    assert len(rows) == 2
    assert all(row.model for row in rows)


def test_malformed_lines_are_skipped(tmp_path: Path) -> None:
    bad_ts = {
        "ts": "nope",
        "klass": "text",
        "chosen_model": "m1",
        "latency_ms": 1.0,
        "outcome": "ok",
    }
    bad_klass = {
        "ts": NOW,
        "klass": "nope",
        "chosen_model": "m1",
        "latency_ms": 1.0,
        "outcome": "ok",
    }
    bad_outcome = {
        "ts": NOW,
        "klass": "text",
        "chosen_model": "m1",
        "latency_ms": 1.0,
        "outcome": "weird",
    }
    path = tmp_path / "server.log"
    _write_log(
        path,
        [
            "not json",
            "{broken",
            json.dumps(["a", "b"]),
            json.dumps({"request_id": "r"}),
            _log_line(NOW, "text", None, 0.0, "denied", 0.0, "r-denied"),
            bad_ts,
            bad_klass,
            bad_outcome,
            _log_line(NOW, "text", "m1", 5.0, "ok", 0.01, "r-ok"),
        ],
    )
    rows = load_rows(path)
    assert len(rows) == 1
    assert rows[0].model == "m1"
    assert rows[0].outcome == "ok"


def test_collect_dashboard_data_reads_jsonl_log(tmp_path: Path) -> None:
    path = tmp_path / "server.log"
    _write_log(path, _sample_log_lines())
    data = collect_dashboard_data(
        path,
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="keys",
        now=NOW,
    )
    assert data["requests_last_1h"] == 2
    assert data["requests_last_24h"] == 2
    assert data["auth_mode"] == "keys"
    assert data["models"] == [
        {"model": "m1", "requests": 2, "avg_latency_ms": 15.0, "success_rate": 0.5, "tokens": 150}
    ]
    assert data["spend_today"] == pytest.approx(0.03)
    assert data["tokens_in_24h"] == 90
    assert data["tokens_out_24h"] == 60
    assert data["tokens_total_24h"] == 150
    model = data["all_models"][0]
    assert model["health"] == "degraded"
    assert model["latency_ms"] == {"p50": 15.0, "p95": 19.5, "p99": 19.9, "n": 2}
    by_class = {entry["class"]: entry["requests"] for entry in data["classes"]}
    assert by_class == {"default": 0, "fast": 0, "long": 0, "text": 2, "vision": 0}


def test_render_dashboard_html_contract() -> None:
    data = _snapshot(_sample_records())
    html = render_dashboard_html(data)
    assert html.startswith("<!DOCTYPE html>")
    assert "<style>" in html and "</style>" in html
    assert "<script>" in html and "</script>" in html
    assert 'id="refresh-btn"' in html
    assert 'id="req-1h">2<' in html
    assert 'id="req-24h">2<' in html
    # Charts render client-side from the embedded data blob.
    assert 'id="tokens-chart"' in html
    assert 'id="runs-chart"' in html
    assert 'id="limit-spend-blocks"' in html
    assert 'id="breaker-grid"' in html
    assert '"m1"' in html
    assert 'id="breakdown-tbody"' in html
    assert '"all_models"' in html
    assert 'id="spend-today">0.0300<' in html
    assert 'id="auth-mode">bearer<' in html
    assert 'id="pool-ctx"' in html
    assert '"pool_context"' in html
    # Hourly time series drives the overview bar charts.
    assert '"series_24h"' in html
    assert 24 <= len(data["series_24h"]) <= 25
    # Token tally: 90 in / 60 out / 150 total over the 24h window.
    assert data["tokens_in_24h"] == 90
    assert data["tokens_out_24h"] == 60
    assert data["tokens_total_24h"] == 150
    assert 'id="tokens-24h"' in html
    assert '"tokens_total_24h"' in html
    # Tailwind + Google Fonts are the only external resources; no secrets, no local URLs.
    assert "https://cdn.tailwindcss.com" in html
    assert "fonts.googleapis.com" in html
    assert "http://127.0.0.1" not in html


def test_render_dashboard_html_shows_breaker_state() -> None:
    data = _snapshot(_sample_records(), breaker_states={"p1": BreakerState("open", 3, NOW - 1.0)})
    html = render_dashboard_html(data)
    # Breaker cards are client-side; the state rides the embedded JSON.
    assert '"provider": "p1"' in html
    assert '"state": "open"' in html


def test_dashboard_renders_health_lanes_and_retry() -> None:
    lanes = [
        {"name": "p1", "state": "ok", "retry_in_s": 0, "healthy_models": 2, "total_models": 2},
        {
            "name": "p2",
            "state": "rate_limited",
            "retry_in_s": 17,
            "healthy_models": 1,
            "total_models": 3,
        },
    ]
    data = build_dashboard_data(
        [],
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="bearer",
        now=NOW,
        health_payload={"lanes": lanes},
    )
    assert data["lanes"] == lanes
    html = render_dashboard_html(data)
    assert 'id="lanes-tbody"' in html
    assert '"healthy_models": 1' in html
    assert '"retry_in_s": 17' in html


def test_dashboard_missing_health_lanes_is_empty() -> None:
    data = build_dashboard_data(
        [],
        providers=PROVIDERS,
        breaker_states={},
        auth_mode="bearer",
        now=NOW,
    )
    assert data["lanes"] == []
    assert 'id="lanes-tbody"' in render_dashboard_html(data)


def test_dashboard_data_has_no_secrets(tmp_path: Path) -> None:
    path = tmp_path / "server.log"
    _write_log(path, _sample_log_lines())
    data = _collect(path)
    blob = json.dumps(data)
    for forbidden in (TOKEN, "req-1", "req-2", "req-3", "Bearer "):
        assert forbidden not in blob


def _get(url: str, auth: str | None = None) -> tuple[int, dict[str, str], str]:
    req = urllib.request.Request(url)  # noqa: S310
    if auth is not None:
        req.add_header("Authorization", f"Bearer {auth}")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            body = resp.read().decode()
            headers = {k.lower(): v for k, v in resp.headers.items()}
            return resp.status, headers, body
    except urllib.error.HTTPError as exc:
        body = exc.read().decode()
        headers = {k.lower(): v for k, v in exc.headers.items()}
        exc.close()
        return exc.code, headers, body


def _make_config() -> ProxyConfig:
    return ProxyConfig(
        providers=PROVIDERS,
        sheet={},
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: NOW,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        timeout_s=10.0,
    )


def _start(config: ProxyConfig):
    server = make_server(("127.0.0.1", 0), config, transport=lambda *a: (500, {}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[0], server.server_address[1]
    return server, f"http://{host}:{port}"


def test_dashboard_html_polls_stats_for_live_updates() -> None:
    html = render_dashboard_html(_snapshot([]), host="example")
    # The page re-renders from /dashboard/stats instead of needing a reload,
    # so config/provider edits appear while it is open.
    assert 'fetch("/dashboard/stats"' in html
    assert "setInterval(poll" in html
    assert "renderBreakers" in html and "renderOverview" in html


def test_dashboard_routes_require_auth() -> None:
    server, url = _start(_make_config())
    try:
        status, _, _ = _get(f"{url}/dashboard")
        assert status == 401
        status, _, _ = _get(f"{url}/dashboard/stats")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_html_and_stats_match_log_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log_path = tmp_path / "server.log"
    _write_log(log_path, _sample_log_lines())
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log_path))
    server, url = _start(_make_config())
    try:
        status, headers, html_body = _get(f"{url}/dashboard", auth=TOKEN)
        assert status == 200
        assert "text/html" in headers.get("content-type", "")
        assert 'id="req-1h">2<' in html_body
        assert 'id="spend-today">0.0300<' in html_body
        # Client-side chart containers present; rows are drawn from the JSON blob.
        assert 'id="tokens-chart"' in html_body and 'id="runs-chart"' in html_body
        # Usage-breakdown table body renders from the configured pool JSON.
        assert 'id="breakdown-tbody"' in html_body
        assert "m1" in html_body
        assert 'id="refresh-btn"' in html_body
        # Design uses Tailwind + Google Fonts CDNs; nothing else external, no secrets.
        assert "https://cdn.tailwindcss.com" in html_body
        assert TOKEN not in html_body

        status, headers, body = _get(f"{url}/dashboard/stats", auth=TOKEN)
        assert status == 200
        assert headers["content-type"] == "application/json"
        data = json.loads(body)
        assert data["requests_last_1h"] == 2
        assert data["requests_last_24h"] == 2
        # Token tally: 60+30 in, 40+20 out over the kept records.
        assert data["tokens_in_24h"] == 90
        assert data["tokens_out_24h"] == 60
        assert data["tokens_total_24h"] == 150
        assert data["models"][0]["tokens"] == 150
        assert data["models"][0]["success_rate"] == pytest.approx(0.5)
        assert data["spend_today"] == pytest.approx(0.03)
        assert "req-" not in body
        assert f"const DASHBOARD_DATA = {json.dumps(data)};" in html_body
        for heading in ("Overview", "Usage breakdown", "Call history", "Breakers"):
            assert heading in html_body
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_missing_log_renders_zeros_over_http(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SWITCHBOARD_LOG_FILE", raising=False)
    monkeypatch.setattr("switchboard.dashboard_data.DEFAULT_LOG_PATH", tmp_path / "nope.jsonl")
    server, url = _start(_make_config())
    try:
        status, _, body = _get(f"{url}/dashboard/stats", auth=TOKEN)
        assert status == 200
        data = json.loads(body)
        assert data["requests_last_1h"] == 0
        assert data["spend_today"] == 0.0
        status, _, body = _get(f"{url}/dashboard", auth=TOKEN)
        assert status == 200
        assert 'id="spend-today">0.0000<' in body
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_routes_accept_query_token() -> None:
    server, url = _start(_make_config())
    try:
        # ?token= unlocks both dashboard routes without a header.
        status, _, body = _get(f"{url}/dashboard?token={TOKEN}")
        assert status == 200
        assert TOKEN not in body
        status, _, body = _get(f"{url}/dashboard/stats?token={TOKEN}")
        assert status == 200
        assert TOKEN not in body
        # an invalid query token is a 401 on both routes, and is not echoed.
        for route in ("/dashboard", "/dashboard/stats"):
            status, _, body = _get(f"{url}{route}?token=wrong-token")
            assert status == 401
            assert "wrong-token" not in body
        # header precedence: an invalid header beats a valid query token.
        status, _, body = _get(f"{url}/dashboard?token={TOKEN}", auth="wrong-token")
        assert status == 401
        assert "wrong-token" not in body
        # and a valid header beats an invalid query token.
        status, _, body = _get(f"{url}/dashboard?token=wrong-token", auth=TOKEN)
        assert status == 200
        assert TOKEN not in body
        # the query token only unlocks the two dashboard routes.
        status, _, _ = _get(f"{url}/v1/models?token={TOKEN}")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()


def test_dashboard_accepts_admin_token_in_keys_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """keys-mode dashboards accept the admin token via ?token= (not a user key)."""
    log_path = tmp_path / "server.log"
    _write_log(log_path, _sample_log_lines())
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log_path))
    config = _make_config()
    config.auth_mode = "keys"
    server, url = _start(config)
    try:
        status, _, body = _get(f"{url}/dashboard/stats?token={TOKEN}")
        assert status == 200
        data = json.loads(body)
        # Dashboard views are not logged as API requests; only the fixture lines count.
        assert data["requests_last_1h"] == 2
        status, _, _ = _get(f"{url}/dashboard/stats?token=wrong-token")
        assert status == 401
    finally:
        server.shutdown()
        server.server_close()


def test_call_history_newest_first_capped(tmp_path: Path) -> None:
    records = [
        _rec(NOW - 100.0 + i, "text", "m1", 10.0 + i, "ok", spend_usd=0.01 * i, tokens_in=i)
        for i in range(60)
    ]
    data = _snapshot(records)
    recent = data["recent_requests"]
    assert len(recent) == 50  # capped at RECENT_REQUEST_LIMIT
    assert [entry["ts"] for entry in recent] == sorted(
        (entry["ts"] for entry in recent), reverse=True
    )
    assert recent[0]["model"] == "m1"
    assert recent[0]["tokens_in"] == 59  # newest record kept its tokens
    assert "spend_usd" in recent[0] and "outcome" in recent[0]


def test_call_history_empty_log(tmp_path: Path) -> None:
    data = _collect(tmp_path / "missing.jsonl")
    assert data["recent_requests"] == []


def test_call_history_route_pages_beyond_fifty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GET /dashboard/history pages the full log, not just the 50-row stats cap."""
    log_path = tmp_path / "server.log"
    records: list[object] = [
        _log_line(
            NOW - 100.0 + i,
            "text",
            "m1",
            10.0 + i,
            "ok",
            spend_usd=0.01 * i,
            tokens_in=i,
        )
        for i in range(60)
    ]
    _write_log(log_path, records)
    monkeypatch.setenv("SWITCHBOARD_LOG_FILE", str(log_path))
    server, url = _start(_make_config())
    try:
        status, headers, body = _get(f"{url}/dashboard/history?offset=50&limit=10", auth=TOKEN)
        assert status == 200
        assert headers["content-type"] == "application/json"
        data = json.loads(body)
        assert data["total"] == 60
        assert data["offset"] == 50
        assert data["limit"] == 10
        assert len(data["requests"]) == 10
        # Newest-first: offset 50 lands on record index 9 (the 10th newest).
        assert data["requests"][0]["ts"] == NOW - 100.0 + 9
        # Paging beyond the 50-row stats cap keeps older rows reachable.
        status, _, body = _get(f"{url}/dashboard/history?offset=0&limit=25", auth=TOKEN)
        data = json.loads(body)
        assert len(data["requests"]) == 25
        assert data["total"] == 60
    finally:
        server.shutdown()
        server.server_close()


def test_enriched_diagnostics_redact_credentials(tmp_path: Path) -> None:
    path = tmp_path / "server.log"
    lines = [
        json.dumps(
            {
                "ts": NOW - 10,
                "klass": "text",
                "chosen_provider": "p1",
                "chosen_model": "m1",
                "latency_ms": 120.0,
                "outcome": "error",
                "spend_usd": 0.0,
                "upstream_status": 429,
                "error_body": "Bearer sk-abcdef123456 rejected api_key=mysecret",
            }
        ),
        json.dumps(
            {
                "ts": NOW - 5,
                "klass": "vision",
                "chosen_provider": "p1",
                "chosen_model": "m1",
                "latency_ms": 80.0,
                "outcome": "ok",
                "spend_usd": 0.01,
            }
        ),
    ]
    path.write_text("\n".join(lines) + "\n")
    data = _collect(path)
    assert data["outcomes_24h"]["ok"] == 1
    assert data["outcomes_24h"]["error"] == 1
    assert data["latency_overall"]["n"] == 2
    assert data["latency_by_class"]["vision"]["n"] == 1
    assert len(data["recent_errors"]) == 1
    err = data["recent_errors"][0]
    assert err["upstream_status"] == 429
    assert "sk-abcdef123456" not in err["error_body"]
    assert "mysecret" not in err["error_body"]
    html = render_dashboard_html(data)
    for section in (
        'id="outcomes-panel"',
        'id="latency-overall"',
        'id="classes-tbody"',
        'id="errors-tbody"',
        'id="history-filter"',
    ):
        assert section in html
    assert "/control" in html
