"""Scout: watches every new launch and decides when a token is ready to be judged."""
from __future__ import annotations

from .base import Agent


class Scout(Agent):
    role = "scout"

    def ready(self, now: float) -> list[str]:
        cfg = self.cfg
        held = self.colony.treasury.positions
        out = []
        for mint, st in self.market.tokens.items():
            if st.vetoed or mint in held or st.complete:
                continue
            age = st.age(now)
            if age < cfg.observe_seconds or age > cfg.max_token_age_seconds:
                continue
            if len(st.trades) < cfg.min_trades_to_evaluate:
                continue
            if st.evaluations >= cfg.max_evaluations:
                continue
            if st.evaluations and now - st.last_eval_ts < cfg.reevaluate_seconds:
                continue
            if now - st.last_trade_ts > 60:      # gone quiet
                continue
            out.append(mint)
        return out
