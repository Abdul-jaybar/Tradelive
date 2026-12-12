"""The shared blackboard: live state for every token the colony is watching."""
from __future__ import annotations

from collections import defaultdict, deque

from .models import (INITIAL_REAL_TOKENS, INITIAL_VIRTUAL_SOL, INITIAL_VIRTUAL_TOKENS,
                     TOTAL_SUPPLY, TokenInfo, Trade)

MAX_TRADES_KEPT = 4000


class TokenState:
    def __init__(self, info: TokenInfo, v_sol: float, v_tokens: float):
        self.info = info
        self.trades: deque[Trade] = deque(maxlen=MAX_TRADES_KEPT)
        self.balances: dict[str, float] = defaultdict(float)
        self.first_buy_ts: dict[str, float] = {}
        self.buyers: set[str] = set()
        self.sellers: set[str] = set()
        self.v_sol = v_sol
        self.v_tokens = v_tokens
        self.dev_initial_tokens = 0.0
        self.dev_bought_tokens = 0.0
        self.dev_sold_tokens = 0.0
        self.peak_price = self.price
        self.last_trade_ts = info.created_ts
        self.complete = False
        # bookkeeping for the scout
        self.evaluations = 0
        self.last_eval_ts = 0.0
        self.vetoed = False

    # ---- updates ---------------------------------------------------------------
    def apply(self, t: Trade) -> None:
        self.trades.append(t)
        self.v_sol, self.v_tokens = t.v_sol, t.v_tokens
        self.last_trade_ts = t.ts
        if t.is_buy:
            self.buyers.add(t.trader)
            self.first_buy_ts.setdefault(t.trader, t.ts)
        else:
            self.sellers.add(t.trader)
        if t.new_balance is not None:
            self.balances[t.trader] = max(0.0, t.new_balance)
        else:
            self.balances[t.trader] = max(0.0, self.balances[t.trader] + (t.tokens if t.is_buy else -t.tokens))
        if t.trader == self.info.creator:
            if t.is_buy:
                self.dev_bought_tokens += t.tokens
            else:
                self.dev_sold_tokens += t.tokens
        self.peak_price = max(self.peak_price, self.price)
        if self.progress >= 0.999:
            self.complete = True

    # ---- views -------------------------------------------------------------------
    @property
    def mint(self) -> str:
        return self.info.mint

    @property
    def price(self) -> float:
        return self.v_sol / self.v_tokens if self.v_tokens else 0.0

    @property
    def real_sol(self) -> float:
        return max(0.0, self.v_sol - INITIAL_VIRTUAL_SOL)

    @property
    def progress(self) -> float:
        """Bonding curve completion 0..1 (1 = graduates to an AMM)."""
        return max(0.0, min(1.0, (INITIAL_VIRTUAL_TOKENS - self.v_tokens) / INITIAL_REAL_TOKENS))

    def age(self, now: float) -> float:
        return now - self.info.created_ts

    def window(self, seconds: float, now: float, offset: float = 0.0) -> list[Trade]:
        lo, hi = now - offset - seconds, now - offset
        out = []
        for t in reversed(self.trades):
            if t.ts <= lo:
                break
            if t.ts <= hi:
                out.append(t)
        out.reverse()
        return out

    def price_at(self, ts: float) -> float:
        """Price after the last trade at or before ts."""
        p = INITIAL_VIRTUAL_SOL / INITIAL_VIRTUAL_TOKENS
        for t in self.trades:
            if t.ts > ts:
                break
            p = t.price
        return p

    def holder_shares(self, exclude: set[str] | None = None) -> list[tuple[str, float]]:
        exclude = exclude or set()
        shares = [(w, b / TOTAL_SUPPLY) for w, b in self.balances.items() if b > 0 and w not in exclude]
        shares.sort(key=lambda x: x[1], reverse=True)
        return shares

    def top_share(self, n: int, exclude: set[str] | None = None) -> float:
        return sum(s for _, s in self.holder_shares(exclude)[:n])

    @property
    def dev_balance_share(self) -> float:
        return self.balances.get(self.info.creator, 0.0) / TOTAL_SUPPLY

    @property
    def dev_sold_frac(self) -> float:
        held = self.dev_initial_tokens + self.dev_bought_tokens
        return min(1.0, self.dev_sold_tokens / held) if held > 0 else (1.0 if self.dev_sold_tokens else 0.0)

    def early_buyers(self, seconds: float) -> dict[str, float]:
        """Wallets (excluding dev) whose first buy came within `seconds` of creation."""
        start = self.info.created_ts
        return {w: ts for w, ts in self.first_buy_ts.items()
                if ts - start <= seconds and w != self.info.creator}

    def flow(self, seconds: float, now: float, offset: float = 0.0) -> dict:
        ts = self.window(seconds, now, offset)
        buys = [t for t in ts if t.is_buy]
        sells = [t for t in ts if not t.is_buy]
        buy_sol = sum(t.sol for t in buys)
        sell_sol = sum(t.sol for t in sells)
        return {
            "trades": len(ts),
            "buys": len(buys),
            "sells": len(sells),
            "buy_sol": buy_sol,
            "sell_sol": sell_sol,
            "net_sol": buy_sol - sell_sol,
            "unique_buyers": len({t.trader for t in buys}),
            "unique_traders": len({t.trader for t in ts}),
            "first_price": ts[0].price if ts else self.price,
            "last_price": ts[-1].price if ts else self.price,
        }


class Market:
    def __init__(self):
        self.tokens: dict[str, TokenState] = {}
        self.creator_launches: dict[str, list[float]] = defaultdict(list)
        self.recent_names: deque[tuple[float, str, str]] = deque(maxlen=5000)

    def on_create(self, info: TokenInfo, initial: Trade | None) -> TokenState:
        v_sol = initial.v_sol - initial.sol if initial else INITIAL_VIRTUAL_SOL
        v_tok = initial.v_tokens + initial.tokens if initial else INITIAL_VIRTUAL_TOKENS
        st = TokenState(info, v_sol, v_tok)
        self.tokens[info.mint] = st
        self.creator_launches[info.creator].append(info.created_ts)
        self.recent_names.append((info.created_ts, info.name.lower().strip(), info.symbol.lower().strip()))
        if initial:
            st.apply(initial)
            st.dev_initial_tokens = initial.tokens
            st.dev_bought_tokens = 0.0
        return st

    def on_trade(self, t: Trade) -> TokenState | None:
        st = self.tokens.get(t.mint)
        if st is not None:
            st.apply(t)
        return st

    def launches_by(self, creator: str, since: float) -> int:
        return sum(1 for ts in self.creator_launches.get(creator, []) if ts >= since)

    def name_clones(self, st: TokenState, since: float) -> int:
        name, sym = st.info.name.lower().strip(), st.info.symbol.lower().strip()
        return sum(1 for ts, n, s in self.recent_names
                   if ts >= since and ts != st.info.created_ts and (n == name or s == sym))

    def forget(self, now: float, older_than: float, keep: set[str]) -> list[str]:
        gone = [m for m, st in self.tokens.items()
                if m not in keep and now - st.last_trade_ts > older_than and now - st.info.created_ts > older_than]
        for m in gone:
            del self.tokens[m]
        return gone
