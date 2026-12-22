"""Exec providers: a local CLI agent as an OpenAI-compatible upstream.

A provider with ``kind: exec`` carries an argv template (``command``) instead
of a ``base_url``. A chat request is flattened into one prompt, the CLI is run
as a subprocess, and its stdout becomes the assistant message. ``{prompt}``
and ``{model}`` in the template are substituted; when no element carries
``{prompt}`` the prompt is written to stdin instead.

This is the bridge for agent CLIs that only expose a command line (cline,
opencode, kilo, codebuddy, command-code, ...). It is deliberately dumb:

* **No shell.** ``command`` is an argv list, so quoting and injection are not
  a concern; the operator controls every argument.
* **stdout is the answer.** Progress banners belong on stderr (they are
  dropped); ANSI escapes are stripped.
* **Fail closed.** A missing binary, a non-zero exit, a timeout, or empty
  output is an upstream error (5xx), never an empty successful completion.
* **No streaming upstream.** A client that asks for ``stream: true`` gets a
  synthesized SSE body (one content chunk, a stop chunk, a usage chunk), so
  SSE-only clients still work.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from typing import Any, cast

from .cost import estimate_tokens
from .exec_output import ExecOutputError, build_exec_env, clean_text, extract_answer
from .providers import KIND_EXEC, Provider

_ERROR_TAIL = 400


def classify_exec_failure(status: int, payload: object) -> str:
    """Classify an upstream failure from CLI diagnostics or HTTP status."""
    error = payload.get("error") if isinstance(payload, Mapping) else None
    message = str(error.get("message", "")) if isinstance(error, Mapping) else str(payload)
    text = message.lower()
    if status == 401 or any(
        marker in text
        for marker in (
            "auth login",
            "sign in to use this model",
            "sign up to keep going",
            "unauthorized",
            "invalid api key",
            "authentication required",
        )
    ):
        return "needs_auth"
    if status == 402 or any(
        marker in text
        for marker in (
            "insufficient credits",
            "out of credits",
            "free usage limit reached",
            "prepaid_balance_exhausted",
        )
    ):
        return "out_of_credits"
    if status == 429 or any(
        marker in text for marker in ("rate limit", "rate-limited", "free-models-per-day")
    ):
        return "rate_limited"
    return "transient"


def _clean(text: str) -> str:
    """Best-effort cleanup for stderr diagnostics (never raises)."""
    try:
        return clean_text(text, fail_on_empty=False)
    except ExecOutputError:
        return ""


def _error(message: str, type_: str = "upstream_error") -> dict[str, Any]:
    return {"error": {"message": message, "type": type_, "param": None, "code": None}}


def _content_text(content: object) -> str:
    """Text of one message's content (string or OpenAI content-block list)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if not isinstance(block, Mapping):
                raise ValueError("message content blocks must be objects")
            if block.get("type") != "text":
                raise ValueError(
                    f"exec providers accept text only; got content block type {block.get('type')!r}"
                )
            text = block.get("text")
            if not isinstance(text, str):
                raise ValueError("text content blocks need a string 'text' field")
            parts.append(text)
        return "\n".join(parts)
    raise ValueError("message content must be a string or a list of content blocks")


def messages_to_prompt(messages: object) -> str:
    """Flatten an OpenAI ``messages`` list into one prompt for a CLI.

    A single message is passed through verbatim (the common chat case); a
    conversation is rendered as ``role: text`` turns so the CLI sees the
    history. Raises ``ValueError`` on anything malformed or non-text.
    """
    if not isinstance(messages, list) or not messages:
        raise ValueError("messages must be a non-empty list")
    turns: list[tuple[str, str]] = []
    for message in messages:
        if not isinstance(message, Mapping):
            raise ValueError("messages entries must be objects")
        role = message.get("role")
        if not isinstance(role, str) or not role:
            raise ValueError("messages entries need a string 'role'")
        turns.append((role, _content_text(message.get("content"))))
    if len(turns) == 1:
        return turns[0][1]
    return "\n\n".join(f"{role}: {text}" for role, text in turns)


def build_command(command: Sequence[str], prompt: str, model: str) -> tuple[list[str], str | None]:
    """Substitute placeholders; return (argv, stdin_text).

    ``stdin_text`` is the prompt when no argv element carries ``{prompt}``,
    else None (the prompt already reached the command line).
    """
    argv: list[str] = []
    prompt_on_argv = False
    for part in command:
        if "{prompt}" in part:
            prompt_on_argv = True
        argv.append(part.replace("{prompt}", prompt).replace("{model}", model))
    return argv, None if prompt_on_argv else prompt


def _completion(model: str, text: str, prompt: str, *, stream: bool) -> dict[str, Any] | bytes:
    """OpenAI chat completion (or synthesized SSE body when ``stream``)."""
    created = int(time.time())
    completion_id = f"chatcmpl-exec-{uuid.uuid4().hex[:24]}"
    tokens_in = estimate_tokens(prompt)
    tokens_out = estimate_tokens(text)
    usage = {
        "prompt_tokens": tokens_in,
        "completion_tokens": tokens_out,
        "total_tokens": tokens_in + tokens_out,
    }
    if not stream:
        return {
            "id": completion_id,
            "object": "chat.completion",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": text},
                    "finish_reason": "stop",
                }
            ],
            "usage": usage,
        }
    chunks: list[dict[str, Any]] = [
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": text},
                    "finish_reason": None,
                }
            ],
        },
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
        },
        {
            "id": completion_id,
            "object": "chat.completion.chunk",
            "created": created,
            "model": model,
            "choices": [],
            "usage": usage,
        },
    ]
    return (
        b"".join(b"data: " + json.dumps(chunk).encode("utf-8") + b"\n\n" for chunk in chunks)
        + b"data: [DONE]\n\n"
    )


def exec_transport(
    provider: Provider,
    body: Mapping[str, Any],
    timeout: float,
    semaphore: threading.BoundedSemaphore | None = None,
    queue_timeout: float = 30.0,
    env: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, Any] | bytes]:
    """Run an exec provider's CLI for one chat request.

    Returns ``(status, payload)`` exactly like an HTTP transport: a JSON
    completion on success, an OpenAI-shaped error object otherwise, or raw
    SSE bytes when the client asked to stream.
    """
    command = provider.command
    if not command:  # unreachable after Provider validation; fail closed anyway
        return 502, _error(f"exec provider {provider.name!r} has no command")
    model = str(body.get("model") or "")
    try:
        prompt = messages_to_prompt(body.get("messages"))
    except ValueError as exc:
        return 400, _error(str(exc), "invalid_request_error")
    if not prompt.strip():
        return 400, _error("messages contain no text", "invalid_request_error")

    argv, stdin_text = build_command(command, prompt, model)
    budget = max(1.0, float(timeout))
    acquired = semaphore is None or semaphore.acquire(timeout=max(0.0, queue_timeout))
    if not acquired:
        return 503, _error("exec queue saturated")
    try:
        source_env = os.environ if env is None else env
        proc = subprocess.Popen(  # noqa: S603 - argv only, no shell
            argv,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            env=build_exec_env(provider, source_env),
        )
    except FileNotFoundError:
        if semaphore is not None:
            semaphore.release()
        return 502, _error(f"exec provider {provider.name!r}: command not found: {argv[0]!r}")
    except OSError as exc:
        if semaphore is not None:
            semaphore.release()
        return 502, _error(f"exec provider {provider.name!r}: failed to start: {exc}")
    try:
        try:
            stdout, stderr = proc.communicate(stdin_text, timeout=budget)
        except subprocess.TimeoutExpired:
            # Kill the whole process group: agent CLIs spawn children.
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            proc.communicate()
            return 504, _error(f"exec provider {provider.name!r}: timed out after {budget:.0f}s")

        if proc.returncode != 0:
            detail = _clean(stderr)[-_ERROR_TAIL:] or _clean(stdout)[-_ERROR_TAIL:]
            suffix = f": {detail}" if detail else ""
            return 502, _error(f"exec provider {provider.name!r} exited {proc.returncode}{suffix}")
        try:
            text = extract_answer(stdout, provider)
        except ExecOutputError as exc:
            return 502, _error(f"exec provider {provider.name!r}: {exc}")
        return 200, _completion(model, text, prompt, stream=bool(body.get("stream")))
    finally:
        if semaphore is not None:
            semaphore.release()


def call_upstream(
    provider: Provider,
    body: Mapping[str, Any],
    timeout: float,
    transport: Any,
    env: Mapping[str, str],
    exec_semaphore: threading.BoundedSemaphore | None = None,
    exec_queue_timeout_s: float = 30.0,
    key_override: str | None = None,
) -> tuple[int, Any]:
    """Send one request to ``provider``: HTTP for local/remote, subprocess for exec.

    ``key_override`` pins the Authorization bearer for this attempt — used by
    multi-key rotation, where the server picks a specific key per attempt
    instead of the primary. ``None`` keeps the historical single-key path
    (``provider.resolve_key``).
    """
    if provider.kind == KIND_EXEC:
        return exec_transport(provider, body, timeout, exec_semaphore, exec_queue_timeout_s, env)
    key = provider.resolve_key(dict(env)) if key_override is None else key_override
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    url = (provider.base_url or "").rstrip("/") + "/chat/completions"
    return cast(tuple[int, Any], transport(url, headers, body, timeout))
