# Troubleshooting

Start with `GET /health`: it answers before auth and shows the loaded pool,
auth mode, and spend caps. If the process exits at boot, the message names the
config problem — this page maps those messages to a fix.

    curl -s http://127.0.0.1:8000/health

## Boot errors

`switchboard serve` validates the whole file before listening. A boot failure exits
non-zero (CLI exit code `2`) and prints one validation message.

| Message (or fragment) | Fix |
| --- | --- |
| `cannot read config <path>` | The `--config` path is wrong or unreadable. Use an absolute path. |
| `<path>: invalid YAML` | Fix the YAML syntax (indentation, tabs, unquoted `:`). |
| `config must be a mapping` | The file must be a YAML mapping with `providers`, `auth`, and `spend_caps`, not a list or scalar. |
| `unknown top-level field(s)` | Remove or rename the key. Only `providers`, `auth`, and `spend_caps` are accepted. |
| `providers must not be empty` | Add at least one provider, or remove the top-level key only if you add it back with entries. |
| `providers[0]: unknown field(s)` | A provider key is misspelled or not part of the schema. See [`docs/CONFIG.md`](CONFIG.md#providers). |
| `providers[0]: missing required field(s)` | Add the named field: `name`, `kind`, `base_url`, `models`, and `cost_tier` are required. |
| `provider 'x': kind must be one of` | `kind` is exactly `local` or `remote`. |
| `provider 'x': cost_tier must be one of` | Use `free`, `cheap`, `mid`, or `premium`. |
| `unknown capability class` | Use only `text`, `vision`, `long`, `fast`, `default`. |
| `models[0]: capabilities must not be empty` | Drop the key to get `[default]`, or name at least one class. |
| `duplicate provider name` | Provider names must be unique; rename one. |
| `auth must be a mapping with a 'mode' field` | Write `auth: {mode: single}` (or `keys`), not a bare string. |
| `auth: unknown field(s)` | Only `mode` and `keys_file` are accepted under `auth`. |
| `auth.mode must be one of` | Use `single` or `keys`. |
| `SWITCHBOARD_AUTH_TOKEN must be set for auth.mode=single` | Export a non-empty token before `switchboard serve`. |
| `auth.mode=keys requires a keys_file path` | Set `auth.keys_file` in YAML or export `SWITCHBOARD_KEYS_FILE`. |
| `keys_file <path> is a directory` | Point `keys_file` at a file, not a directory. |
| `keys_file parent directory <path> does not exist` | Create the parent directory first. |
| `spend_caps must define ceiling_usd and window_s` | Both keys are required. |
| `spend_caps.ceiling_usd must be a positive finite number` | Use a number greater than zero; booleans and strings are rejected. |
| `spend_caps.window_s must be a positive finite number` | Same rule as above. |
| `config references ${NAME} but env var 'NAME' is unset or empty` | Export `NAME`; empty is treated like unset. |
| `cannot load price sheet` | The packaged `switchboard/prices.yaml` is missing or malformed; reinstall the package. |
| `switchboard: command not found` | The install did not put the console script on `PATH`; reinstall or use `.venv/bin/switchboard`. |

If the message mentions a key by name, the fix is the environment, not the
YAML: values are never committed, only referenced.

## Runtime errors

The proxy returns OpenAI-style error bodies: `{"error": {"message", "type",
"code"}}`.

### `401 invalid_api_key`

The request is missing `Authorization: Bearer <token>` or sent the wrong token.
For `auth.mode: single`, use the value of `SWITCHBOARD_AUTH_TOKEN`. In `keys`
mode, use a key issued for a user. `GET /health` never requires auth.

    curl -s http://127.0.0.1:8000/v1/models \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN"

### `400 routing_error` — no model available

- `no model available for class 'vision'` — no provider declares a model with
  `vision` in `capabilities`. Add one, or send text only.
- `no model available for class 'long'` / `'fast'` — same fix; the request used
  `x_switchboard_class` to ask for a class the pool does not have.
- `model 'x' does not satisfy class 'y'` — you pinned a model that exists but
  does not declare the class the request needs. Use `"model": "auto"` or add
  the class to that model.
- `no model available for request (model='x')` — the pinned model is not in the
  pool at all; check the exact id in `/v1/models`.
- `unknown capability class` — `x_switchboard_class` is not one of the five
  classes.
- `x_switchboard_class must be a string` — the field must be a string, not a
  list or number.

### `503 routing_error` — no healthy model

The class has eligible models but availability routing excluded all of them
(cooldown after failures, or every member is below the health floor). Wait for
the cooldown, check the upstreams directly, then retry. This is fail-closed by
design: the proxy does not pick an unhealthy deployment.

### `429 spend_ceiling_exceeded`

The projected cost of the request would cross `spend_caps.ceiling_usd` inside
`spend_caps.window_s`. Options:

- wait for the window to roll over;
- raise `ceiling_usd` in the config and restart;
- lower `max_tokens` on requests (the projection uses it, default 256);
- price the model exactly in `switchboard/prices.yaml` — unknown models are
  booked at an estimated tier, never at zero.

The in-memory ledger is per process and resets on restart. Per-user keys may
also return a `rate_limit_error` with `retry_after` and a `Retry-After` header
when a per-user cap is configured; honor that hint rather than retrying
immediately.

### `502 upstream_error`

The proxy could not reach the chosen upstream or got a non-JSON reply.

- `upstream request failed: URLError` — connection refused, DNS failure, or
  timeout. Check `base_url` and that the upstream is running.
- `upstream request failed: TimeoutError` — the upstream exceeded the proxy's
  request timeout (30 s by default).
- `upstream returned non-object JSON` — the URL is not an OpenAI-compatible
  `/v1` endpoint, or a captive portal/proxy answered instead.

Verify the endpoint directly before blaming the switchboard:

    curl -s http://localhost:11434/v1/models

### Upstream 4xx/5xx passed through

An upstream error with a JSON body is returned with its original status. A
provider `401` usually means its key is missing or wrong — the proxy does not
rewrite provider credentials. A provider `404` usually means the model id in
`models[].name` is not served by that upstream.

### Requests hang or stream

The proxy is non-streaming: it forces `stream: false` and returns a single JSON
response. Clients that require server-sent events will not get them. There is
also no retry on a failed upstream call inside one request; the next request is
routed again from scratch.

### Local CLI agent stopped seeing its key, or leaks thinking

`kind: exec` subprocesses no longer inherit the server's environment. If a
CLI needs its own API key variable or profile directory, list its name under
`env_allowlist` on that provider (or pass `--env-allowlist NAME` to
`switchboard add`). If reasoning, tool logs, or progress banners still reach
clients, set `output: json` or `output: ndjson` with `answer_path`, or use
`strip_patterns` / `answer_delimiter` / `thinking: error` for plain text.
An empty or ambiguous answer is returned as `502`, never as an empty success.

## Local checks

    # is the config valid at all?
    SWITCHBOARD_AUTH_TOKEN=x switchboard serve --config switchboard.yaml

    # what does the proxy think it loaded?
    curl -s http://127.0.0.1:8000/health

    # which model ids can I send?
    curl -s http://127.0.0.1:8000/v1/models \
      -H "Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN"

    # run the full local gate (lint, types, tests)
    ./scripts/check.sh

`/health` reports upstream names, kinds, sanitized base URLs, model counts, the
auth mode, and the spend caps. It never reports keys, tokens, or account ids.