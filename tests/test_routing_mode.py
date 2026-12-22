"""Chunk B — cost/speed-aware routing: routing_mode + latency tiebreak.

``sort_by_mode`` re-ranks the M1.2 capability ranking by the configured mode
without ever leaving a cost tier. Deterministic: latency is an injected p50
mapping, never a clock or RNG. An empty mapping reproduces the historical cost
ranking exactly, so the ``balanced`` default is backward compatible with the
pool order ``select_models`` already produced.
"""

from __future__ import annotations

import random
from collections import deque
from collections.abc import Mapping

import pytest

from switchboard.config import load_config
from switchboard.providers import Model, Provider, ValidationError
from switchboard.routing import Candidate, RoutingError, rank_candidates, sort_by_mode


def _provider(
    name: str,
    tier: str,
    models: list[tuple[str, frozenset[str], int]],
) -> Provider:
    return Provider(
        name=name,
        kind="remote",
        base_url=f"https://{name}.example/v1",
        models=tuple(Model(model_name, caps, rank=rank) for model_name, caps, rank in models),
        cost_tier=tier,
    )


# Two free models on one provider (capable-but-slow vs fast specialist), a
# second fast free model, and a fast premium model. Cost order puts the
# highest-capability free model first and never lets premium beat free.
POOL = [
    _provider(
        "alpha-free",
        "free",
        [
            ("slow-capable", frozenset({"text"}), 8),
            ("fast-specialist", frozenset({"text"}), 2),
        ],
    ),
    _provider("bravo", "free", [("free-fast", frozenset({"text"}), 1)]),
    _provider("premium", "premium", [("premium-flash", frozenset({"text"}), 5)]),
]

SLOW_MEASURED: Mapping[tuple[str, str], float] = {
    ("alpha-free", "fast-specialist"): 300.0,
    ("bravo", "free-fast"): 400.0,
    ("alpha-free", "slow-capable"): 1500.0,
}


def _candidates() -> list[Candidate]:
    return rank_candidates(POOL, frozenset({"text"}))


def _names(candidates: list[Candidate]) -> list[str]:
    return [candidate.name for candidate in candidates]


def test_balanced_prefers_fastest_within_tier() -> None:
    ranked = _candidates()
    # Without telemetry, balanced == cost order: most capable free model first.
    assert _names(sort_by_mode(ranked, mode="balanced")) == [
        "slow-capable",
        "fast-specialist",
        "free-fast",
        "premium-flash",
    ]
    with_latency = sort_by_mode(ranked, mode="balanced", latency=SLOW_MEASURED)
    # Same tier, re-ranked by observed speed; the unmeasured premium model
    # stays in its own (more expensive) tier and sorts last.
    assert _names(with_latency) == [
        "fast-specialist",
        "free-fast",
        "slow-capable",
        "premium-flash",
    ]


def test_balanced_never_leaves_the_cost_tier() -> None:
    """A slow free model still beats a fast premium model: tier dominates."""
    ranked = _candidates()
    latency = {("alpha-free", "slow-capable"): 9999.0, ("premium", "premium-flash"): 1.0}
    names = _names(sort_by_mode(ranked, mode="balanced", latency=latency))
    assert names[0] == "slow-capable"
    assert names.index("slow-capable") < names.index("premium-flash")


def test_measured_models_precede_unmeasured_within_tier() -> None:
    """Within a tier, measured models sort by latency first; the unmeasured
    rest follow in capability order (cold data never crowds out fresh data)."""
    pool = [
        _provider(
            "nim",
            "free",
            [
                ("measured-slow", frozenset({"text"}), 8),
                ("measured-fast", frozenset({"text"}), 1),
                ("cold-capable", frozenset({"text"}), 7),
                ("cold-weak", frozenset({"text"}), 3),
            ],
        )
    ]
    ranked = rank_candidates(pool, frozenset({"text"}))
    latency = {("nim", "measured-slow"): 500.0, ("nim", "measured-fast"): 100.0}
    assert _names(sort_by_mode(ranked, mode="balanced", latency=latency)) == [
        "measured-fast",
        "measured-slow",
        "cold-capable",
        "cold-weak",
    ]


def test_non_finite_latency_counts_as_unmeasured() -> None:
    ranked = _candidates()
    latency = {
        ("alpha-free", "fast-specialist"): 300.0,
        ("bravo", "free-fast"): float("inf"),
    }
    names = _names(sort_by_mode(ranked, mode="balanced", latency=latency))
    assert names == ["fast-specialist", "slow-capable", "free-fast", "premium-flash"]


def test_cost_mode_ignores_latency() -> None:
    ranked = _candidates()
    names = _names(sort_by_mode(ranked, mode="cost", latency=SLOW_MEASURED))
    assert names == ["slow-capable", "fast-specialist", "free-fast", "premium-flash"]


def test_empty_latency_matches_cost_order() -> None:
    ranked = _candidates()
    assert _names(sort_by_mode(ranked, mode="balanced")) == _names(
        sort_by_mode(ranked, mode="cost")
    )
    assert _names(sort_by_mode(ranked, mode="balanced", latency={})) == _names(
        sort_by_mode(ranked, mode="cost")
    )


def test_unknown_mode_fails_closed() -> None:
    with pytest.raises(RoutingError, match="routing mode"):
        sort_by_mode(_candidates(), mode="speed")


# --- config loading ----------------------------------------------------------


def _write_config(tmp_path, raw: object):
    import yaml

    path = tmp_path / "switchboard.yaml"
    path.write_text(yaml.safe_dump(raw))
    return path


AUTH_ENV = {"SWITCHBOARD_AUTH_TOKEN": "test-token"}
VALID = {
    "providers": [
        {
            "name": "local",
            "kind": "local",
            "base_url": "http://localhost:11434/v1",
            "models": [{"name": "model-a", "capabilities": ["text"]}],
            "cost_tier": "free",
        }
    ],
    "auth": {"mode": "single"},
    "spend_caps": {"ceiling_usd": 3.0, "window_s": 3600},
}


def _load(tmp_path, raw):
    return load_config(_write_config(tmp_path, raw), env=AUTH_ENV)


def test_routing_mode_defaults_to_balanced(tmp_path) -> None:
    config = _load(tmp_path, VALID)
    assert config.routing_mode == "balanced"


@pytest.mark.parametrize("mode", ["balanced", "cost"])
def test_routing_mode_modes_load(tmp_path, mode) -> None:
    config = _load(tmp_path, {**VALID, "routing_mode": mode})
    assert config.routing_mode == mode


def test_unknown_routing_mode_fails_closed(tmp_path) -> None:
    with pytest.raises(ValidationError, match="routing_mode must be one of"):
        _load(tmp_path, {**VALID, "routing_mode": "speed"})


# --- selection wiring --------------------------------------------------------


def test_select_candidate_prefers_fastest_within_tier() -> None:
    from switchboard.server import LATENCY_MIN_SAMPLES, ProxyConfig, _select_candidate

    pool = [
        _provider(
            "nim",
            "free",
            [("slow-cap", frozenset({"text"}), 8), ("fast-spec", frozenset({"text"}), 2)],
        )
    ]
    config = ProxyConfig(
        providers=pool,
        sheet={},
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        rng=random.Random(0),
        env={"SWITCHBOARD_AUTH_TOKEN": "t"},
        timeout_s=10.0,
        rotation_enabled=False,
    )
    config.latency_windows = {
        "nim/slow-cap": deque([900.0] * LATENCY_MIN_SAMPLES, maxlen=100),
        "nim/fast-spec": deque([100.0] * LATENCY_MIN_SAMPLES, maxlen=100),
    }
    payload = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    assert _select_candidate(config, payload).model.name == "fast-spec"


def test_select_candidate_ignores_underpowered_latency_samples() -> None:
    """Fewer than LATENCY_MIN_SAMPLES cannot move the ranking: jitter must
    never flip the order over a single lucky/unlucky attempt."""
    from switchboard.server import LATENCY_MIN_SAMPLES, ProxyConfig, _select_candidate

    pool = [
        _provider(
            "nim",
            "free",
            [("slow-cap", frozenset({"text"}), 8), ("fast-spec", frozenset({"text"}), 2)],
        )
    ]
    config = ProxyConfig(
        providers=pool,
        sheet={},
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        rng=random.Random(0),
        env={"SWITCHBOARD_AUTH_TOKEN": "t"},
        timeout_s=10.0,
        rotation_enabled=False,
    )
    warmed = [100.0] * LATENCY_MIN_SAMPLES
    config.latency_windows = {
        "nim/slow-cap": deque(warmed, maxlen=100),
        # One super-fast measurement is still not enough to be trusted.
        "nim/fast-spec": deque([5.0], maxlen=100),
    }
    payload = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    assert _select_candidate(config, payload).model.name == "slow-cap"


def test_select_candidate_cost_mode_ignores_latency() -> None:
    from switchboard.server import LATENCY_MIN_SAMPLES, ProxyConfig, _select_candidate

    pool = [
        _provider(
            "nim",
            "free",
            [("slow-cap", frozenset({"text"}), 8), ("fast-spec", frozenset({"text"}), 2)],
        )
    ]
    config = ProxyConfig(
        providers=pool,
        sheet={},
        ceiling_usd=10.0,
        window_s=3600.0,
        now=lambda: 1000.0,
        rng=random.Random(0),
        env={"SWITCHBOARD_AUTH_TOKEN": "t"},
        timeout_s=10.0,
        routing_mode="cost",
        rotation_enabled=False,
    )
    config.latency_windows = {
        "nim/slow-cap": deque([900.0] * LATENCY_MIN_SAMPLES, maxlen=100),
        "nim/fast-spec": deque([100.0] * LATENCY_MIN_SAMPLES, maxlen=100),
    }
    payload = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
    assert _select_candidate(config, payload).model.name == "slow-cap"
