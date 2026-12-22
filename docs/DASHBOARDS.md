# The two dashboards

Switchboard serves two separate web pages on the same port:

| Page | Purpose |
| --- | --- |
| `/dashboard` | **Viewing** — usage, health, outcomes, latency, call history, errors |
| `/control` | **Control Panel** — everything the `switchboard` CLI can configure |

Both pages use the same authentication as the rest of the hub: send
`Authorization: Bearer <token>`, or open them with `?token=<token>` in the URL
(the query parameter is carried along on every request the pages make, so you
do not need to re-enter it). In `keys` auth mode, an ordinary user key can view
both pages, but **only the admin token** (`SWITCHBOARD_AUTH_TOKEN`) can change
settings or keys.

## Viewing dashboard (`/dashboard`)

Refreshes every 5 seconds from `/dashboard/stats` and pages through the entire
call log via `/dashboard/history?offset=…&limit=…`. Viewing the dashboard is
not counted as an API call in your usage numbers.

It shows:

- 24h tokens, requests, estimated spend, and success rate; hourly trend charts.
- Usage vs. spend ceiling, outcomes (`ok`, `error`, `denied`,
  `client_disconnect`), overall and per-class latency percentiles.
- Provider availability cards, health lanes, and active failure summaries.
- Request-class counts, a full per-model breakdown (requests, tokens in/out,
  spend, success rate, p50/p95/p99 latency, context window, capabilities).
- Recent errors with upstream status and sanitized error text (credentials are
  redacted).
- Filterable, paginated call history with provider, class, latency, status, and
  cost.

## Control Panel (`/control`)

A human can do everything an AI assistant can do through the `switchboard`
script:

| Screen | What it does | CLI equivalent |
| --- | --- | --- |
| Providers | Add, edit cost tier, or delete a provider (HTTP or `kind: exec`) | `add`, `remove`, edit YAML |
| Models | Enable/disable, set cost tier (free / cheap / mid / premium), context window, rank, delete | `enable`, `disable`, `context`, `remove --model` |
| Free model sync | Preview the exact diff of new free models / vanished models, then apply | `sync-free`, `--write`, `--disable-missing` |
| Provider keys | Shows which environment variable holds the key and whether it is set — never the value | env inspection |
| User keys | Issue (plaintext shown once), list, revoke | `keys issue/list/revoke` |
| Settings | Spend ceiling and window, model pinning, `/v1/models` exposure | edit YAML |
| Price overrides | Set or clear per-model USD prices | `prices`, `/dashboard/prices` |
| Diagnostics | Run a provider probe or preview capability checks | `probe`, `capabilities` |

### Provider API keys stay in the environment

Provider keys are **never** shown, edited, or written by the Control Panel.
Each provider shows only the name of its environment variable (for example
`OPENAI_API_KEY`) and whether it is set. For `kind: exec` providers, the panel
shows the `env_allowlist` names and their status; their subprocesses do not
inherit unrelated server secrets.

### Preview before destructive changes

Deleting a provider or model, revoking a user key, and applying a free-model
sync all go through a two-step confirmation: the panel first asks for a preview
and shows a plain-language summary, then sends a single-use confirmation code
with the actual change. Nothing destructive happens without that confirmation.

See [CONFIG.md](CONFIG.md) for the full configuration reference and
[QUICKSTART_OLLAMA.md](QUICKSTART_OLLAMA.md) for a local-only setup.
