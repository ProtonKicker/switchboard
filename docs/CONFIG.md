# Configuration reference

`switchboard serve` reads one YAML file and validates all of it before the listener
opens. This page is the complete reference for that file. Every key below is
enforced by `switchboard/config.py` and `switchboard/providers.py`; unknown
keys are boot errors, never silent no-ops.

    switchboard serve --config switchboard.yaml

`--config` defaults to `switchboard.yaml` in the current directory. The sample
at the repo root is a working starting point; the three
[quickstarts](#quickstarts) are smaller, provider-specific versions.

## Fail-closed rules

Booting fails with a message naming the problem when:

- the file is missing, unreadable, not valid YAML, or not a mapping;
- an unknown top-level, provider, model, or auth key is present;
- `providers` is missing, not a list, or empty;
- two providers share a `name`;
- `auth.mode` is not `single` or `keys`, or the mode's requirement is unmet;
- `spend_caps` is missing either cap, or a cap is not a positive finite number;
- a `${NAME}` reference resolves to an unset or empty environment variable.

There is no partial load: either the whole pool is valid or the process exits.

## Complete example

The block below is a complete, loadable configuration. Keys come from the
environment through `${NAME}` references; none of these values is committed.

```yaml
providers:
  - name: deepseek
    kind: remote
    base_url: https://api.deepseek.com/v1
    cost_tier: cheap
    api_key: ${DEEPSEEK_API_KEY}
    models:
      - name: deepseek-v4-flash
        capabilities: [text, fast]
      - name: deepseek-v4-vision
        capabilities: [text, vision, long]

  - name: openai
    kind: remote
    base_url: https://api.openai.com/v1
    cost_tier: mid
    api_key: ${OPENAI_API_KEY}
    models:
      - name: gpt-5-mini
        capabilities: [text, fast]
      - name: gpt-5
        capabilities: [text, vision, long]

  - name: ollama
    kind: local
    base_url: http://localhost:11434/v1
    cost_tier: free
    models:
      - name: qwen3:8b
        capabilities: [text, fast, default]

auth:
  mode: single
  keys_file: null

spend_caps:
  ceiling_usd: 5.0
  window_s: 3600

timeouts:
  text: 30.0
  vision: 60.0
  long: 120.0
  fast: 20.0
  default: 30.0

circuit_breaker:
  failure_threshold: 3
  cooldown_s: 30.0
```

The example references `DEEPSEEK_API_KEY` and `OPENAI_API_KEY`, so both must be
exported before it can boot. Remove a provider (or drop its `api_key`) if you
do not have its key.

## Top-level keys

| Key | Type | Required | Meaning |
| --- | --- | --- | --- |
| `providers` | list | yes | The upstream pool. Must contain at least one provider. |
| `auth` | mapping | yes | Client authentication. See [`auth`](#auth). |
| `spend_caps` | mapping | yes | Shared spend ceiling and window. See [`spend_caps`](#spend_caps). |
| `timeouts` | mapping | no | Per-class upstream timeout budgets; defaults to 30 s per class. See [`timeouts`](#timeouts). |
| `circuit_breaker` | mapping | no | Consecutive-failure threshold and cooldown. See [`circuit_breaker`](#circuit_breaker). |
| `decision_model` | mapping | no | Optional model-assisted request classifier. See [`decision_model`](#decision_model). |
| `decider_model` | string | no | Model slug used by the decider health probe; defaults to `perplexity/pplx-decider-v1.3:free`. |
| `free_epsilon` | number | no | Cost tolerance for treating near-zero-cost models as free. |
| `routing_mode` | string | no | Cost-vs-speed policy: `balanced` or `cost`. Defaults to `balanced`. See [`routing_mode`](#routing_mode). |
| `rotation` | mapping | no | Provider rotation: spread free-tier traffic across the pool and back off throttled upstreams. See [`rotation`](#rotation). |
| `expose_models` | boolean | no | When `false`, `GET /v1/models` returns only the routing pseudo-model `auto` instead of the pool. Defaults to `true`. |
| `allow_model_pinning` | boolean | no | When `true`, a client's `model` field can name an exact model instead of `auto`. Defaults to `false` (auto-only routing). |
| `exec_max_concurrent` | integer | no | Maximum concurrent `exec` provider subprocesses across the hub; further requests queue. Must be >= 1. Defaults to `3`. |
| `exec_queue_timeout_s` | number | no | Seconds a request may wait for an exec slot before the hub answers `503 exec queue saturated`. Defaults to `30`. |
| `provider_failure_ttl_s` | number | no | Seconds an exec provider auth or credit failure remains active for routing and health. Defaults to `900`. |
| `sync_ignore_models` | list of strings | no | Model ID globs excluded from `sync-free` additions (for example `openrouter/scaledown/toolcall*:free`). |

Any other top-level key is rejected as `unknown top-level field(s)`.

## `decision_model`

This optional mapping configures the model-assisted routing policy. The loader
requires exactly `model`, `provider`, and `enabled`; `model` and `provider`
must be non-empty strings, and `enabled` must be a boolean. When enabled, the
decider can choose a known capability class. If it is disabled, unavailable,
or returns an unusable answer, routing falls back to the rules policy.

```yaml
decision_model:
  model: perplexity/pplx-decider-v1.3:free
  provider: openrouter
  enabled: true
```

The decider requires `OPENROUTER_API_KEY` in the environment. Without a key,
it abstains and the rules policy continues to handle requests.

## `providers`

Each list entry describes one OpenAI-compatible upstream. Provider order does
not decide routing; capability fit, cost tier, and availability do.

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `name` | string | yes | Unique operator-facing name. Also shown in `/health` and `/v1/models` `owned_by`. |
| `kind` | string | yes | `local`, `remote`, or `exec`. `local`/`remote` are HTTP upstreams; `exec` runs a local CLI agent (see [Exec providers](#exec-providers-local-cli-agents)). |
| `base_url` | string | HTTP kinds | OpenAI-compatible base URL. The proxy appends `/chat/completions`. |
| `command` | list of strings | `exec` kind | The CLI argv template. `{prompt}` and `{model}` are substituted; the prompt goes to stdin when no element carries `{prompt}`. |
| `models` | list | yes | Non-empty list of models this upstream serves. See [`models`](#models). |
| `cost_tier` | string | yes | Routing tier: `free`, `cheap`, `mid`, or `premium` (cheapest first). |
| `key_env` | string or null | no | Name of an environment variable holding this upstream's key. The value itself never enters the config. |
| `key_envs` | list of strings | no | Extra env var names holding fallback keys for the *same* upstream. On a 401/402/429 the router parks the failed key and rotates to the next one before failing over to another provider. |
| `api_key` | string or null | no | Inline key, usually a `${NAME}` reference. Resolved at load time. |
| `models_command` | list of strings | no | `exec` kind only: argv that prints the CLI's current model lineup (for `switchboard sync-free`). |
| `output` | string | `exec` kind | How the CLI prints its answer: `text` (default), `json`, or `ndjson`. Structured modes let the router ignore thinking and tool events. |
| `answer_path` | string or null | `exec` kind | Dot path to the final answer inside a JSON event (for example `choices.0.message.content`). Requires `output: json` or `ndjson`. |
| `thinking` | string | `exec` kind | `strip` (default) removes reasoning traces; `error` rejects the reply if any reasoning appears. |
| `strip_patterns` | list of strings | `exec` kind | Extra regexes removed from text output (at most 16). |
| `answer_delimiter` | string or null | `exec` kind | Keep only the text after the last occurrence of this marker. A missing marker is an error. |
| `env_allowlist` | list of strings | `exec` kind | Exact environment variable names forwarded to the CLI child, in addition to harmless system defaults. Without it, the CLI sees no API keys. |

Rules the loader enforces:

- `name` must be non-empty and unique across the pool.
- `kind` must be exactly `local`, `remote`, or `exec`; an arbitrary label is rejected.
- `base_url` must be non-empty for HTTP kinds. A trailing slash is fine.
- `exec` providers take `command` instead of `base_url`, and no API keys.
- `cost_tier` must be one of the four tiers. Routing ranks cheaper tiers first,
  so this value is a policy input, not billing truth.
- `key_env` names a variable; it is not a key. `api_key: ${NAME}` and
  `key_env: NAME` are alternate ways to point at the same exported key. Use
  `api_key: ${NAME}` when you want the key resolved once at boot.
- `key_envs` lists extra variable names for the same upstream. Every entry is
  a distinct account: when one is rate-limited or out of credits, the router
  starts using the next instead of bouncing the request to another provider.
  Keys never change which model is picked — model capability and cost tier
  stay the top routing priorities.
- A provider with neither field is keyless. That is intended for local servers
  such as Ollama; a remote upstream that needs a key will answer `401` and the
  proxy passes that upstream error through.

### Local proxies and CLI wrappers

A coding CLI or agent that already speaks OpenAI over a local port is a
provider like any other: point `base_url` at it. This covers model servers
(vLLM, LM Studio, llama.cpp) and proxies that reuse a CLI's login session
instead of an API key:

```yaml
providers:
  - name: local-proxy
    kind: local
    base_url: http://127.0.0.1:8787/v1
    api_key: local   # the proxy ignores it; the client still sends one
    cost_tier: free
    models:
      - name: some-model
        capabilities: [text, default]
```

Models are always listed explicitly: switchboard does not discover an
upstream's model catalog. Copy the ids from the proxy's `/v1/models`.

### Exec providers (local CLI agents)

When the only interface is a command line (cline, opencode, kilo, codebuddy,
command-code, ...), use `kind: exec` and give the argv template in `command`:

```yaml
providers:
  - name: cline
    kind: exec
    cost_tier: free
    command: ["cline", "-p", "{prompt}"]
    models:
      - name: cline-default
        capabilities: [text, default]
```

How a request is served:

- The `messages` list is flattened to one prompt: a single message is passed
  verbatim; a conversation is rendered as `role: text` turns separated by
  blank lines. Text content blocks are joined; image parts are rejected.
- `{prompt}` and `{model}` are substituted in each argv element. When no
  element contains `{prompt}`, the prompt is written to stdin instead.
- stdout is the assistant message (ANSI escapes stripped). stderr is dropped;
  put progress banners there, not on stdout.
- No shell is involved: `command` is an argv list, so quoting is exact and
  nothing is injected by the prompt.
- Exec subprocesses are capped hub-wide by `exec_max_concurrent` (default 3).
  Extra requests wait up to `exec_queue_timeout_s` seconds for a slot, then
  get `503 exec queue saturated` instead of saturating the machine.

Limits worth knowing:

- One request = one CLI process. These agents are slow (seconds) and may keep
  their own session state, so treat them as a fallback tier or pin them with
  an exact model name rather than routing everything to them.
- No upstream streaming: a `stream: true` request gets a synthesized SSE body
  (one content chunk, a stop chunk, a usage chunk).
- Fail closed: missing binary, non-zero exit, timeout, or empty stdout is a
  5xx upstream error, never an empty successful answer.
- Token usage is estimated from the text (the CLI does not report usage).
- The server runs the command with its own environment and working
  directory. Use absolute paths (or make sure the CLI is on the PATH the
  service sees); launchd services often start with a minimal PATH.
- The catalog probe skips exec providers (there is no HTTP endpoint to
  probe); availability comes from real requests and the circuit breaker.

Known-good headless invocations (each verified through the proxy):

```yaml
- name: codebuddy
  command: ["codebuddy", "-p", "--tools", "", "{prompt}"]
- name: opencode
  command: ["opencode", "run", "-m", "opencode/deepseek-v4.1-flash-free", "{prompt}"]
- name: kilo
  command: ["kilo", "run", "-m", "kilo/nvidia/nemotron-3.5-lightning:free", "{prompt}"]
- name: cmdc            # command-code
  command: ["cmdc", "-p", "--skip-onboarding", "--plan", "{prompt}"]
- name: cline           # needs a configured profile; see below
  command: ["cline", "--data-dir", "/abs/profile/data", "--config", "/abs/profile", "-m", "deepseek/deepseek-v4.1-flash", "-p", "{prompt}"]
```

Pick a fast free model with `-m` where the CLI offers one: the default
`kilo-auto/free` takes ~65 s per request while `nemotron-3.5-lightning:free`
takes ~16 s, and a reasoning model can print its thinking to stdout. Free
quotas are per account and run out (`opencode` then answers "Free usage
limit reached"); switch models or point the CLI at another provider.

`cline` keeps its login and model in a profile directory; point it at one
with `cline --data-dir DIR/data --config DIR auth -p openai -k KEY -m MODEL
-b BASE_URL` first (an OpenAI-compatible endpoint such as switchboard itself
or a local proxy works).

Only the final answer reaches the client. By default (`output: text`) the
router strips ANSI escapes, reasoning blocks (`<think>`, `<thinking>`,
`[thinking]`, `<reasoning>`, `<analysis>`, … including unclosed blocks) and
applies optional `strip_patterns` / `answer_delimiter`. Set `thinking: error`
if you want reasoning output to be rejected instead of stripped. If your CLI
supports a JSON or JSON-lines print mode, prefer `output: json` or
`output: ndjson` with `answer_path` — the router then ignores thinking, tool,
and status events entirely and fails closed if no final answer event appears.

Exec subprocesses do **not** inherit the server's environment: they receive a
small set of harmless system variables (`PATH`, `HOME`, locale, …) plus the
exact names listed in `env_allowlist`. If a CLI needs its own API key or config
directory, add that variable name to `env_allowlist`. `sync-free`'s
`models_command` follows the same rule.

`e2e/real_cli_smoke.py` runs these CLIs through the proxy when they are
installed and logged in; it is opt-in and not part of CI.

`switchboard add` writes the same config:

```bash
switchboard add cline --kind exec --cost-tier free \
  --command 'cline -p {prompt}' --models-command 'cline models' \
  --models cline-default,text,default
```

### Keeping free models fresh (`sync-free`)

Free lineups rotate and free quotas run out. `sync-free` asks each provider
what it currently lists, keeps the free ids, and diffs them against the pool:

```bash
switchboard sync-free --config switchboard.yaml            # dry run (default)
switchboard sync-free --config switchboard.yaml --write    # apply
switchboard sync-free --config switchboard.yaml --write --disable-missing
switchboard sync-free --ignore '*/toolcall*:free'           # ignore matching listed ids
switchboard sync-free --config switchboard.yaml --all      # wholly-free upstream, e.g. Ollama
switchboard sync-free --provider kilo --human              # one provider, readable
```

- HTTP providers are asked at `GET /models` (keyed ones with their key).
- Exec providers are asked by running `models_command`.
- Only ids that look free (`...:free`, `...-free`, `.../free`) are kept; `--all`
  keeps every listed id instead, for an upstream that is free as a whole.
- A listed id that the pool lacks is added as a chat model with
  `cost_tier: free`, so a mixed CLI still routes it as free.
- A configured enabled model that is no longer listed is reported; with
  `--write --disable-missing` it is disabled (never deleted).
- The mutated config is validated against the provider schema before it is
  written, so a bad plan leaves the file untouched.
- Providers that cannot list (no `models_command`, HTTP error, timeout) are
  reported per provider and skipped, never guessed.

Run it from cron if you want the pool maintained automatically:

```
17 * * * * cd /path/to/switchboard && .venv/bin/switchboard sync-free --write --disable-missing
```

Use `sync_ignore_models` in the top-level config for persistent exclusions;
repeat `--ignore PATTERN` to add command-line exclusions for one run.

A running server picks up the rewritten file on its next request (it stats the
config and reloads the pool), so new free models start routing and show up in
the dashboard without a restart.

### `models`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `name` | string | yes | The exact model id sent to the upstream. |
| `capabilities` | list | no | Capability classes this model can serve. Defaults to `[default]`. Must be non-empty. |
| `context_window` | int | no | Max input+output tokens the model accepts. When set, requests larger than the window are routed to models that fit (falling back to all models if none fit). |
| `rank` | int | no | Operator-set capability score (higher = more capable, default 0). Within a cost tier, routing tries the highest-ranked model first, so the most capable free model is preferred and a small specialist (e.g. NVIDIA Bolt) acts as the last-resort free fallback. |
| `cost_tier` | string | no | Overrides the provider's tier for this model only: `free`, `cheap`, `mid`, or `premium`. Useful when one CLI or endpoint serves both free and paid ids. |

`capabilities` drives capability routing. A model is eligible for a request only
when its set is a **superset** of the requested class, so a vision model can
also serve a text request (it usually loses on tier). Values are a closed
vocabulary — a typo is a boot error, not a silently ignored entry.

| Class | Typical request |
| --- | --- |
| `text` | Plain chat/completions traffic. |
| `vision` | A message content part of type `image_url`. |
| `long` | Long-context work, selected explicitly. |
| `fast` | Latency-sensitive background work, selected explicitly. |
| `default` | General fallback class. |

How a request picks a class:

- `x_switchboard_class: <class>` on the request body selects that class
  explicitly (and is validated against the closed vocabulary).
- Otherwise, any `image_url` content part makes it a `vision` request.
- Otherwise it is a `text` request.

Set `"model": "auto"` (or omit `model`) to let routing choose. By default the
proxy ignores any other `model` value so clients cannot bypass rotation and
spend policy. Set `allow_model_pinning: true` at the top level to allow exact
model names; if the named model exists but does not satisfy the requested
class, the proxy fails closed with `400` instead of serving it.

## `auth`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `mode` | string | yes | `single` or `keys`. |
| `keys_file` | string or null | no | Path to the per-user key store used by `keys` mode. |

`single` (the usual choice for self-hosting) requires one shared bearer token in
`SWITCHBOARD_AUTH_TOKEN`:

    export SWITCHBOARD_AUTH_TOKEN="<your-token>"

Every `/v1` route then requires `Authorization: Bearer <token>`. `GET /health`
is deliberately public and answers before auth. A missing or empty token makes
boot fail rather than opening an unauthenticated listener.

`keys` keeps one hashed key per user in a sqlite store. `keys_file` may be set
here; if it is null the loader falls back to `SWITCHBOARD_KEYS_FILE`. The
parent directory must already exist. Keys are stored only as SHA-256 hashes;
mint one with the CLI (the plaintext is printed exactly once):

```bash
switchboard keys issue alice --config switchboard.yaml   # -> {"key_id", "plaintext", ...}
switchboard keys list   --config switchboard.yaml        # ids, owners, revoked state
switchboard keys revoke alice-1 --config switchboard.yaml
```

Programmatic use is equivalent: `switchboard.auth.KeyStore.issue()` and
`KeyStore.revoke(key_id)`.

## `spend_caps`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `ceiling_usd` | number | yes | Maximum projected spend in USD per window. |
| `window_s` | number | yes | Rolling window length in seconds. |

Both must be positive finite numbers. The proxy estimates the cost of a request
before any upstream call and returns `429` with
`code: "spend_ceiling_exceeded"` when the projection would cross the ceiling.
The ledger is in memory and per process: a restart resets it, and multiple
workers do not share it. This block is authoritative; the
`SWITCHBOARD_SPEND_CEILING_USD` and `SWITCHBOARD_SPEND_WINDOW_S` variables in
the container environment are passed by `docker-compose.yml` but are not read
by the loader.

## `timeouts`

One positive finite budget per capability class (`text`, `vision`, `long`,
`fast`, `default`) — all five are required when present. A class with no
budget is a hard `503`; requests are never sent without a budget. Defaults
are 30 s per class. An upstream call that exceeds its budget aborts and
counts as a breaker failure.

## `circuit_breaker`

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `failure_threshold` | integer ≥ 1 | no | Consecutive upstream failures that open the breaker (default 3). |
| `cooldown_s` | number > 0 | no | Seconds before an open breaker half-opens and allows one probe (default 30). |

After the cooldown the breaker half-opens and admits exactly one probe
request; a success closes it, a failure re-opens it for another cooldown.
5xx responses count as failures; 4xx pass through without tripping the
breaker. Breaker state is in memory and per process.

## `rotation`

The `rotation` block turns on provider rotation for the free tier. Two
mechanisms compose to spread traffic that a single hot upstream would
otherwise absorb:

| Field | Type | Required | Meaning |
| --- | --- | --- | --- |
| `enabled` | boolean | no | When `true`, the free tier cycles through equal-cost candidates instead of always picking the highest-ranked one (default `false`). |
| `weighted` | boolean | no | Weight the rotation by each model's rank (higher rank gets more slots, every candidate still visited), or use strict round-robin (default `true`). |
| `backoff_s` | number > 0 | no | How long a provider that answered `429` is parked before it is eligible again (default 30). |

Example:

```yaml
rotation:
  enabled: true
  weighted: true
  backoff_s: 30
```

With `enabled: true`, consecutive free-tier requests advance a per-class
cursor across the tier's candidates, so each upstream's per-minute quota
lasts longer and aggregate throughput rises. A `429` from an upstream is
not treated as a hard failure here: the provider is parked for
`backoff_s` seconds and routing rotates to the next candidate; when every
candidate is throttled the pool's normal order is used rather than
failing. An explicit model request always still tries the named provider.

## `routing_mode`

The cost-vs-speed policy applied *within* a capability class. Two modes, both
fail closed:

| Value | Meaning |
| --- | --- |
| `balanced` (default) | Keeps the cost-tier order — a slow cheap model still beats a fast expensive one — but within a tier prefers the model with the fastest observed latency. |
| `cost` | Ignores latency entirely and uses the historical M1.2 ranking (cost tier, then capability rank). |

The latency signal is the per-model rolling window every upstream attempt
feeds (the same samples the `/health` lanes summarize). A model with no
recorded latency yet sorts last within its tier, so it never hides a
measured one; once its own latency arrives it competes on the same terms.
A model needs a handful of measured attempts before its latency counts —
a single lucky or unlucky request is jitter, not a signal, and cannot
flip the ranking. Because an empty telemetry window makes `balanced`
behave exactly like `cost`, the default is safe from the first request.

```yaml
routing_mode: balanced
```

## Environment substitution

Any string value may contain one or more `${NAME}` references. Substitution is
recursive and happens before validation:

```yaml
api_key: ${DEEPSEEK_API_KEY}
base_url: ${MY_PROXY_BASE_URL}
```

- A referenced variable must be set and non-empty; otherwise boot fails with
  `config references ${NAME} but env var 'NAME' is unset or empty`.
- Substitution applies to every string, including URLs and model names, so a
  `${...}` inside an ordinary value is resolved too.
- `key_env` normally holds a literal variable name and needs no substitution.

Secrets belong in the environment or an untracked local file, never in the
committed YAML. `data/` is gitignored; keys are never logged and never returned
by `/health`.

## Routing and cost summary

1. The request's requirements become exactly one capability class.
2. Models whose `capabilities` are a superset of that class are ranked by
   `cost_tier`, then provider name, then model name.
3. Availability routing picks among the ranked models (health floor, cooldown,
   seeded exploration). No survivor is a fail-closed `503`, not a random pick.
4. The projected cost is checked against `spend_caps` before the upstream call.
5. The chosen upstream is called with `stream: false`; the response is returned
   in OpenAI shape.

Model pricing comes from `switchboard/prices.yaml`. A model name not in the
sheet is not free: it resolves to an estimated tier (vendor prefixes and date
suffixes are normalized away). Add a row to price it exactly.

## Machine-readable index

The two blocks below are the documentation contract consumed by
`tests/test_docs_contract.py`. They must stay identical to the loader schema;
if you add a key in code, add it here and in the tables above.

```config-keys
providers
providers[].name
providers[].kind
providers[].base_url
providers[].command
providers[].models
providers[].cost_tier
providers[].key_env
providers[].key_envs
providers[].api_key
providers[].models_command
providers[].output
providers[].answer_path
providers[].thinking
providers[].strip_patterns
providers[].answer_delimiter
providers[].env_allowlist
providers[].models[].name
providers[].models[].capabilities
providers[].models[].context_window
providers[].models[].rank
providers[].models[].enabled
providers[].models[].cost_tier
auth
auth.mode
auth.keys_file
spend_caps
spend_caps.ceiling_usd
spend_caps.window_s
free_epsilon
routing_mode
rotation
expose_models
allow_model_pinning
exec_max_concurrent
exec_queue_timeout_s
provider_failure_ttl_s
sync_ignore_models
timeouts
circuit_breaker
decision_model
decider_model
```

```config-values
kinds: local remote exec
tiers: free cheap mid premium
capabilities: text vision long fast default
auth_modes: single keys
```

## Quickstarts

- [Ollama (fully local)](QUICKSTART_OLLAMA.md)
- [SiliconFlow](QUICKSTART_SILICONFLOW.md)
- [OpenAI](QUICKSTART_OPENAI.md)

For the two web dashboards (`/dashboard` for viewing, `/control` for managing
everything in this file), see [DASHBOARDS.md](DASHBOARDS.md).

See [TROUBLESHOOTING.md](TROUBLESHOOTING.md) for every boot and runtime error
message, and [INSTALL.md](INSTALL.md) for installation and the cold-start smoke
test.
