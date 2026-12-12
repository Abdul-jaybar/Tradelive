"""Technical Analyst: reads volume, order flow and momentum. Several variants with different
parameters compete inside the colony; the losers get replaced by mutated winners."""
from __future__ import annotations

import random

from ..market import TokenState
from ..models import Vote
from .base import Analyst, ramp

DEFAULT_GENOMES = {
    "tech_momentum": {"window": 30, "min_buyers": 8, "good_buy_ratio": 0.70, "max_pump": 1.2,
                      "flow_per_min": 4.0, "prog_lo": 0.05, "prog_hi": 0.65},
    "tech_early": {"window": 20, "min_buyers": 6, "good_buy_ratio": 0.65, "max_pump": 0.8,
                   "flow_per_min": 3.0, "prog_lo": 0.02, "prog_hi": 0.40},
    "tech_volume": {"window": 45, "min_buyers": 12, "good_buy_ratio": 0.62, "max_pump": 1.6,
                    "flow_per_min": 6.0, "prog_lo": 0.08, "prog_hi": 0.75},
}
BOUNDS = {"window": (10, 90), "min_buyers": (3, 30), "good_buy_ratio": (0.55, 0.9), "max_pump": (0.3, 3.0),
          "flow_per_min": (1.0, 15.0), "prog_lo": (0.0, 0.3), "prog_hi": (0.3, 0.9)}


def mutate(genome: dict, rng: random.Random, strength: float = 0.15) -> dict:
    g = dict(genome)
    for k, (lo, hi) in BOUNDS.items():
        v = g[k] * (1 + rng.uniform(-strength, strength))
        g[k] = max(lo, min(hi, v))
    g["window"] = int(round(g["window"]))
    g["min_buyers"] = int(round(g["min_buyers"]))
    return g


class TechnicalAnalyst(Analyst):
    role = "technicals"

    def __init__(self, colony, name: str, genome: dict):
        super().__init__(colony, name)
        self.genome = genome

    async def evaluate(self, st: TokenState) -> Vote:
        g, now = self.genome, self.now()
        w = g["window"]
        cur = st.flow(w, now)
        prev = st.flow(w, now, offset=w)
        reasons = []
        if cur["trades"] < 5:
            return Vote(self.name, -0.3, 0.4, reasons=["no activity in window"])

        tot = cur["buy_sol"] + cur["sell_sol"]
        buy_ratio = cur["buy_sol"] / tot if tot else 0.5
        pressure = (buy_ratio - 0.5) / (g["good_buy_ratio"] - 0.5)     # 1.0 at "good"
        pressure = max(-1.0, min(1.2, pressure))
        reasons.append(f"buy ratio {buy_ratio:.0%}")

        buyers = ramp(cur["unique_buyers"], g["min_buyers"] * 0.5, g["min_buyers"] * 1.5)
        growth = 0.0
        if prev["unique_buyers"]:
            growth = max(-1.0, min(1.0, cur["unique_buyers"] / prev["unique_buyers"] - 1))
        reasons.append(f"{cur['unique_buyers']} buyers ({growth:+.0%} vs prior)")

        flow_rate = cur["net_sol"] / (w / 60)
        flow = max(-1.0, min(1.0, flow_rate / g["flow_per_min"]))
        reasons.append(f"net flow {flow_rate:+.1f} SOL/min")

        chg = cur["last_price"] / cur["first_price"] - 1 if cur["first_price"] else 0
        if chg > g["max_pump"]:
            momentum = -0.8
            reasons.append(f"overextended +{chg:.0%}, would be chasing")
        elif chg < -0.15:
            momentum = -0.6
            reasons.append(f"falling {chg:.0%}")
        else:
            momentum = ramp(chg, -0.05, g["max_pump"] * 0.5)
        drawdown = 1 - st.price / st.peak_price if st.peak_price else 0
        if drawdown > 0.35:
            momentum -= 0.6
            reasons.append(f"{drawdown:.0%} below peak")

        prog = st.progress
        prog_ok = g["prog_lo"] <= prog <= g["prog_hi"]
        if not prog_ok:
            reasons.append(f"curve {prog:.0%} outside sweet spot")

        score = 0.30 * pressure + 0.20 * buyers + 0.15 * growth + 0.20 * flow + 0.15 * momentum
        if not prog_ok:
            score -= 0.3
        confidence = min(0.9, 0.3 + cur["trades"] / 60)
        return Vote(self.name, score, confidence, reasons=reasons)
