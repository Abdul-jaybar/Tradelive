"""Core data types shared by every agent."""
from __future__ import annotations

from dataclasses import dataclass, field

# pump.fun bonding-curve constants (UI units: tokens have 6 decimals)
TOTAL_SUPPLY = 1_000_000_000.0
INITIAL_VIRTUAL_SOL = 30.0
INITIAL_VIRTUAL_TOKENS = 1_073_000_000.0
INITIAL_REAL_TOKENS = 793_100_000.0


def curve_buy_tokens(v_sol: float, v_tokens: float, sol_in: float) -> float:
    """Tokens received for sol_in (after fees) on a constant-product curve."""
    if sol_in <= 0 or v_sol <= 0:
        return 0.0
    k = v_sol * v_tokens
    return v_tokens - k / (v_sol + sol_in)


def curve_sell_sol(v_sol: float, v_tokens: float, tokens_in: float) -> float:
    """SOL received (before fees) for selling tokens_in."""
    if tokens_in <= 0 or v_tokens <= 0:
        return 0.0
    k = v_sol * v_tokens
    return v_sol - k / (v_tokens + tokens_in)


@dataclass
class TokenInfo:
    mint: str
    name: str
    symbol: str
    uri: str
    creator: str
    created_ts: float
    bonding_curve: str = ""
    extra: dict = field(default_factory=dict)


@dataclass
class Trade:
    mint: str
    trader: str
    is_buy: bool
    sol: float
    tokens: float
    v_sol: float
    v_tokens: float
    ts: float
    new_balance: float | None = None
    signature: str = ""

    @property
    def price(self) -> float:
        return self.v_sol / self.v_tokens if self.v_tokens else 0.0


# ---- feed events --------------------------------------------------------------
@dataclass
class TokenCreated:
    info: TokenInfo
    initial_trade: Trade | None


@dataclass
class TradeEvent:
    trade: Trade


@dataclass
class Tick:
    ts: float


# ---- agent communication -------------------------------------------------------
@dataclass
class Vote:
    agent: str
    score: float           # -1 (strong avoid) .. +1 (strong buy)
    confidence: float      # 0 (abstain) .. 1
    veto: bool = False
    reasons: list[str] = field(default_factory=list)

    def __post_init__(self):
        self.score = max(-1.0, min(1.0, self.score))
        self.confidence = max(0.0, min(1.0, self.confidence))


@dataclass
class Decision:
    mint: str
    buy: bool
    score: float
    threshold: float
    votes: list[Vote]
    reason: str


@dataclass
class Position:
    mint: str
    symbol: str
    tokens: float
    initial_tokens: float
    cost_sol: float          # all SOL spent to open, fees included
    entry_price: float
    opened_ts: float
    peak_price: float
    voters: dict[str, float] = field(default_factory=dict)   # agent -> score*confidence
    proceeds_sol: float = 0.0
    tp_hits: int = 0
    closing: bool = False

    @property
    def is_open(self) -> bool:
        return self.tokens > 1e-9
