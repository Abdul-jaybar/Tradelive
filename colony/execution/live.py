"""LIVE executor: real transactions through PumpPortal's trade-local API, signed locally.
Your private key never leaves this machine. Fills are measured from on-chain balance deltas."""
from __future__ import annotations

import asyncio
import base64
import logging

import httpx

from .paper import Fill

log = logging.getLogger("executor.live")


class LiveExecutor:
    live = True

    def __init__(self, cfg, market):
        from solders.keypair import Keypair

        self.cfg = cfg
        self.market = market
        self.kp = Keypair.from_base58_string(cfg.wallet_private_key)
        self.pubkey = str(self.kp.pubkey())
        self.http = httpx.AsyncClient(timeout=20)

    async def close(self):
        await self.http.aclose()

    async def _rpc(self, method, params):
        r = await self.http.post(self.cfg.rpc_url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
        r.raise_for_status()
        body = r.json()
        if "error" in body:
            raise RuntimeError(body["error"])
        return body["result"]

    async def sol_balance(self) -> float:
        res = await self._rpc("getBalance", [self.pubkey, {"commitment": "confirmed"}])
        return res["value"] / 1e9

    async def token_balance(self, mint: str) -> float:
        res = await self._rpc("getTokenAccountsByOwner",
                              [self.pubkey, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}])
        return sum(float(a["account"]["data"]["parsed"]["info"]["tokenAmount"]["uiAmount"] or 0) for a in res["value"])

    async def _send(self, action: str, mint: str, amount, in_sol: bool) -> str:
        from solders.transaction import VersionedTransaction

        payload = {
            "publicKey": self.pubkey, "action": action, "mint": mint, "amount": amount,
            "denominatedInSol": "true" if in_sol else "false",
            "slippage": int(self.cfg.live_slippage_pct * 100),
            "priorityFee": self.cfg.priority_fee_sol, "pool": "auto",
        }
        r = await self.http.post(self.cfg.pumpportal_trade_url, data=payload)
        if r.status_code != 200:
            raise RuntimeError(f"trade-local {r.status_code}: {r.text[:200]}")
        unsigned = VersionedTransaction.from_bytes(r.content)
        tx = VersionedTransaction(unsigned.message, [self.kp])
        sig = await self._rpc("sendTransaction", [base64.b64encode(bytes(tx)).decode(),
                                                  {"encoding": "base64", "skipPreflight": True, "maxRetries": 3}])
        for _ in range(45):
            await asyncio.sleep(1)
            st = (await self._rpc("getSignatureStatuses", [[sig]]))["value"][0]
            if st and st.get("confirmationStatus") in ("confirmed", "finalized"):
                if st.get("err"):
                    raise RuntimeError(f"tx {sig} failed: {st['err']}")
                return sig
        raise RuntimeError(f"tx {sig} not confirmed in 45s")

    async def buy(self, mint: str, sol: float) -> Fill:
        try:
            sol0, tok0 = await self.sol_balance(), await self.token_balance(mint)
            sig = await self._send("buy", mint, sol, True)
            await asyncio.sleep(1)
            sol1, tok1 = await self.sol_balance(), await self.token_balance(mint)
            log.info("BUY %s %.4f SOL -> %s", mint, sol, sig)
            return Fill(tok1 > tok0, tok1 - tok0, sol0 - sol1, (sol0 - sol1) * self.cfg.fee_pct)
        except Exception as e:
            log.error("buy failed: %s", e)
            return Fill(False, error=str(e))

    async def sell(self, mint: str, tokens: float, sell_all: bool) -> Fill:
        try:
            sol0, tok0 = await self.sol_balance(), await self.token_balance(mint)
            amount = "100%" if sell_all else round(min(tokens, tok0), 6)
            sig = await self._send("sell", mint, amount, False)
            await asyncio.sleep(1)
            sol1, tok1 = await self.sol_balance(), await self.token_balance(mint)
            log.info("SELL %s %s -> %s", mint, amount, sig)
            sold = tok0 - tok1
            return Fill(sold > 0, sold, sol1 - sol0, max(0.0, (sol1 - sol0) * self.cfg.fee_pct))
        except Exception as e:
            log.error("sell failed: %s", e)
            return Fill(False, error=str(e))
