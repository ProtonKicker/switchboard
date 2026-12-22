"""Exec output contract: no thinking leaks, structured answers, env isolation."""

from __future__ import annotations

import json
import sys
from dataclasses import replace

import pytest

from switchboard.exec_output import (
    EXEC_ENV_BASELINE,
    ExecOutputError,
    build_exec_env,
    clean_text,
    extract_answer,
)
from switchboard.exec_upstream import exec_transport
from switchboard.providers import Model, Provider, ValidationError, parse_providers

PY = sys.executable


def _provider(*command: str, **kwargs: object) -> Provider:
    base: dict[str, object] = {
        "name": "cli",
        "kind": "exec",
        "base_url": None,
        "models": (Model("cli-model", frozenset({"text", "default"})),),
        "cost_tier": "free",
        "command": command or (PY, "-c", "pass"),
    }
    base.update(kwargs)
    return Provider(**base)  # type: ignore[arg-type]


def _body(**extra: object) -> dict[str, object]:
    return {"model": "cli-model", "messages": [{"role": "user", "content": "ping"}], **extra}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("<think>plan</think>hello", "hello"),
        ("<thinking>plan</thinking>hello", "hello"),
        ("[thinking]\nplan\n[/thinking]\nhello", "hello"),
        ("<reasoning>p</reasoning><think>q</think>done", "done"),
        ("<thinking/>hello", "hello"),
        ("<thinking>unclosed", ""),
        ("[thinking]unclosed", ""),
        ("\x1b[31mhello\x1b[0m", "hello"),
        ("\x1b]0;title\x07hello", "hello"),
    ],
)
def test_clean_text_strips_reasoning_and_ansi(raw: str, expected: str) -> None:
    assert clean_text(raw, fail_on_empty=False) == expected


def test_clean_text_stray_closing_fails_closed() -> None:
    with pytest.raises(ExecOutputError, match="unmatched reasoning"):
        clean_text("hello</thinking>")


def test_clean_text_thinking_error_mode() -> None:
    with pytest.raises(ExecOutputError, match="reasoning output detected"):
        clean_text("<thinking>plan</thinking>hello", thinking="error")
    assert clean_text("hello", thinking="error") == "hello"


def test_clean_text_custom_patterns_and_delimiter() -> None:
    result = clean_text(
        "banner\nANSWER: hi", strip_patterns=[r"banner\n"], answer_delimiter="ANSWER:"
    )
    assert result == "hi"
    with pytest.raises(ExecOutputError, match="delimiter"):
        clean_text("hi", answer_delimiter="ANSWER:")


def test_extract_answer_text_mode() -> None:
    provider = _provider(output="text", answer_delimiter="FINAL:")
    assert extract_answer("thinking...\nFINAL: 42", provider) == "42"


def test_extract_answer_json_default_paths() -> None:
    provider = _provider(output="json")
    assert extract_answer('{"choices":[{"message":{"content":"hi"}}]}', provider) == "hi"
    assert extract_answer('{"answer":"hi"}', provider) == "hi"
    with pytest.raises(ExecOutputError, match="no final answer"):
        extract_answer('{"type":"thinking","thinking":"plan"}', provider)
    with pytest.raises(ExecOutputError, match="reported an error"):
        extract_answer('{"error":"rate limited"}', provider)
    with pytest.raises(ExecOutputError, match="invalid JSON"):
        extract_answer("not json", provider)


def test_extract_answer_json_answer_path() -> None:
    provider = _provider(output="json", answer_path="result.0.text")
    assert extract_answer('{"result":[{"text":"hi"}]}', provider) == "hi"
    with pytest.raises(ExecOutputError, match="no final answer"):
        extract_answer('{"answer":"other"}', provider)


def test_extract_answer_ndjson_ignores_thinking_and_tools() -> None:
    provider = _provider(output="ndjson")
    lines = [
        json.dumps({"type": "thinking", "thinking": "plan the answer"}),
        json.dumps({"type": "tool_call", "name": "read_file"}),
        json.dumps({"type": "status", "message": "working"}),
        json.dumps({"type": "assistant", "content": "Hello "}),
        json.dumps({"type": "assistant", "content": "world"}),
        "",
    ]
    assert extract_answer("\n".join(lines), provider) == "Hello world"
    with pytest.raises(ExecOutputError, match="reasoning output detected"):
        extract_answer("\n".join(lines), replace(provider, thinking="error"))
    with pytest.raises(ExecOutputError, match="reported an error"):
        extract_answer(json.dumps({"type": "error", "error": "boom"}), provider)
    with pytest.raises(ExecOutputError, match="no final answer"):
        extract_answer(json.dumps({"type": "thinking", "thinking": "plan"}), provider)
    with pytest.raises(ExecOutputError, match="invalid JSON"):
        extract_answer("{broken", provider)


def test_build_exec_env_isolates_secrets() -> None:
    env = {
        "PATH": "/usr/bin",
        "HOME": "/home/tester",
        "OPENAI_API_KEY": "sk-secret",
        "CUSTOM_KEY": "value",
    }
    provider = _provider(env_allowlist=("CUSTOM_KEY",))
    child = build_exec_env(provider, env)
    assert child == {"PATH": "/usr/bin", "HOME": "/home/tester", "CUSTOM_KEY": "value"}
    assert "OPENAI_API_KEY" not in child
    assert set(EXEC_ENV_BASELINE).isdisjoint({"OPENAI_API_KEY", "CUSTOM_KEY"})


def test_exec_transport_env_isolation_end_to_end() -> None:
    code = "import os; print('\\n'.join(sorted(os.environ)))"
    provider = _provider(PY, "-c", code, env_allowlist=("SAFE_VAR",))
    status, payload = exec_transport(
        provider, _body(), 10.0, env={"PATH": "/usr/bin", "SAFE_VAR": "yes", "SECRET_KEY": "no"}
    )
    assert status == 200
    assert isinstance(payload, dict)
    content = payload["choices"][0]["message"]["content"]
    assert "SAFE_VAR" in content and "SECRET_KEY" not in content


def test_exec_transport_structured_output_end_to_end() -> None:
    code = (
        "import json; print(json.dumps({'type':'thinking','thinking':'internal'})); "
        "print(json.dumps({'type':'assistant','content':'clean answer'}))"
    )
    provider = _provider(PY, "-c", code, output="ndjson")
    status, payload = exec_transport(provider, _body(), 10.0)
    assert status == 200
    assert isinstance(payload, dict)
    assert payload["choices"][0]["message"]["content"] == "clean answer"
    status, sse = exec_transport(provider, _body(stream=True), 10.0)
    assert status == 200
    assert isinstance(sse, bytes) and b"clean answer" in sse and b"internal" not in sse


def test_exec_transport_thinking_only_is_502() -> None:
    provider = _provider(PY, "-c", "print('<thinking>only reasoning</thinking>')")
    status, payload = exec_transport(provider, _body(), 10.0)
    assert status == 502
    assert isinstance(payload, dict)
    assert "no output" in payload["error"]["message"]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"output": "xml"},
        {"thinking": "keep"},
        {"answer_path": "a..b"},
        {"answer_path": "result", "output": "text"},
        {"strip_patterns": ["["]},
        {"env_allowlist": ["BAD-*"]},
    ],
)
def test_exec_output_fields_reject_invalid_values(kwargs: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _provider(**kwargs)


def test_exec_output_fields_are_exec_only() -> None:
    raw = {
        "providers": [
            {
                "name": "http",
                "kind": "remote",
                "base_url": "https://example.test/v1",
                "cost_tier": "free",
                "output": "json",
                "models": [{"name": "m"}],
            }
        ]
    }
    with pytest.raises(ValidationError, match="only valid for kind 'exec'"):
        parse_providers(raw)


def test_exec_output_yaml_roundtrip() -> None:
    raw = {
        "providers": [
            {
                "name": "cli",
                "kind": "exec",
                "cost_tier": "free",
                "command": ["cli", "-p", "{prompt}"],
                "output": "ndjson",
                "answer_path": "result.text",
                "thinking": "error",
                "strip_patterns": ["^banner\\n"],
                "answer_delimiter": "FINAL:",
                "env_allowlist": ["CLI_API_KEY"],
                "models": [{"name": "m"}],
            }
        ]
    }
    provider = parse_providers(raw)[0]
    assert provider.output == "ndjson"
    assert provider.answer_path == "result.text"
    assert provider.thinking == "error"
    assert provider.strip_patterns == ("^banner\\n",)
    assert provider.answer_delimiter == "FINAL:"
    assert provider.env_allowlist == ("CLI_API_KEY",)
