import asyncio
import time

from colony.arena import Genome
from colony.config import Config
from colony.data.keypool import KeyPool
from colony.telegram import TelegramController
from tests.test_colony import NullFeed, add_token, make_colony, trade

OWNER = 111


def controller(col):
    col.cfg.telegram_allowed_chat_ids = str(OWNER)
    return TelegramController(col.cfg, col)


# ---- key pool ------------------------------------------------------------------------
def test_keypool_round_robin_and_rest():
    p = KeyPool("x", ["a", "b", "c"], rps=100)
    got = [p.acquire() for _ in range(3)]
    assert sorted(got) == ["a", "b", "c"]
    p.report("a", 429)
    p.report("b", 401)
    for _ in range(5):
        assert p.acquire() == "c"
    assert p.stats()["healthy"] == 1


def test_keypool_rate_limit_and_exhaustion():
    p = KeyPool("x", ["only"], rps=1)
    assert p.acquire() == "only"
    assert p.acquire() is None       # bucket empty -> caller abstains, never blocks


def test_keypool_from_csv_dedupes():
    p = KeyPool.from_csv("x", "a, b,,a", "c")
    assert len(p) == 3


# ---- telegram ---------------------------------------------------------------------------
def test_strangers_cannot_control(tmp_path):
    col = make_colony(tmp_path)
    tg = controller(col)
    reply = tg.handle(999, "/sellall confirm")
    assert "Not authorised" in reply and "999" in reply
    assert not col.liquidate_requested


def test_pause_blocks_trading(tmp_path):
    col = make_colony(tmp_path)
    tg = controller(col)
    tg.handle(OWNER, "/pause")
    ok, why = col.risk.can_trade()
    assert not ok and "paused" in why
    tg.handle(OWNER, "/resume")
    assert col.risk.can_trade()[0]


def test_sellall_requires_confirmation_and_liquidates(tmp_path):
    from colony.models import Position
    col = make_colony(tmp_path)
    tg = controller(col)
    st = add_token(col)
    for i in range(30):
        trade(col, st, f"w{i}", sol=0.5)
    col.treasury.positions[st.mint] = Position(st.mint, "TST", 1e6, 1e6, 0.05, st.price, col.clock.now(), st.price)
    assert "confirm" in tg.handle(OWNER, "/sellall")
    assert not col.liquidate_requested
    tg.handle(OWNER, "/sellall confirm")
    asyncio.run(col.periodic(col.clock.now() + 2))
    assert not col.treasury.positions and col.paused


def test_set_validates_and_protects_death_floor(tmp_path):
    col = make_colony(tmp_path)
    tg = controller(col)
    assert "✅" in tg.handle(OWNER, "/set stop_loss_pct 0.1")
    assert col.cfg.stop_loss_pct == 0.1
    assert "❌" in tg.handle(OWNER, "/set max_exposure_pct 0.9")      # reckless -> rejected
    assert col.cfg.max_exposure_pct == 0.25
    assert "❌" in tg.handle(OWNER, "/set death_floor_sol 0.1")      # lowering -> refused
    assert "✅" in tg.handle(OWNER, "/set death_floor_sol 0.7")
    assert "❌" in tg.handle(OWNER, "/set wallet_private_key x")


def test_info_commands_respond(tmp_path):
    col = make_colony(tmp_path)
    tg = controller(col)
    for cmd in ("/help", "/status", "/positions", "/trades", "/agents", "/arena", "/keys", "/config"):
        assert tg.handle(OWNER, cmd)


# ---- arena -----------------------------------------------------------------------------------
def test_genome_mutation_stays_in_bounds():
    import random
    from colony.arena import BOUNDS
    g = Genome(0.35, 0.15, 0.25, 0.7, 0.5, 0.12, 420, 0.05)
    rng = random.Random(0)
    for _ in range(200):
        g = g.mutate(rng, 0.5)
        for k, (lo, hi) in BOUNDS.items():
            assert lo <= getattr(g, k) <= hi
        assert sum(f for _, f in [tuple(map(float, x.split(":"))) for x in g.take_profits_str().split(",")]) <= 1.0


def test_arena_never_promotes_a_loser(tmp_path):
    col = make_colony(tmp_path)
    a = col.arena
    for s in a.strategies:
        s.rounds = 3
    champ = a.strategies[1]
    champ.fitness_ema, a.live.fitness_ema = -0.01, -0.5
    for s in a.strategies[2:]:
        s.fitness_ema = -0.6
    a._equity = lambda s: 0.9
    a.tournament(col.clock.now())
    assert a.promotions == 0


def test_promotion_applies_champion_to_live_config(tmp_path):
    col = make_colony(tmp_path)
    s = col.arena.strategies[1]
    s.genome = Genome(0.5, 0.1, 0.3, 0.6, 0.8, 0.1, 300, 0.05)
    col.arena.promote(s)
    assert col.cfg.entry_threshold == 0.5 and col.cfg.stop_loss_pct == 0.1
    assert col.cfg.take_profit_levels[0] == (0.3, 0.6)
    assert s.live and col.overrides["stop_loss_pct"] == 0.1
