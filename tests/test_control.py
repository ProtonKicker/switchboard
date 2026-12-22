"""Control Panel: HTML contract, CLI parity, confirmations, and no-secret rules."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import yaml

from switchboard.auth import KeyStore
from switchboard.prices import Price
from switchboard.providers import Model, Provider
from switchboard.server import ProxyConfig, make_server

TOKEN = "sk-control-test-token-000"
NOW = 1_700_000_000.0
SECRET = "sk-bravo-never-render-me"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SWITCHBOARD_AUTH_TOKEN", TOKEN)
    monkeypatch.setenv("P1_KEY", SECRET)


def _config_doc() -> dict[str, Any]:
    return {
        "providers": [
            {
                "name": "p1",
                "kind": "remote",
                "base_url": "https://p1.example/v1",
                "cost_tier": "free",
                "key_env": "P1_KEY",
                "models": [{"name": "m1", "capabilities": ["text", "default"], "rank": 5}],
            },
            {
                "name": "cli",
                "kind": "exec",
                "cost_tier": "free",
                "command": ["cli", "-p", "{prompt}"],
                "env_allowlist": ["CLI_KEY"],
                "output": "text",
                "models": [{"name": "c1", "capabilities": ["text", "default"]}],
            },
        ],
        "auth": {"mode": "single"},
        "spend_caps": {"ceiling_usd": 5.0, "window_s": 3600.0},
    }


def _start(tmp_path: Path, *, doc: dict[str, Any] | None = None, keys_file: str | None = None):
    cfg_path = tmp_path / "switchboard.yaml"
    cfg_path.write_text(yaml.safe_dump(doc or _config_doc(), sort_keys=False))
    config = ProxyConfig(
        providers=[
            Provider(
                name="p1",
                kind="remote",
                base_url="https://p1.example/v1",
                cost_tier="free",
                key_env="P1_KEY",
                models=(Model("m1", frozenset({"text", "default"}), rank=5),),
            )
        ],
        sheet={"m1": Price(0.1, 0.4, "published", "https://example.test", "2026-12-04")},
        ceiling_usd=5.0,
        window_s=3600.0,
        now=lambda: NOW,
        env={"SWITCHBOARD_AUTH_TOKEN": TOKEN},
        auth_mode=(doc or _config_doc())["auth"]["mode"],
        keys_file=keys_file,
        config_path=str(cfg_path),
    )
    server = make_server(("127.0.0.1", 0), config, transport=lambda *a: (500, {}))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://{server.server_address[0]}:{server.server_address[1]}"


def _req(
    method: str,
    url: str,
    body: Any = None,
    *,
    auth: str | None = TOKEN,
    use_query: bool = False,
) -> tuple[int, str]:
    if use_query and auth:
        url += ("&" if "?" in url else "?") + "token=" + auth
    data = None if body is None else json.dumps(body).encode()
    headers = {"Content-Type": "application/json"} if data is not None else {}
    if auth and not use_query:
        headers["Authorization"] = f"Bearer {auth}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)  # noqa: S310
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as exc:
        body_text = exc.read().decode()
        exc.close()
        return exc.code, body_text


def _json(method: str, url: str, body: Any = None, **kwargs: Any) -> tuple[int, Any]:
    status, text = _req(method, url, body, **kwargs)
    return status, json.loads(text)


def test_control_html_contract_and_no_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("P1_KEY", SECRET)
    server, url = _start(tmp_path)
    try:
        status, html = _req("GET", f"{url}/control", use_query=True)
        assert status == 200
        assert html.startswith("<!DOCTYPE html>")
        assert "https://cdn.tailwindcss.com" in html
        assert "fonts.googleapis.com" in html
        assert "http://127.0.0.1" not in html
        assert SECRET not in html
        assert "/dashboard" in html
        for needle in (
            'id="providers-tbody"',
            'id="models-tbody"',
            'id="confirm-modal"',
            'id="sync-plan"',
            'id="keys-section"',
            'id="set-ceiling"',
        ):
            assert needle in html
        assert "editCapabilities" in html
        assert "key environment variable name" in html
        status, data = _json("GET", f"{url}/control/data", use_query=True)
        assert status == 200
        assert SECRET not in json.dumps(data)
        p1 = next(p for p in data["providers"] if p["name"] == "p1")
        assert p1["key_status"] == {
            "source": "key_env",
            "name": "P1_KEY",
            "configured": True,
            "keys_configured": 1,
        }
        assert p1["endpoint"] == "p1.example"
        cli = next(p for p in data["providers"] if p["name"] == "cli")
        assert cli["key_status"]["source"] == "not_used"
        assert cli["env_allowlist"] == [{"name": "CLI_KEY", "configured": False}]
    finally:
        server.shutdown()
        server.server_close()


def test_control_requires_auth(tmp_path: Path) -> None:
    server, url = _start(tmp_path)
    try:
        assert _req("GET", f"{url}/control", auth=None)[0] == 401
        assert _req("GET", f"{url}/control/data", auth=None)[0] == 401
        assert _req("POST", f"{url}/api/control/preview", {}, auth=None)[0] == 401
        assert _req("GET", f"{url}/control", use_query=True)[0] == 200
    finally:
        server.shutdown()
        server.server_close()


def test_provider_and_model_crud_with_preview(tmp_path: Path) -> None:
    server, url = _start(tmp_path)
    try:
        status, _ = _json(
            "POST",
            f"{url}/api/control/providers",
            {
                "name": "p2",
                "kind": "remote",
                "base_url": "https://p2.example/v1",
                "cost_tier": "cheap",
                "models": [{"name": "m2", "capabilities": ["text", "default"]}],
            },
        )
        assert status == 200
        status, err = _json(
            "POST",
            f"{url}/api/control/providers",
            {
                "name": "bad-key",
                "kind": "remote",
                "base_url": "https://user:sk-secret@host.example/v1?token=hidden",
                "cost_tier": "free",
                "api_key": "sk-secret-value",
                "models": [{"name": "m", "capabilities": ["text"]}],
            },
        )
        assert status == 400
        assert "sk-secret" not in json.dumps(err)
        status, doc = _json("GET", f"{url}/control/data")
        assert any(p["name"] == "p2" for p in doc["providers"])

        status, _ = _json("PATCH", f"{url}/api/control/providers/p2", {"cost_tier": "mid"})
        assert status == 200
        status, _ = _json("PATCH", f"{url}/api/control/providers/p2", {"key_env": "P2_API_KEY"})
        assert status == 200
        status, _ = _json(
            "PATCH",
            f"{url}/api/providers/p1/models/m1",
            {
                "enabled": False,
                "cost_tier": "premium",
                "rank": 9,
                "context_window": 32000,
                "capabilities": ["text", "long"],
            },
        )
        assert status == 200
        status, doc = _json("GET", f"{url}/control/data")
        p1 = next(p for p in doc["providers"] if p["name"] == "p1")
        assert p1["models"][0]["enabled"] is False
        assert p1["models"][0]["cost_tier"] == "premium"
        assert p1["models"][0]["context_window"] == 32000
        assert p1["models"][0]["capabilities"] == ["text", "long"]
        p2 = next(p for p in doc["providers"] if p["name"] == "p2")
        assert p2["key_status"]["name"] == "P2_API_KEY"

        # Destructive actions require a single-use preview code.
        assert _req("DELETE", f"{url}/api/control/providers/p2")[0] == 400
        status, preview = _json(
            "POST", f"{url}/api/control/preview", {"action": "remove_provider", "target": "p2"}
        )
        assert status == 200 and "p2" in preview["summary"]
        assert _req("DELETE", f"{url}/api/control/providers/p2?preview_id=wrong")[0] == 400
        # Wrong target must not consume or authorize the preview.
        assert (
            _req("DELETE", f"{url}/api/control/providers/p1?preview_id={preview['preview_id']}")[0]
            == 400
        )
        assert (
            _req("DELETE", f"{url}/api/control/providers/p2?preview_id={preview['preview_id']}")[0]
            == 200
        )
        # Reusing the same code fails.
        assert (
            _req("DELETE", f"{url}/api/control/providers/p2?preview_id={preview['preview_id']}")[0]
            == 400
        )

        status, preview = _json(
            "POST", f"{url}/api/control/preview", {"action": "remove_model", "target": "p1/m1"}
        )
        assert status == 200
        assert (
            _req(
                "DELETE",
                f"{url}/api/control/providers/p1/models/m1?preview_id={preview['preview_id']}",
            )[0]
            == 400
        )  # last model
    finally:
        server.shutdown()
        server.server_close()


def test_settings_prices_and_sync_free_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "switchboard.cli._collect_listings",
        lambda providers, timeout, include_all=False, env=None: ({"p1": ["m1", "new:free"]}, {}),
    )
    server, url = _start(tmp_path)
    try:
        assert (
            _json(
                "PATCH",
                f"{url}/api/providers/p1/models/m1?token={TOKEN}",
                {"enabled": False},
                auth=None,
            )[0]
            == 200
        )
        status, _ = _json(
            "PATCH",
            f"{url}/api/control/settings",
            {"spend_caps": {"ceiling_usd": 12.0, "window_s": 1800.0}, "allow_model_pinning": True},
        )
        assert status == 200
        status, data = _json("GET", f"{url}/control/data")
        assert data["settings"]["ceiling_usd"] == 12.0
        assert data["settings"]["allow_model_pinning"] is True
        assert server.proxy_config.ceiling_usd == 12.0

        status, _ = _json("POST", f"{url}/dashboard/prices", {"model": "m1", "in": 0.5, "out": 1.5})
        assert status == 200
        status, _ = _json("DELETE", f"{url}/api/control/prices/m1")
        assert status == 200

        status, plan = _json("POST", f"{url}/api/control/sync-free/preview", {})
        assert status == 200
        assert plan["summary"]["to_add"] == 1
        status, preview = _json(
            "POST", f"{url}/api/control/preview", {"action": "sync_free_apply", "target": ""}
        )
        assert status == 200
        status, result = _json(
            "POST", f"{url}/api/control/sync-free/apply", {"preview_id": preview["preview_id"]}
        )
        assert status == 200 and result["added"] == 1
        status, data = _json("GET", f"{url}/control/data")
        assert "new:free" in [m["name"] for m in data["providers"][0]["models"]]
    finally:
        server.shutdown()
        server.server_close()


def test_keys_mode_admin_only_mutations(tmp_path: Path) -> None:
    keys_db = tmp_path / "keys.sqlite"
    store = KeyStore(keys_db)
    user_key = store.issue("alice").plaintext
    doc = _config_doc()
    doc["auth"] = {"mode": "keys", "keys_file": str(keys_db)}
    server, url = _start(tmp_path, doc=doc, keys_file=str(keys_db))
    try:
        assert _json("GET", f"{url}/control/data", auth=user_key)[0] == 200
        assert _json("GET", f"{url}/api/control/keys", auth=user_key)[0] == 401
        assert _json("GET", f"{url}/api/control/keys", auth=TOKEN)[0] == 200
        status, issued = _json("POST", f"{url}/api/control/keys", {"user_id": "bob"}, auth=TOKEN)
        assert status == 200 and issued["key"]
        key_id = issued["key_id"]
        status, preview = _json(
            "POST",
            f"{url}/api/control/preview",
            {"action": "keys_revoke", "target": key_id},
            auth=TOKEN,
        )
        assert status == 200
        assert (
            _json(
                "DELETE",
                f"{url}/api/control/keys/{key_id}?preview_id={preview['preview_id']}",
                auth=TOKEN,
            )[0]
            == 200
        )
        assert (
            _json(
                "PATCH", f"{url}/api/control/settings", {"allow_model_pinning": True}, auth=user_key
            )[0]
            == 401
        )
    finally:
        server.shutdown()
        server.server_close()


def test_body_size_cap_and_no_request_log_pollution(tmp_path: Path) -> None:
    server, url = _start(tmp_path)
    try:
        status, _ = _req("POST", f"{url}/api/control/providers", {"name": "x" * 300_000})
        assert status == 400
        _json("GET", f"{url}/control/data")
        assert _req("GET", f"{url}/control")[0] == 200
        status, stats = _json("GET", f"{url}/dashboard/stats")
        assert status == 200
        assert stats["requests_last_24h"] == 0
    finally:
        server.shutdown()
        server.server_close()
