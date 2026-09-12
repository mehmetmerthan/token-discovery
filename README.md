# arbsim — CEX↔DEX arbitrage simulator and token discovery

Simulates cross-exchange arbitrage between **KuCoin** (centralised limit order
book) and **AMM DEXs** across every chain KuCoin can settle on, and ranks
tokens by how suitable they actually are to arbitrage.

The model follows Schwertfeger & Vogt (2026), *Arbitrage trading between
decentral and central cryptocurrency exchanges*, **Journal of Banking and
Finance** 188, 107721 — conservation functions, slippage, the cost stack, the
profit function, and the six-step bot design are implemented as specified and
are replicated numerically against the paper's own worked example.

**This is a simulator. It places no orders, moves no funds, and uses no API
credentials.** Every endpoint it touches is public market data.

---

## Quick start

```bash
pip install -r requirements.txt

# Verify the model against the paper's published figures (offline, ~1s)
python -m arbsim selftest

# See which routes exist right now, without simulating (~30s)
python -m arbsim discover --config config.yaml

# Discover, then simulate for 15 minutes on $1,000 of capital
python -m arbsim run --config config.yaml

# A bigger capital base changes sizing, gas viability and depth caps
python -m arbsim run --capital 25000 --duration 3600
```

Results land in `out/`: `report.txt` (the readable report), `report.json`,
`tokens.csv` (the ranking), `routes.csv` (every route), `trades.csv` (every
simulated fill).

---

## What it does

### 1. Identity — matching a CEX listing to the right on-chain token

The hard part of CEX↔DEX arbitrage is knowing that the `PEPE` on KuCoin is the
same asset as the `PEPE` in a given pool. Dozens of unrelated tokens share
popular tickers, so symbol matching produces false pairs.

KuCoin's own `/api/v3/currencies` endpoint publishes, per currency, the
**contract address it credits deposits for on each chain** — plus that chain's
withdrawal fee and whether transfers are enabled. Pools are then looked up by
address (`/token-pairs/v1/{chain}/{address}`), so identity is exact rather than
inferred. The same call supplies `F_withdrawal` for Eq. (9) and proves the
inventory can actually be rotated, without which no arbitrage is implementable.

### 2. Pricing — making reserves and price agree

A pool is priced through its conservation function (Eq. 1–3), which needs real
reserves. The feed supplies them, but **only constant-product pools have
reserves that equal their price.** For concentrated-liquidity pools the feed
reports *total* balances spread across tick ranges, and the implied ratio
disagrees with the true price by 20–55% in practice.

Two things follow, and the implementation depends on both:

- The **quoted price**, never the reserve ratio, is the pool's price. Deriving
  price from mismatched reserves manufactures enormous phantom arbitrage — a
  BTCB pool whose reserves imply \$33,907 against a real price of \$76,803
  would look like a 55% opportunity.
- **Depth** is then synthesised: balanced reserves carrying the pool's reported
  TVL at its true price. That reproduces the price exactly and models depth as
  if liquidity were spread over `[0, ∞]`. Real concentrated liquidity is deeper
  near spot, so the estimate errs toward *too much* slippage.

Classification is made from the data, not from version labels — the feed leaves
`labels` empty for many concentrated pools, so trusting labels silently applies
constant-product maths to pools that do not obey it. Every pool that survives
carries a `reserve_source` of `reported` or `synthetic` so the distinction is
visible in the output.

### 3. Routes — two-point and triangular

The pool's quote token decides the topology (Section 3.2):

| | Pool quoted in | CEX legs | Cost |
|---|---|---|---|
| **Two-point** | a dollar stablecoin | one limit order in `TOKEN-USDT` | Eq. (6) |
| **Triangular** | WETH, SOL, WBNB … | `TOKEN-USDT` **+** `QUOTE-USDT` | Eq. (7) |

Triangular is the paper's DFI-SOL construction: no CEX lists the pool's pair,
so it is reconstructed from two markets. It costs an extra taker fee plus order
book slippage, but faces less competition precisely because it is harder.

### 4. Simulation — the six-step loop, on a request budget

Each route runs the Fig. 2 state machine: set volume (Eq. 22–25) → set price
(Eq. 26–29) → monitor (fill test, CEX drift, DEX drift) → cancel and requote on
a 5 bps deviation → execute → restart.

Polling is two-tiered so tick latency is independent of route count:

- **Every tick:** one `allTickers` call (top of book for all markets) plus one
  batched pool refresh per chain. Every bot screens itself against that.
- **Only where it matters:** routes with a tradeable gap or a crossed quote get
  full level-2 books fetched and are priced exactly. Capped per tick.

Both execution styles are modelled. A resting order the market trades through
fills as a **maker**; a gap already open when a quote is computed is taken as a
**taker**. The precedence matters — an order already in the book cannot
retroactively choose to cross the spread.

### 5. Data-quality guards

The main way a simulator like this manufactures fake profit is by believing a
bad price. Four guards run before anything trades, and every rejection is
counted and printed rather than silently dropped:

- **Reference cross-check.** A route's price is rebuilt as `pool spot × bridge
  price`. The feed independently publishes a USD price for the same token, so
  the two must agree within `max_reference_divergence` (2%). They disagree when
  a pool snapshot, a bridge quote, or a pair's orientation is wrong — and that
  disagreement would otherwise read as an arbitrage gap.
- **Plausibility ceiling.** The paper's single best trade realised 1,070 bps
  against a 154 bps average, so gaps of a few hundred bps are real on mid-cap
  pairs. An apparent 40% gap on a token quoted at both venues is not; it is a
  stale snapshot. Edges above `max_tradeable_edge_bps` are counted, never
  traded.
- **Stale-repeat guard.** A real trade moves the pool it executes against, so
  the same gap cannot be captured twice at the same price. A route may not
  re-trade until its reference price has actually moved. Without this, a
  lagging feed gets banked once per cycle for as long as the lag lasts.
- **Snapshot age.** The cross-check compares two numbers from the same
  snapshot, so it cannot catch one that is merely *old* — both halves go stale
  together and still agree. A failed refresh keeps the previous snapshot
  deliberately (a flipped pair would be worse), so age is the only remaining
  signal, and anything past `max_pool_age_seconds` is not traded.

The third one matters most. An early run "earned" \$875 in eight minutes,
almost all of it one token repeatedly capturing an identical 40% gap that did
not exist. All four guards are configurable and can be relaxed, but the
defaults are what make the output trustworthy.

### 6. Chain confirmation — screening on the feed, executing on truth

The feed that discovers pools also priced them, in both tiers. Measured
against the chain it runs **~30s behind**, diverging up to 90 bps during
moves, and fewer than half the gaps it reported survived re-pricing. Screening
on that is fine — it only decides where to look. Executing on it is not.

So tier 2 now re-reads the flagged pools directly:

| Tier | Source | Job |
|---|---|---|
| Discovery | DexScreener | which pools exist, across ~30 chains |
| Tier 1 screen | DexScreener + KuCoin tickers | cheap wide sweep, find candidates |
| **Tier 2 confirm** | **chain RPC + KuCoin L2** | verify the gap is real, then execute |

Roughly 20 chain reads per cycle rather than 800, which is what makes it
affordable. A constant-product pool read via `getReserves()` yields price
*and* exact depth; a concentrated pool read via `slot0()` yields the true
price, with depth still synthesised from TVL.

Every trade is labelled `price_source`: `chain` or `feed`. Non-EVM venues have
no reader yet, so by default their routes are counted and reported but **not
traded** (`--allow-unconfirmed` overrides).

### 7. Costs — the full stack

```
c_trade(two-point)  = f_CEXlimit + f_DEX + s_DEX                        Eq. (6)
c_trade(triangular) = f_CEXlimit + f_CEXmarket + f_DEX + s_CEX + s_DEX  Eq. (7)
π = (ρ − c_trade − Δp_DEX − Δp_CEX)·x − F_transaction                   Eq. (8)
C_travel = F_withdrawal + F_wrapping                                    Eq. (9)
```

CEX fees use KuCoin's schedule with the 20% KCS discount (10/10 bps → 8/8 bps);
DEX fees come from a per-protocol table; CEX slippage walks the real level-2
book (Eq. 4–5); DEX slippage uses the exact constant-product impact; gas is a
per-chain fixed cost; withdrawal fees are KuCoin's published per-token figures.

Profit is computed **leg by leg**, not as a sum of bps terms, so fees and
slippage compound in the order they actually occur.

### Spread selection

The paper hand-tunes one `ρ` per deployment — 120 bps on DeFiChain, 75 bps on
SEI once fees fell. A single constant is meaningless across hundreds of
heterogeneous routes: 120 bps is unreachable on a liquid major and far too thin
on a high-gas chain. By default each route quotes at **its own break-even plus
a target margin**, which is the same reasoning applied per route. Set
`--spread 120` to force the paper's fixed value.

---

## Reading the report

```
#  TOKEN  STRAT  SCORE  TRADES  PROFIT$  $/HR  PROJ$/HR  EDGE p90  B/EVEN  HEAD  OPP%  CAP$
```

| Column | Meaning |
|---|---|
| `EDGE p90` | 90th-percentile observed CEX-vs-DEX gap, bps |
| `B/EVEN` | round-trip cost — fees + slippage + gas, bps |
| `HEAD` | `EDGE p90 − B/EVEN`; **must be positive to trade** |
| `OPP%` | share of monitoring cycles where the gap cleared cost |
| `CAP$` | trade size the venues absorb inside the slippage budget |
| `$/HR` | realised, from simulated fills |
| `PROJ$/HR` | structural: opportunity rate × capacity × headroom |

Two answers are reported because either alone misleads over a short window.
**Realised** profit is authoritative when trades occurred, but a short run can
see zero fills on a genuinely tradeable token simply because nobody crossed the
quote. **Structural** headroom is available from the first tick but projects
rather than measures. A token strong on both is a real candidate; strong only
structurally means its opportunities were not captured in this window; strong
only on realised profit with a handful of trades is likely small-sample noise —
which the trade count exposes.

`CAP$` matters as much as `HEAD`: a 200 bps gap on \$40 of depth is not a
business, which is why the score weights capacity.

---

## Configuration

Everything is in `config.yaml`, validated on load — a mistyped key raises
rather than being silently ignored. Common overrides:

```bash
--capital 25000            # capital per route (default 1000)
--max-trade 500            # cap per trade (default 30% of capital)
--duration 3600            # seconds to simulate
--interval 6               # seconds between monitoring cycles
--min-liquidity 500000     # minimum pool TVL
--min-cex-volume 1000000   # minimum CEX 24h volume
--chains base,solana,bsc   # restrict chains
--strategy triangular      # or two-point, both
--spread 120               # fixed ρ instead of per-route auto
--no-concentrated          # constant-product pools only
```

Capital is genuinely dynamic: it drives trade sizing, inventory splits, depth
caps, and — through `max_gas_fraction_of_trade` — which chains are viable at
all. At \$1,000 Ethereum's ~\$2.50 gas is admissible against a \$300 trade; at
\$100 it is not, and Ethereum routes drop out. That is the paper's own point
about fixed costs, made to scale with the capital base.

---

## Testing

```bash
python -m pytest              # 520 tests
python -m arbsim selftest     # replicate the paper's published figures
```

The self-test reproduces, from the paper's Section 3.2 worked example: quote
volumes (1,000 / 600 USDT), limit prices (0.1976 / 0.2024), the full trade cash
flow (4.4 USDT on a 55 bps realised spread), the 65 bps cost decomposition, the
KCS fee discount, and Fig. 1's ~3.6% spot-price divergence between fair and fee
transaction ordering.

The suite additionally pins the AMM output identity to floating-point exactness,
order book walks including partial fills and exhaustion, reserve reconciliation
against real malformed-feed cases, route construction, execution cash flows
against closed forms, the bot state machine, and the full pipeline end to end
with stubbed feeds.

---

## Validating the data source

Every number here traces back to one input: the DEX price from DexScreener.
`scripts/` checks that feed against the chain itself — see
[scripts/README.md](scripts/README.md). It matters because the guards above
*cannot* catch feed staleness: the reference cross-check compares two numbers
from the same snapshot, so both go stale together and still agree.

```bash
python -m scripts.measure_feed_lag --duration 1800 --interval 3
python -m scripts.analyse_feed_lag --input out/measure/feed_lag.jsonl
```

No keys, no accounts, no money — public RPC only.

## Known limits

These are properties of the approach, not defects to be worked around
silently — each is visible in the output.

- **No mempool.** Section 2.3 shows the effective DEX price is uncertain before
  a block confirms, and that transaction *ordering* alone can move it several
  percent. A public REST feed cannot see pending transactions. Simulated DEX
  fills are priced against confirmed state; the residual is reported as
  `dex_drift_bps` rather than assumed away. Live trading would need a node.
- **Queue position.** A resting quote is assumed to be at the front of the
  queue at its price. Real fills depend on who arrived first. This is
  optimistic, and partly offset by pricing every leg against the *visible*
  book only, which understates depth where venues support hidden orders.
- **Concentrated-liquidity depth is approximated**, deliberately toward too
  much slippage. `reserve_source: synthetic` flags every affected route.
- **Fee tiers.** The feed does not expose a V3 pool's fee tier; the table
  defaults to the most common one. Override per DEX in `config.yaml`.
- **Gas is a static table**, not a live oracle. Override per chain.
- **Independent capital per route.** Each token is scored as though a dedicated
  system ran it, which is what makes tokens comparable. Running the top N
  simultaneously would share capital and contend for it.

---

## Layout

```
arbsim/
  core/        amm.py  orderbook.py  costs.py  profit.py  models.py
  exchanges/   kucoin.py  dexscreener.py  evm_rpc.py  http.py
  discovery/   universe.py  pools.py  routes.py  discover.py
  sim/         quoting.py  portfolio.py  execution.py  bot.py  engine.py
  report/      aggregate.py  render.py
  config.py  cli.py  selftest.py
scripts/       research tooling — reads arbsim, never imported by it
tests/         520 tests
```

`core/` is pure and offline — every equation lives there and is tested in
isolation. Nothing in `core/` knows that KuCoin or DexScreener exist.
