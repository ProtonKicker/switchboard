# Lampless Switchboard

**An adaptive LLM switchboard: capability-aware routing with live failover.**

[![CI](https://github.com/LamplessLab/switchboard/actions/workflows/ci.yml/badge.svg)](https://github.com/LamplessLab/switchboard/actions/workflows/ci.yml)

Status: **beta** (v0.1.0) — running as the router behind router.lampless.cn.

---

## Problem

Free and cheap LLM providers are unstable, heterogeneous, and constantly changing. You end up writing the same glue over and over: try provider A, if it 429s try B, if the request has an image skip C, if the context is 200k skip everything but D.

You also end up making bad decisions by hand — routing a text request to an expensive model because it happened to be the only one online, when a vision model was cheaper and idle.

Switchboard is one endpoint that answers that question for you: *given this request, which live provider should serve it, and what does it cost?*

## Model

Every provider is described by four axes, and routing is a constrained optimization over them:

```python
Provider(
    capabilities={"modalities": {"text", "image"}, "context": 128_000},
    health={"p95_ms": 1400, "failure_rate": 0.02, "cooldown_until": None},
    price={"in": 0.27, "out": 1.10},  # USD / Mtok
    quality=0.71,  # 0..1, from a nightly eval set
)
```

A request declares its requirements (modalities, context length, task class). The switchboard minimizes expected cost over providers whose capabilities are a **superset** of the requirements, whose health clears a floor, and whose quality clears a floor for that task class.

Superset — not equality — is the important part: a vision model is a valid fallback for a pure-text request. It just usually loses on price.

## Two orthogonal layers

**1. Capability routing.** Requirements → model class. Image present → `vision`. Context > 128k → `long`. Background job → `fast`. Everything else → `default`.

Start with rules. Add a learned classifier only after there is routing data to train it on.

**2. Availability routing.** Within a class, pick a live deployment: ordered by health and price, with cooldown on failure and key rotation for rate-limited providers.

Keeping these separate matters. If they collapse into one, a provider outage silently degrades model quality, and you can't tell which one happened.

## This is not MoE

Mixture-of-Experts gates are trained end-to-end with gradients. There are no gradients here — the feedback is bandit-style: did the request succeed, how long did it take, what did it cost, was the answer any good.

So the learning mechanism is honest about what it is:

1. **v0** — explicit scoring, cheapest-healthy-first, ε-greedy exploration.
2. **v1** — per-task-class Thompson sampling over providers.

Anything that claims to "self-evolve" without a reward signal is just a config file with extra steps.

## The quality problem

Cost, latency, and failure rate are measurable. Quality is not.

Without a quality signal, self-tuning converges to *cheap and fast and bad*. The only defense is a small golden set — 20–30 representative prompts per task class, run nightly, scored by a judge model — that produces the `quality` axis above.

No eval set, no adaptive routing. That's a hard prerequisite, not a nice-to-have.

## Non-goals

- Not a model trainer or a fine-tuning pipeline.
- Not a benchmark suite.
- Not a replacement for an agent's own fallback chain — the switchboard is the first hop, the local chain is the last resort.

## Install

Switchboard is a normal Python package (Python 3.11+) with one console script,
`switchboard`. Recommended install (from GitHub):

```
git clone https://github.com/LamplessLab/switchboard
cd switchboard
./install.sh
```

`install.sh` creates a venv under `~/.switchboard`, installs the package, and
links `switchboard` into `~/.local/bin` (keep that on your `PATH`). Remove it
again with `./uninstall.sh`.

Or install with pip straight from the repo:

```
pip install git+https://github.com/LamplessLab/switchboard
```

From a local checkout (build a wheel, then install it into a clean venv):

```
python -m pip wheel --no-deps --wheel-dir dist .
pip install dist/switchboard-*.whl
```

Verify the install and prove a cold start works end to end:

```
switchboard --version
./scripts/cold_start_smoke.sh
```

`scripts/cold_start_smoke.sh` builds a throwaway virtualenv, installs the
package into it, and runs only documented commands (`switchboard --version`,
`switchboard serve --help`). It exits non-zero on the first failure and needs
nothing but the standard library and `pip`.

## Quick start

```
# 1. install (see above)
./install.sh

# 2. export the required token and the key(s) of the upstreams you use
export SWITCHBOARD_AUTH_TOKEN="choose-a-long-random-token"
export OPENAI_API_KEY="sk-..."      # or DEEPSEEK_API_KEY=... ; Ollama needs none

# 3. edit switchboard.yaml (sample providers: OpenAI, DeepSeek, Ollama) and serve it
switchboard serve --config switchboard.yaml
```

The server listens on `127.0.0.1:8000`. `GET /health` answers before auth;
everything else requires `Authorization: Bearer $SWITCHBOARD_AUTH_TOKEN`.
Smoke-test the endpoint:

```
curl -s localhost:8000/health
```

## Deployment

The product is deployable in two ways, and both matter:

Self-host (single user or a small group)

```
pip install git+https://github.com/LamplessLab/switchboard
switchboard serve --config switchboard.yaml
```

```
docker build -t lampless/switchboard .
docker run -p 8000:8000 --env-file .env -v "$PWD/switchboard.yaml:/app/switchboard.yaml" lampless/switchboard
```

`switchboard.yaml` lists upstreams (OpenAI, DeepSeek, SiliconFlow, Ollama, vLLM,
LM Studio — any OpenAI-compatible `base_url`), an auth mode (`single` = one bearer
token, `keys` = per-user API keys), and spend caps. Keys are read from the
environment at boot and never written to disk.

Upstream contract: OpenAI-compatible chat completions. Anything that speaks
that protocol is a provider — that is what makes local models (Ollama, vLLM)
first-class citizens instead of a special case. A CLI-only agent fits too:
`kind: exec` runs a local CLI (cline, opencode, kilo, codebuddy, ...) as the
upstream and serves only its final answer as the reply — reasoning traces are
stripped (or rejected), structured JSON/NDJSON output is supported, and the
CLI subprocess receives only an explicit allowlist of environment variables.
The same port also answers the Anthropic Messages API at `POST /v1/messages`
(non-streaming), translated to the same routing, cost gate, and breaker.

The same port serves **two dashboards**: `/dashboard` for viewing usage,
health, latency, and call history, and `/control` for a full control panel that
mirrors every `switchboard` CLI command. See
[DASHBOARDS.md](docs/DASHBOARDS.md).

### Managing providers from the CLI

`switchboard.yaml` is the source of truth; these commands edit it in place
(JSON out by default, add `--human` for a compact listing):

```
switchboard list                       # providers and models
switchboard models <provider>          # models of one provider
switchboard add <provider> --base-url https://api.example/v1 \
    --models 'gpt-4o,text,vision' --models embed-1
switchboard add <provider> --kind exec --command 'cline -p {prompt}' \
    --models cline-default,text        # a CLI agent as an upstream
switchboard remove <provider>          # drop a whole provider
switchboard remove <provider> --model embed-1   # drop one model
switchboard enable  <model> --provider <provider>
switchboard disable <model> --provider <provider>
switchboard context <model> 128000 --provider <provider>   # declare context window
switchboard context <model> auto   --provider <provider>   # forget it
switchboard keys issue alice           # mint a per-user key (auth.mode: keys; plaintext shown once)
switchboard keys list                  # key ids, owners, revoked state
switchboard keys revoke alice-1
switchboard sync-free                  # diff each provider's free lineup against the pool (dry run)
switchboard sync-free --write --disable-missing   # add new free models, park gone ones
switchboard probe                      # ping every upstream (writes data/probe.json)
```

For a hosted pool, `python scripts/probe_models.py` probes configured models
with up to two simultaneous requests (keep this at or below the exec
concurrency cap; saturation 503s can trip model breakers). Use `--concurrency 1` for serial
behavior, or `--concurrency N` to set the in-flight limit. `--json PATH`
writes each model's provider, result, latency, and detail as JSON. For example:

```
python scripts/probe_models.py --concurrency 2 --json /tmp/model-probe.json
```


Multi-tenancy changes the model slightly: spend ceilings and quality floors are
per-user/per-deployment, not global. The routing math does not change.

### Configuration reference (environment variables)

The image reads every secret from the environment at boot; nothing sensitive is
baked into a layer or written to disk. `switchboard.yaml` may reference a
variable as `${NAME}`, resolved at load time (the load fails closed when an
unset variable is required).

| Variable | Required | Meaning |
| --- | --- | --- |
| `SWITCHBOARD_AUTH_TOKEN` | yes | Bearer token clients must send as `Authorization: Bearer <token>` when `auth.mode: single`. |
| `SWITCHBOARD_SPEND_CEILING_USD` | no | Spend cap in USD per window. Compose default `5.0`; overrides `spend_caps.ceiling_usd`. |
| `SWITCHBOARD_SPEND_WINDOW_S` | no | Spend window in seconds. Compose default `3600`; overrides `spend_caps.window_s`. |
| `SWITCHBOARD_KEY_<NAME>` | per upstream | API key for an upstream whose `switchboard.yaml` entry uses `api_key: ${SWITCHBOARD_KEY_<NAME>}` (e.g. `SWITCHBOARD_KEY_X`). |
| `<NAME>_API_KEY` | per upstream | API key for an upstream whose entry names it via `key_env: <NAME>` (e.g. `DEEPSEEK_API_KEY`). |

The routing ledger (`routing_log` sqlite DB) is stored on the `/data` volume so
it survives container restarts.

### Decision-model plug-in

Route choice has one seam: `switchboard/policy.py`. With nothing configured it
is the shipped policy — capability rules plus Thompson sampling over the routing
ledger. An external decision model can be *injected* behind that same interface
to make the choice instead, with no change to the router, the cost model, or the
surfaces.

The model is a plain object with one method (or any callable with the same
signature). It is never imported by switchboard, and no third-party package is
required — the caller constructs it and passes it in:

```python
from switchboard.policy import choose

decision = choose(
    candidates,  # the ranked Candidate list, standard order
    loader=ledger_rows,  # iterable of routing-ledger rows
    rng=rng,  # injected beta sampler
    model=my_model,  # omitted -> shipped policy, unchanged
    timeout_s=2.0,  # wall-clock budget for the model
    clock=clock,  # injected epoch clock, read only for the budget
)
```

The model is offered the candidates in `(cost tier, provider, model)` order plus
the observed counts, and answers with one of those candidates, or `None` to
abstain:

```python
class MyModel:
    def decide(self, candidates, *, counts, rejected_rows):
        return min(candidates, key=lambda c: counts[(c.provider, c.name)].beta)
```

It is advisory and **fails closed**. If it raises, runs past `timeout_s`, or
answers with anything that is not one of the candidates it was offered — a name,
an index, a foreign object — switchboard discards the answer and the standard
policy decides. The fallback is the same deterministic function that runs when
no model is configured, so a broken model can never crash a request and can never
make routing random. The model is pure from switchboard's side: no network, no
clock reads beyond the injected budget, no global RNG.

## Prior art

[LiteLLM](https://github.com/BerriAI/litellm) (deployment groups, cooldowns, latency routing), [OpenRouter](https://openrouter.ai) (the hosted version of the availability layer), [New API](https://github.com/Calcium-Ion/new-api) (channel priority and auto-disable), [RouteLLM](https://github.com/lm-sys/RouteLLM) (difficulty routing), [FrugalGPT](https://arxiv.org/abs/2305.05176) (cascades), [claude-code-router](https://github.com/musistudio/claude-code-router) (scenario routing for a single CLI).

The switchboard's contribution is narrow and specific: **capability superset routing and availability routing as separate layers, with a logged health ledger feeding both.**

## Development

```
pip install -e ".[dev]"
./scripts/check.sh   # ruff, mypy, perf gate, full test suite
python e2e/e2e.py    # black-box: live server + stub upstream (routing, auth, keys, caps)
python e2e/real_cli_smoke.py   # opt-in: real agent CLIs through the exec provider
python e2e/leak.py   # RSS growth over 450 requests
```

CI runs the same `scripts/check.sh` on every push.

## License

MIT — see [LICENSE](LICENSE).


