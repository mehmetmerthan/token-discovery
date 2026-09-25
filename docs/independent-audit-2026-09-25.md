# Independent audit, 2026-09-25: is arbsim correct, and can it make money?

Asked: decide, from evidence produced in this audit, whether the CEX-DEX arbitrage
simulator works correctly and whether it can make money, without taking the earlier
sessions' conclusion ("correct code, not profitable") or any of their figures on trust.
Branch `independent-audit`. Everything this audit produced is under `audit2/`
(code and small results in git; raw recordings, caches and the 6-hour venue scan on
disk only, listed in `.gitignore`). Nothing under `out/` or `runs/` was touched,
nothing was armed, no order was placed, no key was read.

## 1. The answer

**Correct: yes, for what it books.** The per-trade cash flows of all four taker cycles
and both maker cycles match hand computation to the cent (eleven hand-built cases,
`audit2/review/cashflows-ledger/test_cycles_hand.py`); every one of the 174 trades in
`runs/real1` equals the sum of its own legs; the current build prints gross, transfers
and net side by side; the 1,720 tests and the paper selftest pass. The code-review
findings below change no route's sign. Two of them matter for how the numbers are
read: the engine's own-impact model is weaker than the replays assume (it forgets our
swap as soon as the pool moves in our direction, on 84 of 88 trades in today's run),
and the engine only prices the 24 routes with the largest feed edge each tick, so a
route with a modest real edge can go unmeasured.

**Profitable: no, not as a business, and my own numbers are lower than the project's.**

| route | my replay (engine cadence, moved order counted once, own impact 2,000 s, real gas) | verdict |
|---|---|---|
| POP (KuCoin vs PancakeSwap V3) | passes the gate in all four windows; pooled over 31.97 h of 1-second recordings on three days: $46.51 a day before inventory, **$32 to $39 a day on $4,000** after transfers (identity rule and strict fill bracket), before price risk; today's 8.5 daytime hours were the weakest ($12.57 delivered, $10.10 net) | not a business |
| WOD (new today) | passes the gate on its first recorded day: 79 trades, $13.32 delivered in 8.56 h, $37 a day projected on $4,000, 0 transfers; one day only | a second POP-type route, same structure, same doubts |
| HANA | 6 trades in 8.5 h today (fails on count); on the block file 7 trades keep 50% and fail the 30% persistence test; its value is crash events | fail |
| UB | 0 trades today; 6 trades on the block file, $4.92 | fail |
| AKE | negative at 2 s in every window (night −$14.74, block day −$7.96, today −$15.01 at 1-second cadence) | loses |
| MUBARAK | negative in every 1-second window (night −$54.24, today −$23.05) | loses |
| AIOZ, TOKEN | 0 to 3 trades per window | nothing to trade |

With what capital and after which costs: the figures above are on $1,000 per bucket
($4,000 across USDT and token at KuCoin and on chain), after KuCoin class fees with
the KCS discount, the pool fee, measured gas ($0.0057 a swap), our own pool impact,
the 2-second landing, and transfer fees and delays. They are before the price risk of
holding about $2,000 of an unhedgeable token (POP's token half swung by −$168 to +$45
in 11.5 h on day 2 and by −$114 today against $10 to $23 of income), before KuCoin
minimum-order rounding (about $0.04 on real1's 69 POP legs), and on the assumption
that a displayed KuCoin order fills when sent to. That last assumption is the whole
result: 189 of the 199 day-2 fills lift one bot's re-quoting $16 to $45 ask, and the
live book study found that such asks stand a median 1.3 s before moving.

The strategies the project considered and rejected stay rejected: funding carry on
BTC/ETH/SOL earned 2.45% APR gross over 179 days against a 4.04% to 4.27% T-bill;
no POP perpetual exists on nine venues (6,817 contracts) and no lender lists it;
CEX-CEX arithmetic reproduces and a live 15-minute check found no net-positive route;
KuCoin's maker fee equals its taker fee on all 840 USDT markets.

**Would infrastructure change it? No.** A Tokyo server, an own node or builder bundles
address the routes that lose because someone is faster (AKE, MUBARAK, HANA, UB). On
chain today, the pool reached half of a KuCoin move a median 0.60 s (HANA) and 0.93 s
(AKE) after the move, with 18 distinct crossers on AKE and the crosser at transaction
index 1 in 6 of 9 HANA events; public nodes answer in 76 ms. Winning that race at
16 to 24 bps a leg against firms reacting to 15 to 20 bps moves is a different
company. POP and WOD, the routes nobody patrols (POP: 6 KuCoin moves of 15 bps or
more in 40 minutes, the pool never followed within 60 s), are capped by KuCoin's
book at tens of dollars a day and gain nothing from speed.

## 2. Claims C1 to C14

| claim | verdict | their number | my number | evidence |
|---|---|---|---|---|
| C1 real1 $69.68 gross, $39.76 transfers, $29.92 net; gross printed as net | **confirmed** | as stated | 174 trades sum to $69.678; travel $39.76 = $29.16 withdrawal fees + $10.60 deposit gas; headline "simulated net profit" | `audit2/report_phase0.md`, `audit2/review/cashflows-ledger/transfers_check.out` |
| C2 pre-fix drift booked +$5.06 on trades delivering −$4.14; post-fix pessimistic with the right sign | **partly (post-fix half confirmed on fresh data; pre-fix half not re-tested)** | as stated | today's 2-hour engine run booked WOD $1.67 gross on 9 trades; my replay of the same window delivers $4.64 on 29; on the two matched trades the engine booked $0.13 and $0.16 against $0.14 and $0.20 delivered; AKE/MUBARAK were not traded by the engine | `audit2/engine_run/trades.jsonl`, `audit2/replay/trades/today_partial_day.jsonl_WOD_engine_b0_stale.jsonl` |
| C3 code correct: every leg, class fee x 0.8 on token and bridge legs, pool fee, gas, bridge repurchase; report shows gross/transfers/net | **confirmed** | | 11 hand-computed cycle tests to the cent; 174/174 real1 trades equal their legs; today's report header prints gross −$4.25, transfers −$0.48, net −$4.73 | `audit2/review/cashflows-ledger/`, `audit2/engine_run/report.txt` |
| C4a only POP clears all costs; passes the gate on two days with moved order once, own impact 2,000 s, real gas | **partly**: POP passes on four windows, but WOD also passes today | | POP: night 54 trades 81% kept 52% still; day 2 203 / 90% / 52%; block day 96 / 100% / 66%; today 71 / 96% / 37%. WOD today 79 / 92% / 66% | `audit2/replay/results/*.json` |
| C4b about $44 to $47 a day pooled on $4,000, net of transfers, before price risk | **partly (lower)** | $44 to $47 | $38.59 with exact-size identity, $33.58 with 1% size identity, $32.40 with strict fill; pooled over 31.97 h; today alone $28.61 | `audit2/replay/results/{final,pop_day2,today_pop}.json` |
| C4c replay is 56 to 77% of KuCoin POP turnover | **partly** | 56 to 77% (day 2) | 53% on day 2, 34% night, 28% block day, 23% today at the engine cadence; 75% / 53% / 39% at 1-second cadence | `audit2/replay/kucoin_turnover.py` output in `audit2/replay/results/` |
| C4d POP cannot be hedged | **confirmed** | | 0 POP contracts among 6,817 perpetuals on 9 venues; KuCoin margin excludes POP; Venus core pool has no POP | `audit2/study_alternatives/README.md` |
| C5 naive price-keyed memory inflates POP 4 to 6x | **partly (2.4 to 4.0x)** | day 1 $134 to $21 per 7.7 h; day 2 $138 to $32.50 | block day $88.49 to $22.32 (4.0x); day 2 $113.93 to $30.33 (3.8x); night $45.71 to $19.05 (2.4x); today $41.10 to $12.57 (3.3x); no memory at all is 13x | same |
| C6 AKE and MUBARAK lose at every latency; UB and HANA fail; pools restored at index 1 of the next block by 9 to 12 bots | **confirmed for the routes; partly for the mechanism** | | AKE negative at 1, 2, 4 and 6 s and at +1/+2/+5 blocks; MUBARAK negative in every 1-second window; HANA 7 trades keep 50% and 20% persistence; UB 6 trades. On chain: HANA crossers at index 1 in 6 of 9 known events, pool half-way 0.60 s after KuCoin; AKE half-way in 0.93 s (median 3 blocks), crossers at indices 1 to 68, 18 distinct; 5,000-block history: 9.6 to 14.4% of HANA/UB/AKE swaps at index 0 to 2 | `audit2/study_onchain/live_40min.analysis.txt`, `hist_w1_summary.json` |
| C7 Tokyo server, paid RPC or faster executor would not make it profitable at VIP0 fees | **confirmed as far as measurable** | | public-node RTT 76 to 78 ms; the reachable gaps (POP, WOD) are book-capped and unpatrolled; the patrolled ones are half-closed within a second by many bots | same |
| C8 BSC gas about $0.0057 a swap | **confirmed** | $0.0057 | 0.05 gwei x BNB $778.90: $0.0045 at 116k, $0.0058 at 150k, $0.0064 at 164k gas (2026-09-25 12:37 UTC) | `audit2/report_phase0.md` |
| C9 inventory-free POP fails | **not re-tested** | | the deposit path needs 15 confirmations (6.75 s) plus KuCoin's credit delay and the withdrawal fee is 700 POP ($1.30) against $0.08 median trade profit; both facts re-read from KuCoin today, the replay itself not repeated | KuCoin `/api/v3/currencies/POP` |
| C10 8-exchange scan: about $30 to $41 a day under strict rules; nothing worth a recording | **partly** | $30 to $41 a day over 22.9 h | fresh 6.0 daytime hours (2026-09-25 14:34 to 20:34 UTC, 350 samples): "clean, all legs priced" $30.26 net over 46 routes (19 losing); the strict subset (2+ samples, no outlier, no single venue) sums to about $125 a day at the analyser's ceiling across 20 routes, none above $25 a day; 17 of 350 samples were lost to a scanner crash on a zero-reserve pool | `audit2/venues_fresh_analysis.txt`, `audit2/venues_fresh.log` |
| C11 funding carry 1.6 to 2.1% APR over 179 days; alt rotations lose | **confirmed** | 1.6 to 2.1% | Binance BTC 3.76 / ETH 2.74 / SOL 0.86, equal-weight 2.45% APR gross, 1.38 to 1.96% after one round trip; Bybit 2.24% gross; T-bill 4.04 to 4.27%; alt rotations not re-run | `audit2/study_alternatives/README.md` |
| C12 CEX-CEX about $0 a day at $1k to $10k, noisy $150 to $470 at $100k | **partly** | | the reports' arithmetic reproduces to the cent; "$0 at $10k" depends on excluding two one-venue events (with them $23 to $44 per 2 h); live 15 min on the named pairs: 0 of 90 samples net-positive | same |
| C13 market making and LP lose | **confirmed as measured** | | maker fee equals taker fee on 840 of 840 KuCoin USDT markets; POP round trip 48 bps against a 48.9 bps spread; the LP part is a realised-variance result for 30 days that included a 75% fall, not a structural one | same |
| C14 live path unarmed and cannot send; rehearsal 23/23; 19 findings fixed except latency and fee-on-transfer | **partly verified** | | 85 guard tests pass; `armed` is fixed at construction and sealed against reassignment in the rails, the EVM trader and the KuCoin trader; no `--arm` path exists; both broadcast paths call `rails.check`, which raises unless armed. The armed path's correctness (idempotency, hedge sizing, encodings) and the rehearsal were not re-reviewed: the agent assigned to it did not finish | `arbsim/live/safety.py:267`, `evm_trade.py:835`, `kucoin_trade.py:559`; `audit2/review/` |

## 3. Code findings

Six review dimensions were planned; four finished (cash flows and the real1 ledger;
bot decision path and timing; book memory, drift and own impact; inventory, report,
fees and depth). Each finding below was reproduced by the finder's own script or test
under `audit2/review/<dimension>/`; the planned second-pass adversarial verification
did not run (session limits), so they are reported as reproduced, not as independently
re-verified, except where I checked them myself. None changes a route's sign.

| # | severity | direction | where | finding | dollar effect | reproduction |
|---|---|---|---|---|---|---|
| 1 | medium | overstates | `runs/real1/report.txt:9` | headline "net" never subtracted transfers (C1) | $39.76 on real1 | `review/cashflows-ledger/transfers_check.py` (checked by me too) |
| 2 | medium | understates | `arbsim/core/costs.py:296` (old table) | real1 charged table gas: $27.87 on 174 swaps against about $2.09 at measured gas; deposit gas $10.60 against $1.41 | real1 would read $95.46 gross / $64.89 net on gas alone | `review/cashflows-ledger/ledger_check.py` |
| 3 | medium | overstates (Ethereum routes) | `arbsim/sim/drift.py:253,257` | the 6-second follow-up read lands in the same 12-second Ethereum block about half the time, giving 0.0 bps drift samples; the other half is a one-block move scaled x1.58 instead of x1.12 | today's run: PHA booked +$32.65 on 13 zero-drift trades and −$49.96 on the other 10; $21 to $30 under-charged | `review/bot-timing/test_bot_timing.py`, `review/bookmemory-drift-impact/test_bookmemory_drift_impact.py` |
| 4 | medium | understates coverage | `arbsim/sim/engine.py:566-577` | the 24-evaluation cap bound on all 1,199 ticks today; slots go to the largest feed edge, which favours stale feeds; at least 6,581 flagged route-ticks were never priced | unknown; the engine cannot say a route has no edge if it never prices it | `review/bot-timing/route_counters.py` |
| 5 | medium | neutral | `arbsim/sim/bot.py:1850` | token inventory is carried at cost and never marked to market | real1: MUBARAK +$237.64, POP −$53.97, AKE −$45.62 of unrecorded price change against $10.48, $25.53 and $1.55 of booked profit | `review/inventory-report-fees/mtm_and_pop_route.py` |
| 6 | info | neutral | `arbsim/sim/bot.py:1655` | own impact is forgotten once the pool moves past our post-swap price in our direction; on 84 of 88 trades today it lasted one tick, so the 2,000 s half-life almost never governs in the engine | $0.25 today, $0.48 in real1; means the replays (which keep the impact) are stricter than the engine | `review/bookmemory-drift-impact/quantify_runs.py` |
| 7 | low | overstates | `arbsim/sim/bookmemory.py:289` | a moved order whose size changed by one token is new liquidity and is eaten whole again | inside the project's own POP bracket (exact-size vs 1% identity: $38.59 vs $33.58 a day here) | `review/bookmemory-drift-impact/test_bookmemory_drift_impact.py` |
| 8 | low | understates | `arbsim/sim/bookmemory.py:276` | a cancelled order binds to a stranger's fresh same-size level, which is then refused for as long as it re-quotes | today: 3,806 relocation hops on 75 levels, $2,588.89 of depth refused, share unknown | same |
| 9 | low | understates | `arbsim/sim/bot.py:838` | the screen's repeat guard compares the lagging feed price with the chain price of the last trade, blocking re-evaluation until the feed catches up | up to 220 refusals today on the routes that trade most | `review/bot-timing/test_bot_timing.py` |
| 10 | low | overstates | `arbsim/sim/bot.py:820`, `drift.py:388` | one implausible screen reading lifts a route's believability ceiling for the run; a thin favourable follow-up credits a gain from one observation | $0 in both runs | same |
| 11 | low | understates | `arbsim/sim/portfolio.py:358` | a deposit is charged a swap's 150k gas rather than a transfer's 50 to 65k | real1 about $6 of the $39.76 transfers; under $0.30 a day now | `review/inventory-report-fees/test_inventory_mechanics.py` |
| 12 | low | neutral | `arbsim/sim/portfolio.py:361`, `bot.py:1722` | deposit gas never leaves a bucket; profit is always credited to the CEX settlement bucket | sizing only, totals unchanged | same |
| 13 | low | understates | `arbsim/exchanges/kucoin.py:102` | the percentage `withdrawFeeRate` is never read (USDT/USDC on Ethereum 0.2%) | $0 on the runs checked | same |
| 14 | low | safety | `arbsim/sim/checkpoint.py:79` | a second run into a finished run directory appends to trades.jsonl while report.json is overwritten | $0 on the evidence files (counts reconcile) | same |
| 15 | low | neutral | `scripts/scan_venues.py:586` | a pool with zero reserves raises inside `sample_once` and the whole 60-second sample is lost | 17 of 350 samples (4.9%) lost in today's scan | `audit2/venues_fresh.log` |
| 16 | info | verification | `arbsim/sim/execution.py`, `arbsim/core/amm.py:197`, `arbsim/exchanges/kucoin.py:199` | cycle cash flows match hand computation to the cent; the POP synthetic-depth model is within 0.2 / 1.2 / 4.1 bps of PancakeSwap QuoterV2 at $50 / $300 / $1,000; fee classes, POP order increments and BEP20 transfer rules match the live API | none | `review/cashflows-ledger/test_cycles_hand.py`, `review/inventory-report-fees/pop_quoter_check.py`, `live_kucoin_check.py` |

The live path: the 85 tests in `tests/test_live_scripts.py` and `tests/test_live_safety.py`
pass; `armed` is a construction argument sealed by `__setattr__` in all three classes;
the only arming-related string in `scripts/` is the rehearsal's statement that it
accepts no `--arm`; both broadcast paths pass through `SafetyRails.check`, which
raises `LimitBreached("live trading is not armed")`. I did not re-review the armed
path's correctness.

## 4. Re-derivation and end-to-end tests

### 4.1 Baseline (`audit2/report_phase0.md`)

1,720 tests pass in 74 s; the selftest replicates the paper (8 groups). Every raw file
parses (126 bad lines in `dc_universe` only), no duplicate lines; the windows are as
the project states: the "final" 12-hour recording is a night run (19:33 to 07:33 UTC),
the block file is 7.83 daytime hours with a 356 s outage at 17:09 UTC and 4.3% of
blocks missing, day 2 is 11.50 daytime hours. About half of POP's rows repeat the
previous KuCoin sequence number; books with the same sequence are identical, so the
book was idle, not cached.

### 4.2 My replay (`audit2/replay/replay.py`, method in `audit2/replay/README.md`)

Written from scratch, imports nothing from `scripts/analyse_*` or the evidence code;
nine hand-computed unit tests. Trade model: threshold break-even + 30 bps re-priced to
measured gas; KuCoin leg walked over the stored ten levels at or better than the limit,
capped at $300 and the depth ceiling, class fee x 0.8; DEX leg on the constant-product
depth implied by the recorded slippage, pool fee on the input, decided at the decision
row and delivered at the first row 2 s later (or block + k); memory NONE / price-keyed
/ moved order by exact size / within 1%; own impact decaying with a 300 s, 2,000 s or
infinite half-life; strict fill (only what still stands 1 s later); four-bucket
inventory with KuCoin's published withdrawal fees and 900 s / 600 s delays; the
project's gate. Cells: `audit2/replay/results/{final,pop_day2,blocks,today_day,today_pop}.json`,
trade logs under `audit2/replay/trades/`.

Blind check: a second implementation written by an agent that had not seen my code
(`audit2/verify_replay/README.md`) reproduced every key cell within $1 or 10% (AKE,
MUBARAK, TOKEN and AIOZ at the engine cadence to the cent) and three of my trades by
hand to six decimals; the only systematic difference is the reading of "the vanished
level's last size", worth at most $2 per cell.

POP, engine cadence (every 6 s), 2 s landing, real gas:

| window | hours | no memory | price-keyed | moved order (S) + impact 2,000 s | 1% identity (T) | strict fill | still there 6 s | inventory net at $1,000 per bucket | KuCoin turnover share |
|---|---|---|---|---|---|---|---|---|---|
| night 09-22/23 | 12.00 | $277.16 | $45.71 | 54 trades, $23.51 decided, $19.05 delivered (81%) | $18.22 | $15.84 | 52% | $18.05 (2 transfers, $1.01) | 34% of $11,274 |
| block day 09-23 (+1 block) | 7.83 | $345.59 | $88.49 | 96, $22.34 / $22.32 (100%) | $19.03 | $19.97 | 66% | $18.90 (4, $2.64) | 28% of $8,699 |
| day 2 09-24 | 11.50 | $394.92 | $113.93 | 203, $33.80 / $30.33 (90%) | $25.60 | $23.55 | 52% | $23.26 (10, $6.34) | 53% of $10,996 |
| today 09-25 | 8.47 | $243.25 | $41.10 | 71, $13.09 / $12.57 (96%) | $10.09 | $12.62 | 37% | $10.10 (4, $2.47) | 23% of $9,267 |

Pooled over the 31.97 h of 1-second recordings and scaled to 24 h: $46.51 a day before
inventory, $38.59 net at $1,000 per bucket, $33.58 with the 1% identity, $32.40 with
strict fill. Poll phase moves the day-2 cell between $28.48 and $33.96 (mean $30.83);
landing at 1, 4 or 6 s instead of 2 s changes it by less than $1. Impact half-life
300 s gives $40.57 on day 2, no recovery $21.13; 1-second cadence gives $33.66 on day 2
and $22.98 at night. The mark-to-market of the token half at $1,000 per bucket: night
−$25 to +$117, day 2 −$168 to +$45, today −$114 to +$9.

The book behind POP's trades (`audit2/replay/results/book_behind.txt`): the taken
levels had stood a median 1.0 to 2.9 s (46 to 59% under 2 s); 55 to 79% of the taken
notional is still at the same price 1 s later and 37 to 52% 6 s later; the same sizes
recur at many prices (13,432 POP taken 10 times at 10 prices on day 2, 47,684 three
times at three prices for $264.79). Day 2's median trade is $19.68.

Other routes (key cell, engine cadence unless stated): AKE night 4 trades −$2.54, at
1-second cadence 20 trades −$14.74; block day 1-second 14 trades −$7.96; today
1-second 15 trades −$15.01. MUBARAK night 3 trades −$6.73, 1-second 26 trades
−$54.24; today 1-second 13 trades −$23.05. HANA block day 7 trades $11.28 (50% kept,
20% still there); today 6 trades $4.12, 34 trades $19.20 with no memory. UB block
day 6 trades $4.92; today none. WOD today: 79 trades, $14.47 / $13.32, 66% still
there, 21 buys and 58 sells, PASS; 1% identity $12.68; strict $10.71; 1-second cadence
128 trades $19.64; inventory net $13.32 with no transfer needed; the taken levels are
81 distinct sizes (no fixed-size ladder), 77% still there 1 s later.

### 4.3 Live public-data tests (all 2026-09-25 UTC)

- **Engine run** (`audit2/engine_run/`, 12:31 to 14:33, current build, `--evm-only`):
  88 trades, gross −$4.25, transfers −$0.48, net −$4.73; drift charged $89.57 on 68
  trades (PHA on Ethereum −$49.96, QI −$33.41). POP was not in its universe: KuCoin's
  24-hour POP turnover was $49,625, under the $50,000 discovery floor. On WOD the
  engine booked less than my replay delivers on the same trades (finding C2 above).
- **Fresh 1-second recordings** (`audit2/recordings/`, 12:26 to 21:00 for HANA, UB,
  AKE, MUBARAK, AIOZ, WOD; 12:29 to 20:58 for POP through `audit2/record_pop.py`,
  which lowers only the volume floor): 181,386 + 30,066 rows, 0 skipped. Results in
  4.2. The project's own analyser on the same files (price-keyed): POP 181 trades
  $36.29 at 6 s, WOD 109 trades $17.50, HANA 26 trades $15.36, AKE −$13.76 and
  MUBARAK −$22.90 at 1-second cadence (`audit2/project_analysers/analyse_today_*.txt`).
- **On chain** (`audit2/study_onchain/`; the agent's write-up failed on the session
  limit, its data and analysis script are complete): 5,000 blocks (about 37 min to
  17:11): POP 491 swaps, median transaction index 58, 1.2% at index 0 to 2, nine
  near-identical addresses each making about 44 swaps of about $210 that move the pool
  15.8 bps (volume bots, not arbitrage); HANA 160 swaps (14.4% at index 0 to 2), UB
  324 (9.6%), AKE 2,467 (11.4%, 162 at index 1), 12 distinct senders per pool. Live
  40 minutes (17:12 to 17:50) with KuCoin's match and depth feeds and per-block pool
  reads: HANA 26 KuCoin moves of 15 bps or more, KuCoin first in 22 of 25 resolved,
  pool half-way 0.60 s later (median), crosser at index 1 in 6 of 9 known; AKE 122
  events, KuCoin first in 111 of 119, half-way 0.93 s later (median 3 blocks, p90 39),
  18 distinct crossers; UB 11 events, 9 resolved, half-way 0.43 s; POP 6 events, none
  resolved within 60 s. RTT to the three public BSC nodes 76 to 78 ms median.
- **POP book live** (`audit2/study_popbook/`, same caveat): 41.9 min from 15:59 with
  50-level depth every 100 ms and the match feed: 56 taker trades, $1,747.57 traded
  ($41.66 a minute, median minute $10.00; one $394.53 buy lifted seven levels); the
  trade condition (ask at or below pool less 65 bps) held 47.8% of seconds with a mean
  qualifying notional of $15.76; 152 qualifying ask instances from 77 orders stood a
  median 1.3 s (p90 32 s); outcomes: 110 moved at the same size, 14 taken by other
  takers ($518.38 of $3,197.04), 17 overtaken by the pool, 6 cancelled. Of 99 levels
  hit by real trades, 55 were gone at the next 100 ms snapshot. A second 40.9-minute
  window from 20:02: the condition held for 1 s in total, turnover $9.29 a minute, all
  of it one bot's $9.97 to $10.01 trade every 65 s.
- **Venue scan** (`audit2/venues_fresh.jsonl`, 14:34 to 20:34, 8 venues, 350
  samples): see C10. The largest raw gaps are MEXC single-venue routes with unknown
  transfer status (ALLINU, CELL, SIREN, ZKJ), as in the project's scan.
- **Alternatives** (`audit2/study_alternatives/README.md`): see C11 to C13.

## 5. The user's manual gap observations

Not yet received. The user reported seeing significant, persistent CEX-DEX gaps by
hand; this audit needs the token, the two venues, the time (UTC) and the size of each
gap to check it. The tools to do so are in place: `audit2/replay/kucoin_turnover.py`
for the KuCoin side, the recorder for a fresh 1-second series, DexScreener and the
public BSC nodes for the pool, KuCoin `/api/v3/currencies` for transfer status and
GoPlus for token tax. Today's scan already labels the usual explanations: a closed
deposit or withdrawal (MEXC routes), a different asset under the same symbol (the two
other "POP" tokens), a transfer tax, a pool fee tier read wrongly, or a book too thin
to take more than a few dollars. This section will be filled in when the specifics
arrive.

## 6. What remains unknown

- Whether a KuCoin POP or WOD order that shows for 1.3 s fills for an outside taker
  sent within about 200 ms, and what its owner does after being hit. 14 of 152
  qualifying asks were taken by others in 42 minutes, so some do fill; the replays
  assume all do. Only a real, user-authorised $10 to $20 probe can settle it.
- KuCoin's deposit credit time and the real withdrawal latency (assumed 600 s / 900 s).
- WOD has one recorded day. POP has four windows in one week of one token's regime.
- The armed live path's correctness was not re-reviewed here; the pre-fix half of C2
  and the inventory-free replay (C9) were not repeated.
- Two review dimensions (analysers and scanner in depth; live-path correctness and
  test coverage) did not complete.

## 7. Recommendation

Close the strategy. The simulator is correct for what it books and the measurements
are honest, but the only routes that survive every cost are one or two thin,
bot-quoted KuCoin books worth about $30 to $40 a day on $4,000 of capital held in
unhedgeable tokens whose daily swings are several times that income. No capital,
infrastructure or further recording changes that order of magnitude. If the user
wants to keep the option open, the one cheap, informative step is the runbook's
user-authorised $10 to $20 POP (or WOD) probe during 09:00 to 12:00 UTC, which tells
whether a displayed order fills and how KuCoin reports the fee; it cannot show profit.
Before any such step, fix finding 15 (the scanner crash) and finding 3 (Ethereum
drift samples) if the engine is to be run again, and keep `audit2/` as the evidence of
this audit alongside `docs/evidence-2026-09-24/`.
