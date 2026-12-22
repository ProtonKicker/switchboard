"""switchboard control CLI.

Core subcommands (probe, prices, capabilities, serve) are preserved.
``switchboard add|remove|enable|disable|context|list|models`` are the
agent-friendly config-management operations: scriptable, JSON to stdout
(unless ``--human``), exit non-zero on error.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import subprocess
import sys
from collections.abc import Mapping
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from . import __version__
from .auth import AuthKeyError, KeyStore, load_store
from .capabilities import DEFAULT_OUT as CAPABILITIES_OUT
from .capabilities import DEFAULT_PROBE as CAPABILITIES_PROBE
from .configfile import (
    add_provider,
    apply_free_models,
    read_doc,
    remove_model,
    remove_provider,
    set_model_context_window,
    set_model_enabled,
)
from .exec_output import build_exec_env
from .free_models import (
    http_model_ids,
    is_free_model,
    parse_model_listing,
    plan_sync,
)
from .price_source import (
    DEFAULT_FX_PATH,
    FetchFn,
    fetch_page,
    fetch_pages_for_sheet,
    load_fx_rate,
    rewrite_rows,
    verify_rows,
)
from .prices import DEFAULT_SHEET
from .probe import DEFAULT_CONFIG, DEFAULT_OUT, MAX_ENDPOINTS, summarize
from .providers import (
    KIND_EXEC,
    KINDS,
    Provider,
    ValidationError,
    parse_providers,
    substitute_env,
)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="switchboard", description="adaptive LLM switchboard")
    p.add_argument("--version", action="version", version=f"switchboard {__version__}")
    sub = p.add_subparsers(dest="cmd")

    probe = sub.add_parser("probe", help="measure the provider pool (PLAN 0.1)")
    probe.add_argument("--config", default=str(DEFAULT_CONFIG))
    probe.add_argument("--out", default=str(DEFAULT_OUT))
    probe.add_argument("--timeout", type=float, default=10.0)
    probe.add_argument("--limit", type=int, default=MAX_ENDPOINTS)

    prices = sub.add_parser("prices", help="price a probe file in place (PLAN 0.2)")
    prices.add_argument("--probe", default=str(DEFAULT_OUT))
    prices.add_argument("--sheet", default=str(DEFAULT_SHEET))
    prices.add_argument(
        "--audit",
        action="store_true",
        help="report sheet rows still unverified (count + names)",
    )
    prices.add_argument(
        "--source",
        action="store_true",
        help="fetch provider pricing pages and stamp rows they confirm (PLAN 0.2c)",
    )
    prices.add_argument(
        "--dry-run",
        action="store_true",
        help="with --source: print proposed stamps and write nothing",
    )
    prices.add_argument(
        "--fx",
        default=str(DEFAULT_FX_PATH),
        help="FX rate YAML for CNY->USD conversion (default: switchboard/fx.yaml)",
    )

    capabilities = sub.add_parser("capabilities", help="probe model capabilities (PLAN 0.3)")
    capabilities.add_argument("--probe", default=str(CAPABILITIES_PROBE))
    capabilities.add_argument("--out", default=str(CAPABILITIES_OUT))
    capabilities.add_argument("--dry-run", action="store_true")

    serve = sub.add_parser("serve", help="run the switchboard endpoint (PLAN 2.4)")
    serve.add_argument("--config", default="switchboard.yaml")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8000)

    # ---- agent-friendly management commands (new) ----
    lst = sub.add_parser("list", help="list providers and their models")
    lst.add_argument("--config", default="switchboard.yaml")
    lst.add_argument("--human", action="store_true")
    lst.set_defaults(func=_cmd_list)

    models = sub.add_parser("models", help="list models (optionally for one provider)")
    models.add_argument("provider", nargs="?")
    models.add_argument("--config", default="switchboard.yaml")
    models.add_argument("--human", action="store_true")
    models.set_defaults(func=_cmd_models)

    add = sub.add_parser("add", help="add a provider to the config")
    add.add_argument("name", help="provider name")
    add.add_argument("--kind", default="remote", choices=sorted(KINDS))
    add.add_argument("--base-url", help="HTTP endpoint (local/remote kinds)")
    add.add_argument(
        "--command",
        help="exec kind: the CLI argv as one shell-like string, e.g. "
        "'cline -p {prompt}'. {prompt} and {model} are substituted; the prompt "
        "is piped to stdin when {prompt} is absent",
    )
    add.add_argument("--cost-tier", default="free", choices=["free", "cheap", "mid", "premium"])
    add.add_argument(
        "--models-command",
        help="exec kind: argv that lists the CLI's models (for `sync-free`), e.g. 'kilo models'",
    )
    add.add_argument("--key-env")
    add.add_argument(
        "--output",
        choices=["text", "json", "ndjson"],
        default=None,
        help="exec kind: how the CLI prints its answer (default: text)",
    )
    add.add_argument("--answer-path", help="exec kind: dot path to the final answer in JSON")
    add.add_argument(
        "--thinking",
        choices=["strip", "error"],
        default=None,
        help="exec kind: strip reasoning traces or reject them (default: strip)",
    )
    add.add_argument(
        "--strip-pattern",
        action="append",
        default=[],
        help="exec kind: regex to remove from text output (repeatable)",
    )
    add.add_argument("--answer-delimiter", help="exec kind: keep text after this marker")
    add.add_argument(
        "--env-allowlist",
        action="append",
        default=[],
        metavar="NAME",
        help="exec kind: env var name the CLI may see (repeatable)",
    )
    add.add_argument(
        "--models",
        required=True,
        action="append",
        help="model[,capability,...]; repeat the flag for more models, "
        "e.g. --models 'gpt-4o,text,vision' --models embed-1",
    )
    add.add_argument("--config", default="switchboard.yaml")
    add.add_argument("--human", action="store_true")
    add.set_defaults(func=_cmd_add)

    rm = sub.add_parser("remove", help="remove a provider (or one model) from the config")
    rm.add_argument("name", help="provider name")
    rm.add_argument("--model", help="remove only this model, not the whole provider")
    rm.add_argument("--config", default="switchboard.yaml")
    rm.add_argument("--human", action="store_true")
    rm.set_defaults(func=_cmd_remove)

    en = sub.add_parser("enable", help="enable a model for routing")
    en.add_argument("model", help="model name")
    en.add_argument("--provider", required=True)
    en.add_argument("--config", default="switchboard.yaml")
    en.add_argument("--human", action="store_true")
    en.set_defaults(func=_cmd_enable)

    dis = sub.add_parser("disable", help="disable a model for routing")
    dis.add_argument("model", help="model name")
    dis.add_argument("--provider", required=True)
    dis.add_argument("--config", default="switchboard.yaml")
    dis.add_argument("--human", action="store_true")
    dis.set_defaults(func=_cmd_disable)

    ctx = sub.add_parser(
        "context",
        help="declare a model's context window (tokens, or 'auto' to clear)",
    )
    ctx.add_argument("model", help="model name")
    ctx.add_argument("tokens", help="positive integer, or 'auto' to drop the declaration")
    ctx.add_argument("--provider", required=True)
    ctx.add_argument("--config", default="switchboard.yaml")
    ctx.add_argument("--human", action="store_true")
    ctx.set_defaults(func=_cmd_context)

    sync = sub.add_parser(
        "sync-free",
        help="keep free models in step with what providers and CLIs list",
    )
    sync.add_argument("--config", default="switchboard.yaml")
    sync.add_argument("--provider", action="append", help="only this provider (repeatable)")
    sync.add_argument(
        "--ignore",
        action="append",
        default=[],
        metavar="PATTERN",
        help="ignore matching listed model ids (repeatable)",
    )
    sync.add_argument("--write", action="store_true", help="apply the plan (default: dry run)")
    sync.add_argument(
        "--disable-missing",
        action="store_true",
        help="with --write: disable configured models the listing no longer has",
    )
    sync.add_argument("--timeout", type=float, default=30.0, help="seconds per listing command")
    sync.add_argument(
        "--all",
        action="store_true",
        help="treat every listed model as free (for wholly-free upstreams)",
    )
    sync.add_argument("--human", action="store_true")
    sync.set_defaults(func=_cmd_sync_free)

    keys = sub.add_parser("keys", help="manage per-user API keys (auth.mode: keys)")
    keys_sub = keys.add_subparsers(dest="keys_cmd", required=True)
    k_issue = keys_sub.add_parser("issue", help="mint a key; the plaintext is printed once")
    k_issue.add_argument("user", help="user id the key belongs to")
    k_issue.add_argument("--key-id", help="explicit key id (default: random)")
    k_issue.add_argument("--config", default="switchboard.yaml")
    k_issue.add_argument("--human", action="store_true")
    k_list = keys_sub.add_parser("list", help="list key ids, owners and state")
    k_list.add_argument("--config", default="switchboard.yaml")
    k_list.add_argument("--human", action="store_true")
    k_revoke = keys_sub.add_parser("revoke", help="revoke a key by id")
    k_revoke.add_argument("key_id")
    k_revoke.add_argument("--config", default="switchboard.yaml")
    k_revoke.add_argument("--human", action="store_true")

    return p


def _source_prices(
    sheet_path: Path,
    *,
    dry_run: bool,
    fetch: FetchFn,
    fx_path: Path = DEFAULT_FX_PATH,
) -> int:
    """Fetch each row's pricing page; stamp only what the page confirms."""
    if not sheet_path.exists():
        print(f"no price sheet at {sheet_path}", file=sys.stderr)
        return 2
    raw_text = sheet_path.read_text()
    raw: Any = yaml.safe_load(raw_text) or {}
    models = raw.get("models") or {}
    if not isinstance(models, dict):
        print(f"price sheet has no models map at {sheet_path}", file=sys.stderr)
        return 2

    today = date.today()
    fx, fx_reason = load_fx_rate(fx_path, today=today)
    if fx_reason:
        print(f"fx: {fx_reason}")
    else:
        assert fx is not None
        print(f"fx: 1 CNY = {fx.usd_per_cny:g} USD (as_of {fx.as_of.isoformat()}, {fx.source})")

    result = verify_rows(
        models,
        fetch_pages_for_sheet(fetch, models),
        today,
        fx=fx,
        fx_reason=fx_reason,
    )
    for name, row in result.rows.items():
        if name in result.reasons:
            print(f"{name:<34} estimated  {result.reasons[name]}")
        else:
            print(f"{name:<34} published  {row.get('verified')}")

    confirmed = len(result.rows) - len(result.unconfirmed)
    if dry_run:
        print(f"dry run: {confirmed} would be stamped, {len(result.unconfirmed)} unconfirmed")
        return 0

    updated = rewrite_rows(raw_text, result.rows)
    if updated != raw_text:
        sheet_path.write_text(updated)
    print(f"{confirmed} verified, {len(result.unconfirmed)} unconfirmed -> {sheet_path}")
    return 0


def _cmd_prices(
    probe_path: Path,
    sheet_path: Path,
    *,
    audit: bool = False,
    source: bool = False,
    dry_run: bool = False,
    fetch: FetchFn | None = None,
    fx_path: Path = DEFAULT_FX_PATH,
) -> int:
    if source:
        return _source_prices(
            sheet_path,
            dry_run=dry_run,
            fetch=fetch or fetch_page,
            fx_path=fx_path,
        )

    from .prices import attach_prices, load_sheet, price_table, unverified_rows

    if not probe_path.exists():
        print(f"no probe file at {probe_path} — run `switchboard probe` first", file=sys.stderr)
        return 2
    sheet = load_sheet(sheet_path)
    records = json.loads(probe_path.read_text())
    priced = attach_prices(records, sheet)
    probe_path.write_text(json.dumps(priced, indent=1))
    for line in price_table(priced):
        print(line)
    estimated = sum(1 for r in priced if r["price_source"] == "estimated")
    print(f"{len(priced)} priced ({estimated} estimated) -> {probe_path}")
    if audit:
        missing = unverified_rows(sheet)
        print(f"unverified sheet rows: {len(missing)}")
        for name in missing:
            reason = sheet[name].basis if name in sheet else "missing from sheet"
            print(f"  - {name}: {reason}")
    return 0


def _print(data: object, human: bool = False) -> None:
    if human:
        if isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict):
                    name = entry.get("name", entry.get("model", "?"))
                    enabled = entry.get("enabled")
                    flag = "" if enabled is None else (" (on)" if enabled else " (off)")
                    print(f"- {name}{flag}")
                else:
                    print(f"- {entry}")
        elif isinstance(data, dict) and "providers" in data:
            for prov in data["providers"]:
                print(f"[{prov.get('name')}]")
                for mm in prov.get("models", []):
                    flag = " (on)" if mm.get("enabled") else " (off)"
                    print(f"  {mm.get('name')}{flag}")
        else:
            print(json.dumps(data, indent=2, default=str))
    else:
        print(json.dumps(data, indent=2, default=str))


def _registry_doc(config: Path) -> dict[str, Any]:
    from .configfile import read_doc

    doc = read_doc(config)
    providers = []
    for prov in doc.get("providers") or []:
        if not isinstance(prov, dict):
            continue
        models = [
            {
                "name": mm.get("name"),
                "capabilities": sorted(mm.get("capabilities") or []),
                "context_window": mm.get("context_window"),
                "rank": mm.get("rank", 0),
                "enabled": mm.get("enabled", True),
                "cost_tier": mm.get("cost_tier"),
            }
            for mm in prov.get("models") or []
            if isinstance(mm, dict)
        ]
        providers.append(
            {
                "name": prov.get("name"),
                "kind": prov.get("kind"),
                "base_url": prov.get("base_url"),
                "cost_tier": prov.get("cost_tier"),
                "key_env": prov.get("key_env"),
                "models_command": prov.get("models_command"),
                "models": models,
            }
        )
    return {"config": str(config), "providers": providers}


def _cmd_list(args: argparse.Namespace) -> int:
    _print(_registry_doc(Path(args.config)), args.human)
    return 0


def _cmd_models(args: argparse.Namespace) -> int:
    doc = _registry_doc(Path(args.config))
    providers = doc["providers"]
    if args.provider:
        providers = [pr for pr in providers if pr["name"] == args.provider]
    models = []
    for pr in providers:
        for mm in pr["models"]:
            models.append({**mm, "provider": pr["name"]})
    _print(models, args.human)
    return 0


def _cmd_add(args: argparse.Namespace) -> int:
    provider: dict[str, Any] = {
        "name": args.name,
        "kind": args.kind,
        "cost_tier": args.cost_tier,
    }
    if args.kind == KIND_EXEC:
        if not args.command:
            raise ValidationError("add: --command is required for kind exec")
        if args.base_url:
            raise ValidationError("add: exec providers take --command, not --base-url")
        provider["command"] = shlex.split(args.command)
        if args.models_command:
            provider["models_command"] = shlex.split(args.models_command)
    else:
        if not args.base_url:
            raise ValidationError("add: --base-url is required")
        if args.models_command:
            raise ValidationError("add: --models-command only applies to kind exec")
        provider["base_url"] = args.base_url
    if args.key_env:
        provider["key_env"] = args.key_env
    if args.kind == KIND_EXEC:
        if args.output is not None:
            provider["output"] = args.output
        if args.answer_path is not None:
            provider["answer_path"] = args.answer_path
        if args.thinking is not None:
            provider["thinking"] = args.thinking
        if args.strip_pattern:
            provider["strip_patterns"] = args.strip_pattern
        if args.answer_delimiter is not None:
            provider["answer_delimiter"] = args.answer_delimiter
        if args.env_allowlist:
            provider["env_allowlist"] = args.env_allowlist
    else:
        for flag in (
            "output",
            "answer_path",
            "thinking",
            "strip_pattern",
            "answer_delimiter",
            "env_allowlist",
        ):
            if getattr(args, flag) not in (None, []):
                raise ValidationError(f"add: --{flag.replace('_', '-')} only applies to kind exec")
    models = []
    for spec in args.models:
        parts = [part.strip() for part in spec.split(",") if part.strip()]
        if not parts:
            continue
        capabilities = parts[1:] or ["default"]
        models.append({"name": parts[0], "capabilities": capabilities})
    if not models:
        raise ValidationError("add: at least one model slug is required")
    provider["models"] = models
    add_provider(args.config, provider)
    _print(
        {"ok": True, "action": "add", "provider": args.name, "models": [m["name"] for m in models]},
        args.human,
    )
    return 0


def _cmd_remove(args: argparse.Namespace) -> int:
    if args.model:
        remove_model(args.config, args.name, args.model)
        _print(
            {"ok": True, "action": "remove-model", "provider": args.name, "model": args.model},
            args.human,
        )
        return 0
    remove_provider(args.config, args.name)
    _print({"ok": True, "action": "remove", "provider": args.name}, args.human)
    return 0


def _cmd_enable(args: argparse.Namespace) -> int:
    set_model_enabled(args.config, args.provider, args.model, enabled=True)
    _print(
        {"ok": True, "action": "enable", "provider": args.provider, "model": args.model},
        args.human,
    )
    return 0


def _cmd_disable(args: argparse.Namespace) -> int:
    set_model_enabled(args.config, args.provider, args.model, enabled=False)
    _print(
        {"ok": True, "action": "disable", "provider": args.provider, "model": args.model},
        args.human,
    )
    return 0


def _cmd_context(args: argparse.Namespace) -> int:
    raw = str(args.tokens).strip().lower().replace("_", "")
    if raw in ("auto", "none", "null"):
        context_window: int | None = None
    else:
        try:
            context_window = int(raw)
        except ValueError:
            context_window = 0
        if context_window <= 0:
            print(
                f"tokens must be a positive integer or 'auto', got {args.tokens!r}",
                file=sys.stderr,
            )
            return 2
    set_model_context_window(args.config, args.provider, args.model, context_window)
    _print(
        {
            "ok": True,
            "action": "context",
            "provider": args.provider,
            "model": args.model,
            "context_window": context_window,
        },
        args.human,
    )
    return 0


def _collect_listings(
    providers: list[Provider],
    timeout: float,
    include_all: bool = False,
    env: Mapping[str, str] | None = None,
) -> tuple[dict[str, list[str]], dict[str, str]]:
    """Free model ids each provider currently lists, plus per-provider errors.

    An exec provider lists models by running its ``models_command``; an HTTP
    provider asks ``GET /models``. Both are filtered to free ids (ids marked
    free in their name, or every id with ``include_all`` for a wholly-free
    upstream). A provider that cannot list is reported, never guessed.
    """
    listings: dict[str, list[str]] = {}
    errors: dict[str, str] = {}
    for provider in providers:
        try:
            if provider.kind == KIND_EXEC:
                if not provider.models_command:
                    continue
                proc = subprocess.run(  # noqa: S603 - argv only, no shell
                    list(provider.models_command),
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                    check=False,
                    env=build_exec_env(provider, os.environ if env is None else env),
                )
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout).strip()[-300:]
                    errors[provider.name] = f"models_command exited {proc.returncode}: {detail}"
                    continue
                ids = parse_model_listing(proc.stdout)
            else:
                assert provider.base_url is not None
                ids = http_model_ids(
                    provider.base_url,
                    provider.resolve_key(os.environ if env is None else env),
                    timeout,
                )
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            errors[provider.name] = str(exc)[:300]
            continue
        listings[provider.name] = [
            model_id for model_id in ids if include_all or is_free_model(model_id)
        ]
    return listings, errors


def _cmd_sync_free(args: argparse.Namespace) -> int:
    config = Path(args.config)
    doc = read_doc(config)
    raw_providers = substitute_env(doc.get("providers") or [], os.environ)
    providers = parse_providers({"providers": raw_providers})
    if args.provider:
        wanted = set(args.provider)
        unknown = sorted(wanted - {provider.name for provider in providers})
        if unknown:
            raise ValidationError(f"unknown provider(s) {unknown}")
        providers = [provider for provider in providers if provider.name in wanted]

    listings, errors = _collect_listings(providers, args.timeout, include_all=args.all)
    patterns = doc.get("sync_ignore_models") or []
    if not isinstance(patterns, list) or any(
        not isinstance(pattern, str) or not pattern.strip() for pattern in patterns
    ):
        raise ValidationError("sync_ignore_models must be a list of non-empty strings")
    plans = plan_sync(providers, listings, [*patterns, *(args.ignore or [])])
    counts = {"added": 0, "disabled": 0}
    if args.write and plans:
        counts = apply_free_models(config, plans, disable_missing=args.disable_missing)
    add_total = sum(len(plan.add) for plan in plans)
    missing_total = sum(len(plan.missing) for plan in plans)
    ignored_total = sum(len(plan.ignored) for plan in plans)

    if not args.human:
        _print(
            {
                "config": str(config),
                "dry_run": not args.write,
                "providers": [
                    {
                        "provider": plan.provider,
                        "free_listed": len(listings[plan.provider]),
                        "add": list(plan.add),
                        "missing": list(plan.missing),
                        "disabled": list(plan.disabled),
                        "ignored": list(plan.ignored),
                    }
                    for plan in plans
                ],
                "errors": errors,
                "summary": {
                    "add": add_total,
                    "missing": missing_total,
                    "ignored": ignored_total,
                    **counts,
                },
            }
        )
        return 0

    for plan in plans:
        print(f"[{plan.provider}] {len(listings[plan.provider])} free listed")
        for name in plan.add:
            print(f"  + {name}")
        for name in plan.missing:
            print(f"  - {name} (missing)")
        for name in plan.disabled:
            print(f"  ~ {name} (missing, already disabled)")
        for name in plan.ignored:
            print(f"  ! {name} (ignored)")
    for name, reason in errors.items():
        print(f"[{name}] error: {reason}", file=sys.stderr)
    if not plans and not errors:
        print("no provider lists models (add models_command to an exec provider)")
    print(f"{add_total} to add, {missing_total} missing, {ignored_total} ignored")
    if args.write:
        print(f"written: {counts['added']} added, {counts['disabled']} disabled -> {config}")
    else:
        print("dry run: pass --write to apply")
    return 0


def _open_key_store(config: str) -> KeyStore:
    doc = read_doc(Path(config))
    auth = doc.get("auth")
    keys_file = auth.get("keys_file") if isinstance(auth, dict) else None
    if not keys_file:
        keys_file = os.environ.get("SWITCHBOARD_KEYS_FILE")
    if not keys_file or not isinstance(keys_file, str):
        raise ValidationError(
            "auth.keys_file is not set in the config (and SWITCHBOARD_KEYS_FILE is empty)"
        )
    return load_store(keys_file)


def _cmd_keys_issue(args: argparse.Namespace) -> int:
    store = _open_key_store(args.config)
    try:
        issued = store.issue(args.user, key_id=args.key_id)
    finally:
        store.close()
    if args.human:
        print(f"key_id:    {issued.key_id}")
        print(f"user_id:   {issued.user_id}")
        print(f"plaintext: {issued.plaintext}   (shown once, store it now)")
    else:
        _print(
            {
                "ok": True,
                "action": "issue",
                "key_id": issued.key_id,
                "user_id": issued.user_id,
                "plaintext": issued.plaintext,
            }
        )
    return 0


def _cmd_keys_list(args: argparse.Namespace) -> int:
    store = _open_key_store(args.config)
    try:
        rows = store.list_keys()
    finally:
        store.close()
    if args.human:
        for row in rows:
            state = "revoked" if row["revoked"] else "live"
            print(f"{row['key_id']:20s} {row['user_id']:20s} {state}")
        if not rows:
            print("no keys")
    else:
        _print(rows)
    return 0


def _cmd_keys_revoke(args: argparse.Namespace) -> int:
    store = _open_key_store(args.config)
    try:
        revoked = store.revoke(args.key_id)
    finally:
        store.close()
    _print({"ok": revoked, "action": "revoke", "key_id": args.key_id}, args.human)
    return 0


def main(argv: list[str] | None = None, *, fetch: FetchFn | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.cmd == "prices" and args.dry_run and not args.source:
        print("--dry-run only applies with --source", file=sys.stderr)
        return 2
    try:
        if args.cmd == "probe":
            from .probe import run_probe

            results = run_probe(
                config_path=Path(args.config),
                out_path=Path(args.out),
                timeout=args.timeout,
                limit=args.limit,
            )
            for line in summarize(results):
                print(line)
            dead = sum(1 for r in results if not r["alive"])
            print(f"{len(results) - dead}/{len(results)} alive -> {args.out}")
            return 0
        if args.cmd == "prices":
            return _cmd_prices(
                Path(args.probe),
                Path(args.sheet),
                audit=args.audit,
                source=args.source,
                dry_run=args.dry_run,
                fetch=fetch,
                fx_path=Path(args.fx),
            )
        if args.cmd == "capabilities":
            from .capabilities import run_capabilities

            results = run_capabilities(Path(args.probe), Path(args.out), dry_run=args.dry_run)
            for result in results:
                print(json.dumps(result, sort_keys=True))
            if args.dry_run:
                print(f"{len(results)} model probes planned (no files written)")
            else:
                print(f"{len(results)} model capabilities -> {args.out}")
            return 0
        if args.cmd == "serve":
            from .launcher import serve

            serve(args.config, host=args.host, port=args.port)
            return 0
        if args.cmd == "list":
            return _cmd_list(args)
        if args.cmd == "models":
            return _cmd_models(args)
        if args.cmd == "add":
            return _cmd_add(args)
        if args.cmd == "remove":
            return _cmd_remove(args)
        if args.cmd == "enable":
            return _cmd_enable(args)
        if args.cmd == "disable":
            return _cmd_disable(args)
        if args.cmd == "context":
            return _cmd_context(args)
        if args.cmd == "sync-free":
            return _cmd_sync_free(args)
        if args.cmd == "keys":
            if args.keys_cmd == "issue":
                return _cmd_keys_issue(args)
            if args.keys_cmd == "list":
                return _cmd_keys_list(args)
            return _cmd_keys_revoke(args)
    except (ValidationError, AuthKeyError) as error:
        print(str(error), file=sys.stderr)
        return 2
    build_parser().print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
