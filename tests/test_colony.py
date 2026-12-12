import asyncio

import pytest

from colony.colony import Colony, ColonyDead
from colony.config import Config
from colony.data.simulator import SimFeed
from colony.models import (INITIAL_VIRTUAL_SOL, INITIAL_VIRTUAL_TOKENS, Position, TokenCreated, TokenInfo,
                           Trade, TradeEvent, curve_buy_tokens, curve_sell_sol)


class NullFeed:
    def subscribe(self, m): pass
    def unsubscribe(self, m): pass
    async def close(self): pass


def make_cfg(tmp_path, **kw):
    return Config.from_env(mode="sim", data_dir=str(tmp_path), **kw)


def make_colony(tmp_path, persist=False, **kw):
    return Colony(make_cfg(tmp_path, **kw), NullFeed(), persist=persist)


def add_token(col, mint="M1", creator="dev", ts=1000.0, dev_sol=0.5):
    info = TokenInfo(mint, "Test", "TST", "", creator, ts)
    tokens = curve_buy_tokens(INITIAL_VIRTUAL_SOL, INITIAL_VIRTUAL_TOKENS, dev_sol)
    t = Trade(mint, creator, True, dev_sol, tokens, INITIAL_VIRTUAL_SOL + dev_sol, INITIAL_VIRTUAL_TOKENS - tokens, ts, tokens)
    col.clock.advance_to(ts)
    return col.market.on_create(info, t)


def trade(col, st, wallet, sol=None, sell_tokens=None, ts=None):
    ts = ts or col.clock.now() + 1
    if sol is not None:
        tok = curve_buy_tokens(st.v_sol, st.v_tokens, sol)
        t = Trade(st.mint, wallet, True, sol, tok, st.v_sol + sol, st.v_tokens - tok, ts)
    else:
        s = curve_sell_sol(st.v_sol, st.v_tokens, sell_tokens)
        t = Trade(st.mint, wallet, False, s, sell_tokens, st.v_sol - s, st.v_tokens + sell_tokens, ts)
    col.clock.advance_to(ts)
    col.market.on_trade(t)
    return t


# ---- math ---------------------------------------------------------------------------
def test_curve_roundtrip_loses_nothing_without_fees():
    tok = curve_buy_tokens(30, 1.073e9, 1.0)
    sol = curve_sell_sol(30 + 1.0, 1.073e9 - tok, tok)
    assert sol == pytest.approx(1.0, rel=1e-9)


# ---- config guards ---------------------------------------------------------------------
def test_reckless_config_rejected(tmp_path):
    with pytest.raises(ValueError):
        make_cfg(tmp_path, max_exposure_pct=0.9)
    with pytest.raises(ValueError):
        make_cfg(tmp_path, risk_per_trade_pct=0.2)


def test_live_requires_explicit_consent(tmp_path):
    with pytest.raises(ValueError, match="I_ACCEPT_REAL_LOSSES"):
        Config.from_env(mode="live", data_dir=str(tmp_path), live_confirmation="")


# ---- risk manager ------------------------------------------------------------------------
def test_position_size_respects_all_caps(tmp_path):
    col = make_colony(tmp_path)
    st = add_token(col)
    for i in range(40):
        trade(col, st, f"w{i}", sol=1.0)
    size, why = col.risk.size(st, 0.9)
    eq = col.treasury.equity(col.market)
    assert 0 < size <= eq * col.cfg.max_position_pct
    assert size <= eq * col.cfg.risk_per_trade_pct / col.cfg.assumed_worst_loss + 1e-9
    assert size <= st.real_sol * col.cfg.max_curve_impact_pct + 1e-9


def test_fear_shrinks_size_and_raises_bar(tmp_path):
    col = make_colony(tmp_path)
    st = add_token(col)
    for i in range(40):
        trade(col, st, f"w{i}", sol=1.0)
    healthy_size, _ = col.risk.size(st, 0.9)
    healthy_thr = col.risk.entry_threshold()
    col.treasury.cash = 0.65   # big drawdown, still alive
    scared_size, _ = col.risk.size(st, 0.9)
    assert col.risk.entry_threshold() > healthy_thr
    assert scared_size < healthy_size * 0.6


def test_exposure_cap_blocks_new_buys(tmp_path):
    col = make_colony(tmp_path, min_position_sol=0.005)
    st = add_token(col)
    for i in range(40):
        trade(col, st, f"w{i}", sol=1.0)
    col.treasury.reserve(0.25)   # whole exposure budget already committed
    size, why = col.risk.size(st, 0.9)
    assert size == 0 and "exposure" in why


def test_cooldown_after_losing_streak(tmp_path):
    col = make_colony(tmp_path)
    for i in range(col.cfg.max_consecutive_losses):
        col.treasury.positions[f"L{i}"] = Position(f"L{i}", "L", 100, 100, 0.05, 1, 0, 1)
        col.treasury.reduce(f"L{i}", 100, 0.01, 0, col.clock.now(), "test")
    ok, why = col.risk.can_trade()
    assert not ok and "cooling" in why


# ---- scam detector ---------------------------------------------------------------------------
def test_dev_dump_is_vetoed(tmp_path):
    col = make_colony(tmp_path)
    st = add_token(col)
    for i in range(20):
        trade(col, st, f"w{i}", sol=0.3)
    trade(col, st, "dev", sell_tokens=st.balances["dev"] * 0.6)
    vote = asyncio.run(col.scam.evaluate(st))
    assert vote.veto


def test_serial_launcher_is_vetoed(tmp_path):
    col = make_colony(tmp_path)
    for i in range(3):
        st = add_token(col, mint=f"M{i}", creator="scammer", ts=1000 + i * 60)
    vote = asyncio.run(col.scam.evaluate(st))
    assert vote.veto and any("serial" in r for r in vote.reasons)


def test_bundle_is_vetoed(tmp_path):
    col = make_colony(tmp_path)
    st = add_token(col, ts=1000)
    for i in range(6):
        trade(col, st, f"bundle{i}", sol=1.5, ts=1000.5)
    vote = asyncio.run(col.scam.evaluate(st))
    assert vote.veto


def test_council_refuses_to_trade_blind(tmp_path):
    from colony.models import Vote
    col = make_colony(tmp_path)
    votes = [Vote("scam_detector", 0, 0), Vote("a", 1, 1), Vote("b", 1, 1), Vote("c", 1, 1)]
    d = col.council.decide("M", votes, 0.3, "scam_detector")
    assert not d.buy and "blind" in d.reason


# ---- survival ------------------------------------------------------------------------------------
def test_death_liquidates_and_leaves_tombstone(tmp_path):
    col = make_colony(tmp_path, persist=True)
    st = add_token(col)
    for i in range(30):
        trade(col, st, f"w{i}", sol=0.5)
    pos = Position(st.mint, "TST", 1_000_000, 1_000_000, 0.05, st.price, col.clock.now(), st.price)
    col.treasury.positions[st.mint] = pos
    col.treasury.cash = col.cfg.death_floor_sol - 0.2    # catastrophic loss
    asyncio.run(col.periodic(col.clock.now() + 5))
    assert col.treasury.dead
    assert not col.treasury.positions, "death must liquidate every position"
    assert col.tombstone.exists()
    ok, _ = col.risk.can_trade()
    assert not ok
    with pytest.raises(ColonyDead):
        Colony(col.cfg, NullFeed(), persist=True)


def test_stop_loss_fires(tmp_path):
    col = make_colony(tmp_path)
    st = add_token(col)
    for i in range(30):
        trade(col, st, f"w{i}", sol=0.5)
    col.treasury.positions[st.mint] = Position(st.mint, "TST", 1e6, 1e6, 0.05, st.price, col.clock.now(), st.price)
    for i in range(8):
        trade(col, st, f"w{i}", sell_tokens=st.balances[f"w{i}"])
    plan = col.pm.exit_plan(st.mint)
    assert plan and plan[0] == 1.0 and "stop loss" in plan[1]


def test_full_simulation_survives_and_respects_limits(tmp_path):
    cfg = make_cfg(tmp_path)
    col = Colony(cfg, SimFeed(seed=11, duration_s=3 * 3600), persist=False)
    s = asyncio.run(col.run())
    assert not s["dead"]
    assert s["equity"] > cfg.death_floor_sol
    assert s["max_exposure_pct"] <= cfg.max_exposure_pct * 100 + 1e-6
    assert s["trades"] > 0
    assert s["open_positions"] == 0
