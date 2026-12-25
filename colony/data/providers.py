"""Free external intel sources. Every call is optional, time-boxed and failure-tolerant:
an unavailable API makes an agent less confident, never more reckless."""
from __future__ import annotations

import logging
from pathlib import Path

import httpx

log = logging.getLogger("providers")


class Providers:
    def __init__(self, cfg, enabled: bool = True):
        self.cfg = cfg
        self.enabled = enabled
        self.http = httpx.AsyncClient(timeout=cfg.provider_timeout, follow_redirects=True,
                                      headers={"User-Agent": "colony-bot/0.1"})
        self._cache: dict[tuple, object] = {}
        from .keypool import KeyPool
        self.rpc_pool = KeyPool.from_csv("rpc", cfg.rpc_urls or cfg.rpc_url, rps=cfg.rpc_rps_per_key)
        self.twitter_pool = KeyPool.from_csv("twitter", cfg.twitter_bearer_tokens, cfg.twitter_bearer_token,
                                             rps=cfg.twitter_rps_per_key)
        self.smart_wallets = self._load_wallets(Path(cfg.smart_wallets_file))

    @staticmethod
    def _load_wallets(path: Path) -> set[str]:
        if not path.exists():
            return set()
        return {ln.split("#")[0].strip() for ln in path.read_text().splitlines() if ln.split("#")[0].strip()}

    async def close(self):
        await self.http.aclose()

    async def _get_json(self, url: str, **kw):
        try:
            r = await self.http.get(url, **kw)
            if r.status_code == 200:
                return r.json()
            log.debug("GET %s -> %s", url, r.status_code)
        except Exception as e:
            log.debug("GET %s failed: %s", url, e)
        return None

    async def _rpc(self, method: str, params: list):
        """Spread RPC load across every endpoint in the pool, failing over on errors."""
        for _ in range(min(3, max(1, len(self.rpc_pool)))):
            url = self.rpc_pool.acquire()
            if url is None:
                return None
            try:
                r = await self.http.post(url, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params})
                self.rpc_pool.report(url, r.status_code)
                if r.status_code == 200:
                    return r.json().get("result")
            except Exception as e:
                self.rpc_pool.report(url, None)
                log.debug("rpc %s failed: %s", method, e)
        return None

    def pool_stats(self) -> dict:
        return {"rpc": self.rpc_pool.stats(), "twitter": self.twitter_pool.stats()}

    # ---- RugCheck (free, no key) -------------------------------------------------
    async def rugcheck(self, mint: str) -> dict | None:
        if not (self.enabled and self.cfg.use_rugcheck):
            return None
        return await self._get_json(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary")

    # ---- Solana RPC (any provider: Helius, QuickNode, public) ---------------------
    async def mint_authorities(self, mint: str) -> dict | None:
        if not (self.enabled and self.cfg.use_rpc_checks):
            return None
        key = ("mint", mint)
        if key in self._cache:
            return self._cache[key]
        res = await self._rpc("getAccountInfo", [mint, {"encoding": "jsonParsed"}])
        try:
            info = res["value"]["data"]["parsed"]["info"]
            out = {"mint_authority": info.get("mintAuthority"), "freeze_authority": info.get("freezeAuthority")}
            self._cache[key] = out
            return out
        except (TypeError, KeyError):
            return None

    async def largest_holders(self, mint: str) -> list[float] | None:
        if not (self.enabled and self.cfg.use_rpc_checks):
            return None
        res = await self._rpc("getTokenLargestAccounts", [mint])
        try:
            return [float(a.get("uiAmount") or 0) for a in res["value"]]
        except (TypeError, KeyError):
            return None

    # ---- token metadata (IPFS JSON from pump.fun) --------------------------------
    async def metadata(self, uri: str) -> dict | None:
        if not (self.enabled and self.cfg.use_metadata and uri.startswith("http")):
            return None
        key = ("meta", uri)
        if key not in self._cache:
            self._cache[key] = await self._get_json(uri)
        return self._cache[key]

    # ---- Twitter/X recent search (needs a bearer token) -----------------------------
    async def twitter_mentions(self, query: str) -> int | None:
        if not (self.enabled and len(self.twitter_pool)):
            return None
        token = self.twitter_pool.acquire()
        if token is None:
            return None
        data = None
        try:
            r = await self.http.get("https://api.twitter.com/2/tweets/counts/recent",
                                    params={"query": query, "granularity": "hour"},
                                    headers={"Authorization": f"Bearer {token}"})
            self.twitter_pool.report(token, r.status_code)
            if r.status_code == 200:
                data = r.json()
        except Exception:
            self.twitter_pool.report(token, None)
        try:
            return int(data["meta"]["total_tweet_count"])
        except (TypeError, KeyError):
            return None
