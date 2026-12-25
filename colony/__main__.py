"""Command line entry point.

  python -m colony sim                 # offline synthetic market, instant
  python -m colony paper               # live pump.fun data, fake money
  python -m colony live                # REAL money (needs explicit opt-in in .env)
  python -m colony replay data/feed.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from pathlib import Path

from .colony import Colony, ColonyDead
from .config import Config


def setup_logging(level: str, logfile: Path | None):
    handlers = [logging.StreamHandler(sys.stdout)]
    if logfile:
        handlers.append(logging.FileHandler(logfile))
    logging.basicConfig(level=getattr(logging, level.upper()), handlers=handlers,
                        format="%(asctime)s %(levelname)-5s %(name)-16s %(message)s", datefmt="%H:%M:%S")
    for noisy in ("httpx", "websockets", "httpcore"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


async def check_live_wallet(cfg, colony):
    bal = await colony.executor.sol_balance()
    logging.getLogger("colony").warning("LIVE wallet %s holds %.4f SOL; colony capital %.4f SOL",
                                        colony.executor.pubkey, bal, cfg.starting_capital_sol)
    # A restarted colony may hold less than it was born with; reconcile() trues its books up instead.
    if not colony.state_file.exists() and bal < cfg.starting_capital_sol + 0.02:
        raise SystemExit("Wallet balance is below starting capital + gas buffer. Fund it or lower "
                         "COLONY_STARTING_CAPITAL_SOL.")


async def main_async(args):
    mode = "sim" if args.cmd in ("sim", "replay") else args.cmd
    cfg = Config.from_env(mode=mode)
    if args.cmd == "sim":
        from .data.simulator import SimFeed
        feed = SimFeed(seed=args.seed, duration_s=args.hours * 3600)
    elif args.cmd == "replay":
        from .data.pumpportal import ReplayFeed
        feed = ReplayFeed(Path(args.file))
    else:
        from .data.pumpportal import PumpPortalFeed
        rec = cfg.path / "feed.jsonl" if cfg.record_feed else None
        feed = PumpPortalFeed(cfg.pumpportal_ws, rec, api_key=cfg.pumpportal_api_key)

    colony = Colony(cfg, feed, revive=args.revive, seed=args.seed)
    if mode == "live":
        await check_live_wallet(cfg, colony)
    tg = None
    if cfg.telegram_bot_token and args.cmd in ("paper", "live"):
        from .telegram import TelegramController
        tg = TelegramController(cfg, colony)
        colony.notifier = tg
        tg.start()
    try:
        summary = await colony.run()
    finally:
        if tg:
            tg.send("🛑 Colony process stopped.")
            await asyncio.sleep(2)
            await tg.close()
        await feed.close()
        await colony.providers.close()
        await colony.executor.close()

    print("\n================ COLONY REPORT ================")
    for k in ("equity", "return_pct", "dead", "death_reason", "trades", "wins", "losses", "fees",
              "max_exposure_pct", "peak_equity", "blacklisted_devs", "generation", "promotions"):
        v = summary[k]
        print(f"{k:>18}: {v:.4f}" if isinstance(v, float) else f"{k:>18}: {v}")
    print(f"{'reputation':>18}: " + ", ".join(f"{a}={r:.2f}" for a, r in sorted(summary['reputation'].items(), key=lambda kv: -kv[1])))
    if args.cmd == "sim" and hasattr(feed, "kinds"):
        kinds = {}
        for h in summary["history"]:
            k = feed.kinds.get(h["mint"], "?")
            kinds.setdefault(k, []).append(h["ret"])
        print(f"{'trades by type':>18}: " + ", ".join(
            f"{k}: {len(v)} ({sum(v) / len(v) * 100:+.0f}% avg)" for k, v in sorted(kinds.items())))
    return summary


def main():
    ap = argparse.ArgumentParser(prog="colony", description="Survival-driven pump.fun agent swarm")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sim", help="offline synthetic market")
    s.add_argument("--hours", type=float, default=6.0)
    sub.add_parser("paper", help="real data, fake money")
    sub.add_parser("live", help="REAL money")
    r = sub.add_parser("replay", help="replay a recorded feed")
    r.add_argument("file")
    for p in sub.choices.values():
        p.add_argument("--seed", type=int, default=7)
        p.add_argument("--revive", action="store_true", help="start a new generation after death")
        p.add_argument("--log", default="INFO")
    args = ap.parse_args()
    import os
    cfg_dir = Path(os.getenv("COLONY_DATA_DIR") or Config.data_dir)
    cfg_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(args.log, cfg_dir / f"colony-{args.cmd}.log" if args.cmd != "sim" else None)
    try:
        asyncio.run(main_async(args))
    except ColonyDead as e:
        print(f"\n{e}")
        sys.exit(2)
    except KeyboardInterrupt:
        print("\nstopped by user (state saved)")


if __name__ == "__main__":
    main()
