"""Synthetic pump.fun market for offline testing.

This simulator is deliberately hostile: most launches are duds or scams, as on the real
platform. Doing well here proves the plumbing and risk rules work. It does NOT prove the
strategy makes money on mainnet. Use paper mode on live data for that.
"""
from __future__ import annotations

import asyncio
import heapq
import random
from dataclasses import dataclass, field

from ..models import (INITIAL_VIRTUAL_SOL, INITIAL_VIRTUAL_TOKENS, Tick, TokenCreated, TokenInfo,
                      Trade, TradeEvent, curve_buy_tokens, curve_sell_sol)

ARCHETYPES = {          # weight: most launches are junk or traps, as on mainnet
    "dud": 0.38,
    "rug": 0.17,
    "bundle_rug": 0.07,
    "bot_pump": 0.09,
    "pump_dump": 0.14,
    "wash": 0.05,
    "bleed": 0.06,
    "runner": 0.04,
}
FEE = 0.0125


@dataclass
class SimToken:
    mint: str
    creator: str
    kind: str
    v_sol: float = INITIAL_VIRTUAL_SOL
    v_tokens: float = INITIAL_VIRTUAL_TOKENS
    balances: dict = field(default_factory=dict)
    bundle: list = field(default_factory=list)

    def buy(self, wallet: str, sol: float, ts: float) -> Trade:
        tokens = curve_buy_tokens(self.v_sol, self.v_tokens, sol * (1 - FEE))
        self.v_sol += sol * (1 - FEE)
        self.v_tokens -= tokens
        self.balances[wallet] = self.balances.get(wallet, 0.0) + tokens
        return Trade(self.mint, wallet, True, sol, tokens, self.v_sol, self.v_tokens, ts, self.balances[wallet])

    def sell(self, wallet: str, frac: float, ts: float) -> Trade | None:
        bal = self.balances.get(wallet, 0.0)
        tokens = bal * max(0.0, min(1.0, frac))
        if tokens <= 1:
            return None
        sol = curve_sell_sol(self.v_sol, self.v_tokens, tokens)
        self.v_sol -= sol
        self.v_tokens += tokens
        self.balances[wallet] = bal - tokens
        return Trade(self.mint, wallet, False, sol * (1 - FEE), tokens, self.v_sol, self.v_tokens, ts, self.balances[wallet])

    def holders(self, exclude=()) -> list[str]:
        return [w for w, b in self.balances.items() if b > 1 and w not in exclude]


class SimFeed:
    def __init__(self, seed: int = 7, duration_s: float = 4 * 3600, launch_every_s: float = 25.0,
                 start_ts: float = 1_700_000_000.0, serial_scammers: int = 6):
        self.rng = random.Random(seed)
        self.duration = duration_s
        self.launch_every = launch_every_s
        self.t0 = start_ts
        self.watched: set[str] = set()
        self._n = 0
        self._wallet_n = 0
        # A few scammers launch over and over: a learning colony should notice.
        self.scammers = [self._wallet("scammer") for _ in range(serial_scammers)]
        self.stats: dict[str, int] = {k: 0 for k in ARCHETYPES}
        self.kinds: dict[str, str] = {}

    # feed interface
    def subscribe(self, mints):
        self.watched.update(mints)

    def unsubscribe(self, mints):
        self.watched.difference_update(mints)

    async def close(self):
        pass

    def _wallet(self, prefix="w") -> str:
        self._wallet_n += 1
        return f"{prefix}{self._wallet_n:07d}"

    def _pick_kind(self) -> str:
        r, acc = self.rng.random(), 0.0
        for k, w in ARCHETYPES.items():
            acc += w
            if r <= acc:
                return k
        return "dud"

    # ---- token behaviour scripts: generators yielding (delay_s, action) --------------
    def _script(self, tok: SimToken):
        """Adversarial behaviour: scammers dump INTO momentum, not after it fades."""
        R = self.rng
        k = tok.kind
        p0 = tok.v_sol / tok.v_tokens
        up = lambda: (tok.v_sol / tok.v_tokens) / p0 - 1

        def random_sell(exclude=()):
            hs = tok.holders(exclude)
            return ("sell", R.choice(hs), R.uniform(0.3, 1.0)) if hs else ("buy", self._wallet(), 0.05)

        if k == "dud":
            for _ in range(R.randint(2, 18)):
                yield R.expovariate(1 / 8), ("buy", self._wallet(), R.uniform(0.05, 0.6))
            for w in tok.holders()[:6]:
                yield R.expovariate(1 / 15), ("sell", w, 1.0)
        elif k in ("rug", "bundle_rug"):
            target = R.uniform(0.25, 1.5)          # dev dumps once price is up this much
            for _ in range(R.randint(12, 70)):
                yield R.expovariate(1 / 2.0), ("buy", self._wallet(), R.uniform(0.05, 1.2))
                if R.random() < 0.15:
                    yield R.expovariate(1 / 3), random_sell([tok.creator] + tok.bundle)
                if up() >= target:
                    break
            if R.random() < 0.4:                   # slow rug: dev sells in chunks
                for frac in (0.3, 0.5, 1.0):
                    yield R.uniform(2, 12), ("sell", tok.creator, frac)
                    yield R.expovariate(1 / 3), ("buy", self._wallet(), R.uniform(0.05, 0.5))
            else:
                yield R.uniform(0.3, 3), ("sell", tok.creator, 1.0)
            for w in tok.bundle:
                yield R.uniform(0.1, 0.8), ("sell", w, 1.0)
            for _ in range(R.randint(4, 15)):
                yield R.expovariate(1 / 4), random_sell()
        elif k == "bot_pump":                      # many fresh wallets fake organic demand
            bots = [self._wallet() for _ in range(R.randint(20, 45))]
            target = R.uniform(0.4, 1.8)
            for w in bots:
                yield R.expovariate(1 / 1.2), ("buy", w, R.uniform(0.2, 0.9))
                if R.random() < 0.3:
                    yield R.expovariate(1 / 2), ("buy", self._wallet(), R.uniform(0.05, 0.8))
                if up() >= target:
                    break
            for w in [tok.creator] + bots:
                yield R.expovariate(1 / 0.7), ("sell", w, 1.0)
        elif k == "pump_dump":
            target = R.uniform(0.4, 3.0)
            for _ in range(R.randint(30, 160)):
                yield R.expovariate(1 / 1.5), ("buy", self._wallet(), R.uniform(0.1, 2.0))
                if R.random() < 0.22:
                    yield R.expovariate(1 / 2), random_sell([tok.creator])
                if up() >= target:
                    break
            for w in sorted(tok.holders(), key=lambda w: -tok.balances[w])[:35]:
                yield R.expovariate(1 / 1.0), ("sell", w, R.uniform(0.6, 1.0))
                if R.random() < 0.2:
                    yield R.expovariate(1 / 2), ("buy", self._wallet(), R.uniform(0.05, 0.5))
        elif k == "wash":
            ring = [self._wallet() for _ in range(R.randint(3, 6))]
            for _ in range(R.randint(60, 140)):
                w = R.choice(ring)
                if tok.balances.get(w, 0) > 1 and R.random() < 0.5:
                    yield R.expovariate(1 / 1.5), ("sell", w, R.uniform(0.5, 1))
                else:
                    yield R.expovariate(1 / 1.5), ("buy", w, R.uniform(0.3, 1.5))
            yield 2, ("sell", tok.creator, 1.0)
            for w in ring:
                yield 0.5, ("sell", w, 1.0)
        elif k == "bleed":
            for _ in range(R.randint(15, 30)):
                yield R.expovariate(1 / 3), ("buy", self._wallet(), R.uniform(0.1, 0.8))
            for _ in range(R.randint(30, 60)):
                if R.random() < 0.7:
                    yield R.expovariate(1 / 6), random_sell()
                else:
                    yield R.expovariate(1 / 6), ("buy", self._wallet(), R.uniform(0.05, 0.3))
        elif k == "runner":                        # real demand, but with brutal pullbacks
            for wave in range(R.randint(3, 9)):
                for _ in range(R.randint(12, 40)):
                    yield R.expovariate(1 / 1.6), ("buy", self._wallet(), R.uniform(0.1, 1.8))
                    if R.random() < 0.25:
                        yield R.expovariate(1 / 2), random_sell([tok.creator])
                for _ in range(R.randint(6, 25)):
                    yield R.expovariate(1 / 1.4), random_sell([tok.creator])
            for w in sorted(tok.holders(), key=lambda w: -tok.balances[w])[:25]:
                yield R.expovariate(1 / 4), ("sell", w, R.uniform(0.3, 1.0))

    # ---- driver -----------------------------------------------------------------------
    def _launch(self, ts: float):
        self._n += 1
        kind = self._pick_kind()
        self.stats[kind] += 1
        rng = self.rng
        serial = kind in ("rug", "bundle_rug", "wash", "bot_pump") and rng.random() < 0.5
        creator = rng.choice(self.scammers) if serial else self._wallet("dev")
        mint = f"SIM{self._n:05d}pump"
        self.kinds[mint] = kind
        tok = SimToken(mint, creator, kind)
        name = rng.choice(["Pepe", "Doge", "Cat", "Frog", "Moon", "Trump", "Ai", "Bonk", "Wif", "Chad"])
        name += rng.choice(["", " Inu", " Coin", " AI", " 2.0", " Classic"]) + (f" {rng.randint(1, 99)}" if rng.random() < 0.3 else "")
        socials = kind == "runner" or rng.random() < (0.25 if kind in ("rug", "dud") else 0.45)
        info = TokenInfo(mint, name, name.upper().replace(" ", "")[:6], "", creator, ts,
                         extra={"has_socials": socials, "sim_kind": kind})
        dev_buy = rng.uniform(0.3, 1.0) if kind not in ("rug", "bundle_rug") else rng.uniform(1.0, 3.5)
        initial = tok.buy(creator, dev_buy, ts)
        events = [(ts, TokenCreated(info, initial))]
        if kind == "bundle_rug":
            for _ in range(rng.randint(5, 12)):
                w = self._wallet("bndl")
                tok.bundle.append(w)
                events.append((ts + 0.4, TradeEvent(tok.buy(w, rng.uniform(0.5, 2.0), ts + 0.4))))
        return tok, events

    async def _gen(self):
        heap: list = []   # (ts, seq, token, generator, action)
        seq = 0
        end = self.t0 + self.duration
        next_launch = self.t0
        last_tick = self.t0

        def schedule(ts, tok, gen):
            nonlocal seq
            try:
                delay, action = next(gen)
            except StopIteration:
                return
            heapq.heappush(heap, (ts + max(0.05, delay), seq, tok, gen, action))
            seq += 1

        while True:
            nxt_trade = heap[0][0] if heap else float("inf")
            nxt_launch = next_launch if next_launch < end else float("inf")
            nxt = min(nxt_trade, nxt_launch)
            if nxt == float("inf"):
                for _ in range(600):   # let open positions be managed to the end
                    last_tick += 1
                    yield Tick(last_tick)
                return
            while nxt - last_tick >= 1.0:
                last_tick += 1.0
                yield Tick(last_tick)
            if nxt_launch <= nxt_trade:
                tok, evs = self._launch(next_launch)
                for _, ev in evs:
                    yield ev
                schedule(next_launch + 0.5, tok, self._script(tok))
                next_launch += self.rng.expovariate(1 / self.launch_every)
            else:
                ts, _, tok, gen, (act, wallet, amt) = heapq.heappop(heap)
                trade = tok.buy(wallet, amt, ts) if act == "buy" else tok.sell(wallet, amt, ts)
                if trade is not None:
                    yield TradeEvent(trade)
                schedule(ts, tok, gen)
            await asyncio.sleep(0)

    def __aiter__(self):
        return self._gen().__aiter__()
