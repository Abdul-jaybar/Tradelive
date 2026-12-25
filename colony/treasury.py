"""The colony's shared life force. One pot of SOL; if it falls to the death floor, everyone dies."""
from __future__ import annotations

import time

from .models import Position, curve_sell_sol


class Treasury:
    def __init__(self, cfg):
        self.cfg = cfg
        self.cash = cfg.starting_capital_sol
        self.positions: dict[str, Position] = {}
        self.reserved = 0.0
        self.realized_pnl = 0.0
        self.fees_paid = 0.0
        self.data_cost = 0.0
        self.peak_equity = cfg.starting_capital_sol
        self.day_key = ""
        self.day_start_equity = cfg.starting_capital_sol
        self.consecutive_losses = 0
        self.cooldown_until = 0.0
        self.halted_until = 0.0
        self.trades_today = 0
        self.dead = False
        self.death_reason = ""
        self.wins = 0
        self.losses = 0
        self.history: list[dict] = []
        self.max_exposure_seen = 0.0

    # ---- valuation ---------------------------------------------------------------------
    def liquidation_value(self, pos: Position, market) -> float:
        st = market.tokens.get(pos.mint)
        if st is None:
            return 0.0  # unknown token -> assume worthless (conservative)
        sol = curve_sell_sol(st.v_sol, st.v_tokens, pos.tokens)
        return max(0.0, sol * (1 - self.cfg.fee_pct) - self.cfg.priority_fee_sol)

    def exposure(self) -> float:
        """Capital at risk: cost basis of open positions plus capital reserved for pending buys."""
        open_cost = sum(p.cost_sol * (p.tokens / p.initial_tokens) for p in self.positions.values() if p.is_open)
        return open_cost + self.reserved

    def equity(self, market) -> float:
        return self.cash + self.reserved + sum(self.liquidation_value(p, market) for p in self.positions.values())

    def health(self, market) -> float:
        """1.0 = starting capital, 0.0 = at the death floor."""
        span = self.cfg.starting_capital_sol - self.cfg.death_floor_sol
        return (self.equity(market) - self.cfg.death_floor_sol) / span

    # ---- capital flow -----------------------------------------------------------------
    def reserve(self, sol: float) -> bool:
        if sol > self.cash - self.cfg.fee_reserve_sol:
            return False
        self.cash -= sol
        self.reserved += sol
        return True

    def release(self, sol: float) -> None:
        self.reserved -= sol
        self.cash += sol

    def open(self, pos: Position, reserved: float, spent: float, fees: float) -> None:
        self.reserved -= reserved
        self.cash += reserved - spent
        self.fees_paid += fees
        self.positions[pos.mint] = pos

    def reduce(self, mint: str, tokens: float, proceeds: float, fees: float, now: float, reason: str) -> dict | None:
        pos = self.positions[mint]
        tokens = min(tokens, pos.tokens)
        pos.tokens -= tokens
        pos.proceeds_sol += proceeds
        self.cash += proceeds
        self.fees_paid += fees
        if pos.is_open:
            return None
        pnl = pos.proceeds_sol - pos.cost_sol
        self.realized_pnl += pnl
        if pnl > 0:
            self.wins += 1
            self.consecutive_losses = 0
        else:
            self.losses += 1
            self.consecutive_losses += 1
            if self.consecutive_losses >= self.cfg.max_consecutive_losses:
                self.cooldown_until = now + self.cfg.loss_cooldown_seconds
        del self.positions[mint]
        rec = {"mint": mint, "symbol": pos.symbol, "cost": pos.cost_sol, "proceeds": pos.proceeds_sol,
               "pnl": pnl, "ret": pnl / pos.cost_sol if pos.cost_sol else 0, "held_s": now - pos.opened_ts,
               "reason": reason, "closed_ts": now, "voters": pos.voters}
        self.history.append(rec)
        return rec

    # ---- persistence -------------------------------------------------------------------
    def state(self) -> dict:
        return {k: getattr(self, k) for k in (
            "cash", "realized_pnl", "fees_paid", "data_cost", "peak_equity", "day_key", "day_start_equity",
            "consecutive_losses", "cooldown_until", "halted_until", "trades_today", "dead", "death_reason", "wins", "losses")} | {
            "positions": [vars(p) for p in self.positions.values()], "saved_at": time.time()}

    def load(self, data: dict) -> None:
        for k, v in data.items():
            if k == "positions":
                # A sell in flight when the process died is over: clear the flag, or the
                # position manager would skip this position forever.
                self.positions = {p["mint"]: Position(**{**p, "closing": False}) for p in v}
            elif hasattr(self, k) and k != "saved_at":
                setattr(self, k, v)
