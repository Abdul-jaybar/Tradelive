"""Sentiment Scout: socials in metadata, optional X/Twitter mention counts. Abstains when blind."""
from __future__ import annotations

from ..market import TokenState
from ..models import Vote
from .base import Analyst


class SentimentScout(Analyst):
    role = "sentiment"

    async def evaluate(self, st: TokenState) -> Vote:
        p = self.colony.providers
        reasons, score, conf = [], 0.0, 0.0
        has_socials = st.info.extra.get("has_socials")
        if has_socials is None:
            meta = await p.metadata(st.info.uri)
            if isinstance(meta, dict):
                has_socials = bool(meta.get("twitter") or meta.get("telegram") or meta.get("website"))
                st.info.extra["has_socials"] = has_socials
        if has_socials is not None:
            conf = 0.35
            score += 0.25 if has_socials else -0.35
            reasons.append("has socials" if has_socials else "no socials at all")
        mentions = await p.twitter_mentions(f"{st.mint} OR ${st.info.symbol}")
        if mentions is not None:
            conf = max(conf, 0.6)
            score += min(0.6, mentions / 50) if mentions else -0.2
            reasons.append(f"{mentions} X mentions")
        if conf == 0:
            return self.abstain("no sentiment data")
        return Vote(self.name, score, conf, reasons=reasons)
