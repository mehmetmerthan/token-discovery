# scripts/ — research tooling

Throwaway measurement code that **reads from `arbsim` but is never imported by
it**. Nothing in `arbsim/` is modified by anything here; the simulator behaves
exactly as it does without this directory.

## Why this exists

Everything the simulator reports traces back to one input: the DEX price from
DexScreener. That feed had never been checked against the chain. If it lags,
part of every "edge" the simulator found is really our own staleness — and the
data-quality guards inside `arbsim` **cannot** catch it, because the reference
cross-check compares two numbers from the *same* snapshot. Both go stale
together and still agree.

So before spending days on a long observation run, or a cent on live trading,
the feed gets checked against ground truth.

## Usage

```bash
# 1. Produce candidates (normal simulator run)
python -m arbsim run --config config.yaml

# 2. Measure those exact pools against chain RPC
python -m scripts.measure_feed_lag --duration 1800 --interval 3 \
    --tokens VVV,MARSCOIN,AERO --out out/measure/feed_lag.jsonl

# 3. Decide whether the edge survives
python -m scripts.analyse_feed_lag --input out/measure/feed_lag.jsonl --interval 3
```

No API keys, no accounts, no money. Public RPC endpoints only, with rotation
across several per chain — a single endpoint rate-limits after a handful of
batched calls, which would otherwise appear as silent gaps in the data.

Pool addresses are read from `report.json`, not `routes.csv`: only the JSON
carries them, and measuring the exact pools the simulator priced is the point.
Re-running discovery might select different ones.

## What gets measured

Three sources sampled on the same timer, one JSONL record per pool per tick:

| Source | Role |
|---|---|
| DexScreener | the price the simulator currently trades on |
| Chain RPC | the same pool, read directly — ground truth |
| KuCoin | top of book, identical for both, isolating the DEX side |

`getReserves()` covers Uniswap V2 forks and Solidly forks (Aerodrome);
`slot0()` covers V3 forks. The pool's family is **probed, not assumed** — the
feed reports no version label at all for many concentrated pools, so trusting
labels would apply constant-product maths to pools that don't obey it.

## Three results, in increasing order of importance

**1. Price disagreement**, reported separately from the feed's *quantisation
floor*. DexScreener publishes a rounded decimal, so a pool quoted at `0.5768`
carries ~0.87 bp of rounding before any staleness is involved. The floor is
computed from the actual unit in the last place, because relative precision
depends on magnitude — four digits on `1.323e-09` is worth nearly 4 bp.
Counting rounding as lag would overstate the problem.

**2. Feed lag**, estimated by shifting the chain series against the feed series
and finding the shift that minimises disagreement. Reported as **indeterminate**
when the pool barely moved — if a pool traded flat, every shift fits equally
well, and claiming "zero lag" from no data would be the worst possible error.
A lag pinned at the edge of the search window is marked `>Ns`, since the true
value may be larger.

**3. Edge survival** — the one that decides whether the simulator's results
stand. Every sample where the feed showed a tradeable gap is re-priced from
chain truth. A gap that vanishes under ground truth was never an opportunity.

## Two kinds of pool, two different tests

The candidate pools split by how `arbsim` prices them, and each kind tests
something different:

- **`reported`** — genuine constant product. Reserves *are* the price on both
  sides, so any disagreement is pure feed staleness.
- **`synthetic`** — concentrated liquidity, where the simulator invents
  balanced reserves from TVL and takes the feed's price on trust. Reading
  `slot0` tests the staleness *and* that approximation, which had never been
  validated against a real pool.

## Solana: Jupiter instead of four decoders

The EVM path reads reserves and computes the price. That doesn't transfer to
Solana cheaply — Raydium AMM v4, Raydium CLMM, Orca Whirlpool and Meteora
DLMM each store state in their own account layout, so four decoders would be
needed, each carrying program-version risk.

`jupiter.py` + `measure_solana.py` take the shortcut that is arguably *better*
than reserves rather than merely cheaper: almost all Solana taker flow routes
through Jupiter, so its quote is the venue, not another cached feed. And it
answers the question the simulator asks directly — `quote(in, out, amount)`
returns the executable output for a size, which is what `amount_out()`
computes from reserves.

```bash
python -m scripts.measure_solana --duration 1800 --interval 12
python -m scripts.analyse_feed_lag --input out/measure/solana.jsonl --interval 12
```

Records use the same schema, so the existing analyser reads them unchanged.
Two compatibility fields are chosen deliberately:

- `rpc_price_native` = Jupiter's **spot** price (executable price with this
  trade's own impact divided out), so the divergence and lag columns isolate
  **staleness**.
- `edge_rpc_bps` = computed on the **executable** price at realistic size, so
  the edge-survival table answers "would this trade have worked".

Two caveats, recorded on every sample so they can be checked:

- A quote is **routed**, so it may price a different pool than the feed named.
  Correct for executability; for attributing disagreement to staleness alone
  it conflates lag with routing. Hence the `route` and `price_impact_bps`
  fields.
- Pools of the same token get the same Jupiter price, so they are **not
  independent samples**.

`contextSlot` gives a direct freshness signal: the slot the quote was computed
against, compared to the chain's current slot.

## Promotion path

This is deliberately disposable. If the measurement says RPC pricing is needed
in the simulator, `evm_rpc.py` gets promoted into `arbsim/exchanges/` properly,
with the rest of the tested code — not copied out of here as-is.

Note that RPC is required for live trading regardless of what this measurement
finds, because RPC is how a swap is executed, how `amountOutMin` is computed,
and how on-chain balances are read. The question here is narrower: whether the
*research* numbers are trustworthy, and whether DexScreener is good enough for
the long observation run.


## measure_gap_persistence.py / analyse_gap_persistence.py

How long does a gap stay open?

Every one of the 332 trades in the 24-hour run recorded exactly 0.00 bps of
drift, because the simulated taker executes in the same instant it observes a
price. There is no clock between deciding and filling, and real execution
takes one to three seconds. That is the largest untested assumption in the
system.

The tempting fix -- a delay parameter on the simulator -- would be a guess
wearing the clothes of evidence: set it to one second and the strategy
profits, set it to five and it does not. So this measures instead. The
recorder samples the shortlisted routes about once a second, pool price read
from the chain and top of book from KuCoin, and writes the raw series. The
analyser turns it into a survival curve.

    python -m scripts.measure_gap_persistence --duration 14400 --interval 1
    python -m scripts.analyse_gap_persistence out/persistence.jsonl

Survival is reported two ways because they disagree and only one answers the
trader's question. *By episode* counts each opening once: of the chances that
arrive, what share can I take? *By sample* counts observations, so a few long
episodes dominate -- and that is not hypothetical, a sample-weighted 92% once
hid an episode-level 43% in the feed-lag study. Episodes still open when the
recording stops are reported as censored rather than counted as deaths,
because treating them as deaths understates persistence exactly where it
matters.

What it cannot measure is competition: whether *we* win the race for a gap
others can also see is only answerable by participating.

## measure_taker_reality.py / analyse_taker_reality.py

The audit's three market claims, checked at one-second resolution: that an
open gap tends to close while a transaction is in flight (the conditional
drift model), that the resting order a fill consumed is often still there
on the next cycle (the book memory), and that the level-2 sequence number
is a usable "nothing happened" signal.

```
python -m scripts.measure_taker_reality --tokens AKE,COQ,UB,HANA,DEUS,RAIN,BR --duration 10800
python -m scripts.analyse_taker_reality out/taker_reality.jsonl
```

Every second, per route: the pool's chain price, the full level-2 book
with its sequence number, and the engine's own taker condition evaluated
exactly as the bot does it -- the market's class fee from the ticker,
break-even plus margin, marketability against the depth -- and, when it is
met, the levels a fill at the engine's size would consume. The analysis
prints, per route and never pooled: the pool's move toward closing 2, 4, 6
and 15 s after the condition was met; the share of consumed levels still
present 6 and 12 s later; how often the sequence was unchanged across 6 s;
and the opportunity rate sampled every second against every sixth. Run it
during the active window (09:00-12:00 UTC); gaps are rare outside it.

## record_blocks.py / analyse_blocks.py

The one-second recordings showed that the gaps worth the most (AKE and
MUBARAK, 76 to 183 bps when they open) are gone within about two seconds.
Whether a faster system is worth building depends on how much of that value
is still there one block after the spike, which one-second sampling cannot
see. This records at block resolution: the pool read pinned to every new
block on its chain (BSC blocks arrive every 0.4 to 0.6 s), and KuCoin's
50-level book from its public websocket, which pushes a snapshot whenever
the book changes. The engine's taker condition is evaluated at every block
at the market's own fees; blocks where it is met, and the blocks after, are
stored in full.

```
python -m scripts.record_blocks --duration 43200
python -m scripts.analyse_blocks out/blocks.jsonl
```

The analysis replays each opportunity with the exchange leg against the
block's book and the swap landing one, two, three and five blocks later,
beside the same cycle landing in the same block (a searcher's view). If the
"+1 block" line keeps most of the decided value, a next-block executor
captures it and is worth building; if the value is gone at +1 block, the gap
is taken inside the block it opens in and is not reachable from outside.
Run it with nothing else on the machine; it uses about half of KuCoin's
websocket allowance and a steady 15 reads per second on the chain.
