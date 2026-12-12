"""Paper executor: fills on the real bonding-curve math with fees, priority fee and a slippage haircut."""
from __future__ import annotations

from dataclasses import dataclass

from ..models import curve_buy_tokens, curve_sell_sol


@dataclass
class Fill:
    ok: bool
    tokens: float = 0.0
    sol: float = 0.0       # SOL spent (buy) or received (sell), all costs included
    fees: float = 0.0
    error: str = ""


class PaperExecutor:
    live = False

    def __init__(self, cfg, market):
        self.cfg = cfg
        self.market = market

    async def buy(self, mint: str, sol: float) -> Fill:
        st = self.market.tokens.get(mint)
        if st is None:
            return Fill(False, error="unknown token")
        fee = sol * self.cfg.fee_pct
        tokens = curve_buy_tokens(st.v_sol, st.v_tokens, sol - fee) * (1 - self.cfg.paper_slippage_pct)
        pf = self.cfg.priority_fee_sol
        return Fill(True, tokens, sol + pf, fee + pf)

    async def sell(self, mint: str, tokens: float, sell_all: bool) -> Fill:
        st = self.market.tokens.get(mint)
        if st is None:
            return Fill(True, tokens, 0.0, 0.0)  # token vanished from view; book as total loss
        gross = curve_sell_sol(st.v_sol, st.v_tokens, tokens) * (1 - self.cfg.paper_slippage_pct)
        fee = gross * self.cfg.fee_pct
        pf = self.cfg.priority_fee_sol
        return Fill(True, tokens, max(0.0, gross - fee - pf), fee + pf)

    async def close(self):
        pass
