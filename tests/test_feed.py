"""The live price feed, against a small websocket server on this computer."""
import asyncio
import json

import pytest

from colony.data.pumpportal import PumpPortalFeed, ReplayFeed
from colony.models import Tick, TokenCreated, TradeEvent

websockets = pytest.importorskip("websockets")

CREATE = {"txType": "create", "mint": "M1", "name": "Dog", "symbol": "DOG", "traderPublicKey": "dev",
          "vSolInBondingCurve": 30.5, "vTokensInBondingCurve": 1.05e9, "initialBuy": 1e7, "solAmount": 0.5}
BUY = {"txType": "buy", "mint": "M1", "traderPublicKey": "a", "solAmount": 1, "tokenAmount": 3e7,
       "newTokenBalance": 3e7, "vSolInBondingCurve": 31.5, "vTokensInBondingCurve": 1.02e9}


async def next_event(feed):
    async for ev in feed:
        if not isinstance(ev, Tick):
            return ev


def test_feed_reads_trades_and_comes_back_after_a_drop(tmp_path):
    connections = []

    async def server(ws):
        asked = []
        connections.append(asked)
        async for raw in ws:
            msg = json.loads(raw)
            asked.append(msg)
            if msg["method"] == "subscribeNewToken" and len(connections) == 1:
                await ws.send("not json")
                await ws.send(json.dumps({"txType": "buy", "mint": "M0"}))  # half a message
                await ws.send(json.dumps(CREATE))
            if msg["method"] == "subscribeTokenTrade":
                await ws.send(json.dumps(BUY))
                if len(connections) == 1:
                    await ws.close()

    async def run():
        async with websockets.serve(server, "127.0.0.1", 0) as srv:
            port = srv.sockets[0].getsockname()[1]
            feed = PumpPortalFeed(f"ws://127.0.0.1:{port}", record_path=tmp_path / "feed.jsonl", tick_seconds=0.05)
            created = await asyncio.wait_for(next_event(feed), 5)
            assert isinstance(created, TokenCreated) and created.info.symbol == "DOG" and created.initial_trade.is_buy
            feed.subscribe(["M1"])
            first = await asyncio.wait_for(next_event(feed), 5)
            # The server hung up after that trade. The feed reconnects and asks for the same token again.
            second = await asyncio.wait_for(next_event(feed), 10)
            assert isinstance(first, TradeEvent) and isinstance(second, TradeEvent)
            await feed.close()
            await asyncio.sleep(0.05)
        assert connections[1] == [{"method": "subscribeNewToken"}, {"method": "subscribeTokenTrade", "keys": ["M1"]}]

        replayed = [ev async for ev in ReplayFeed(tmp_path / "feed.jsonl") if not isinstance(ev, Tick)]
        assert [type(ev) for ev in replayed] == [TokenCreated, TradeEvent, TradeEvent]

    asyncio.run(run())
