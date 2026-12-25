"""Telegram control panel. Long-polls the Bot API directly (no extra dependency).

Only chat IDs listed in COLONY_TELEGRAM_ALLOWED_CHAT_IDS can control the colony; anyone
else gets their chat ID back so you can authorise yourself and nothing more."""
from __future__ import annotations

import asyncio
import logging
import time

import httpx

log = logging.getLogger("telegram")

# Settings the operator may change at runtime. Everything is re-validated, so the survival
# guards in Config.validate() still apply. Death floor may only go UP (safer), never down.
SETTABLE = {
    "entry_threshold", "stop_loss_pct", "take_profits", "trailing_stop_pct", "max_hold_seconds",
    "stale_seconds", "max_open_positions", "risk_per_trade_pct", "max_position_pct", "max_exposure_pct",
    "min_position_sol", "daily_loss_limit_pct", "death_floor_sol", "arena_auto_promote",
    "telegram_status_every_seconds", "max_trades_per_day",
}

HELP = """🐜 Colony control
/status – health, equity, fear
/positions – open positions
/trades [n] – recent closed trades
/agents – agent reputations
/arena – strategy tournament leaderboard
/keys – API key pool health
/config – current risk settings
/set <key> <value> – change a setting
/pause – stop opening new trades
/resume – resume trading
/sellall confirm – market-sell every position now
/stop confirm – sell everything and shut down"""


class TelegramController:
    def __init__(self, cfg, colony):
        self.cfg = cfg
        self.colony = colony
        self.token = cfg.telegram_bot_token
        self.allowed = {int(x) for x in cfg.telegram_allowed_chat_ids.replace(" ", "").split(",") if x}
        self.base = f"https://api.telegram.org/bot{self.token}"
        self.http = httpx.AsyncClient(timeout=40)
        self.outbox: asyncio.Queue = asyncio.Queue(maxsize=500)
        self.offset = 0
        self.tasks: list[asyncio.Task] = []

    # ---- outbound -----------------------------------------------------------------------
    def send(self, text: str, chat_id: int | None = None) -> None:
        targets = [chat_id] if chat_id else list(self.allowed)
        for c in targets:
            try:
                self.outbox.put_nowait((c, text[:4000]))
            except asyncio.QueueFull:
                pass

    async def _sender(self):
        while True:
            chat, text = await self.outbox.get()
            try:
                r = await self.http.post(f"{self.base}/sendMessage",
                                         json={"chat_id": chat, "text": text, "disable_web_page_preview": True})
                if r.status_code == 429:
                    await asyncio.sleep(float(r.json().get("parameters", {}).get("retry_after", 3)))
                    await self.outbox.put((chat, text))
            except Exception as e:
                log.debug("send failed: %s", e)
            await asyncio.sleep(1.05)   # Telegram: about 1 msg/sec per chat

    # ---- inbound ------------------------------------------------------------------------
    async def _poller(self):
        while True:
            try:
                r = await self.http.get(f"{self.base}/getUpdates", params={"timeout": 30, "offset": self.offset})
                for upd in r.json().get("result", []):
                    self.offset = upd["update_id"] + 1
                    msg = upd.get("message") or {}
                    text = (msg.get("text") or "").strip()
                    chat = (msg.get("chat") or {}).get("id")
                    if text and chat is not None:
                        reply = self.handle(chat, text)
                        if reply:
                            self.send(reply, chat)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.warning("telegram poll failed: %s", e)
                await asyncio.sleep(5)

    def start(self):
        if not self.allowed:
            log.warning("telegram: no allowed chat IDs set. Message your bot to get your chat ID, then set "
                        "COLONY_TELEGRAM_ALLOWED_CHAT_IDS.")
        self.tasks = [asyncio.create_task(self._poller()), asyncio.create_task(self._sender())]
        self.send("🐜 Colony online.\n" + self.colony.status_text())

    async def close(self):
        for t in self.tasks:
            t.cancel()
        await self.http.aclose()

    # ---- commands (pure: easy to test) -----------------------------------------------------
    def handle(self, chat_id: int, text: str) -> str:
        if chat_id not in self.allowed:
            log.warning("unauthorised telegram chat %s: %r", chat_id, text[:50])
            return f"⛔ Not authorised. Your chat ID is {chat_id}. Add it to COLONY_TELEGRAM_ALLOWED_CHAT_IDS."
        parts = text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]
        col = self.colony
        t, m = col.treasury, col.market
        if cmd in ("/start", "/help"):
            return HELP
        if cmd == "/status":
            return col.status_text()
        if cmd == "/positions":
            if not t.positions:
                return "No open positions."
            now = col.clock.now()
            lines = []
            for p in t.positions.values():
                st = m.tokens.get(p.mint)
                r = st.price / p.entry_price - 1 if st else -1
                lines.append(f"{p.symbol}: cost {p.cost_sol:.4f} | value {t.liquidation_value(p, m):.4f} | "
                             f"{r:+.0%} | {int(now - p.opened_ts)}s | TPs {p.tp_hits}\nhttps://pump.fun/coin/{p.mint}")
            return "\n\n".join(lines)
        if cmd == "/trades":
            n = int(args[0]) if args and args[0].isdigit() else 10
            h = t.history[-n:]
            if not h:
                return "No closed trades yet."
            return "\n".join(f"{'💰' if x['pnl'] > 0 else '🔻'} {x['symbol']} {x['pnl']:+.4f} ({x['ret']:+.0%}) "
                             f"{int(x['held_s'])}s – {x['reason']}" for x in reversed(h))
        if cmd == "/agents":
            reps = sorted(col.council.reputation.items(), key=lambda kv: -kv[1])
            return ("Reputation (trust weight):\n" + "\n".join(f"{k}: {v:.2f}" for k, v in reps) +
                    f"\n\nGeneration {col.generation} | blacklisted devs: {len(col.scam.blacklist)}")
        if cmd == "/arena":
            lines = [f"🏟 Strategy arena ({col.arena.promotions} promotions)"]
            for s, f in col.arena.leaderboard():
                g = s.genome
                ema = f"{s.fitness_ema:+.3f}" if s.fitness_ema is not None else "new"
                lines.append(f"{'⭐' if s.live else '  '}{s.name}: now {f:+.3f} | avg {ema} | {s.trades} tr | "
                             f"thr {g.threshold:.2f} SL {g.stop_loss:.0%} TP {g.tp1:.0%}/{g.tp2:.0%} "
                             f"hold {int(g.max_hold)}s")
            return "\n".join(lines)
        if cmd == "/keys":
            return "\n".join(f"{k}: {v['healthy']}/{v['keys']} healthy, {v['calls']} calls, {v['errors']} errors"
                             for k, v in col.providers.pool_stats().items())
        if cmd == "/config":
            return "\n".join(f"{k} = {getattr(self.cfg, k)}" for k in sorted(SETTABLE))
        if cmd == "/set":
            if len(args) != 2:
                return "Usage: /set <key> <value>"
            key, val = args
            if key not in SETTABLE:
                return f"❌ {key} can't be changed from Telegram."
            try:
                if key == "death_floor_sol" and float(val) < self.cfg.death_floor_sol:
                    return "❌ The death floor can only be raised, never lowered."
                col.apply_override(key, val)
            except (ValueError, TypeError) as e:
                return f"❌ rejected: {e}"
            return f"✅ {key} = {getattr(self.cfg, key)}"
        if cmd == "/pause":
            col.paused = True
            col.save_state()
            return "⏸ Paused. No new trades; open positions are still managed."
        if cmd == "/resume":
            if t.dead:
                return "💀 The colony is dead. It can't be resumed."
            col.paused = False
            col.order_failures = 0
            col.save_state()
            return "▶️ Resumed."
        if cmd == "/sellall":
            if args[:1] != ["confirm"]:
                return "⚠️ This market-sells every position. Send: /sellall confirm"
            col.liquidate_requested = True
            col.paused = True
            col.save_state()
            return f"🔴 Selling {len(t.positions)} position(s). Colony paused. /resume to trade again."
        if cmd == "/stop":
            if args[:1] != ["confirm"]:
                return "⚠️ This sells everything and shuts the colony down. Send: /stop confirm"
            col.liquidate_requested = True
            col.stop_requested = True
            return "🛑 Liquidating and shutting down."
        return "Unknown command. /help"
