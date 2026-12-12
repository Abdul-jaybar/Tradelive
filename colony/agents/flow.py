"""Whale Watcher: follows who is buying (smart money) and whether early holders are dumping."""
from __future__ import annotations

from ..market import TokenState
from ..models import TOTAL_SUPPLY, Vote
from .base import Analyst


class WhaleWatcher(Analyst):
    role = "whale_watcher"

    async def evaluate(self, st: TokenState) -> Vote:
        now = self.now()
        reasons, score = [], 0.0

        # retention: are the first buyers (not dev, not bundle) still holding?
        early = [w for w, ts in st.first_buy_ts.items()
                 if 2.0 < ts - st.info.created_ts <= 25 and w != st.info.creator]
        if len(early) >= 3:
            holding = sum(1 for w in early if st.balances.get(w, 0) > 0)
            retention = holding / len(early)
            score += (retention - 0.6) * 1.2
            reasons.append(f"early buyer retention {retention:.0%}")

        # big sells in the last 30s
        recent = st.window(30, now)
        big_sells = [t for t in recent if not t.is_buy and t.tokens / TOTAL_SUPPLY > 0.015]
        if big_sells:
            score -= 0.25 * len(big_sells)
            reasons.append(f"{len(big_sells)} large sells in 30s")

        # buy size distribution: many mid-size buys beats one whale
        buys = [t.sol for t in recent if t.is_buy]
        if buys:
            whale_frac = max(buys) / sum(buys)
            if whale_frac > 0.5 and len(buys) > 3:
                score -= 0.2
                reasons.append(f"one buy is {whale_frac:.0%} of volume")
            elif len(buys) >= 8:
                score += 0.15
                reasons.append("broad-based buying")

        # smart wallets you supply in data/smart_wallets.txt
        smart = self.colony.providers.smart_wallets & {w for w, b in st.balances.items() if b > 0}
        if smart:
            score += min(0.6, 0.3 * len(smart))
            reasons.append(f"{len(smart)} smart wallet(s) holding")

        conf = 0.6 if len(st.trades) >= 20 else 0.35
        return Vote(self.name, score, conf, reasons=reasons or ["nothing notable"])
