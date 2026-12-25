"""The Colony: orchestrates the agent network around one shared treasury."""
from __future__ import annotations

import asyncio
import json
import logging
import random
from pathlib import Path

from .agents.flow import WhaleWatcher
from .agents.overseer import Overseer
from .agents.position_manager import PositionManager
from .agents.risk_manager import RiskManager
from .agents.scam_detector import ScamDetector
from .agents.scout import Scout
from .agents.sentiment import SentimentScout
from .agents.technicals import DEFAULT_GENOMES, TechnicalAnalyst, mutate
from .clock import Clock
from .data.providers import Providers
from .execution.paper import PaperExecutor
from .arena import Arena
from .learning import Council, ShadowBook, ShadowEntry
from .market import Market
from .models import Position, Tick, TokenCreated, TradeEvent, Vote
from .treasury import Treasury

log = logging.getLogger("colony")


class ColonyDead(RuntimeError):
    pass


class Colony:
    def __init__(self, cfg, feed, providers: Providers | None = None, executor=None,
                 persist: bool | None = None, revive: bool = False, seed: int = 0):
        self.cfg = cfg
        self.feed = feed
        self.persist = cfg.mode != "sim" if persist is None else persist
        self.clock = Clock(simulated=cfg.mode == "sim")
        self.market = Market()
        self.treasury = Treasury(cfg)
        self.providers = providers or Providers(cfg, enabled=cfg.mode != "sim")
        if executor is None:
            if cfg.mode == "live":
                from .execution.live import LiveExecutor
                executor = LiveExecutor(cfg, self.market)
            else:
                executor = PaperExecutor(cfg, self.market)
        self.executor = executor
        self.rng = random.Random(seed)

        # ---- the agent network ----
        self.scout = Scout(self)
        self.scam = ScamDetector(self)
        self.techs = [TechnicalAnalyst(self, n, dict(g)) for n, g in DEFAULT_GENOMES.items()]
        self.whale = WhaleWatcher(self)
        self.sentiment = SentimentScout(self)
        self.risk = RiskManager(self)
        self.pm = PositionManager(self)
        self.overseer = Overseer(self)
        self.council = Council(cfg)
        self.shadow = ShadowBook()
        self.generation = 0

        self.busy: set[str] = set()
        # Buys sent but not yet settled, saved before the order goes out so a crash can't lose one.
        self.pending: dict[str, dict] = {}
        self.order_failures = 0
        self.tasks: set[asyncio.Task] = set()
        self.last_periodic = 0.0
        self.last_housekeeping = 0.0
        self.trades_opened = 0
        self.started_ts = 0.0
        self.data_messages_billed = 0
        # ---- control surface (Telegram) ----
        self.paused = False
        self.liquidate_requested = False
        self.stop_requested = False
        self.notifier = None
        self.overrides: dict = {}          # config changes from Telegram / arena promotions
        self.arena = Arena(self, seed)
        self.decisions = 0

        prefix = cfg.mode
        self.state_file = cfg.path / f"state-{prefix}.json"
        self.tombstone = cfg.path / f"TOMBSTONE-{prefix}"
        self.journal = cfg.path / f"journal-{prefix}.jsonl"
        if self.persist:
            if self.tombstone.exists() and not revive:
                raise ColonyDead(f"This colony died: {self.tombstone.read_text().strip()}\n"
                                 f"Delete {self.tombstone} or run with --revive to start a new generation.")
            if revive and self.tombstone.exists():
                self.tombstone.unlink()
                if self.state_file.exists():
                    self.state_file.rename(self.state_file.with_suffix(".dead.json"))
            self.load_state()

    # ---------------------------------------------------------------------------------
    @property
    def analysts(self):
        return [self.scam, *self.techs, self.whale, self.sentiment]

    def _spawn(self, coro):
        """Sim runs inline (deterministic). Live/paper run concurrently."""
        if self.cfg.mode == "sim":
            return coro
        task = asyncio.create_task(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return None

    async def run(self):
        log.info("colony awakens: %s mode, %.3f SOL treasury, death floor %.3f SOL",
                 self.cfg.mode, self.treasury.cash, self.cfg.death_floor_sol)
        await self.reconcile()
        try:
            async for ev in self.feed:
                await self.handle(ev)
                if (self.treasury.dead or self.stop_requested) and not self.treasury.positions and not self.tasks:
                    break
        finally:
            if self.tasks:
                await asyncio.gather(*self.tasks, return_exceptions=True)
            self.report()
            self.save_state()
        return self.summary()

    async def handle(self, ev) -> None:
        if isinstance(ev, TokenCreated):
            self.clock.advance_to(ev.info.created_ts)
            self.market.on_create(ev.info, ev.initial_trade)
            if self._worth_streaming(ev.info):
                self.feed.subscribe([ev.info.mint])
            else:
                self.market.tokens[ev.info.mint].vetoed = True
        elif isinstance(ev, TradeEvent):
            self.clock.advance_to(ev.trade.ts)
            if ev.trade.mint in self.treasury.positions and ev.trade.mint not in self.market.tokens:
                self._adopt(ev.trade)
            st = self.market.on_trade(ev.trade)
            if st is not None and ev.trade.mint in self.treasury.positions:
                self.scam.watch(st, ev.trade)
                await self.manage(ev.trade.mint)
        elif isinstance(ev, Tick):
            self.clock.advance_to(ev.ts)
        now = self.clock.now()
        if now - self.last_periodic >= 1.0:
            self.last_periodic = now
            await self.periodic(now)

    def _worth_streaming(self, info) -> bool:
        """Trade data costs SOL; don't pay to watch devs the colony already distrusts."""
        if info.creator in self.scam.blacklist:
            return False
        return self.market.launches_by(info.creator, info.created_ts - 6 * 3600) < 3

    def _charge_data_costs(self) -> None:
        n = getattr(self.feed, "trade_messages", 0)
        new = n - self.data_messages_billed
        if new > 0 and self.cfg.count_data_cost:
            cost = new * self.cfg.data_cost_per_message_sol
            self.treasury.cash -= cost
            self.treasury.fees_paid += cost
            self.treasury.data_cost += cost
        self.data_messages_billed = n

    def _adopt(self, trade) -> None:
        """Rebuild market state for a position restored from disk."""
        from .models import TokenInfo
        pos = self.treasury.positions[trade.mint]
        info = TokenInfo(trade.mint, pos.symbol, pos.symbol, "", "unknown", pos.opened_ts)
        self.market.on_create(info, None)

    async def periodic(self, now: float) -> None:
        if not self.started_ts:
            self.started_ts = now
        self._charge_data_costs()
        self.overseer.check()
        for mint in list(self.treasury.positions):
            await self.manage(mint)
        self.review_shadows(now)
        self.arena.tick()
        if self.liquidate_requested and not self.treasury.positions:
            self.liquidate_requested = False
            self.notify("✅ all positions closed")
        if not self.treasury.dead and not self.stop_requested:
            for mint in self.scout.ready(now):
                if mint not in self.busy:
                    c = self._spawn(self.evaluate(mint))
                    if c is not None:
                        await c
        if now - self.last_housekeeping >= 60:
            self.last_housekeeping = now
            keep = set(self.treasury.positions) | {e.mint for e in self.shadow.pending} | self.busy
            gone = self.market.forget(now, self.cfg.forget_after_seconds, keep)
            if gone:
                self.feed.unsubscribe(gone)
            # stop streaming trades for tokens too old to ever be bought
            old = [m for m, st in self.market.tokens.items()
                   if m not in keep and st.age(now) > self.cfg.max_token_age_seconds + 120]
            # and for duds that never got going (each streamed message costs SOL)
            old += [m for m, st in self.market.tokens.items()
                    if m not in keep and st.age(now) > self.cfg.dud_check_seconds
                    and len(st.trades) < self.cfg.dud_min_trades]
            self.feed.unsubscribe(old)
            self.save_state()

    # ---- decision pipeline ----------------------------------------------------------
    async def _vote(self, agent, st) -> Vote:
        try:
            return await asyncio.wait_for(agent.evaluate(st), timeout=self.cfg.provider_timeout + 2)
        except Exception as e:
            log.debug("%s failed on %s: %s", agent.name, st.info.symbol, e)
            return agent.abstain(f"error: {e}")

    async def evaluate(self, mint: str) -> None:
        st = self.market.tokens.get(mint)
        if st is None:
            return
        self.busy.add(mint)
        try:
            now = self.clock.now()
            st.evaluations += 1
            st.last_eval_ts = now
            votes = await asyncio.gather(*(self._vote(a, st) for a in self.analysts))
            decision = self.council.decide(mint, votes, self.risk.entry_threshold(), self.scam.name)
            self.decisions += 1
            if any(v.veto for v in votes):
                st.vetoed = True
            self.arena.on_decision(st, decision.score, st.vetoed)
            self.shadow.add(ShadowEntry(now + self.cfg.shadow_horizon_seconds, mint, st.price, votes, decision.buy))
            if not decision.buy:
                log.debug("pass %s: %s", st.info.symbol, decision.reason)
                return
            size, why = self.risk.size(st, decision.score)
            if size <= 0:
                log.info("council wanted %s (%+.2f) but risk manager blocked: %s", st.info.symbol, decision.score, why)
                return
            if not self.treasury.reserve(size):
                return
            self.pending[mint] = {"symbol": st.info.symbol, "sol": size, "price": st.price, "ts": now}
            self.save_state()
            fill = await self.executor.buy(mint, size)
            if not fill.ok or fill.tokens <= 0:
                log.warning("buy %s failed: %s", st.info.symbol, fill.error)
                await self._settle_failed_buy(mint)
                return
            self.pending.pop(mint, None)
            self.order_failures = 0
            st = self.market.tokens.get(mint) or st
            pos = Position(mint, st.info.symbol, fill.tokens, fill.tokens, fill.sol, st.price,
                           self.clock.now(), st.price,
                           voters={v.agent: v.score * v.confidence for v in votes if v.confidence > 0})
            self.treasury.open(pos, size, fill.sol, fill.fees)
            self.trades_opened += 1
            self.treasury.trades_today += 1
            self.save_state()
            top = sorted((v for v in votes if v.confidence > 0), key=lambda v: -abs(v.score * v.confidence))[:3]
            log.info("BUY %-8s %.4f SOL | consensus %+.2f (thr %.2f) | %s | %s", st.info.symbol, fill.sol,
                     decision.score, decision.threshold, why,
                     "; ".join(f"{v.agent}: {v.reasons[0]}" for v in top))
            self.notify(f"🟢 BUY {st.info.symbol} {fill.sol:.4f} SOL | consensus {decision.score:+.2f}\n"
                        f"{why}\nhttps://pump.fun/coin/{mint}")
            self._journal({"event": "buy", "mint": mint, "symbol": st.info.symbol, "sol": fill.sol,
                           "score": decision.score, "votes": [vars(v) for v in votes], "ts": self.clock.now()})
        finally:
            self.busy.discard(mint)

    async def _settle_failed_buy(self, mint: str) -> None:
        """A failed live buy may still have landed (e.g. it confirmed after we stopped waiting).
        Look at the chain before taking the money back; if we can't look, leave it for the next start."""
        rec = self.pending[mint]
        if self.executor.live:
            try:
                held = await self.executor.token_balance(mint)
            except Exception as e:
                log.error("can't check whether the %s buy landed (%s); pausing until a restart reconciles it",
                          rec["symbol"], e)
                self._pause(f"unknown fill on {rec['symbol']}: restart to reconcile")
                return
            if held > 0:
                self.treasury.reserved -= rec["sol"]
                self._adopt_fill(mint, held)
                return
        self.pending.pop(mint, None)
        self.treasury.release(rec["sol"])
        self.save_state()
        self.order_failures += 1
        if self.order_failures >= self.cfg.max_order_failures and not self.paused:
            self._pause(f"{self.order_failures} orders in a row failed")

    def _adopt_fill(self, mint: str, tokens: float) -> None:
        """Turn a pending buy whose tokens are really in the wallet into a managed position."""
        rec = self.pending.pop(mint)
        self.treasury.positions[mint] = Position(mint, rec["symbol"], tokens, tokens, rec["sol"], rec["price"],
                                                 rec["ts"], rec["price"])
        self.feed.subscribe([mint])
        log.warning("recovered buy of %s from the chain: %.0f tokens", rec["symbol"], tokens)
        self.notify(f"🔎 recovered {rec['symbol']}: the buy had gone through")
        self.save_state()

    def _pause(self, why: str) -> None:
        self.paused = True
        log.error("pausing new trades: %s", why)
        self.notify(f"⏸ Paused new trades: {why}. Open positions are still managed. /resume when fixed.")
        self.save_state()

    async def reconcile(self) -> None:
        """Run once at startup: make the books match reality after a crash or manual wallet changes.
        Every correction errs towards believing the colony owns less. In live mode an unreachable RPC
        raises, because trading on unverified books is trading blind."""
        t = self.treasury
        if not self.executor.live:
            for rec in self.pending.values():      # paper orders fill instantly or not at all
                t.cash += rec["sol"]
            self.pending.clear()
            self.save_state()
            return
        for mint in list(self.pending):
            held = await self.executor.token_balance(mint)
            if held > 0:
                self._adopt_fill(mint, held)
            else:
                t.cash += self.pending.pop(mint)["sol"]
        for mint, pos in list(t.positions.items()):
            held = await self.executor.token_balance(mint)
            if held <= 0:
                log.warning("%s is no longer in the wallet; booking it as closed for nothing", pos.symbol)
                rec = t.reduce(mint, pos.tokens, 0.0, 0.0, self.clock.now(), "missing on-chain at startup")
                self._journal({"event": "close", **rec})
            elif held < pos.tokens * 0.999:
                log.warning("%s: wallet holds %.0f tokens, books said %.0f; using the wallet", pos.symbol, held, pos.tokens)
                pos.tokens = held
        spendable = max(0.0, await self.executor.sol_balance() - self.cfg.fee_reserve_sol)
        if spendable < t.cash:
            log.warning("wallet can only spend %.4f SOL, books said %.4f; using the wallet", spendable, t.cash)
            t.cash = spendable
        self.save_state()

    async def manage(self, mint: str) -> None:
        plan = self.pm.exit_plan(mint)
        if plan is None:
            return
        frac, reason = plan
        pos = self.treasury.positions[mint]
        pos.closing = True
        c = self._spawn(self.sell(mint, frac, reason))
        if c is not None:
            await c

    async def sell(self, mint: str, frac: float, reason: str) -> None:
        pos = self.treasury.positions.get(mint)
        if pos is None:
            return
        try:
            sell_all = frac >= 0.999
            tokens = pos.tokens if sell_all else pos.tokens * frac
            fill = await self.executor.sell(mint, tokens, sell_all)
            if not fill.ok:
                log.warning("sell %s failed (%s); will retry", pos.symbol, fill.error)
                return
            rec = self.treasury.reduce(mint, pos.tokens if sell_all else fill.tokens, fill.sol, fill.fees,
                                       self.clock.now(), reason)
            if rec is None:
                log.info("SELL %-8s partial %.4f SOL | %s", pos.symbol, fill.sol, reason)
                self.notify(f"🟡 PARTIAL {pos.symbol} +{fill.sol:.4f} SOL | {reason}")
                return
            emoji = "+" if rec["pnl"] > 0 else "-"
            log.info("CLOSE %-7s %s%.4f SOL (%+.0f%%) | %s", pos.symbol, emoji, abs(rec["pnl"]), rec["ret"] * 100, reason)
            self.notify(f"{'💰' if rec['pnl'] > 0 else '🔻'} CLOSE {pos.symbol} {rec['pnl']:+.4f} SOL "
                        f"({rec['ret']:+.0%}) | {reason}\nequity {self.treasury.equity(self.market):.4f} SOL")
            self.council.learn_trade(rec["voters"], rec["ret"])
            self.council.prune({a.name for a in self.analysts})
            st = self.market.tokens.get(mint)
            if st is not None and ("scam" in reason or rec["ret"] < -0.5):
                self.scam.learn_rug(st, rec["ret"])
            self._journal({"event": "close", **rec})
            self.save_state()
        finally:
            p = self.treasury.positions.get(mint)
            if p is not None:
                p.closing = False

    # ---- learning --------------------------------------------------------------------
    def review_shadows(self, now: float) -> None:
        for e in self.shadow.due(now):
            st = self.market.tokens.get(e.mint)
            if st is None or e.price <= 0:
                continue
            ret = st.price / e.price - 1
            self.scam.learn_rug(st, ret)
            if not e.bought:
                self.council.learn_shadow(e.votes, ret)
            if self.shadow.reviews and self.shadow.reviews % self.cfg.evolve_every_reviews == 0:
                self.evolve()
        self.council.prune({a.name for a in self.analysts})

    def evolve(self) -> None:
        ranked = sorted(self.techs, key=lambda a: self.council.rep(a.name))
        worst, best = ranked[0], ranked[-1]
        rw, rb = self.council.rep(worst.name), self.council.rep(best.name)
        if rw < 0.75 and rb > rw * 1.25:
            self.generation += 1
            child = TechnicalAnalyst(self, f"tech_g{self.generation}", mutate(best.genome, self.rng))
            self.techs[self.techs.index(worst)] = child
            self.council.reputation.pop(worst.name, None)
            self.council.reputation[child.name] = 1.0
            log.info("evolution: %s (rep %.2f) dies, %s born from %s (rep %.2f)",
                     worst.name, rw, child.name, best.name, rb)
            self.notify(f"🧬 {worst.name} died (rep {rw:.2f}); {child.name} born from {best.name}")

    # ---- life & death ------------------------------------------------------------------
    def die(self, reason: str) -> None:
        t = self.treasury
        if t.dead:
            return
        t.dead = True
        t.death_reason = reason
        log.critical("THE COLONY HAS DIED: %s. Liquidating and shutting down every agent.", reason)
        if self.persist:
            self.tombstone.write_text(reason + "\n")
        self.notify(f"💀 THE COLONY HAS DIED\n{reason}\nLiquidating everything. Every agent is gone.")
        self.save_state()

    def notify(self, text: str) -> None:
        if self.notifier is not None:
            self.notifier.send(text)

    def apply_override(self, key: str, value) -> None:
        """Change a config value at runtime, keeping it only if the config stays valid."""
        old = getattr(self.cfg, key)
        setattr(self.cfg, key, type(old)(value) if not isinstance(old, bool) else str(value).lower() in ("1", "true", "yes", "on"))
        try:
            self.cfg.validate()
        except ValueError:
            setattr(self.cfg, key, old)
            raise
        self.overrides[key] = getattr(self.cfg, key)
        if key in ("entry_threshold", "stop_loss_pct", "take_profits", "trailing_stop_pct", "max_hold_seconds"):
            from .arena import Genome
            self.arena.live.genome = Genome.from_config(self.cfg)
        self.save_state()

    # ---- reporting & persistence ---------------------------------------------------------
    def report(self) -> None:
        t = self.treasury
        eq = t.equity(self.market)
        reps = sorted(self.council.reputation.items(), key=lambda kv: -kv[1])
        log.info("STATUS equity %.4f SOL (%+.1f%%) | health %.0f%% | fear %.0f%% | open %d | W/L %d/%d | "
                 "fees %.4f (data %.4f) | watching %d tokens | reps: %s",
                 eq, (eq / self.cfg.starting_capital_sol - 1) * 100, t.health(self.market) * 100,
                 self.risk.fear() * 100, len(t.positions), t.wins, t.losses, t.fees_paid, t.data_cost,
                 len(self.market.tokens), ", ".join(f"{k} {v:.2f}" for k, v in reps[:6]))

    def status_text(self) -> str:
        t, m = self.treasury, self.market
        eq = t.equity(m)
        state = ("💀 DEAD" if t.dead else "⏸ PAUSED" if self.paused else
                 "😴 HIBERNATING" if self.clock.now() < t.halted_until else
                 "🧊 COOLDOWN" if self.clock.now() < t.cooldown_until else "🟢 ALIVE")
        wr = t.wins / (t.wins + t.losses) if t.wins + t.losses else 0
        return (f"{state} | {self.cfg.mode.upper()}\n"
                f"Equity: {eq:.4f} SOL ({(eq / self.cfg.starting_capital_sol - 1) * 100:+.1f}%)\n"
                f"Health: {t.health(m) * 100:.0f}% | Fear: {self.risk.fear() * 100:.0f}%\n"
                f"Death floor: {self.cfg.death_floor_sol} SOL\n"
                f"Open: {len(t.positions)} | W/L: {t.wins}/{t.losses} ({wr:.0%})\n"
                f"Realized: {t.realized_pnl:+.4f} | Fees: {t.fees_paid:.4f} (data {t.data_cost:.4f})\n"
                f"Watching {len(m.tokens)} tokens | {self.decisions} decisions")

    def summary(self) -> dict:
        t = self.treasury
        eq = t.equity(self.market)
        return {"equity": eq, "return_pct": (eq / self.cfg.starting_capital_sol - 1) * 100, "dead": t.dead,
                "death_reason": t.death_reason, "wins": t.wins, "losses": t.losses, "trades": self.trades_opened,
                "decisions": self.decisions, "fees": t.fees_paid, "realized_pnl": t.realized_pnl,
                "max_exposure_pct": t.max_exposure_seen * 100, "peak_equity": t.peak_equity,
                "open_positions": len(t.positions), "blacklisted_devs": len(self.scam.blacklist),
                "reputation": dict(self.council.reputation), "generation": self.generation,
                "promotions": self.arena.promotions,
                "history": t.history}

    def _journal(self, rec: dict) -> None:
        if self.persist:
            with open(self.journal, "a") as f:
                f.write(json.dumps(rec, default=str) + "\n")

    def save_state(self) -> None:
        if not self.persist:
            return
        data = {"treasury": self.treasury.state(), "reputation": self.council.reputation,
                "genomes": {a.name: a.genome for a in self.techs}, "scam": self.scam.state(),
                "generation": self.generation, "overrides": self.overrides, "paused": self.paused,
                "pending": self.pending,
                "arena": self.arena.state()}
        tmp = self.state_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=1, default=str))
        tmp.replace(self.state_file)

    def load_state(self) -> None:
        if not self.state_file.exists():
            return
        data = json.loads(self.state_file.read_text())
        for k, v in data.get("overrides", {}).items():
            if hasattr(self.cfg, k):
                setattr(self.cfg, k, v)
        self.overrides = data.get("overrides", {})
        self.paused = data.get("paused", False)
        self.pending = data.get("pending", {})
        self.arena.load(data.get("arena", {}))
        self.treasury.load(data.get("treasury", {}))
        self.council.reputation = data.get("reputation", {})
        if data.get("genomes"):
            self.techs = [TechnicalAnalyst(self, n, g) for n, g in data["genomes"].items()]
        self.scam.load(data.get("scam", {}))
        self.generation = data.get("generation", 0)
        if self.treasury.positions:
            self.feed.subscribe(list(self.treasury.positions))
        log.info("restored colony state: %.4f SOL cash, %d open positions", self.treasury.cash,
                 len(self.treasury.positions))
