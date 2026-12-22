"""M1.2 — capability routing: requirements to a class, classes to ranked models.

Two pure steps, no I/O, no clock, no randomness (that is M1.3):

1. ``required_class`` maps a request's requirements onto exactly one capability
   class from :data:`switchboard.providers.CAPABILITY_CLASSES`.
2. ``select_models`` keeps the models whose declared capabilities are a
   **superset** of the required class — a vision model may serve a text request,
   it just usually loses on price — and ranks them by
   ``(cost tier, provider name, model name)``.

:func:`sort_by_mode` is the third, optional step: the server re-ranks the pool
by the configured ``routing_mode`` before choosing. ``cost`` keeps the
historical ranking; ``balanced`` preserves the cost tier and, within a tier,
prefers the model with the fastest observed latency. Both stay pure — latency
is an injected mapping, never a clock or RNG read here.

Fail closed, always. An unknown class, a missing class, a requirement that names
more than one class, or an unknown requirement key raises :class:`RoutingError`
naming the problem; nothing is guessed and nothing silently matches. A pool with
no model that satisfies the requirement returns an empty ranking — the caller
must treat that as "unroutable", never as "pick anything".
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from switchboard.providers import CAPABILITY_CLASSES, COST_TIERS, Model, Provider

DEFAULT_CLASS = "default"

# Routing modes understood by sort_by_mode. Anything else is a config bug and
# fails closed rather than silently degrading to a single behaviour.
MODES = ("cost", "balanced")

# The only requirement key routing understands. Anything else is a config bug,
# not a hint to be ignored.
CLASS_KEY = "class"

_TIER_ORDER = {tier: index for index, tier in enumerate(COST_TIERS)}


class RoutingError(ValueError):
    """A requirement cannot be mapped to a capability class, or is malformed."""


@dataclass(frozen=True)
class Candidate:
    """A model that satisfies the requirement, paired with its upstream."""

    provider: str
    cost_tier: str
    model: Model

    @property
    def name(self) -> str:
        return self.model.name


def _requirement_class(requirement: object) -> str:
    """The single class a requirement mapping names, or a closed failure."""
    if not isinstance(requirement, Mapping):
        raise RoutingError(f"requirement must be a mapping, got {type(requirement).__name__}")
    unknown = sorted(set(requirement) - {CLASS_KEY})
    if unknown:
        raise RoutingError(
            f"requirement: unknown key(s) {unknown}; only {CLASS_KEY!r} is understood"
        )
    if CLASS_KEY not in requirement:
        raise RoutingError(f"requirement: missing required key {CLASS_KEY!r}")
    raw = requirement[CLASS_KEY]
    if not isinstance(raw, str):
        raise RoutingError(f"requirement {CLASS_KEY!r}: must be a string, got {type(raw).__name__}")
    name = raw.strip()
    if not name:
        raise RoutingError(f"requirement {CLASS_KEY!r}: must name a capability class")
    if name not in CAPABILITY_CLASSES:
        raise RoutingError(
            f"requirement {CLASS_KEY!r}: unknown capability class {name!r}; "
            f"allowed: {sorted(CAPABILITY_CLASSES)}"
        )
    return name


def required_class(requirement: object) -> str:
    """The capability class a request's requirements map to.

    One requirement names exactly one class. A vision request and a long-context
    request are two requirements, and a request that cannot say which one it is
    fails closed rather than being served by an arbitrary class.
    """
    return _requirement_class(requirement)


def required_classes(requirements: Iterable[object]) -> frozenset[str]:
    """Every class named by a collection of requirements, validated as a whole.

    Duplicates collapse, so ``[{"class": "vision"}, {"class": "vision"}]`` is one
    requirement. The result is empty only for an empty collection, which the
    caller must reject: a request with no requirements is not routable.
    """
    classes: set[str] = set()
    for requirement in requirements:
        classes.add(_requirement_class(requirement))
    return frozenset(classes)


def _satisfies(model: Model, required: frozenset[str]) -> bool:
    return all(model.has(name) for name in required)


def rank_candidates(providers: Iterable[Provider], required: frozenset[str]) -> list[Candidate]:
    """Superset-filter a pool and order it by (tier, -rank, provider, model).

    Deterministic: within a cost tier the most capable model (highest
    ``rank``) comes first — so free-tier routing prefers capable models and a
    low-ranked specialist lands last within its tier. Equal ranks fall through
    to provider name, then model name, so two runs over the same pool return
    the same order.
    """
    candidates = [
        Candidate(provider=provider.name, cost_tier=provider.tier_of(model), model=model)
        for provider in providers
        for model in provider.models
        if model.enabled and _satisfies(model, required)
    ]
    return sorted(
        candidates,
        key=lambda candidate: (
            _TIER_ORDER[candidate.cost_tier],
            -candidate.model.rank,
            candidate.provider,
            candidate.model.name,
        ),
    )


def _observed_latency(
    latency: Mapping[tuple[str, str], float] | None,
    candidate: Candidate,
) -> float:
    """The candidate's observed p50 latency, or ``+inf`` when unmeasured.

    ``+inf`` sorts last within a tier: a model with no recorded latency never
    hides a faster measured one, and once its own latency arrives it competes
    on the same terms. Non-finite or missing keys are treated the same way.
    """
    if latency is None:
        return math.inf
    value = latency.get((candidate.provider, candidate.name))
    if value is None or not math.isfinite(value):
        return math.inf
    return value


def sort_by_mode(
    candidates: Iterable[Candidate],
    *,
    mode: str = "balanced",
    latency: Mapping[tuple[str, str], float] | None = None,
) -> list[Candidate]:
    """Re-rank candidates by the configured routing mode.

    ``cost`` ignores latency and returns the historical M1.2 ranking.
    ``balanced`` preserves the cost tier — a slow cheap model still beats a
    fast expensive one — but, within a tier, prefers the model with the
    fastest observed latency: the sort key is
    ``(tier, latency, -rank, provider, model)``. An unknown ``mode`` raises
    :class:`RoutingError`; it is never silently treated as another mode.
    """
    if mode not in MODES:
        raise RoutingError(f"unknown routing mode {mode!r}; allowed: {sorted(MODES)}")
    if mode == "cost":
        return sorted(
            candidates,
            key=lambda candidate: (
                _TIER_ORDER[candidate.cost_tier],
                -candidate.model.rank,
                candidate.provider,
                candidate.model.name,
            ),
        )
    return sorted(
        candidates,
        key=lambda candidate: (
            _TIER_ORDER[candidate.cost_tier],
            _observed_latency(latency, candidate),
            -candidate.model.rank,
            candidate.provider,
            candidate.model.name,
        ),
    )


def select_models(providers: Iterable[Provider], requirement: object) -> list[Candidate]:
    """Rank the models that satisfy one requirement, cheapest tier first.

    Returns ``[]`` when no model in the pool declares the required class: an
    empty ranking means "unroutable", and it is never padded with a model that
    does not qualify.
    """
    return rank_candidates(providers, frozenset({_requirement_class(requirement)}))


def select_models_for(
    providers: Iterable[Provider], requirements: Iterable[object]
) -> list[Candidate]:
    """Rank the models that satisfy every requirement at once.

    Fail closed on an empty requirement set: a request that asks for nothing
    must not be answered by an arbitrary model.
    """
    required = required_classes(requirements)
    if not required:
        raise RoutingError("requirements must name at least one capability class")
    return rank_candidates(providers, required)
