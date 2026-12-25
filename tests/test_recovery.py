"""Crashes, restarts and orders that go wrong. The live executor is always a fake: no network, no wallet."""
import asyncio
import importlib
import json
import pkgutil
import subprocess

import pytest

import colony as package
from colony.colony import Colony
from colony.execution.paper import Fill
from colony.models import Position, Vote
from tests.test_colony import NullFeed, add_token, make_cfg, make_colony, trade


class FakeChain:
    """Stands in for LiveExecutor: a wallet we control."""
    live = True

    def __init__(self, sol=1.0, tokens=None, fill=None, down=False):
        self.sol, self.tokens, self.fill, self.down = sol, tokens or {}, fill, down

    async def sol_balance(self):
        if self.down:
            raise RuntimeError("rpc down")
        return self.sol

    async def token_balance(self, mint):
        if self.down:
            raise RuntimeError("rpc down")
        return self.tokens.get(mint, 0.0)

    async def buy(self, mint, sol):
        return self.fill

    async def close(self):
        pass


def live_like(tmp_path, chain, persist=True, **kw):
    return Colony(make_cfg(tmp_path, **kw), NullFeed(), executor=chain, persist=persist)


def held(mint="M1", tokens=1e6, cost=0.05):
    return Position(mint, "TST", tokens, tokens, cost, 3e-8, 1000.0, 3e-8)


def busy_token(col, mint="M1"):
    st = add_token(col, mint=mint)
    for i in range(40):
        trade(col, st, f"w{i}", sol=1.0)
    return st


def eager(col):
    """Make every analyst vote yes, so evaluate() always reaches the order."""
    async def yes(agent, st):
        return Vote(agent.name, 1.0, 1.0, reasons=["test"])
    col._vote = yes


# ---- the repo itself ---------------------------------------------------------------------
def test_every_module_imports():
    for m in pkgutil.walk_packages(package.__path__, "colony."):
        if not m.name.endswith("__main__"):
            importlib.import_module(m.name)


def test_gitignore_hides_runtime_data_but_not_the_data_package():
    def ignored(path):
        r = subprocess.run(["git", "check-ignore", "-q", "--no-index", path])
        if r.returncode > 1:
            pytest.skip("not a git checkout")
        return r.returncode == 0
    assert ignored("data/state-live.json") and ignored(".env")
    assert not ignored("colony/data/pumpportal.py")


# ---- restart ----------------------------------------------------------------------------------
def test_sell_in_flight_at_crash_is_managed_again(tmp_path):
    col = make_colony(tmp_path, persist=True)
    pos = held()
    pos.closing = True
    col.treasury.positions["M1"] = pos
    col.save_state()
    assert Colony(col.cfg, NullFeed(), persist=True).treasury.positions["M1"].closing is False


def test_paper_restart_returns_money_reserved_for_an_unfinished_buy(tmp_path):
    col = make_colony(tmp_path, persist=True)
    col.treasury.reserve(0.04)
    col.pending["M1"] = {"symbol": "TST", "sol": 0.04, "price": 3e-8, "ts": 1.0}
    col.save_state()
    again = Colony(col.cfg, NullFeed(), persist=True)
    asyncio.run(again.reconcile())
    assert again.treasury.cash == pytest.approx(1.0) and not again.pending


def test_live_restart_adopts_a_buy_that_landed(tmp_path):
    col = live_like(tmp_path, FakeChain())
    col.treasury.reserve(0.04)
    col.pending["M1"] = {"symbol": "TST", "sol": 0.04, "price": 3e-8, "ts": 1.0}
    col.save_state()
    again = live_like(tmp_path, FakeChain(tokens={"M1": 5e5}))
    asyncio.run(again.reconcile())
    assert again.treasury.positions["M1"].tokens == 5e5
    assert again.treasury.cash == pytest.approx(0.96)


def test_live_restart_trusts_the_wallet_over_the_books(tmp_path):
    col = live_like(tmp_path, FakeChain(sol=0.7, tokens={"SHRUNK": 4e5}))
    col.treasury.positions = {"GONE": held("GONE"), "SHRUNK": held("SHRUNK")}
    asyncio.run(col.reconcile())
    assert list(col.treasury.positions) == ["SHRUNK"]
    assert col.treasury.positions["SHRUNK"].tokens == 4e5
    assert col.treasury.losses == 1
    assert col.treasury.cash == pytest.approx(0.7 - col.cfg.fee_reserve_sol)


def test_live_refuses_to_start_when_the_chain_is_unreachable(tmp_path):
    col = live_like(tmp_path, FakeChain(down=True))
    with pytest.raises(RuntimeError, match="rpc down"):
        asyncio.run(col.reconcile())


def test_restart_does_not_die_while_waiting_for_prices(tmp_path):
    col = make_colony(tmp_path)
    col.treasury.cash = 0.45                      # below the floor only because M1 has no price yet
    col.treasury.positions["M1"] = held(cost=0.15)
    now = 2000.0
    col.clock.advance_to(now)
    col.started_ts = now
    col.overseer.check()
    assert not col.treasury.dead
    col.clock.advance_to(now + col.cfg.restart_grace_seconds + 1)
    col.overseer.check()
    assert col.treasury.dead, "the grace period must end"


# ---- orders that fail -----------------------------------------------------------------------------
def test_pending_buy_is_on_disk_before_the_order_goes_out(tmp_path):
    seen = {}

    class Spy(FakeChain):
        async def buy(self, mint, sol):
            seen.update(json.loads(col.state_file.read_text())["pending"])
            return Fill(True, 1e6, sol, 0.0)

    col = live_like(tmp_path, Spy())
    eager(col)
    st = busy_token(col)
    asyncio.run(col.evaluate(st.mint))
    assert st.mint in seen and st.mint in col.treasury.positions and not col.pending
    assert col.treasury.trades_today == 1 and col.treasury.reserved == pytest.approx(0)


def test_failed_buy_that_landed_anyway_is_kept(tmp_path):
    chain = FakeChain(tokens={"M1": 7e5}, fill=Fill(False, error="not confirmed in 45s"))
    col = live_like(tmp_path, chain)
    eager(col)
    st = busy_token(col)
    asyncio.run(col.evaluate(st.mint))
    assert col.treasury.positions["M1"].tokens == 7e5
    assert col.treasury.reserved == pytest.approx(0) and col.order_failures == 0


def test_unknown_fill_pauses_and_keeps_the_record(tmp_path):
    col = live_like(tmp_path, FakeChain(fill=Fill(False, error="timeout"), down=True))
    eager(col)
    st = busy_token(col)
    asyncio.run(col.evaluate(st.mint))
    assert col.paused and st.mint in col.pending


def test_repeated_order_failures_pause_new_buys(tmp_path):
    col = live_like(tmp_path, FakeChain(fill=Fill(False, error="no route")), max_order_failures=3)
    eager(col)
    st = busy_token(col)
    for _ in range(3):
        assert not col.paused
        asyncio.run(col.evaluate(st.mint))
    assert col.paused and col.treasury.cash == pytest.approx(1.0) and not col.pending


def test_daily_trade_limit_resets_with_the_day(tmp_path):
    col = make_colony(tmp_path, max_trades_per_day=2)
    col.clock.advance_to(86400 * 10 + 5)
    col.overseer.check()
    col.treasury.trades_today = 2
    ok, why = col.risk.can_trade()
    assert not ok and "daily trade limit" in why
    col.clock.advance_to(86400 * 11 + 5)
    col.overseer.check()
    assert col.risk.can_trade()[0]


def test_buys_in_flight_count_towards_the_position_limit(tmp_path):
    col = make_colony(tmp_path, max_open_positions=1)
    col.pending["M1"] = {"symbol": "TST", "sol": 0.01, "price": 1, "ts": 1}
    assert not col.risk.can_trade()[0]


def test_telegram_set_survives_garbage(tmp_path):
    from colony.telegram import TelegramController
    col = make_colony(tmp_path)
    col.cfg.telegram_allowed_chat_ids = "111"
    assert "❌" in TelegramController(col.cfg, col).handle(111, "/set death_floor_sol lots")
