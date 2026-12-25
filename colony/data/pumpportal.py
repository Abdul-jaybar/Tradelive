"""Live pump.fun stream via PumpPortal's free websocket (wss://pumpportal.fun/api/data)."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from ..models import Tick, TokenCreated, TokenInfo, Trade, TradeEvent

log = logging.getLogger("feed")


def parse_message(msg: dict, recv_ts: float):
    """Turn a PumpPortal message into a feed event (or None)."""
    tx = msg.get("txType")
    if tx not in ("create", "buy", "sell"):
        return None
    try:
        mint = msg["mint"]
        v_sol = float(msg["vSolInBondingCurve"])
        v_tok = float(msg["vTokensInBondingCurve"])
        trader = msg.get("traderPublicKey", "")
        if tx == "create":
            info = TokenInfo(
                mint=mint, name=msg.get("name", ""), symbol=msg.get("symbol", ""),
                uri=msg.get("uri", ""), creator=trader, created_ts=recv_ts,
                bonding_curve=msg.get("bondingCurveKey", ""), extra={"pool": msg.get("pool")},
            )
            initial = None
            if float(msg.get("initialBuy") or 0) > 0:
                initial = Trade(mint, trader, True, float(msg.get("solAmount") or 0),
                                float(msg["initialBuy"]), v_sol, v_tok, recv_ts,
                                float(msg["initialBuy"]), msg.get("signature", ""))
            return TokenCreated(info, initial)
        nb = msg.get("newTokenBalance")
        return TradeEvent(Trade(
            mint, trader, tx == "buy", float(msg.get("solAmount") or 0), float(msg.get("tokenAmount") or 0),
            v_sol, v_tok, recv_ts, float(nb) if nb is not None else None, msg.get("signature", ""),
        ))
    except (KeyError, TypeError, ValueError) as e:
        log.debug("bad message %s: %s", e, msg)
        return None


class PumpPortalFeed:
    """Async iterator of feed events. Subscribes to every new token and its trades."""

    def __init__(self, url: str, record_path: Path | None = None, tick_seconds: float = 1.0, api_key: str = ""):
        self.url = f"{url}?api-key={api_key}" if api_key else url
        self.trade_messages = 0   # metered by PumpPortal
        self.record_path = record_path
        self.tick_seconds = tick_seconds
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=100_000)
        self.watched: set[str] = set()
        self._ws = None
        self._task: asyncio.Task | None = None
        self._outbox: asyncio.Queue = asyncio.Queue()

    def subscribe(self, mints: list[str]) -> None:
        new = [m for m in mints if m not in self.watched]
        if new:
            self.watched.update(new)
            self._outbox.put_nowait({"method": "subscribeTokenTrade", "keys": new})

    def unsubscribe(self, mints: list[str]) -> None:
        gone = [m for m in mints if m in self.watched]
        if gone:
            self.watched.difference_update(gone)
            self._outbox.put_nowait({"method": "unsubscribeTokenTrade", "keys": gone})

    async def _run(self):
        import websockets

        backoff = 1.0
        rec = open(self.record_path, "a") if self.record_path else None
        while True:
            try:
                async with websockets.connect(self.url, ping_interval=20, max_size=2**22) as ws:
                    self._ws = ws
                    log.info("connected to PumpPortal%s", "" if "api-key" in self.url else
                             " (no API key: new launches only, NO trade data; set COLONY_PUMPPORTAL_API_KEY)")
                    await ws.send(json.dumps({"method": "subscribeNewToken"}))
                    if self.watched:
                        await ws.send(json.dumps({"method": "subscribeTokenTrade", "keys": list(self.watched)}))
                    backoff = 1.0
                    sender = asyncio.create_task(self._sender(ws))
                    try:
                        async for raw in ws:
                            ts = time.time()
                            try:
                                msg = json.loads(raw)
                            except json.JSONDecodeError:
                                continue
                            if rec:
                                rec.write(json.dumps({"ts": ts, "msg": msg}) + "\n")
                            ev = parse_message(msg, ts)
                            if isinstance(ev, TradeEvent):
                                self.trade_messages += 1
                            elif "txType" not in msg and msg.get("message") or msg.get("errors"):
                                log.info("pumpportal: %s", msg.get("message") or msg.get("errors"))
                            if ev is not None:
                                await self.queue.put(ev)
                    finally:
                        sender.cancel()
            except asyncio.CancelledError:
                break
            except Exception as e:  # network blips are expected; reconnect
                log.warning("feed disconnected (%s); reconnecting in %.0fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30)
        if rec:
            rec.close()

    async def _sender(self, ws):
        while True:
            msg = await self._outbox.get()
            await ws.send(json.dumps(msg))

    def __aiter__(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run())
        return self

    async def __anext__(self):
        try:
            return await asyncio.wait_for(self.queue.get(), timeout=self.tick_seconds)
        except asyncio.TimeoutError:
            return Tick(time.time())

    async def close(self):
        if self._task:
            self._task.cancel()


class ReplayFeed:
    """Replays a file recorded with COLONY_RECORD_FEED=true, in simulated time."""

    def __init__(self, path: Path):
        self.path = path
        self.watched: set[str] = set()

    def subscribe(self, mints):
        self.watched.update(mints)

    def unsubscribe(self, mints):
        self.watched.difference_update(mints)

    async def _gen(self):
        last_tick = None
        with open(self.path) as f:
            for line in f:
                rec = json.loads(line)
                ts = rec["ts"]
                if last_tick is None:
                    last_tick = ts
                while ts - last_tick >= 1.0:
                    last_tick += 1.0
                    yield Tick(last_tick)
                ev = parse_message(rec["msg"], ts)
                if ev is not None:
                    yield ev
                    await asyncio.sleep(0)

    def __aiter__(self):
        return self._gen().__aiter__()

    async def close(self):
        pass
