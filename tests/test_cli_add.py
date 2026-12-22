"""CLI `add` model-spec parsing.

One `--models` flag is one model: `name[,capability,...]`. Repeat the flag to
add more models. Regression: the spec used to be split on `,` twice, so
`--models gpt-4o,text,vision` created three models instead of one model with
two capabilities.
"""

from __future__ import annotations

from pathlib import Path

import yaml

from switchboard.cli import main


def _add(tmp_path: Path, *models: str) -> int:
    cfg = tmp_path / "switchboard.yaml"
    if not cfg.exists():
        cfg.write_text("providers: []\n")
    argv = ["add", "demo", "--base-url", "https://api.example.com/v1"]
    for spec in models:
        argv += ["--models", spec]
    return main([*argv, "--config", str(cfg)])


def _models(tmp_path: Path) -> list[dict[str, object]]:
    doc = yaml.safe_load((tmp_path / "switchboard.yaml").read_text())
    return doc["providers"][0]["models"]


def test_add_single_model_with_capabilities(tmp_path: Path) -> None:
    assert _add(tmp_path, "gpt-4o,text,vision") == 0
    models = _models(tmp_path)
    assert [m["name"] for m in models] == ["gpt-4o"]
    assert models[0]["capabilities"] == ["text", "vision"]


def test_add_repeated_models_flag(tmp_path: Path) -> None:
    assert _add(tmp_path, "gpt-4o,text", "embed-1") == 0
    models = _models(tmp_path)
    assert [m["name"] for m in models] == ["gpt-4o", "embed-1"]
    assert models[1]["capabilities"] == ["default"]


def test_add_exec_output_flags(tmp_path: Path) -> None:
    cfg = tmp_path / "switchboard.yaml"
    cfg.write_text("providers: []\n")
    argv = [
        "add",
        "cli",
        "--kind",
        "exec",
        "--command",
        "cline -p {prompt}",
        "--output",
        "ndjson",
        "--thinking",
        "error",
        "--answer-delimiter",
        "FINAL:",
        "--strip-pattern",
        "^banner",
        "--env-allowlist",
        "CLI_API_KEY",
        "--models",
        "cline-default,text",
        "--config",
        str(cfg),
    ]
    assert main(argv) == 0
    provider = yaml.safe_load(cfg.read_text())["providers"][0]
    assert provider["output"] == "ndjson"
    assert provider["thinking"] == "error"
    assert provider["answer_delimiter"] == "FINAL:"
    assert provider["strip_patterns"] == ["^banner"]
    assert provider["env_allowlist"] == ["CLI_API_KEY"]
