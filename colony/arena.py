"""Strategy Arena: how the swarm develops strategies that actually work.

Several strategy genomes trade *virtual* SOL on exactly the same live decisions and prices as
the real colony. Every round they are ranked by risk-adjusted fitness (return minus a heavy
drawdown penalty, since losses kill the colony). The losers die and are replaced by
mutations of the winners. A champion that beats the live strategy consistently, across
several rounds, is promoted to control the real treasury.
"""
from __future__ import annotations

import logging
import random
from dataclasses import asdict, dataclass, field

from .agents.position_manager import ExitParams, exit_decision
from .models import curve_buy_tokens, curve_sell_sol

log = logging.getLogger("arena")

BOUNDS = {
    "threshold": (0.20, 0.80),
    "stop_loss": (0.06, 0.30),
    "tp1": (0.08, 0.80),
    "tp1_frac": (0.30, 1.00),
    "tp2": (0.15, 2.00),
    "trailing": (0.05, 0.30),
    "max_hold": (60, 1200),
    "size_pct": (0.02, 0.10),
}


@dataclass
class Genome:
    threshold: float
    stop_loss: float
    tp1: float
    tp1_frac: float
    tp2: float
    trailing: float
    max_hold: float
    size_pct: float

    @classmethod
    def from_config(cls, cfg) -> "Genome":
        lv = cfg.take_profit_levels or [(0.25, 1.0)]
        tp2 = lv[1][0] if len(lv) > 1 else lv[0][0] * 2
        return cls(cfg.entry_threshold, cfg.stop_loss_pct, lv[0][0], lv[0][1], tp2,
                   cfg.trailing_stop_pct, cfg.max_hold_seconds, cfg.max_position_pct * 0.5)

    def clamp(self) -> "Genome":
        for k, (lo, hi) in BOUNDS.items():
            setattr(self, k, max(lo, min(hi, getattr(self, k))))
        self.tp2 = max(self.tp2, self.tp1 * 1.3)
        return self

    def mutate(self, rng: random.Random, strength: float = 0.2) -> "Genome":
        g = Genome(**asdict(self))
        for k in BOUNDS:
            if rng.random() < 0.6:
                setattr(g, k, getattr(g, k) * (1 + rng.uniform(-strength, strength)))
        return g.clamp()

    def exit_params(self, cfg) -> ExitParams:
        tps = [(self.tp1, self.tp1_frac)]
        if self.tp1_frac < 0.999:
            tps.append((self.tp2, 1.0 - self.tp1_frac))
        return ExitParams(self.stop_loss, tps, self.trailing, True, self.max_hold, cfg.stale_seconds)

    def take_profits_str(self) -> str:
        f1 = round(self.tp1_frac, 3)
        s = f"{self.tp1:.3f}:{f1:.3f}"
        if f1 < 0.999:
            s += f",{self.tp2:.3f}:{1 - f1:.3f}"
        return s


@dataclass
class VPos:
    tokens: float
    initial: float
    cost: float
    entry: float
    peak: float
    opened: float
    tp_hits: int = 0
    proceeds: float = 0.0


@dataclass
class Strategy:
    name: str
    genome: Genome
    cash: float = 1.0
    positions: dict = field(default_factory=dict)
    peak_equity: float = 1.0
    max_dd: float = 0.0
    trades: int = 0
    wins: int = 0
    rounds: int = 0
    fitness_ema: float | None = None
    live: bool = False

    def reset_round(self) -> None:
        self.cash, self.positions, self.peak_equity, self.max_dd = 1.0, {}, 1.0, 0.0
        self.trades = self.wins = 0


class Arena:
    def __init__(self, colony, seed: int = 0):
        self.colony = colony
        self.cfg = colony.cfg
        self.rng = random.Random(seed + 1337)
        self.round_started = 0.0
        self.born = 0
        live = Strategy("live", Genome.from_config(self.cfg), live=True)
        self.strategies = [live] + [self._spawn(live.genome, 0.35) for _ in range(max(0, self.cfg.arena_size - 1))]
        self.promotions = 0

    def _spawn(self, parent: Genome, strength: float = 0.2) -> Strategy:
        self.born += 1
        return Strategy(f"s{self.born}", parent.mutate(self.rng, strength))

    @property
    def live(self) -> Strategy:
        return next(s for s in self.strategies if s.live)

    # ---- virtual trading ------------------------------------------------------------
    def _equity(self, s: Strategy) -> float:
        eq = s.cash
        for mint, p in s.positions.items():
            st = self.colony.market.tokens.get(mint)
            if st:
                eq += curve_sell_sol(st.v_sol, st.v_tokens, p.tokens) * (1 - self.cfg.fee_pct)
        return eq

    def on_decision(self, st, score: float, vetoed: bool) -> None:
        if vetoed or st.real_sol <= 0:
            return
        cfg, now = self.cfg, self.colony.clock.now()
        for s in self.strategies:
            g = s.genome
            if score < g.threshold or st.mint in s.positions or len(s.positions) >= cfg.max_open_positions:
                continue
            size = min(self._equity(s) * g.size_pct, st.real_sol * cfg.max_curve_impact_pct, s.cash - 0.01)
            if size < cfg.min_position_sol * 0.5:
                continue
            fee = size * cfg.fee_pct
            tokens = curve_buy_tokens(st.v_sol, st.v_tokens, size - fee) * (1 - cfg.paper_slippage_pct)
            cost = size + cfg.priority_fee_sol
            s.cash -= cost
            s.positions[st.mint] = VPos(tokens, tokens, cost, st.price, st.price, now)

    def tick(self) -> None:
        cfg, now, market = self.cfg, self.colony.clock.now(), self.colony.market
        for s in self.strategies:
            params = s.genome.exit_params(cfg)
            for mint in list(s.positions):
                p = s.positions[mint]
                st = market.tokens.get(mint)
                if st is None:
                    self._close(s, mint, 0.0)
                    continue
                p.peak = max(p.peak, st.price)
                d = exit_decision(params, st.price, p.entry, p.peak, p.tp_hits, p.tokens, p.initial,
                                  now - p.opened, now - st.last_trade_ts, st.complete)
                if d is None:
                    continue
                frac, _, is_tp = d
                if is_tp:
                    p.tp_hits += 1
                sell = p.tokens * frac
                gross = curve_sell_sol(st.v_sol, st.v_tokens, sell) * (1 - cfg.paper_slippage_pct)
                proceeds = max(0.0, gross * (1 - cfg.fee_pct) - cfg.priority_fee_sol)
                p.tokens -= sell
                p.proceeds += proceeds
                s.cash += proceeds
                if p.tokens <= 1e-9 or frac >= 0.999:
                    self._close(s, mint, 0.0)
            eq = self._equity(s)
            s.peak_equity = max(s.peak_equity, eq)
            s.max_dd = max(s.max_dd, 1 - eq / s.peak_equity)
        if not self.round_started:
            self.round_started = now
        elif now - self.round_started >= cfg.arena_round_seconds:
            self.tournament(now)

    def _close(self, s: Strategy, mint: str, extra: float) -> None:
        p = s.positions.pop(mint)
        s.cash += extra
        s.trades += 1
        if p.proceeds + extra > p.cost:
            s.wins += 1

    # ---- evolution --------------------------------------------------------------------
    def fitness(self, s: Strategy) -> float:
        ret = self._equity(s) - 1.0
        return ret - 2.0 * s.max_dd           # drawdown hurts twice as much as profit helps

    def leaderboard(self) -> list[tuple[Strategy, float]]:
        return sorted(((s, self.fitness(s)) for s in self.strategies), key=lambda x: -x[1])

    def tournament(self, now: float) -> None:
        cfg = self.cfg
        for s in self.strategies:
            for mint in list(s.positions):            # mark open positions to market
                st = self.colony.market.tokens.get(mint)
                p = s.positions[mint]
                val = curve_sell_sol(st.v_sol, st.v_tokens, p.tokens) * (1 - cfg.fee_pct) if st else 0.0
                p.proceeds += val
                p.tokens = 0
                self._close(s, mint, val)
            f = self.fitness(s) if s.trades >= cfg.arena_min_trades else min(0.0, self.fitness(s))
            s.fitness_ema = f if s.fitness_ema is None else 0.5 * s.fitness_ema + 0.5 * f
            s.rounds += 1

        ranked = sorted(self.strategies, key=lambda s: -(s.fitness_ema or 0))
        champ, live = ranked[0], self.live
        promoted = None
        if (cfg.arena_auto_promote and champ is not live and champ.rounds >= 2
                and (champ.fitness_ema or 0) > (live.fitness_ema or 0) + cfg.arena_promote_margin
                and (champ.fitness_ema or 0) > 0):
            promoted = champ
            self.promote(champ)

        # natural selection: bottom quarter dies, replaced by mutants of the top half
        n_kill = max(1, len(ranked) // 4)
        survivors = [s for s in ranked if s.live][:1] + [s for s in ranked if not s.live]
        doomed = [s for s in reversed(ranked) if not s.live][:n_kill]
        parents = [s for s in ranked[: max(2, len(ranked) // 2)]]
        for d in doomed:
            survivors.remove(d)
            survivors.append(self._spawn(self.rng.choice(parents).genome))
        self.strategies = survivors
        msg = (f"arena round done: champion {champ.name} (fitness {champ.fitness_ema:+.3f}), "
               f"live {live.fitness_ema:+.3f}; {len(doomed)} strategies died, {len(doomed)} born")
        if promoted:
            msg += f"; PROMOTED {promoted.name} to live"
        log.info(msg)
        self.colony.notify("🏟 " + msg)
        for s in self.strategies:
            s.reset_round()
        self.round_started = now

    def promote(self, s: Strategy) -> None:
        """Hand the real treasury's strategy to the champion (within safety bounds)."""
        cfg, g = self.cfg, s.genome
        old = {k: getattr(cfg, k) for k in ("entry_threshold", "stop_loss_pct", "take_profits",
                                            "trailing_stop_pct", "max_hold_seconds")}
        try:
            cfg.entry_threshold = round(g.threshold, 3)
            cfg.stop_loss_pct = round(g.stop_loss, 3)
            cfg.take_profits = g.take_profits_str()
            cfg.trailing_stop_pct = round(g.trailing, 3)
            cfg.max_hold_seconds = int(g.max_hold)
            cfg.validate()
            self.colony.overrides.update({k: getattr(cfg, k) for k in old})
        except ValueError as e:
            for k, v in old.items():
                setattr(cfg, k, v)
            log.warning("promotion of %s rejected: %s", s.name, e)
            return
        self.live.live = False
        s.live = True
        self.promotions += 1
        log.info("PROMOTED %s: %s", s.name, asdict(g))

    def state(self) -> dict:
        return {"born": self.born, "promotions": self.promotions,
                "strategies": [{"name": s.name, "genome": asdict(s.genome), "rounds": s.rounds,
                                "fitness_ema": s.fitness_ema, "live": s.live} for s in self.strategies]}

    def load(self, data: dict) -> None:
        if not data.get("strategies"):
            return
        self.born, self.promotions = data.get("born", 0), data.get("promotions", 0)
        self.strategies = [Strategy(d["name"], Genome(**d["genome"]), rounds=d["rounds"],
                                    fitness_ema=d["fitness_ema"], live=d["live"]) for d in data["strategies"]]
        if not any(s.live for s in self.strategies):
            self.strategies[0].live = True
        # the live strategy always mirrors the real config
        self.live.genome = Genome.from_config(self.cfg)
