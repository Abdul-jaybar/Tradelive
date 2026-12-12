"""Position Manager: hit-and-run. Take profit fast, cut losers faster, never marry a coin."""
from __future__ import annotations

from dataclasses import dataclass

from .base import Agent


@dataclass
class ExitParams:
    stop_loss: float
    take_profits: list[tuple[float, float]]   # (gain, fraction of ORIGINAL tokens)
    trailing: float
    breakeven: bool
    max_hold: float
    stale: float


def exit_decision(p: ExitParams, price: float, entry: float, peak: float, tp_hits: int,
                  tokens: float, initial_tokens: float, age: float, quiet_for: float,
                  graduated: bool = False) -> tuple[float, str, bool] | None:
    """Pure exit rule shared by the live Position Manager and the Strategy Arena.
    Returns (fraction_of_current_tokens_to_sell, reason, is_take_profit) or None."""
    r = price / entry - 1
    if r <= -p.stop_loss:
        return 1.0, f"stop loss ({r:+.0%})", False
    if tp_hits > 0:
        if price <= peak * (1 - p.trailing):
            return 1.0, f"trailing stop ({r:+.0%}, {price / peak - 1:+.0%} from peak)", False
        if p.breakeven and r <= 0.03:
            return 1.0, "breakeven stop after take-profit", False
    if tp_hits < len(p.take_profits):
        gain, frac = p.take_profits[tp_hits]
        if r >= gain:
            sell = min(tokens, initial_tokens * frac)
            last = tp_hits + 1 == len(p.take_profits) and sum(f for _, f in p.take_profits) >= 0.999
            return (1.0 if last else sell / tokens), f"take profit #{tp_hits + 1} ({r:+.0%})", True
    if age > p.max_hold:
        return 1.0, f"max hold time ({r:+.0%})", False
    if quiet_for > p.stale:
        return 1.0, f"token went quiet ({r:+.0%})", False
    if graduated:
        return 1.0, f"curve graduated ({r:+.0%})", False
    return None


class PositionManager(Agent):
    role = "position_manager"

    def params(self) -> ExitParams:
        c = self.cfg
        return ExitParams(c.stop_loss_pct, c.take_profit_levels, c.trailing_stop_pct, c.breakeven_after_tp,
                          c.max_hold_seconds, c.stale_seconds)

    def exit_plan(self, mint: str) -> tuple[float, str] | None:
        """Return (fraction_of_current_tokens_to_sell, reason) or None."""
        cfg, now = self.cfg, self.now()
        col = self.colony
        t = col.treasury
        pos = t.positions.get(mint)
        st = self.market.tokens.get(mint)
        if pos is None or pos.closing or not pos.is_open:
            return None
        if t.dead:
            return 1.0, "colony death: liquidate"
        if col.liquidate_requested:
            return 1.0, "manual sell-all"
        alert = col.scam.alerts.pop(mint, None)
        if alert:
            return 1.0, f"scam alert: {alert}"
        if st is None:
            # restored after restart: wait for the stream to report a trade before judging
            if now - col.started_ts < cfg.stale_seconds:
                return None
            return 1.0, "token data lost"
        pos.peak_price = max(pos.peak_price, st.price)
        d = exit_decision(self.params(), st.price, pos.entry_price, pos.peak_price, pos.tp_hits, pos.tokens,
                          pos.initial_tokens, now - pos.opened_ts, now - st.last_trade_ts, st.complete)
        if d is None:
            return None
        frac, reason, is_tp = d
        if is_tp:
            pos.tp_hits += 1
        return frac, reason
