# audit2/replay: the audit's own replay of the recordings

Written from scratch on 2026-09-25. Imports nothing from `scripts/analyse_*.py` or
`docs/evidence-2026-09-24/code`. Nine hand-computed unit tests in `test_replay.py`
(two-point bid, two-point ask with a landing move, triangular bridge fee, price-keyed
memory, moved-order memory, own-impact decay, strict fill, inventory refill, and the
implied-depth inversion against `arbsim.core.amm.slippage_exact`) all pass.

```
venv\Scripts\python.exe audit2\replay\replay.py --file out\taker_reality_pop_day2.jsonl --out audit2\replay\results\pop_day2.json --phases --latencies --inventory POP:700:1400 --trades audit2\replay\trades
venv\Scripts\python.exe audit2\replay\replay.py --file out\blocks_final.jsonl --blocks --out audit2\replay\results\blocks.json --phases --inventory POP:700:1400,HANA:0:0,UB:0:0
venv\Scripts\python.exe audit2\replay\kucoin_turnover.py POP-USDT <start> <end>
```

## Trade model

- Threshold: spread = max(20, breakeven_adj + 30) bps. The recorder's `breakeven_bps`
  amortised the gas it assumed ($0.15 in the night file, $0.006 later) over $300; it is
  re-priced here to the gas actually charged ($0.0057 per swap, measured on chain).
- Condition, evaluated on the book net of memory and on the pool price shifted by our own
  earlier swaps when that variant is on: KuCoin best ask at or below pool x (1 - spread)
  is a "bid" trade (buy on KuCoin, sell on the pool); KuCoin best bid at or above
  pool x (1 + spread) is an "ask" trade (sell on KuCoin, buy on the pool).
- Cadence: "engine" polls every sixth row (6 s) and trades at most once per 6 s;
  "one" polls every row and trades at most once per latency (2 s). On the block file the
  poll is on a 6 s or 1 s clock and only rows carrying a book can decide.
- CEX leg: walk the ten stored levels at or better than the limit; notional capped at $300,
  at the route's measured depth ceiling and at the crossing depth; trades under $10 skipped;
  taker fee = class fee x 0.8 (KCS discount) on the KuCoin notional. On the ask side the
  tokens sold on KuCoin are the tokens the pool buy delivers at the decision price.
- DEX leg: a constant-product pool whose depth is implied by the recorded `dex_slip_bps`
  at the $300 nominal (the inversion of arbsim's `slippage_exact`, so the depth is the
  engine's own synthetic V3 depth, not the real curve); pool fee on the input. Decided is
  priced at the decision row's pool; delivered at the landing row (first row at or after
  t + 2 s, or the first row at block + k on the block file). On the ask side a shortfall
  of tokens at landing is bought back at the landing price.
- Triangular routes: the pool's quote is BNB; the USD depth already embeds the bridge, and
  the bridge leg on KuCoin costs its class fee x 0.8 plus an assumed 1 bp half-spread.
- Gas: $0.0057 per cycle (one swap), or $0.15 in the comparison cell.

## Book memory variants

- NONE: every poll sees a fresh snapshot (the pre-audit engine).
- P: price-keyed. A consumed quantity is subtracted from its price while the price is
  present; released when the price disappears or the level grows past the size seen
  (the rule of `scripts/analyse_taker_reality.py`).
- S: moved order by exact size. As P, but a consumed level that vanishes is kept for 300 s
  and re-bound to a level that newly appears on the same side with exactly its last size
  (one-to-one, most recent vanish first); growth never releases the consumption.
- T: as S with a 1% size tolerance.

## Own pool impact

After each replayed swap the pool's post-swap price is computed on the constant product
and the log shift is kept; every later pool price is multiplied by exp(sum of shifts
decayed with the half-life: 300 s, 2,000 s or never). Pure decay, no reconciliation
against observed moves (an assumption; the engine reconciles).

## Gate (the project's rule)

PASS only if at least 10 trades, delivered > 0, delivered >= 50% of decided, and at least
30% of the taken notional still stands at the same price 6 s later.

## Inventory-bounded run

Four buckets of B (USDT and token at KuCoin and on chain). A bid trade needs USDT at KuCoin
and token on chain; an ask trade the reverse. A spending bucket under 25% of B is refilled
from the venue where the asset accumulated: KuCoin withdrawals cost the published fee
(POP 700 POP, minimum 1,400; USDT $1) and land after 900 s; deposits cost $0.006 gas and
land after 600 s; funds in flight are usable at neither venue. Net = delivered minus
transfer costs. The token half is marked at the KuCoin mid (end, low, high over the window).

## Assumptions to keep in view

- Displayed KuCoin levels fill in full at their price with no queue (the strict-fill
  variant limits a fill to what still stands one second later).
- The pool depth is the engine's synthetic depth; the real V3 curve near the tick may be
  deeper or shallower (the depth audit found POP within about 1 bp at $300).
- Transfer delays (900 s / 600 s) are assumed, not measured.
- No sandwiching, no failed transactions, no approval gas, no KuCoin minimum-order rounding.
