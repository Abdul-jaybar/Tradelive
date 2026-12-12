"""Scam Detector: the colony's immune system. Holds veto power that no reputation can remove."""
from __future__ import annotations

import asyncio
import json

from ..market import TokenState
from ..models import TOTAL_SUPPLY, Trade, Vote
from .base import Analyst

DANGER_WORDS = ("mint authority", "freeze authority", "copycat", "rugged", "honeypot", "high ownership",
                "single holder", "top 10 holders")


class ScamDetector(Analyst):
    role = "scam_detector"
    can_veto = True

    def __init__(self, colony, name=None):
        super().__init__(colony, name)
        self.blacklist: set[str] = set()
        self.alerts: dict[str, str] = {}   # mint -> reason; positions to dump immediately

    # ------------------------------------------------------------------------------
    async def evaluate(self, st: TokenState) -> Vote:
        now = self.now()
        risk, veto, reasons = 0.0, False, []

        def flag(points: float, why: str, hard: bool = False):
            nonlocal risk, veto
            risk += points
            reasons.append(("VETO: " if hard else "") + why)
            veto = veto or hard

        creator = st.info.creator
        exclude = {creator}

        # 1. reputation of the dev
        if creator in self.blacklist:
            flag(1.0, "dev is on the colony blacklist (previous rug)", True)
        launches = self.market.launches_by(creator, now - 6 * 3600)
        if launches >= 3:
            flag(1.0, f"serial launcher: {launches} tokens in 6h", True)
        elif launches == 2:
            flag(0.25, "dev launched another token recently")

        # 2. dev behaviour
        if st.dev_sold_frac > 0.25:
            flag(1.0, f"dev already sold {st.dev_sold_frac:.0%} of bag", True)
        elif st.dev_sold_tokens > 0:
            flag(0.3, "dev has started selling")
        dev_share = st.dev_balance_share
        if dev_share > 0.20:
            flag(1.0, f"dev holds {dev_share:.0%} of supply", True)
        elif dev_share > 0.10:
            flag(0.3, f"dev holds {dev_share:.0%} of supply")

        # 3. bundled launch (wallets buying in the creation block)
        bundle = st.early_buyers(2.0)
        bundle_share = sum(st.balances.get(w, 0) for w in bundle) / TOTAL_SUPPLY
        if bundle_share > 0.20 or len(bundle) >= 5:
            flag(1.0, f"bundled launch: {len(bundle)} wallets hold {bundle_share:.0%} from block 0", True)
        elif bundle_share > 0.08:
            flag(0.35, f"possible bundle: {bundle_share:.0%} bought at creation")

        # 4. holder concentration (stream-derived)
        shares = st.holder_shares()
        top1 = shares[0][1] if shares else 0
        top10 = st.top_share(10)
        if top1 > 0.15 and shares[0][0] != creator:
            flag(1.0, f"single wallet holds {top1:.0%}", True)
        if top10 > 0.50:
            flag(1.0, f"top 10 wallets hold {top10:.0%}", True)
        elif top10 > 0.35:
            flag(0.3, f"top 10 wallets hold {top10:.0%}")

        # 5. wash trading
        n = len(st.trades)
        uniq = len(st.buyers | st.sellers)
        if n >= 40 and uniq / n < 0.25:
            flag(1.0, f"wash trading: {uniq} wallets made {n} trades", True)
        elif n >= 25 and uniq / n < 0.4:
            flag(0.35, f"low wallet diversity ({uniq}/{n})")

        # 6. copycat names
        clones = self.market.name_clones(st, now - 3600)
        if clones >= 3:
            flag(0.3, f"name cloned {clones}x in the last hour")

        # 7. external intel (run in parallel; any failure just lowers confidence)
        p = self.colony.providers
        rc, auth, holders = await asyncio.gather(
            p.rugcheck(st.mint), p.mint_authorities(st.mint), p.largest_holders(st.mint),
            return_exceptions=True)
        external = 0
        if isinstance(auth, dict):
            external += 1
            if auth.get("mint_authority"):
                flag(1.0, "mint authority NOT revoked (infinite supply risk)", True)
            if auth.get("freeze_authority"):
                flag(1.0, "freeze authority NOT revoked (honeypot risk)", True)
        if isinstance(rc, dict):
            external += 1
            for r in rc.get("risks", []) or []:
                name = str(r.get("name", "")).lower()
                level = str(r.get("level", "")).lower()
                if level == "danger" and any(w in name for w in DANGER_WORDS):
                    flag(1.0, f"rugcheck: {r.get('name')}", True)
                elif level == "danger":
                    flag(0.3, f"rugcheck: {r.get('name')}")
                elif level == "warn":
                    flag(0.1, f"rugcheck: {r.get('name')}")
        if isinstance(holders, list) and len(holders) > 2:
            external += 1
            curve_est = st.v_tokens - (1_073_000_000 - TOTAL_SUPPLY)
            others = sorted(holders, reverse=True)
            if others and abs(others[0] - curve_est) / max(curve_est, 1) < 0.05:
                others = others[1:]   # drop the bonding curve's own account
            onchain_top10 = sum(others[:10]) / TOTAL_SUPPLY
            if onchain_top10 > 0.50:
                flag(1.0, f"on-chain top 10 hold {onchain_top10:.0%} (hidden transfers?)", True)

        score = 0.35 - risk
        confidence = 0.75 + 0.08 * external
        return Vote(self.name, score, confidence, veto=veto, reasons=reasons or ["no red flags"])

    # ------------------------------------------------------------------------------
    def watch(self, st: TokenState, t: Trade) -> None:
        """Live guard on held tokens: raise an alarm the moment insiders start dumping."""
        if t.mint not in self.colony.treasury.positions or t.is_buy:
            return
        if t.trader == st.info.creator:
            self.alerts[t.mint] = "dev is selling"
        elif t.tokens / TOTAL_SUPPLY > 0.03:
            self.alerts[t.mint] = f"whale dumped {t.tokens / TOTAL_SUPPLY:.1%} of supply"
        elif t.trader in st.early_buyers(2.0) and t.tokens / TOTAL_SUPPLY > 0.01:
            self.alerts[t.mint] = "bundle wallet is selling"

    def learn_rug(self, st: TokenState, ret: float) -> None:
        if ret < -0.6 and (st.dev_sold_frac > 0.5 or st.info.creator in self.blacklist):
            if st.info.creator not in self.blacklist:
                self.blacklist.add(st.info.creator)
                self.log.info("blacklisted dev %s after %s rugged (%+.0f%%)",
                              st.info.creator[:8], st.info.symbol, ret * 100)

    def state(self) -> dict:
        return {"blacklist": sorted(self.blacklist)}

    def load(self, data: dict) -> None:
        self.blacklist = set(data.get("blacklist", []))
