"""Colony configuration. Every risk knob lives here so it can be audited in one place."""
from __future__ import annotations

import os
from dataclasses import dataclass, field, fields
from pathlib import Path

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:  # pragma: no cover
    pass


def _env(name: str, default):
    raw = os.getenv(name)
    if raw is None or raw == "":
        return default
    if isinstance(default, bool):
        return raw.strip().lower() in ("1", "true", "yes", "on")
    if isinstance(default, int):
        return int(raw)
    if isinstance(default, float):
        return float(raw)
    return raw


@dataclass
class Config:
    # ---- mode -------------------------------------------------------------
    # sim   = synthetic market, fake money (offline, instant)
    # paper = REAL pump.fun data, fake money
    # live  = REAL data, REAL money (requires explicit opt-in)
    mode: str = "sim"
    data_dir: str = "./data"

    # ---- survival ---------------------------------------------------------
    starting_capital_sol: float = 1.0
    # When equity falls to this line the colony DIES: it liquidates, writes a
    # tombstone and refuses to trade again. It dies *before* the 1 SOL is gone.
    death_floor_sol: float = 0.5
    # Daily loss limit as a fraction of the day's starting equity -> hibernate until tomorrow.
    daily_loss_limit_pct: float = 0.10
    max_consecutive_losses: int = 4
    max_trades_per_day: int = 150        # a runaway loop can't churn the treasury away in fees
    max_order_failures: int = 5          # this many failed orders in a row -> pause new buys
    loss_cooldown_seconds: int = 1800
    restart_grace_seconds: int = 120     # wait this long for prices of restored positions

    # ---- position sizing ---------------------------------------------------
    max_position_pct: float = 0.10       # max fraction of equity in one token
    risk_per_trade_pct: float = 0.025    # equity we accept losing on one trade
    assumed_worst_loss: float = 0.60     # memecoin stops gap; assume this much can vanish
    max_open_positions: int = 3
    max_exposure_pct: float = 0.25       # max fraction of equity in all open positions
    min_position_sol: float = 0.02
    max_curve_impact_pct: float = 0.03   # max size relative to real SOL in the bonding curve
    fee_reserve_sol: float = 0.01        # never spend the last of the gas money

    # ---- consensus ---------------------------------------------------------
    entry_threshold: float = 0.35
    min_quorum: int = 3                  # analysts with real confidence needed to act
    fear_threshold_boost: float = 0.30   # threshold increase at maximum fear

    # ---- exits ---------------------------------------------------------------
    # Hit-and-run: bank most of the position at the first target, the rest at the second,
    # tight trailing in between, and never hold a coin for long.
    stop_loss_pct: float = 0.15
    take_profits: str = "0.25:0.70,0.50:0.30"  # gain:fraction_of_original_to_sell
    trailing_stop_pct: float = 0.12
    breakeven_after_tp: bool = True
    max_hold_seconds: int = 420
    stale_seconds: int = 90

    # ---- discovery -----------------------------------------------------------
    observe_seconds: int = 40            # watch a token this long before judging it
    max_token_age_seconds: int = 900
    min_trades_to_evaluate: int = 15
    reevaluate_seconds: int = 30
    max_evaluations: int = 4
    forget_after_seconds: int = 1800

    # ---- costs (pump.fun) ----------------------------------------------------
    fee_pct: float = 0.0125
    priority_fee_sol: float = 0.0005
    paper_slippage_pct: float = 0.03     # extra haircut on paper fills (latency, MEV)
    live_slippage_pct: float = 0.15      # max slippage sent with live orders

    # ---- learning --------------------------------------------------------------
    shadow_horizon_seconds: int = 300
    reputation_lr: float = 0.08
    evolve_every_reviews: int = 40

    # ---- data providers (free APIs) ---------------------------------------------
    pumpportal_ws: str = "wss://pumpportal.fun/api/data"
    # Trade streams need a PumpPortal API key + funded linked wallet (0.01 SOL / 10k messages).
    pumpportal_api_key: str = field(default="", repr=False)
    data_cost_per_message_sol: float = 0.000001
    count_data_cost: bool = True          # deduct streaming costs from the treasury
    dud_check_seconds: int = 90           # drop tokens with too little activity by then
    dud_min_trades: int = 6
    pumpportal_trade_url: str = "https://pumpportal.fun/api/trade-local"
    rpc_url: str = "https://api.mainnet-beta.solana.com"   # used for sending live transactions
    # Comma-separated pools: list as many free keys/endpoints as you like; work is spread across them.
    rpc_urls: str = ""                     # e.g. https://mainnet.helius-rpc.com/?api-key=A,https://...
    rpc_rps_per_key: float = 8.0
    twitter_bearer_tokens: str = field(default="", repr=False)
    twitter_rps_per_key: float = 0.2
    use_rugcheck: bool = True
    use_rpc_checks: bool = True
    use_metadata: bool = True
    twitter_bearer_token: str = ""
    birdeye_api_key: str = ""
    smart_wallets_file: str = "./data/smart_wallets.txt"
    record_feed: bool = False
    provider_timeout: float = 3.0

    # ---- live trading -------------------------------------------------------------
    wallet_private_key: str = field(default="", repr=False)
    live_confirmation: str = ""          # must equal I_ACCEPT_REAL_LOSSES

    status_interval_seconds: int = 30

    # ---- telegram control --------------------------------------------------------------
    telegram_bot_token: str = field(default="", repr=False)
    telegram_allowed_chat_ids: str = ""    # comma-separated; nobody else can control the colony
    telegram_status_every_seconds: int = 3600

    # ---- strategy arena ----------------------------------------------------------------
    arena_size: int = 8                    # competing virtual strategies
    arena_round_seconds: int = 3600        # tournament length
    arena_min_trades: int = 8              # a strategy needs this many trades to be ranked
    arena_promote_margin: float = 0.02     # champion must beat live strategy by this (fitness)
    arena_auto_promote: bool = True

    @classmethod
    def from_env(cls, **overrides) -> "Config":
        kwargs = {}
        for f in fields(cls):
            kwargs[f.name] = _env("COLONY_" + f.name.upper(), f.default)
        kwargs.update({k: v for k, v in overrides.items() if v is not None})
        cfg = cls(**kwargs)
        cfg.validate()
        return cfg

    @property
    def take_profit_levels(self) -> list[tuple[float, float]]:
        levels = []
        for part in self.take_profits.split(","):
            part = part.strip()
            if part:
                gain, frac = part.split(":")
                levels.append((float(gain), float(frac)))
        return sorted(levels)

    @property
    def path(self) -> Path:
        p = Path(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def validate(self) -> None:
        if self.mode not in ("sim", "paper", "live"):
            raise ValueError(f"mode must be sim|paper|live, got {self.mode}")
        if not 0 <= self.death_floor_sol < self.starting_capital_sol:
            raise ValueError("death_floor_sol must be below starting_capital_sol")
        if self.max_exposure_pct > 0.5:
            raise ValueError("max_exposure_pct above 0.5 is not survival behaviour")
        if self.risk_per_trade_pct > 0.05:
            raise ValueError("risk_per_trade_pct above 5% is not survival behaviour")
        if sum(f for _, f in self.take_profit_levels) > 1.0:
            raise ValueError("take profit fractions sum to more than 100%")
        if self.mode == "live":
            if self.live_confirmation != "I_ACCEPT_REAL_LOSSES":
                raise ValueError(
                    "Live mode needs COLONY_LIVE_CONFIRMATION=I_ACCEPT_REAL_LOSSES. "
                    "Memecoin trading can lose everything you put in."
                )
            if not self.wallet_private_key:
                raise ValueError("Live mode needs COLONY_WALLET_PRIVATE_KEY (use a fresh burner wallet).")
