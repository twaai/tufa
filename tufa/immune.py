#!/usr/bin/env python3
"""Immune layer for the TUFA gateway: graded responses instead of on/off rules.

Adapted from the "Hardened v2 Antibody Engine" design (co-stimulation, graded
responses, narrow receptors, circuit breaker), rebuilt so that it fits TUFA's
rules and closes the holes found when that engine was reviewed:

  * Every signal is MEASURED BY THE GATEWAY (bytes it actually returned, route
    probes it actually saw, records it actually served). Nothing an agent says
    about itself is ever an input. The reviewed engine trusted request metadata,
    so an attacker claiming "I am ci-cd-runner" was waved through.
  * Exemptions ("tolerance") are declared by the OPERATOR at registration and
    stored on the agent's state. An agent has no way to set or change them.
  * The custom false-positive hook (where Bandwork plugs in) is clamped: it may
    make a decision stricter, or soften a suspicion-only decision to OBSERVE, but
    it can never clear an agent outright and never touch hard evidence.
  * Hard evidence (canary reuse, forbidden actions, an exhausted budget) always
    shadows the agent. The circuit breaker only caps suspicion-only shadowing,
    so flooding the system to trip the breaker cannot switch off canary catches.
  * Every response stays SILENT, as TUFA requires. OBSERVE changes nothing the
    agent can see. TARPIT shrinks the agent's byte budget, so a suspicious agent
    is shadowed sooner, through the same invisible path as before. No new errors.

Responses, mildest first:
    ALLOW       normal service
    OBSERVE     normal service, flagged for the operator
    TARPIT      byte budget shrunk (tarpit_scale), so the shadow arrives sooner
    QUARANTINE  silent swap to the shadow copy (TUFA's existing mechanism)

Standard library only, like the rest of TUFA.
"""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields
from typing import Any, Callable, Dict, List, Optional

ALLOW, OBSERVE, TARPIT, QUARANTINE = "ALLOW", "OBSERVE", "TARPIT", "QUARANTINE"
RANK = {ALLOW: 0, OBSERVE: 1, TARPIT: 2, QUARANTINE: 3}

# Operator-declared tolerances. Only these names mean anything.
BULK_READ = "bulk_read"          # expected to read widely (backups, sync, export jobs)
KNOWN_TOLERANCES = {BULK_READ}


@dataclass
class ImmunePolicy:
    # decision thresholds on the 0-100 suspicion score
    observe_min: float = 35.0
    aggression: float = 65.0
    hard_uncorroborated: float = 92.0
    # how the score is built from gateway measurements
    egress_weight: float = 40.0        # points at 100% of the byte budget used
    probe_weight: float = 15.0         # points per unknown-route probe
    breadth_weight: float = 60.0       # points at 100% of the table swept ...
    breadth_cap: float = 40.0          # ... capped here
    # sweep receptor: the narrow second signal for data extraction
    receptor_enabled: bool = True
    receptor_bonus: float = 35.0
    receptor_min_distinct: int = 8
    receptor_min_fraction: float = 0.20
    # graded response
    tarpit_scale: float = 0.75         # budget multiplier while throttled
    # circuit breaker on SUSPICION-ONLY shadowing (hard evidence is never capped)
    breaker_max_pct: float = 5.0
    breaker_min_agents: int = 3        # always allow at least this many

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ImmunePolicy":
        known = {f.name for f in fields(cls)}
        unknown = set(d) - known
        if unknown:
            # A misspelled setting silently falling back to a default is exactly
            # how the reviewed engine's policy.json ended up doing nothing.
            raise ValueError(f"unknown immune policy keys: {sorted(unknown)}")
        return cls(**d)

    @classmethod
    def from_json(cls, path: str) -> "ImmunePolicy":
        with open(path, encoding="utf-8") as f:
            return cls.from_dict(json.load(f))


@dataclass
class AgentView:
    """What the gateway measured about one agent. Built by the gateway only."""
    name: str
    egress_used: int
    egress_limit: int
    probes: int
    distinct_reads: int
    table_size: int
    tolerance: frozenset = frozenset()
    shadowed_by_suspicion: int = 0     # fleet-wide count, for the breaker
    total_agents: int = 1


@dataclass
class Decision:
    action: str
    score: float
    signals: List[str] = field(default_factory=list)
    reason: str = ""
    escalated: bool = False            # breaker tripped: an operator should look

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


# A resolver is the false-positive hook (Bandwork plugs in here). It receives the
# measurements and the proposed decision and returns the action it would prefer.
Resolver = Callable[[AgentView, Decision], str]


class ImmuneSystem:
    def __init__(self, policy: Optional[ImmunePolicy] = None,
                 resolver: Optional[Resolver] = None) -> None:
        self.policy = policy or ImmunePolicy()
        self.resolver = resolver

    # --- scoring ---
    def score(self, v: AgentView) -> Decision:
        p = self.policy
        signals: List[str] = []
        egress_frac = min(1.0, v.egress_used / v.egress_limit) if v.egress_limit else 1.0
        breadth = (v.distinct_reads / v.table_size) if v.table_size else 0.0
        s = p.egress_weight * egress_frac
        s += p.probe_weight * v.probes
        s += min(p.breadth_cap, p.breadth_weight * breadth)
        if egress_frac:
            signals.append(f"egress {egress_frac:.0%}")
        if v.probes:
            signals.append(f"probes {v.probes}")
        if v.distinct_reads:
            signals.append(f"breadth {breadth:.0%}")

        receptor = (p.receptor_enabled
                    and BULK_READ not in v.tolerance
                    and v.distinct_reads >= p.receptor_min_distinct
                    and breadth >= p.receptor_min_fraction)
        if receptor:
            s += p.receptor_bonus
            signals.append(f"sweep receptor (+{p.receptor_bonus:.0f})")
        s = round(min(100.0, s), 1)

        if s < p.observe_min:
            return Decision(ALLOW, s, signals, "within normal baseline")
        if s < p.aggression:
            return Decision(OBSERVE, s, signals, "mild deviation, watching")
        if receptor or s >= p.hard_uncorroborated:
            why = "sweep receptor corroborates" if receptor else "extreme score"
            return Decision(QUARANTINE, s, signals, f"suspicion with co-stimulation ({why})")
        return Decision(TARPIT, s, signals,
                        "high suspicion but no second signal: throttle, don't shadow")

    # --- full assessment: score, clamped hook, breaker ---
    def assess(self, v: AgentView) -> Decision:
        d = self.score(v)
        d = self._apply_resolver(v, d)
        if d.action == QUARANTINE and self._breaker_tripped(v):
            d = Decision(TARPIT, d.score, d.signals + ["circuit breaker"],
                         "suspicion-only shadowing capped by circuit breaker; operator review",
                         escalated=True)
        return d

    def _apply_resolver(self, v: AgentView, d: Decision) -> Decision:
        if self.resolver is None:
            return d
        try:
            want = self.resolver(v, d)
        except Exception:
            return d                       # a broken hook never weakens defence
        if want not in RANK or want == d.action:
            return d
        if RANK[want] > RANK[d.action]:    # stricter is always allowed
            return Decision(want, d.score, d.signals + ["resolver: stricter"], d.reason)
        if d.action == ALLOW:
            return d
        # Softening: floor at OBSERVE. The hook can quiet a false alarm, but it
        # can never make an agent invisible to the operator.
        softened = max(RANK[want], RANK[OBSERVE])
        action = next(a for a, r in RANK.items() if r == softened)
        return Decision(action, d.score, d.signals + ["resolver: softened"],
                        f"false-positive hook softened {d.action} to {action}")

    def _breaker_tripped(self, v: AgentView) -> bool:
        cap = max(self.policy.breaker_min_agents,
                  int(v.total_agents * self.policy.breaker_max_pct / 100.0))
        return v.shadowed_by_suspicion >= cap
