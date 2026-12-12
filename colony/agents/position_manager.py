"""Position Manager: guards every open position with stops, profit ladders and trailing exits."""
from __future__ import annotations

from .base import Agent


class PositionManager(Agent):
    role = "position_manager"

    def exit_plan(self, mint: str) -> tuple[float, str] | None:
        """Return (fraction_of_current_tokens_to_sell, reason) or None."""
        cfg, now = self.cfg, self.now()
        t = self.colony.treasury
        pos = t.positions.get(mint)
        st = self.market.tokens.get(mint)
        if pos is None or pos.closing or not pos.is_open:
            return None
        if t.dead:
            return 1.0, "colony death: liquidate"
        alert = self.colony.scam.alerts.pop(mint, None)
        if alert:
            return 1.0, f"scam alert: {alert}"
        if st is None:
            # restored after restart: wait for the stream to report a trade before judging
            if now - self.colony.started_ts < cfg.stale_seconds:
                return None
            return 1.0, "token data lost"
        price = st.price
        pos.peak_price = max(pos.peak_price, price)
        r = price / pos.entry_price - 1

        if r <= -cfg.stop_loss_pct:
            return 1.0, f"stop loss ({r:+.0%})"
        if pos.tp_hits > 0:
            if price <= pos.peak_price * (1 - cfg.trailing_stop_pct):
                return 1.0, f"trailing stop ({r:+.0%}, {price / pos.peak_price - 1:+.0%} from peak)"
            if cfg.breakeven_after_tp and r <= 0.05:
                return 1.0, "breakeven stop after take-profit"
        levels = cfg.take_profit_levels
        if pos.tp_hits < len(levels):
            gain, frac = levels[pos.tp_hits]
            if r >= gain:
                pos.tp_hits += 1
                sell_tokens = min(pos.tokens, pos.initial_tokens * frac)
                return sell_tokens / pos.tokens, f"take profit #{pos.tp_hits} ({r:+.0%})"
        if now - pos.opened_ts > cfg.max_hold_seconds:
            return 1.0, f"max hold time ({r:+.0%})"
        if now - st.last_trade_ts > cfg.stale_seconds:
            return 1.0, f"token went quiet ({r:+.0%})"
        if st.complete:
            return 1.0, f"curve graduated ({r:+.0%})"
        return None
