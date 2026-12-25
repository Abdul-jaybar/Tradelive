# Colony: a survival-driven pump.fun agent swarm

A network of specialised trading agents that share **one treasury** (default 1 SOL).
They have one goal: grow it. If the treasury falls to the **death floor**, every
agent dies. The colony liquidates, writes a tombstone and refuses to trade again.

> **Read this first.** Nothing here is risk-free, and no software can make memecoin
> trading risk-free. Most pump.fun tokens go to zero, and rugs can happen within one
> block, faster than any stop-loss. What this system does is **bound** the risk: you
> decide the most you can lose (starting capital minus death floor), and the agents
> are built to survive inside that bound. In simulation the colony survives but roughly
> breaks even (see below). It has **not** been shown to make money on mainnet.
> Paper-trade it on live data for a long time before you consider real SOL.

## The agent network

| Agent | Job | Power |
|---|---|---|
| **Scout** | Watches every launch and decides when a token has enough history to judge | - |
| **Scam Detector** | Immune system: dev dumps, serial launchers, bundled launches, holder concentration, wash trading, copycats, mint/freeze authority (RPC), RugCheck, learned dev blacklist. Also watches held tokens live and sounds the alarm when insiders sell | **Veto**, which no reputation can remove |
| **Technical Analysts** (3 competing variants) | Buy/sell pressure, unique-buyer growth, net SOL flow, momentum vs. overextension, bonding-curve sweet spot | Vote |
| **Whale Watcher** | Early-buyer retention, large sells, whale-dominated buying, smart wallets you list | Vote |
| **Sentiment Scout** | Socials in token metadata, optional X/Twitter mention counts. Abstains when blind | Vote |
| **Risk Manager** | Decides *if* and *how much*. Fear grows as health falls: smaller sizes, a higher bar, fewer positions | **Final say on every buy** |
| **Position Manager** | Stop loss, take-profit ladder, trailing stop, breakeven stop, max hold, stale exits | Sells |
| **Overseer** | Survival instinct: health, daily loss limit (hibernation), losing-streak cooldown, **death** | Kill switch |

### How they work together
1. The Scout flags a token. Every analyst votes (`score -1..1`, `confidence 0..1`, optional veto).
2. The **Council** combines alpha votes, weighting each by **reputation**. Any veto kills the trade.
   If the Scam Detector can't see (API failure), the colony never trades blind.
3. The Risk Manager sizes the trade from the tightest of several caps. It can still say no.
4. The Position Manager guards the position. The Scam Detector watches it tick by tick.

### Strategy Arena: how the swarm finds strategies that work
Eight strategy genomes (entry threshold, stop loss, two take-profit levels, trailing stop,
max hold, size) trade **virtual** SOL on exactly the same live decisions and prices. Every
hour they're ranked by `return − 2 × drawdown`, because losses kill the colony and so count
double. The bottom quarter dies and is replaced by mutations of the top half. A champion
that beats the live strategy across at least 2 rounds, **and is actually profitable**, is
promoted to run the real treasury. A losing champion is never promoted.

### How the network develops
- **ShadowBook:** every judged token, bought *or not*, is re-checked 5 minutes later.
  Agents whose calls beat the colony average gain reputation; the rest lose it.
- **Evolution:** every 40 reviews, the worst Technical Analyst (if it is clearly worse)
  dies and is replaced by a **mutated copy of the best one** (`tech_g1`, `tech_g2`, ...).
- **Memory:** devs behind rugs are blacklisted forever. Their next launch gets no trade
  stream and an instant veto.
- Reputations, genomes, blacklist and treasury persist in `data/state-<mode>.json`.

### Survival rules (all in `colony/config.py`)
| Rule | Default |
|---|---|
| Death floor | 0.5 SOL. The colony dies before losing more than half |
| Risk per trade | 2.5% of equity, assuming 60% of a position can vanish in a rug |
| Max per position / total exposure | 10% / 25% of equity |
| Life buffer | One trade can never risk more than 1/3 of the distance to death |
| Liquidity cap | ≤3% of the real SOL in the bonding curve |
| Daily loss limit | -10% → hibernate until UTC midnight |
| Losing streak | 4 losses → 30 min cooldown |
| Daily trade cap | 150 buys a day, so a runaway loop can't churn the treasury away in fees |
| Failing orders | 5 failed orders in a row → new buys pause until you `/resume` |
| Fear | Size × (1-fear)², entry bar +0.30 at max fear, half the max positions when critical |
| Costs | pump.fun fee, priority fees, slippage and data-stream fees all come out of the treasury |

Reckless settings (exposure >50%, risk per trade >5%) are rejected at startup.

## Telegram control
1. Create a bot with [@BotFather](https://t.me/BotFather) and put its token in `COLONY_TELEGRAM_BOT_TOKEN`.
2. Start the colony and message your bot. It replies with your chat ID. Put that in
   `COLONY_TELEGRAM_ALLOWED_CHAT_IDS` and restart. Nobody else can control it.

| Command | |
|---|---|
| `/status` `/positions` `/trades 20` `/agents` `/arena` `/keys` `/config` | look |
| `/pause` `/resume` | stop/start opening trades (open positions are still managed) |
| `/set stop_loss_pct 0.12` | change a risk setting (re-validated; death floor can only go up) |
| `/sellall confirm` | market-sell everything now and pause |
| `/stop confirm` | sell everything and shut down |

You get pushed alerts for every buy, partial, close, evolution, arena promotion,
hibernation and death, plus an hourly status.

## Spreading load across many API keys
Every pooled provider takes a comma-separated list. Requests rotate across healthy keys,
each key has its own rate limit, and keys that return 429/401/403 are rested automatically.
An exhausted pool makes agents abstain (less confident), never reckless.

```
COLONY_RPC_URLS=https://mainnet.helius-rpc.com/?api-key=K1,https://mainnet.helius-rpc.com/?api-key=K2,https://...quiknode.pro/K3/
COLONY_TWITTER_BEARER_TOKENS=T1,T2,T3
```
Check a provider's terms before stacking several free accounts; some forbid it.

## Run it

```bash
pip install -r requirements.txt
cp .env.example .env

python -m colony sim --hours 6 --seed 1   # offline adversarial market, takes seconds
python -m colony paper                    # REAL pump.fun data, fake money
python -m colony live                     # REAL money; needs explicit opt-in in .env
python -m pytest -q                       # survival rules are tested
```

Paper mode needs a **PumpPortal API key** for per-token trade data (`COLONY_PUMPPORTAL_API_KEY`).
Without one you only see launches, so the colony watches but never trades. Trade streams
cost 0.01 SOL per 10k messages, and the colony charges that against its own treasury.
Set `COLONY_RECORD_FEED=true` to record live data, then `python -m colony replay data/feed.jsonl`
to re-test strategy changes on real history.

Add good wallets (one per line) to `data/smart_wallets.txt` for the Whale Watcher.

### Simulation results (5 seeds × 8h, adversarial market, hit-and-run defaults)
The colony **survived every run**, finishing between **-8% and -5%**. Round-trip costs are
about 8-9% (pump.fun fees, priority fees and a pessimistic 3% slippage on each side), and in
this hostile simulator no strategy beats that, so the arena correctly promotes nothing.
That is the honest baseline: **survival works, edge is unproven.** Finding edge is the job
of paper trading on live data plus the design review in `docs/ARCHITECTURE.md`.

## Going live (if you insist)
1. Paper-trade for weeks. Look at `data/journal-paper.jsonl`. Is it actually net positive after fees?
2. Use a **fresh burner wallet**. Fund it with only what you can lose, plus about 0.05 SOL for gas.
3. Set `COLONY_WALLET_PRIVATE_KEY` and `COLONY_LIVE_CONFIRMATION=I_ACCEPT_REAL_LOSSES`.
4. Use a paid or free-tier RPC (Helius etc.). The public RPC will drop transactions.

**Crashes and restarts.** Every buy is written to disk before the order goes out. When the
colony starts again it compares its books with the wallet: a buy that landed is picked up, a
position that is gone is closed, and cash is cut to what the wallet can really spend. If the RPC
can't be reached it refuses to start rather than trade on books it can't check.

Live orders are built by PumpPortal's `trade-local` API and signed **locally**, so your key
never leaves the machine. Fills are measured from on-chain balance changes. A dead colony
leaves `data/TOMBSTONE-<mode>`; `--revive` starts a new generation.

## Layout
```
colony/
  colony.py          orchestrator: event loop, council, learning, life & death
  learning.py        reputation-weighted council, shadow book
  arena.py           strategy tournament: virtual books, evolution, promotion
  telegram.py        owner-only Telegram control panel
  treasury.py        shared capital, positions, PnL
  market.py          blackboard of live token state
  agents/            scout, scam_detector, technicals, flow, sentiment,
                     risk_manager, position_manager, overseer
  data/              pumpportal feed (+replay), providers (RugCheck, RPC, X), key pools, simulator
  execution/         paper (bonding-curve fills) and live (PumpPortal + solders)
tests/
docs/ARCHITECTURE.md design review brief: invariants, known weaknesses, open questions
```
