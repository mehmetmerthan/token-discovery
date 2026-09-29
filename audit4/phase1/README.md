# audit4 / phase1: is the engine's core arithmetic correct?

Status: DONE (2026-09-29). Branch `independent-audit-4`. Nothing under arbsim/, scripts/,
tests/, docs/, config.yaml, out/, runs/, audit2/ or audit3/ was modified; everything here is
new under `audit4/phase1/`.

## Verdict

**The arithmetic is correct.** I found no discrepancy that changes a booked profit. My own
implementation of every taker topology and direction agrees with the engine to within
$0.0000174 on 37,200 randomised cases. The largest difference is 0.74 ppm of notional, and it
comes from the engine's bisection for the bridge repurchase. Both sides agree on every abort
(0 disagreements). The engine's fee inputs match KuCoin and the chain today (13 of 13 symbols,
5 of 5 pools). Reports reconcile to the cent in both existing runs and in an offline run of my
own: gross equals the sum of the trades, and net equals gross less transfers.

What remains are input assumptions and reporting details, listed under "Observations". Each is
worth at most a few dollars on the runs I checked, or is inactive with the shipped config.

This phase does not judge the realism layers (drift, book memory, own impact, sizing, repeat
guard, participation). It only shows that, given a book, a pool and fees, the cash each cycle
books is right, and that the report adds it up correctly.

## Run it

```
venv/Scripts/python.exe -m pytest audit4/phase1 -q -o addopts=""     # 38 passed in 8.5 s
venv/Scripts/python.exe -m audit4.phase1.run_compare --n 5000 --n-edge 400   # 37,200 cases, 14 s
venv/Scripts/python.exe -m audit4.phase1.synthetic_run                # offline engine run, 4 s
venv/Scripts/python.exe -m audit4.phase1.venue_check                  # 1 KuCoin request + 5 eth_call
```

## Files

| file | what |
|---|---|
| `ref.py` | Independent implementation that does not import arbsim: book walks (spend a budget, sell a quantity, buy an exact quantity in closed form), a V2 pool with the fee on input and concentration scaling, synthetic balanced reserves, taker cycles for 2 topologies x 2 directions, and the maker cycle. |
| `harness.py` | Random case generator. Its engine adapter builds the engine's objects through the engine's own parsers (`fees_from_ticker`, `Route.adopt_cex_fees`, `_reconcile_reserves` for V3, `DexPool.to_pool`, `OrderBook.from_raw` from strings) and then calls `arbsim.sim.execution.execute_taker_cycle` / `execute_maker_cycle`. |
| `run_compare.py` | Large comparison. Writes `outputs/cycles_summary.json` and `outputs/cycles_worst.csv`. |
| `test_cycles.py` | Pytest: 1,000 random cases plus 150 per edge case for each topology x direction, maker cycles, fee class, synthetic reserves (feed parser and chain `repriced`), chain price decoders, gas conversion, and one case worked by hand. |
| `test_rotation.py` | 12 scripted rotation scenarios with expected values computed by hand, driving `RouteBot._rebalance` and `rotate`. |
| `synthetic_run.py` | Short offline `SimulationEngine` run. It uses my own stub KuCoin, feed and chain (not the ones in tests/), two routes on bsc (two-point and triangular), rotations switched on, and is written through the engine's own `write_outputs` to `outputs/synthetic_run/`. |
| `test_report.py` | Reconciliation of the synthetic run, `audit3/engine_full` and `runs/real1` (read-only), plus leg-level checks on every booked trade in both runs' trades.jsonl. |
| `venue_check.py`, `test_venue_inputs.py` | Engine fee inputs checked against KuCoin `allTickers` and the chain's `fee()`. Output: `outputs/venue_inputs.json` (2026-09-29). |

## 1. Taker cycle: engine vs reference

Random cases use books of 1-30 levels on each side with $1-$5,000 per level, token prices from
$0.000001 to $2,000, spreads of 0.5-400 bps and steps of 0.1-150 bps between levels. Pools are
placed ±800 bps from the exchange mid, with TVL from $2k to $20M; 35% are concentrated
(synthetic balanced reserves, concentration 1, 2.5 or 1-10). Pool fees are 1, 5, 10, 25, 30 or
100 bps, or uniform on 0-300 bps. Fee classes are 1, 2 and 3. Gas ranges from $0.001 to $5 and
notionals from $1 to $1,000. 30% of two-point cases have a non-USDT stable pool, which adds the
conversion fee. Triangular bridge books have 1-30 levels, and the bridge price sits within
±30 bps of the bridge book mid.

Edge cases, 400 per group:
- `thin_book`: 1-3 levels of $0.50-$50, so the book runs out.
- `thin_bridge`: one bridge level of $0.50-$20.
- `small_pool`: TVL $20-$2,000.
- `tiny`: notional $0.001-$1.
- `exact_book`: notional equal to the whole visible side, ×1, ×(1-1e-6) and ×(1+1e-6).

From `outputs/cycles_summary.json` (seed 20260929):

| group | cases | both executed | both aborted | abort disagreements | max abs diff | max diff (ppm of notional) |
|---|---|---|---|---|---|---|
| two-point, buy CEX / sell DEX | 6,600 | 6,074 | 526 | 0 | $7.3e-12 | 1.3e-09 |
| two-point, buy DEX / sell CEX | 6,600 | 6,133 | 467 | 0 | $7.3e-12 | 9.1e-09 |
| triangular, buy CEX / sell DEX (Eq. 32, 36-39) | 7,000 | 6,046 | 954 | 0 | $9.1e-12 | 2.5e-08 |
| triangular, buy DEX / sell CEX incl. bridge repurchase (Eq. 40-43) | 7,000 | 6,106 | 894 | 0 | $1.74e-05 | 0.74 |
| two-point maker bid / ask | 2,500 / 2,500 | all | 0 | 0 | $8.0e-09 | 0.0028 |
| triangular maker bid / ask | 2,500 / 2,500 | 2,475 / 2,467 | 25 / 33 | 0 | $3.5e-06 | 0.0046 |

- Every executed case also matches on the exchange fees in the ledger (largest difference
  $2.8e-08), on gas (exact), and on the amount sent to the pool (relative difference ≤ 5e-16).
  Every `Fill.consumed` list sums to its fill.
- The only visible difference sits in the triangular buy-DEX direction. `_walk_bridge` finds the
  budget that buys an exact bridge quantity by bisection, stopping at 1e-9 of the budget. My
  reference walks the asks in closed form. The largest dollar difference ($0.0000174) was on a
  $27,045 "exact_book" case.
- Aborts cover four reasons: `insufficient cex ask depth`, `insufficient cex bid depth`,
  `insufficient bridge bid depth` and `insufficient bridge ask depth`. The engine and the
  reference agree on every one, including notionals within 1e-6 of the whole book.
- One case worked by hand (`test_worked_two_point_by_hand`): asks 1.00×100 and 1.01×100, a pool
  of 10,000 TKN / 10,500 USDT at 25 bps, class 3 (24 bps), gas $0.10 and $150 notional give a
  profit of $3.83 in the engine, in the reference and on paper.
- The maker cycle is not used by the shipped config (`strategy.taker_only: true`). It was
  checked anyway.

Conventions the reference implements independently (all confirmed by the match):
- The KuCoin fee is takerFeeRate × takerCoefficient × 0.8, charged on the quote amount actually
  filled.
- The V2 pool charges its fee on the input.
- V3 pools get synthetic balanced reserves: half the TVL on each side at the true price, scaled
  by `concentration`. `repriced()` builds the same reserves from a chain price
  (`test_synthetic_reserves_both_parsers`, 2,000 cases, relative difference ≤ 1e-12).
- Stablecoins are valued at par, with the conversion fee on the DEX leg's USD amount.
- Gas is one swap per cycle.
- The triangular buy-DEX direction spends notional / bridge price of the bridge on chain and buys
  exactly that quantity back on KuCoin. The buy-CEX direction sells on KuCoin exactly the bridge
  the pool paid.
- The chain decoders match my own formulas on 2,000 cases (`price_from_reserves` ≤ 1e-12,
  `price_from_sqrt_price_x96` ≤ 1e-9). Gas works out to 0.05 gwei × 150k × $600 = $0.0045.

## 2. Inventory rotation (`test_rotation.py`, 12 scenarios, all pass)

The expected values were computed by hand from the documented rule, with capital $1,000, a
$62.50 low mark, $250 moves, $312.50 required in the source, 600 s patience and a 2x earnings
multiple:

- **Token deposit after patience.** Nothing happens at t=0 or t=599. At t=600 the deposit is
  sent: the chain bucket goes from $450 to $200, $250 is in transit and $0.02 of gas comes out
  of profit. It is not landed at t=719 and lands at t=720 (bsc deposit delay 120 s).
- **Token withdrawal.** 0.5 TKN × $2 = $1.00 fee, $249 in transit, profit $5 → $4, and it lands
  at t=1200 (bsc withdrawal delay 600 s).
- **Earnings rule.** A route with $1.99 realised profit is refused a $1.00 withdrawal
  (`rotations_unearned`); the same withdrawal proceeds at $2.00.
- **Other refusals.** Refused below the withdrawal minimum, when the source holds $312.49
  (proceeds at $312.50), while a transfer is pending, when withdrawals are disabled, and when the
  asset is unknown on the chain.
- **Triangular quote side.** Uses the bridge bucket and the bridge price: a 0.001 BNB fee at
  $600 is $0.60, leaving $249.40 in transit.
- **Two-point USDT withdrawal.** Values USDT at par.
- **Low-bucket clock.** Resets when the bucket recovers.
- **Trade settlement.** `_spend_inventory` plus profit changes the inventory total by exactly
  the profit, for both topologies and both sides.

## 3. Report reconciliation (`test_report.py`, all pass)

**Offline synthetic run** (`outputs/synthetic_run/`): 14 trades, 21 rotations (10 withdrawals).
- The report prints "trade profit (gross) $64.33", "inventory transfers -$8.12" and "simulated
  net profit $56.21". These equal the sum of the trade records ($64.33), and $64.33 - $8.12.
- Checked independently: the ledger's gas equals gas × (trades + deposits); travel equals
  withdrawal fees + deposits × gas; each bot's `realised_profit_usd` equals its gross less
  travel; each route's inventory total equals $1,000 + gross − withdrawal fees (deposit gas is
  paid in the native coin, which no bucket holds).
- report.json, trades.csv, the per-route and per-token rows, and the printed headline all agree.

**audit3/engine_full** (the current build, read-only):
- The 708 trades in trades.csv sum to -$161.92, which is the report's gross.
- The travel cost of the 136 routes sums to $35.26.
- Net is -$197.18 = gross − travel, and the same holds for every route and every token.

**runs/real1** (the pre-fix build):
- The report's only total, $69.68, equals the sum of the 174 trades. It is gross, as CLAUDE.md
  says.
- The routes' travel costs sum to $39.76, so net is $29.92, confirming the documented
  correction.

**Leg-level checks on every booked trade** (174 in real1, 708 in engine_full, in
`outputs/legs_*.json`), with 0 problems:
- the cash legs plus the drift leg sum to the booked profit;
- the token quantity is the same on both venues;
- every triangular buy-DEX trade has its `cex_market_buy_bridge` leg, for exactly the bridge it
  spent;
- every triangular buy-CEX trade sells exactly the bridge it received;
- every exchange leg's fee rate equals the route's class fee × 0.8.

## 4. Engine inputs against the venues (`outputs/venue_inputs.json`, 2026-09-29)

- **KuCoin `allTickers`** (one public request). POP, Q, QNT, PAAL, ANYONE, PHA, WOD, SOON, ACN,
  XCN, ETH, BNB and USDC against USDT: takerFeeRate is 0.001 on all of them. Coefficient × rate
  equals the `cex_taker_fee_bps` / `bridge_taker_fee_bps` the engine used in engine_full on 13 of
  13. USDT markets by class today: class 1 = 367, class 2 = 220, class 3 = 253.
- **Pool `fee()` via eth_call** (publicnode). POP, Q and WOD (bsc) are 1 bps, QNT (ethereum) is
  30 bps and ANYONE is 100 bps. All 5 equal the engine's declared fee.
- **Token withdrawal fees**, from the public KuCoin currencies file already fetched in
  `audit4/data/withdraw_fees.json` (no new request). They match all 37 traded routes in
  engine_full, except AWE on base: 10 AWE in the run against 30 AWE on 09-28. This is a later
  change at KuCoin, not an error; the engine re-reads each asset's record every 1,800 s.

## Observations (none changes a booked profit by more than a few dollars on the runs checked)

1. **Stable conversion is 1 bps; KuCoin charges 8 bps** (`config.yaml` `fees.stable_conversion_fee:
   0.0001`, applied at `arbsim/sim/execution.py:233,288,328`). USDC-USDT is class 1 (8 bps after
   KCS). 1 bps is right only if the conversion is done on chain in a 0.01% stable pool, and even
   then it pays gas per conversion.
   - Direction: optimistic.
   - Effect if the conversion goes through KuCoin (7 bps more): at most $1.71 on engine_full
     (10 trades, $2,449.99) and $0.04 on real1 (1 trade, $63.64).
2. **The report's cost lines do not add up exactly to the profit.** They are attribution only;
   profit comes from the cash legs, which are exact. In random cases, ((edge at the touch) −
   (sum of ledger costs) − profit) is a median 0.01-0.09 bps of notional, p90 2-3 bps, and p99
   40-70 bps in cases with large slippage. There are three causes:
   - CEX slippage is booked as quote × (avg/best − 1) (`execution.py:369,393`) rather than
     base × (avg − best).
   - The DEX fee and slippage are both valued at spot (`execution.py:213-214,323-324`), so the
     s × f cross term is counted twice.
   - The bridge's half-spread from the ticker mid to the touch is attributed to no cost line.
   - Direction: none on profit. Only the cost breakdown in report.txt/report.json is affected.
3. **L2 gas is not measured.** Gas is `eth_gasPrice × 150,000 × native` (`arbsim/core/costs.py:374`,
   `arbsim/sim/engine.py:382`). This leaves out Base's separate L1 data fee, and Arbitrum's gas
   units include its L1 component, so 150k is likely low there.
   - Direction: optimistic.
   - Effect: engine_full has 3 trades on base (AWE) and 7 on arbitrum (RAIN). The likely effect
     is cents.
4. **Latent: a concentration factor above 1 can pay out more tokens than the pool holds**
   (`arbsim/core/amm.py:117-125,219`). With concentration 10 and 100 tokens in the pool, the
   model pays 500 tokens (`test_observation_concentration_above_one_...`). This is inactive
   because `filters.concentration_factor` is 1.0.
5. **Latent: Solidly stable pools are priced as constant product from their reserves**
   (`arbsim/exchanges/evm_rpc.py:765-781`, `DexPool.repriced`). The x³y + y³x curve is not
   modelled. It is inactive in the runs checked: the only Aerodrome route traded (AWE,
   0xcb7f…5521) returns `stable() = 0` (one eth_call).
6. **Latent: a ticker without `takerCoefficient` is read as class 1** (`arbsim/exchanges/kucoin.py:218`,
   `or 1.0`). This is optimistic if KuCoin ever omits the field. All 840 USDT tickers carry it
   today.
7. **Not modelled:** KuCoin lot and price increments, and minFunds (fills are continuous).
   Immaterial above the $10 trade floor.
