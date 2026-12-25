"""Risk Manager: decides IF the colony may trade and HOW MUCH. Has the final say on every buy.
The closer the colony gets to death, the more afraid (smaller, pickier) it becomes."""
from __future__ import annotations

from ..market import TokenState
from .base import Agent


class RiskManager(Agent):
    role = "risk_manager"

    def fear(self) -> float:
        """0 = healthy and fearless, 1 = one step from death."""
        h = self.colony.treasury.health(self.market)
        return max(0.0, min(1.0, 1.0 - h))

    def entry_threshold(self) -> float:
        return self.cfg.entry_threshold + self.cfg.fear_threshold_boost * self.fear()

    def can_trade(self) -> tuple[bool, str]:
        t, now = self.colony.treasury, self.now()
        if t.dead:
            return False, "colony is dead"
        if self.colony.paused or self.colony.stop_requested:
            return False, "paused by operator"
        if now < t.halted_until:
            return False, "hibernating: daily loss limit hit"
        if now < t.cooldown_until:
            return False, f"cooling down after {t.consecutive_losses} straight losses"
        if t.trades_today >= self.cfg.max_trades_per_day:
            return False, f"daily trade limit ({self.cfg.max_trades_per_day}) reached"
        max_pos = self.cfg.max_open_positions if self.fear() < 0.6 else max(1, self.cfg.max_open_positions // 2)
        if len(t.positions) + len(self.colony.pending) >= max_pos:   # buys in flight count too
            return False, f"max open positions ({max_pos})"
        return True, "ok"

    def size(self, st: TokenState, score: float) -> tuple[float, str]:
        cfg, t = self.cfg, self.colony.treasury
        ok, why = self.can_trade()
        if not ok:
            return 0.0, why
        equity = t.equity(self.market)
        fear = self.fear()

        base = equity * cfg.max_position_pct
        risk_cap = equity * cfg.risk_per_trade_pct / cfg.assumed_worst_loss
        size = min(base, risk_cap)

        thr = self.entry_threshold()
        conviction = 0.5 + 0.5 * min(1.0, (score - thr) / max(0.15, 1 - thr))
        size *= conviction
        size *= max(0.25, (1 - fear) ** 2)          # survival instinct

        limits = {
            "exposure cap": equity * cfg.max_exposure_pct - t.exposure(),
            "curve liquidity": st.real_sol * cfg.max_curve_impact_pct,
            "cash": t.cash - cfg.fee_reserve_sol - 2 * cfg.priority_fee_sol,
            # no single trade, even a total rug, may take more than 1/3 of remaining life
            "life buffer": (equity - cfg.death_floor_sol) / 3,
        }
        binding = "sizing model"
        for name, cap in limits.items():
            if cap < size:
                size, binding = cap, name
        if size < cfg.min_position_sol:
            return 0.0, f"size {max(size, 0):.4f} SOL below minimum (limited by {binding})"
        return round(size, 4), f"limited by {binding}, fear {fear:.0%}"
