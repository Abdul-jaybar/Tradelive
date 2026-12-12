"""How the network develops: reputation-weighted consensus, shadow outcomes, and evolution."""
from __future__ import annotations

import math
from dataclasses import dataclass

from .models import Decision, Vote

REP_MIN, REP_MAX = 0.2, 3.0


class Council:
    def __init__(self, cfg):
        self.cfg = cfg
        self.reputation: dict[str, float] = {}

    def rep(self, name: str) -> float:
        return self.reputation.setdefault(name, 1.0)

    def decide(self, mint: str, votes: list[Vote], threshold: float, guardian: str) -> Decision:
        vetoes = [v for v in votes if v.veto]
        if vetoes:
            return Decision(mint, False, -1.0, threshold, votes,
                            f"vetoed by {', '.join(v.agent for v in vetoes)}: {vetoes[0].reasons[0]}")
        g = next((v for v in votes if v.agent == guardian), None)
        if g is None or g.confidence == 0:
            return Decision(mint, False, 0.0, threshold, votes, "scam detector is blind; never trade blind")
        alpha = [v for v in votes if v.agent != guardian]
        active = [v for v in alpha if v.confidence >= 0.3]
        if len(active) < self.cfg.min_quorum:
            return Decision(mint, False, 0.0, threshold, votes, f"no quorum ({len(active)}/{self.cfg.min_quorum})")
        # Alpha agents vote on upside, weighted by earned trust. The guardian never votes "buy";
        # its unease (negative score) is subtracted as a safety penalty.
        num = sum(self.rep(v.agent) * v.confidence * v.score for v in alpha)
        den = sum(self.rep(v.agent) * v.confidence for v in alpha)
        score = num / den if den else 0.0
        score -= 0.5 * max(0.0, -g.score)
        buy = score >= threshold
        return Decision(mint, buy, score, threshold, votes,
                        f"consensus {score:+.2f} {'>=' if buy else '<'} threshold {threshold:.2f}")

    def prune(self, alive: set[str]) -> None:
        self.reputation = {k: v for k, v in self.reputation.items() if k in alive}

    def _nudge(self, agent: str, alignment: float, lr: float) -> None:
        r = self.rep(agent) * math.exp(lr * alignment)
        self.reputation[agent] = max(REP_MIN, min(REP_MAX, r))

    def _compete(self, alignments: dict[str, float], lr: float) -> None:
        """Reputation is relative: agents are graded against the colony's average call,
        so trust flows to whoever is *more* right, not to everyone when the market is easy."""
        if len(alignments) < 2:
            return
        mean = sum(alignments.values()) / len(alignments)
        for agent, a in alignments.items():
            self._nudge(agent, a - mean, lr)

    def learn_shadow(self, votes: list[Vote], ret: float) -> None:
        """Grade every judged token (bought or not) by what it actually did afterwards."""
        outcome = max(-1.0, min(1.0, ret))
        self._compete({v.agent: v.confidence * (-1.0 if v.veto else v.score) * outcome
                       for v in votes if v.confidence > 0}, self.cfg.reputation_lr)

    def learn_trade(self, voters: dict[str, float], ret: float) -> None:
        outcome = max(-1.0, min(1.0, ret * 2))
        self._compete({a: sc * outcome for a, sc in voters.items()}, self.cfg.reputation_lr * 2)


@dataclass
class ShadowEntry:
    due: float
    mint: str
    price: float
    votes: list[Vote]
    bought: bool


class ShadowBook:
    """Tracks every judged token (bought or not) and grades the judgement after a horizon."""

    def __init__(self):
        self.pending: list[ShadowEntry] = []
        self.reviews = 0

    def add(self, e: ShadowEntry) -> None:
        self.pending.append(e)

    def due(self, now: float) -> list[ShadowEntry]:
        ready = [e for e in self.pending if e.due <= now]
        self.pending = [e for e in self.pending if e.due > now]
        self.reviews += len(ready)
        return ready
