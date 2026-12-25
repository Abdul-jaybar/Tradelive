"""Overseer: the colony's survival instinct. Watches health, enforces the daily loss limit and
pulls the plug (death) when the treasury touches the death floor."""
from __future__ import annotations

import time

from .base import Agent


class Overseer(Agent):
    role = "overseer"

    def __init__(self, colony, name=None):
        super().__init__(colony, name)
        self.last_status = 0.0
        self.last_push = 0.0

    def check(self) -> None:
        t, cfg, now = self.colony.treasury, self.cfg, self.now()
        if t.dead:
            return
        eq = t.equity(self.market)
        t.peak_equity = max(t.peak_equity, eq)
        t.max_exposure_seen = max(t.max_exposure_seen, t.exposure() / eq if eq > 0 else 0)

        day = time.strftime("%Y-%m-%d", time.gmtime(now))
        if day != t.day_key:
            t.day_key, t.day_start_equity = day, eq
            t.halted_until = 0.0
            t.trades_today = 0

        # Just after a restart, restored positions count as worthless until their first price arrives.
        # Death is permanent, so give the feed a moment before judging the colony on that.
        if now - self.colony.started_ts < cfg.restart_grace_seconds and \
                any(m not in self.market.tokens for m in t.positions):
            return

        if eq <= cfg.death_floor_sol:
            self.colony.die(f"equity {eq:.4f} SOL hit death floor {cfg.death_floor_sol} SOL")
            return
        if eq < t.day_start_equity * (1 - cfg.daily_loss_limit_pct) and now >= t.halted_until:
            t.halted_until = now + 86400 - (now % 86400)   # until UTC midnight
            self.log.warning("daily loss limit hit (%.4f -> %.4f SOL): hibernating until tomorrow",
                             t.day_start_equity, eq)
            self.colony.notify(f"😴 daily loss limit hit ({t.day_start_equity:.4f} → {eq:.4f} SOL). "
                               "Hibernating until UTC midnight.")

        if now - self.last_status >= cfg.status_interval_seconds:
            self.last_status = now
            self.colony.report()
        if now - self.last_push >= cfg.telegram_status_every_seconds:
            self.last_push = now
            self.colony.notify(self.colony.status_text())
