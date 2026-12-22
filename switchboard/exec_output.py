"""Pure output parsing and environment isolation for exec (CLI agent) providers.

A local agent CLI is not an HTTP model: its stdout may carry ANSI escapes,
reasoning monologues, tool progress, or structured JSON events alongside (or
instead of) the final answer. This module turns that output into exactly one
final assistant text, or raises :class:`ExecOutputError` so the transport can
answer with an error instead of leaking internal chatter.

Everything here is pure: no subprocesses, no network, no wall clock. The
environment allowlist is the other half of the contract — child CLIs receive
only harmless system variables plus the names an operator explicitly lists.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from typing import Any

from switchboard.providers import Provider

# Non-secret OS/locale keys a CLI needs to start up. Never includes API keys.
EXEC_ENV_BASELINE: tuple[str, ...] = (
    "PATH",
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "TERM",
    "LANG",
    "LC_ALL",
    "LC_CTYPE",
    "TMPDIR",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
    "XDG_CACHE_HOME",
    "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)

_ANSI_CSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OSC = re.compile(r"\x1b\][^\x07\x1b]*(\x07|\x1b\\)")

_REASONING_TAGS = (
    "think",
    "thinking",
    "reasoning",
    "thought",
    "thoughts",
    "analysis",
    "scratchpad",
    "internal_monologue",
)
_TAG_NAMES = "|".join(_REASONING_TAGS)

# Paired <tag>...</tag> and [tag]...[/tag] blocks (case-insensitive, multiline).
_PAIRED_ANGLE = re.compile(
    rf"<\s*(?:{_TAG_NAMES})\b[^>]*>.*?<\s*/\s*(?:{_TAG_NAMES})\s*>",
    re.IGNORECASE | re.DOTALL,
)
_PAIRED_BRACKET = re.compile(
    rf"\[\s*(?:{_TAG_NAMES})\b[^\]]*\].*?\[\s*/\s*(?:{_TAG_NAMES})\s*\]",
    re.IGNORECASE | re.DOTALL,
)
_SELF_CLOSING_ANGLE = re.compile(rf"<\s*(?:{_TAG_NAMES})\b[^>]*/>\s*", re.IGNORECASE)
_SELF_CLOSING_BRACKET = re.compile(rf"\[\s*(?:{_TAG_NAMES})\b[^\]]*/\]\s*", re.IGNORECASE)
# An unclosed opening tag means everything after it is still reasoning.
_UNCLOSED_ANGLE = re.compile(rf"<\s*(?:{_TAG_NAMES})\b[^>]*>.*\Z", re.IGNORECASE | re.DOTALL)
_UNCLOSED_BRACKET = re.compile(rf"\[\s*(?:{_TAG_NAMES})\b[^\]]*\].*\Z", re.IGNORECASE | re.DOTALL)
_STRAY_CLOSING = re.compile(
    rf"(?:<\s*/\s*(?:{_TAG_NAMES})\s*>|\[\s*/\s*(?:{_TAG_NAMES})\s*\])",
    re.IGNORECASE,
)
_REASONING_MARKER = re.compile(
    rf"(<\s*/?\s*(?:{_TAG_NAMES})\b|\[\s*/?\s*(?:{_TAG_NAMES})\b)", re.IGNORECASE
)

_IGNORED_EVENT_TYPES = frozenset(
    {
        "thinking",
        "reasoning",
        "thought",
        "thoughts",
        "analysis",
        "tool_call",
        "tool_use",
        "tool_result",
        "tool",
        "status",
        "progress",
        "log",
        "system",
    }
)
_FINAL_EVENT_TYPES = frozenset({"assistant", "final", "answer", "message", "result", "text"})
_DEFAULT_ANSWER_PATHS: tuple[str, ...] = (
    "choices.0.message.content",
    "choices.0.delta.content",
    "message.content",
    "delta.content",
    "output_text",
    "answer",
    "result",
    "response",
    "text",
    "content",
)


class ExecOutputError(ValueError):
    """CLI output could not be reduced to a trustworthy final answer."""


def build_exec_env(provider: Provider, env: Mapping[str, str]) -> dict[str, str]:
    """Only baseline system variables plus the provider's explicit allowlist."""
    allowed: dict[str, str] = {}
    for name in EXEC_ENV_BASELINE:
        if name in env:
            allowed[name] = env[name]
    for name in provider.env_allowlist:
        if name in env:
            allowed[name] = env[name]
    return allowed


def _strip_ansi(text: str) -> str:
    return _ANSI_OSC.sub("", _ANSI_CSI.sub("", text))


def _has_reasoning(text: str) -> bool:
    return bool(_REASONING_MARKER.search(text))


def clean_text(
    text: str,
    *,
    thinking: str = "strip",
    strip_patterns: Sequence[str] = (),
    answer_delimiter: str | None = None,
    fail_on_empty: bool = True,
) -> str:
    """Reduce raw CLI stdout to the final answer, or raise ExecOutputError."""
    raw = _strip_ansi(text)
    saw_reasoning = _has_reasoning(raw)
    if saw_reasoning and thinking == "error":
        raise ExecOutputError("reasoning output detected")

    cleaned = _PAIRED_ANGLE.sub("", raw)
    cleaned = _PAIRED_BRACKET.sub("", cleaned)
    cleaned = _SELF_CLOSING_ANGLE.sub("", cleaned)
    cleaned = _SELF_CLOSING_BRACKET.sub("", cleaned)
    # Unclosed opening tags win over stray closing tags: everything after an
    # unclosed opener is still internal monologue, not a final answer.
    if _UNCLOSED_ANGLE.search(cleaned) or _UNCLOSED_BRACKET.search(cleaned):
        cleaned = _UNCLOSED_ANGLE.sub("", cleaned)
        cleaned = _UNCLOSED_BRACKET.sub("", cleaned)
    else:
        if _STRAY_CLOSING.search(cleaned):
            raise ExecOutputError("unmatched reasoning closing tag in CLI output")
        cleaned = _STRAY_CLOSING.sub("", cleaned)

    for pattern in strip_patterns:
        cleaned = re.sub(pattern, "", cleaned)

    if answer_delimiter is not None:
        index = cleaned.rfind(answer_delimiter)
        if index < 0:
            raise ExecOutputError("answer delimiter not found in CLI output")
        cleaned = cleaned[index + len(answer_delimiter) :]
    cleaned = cleaned.strip()
    if fail_on_empty and not cleaned:
        raise ExecOutputError("no output from CLI")
    if _STRAY_CLOSING.search(cleaned):
        raise ExecOutputError("unmatched reasoning closing tag in CLI output")
    return cleaned


def _follow_path(event: object, path: str) -> str | None:
    current: Any = event
    for part in path.split("."):
        if isinstance(current, Mapping):
            current = current.get(part)
        elif isinstance(current, list) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
    return current if isinstance(current, str) and current.strip() else None


def _error_event(event: Mapping[str, Any]) -> bool:
    if event.get("error") or event.get("status") in ("error", "failed"):
        return True
    return event.get("type") in ("error", "failed")


def _is_thinking_event(event: Mapping[str, Any]) -> bool:
    if event.get("type") in _IGNORED_EVENT_TYPES or event.get("role") == "tool":
        return True
    return any(
        isinstance(event.get(key), str) and event[key].strip()
        for key in ("thinking", "reasoning", "thought", "analysis")
    ) and not any(isinstance(event.get(key), str) for key in ("content", "text", "answer"))


def _text_from_event(
    event: Mapping[str, Any], answer_path: str | None, *, allow_untyped: bool = False
) -> str | None:
    if answer_path is not None:
        return _follow_path(event, answer_path)
    kind = event.get("type")
    if (
        not allow_untyped
        and kind not in _FINAL_EVENT_TYPES
        and event.get("role") != "assistant"
        and "choices" not in event
    ):
        return None
    for path in _DEFAULT_ANSWER_PATHS:
        value = _follow_path(event, path)
        if value is not None:
            return value
    return None


def _parse_json_object(line: str, where: str) -> dict[str, Any]:
    try:
        parsed = json.loads(line)
    except json.JSONDecodeError as exc:
        raise ExecOutputError(f"{where}: invalid JSON: {exc.msg}") from exc
    if not isinstance(parsed, dict):
        raise ExecOutputError(f"{where}: expected a JSON object")
    return parsed


def _clean_final_answer(answer: str, provider: Provider) -> str:
    # The final answer still goes through the text cleaner so embedded
    # reasoning tags or operator patterns cannot slip through.
    return clean_text(
        answer,
        thinking=provider.thinking,
        strip_patterns=provider.strip_patterns,
        answer_delimiter=provider.answer_delimiter,
    )


def extract_answer(stdout: str, provider: Provider) -> str:
    """Return only the final assistant answer for ``provider.output``."""
    raw = _strip_ansi(stdout)
    if provider.output == "text":
        return _clean_final_answer(raw, provider)
    if provider.output == "json":
        event = _parse_json_object(raw.strip(), "CLI JSON output")
        if _error_event(event):
            raise ExecOutputError("CLI reported an error")
        saw_thinking = _is_thinking_event(event)
        if saw_thinking and provider.thinking == "error":
            raise ExecOutputError("reasoning output detected")
        answer = _text_from_event(event, provider.answer_path, allow_untyped=True)
        if answer is None:
            raise ExecOutputError("no final answer in CLI JSON output")
        return _clean_final_answer(answer, provider)
    if provider.output == "ndjson":
        pieces: list[str] = []
        saw_thinking = False
        for number, line in enumerate(raw.splitlines(), 1):
            if not line.strip():
                continue
            event = _parse_json_object(line.strip(), f"CLI NDJSON line {number}")
            if _error_event(event):
                raise ExecOutputError(f"CLI reported an error on line {number}")
            if _is_thinking_event(event):
                saw_thinking = True
                continue
            answer = _text_from_event(event, provider.answer_path)
            if answer is not None:
                pieces.append(answer)
        if saw_thinking and provider.thinking == "error":
            raise ExecOutputError("reasoning output detected")
        if not pieces:
            raise ExecOutputError("no final answer in CLI NDJSON output")
        return _clean_final_answer("".join(pieces), provider)
    raise ExecOutputError(f"unsupported output format {provider.output!r}")
