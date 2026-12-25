# Colony architecture & design review brief

This document is written for a reviewer (human or model) who is asked to find flaws and
improve the core design **before real API keys and real SOL are connected**. It describes
how the system works, the invariants it must never break, and the weaknesses we already
know about. Please challenge all of it.

## 1. Goal and the one rule

Grow a shared treasury (default 1 SOL) by trading pump.fun bonding-curve tokens.
**Survival beats profit.** If equity touches the death floor (default 0.5 SOL), the colony
liquidates, writes a tombstone and never trades again. Style: **hit-and-run**. Enter on
evidence, bank profit quickly, leave. No bag-holding.

## 2. Data flow

```
PumpPortal WS ──► Feed (TokenCreated / TradeEvent / Tick)
                     │
                     ▼
               Colony.handle()  ── updates ──►  Market (blackboard: TokenState per mint)
                     │
     every 1s ───────┼──► Overseer.check()       health, daily limit, death
                     ├──► PositionManager        exits for every open position
                     ├──► ShadowBook review      grade old decisions → reputations, blacklist
                     ├──► Arena.tick()           virtual strategies trade the same prices
                     └──► Scout.ready() ─► evaluate(mint)
                                              │
                         Analysts vote in parallel (each time-boxed)
                         ScamDetector · Technicals×3 · WhaleWatcher · Sentiment
                                              │
                         Council.decide()  (any veto kills; guardian blind ⇒ no trade;
                                            quorum; reputation-weighted alpha score
                                            minus guardian unease)
                                              │
                         Arena.on_decision()  (virtual strategies act on the same score)
                                              │
                         RiskManager.size()  (tightest of several caps, fear scaling)
                                              │
                         Treasury.reserve → Executor.buy → Treasury.open
```

Sim mode runs everything inline on a simulated clock (deterministic). Paper and live run
evaluations and orders as asyncio tasks so a slow API can never stall stop-losses.

## 3. Components

| File | Responsibility |
|---|---|
| `colony.py` | Event loop, decision pipeline, learning hooks, death, persistence, notifications |
| `market.py` | `TokenState`: trades, balances (from `newTokenBalance`), dev activity, flow stats, holder shares, curve progress |
| `treasury.py` | Cash, reservations, positions, realized PnL, fees/data costs, streaks, death flag |
| `learning.py` | `Council` (consensus and relative reputation), `ShadowBook` (grades judged tokens after 5 min) |
| `arena.py` | Strategy genomes (threshold + exits + size) trading virtual books; tournaments; promotion |
| `agents/scam_detector.py` | Hard vetoes and soft penalties; live insider-dump alarms; dev blacklist |
| `agents/technicals.py` | Flow and momentum scoring; 3 genome variants, evolved by reputation |
| `agents/flow.py` | Early-buyer retention, big sells, whale concentration, smart wallets |
| `agents/sentiment.py` | Metadata socials, X counts (key pool). Abstains when blind |
| `agents/risk_manager.py` | `can_trade` gates and `size` caps; fear = 1 - health |
| `agents/position_manager.py` | Pure `exit_decision()` shared with the arena |
| `agents/overseer.py` | Health, peak, daily limit, death, periodic status |
| `data/pumpportal.py` | WS client (one connection, reconnect, resubscribe, metering count), replay |
| `data/providers.py` | RugCheck, RPC (pooled, failover), metadata, X (pooled) |
| `data/keypool.py` | Per-key token buckets, round-robin, auto-rest on 429/401/403 |
| `data/simulator.py` | Adversarial synthetic market (scammers dump into momentum) |
| `execution/paper.py` | Bonding-curve fills with fee, priority fee and slippage haircut |
| `execution/live.py` | PumpPortal `trade-local` → sign locally (solders) → send → confirm → balance-delta fills |
| `telegram.py` | Owner-only control: status, pause, sell-all, stop, guarded `/set` |

## 4. Invariants (must never break)

1. Equity ≤ death floor ⇒ dead: no new buys ever, all positions liquidated, tombstone written.
2. Any veto ⇒ no buy. The Scam Detector has no confidence ⇒ no buy.
3. Exposure (open cost basis + reservations) ≤ `max_exposure_pct` × equity.
4. One trade's total loss ≤ ⅓ of the distance between equity and the death floor.
5. All costs (fees, priority fees, slippage, data streaming) come out of the treasury.
6. Runtime config changes (Telegram `/set`, arena promotion) pass `Config.validate()`;
   the death floor can only move up from Telegram.
7. Only allow-listed Telegram chat IDs can issue commands.
8. A buy is on disk before its order is sent. On startup the wallet wins over the books, and live
   mode doesn't start if the wallet can't be read.
9. The private key never leaves the process. Live mode needs an explicit consent string.

Tests in `tests/` cover each of these.

## 5. Known weaknesses (please attack these first)

**Market model**
- Paper and sim fills don't move the market. Our buys don't push the price for later
  trades, and exits are priced on a curve that doesn't contain our SOL. At 1 SOL scale the
  impact is small, but latency is not modelled except through a flat slippage haircut (3%).
- Stop-losses execute on the next observed trade. Real rugs gap through stops. The
  sizing assumes a 60% worst loss, but a full rug is a 100% loss of that position.
- The simulator is hand-designed. Its archetypes and probabilities are guesses. Results
  on it measure survival mechanics, not edge. **No strategy has shown positive
  expectancy anywhere yet.** In the latest sim runs all strategies lose about 7% per trade
  after ~8–9% round-trip costs, so the arena correctly promotes nothing.

**Signals**
- Every analyst works on fewer than 15 minutes of single-token history from one stream.
  There is no cross-token context (overall market heat, time of day, SOL price).
- Technicals are hand-weighted linear scores. Weights are not learned; only genome
  thresholds evolve.
- Holder balances come from the trade stream only. Transfers (common for hiding bundles)
  are invisible unless the RPC check runs.
- Bundle detection uses "first buys within 2s of our receive time". Receive-time
  timestamps add jitter; slot numbers would be better.

**Learning**
- Shadow grading uses one horizon (5 min) and raw price change. Hit-and-run trades live
  inside that window, so a better label might be "would our exit rules have profited?"
- Reputation updates are relative to the colony average, which can drift if few agents vote.
- The arena shares the council's score. Strategies differ only in threshold, exits and size,
  not in which signals they trust.
- Arena fitness is `return − 2 × max_drawdown` per one-hour round, with an EMA across rounds.
  Small samples (often fewer than 10 trades per round) make promotion noisy. The `min_trades`
  and 2-round guards are crude.

**Execution and ops**
- Live executor is untested on mainnet. Fill accounting uses SOL balance deltas, which
  include rent for new token accounts.
- PumpPortal `pool: "auto"` adds latency. No Jito bundles or priority-fee auto-tuning.
- Single process, single websocket. Buys are saved as `pending` before the order goes out and
  `Colony.reconcile()` settles them against the wallet on startup, but this is tested only with a
  fake chain. A position reconciled away is booked at zero proceeds, because the real ones are unknown.
- A partial sell that lands while the process dies is only noticed as a smaller balance on restart,
  so its proceeds show up in cash but not in that trade's PnL.
- Trade stream costs scale with how many tokens we watch. Pre-filtering is basic.

## 6. Questions for the reviewer

1. Is the consensus math sound? Should the guardian penalty be multiplicative?
2. What's the right label for shadow learning in a hit-and-run style?
3. Is fear-scaling `(1 − fear)²` with a floor of 0.25 too aggressive or too timid?
4. Which additional free data would add the most edge per API call?
5. How should the arena avoid promoting lucky noise (bootstrap CIs? minimum trades × rounds?)
6. What else must exist before live mode is reasonable? Reconciliation, a pause on repeated order
   failures and a daily trade cap are in. Slippage monitoring is not.
7. Where can a single bug drain the treasury despite the invariants?
