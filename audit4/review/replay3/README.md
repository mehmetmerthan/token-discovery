# Review of audit3's replay: replay3.py and the verdict pipeline

Reviewer: audit 4, 2026-09-29. Scope: `audit3/replay/replay3.py` (1,153 lines),
`run_batch.py`, `run_replay.py`, `forensics.py`, `audit3/final_table.py`,
`audit3/replay/test_replay3.py`. Read-only use of audit3's code and recordings;
every file written is in this folder. No network use beyond ~200 public-RPC
`decimals()` calls (throttled 0.4 s) for one data check.

Dollar figures are per recorded window: Sunday b1 = 9.0 h, Monday b2 = 12.0 h.
"live net" = audit3's verdict cell `live_ioc_inv1000` (swap first, IOC hedge,
$1,000 per bucket), net of transfers, before token mark-to-market.

## 1. Bottom line

- **The replay reproduces exactly.** Re-running audit3's verdict cell on all 428
  Sunday routes that traded gives the audit's figures to the cent: 47 routes
  PROFITABLE, $687.60 net ($591.19 de-duplicated), the 7 survivors $76.64
  (audit: $76.65). The patched copy with its new flags off matches replay3 on
  428/428 routes.
- **Arithmetic is right; I found no sign or unit error in the cycle pricing**
  (two-point and triangular, both directions, fees, gas, taxes, pool math,
  bridge leg, own impact, memory). audit3's 16 tests pass; my 9 reproductions
  pass.
- **But the verdict cell is pessimistic, in several ways, and each one takes
  away real profit.** Two are plain defects: F1, the withdrawal fee on the quote
  side of triangular routes is priced at $4,000 for ETH-bridged routes; F6,
  the Solana Jupiter correction is applied per coin instead of per route, which
  mis-prices a route by up to ~70 bps a trade. Three are cases where the replay
  does something different from the project's own live code: F2, the swap has
  no amountOutMin and so never reverts; F3, the IOC remainder is dumped through
  the book at once instead of being held; F4, Solana hedges go out ~3 s late.
  With the defects fixed and the live code's behaviour followed ("fair_touch":
  F1 + F2 + F3 valued at the touch + F4), Sunday becomes:

  | Sunday b1, 9.0 h | audit3 (orig) | fair_touch | fair2 (remainder at mid: upper bound) |
  |---|---|---|---|
  | all 428 routes that traded, summed | -$230.73 | $2,567.60 | $3,434.23 |
  | routes PROFITABLE by the pre-set rule | 47, $687.60 | 52, $1,041.12 | 52, $1,145.42 |
  | same, one route per book/pool/mint | 39, $591.19 | 43, $903.15 | 43, $970.90 |
  | the 7 survivors | $76.64 | $95.55 | $124.32 |

  | Monday b2, 12.0 h (no Solana) | audit3 (orig) | fair_touch | fair (mid) |
  |---|---|---|---|
  | all 459 routes that traded, summed | -$1,285.73 | $1,216.16 | $1,820.22 |
  | routes PROFITABLE | 35, $194.89 | 38, $252.34 | 39, $324.91 |
  | same, de-duplicated | 29, $185.80 | 32, $233.52 | 33, $304.46 |
  | routes passing both days (Solana: + audit3's trigger test) | 16 | 20 | 20 |
  | the 3 non-Solana survivors (XCX, COQ, LINGO) | $24.32 | $24.68 | $25.53 |

  New two-day passes under fair_touch: bingx STONK, mexc READY, htx MET
  (Solana, via their trigger tests) and gate R2 ($0.57 / $1.12). The
  replay reproduces b2 exactly too (0 of 459 routes differ; 16 two-day passes).
  Section 4 has every variant. **The negative conclusion survives**:
  even the upper bound is about $1,000 in 9 h spread over ~50 routes and
  ~$200,000 of buckets, in unhedged meme-coin inventory. But audit3's two
  headline claims that rest on this replay are too low: "summed over all
  routes, the design loses" (Sunday -$230.73) is mainly an artefact of F2 and F3.
- **The pre-set rule removes profit that comes back out of sample** (F7). On
  the 230 routes recorded on both days, the 74 that failed on Sunday *only*
  because of the engine-cell gate (mostly "fewer than 10 trades in 9 h") made
  $144.92 on Monday with 51 of 74 positive. The rule's own 22 Sunday picks made
  $69.39. Picking "live net > 0 on Sunday, not a standing gap, tax known" gives
  96 routes and $214.31 on Monday (68 positive). That is a better selector than
  the rule, but it is still ~$200 in 12 h on ~$400,000 of buckets.

## 2. Findings

Severity is about the effect on audit3's reported numbers. "Direction" is
the effect of the defect on reported profit.

### F1 (proven defect, medium; understates) Triangular routes: quote-side withdrawal fee = USDT fee x bridge price

`audit3/replay/run_batch.py:56-59` reads the **USDT** withdrawal fee for the
route's chain; `run_batch.py:127` then does
`quote_usd = f.get("quote_units", 1.0) * (rows[0].bridge if tri else 1.0)`.
For a KuCoin ETH-bridged route: 1 USDT x ETH price, about $4,000; for any
other venue (no `quote_units`) it is 1.0 x the bridge price (ETH ~$4,000,
BNB ~$1,000). The real cost of moving the bridge coin is KuCoin's published
fee for it: 0.0015 ETH (~$6) on Ethereum, 0.0001 ETH on Base, 0.000953 BNB,
0.06 AVAX. Same code in `run_replay.py:218`. With a four-figure fee the
engine's rule "pay only after netting 2 x the fee" (`replay3.py:728`) never
pays, so **the quote bucket (`dex_quote`) of every EVM triangular route is
never refilled** in the inventory cells, including the verdict cell. 187 EVM
triangular routes traded on Sunday, 302 on Monday; most scan routes are
triangular via ETH/BNB.

Reproduction: `test_f1_triangular_quote_withdrawal_fee_priced_at_bridge` (the
cell built by `run_batch.work` carries `withdraw_fee_quote_usd == 4000.0` for
a mexc and a KuCoin ETH route) and `test_f1_consequence_quote_bucket_never_refilled`.

Effect (variant `quotefee`, KuCoin's bridge fee for all venues): Sunday all
routes -$230.73 -> $484.62 (most of it standing-gap routes such as MEXC SIREN,
which stay excluded); PROFITABLE $687.60 -> $753.39 (same 47 routes); the 7
survivors unchanged. It works both ways per route: MEXC OLAS falls from $11.16
to $9.18, because the refill now costs a real $6 on Ethereum.

### F2 (proven deviation from the live code, medium; understates) The live cell's swap has no slippage limit

`hedge_ioc` (`replay3.py:547-630`) always executes the swap on `pool_later`,
whatever the price. The project's live path sends the swap with
`amountOutMin = quote x (1 - slippage)` (`arbsim/live/once.py:379-383`,
`scripts/live_once.py:176`, default 50 bps; `arbsim/live/cycle.py:12-16`:
"a revert costs gas and nothing else"). A pool that moved more than 50 bps
against us between the quote and the landing makes the real swap revert. The
replay instead books the adverse swap and then a hedge.

Reproduction: `test_f2_live_swap_has_no_slippage_limit` (a 5% adverse pool
move: replay3 books -$4.xx on $100, the live code would lose $0.01 of gas);
`test_f2_replay_books_loss_where_live_code_reverts` (a series of reversal
spikes: replay3 loses on every trade; with amountOutMin the result is gas only).

Effect (variant `revert50`, `replay3_patched.py` flag `swap_revert_bps=50`):
Sunday all routes -$230.73 -> $1,069.38 (1,670 of the trades revert);
PROFITABLE 47/$687.60 -> 49/$772.37; the 7 survivors $76.64 -> $74.15 (lower:
a revert also forgoes cases where the book moved with the pool and the hedge
made up for it). This is how the live design behaves, not a free option.

### F3 (policy, medium-high; understates) An unfilled IOC remainder is sold or bought through the book immediately

`hedge_ioc` values the part the IOC did not fill as an immediate market
order walking the rest of the displayed book, past the last level at the
last level's price, plus the taker fee (`replay3.py:563-576, 598-604,
621-626`; audit3's fix S2). The live code does not do this: "The position is
recorded precisely and the bot stops for a human" (`arbsim/live/cycle.py:31-36`),
and the route already holds token inventory in its buckets. On thin books
the immediate walk is the most expensive possible exit: bingx STONK lost
$18.13 twice on $300 trades that way (vs +$17.30/+$18.01 more at mid), HTX
PAYAI 21 halts cost $20.79 more than mid.

Reproduction: `test_f4_remainder_unwind_through_thin_book` (next bid 5% down:
the walk books $2.5x more loss per $100 than holding at mid).

Effect: valued at the touch after the fee (variant `touch`: a small later
exit, no walk) Sunday all -$230.73 -> $627.04, PROFITABLE 51/$816.44;
valued at mid (`mid`, upper bound) $1,680.98, 52/$963.10. The truth depends
on the later exit; the touch is the fairer central value, the walk is a lower
bound, mid an upper bound.

### F4 (proven, low-medium; understates Solana) The Solana hedge leaves when the next Jupiter price arrives, not when the swap lands

`replay3.py:1051`: `t_h = later.t + hedge_delay`, where `later` is the first
row whose Jupiter aggregate price was *observed* at or after decision +
2 s. Jupiter's price is polled every 5 s (`audit3/recorder/record.py:341-374`),
so `later.t` is a median 5.0 s after the decision (p90 7.0 s; measured on
CARDS, PAYAI, CLOUD, `results/landing_offsets.txt`), and the IOC goes out
~5.3 s after the decision instead of ~2.3 s. The pool price has to come from a
later observation (the recording has none earlier), but the IOC time does not.
(BSC: landing median 2.76 s; Base 2.37 s; Ethereum 6.95 s, the next block,
which is right.)

Effect (variant `solhedge`, IOC at decision + latency + 0.3 s on Solana rows):
Sunday all -$230.73 -> $103.05; PROFITABLE 47/$687.60 -> 49/$810.82; survivors
$76.64 -> $91.74 (gate CLOUD $37.75 -> $48.04).

### F5 (proven defect, low; understates) A recorded fee of 0 is replayed as 10 or 25 bps; Solana "|triangular|" routes replayed as triangular

`replay3.py:169-171`: `float(r.get("bridge_taker_fee_bps") or 10.0)` (and the
same `or` for the exchange fee and the pool fee): a recorded 0 becomes the
default. The recorder writes Solana routes as `strategy: two_point`, bridge
1.0, bridge fee 0 (`record.py:394-400`), but `run_batch.py:123` also treats
any id containing `|triangular|` as triangular. 13 KuCoin Solana routes on
Sunday therefore pay an 8 bps bridge fee (10 x 0.8) and a 1 bp bridge half
spread on a bridge that is not traded, carry a 5th bucket, and use the
triangular break-even. Reproduction: `test_f3_zero_bridge_fee_becomes_10_bps`.
Effect (`scripts/solana_tri_as_two_point.py`): the 13 routes net -$8.63 as
replayed vs -$6.49 as recorded; MET via SOL $4.58 vs $11.96, CARDS via SOL
$2.18 vs $1.95. The exchange/pool fee defaults never fire in b1 (no recorded
zeros).

### F6 (proven defect, medium; both directions, mostly understates) The Solana Jupiter correction is per coin, but the model it corrects is per route

`audit3/replay/jupiter_match.py:48-58` measures executable-minus-model
against the first two-point route of a mint only; `run_batch.py:222-223`
applies that number to every route on the mint. The routes on one mint have
different assumed pool fees (scan routes 100 bps, engine routes 25-38 bps,
`b1/specs.json`) and TVLs, while the pool price is the same Jupiter aggregate
for all of them, so the corrected pool leg is off by (model_source -
model_route): about +/-70 bps a trade where the fees differ by 70 bps. Per-route
excess (`scripts/jupiter_per_route.py`, `results/jupiter_per_route.txt`): MEXC,
Bybit and OKX MET should carry -95/-100 bps, they carried -23/-29 (70 bps too
pessimistic); gate NATIX -33/+5 vs +38/+75 applied; MEXC PAYAI +125/-9 vs
+54/-79 (70 bps too optimistic); okx CARDS -89/-93 vs -13/-18.

Effect (37 Solana routes with samples, re-run with the per-route excess):
orig -$39.85 -> +$39.50; MEXC MET -$2.97 -> $26.77, OKX MET -$4.45 -> $12.52,
gate NATIX -$3.63 -> $22.75, okx CARDS -$1.08 -> $12.68, MEXC PAYAI $50.98 ->
$31.81. Under fair_touch the same 37 routes go from $745.36 to $996.78. This
changes which Solana routes were PROFITABLE on Sunday and so which were sent
to the second-day trigger test.

### F7 (rule strictness, measured; removes profit that recurs) The engine-cell gate and the n >= 10 requirement

The verdict needs the project's gate in the **engine** cell (>= 10 trades,
delivered >= 50% of decided, >= 30% of the taken notional still quoted 6 s
later), which is not the cell whose profit is claimed. Sunday: 151 routes
fail only this gate while their live net is positive ($380.54); Monday 162
($432.58). By sub-condition (Sunday): fewer than 10 trades 99 routes
($229.95), still-6 s < 30% alone 5 ($65.04), kept < 50% alone 2 ($12.30).
Summing only positive routes is a selection effect, so it was tested out of
sample (`scripts/oos_selection.py`), on the 230 routes recorded on both days:

| Sunday selection | routes | Sunday live net | Monday live net | Monday positive |
|---|---|---|---|---|
| PROFITABLE (audit3 rule) | 22 | $258.86 | $69.39 | 17 |
| failed only the engine gate | 74 | $170.58 | $144.92 | 51 |
| live net > 0, not standing, tax known | 96 | $429.44 | $214.31 | 68 |
| live net > 0, de-duplicated | 78 | $494.84 | $301.52 | 56 |
| live net <= 0 | 129 | -$1,038.98 | -$1,098.34 | 44 |

Losers stay losers and winners mostly stay winners; the gate, and above all
"10 trades in 9 h", throws away more recurring profit than it keeps. The
still-6 s criterion is redundant in a live-design verdict: the live cell
already hedges on the book as it stands 2.3 s later. None of this makes a
business (~$200 in 12 h on ~$400,000 of buckets).

### F8 (strictness, measured; understates) Own pool impact decays with a 2,000 s half-life, the slowest recovery ever measured

`replay3.py:879-894, 1103-1108`. Carried correctly and only when adverse
(checked: sign and side are right; favourable earlier impact is ignored,
which is conservative). The choice of the slowest measured recovery is a
deliberately pessimistic constant. Sunday: half-life 300 s -> all $52.65
(+$283), PROFITABLE +$81.80; no own impact (hl0, optimistic bound) all
$693.03, PROFITABLE 49/$979.10.

### F9 (strictness, measured; understates) Book memory never forgets a level while its price shows, and the IOC hedge book is reduced by it

`Memory.effective` keeps a taken entry for as long as its price shows, even
if the maker re-quotes a full level at that price hours later
(`test_f5_memory_never_expires_on_a_standing_level`: a level we took stays
invisible for 24 h). In the live cell `mem_asks.peek` removes those entries
from the IOC's book (`replay3.py:1063`), so hedges fail on refilled levels.
The engine's rule, as documented; the alternative "price, released when the
level grows" (variant `memrel`) gives Sunday all -$81.62 (+$149),
PROFITABLE 50/$769.79.

### F10 (information) Checked and not too strict

- Repeat guard (reference must move 5 bps since the last trade): removing it
  loses money (Sunday all -$1,107.61; PROFITABLE $630.93). It helps.
- Follow-up rule (only the first qualifying decision is skipped): no effect
  (-$232.48).
- 6 s cadence: deciding every second loses more (all -$1,024.91; PROFITABLE
  42/$734.34).
- 10 bps margin instead of 30: loses more (all -$1,015.01).
- V3 depth: replay3 uses the synthetic half-TVL depth (via `dex_slip_bps`) and
  ignores the recorded `v3_liquidity`. On 156 Sunday V3 routes the in-range
  virtual base reserve is a median 1.39 x the synthetic one (30% of routes
  > 2x, 14% < 0.5x; `results/b1_v3_depth.log`). Virtual reserves overstate
  depth once a swap leaves the tick, so this is no clear bias; not a finding.
- Rebalance fee accounting: one fee per transfer, deducted from the bucket
  and counted once in `transfer_cost` (checked, correct); deposits cost gas.
- The replay keeps trading after a halt, where the live code stops. Lenient
  in trade count; on bingx STONK it doubled one loss.

### F11 (low) Reporting details in final_table.py

- Turnover share (`final_table.py:188`) divides the **engine** cell's notional
  (unbounded inventory) by the venue's turnover, not the notional of the cell
  whose profit is claimed. AIXBT Monday: $21,103.23 (1,302%) vs
  $12,996.17 in the verdict cell (~800%). Still > 100%; the "not credible"
  label on AIXBT, CLANKER and DEUS is a judgement (all three have perps on
  7-9 venues, i.e. are hedgeable), not a measurement.
- Capital (`final_table.py:216, 237`) counts 5 buckets only when the id
  contains `|triangular|`: scan triangular routes (e.g. mexc OLAS via ETH)
  are counted as 4, KuCoin Solana "|triangular|" routes as 5.
- "best 10 min" concentration (`final_table.py:85-98`) reads the unbounded
  `live_ioc` trade log, while the net beside it is `live_ioc_inv1000`.
- Tax: 54 Monday routes were never looked up ("tax none") and fail the rule
  on that alone for 6 of them ($79.42 live net). They were not recorded on
  Sunday, so no two-day verdict changes.

## 3. What is too strict or too lenient compared with a real bot

| assumption in the verdict cell | vs a real bot | evidence |
|---|---|---|
| swap executes at any price | too strict: the live code reverts below amountOutMin (50 bps) | F2 |
| IOC remainder walked through the book at once | too strict: the live code holds it; buckets exist | F3 |
| Solana IOC at the next Jupiter observation (+5 s) | too strict by ~3 s | F4 |
| quote bucket of triangular routes never refilled | defect | F1 |
| per-coin Jupiter correction | defect, both ways | F6 |
| own impact half-life 2,000 s | conservative choice | F8 |
| memory never expires; IOC book reduced by it | conservative choice | F9 |
| engine-cell gate, >= 10 trades per window | removes recurring profit | F7 |
| IOC limit at the worst decided level +/- 25 bps | lenient (live code: the decided price) | `replay3.py:580, 607` |
| hedge on the book 0.3 s after landing, no queue | lenient: displayed = fillable | `replay3.py:1051-1065` |
| replay continues after a halt | lenient in trade count (live code stops) | F10 |
| CEX fees from the ticker, VIP0, KCS 20% | as the project measured | `run_batch.fee_for` |
| MTM of inventory excluded | lenient (unhedged coins moved hundreds of dollars) | audit3 section 4 |
| Solana pool = Jupiter aggregate + per-coin correction at $100 | uncertain (F6), trigger test decides day 2 | audit3 S5 |

## 4. Every variant, both days

Rows: verdict cell with one change (or the named combination). Columns as
printed by `scripts/summarise_rerun.py` (`results/b1_rerun_summary.txt`,
`b1_rerun2_summary.txt`, `b2_rerun_summary.txt`) and `scripts/twoday.py`
(`results/twoday.txt`). "all" = summed over every route that traded.

| variant | Sunday all | Sunday PROFITABLE | Monday all | Monday PROFITABLE | two-day passes |
|---|---|---|---|---|---|
| orig (audit3) | -$230.73 | 47, $687.60 | -$1,285.73 | 35, $194.89 | 16 |
| quotefee (F1) | $484.62 | 47, $753.39 | -$336.21 | 35, $195.49 | 16 |
| revert50 (F2) | $1,069.38 | 49, $772.37 | -$375.96 | 34, $190.55 | 17 |
| touch (F3, touch) | $627.04 | 51, $816.44 | -$304.76 | 39, $257.36 | 19 |
| mid (F3, mid) | $1,680.98 | 52, $963.10 | $389.10 | 41, $333.95 | 20 |
| solhedge (F4) | $103.05 | 49, $810.82 | n/a | n/a | |
| memrel (F9) | -$81.62 | 50, $769.79 | -$1,203.50 | 35, $204.79 | |
| hl300 (F8) | $52.65 | 46, $769.40 | $1,218.04 | 37, $257.94 | |
| hl0 (no own impact) | $693.03 | 49, $979.10 | $4,232.11 | 37, $344.00 | |
| norepeat | -$1,107.61 | 46, $630.93 | -$1,913.73 | 36, $232.71 | |
| nofollow | -$232.48 | 45, $654.32 | -$1,291.16 | 33, $193.44 | |
| cad1 (decide every row) | -$1,024.91 | 42, $734.34 | -$2,108.05 | 32, $205.32 | |
| margin10 | -$1,015.01 | 46, $622.82 | -$2,252.08 | 29, $169.22 | |
| fair_touch = F1+F2+F3(touch)+F4 | $2,567.60 | 52, $1,041.12 | $1,216.16 | 38, $252.34 | 20 |
| fair = F1+F2+F3(mid)+F4 | $3,434.23 | 52, $1,145.42 | $1,820.22 | 39, $324.91 | 20 |
| fair_touch + hl300 + norepeat + cad1 | $1,220.67 | 49, $1,236.06 | -$958.61 | 31, $375.37 | 18 |
| fair + hl300 + norepeat + cad1 | $4,897.23 | 52, $1,672.18 | $1,281.54 | 34, $594.16 | 19 |
| fair + hl300 | $3,738.78 (no F4) | 52, $1,241.15 | $4,958.47 | 41, $392.43 | |
| unbounded inventory (live_ioc) | $4,029.84 | 49, $1,426.63 | $708.54 | 36, $315.12 | |

F6 (per-route Jupiter excess) is not in these rows: on the 37 Solana routes
with quote samples it moves orig from -$39.85 to $39.50 and fair_touch from
$745.36 to $996.78 (`results/b1_jx_perroute.json`).

Out of sample (230 routes on both days), per variant: Sunday "live net > 0,
not standing, tax known" -> Monday: orig 96 routes $214.31; fair_touch 125
routes $515.52 (92 positive); fair 143 routes $768.60. The rule's own picks:
orig 22 -> $69.39; fair_touch 23 -> $121.82.

### F12 (proven defect, low; overstates, strict cells only)

`replay3.py:1028-1035`: the strict cell keeps the part of each taken level
still shown 1 s later, but re-prices that notional with `price_cycle` from
the top of the decision book, i.e. partly on the levels that vanished (the
best ones). Reproduction: `test_f12_strict_reprices_kept_notional_on_the_vanished_level`.
Not used by the verdict (only `strict`, `a2_strict`, `inv_1000_strict`).

## 5. Semantics spec of replay3 (for cross-checking an independent implementation)

### 5.1 Loading (`load`, `implied_reserve_base`)

- One JSONL row per route per ~1 s. Rows without bids, asks or a positive
  `reference` are dropped. Sort by `t`; a row with the same `t` as the
  previous kept row is dropped.
- Row fields: `spot` (pool quote units per token), `reference` (USD per token
  = spot x bridge), `bridge` (USD per pool quote unit; missing/0 -> 1.0),
  `bids`/`asks` (first 50 levels; the recorder writes 20), `cex_fee` =
  cex_taker_fee_bps/1e4 (missing **or 0** -> 10 bps), `bridge_fee` likewise
  (missing or 0 -> 10 bps), `dex_fee` = dex_fee_bps/1e4 (missing or 0 -> 25 bps),
  `kcs` = kcs_discount (missing -> 0.2), `gas_usd` (or override), `max_notional`
  = max_notional_usd (may be None), `block` (EVM), `obs_age` = price_age_s
  (Solana; 0 for EVM), `bridge_bids`/`bridge_asks` (triangular, 5 levels).
- Pool: constant product with base reserve R = x(1-f)(1-s)/s, x = nominal /
  reference (nominal from the row, default 300), s = dex_slip_bps/1e4
  (s <= 0 -> R = 1e30); quote reserve R x spot; fee f = dex_fee.
  `cpmm_out(r_in, r_out, a, f) = r_out a(1-f) / (r_in + a(1-f))`. For V2 the
  recorder's slip comes from the reserves; for V3 and Solana from half the
  pool TVL (synthetic); `v3_liquidity` is not used.
- Triangular if the row's `strategy` is "triangular" **or** the id contains
  `|triangular|` (run_batch/run_replay).

### 5.2 Per replay state

Memory for asks and for bids (mode per cell), Inventory, list `pending` of
own swaps (side, amount, time), `last_ref = 0`, `followups = 0`,
`prev_condition = False`, `earned = 0`, `traded_notional = 0`; token MTM
units = 2 x bucket / first mid (bucket 1,000 when unbounded); bridge units
2 x bucket / first bridge (triangular).

### 5.3 Each row (index idx, time now)

1. `deciding = (idx - phase) % cadence == 0` (by **row count**; cadence 6).
   Non-deciding rows are skipped unless `memory_every_row`.
2. Book row = this row, or with `book_lag` the last row at or before now -
   book_lag. `asks, bids = memory.effective(book row)` (this updates memory).
   Stop here if not deciding.
3. Rebalance (bucket > 0 and rotate): see 5.6.
4. fee_cex = cex_fee (1 - kcs) fee_scale; fee_bridge = bridge_fee (1 - kcs)
   fee_scale; gas. Update MTM low/high at the raw mid.
5. Effective book empty on a side or crossed: `prev_condition = False`, next row.
6. Sizes: dex_cap = R x 0.005/0.995/(1-f) x reference (USD whose pool slippage
   is 0.5%); cap_bid = USD of asks within 0.5% of the best ask, cap_ask = USD
   of bids within 0.5% of the best bid (if `cex_depth_cap`);
   bid_usd = min(available(buy_cex), max_trade 300, dex_cap, cap_bid);
   ask_usd = min(available(buy_dex), 300, dex_cap, cap_ask); each 0 if < $10.
   size = max(bid_usd, ask_usd, 10), or `breakeven_nominal`.
7. Break-even bps = (fee_cex + f + dex_slip) x 1e4 + gas/size x 1e4,
   dex_slip = x/(R + x), x = size/reference x (1-f); triangular adds
   fee_bridge and cex_slip = 1 - VWAP(bids, size/reference)/best bid.
8. spread_bid = clamp(break-even + tax_sell x 1e4 + margin(30), 20, 1000);
   spread_ask = clamp(break-even + tax_buy x 1e4 + margin, 20, 1000).
   bid_px = reference (1 - spread_bid/1e4); ask_px = reference (1 + spread_ask/1e4).
   bid_ok = bid_usd > 0 and bid_px >= best effective ask; ask_ok = ask_usd > 0
   and ask_px <= best effective bid.
9. Repeat guard: if last_ref > 0 and |reference/last_ref - 1| < 5 bps, both false.
10. If prev_condition: followups += 1. prev_condition = bid_ok or ask_ok.
    Neither: next row. `require_followup` and followups == 0: next row (the
    first qualifying decision of the replay is never traded).
11. Direction buy_cex if bid_ok (it wins ties), else buy_dex. notional =
    min(side usd, USD of the effective book at or through our price).
12. floor = max(10, gas/0.02). If max_notional is set and notional exceeds it:
    skip if max_notional < floor, else cap. (turnover cap: off.) Skip if
    notional < floor.
13. Own impact at decision: each pending swap's amount x 0.5^((now - placed) /
    half_life) (inf: no decay; 0: off) is applied as a swap to the observed
    pool in list order; the result is used only if it moves the price against
    this trade's pool side (sell_base: lower; buy_base: higher).
14. `price_cycle` on the effective books and the impacted pool (bridge book of
    this row):
    - buy_cex: walk asks spending `notional` -> base, spent (exhausted book:
      skip); out = cpmm_out(R_base, R_quote, base (1 - tax_sell)); USD = out
      (two-point) or bridge_usd_for(out, sell) (1 - fee_bridge); profit = USD -
      spent - spent fee_cex - gas.
    - buy_dex: quote_in = notional (two-point) or notional / bridge mid;
      base = cpmm_out(R_quote, R_base, quote_in) (1 - tax_buy); walk bids
      selling base -> got (exhausted: skip); cost = notional or
      bridge_usd_for(quote_in, buy) (1 + fee_bridge); profit = got (1 - fee_cex)
      - cost - gas.
    - bridge_usd_for: walk the row's 5-level bridge book; the rest at
      min(mid (1 - 1 bp), last bid) for a sale / max(mid (1 + 1 bp), last ask)
      for a purchase.
    Skip if profit < $0.10 or profit/notional > 10%.
15. Landing row j: first row with t >= now + latency (2 s; `_chainlat`: BSC/Arb
    2, Base/OP/Avax 4, Eth 15, Solana 2). With `fresh_pool` (default) the first
    such row whose block is later than the decision row's (or either is None)
    and whose price was observed at or after now + latency (t - obs_age).
    Waiting > 60 s: skip the decision. End of data: stop the replay.
16. pool_later = observed pool of row j with own impact at row j's time (as 13).
    `delivered` (engine rule) = the decided exchange fills with the swap on
    pool_later: buy_cex sells sum(q) tokens there; buy_dex buys with the same
    quote_in and values the token shortfall/excess vs the tokens sold at the
    exchange at pool_later spot x bridge.
17. Persistence: rows at >= now + 1 s and >= now + 6 s (end of data: stop).
    still_1s / still_6s = USD share of the consumed levels still shown at the
    same price, capped at the quantity taken (raw row books).
18. strict cells: keep min(q, size at 1 s) per consumed level; if its USD >=
    floor re-price that notional at the decision and on pool_later, else 0.
19. Live design (`swap_first`): IOC time t_h = row j's time + hedge_delay
    (0.3 s; tokyo 0.02 s). Book = first row at >= t_h, replaced for KuCoin
    routes by the last event-log book at <= t_h if it is newer than now - 60 s;
    own standing fills removed (`peek`). `hedge_ioc`:
    - buy_cex: the swap sells base = sum(q) (1 - tax_sell) on pool_later ->
      USD (bridge leg as 14); IOC buys base on the asks up to limit = highest
      decided price x 1.0025; the rest bought through the remaining levels
      (beyond the book at the last price) x (1 + fee_cex); profit = USD -
      spent (1 + fee_cex) - gas - rebuy. halted if any rest.
    - buy_dex: the swap spends quote_in -> base_now (1 - tax_buy) on pool_later;
      IOC sells base_now on the bids down to lowest decided price x 0.9975;
      the rest sold through the remaining bids x (1 - fee_cex); profit =
      got (1 - fee_cex) + unwind - cost - gas.
    No amountOutMin; no stop after a halt.
20. Arrival cells (`arrival` 0.2 s, tokyo 0.02 s, not swap_first): the whole
    cycle re-priced with price_cycle for the same notional on the book at
    now + arrival (event log for KuCoin, else the next row), minus own fills,
    on pool_later; exhausted book -> 0.
21. Booking: realised = arrived (live/arrival cells), strict (strict cells) or
    delivered. earned += realised; Inventory.spend(direction, decided notional,
    realised); last_ref = reference; memory records the fills actually taken
    (decided, IOC or arrival) with each level's shown size; pending += (pool
    side, dex amount x (1 - tax_sell) for sells, now); entries older than 12
    half-lives dropped.

### 5.4 Result and gate

decided, delivered, strict, arrived = sums over trades; kept = delivered /
decided; still_6s, still_1s notional-weighted; net = realised total -
transfer_cost; `pass` = trades >= 10 and delivered > 0 and delivered >= 0.5
decided and still_6s >= 0.30 -- always on the engine-rule `delivered`,
whatever the cell.

### 5.5 Memory (default "exact", 300 s)

Entries (price, qty, size_seen, size_last). `effective(levels)`: an entry
whose price is shown stays (size_last updated) -- forever; one whose price is
gone becomes "vanished" for 300 s. A vanished entry matches a level that is
new since the previous snapshot fed to memory (a (price, size) pair not
present before) whose size equals size_last or size_seen (1e-9 relative;
`pct1`: 1%), one entry per new price, most recently vanished first; it moves
there. The book returned is the levels less the summed qty of the kept
entries at each price (a level at or below 0 is removed). `price`: vanished
entries are forgotten; `none`: nothing. `peek` subtracts without updating.
With `a2_memory_rules`, price mode also releases a level that grew past
size_seen and matches moved orders on size_last only.

### 5.6 Inventory (buckets in USD at trade prices)

Start: cex_usdt = cex_token = dex_token = dex_quote = bucket; cex_bridge =
bucket for triangular. available(buy_cex) = min(cex_usdt, dex_token[,
cex_bridge]); available(buy_dex) = min(cex_token, dex_quote). spend(N, P):
buy_cex: dex_token -N, dex_quote +N, cex_token +N, cex_usdt (two-point) or
cex_bridge (triangular) -N; buy_dex: cex_token -N, dex_quote -N, dex_token +N,
cex_usdt or cex_bridge +N; then cex_usdt += P (floor 0).
Rebalance at every decision: arrivals credited; for (cex_token -> dex_token,
token withdrawal fee), (dex_token -> cex_token, gas), (cexQ -> dex_quote,
quote withdrawal fee), (dex_quote -> cexQ, gas) with cexQ = cex_bridge
(triangular) or cex_usdt: if dst >= bucket/4 the low timer resets; else when
it has been low >= 600 s, no transfer to dst is in flight, src >= 1.25 bucket
and earned - (fees paid this call) >= 2 x fee: src -= bucket, dst gets bucket
(- fee for withdrawals) after 900 s (withdrawal) / 600 s (deposit);
transfer_cost += fee, earned -= fee. run_batch fees: KuCoin token = published
withdrawalMinFee (units) x first mid; KuCoin quote = USDT fee (units) x
(bridge price if triangular -- F1); other venues: token = the scan's
withdraw_fee_usd else $1, quote = 1 x (bridge price if triangular).

### 5.7 Cells (all start from ENGINE = cadence 6, latency 2, memory exact, half-life 2,000 s, bucket 0 (unbounded), repeat guard, follow-up rule, bridge half spread 1 bp, fresh landing)

engine; a2_S/P/T/none (no repeat guard, no follow-up; memory exact/price/pct1/none);
a2x_* (and no CEX depth cap, break-even at $300; *0 = no own impact); a2m_*
(and memory fed every row, release on growth, last size only); a2_strict;
mem_none/price/pct1; imp_300/imp_inf/imp_0 (half-life); strict; inv_500/1000/2000
(bucket); inv_1000_strict; one_second (cadence 1); lat_1/lat_4; margin_10;
arrive (arrival 0.2 s); rest_engine (book 2.4 s old + arrival 0.2 s);
arrive_inv1000; fee_half_arrive / fee_quarter_arrive (fee x 0.5 / 0.25);
lat_1_arrive; tokyo (arrival 0.02 s), tokyo_bundle (+ latency 1 s),
tokyo_bundle_fee_half; live_ioc (swap first, IOC 0.3 s, 25 bps);
live_ioc_inv1000 (**the verdict cell**; bucket 1,000); live_ioc_inv1000_norot;
tokyo_live (latency 1 s, hedge 0.02 s); engine_stale / live_ioc_stale (no fresh
landing); live_ioc_inv1000_chainlat; live_ioc_inv500/2000;
live_ioc_inv1000_fee_half; tokyo_live_inv1000; tokyo_live_inv1000_fee_half.
run_batch adds per route: withdrawal fees and delays (5.6), tax_buy/tax_sell
(GoPlus scan figures, else tax_lookup) plus, for Solana, the per-mint Jupiter
excess at $100 in bps / 1e4 (F6). Screen cells engine, arrive, strict,
inv_1000, margin_10; routes with a trade in any of them get the whole core
group, the engine cell at phases 0-5, and trade logs. Routes with < 60 rows
are skipped.

### 5.8 Verdict (final_table.py) and forensics

forensics per route from raw rows: buy_dex gap = (bid/reference - 1) x 1e4,
buy_cex gap = (reference/ask - 1) x 1e4; open when gap > the row's recorded
breakeven_bps; open share per side; longest open stretch with sample gaps
<= 5 s; other venues listing the same (chain, contract): medians of mid vs
mid and mid vs pool on samples within 2 s (>= 60 samples).
Standing = on either side share >= 0.70 and longest >= 60 min. PROFITABLE =
engine-cell pass AND live_ioc_inv1000 net > 0 AND tax source known (not
"none", not "unpriced:*") and not blocked AND (not standing OR (transfer
status deposit and withdraw both True AND no other venue off the pool by
> 100 bps)). Two-day PASS = PROFITABLE in every results file; Solana (not
recorded Monday) = PROFITABLE Sunday AND the trigger test's passes_rule.
Totals = sum of live_ioc_inv1000 net over PROFITABLE routes; de-duplicated
greedily by net over keys (venue, symbol), (chain, pool), (Solana mint);
capital 1,000 x (5 if the id contains "|triangular|" else 4).

## 6. Files and how to reproduce

| file | what |
|---|---|
| `test_replay3_review.py` | 9 minimal reproductions (F1 x2, F2 x2, F5, F3, F9, F12, and a check that the patched copy equals replay3 with flags off) |
| `replay3_patched.py` | copy of replay3.py with opt-in flags `swap_revert_bps`, `halt_mark` ("walk"/"touch"/"mid"), `hedge_nominal`; defaults reproduce replay3 (0 of 887 routes differ) |
| `scripts/rerun.py` | verdict cell and variants on recorded routes, set up exactly as run_batch (fees, taxes, Jupiter excess, event log); `--excess` for per-route Jupiter excess |
| `scripts/summarise_rerun.py`, `scripts/twoday.py`, `scripts/oos_selection.py` | totals, pre-set verdict and two-day verdict per variant, out-of-sample check |
| `scripts/jupiter_per_route.py`, `scripts/solana_tri_as_two_point.py`, `scripts/landing_offsets.py`, `scripts/v3_depth.py` | F6, F5, F4, V3 depth check |
| `results/` | b1_rerun.json, b1_rerun2.json, b2_rerun.json (per route, per variant), summaries, twoday.txt, logs |

```
venv/Scripts/python.exe -m pytest audit4/review/replay3 -q -o addopts=""
venv/Scripts/python.exe audit4/review/replay3/scripts/rerun.py --rec audit3/recordings/b1 \
    --routes @audit4/review/replay3/results/b1_traded_ids.txt --out audit4/review/replay3/results/X.json --workers 3 \
    --variants orig,quotefee,revert50,touch,mid,solhedge,fair_touch     # ~40 min
venv/Scripts/python.exe audit4/review/replay3/scripts/summarise_rerun.py b1 X.json
```

Note: importing audit3's modules makes Python write `__pycache__` files under
`audit3/`; this review deleted the ones it created. Set
`PYTHONDONTWRITEBYTECODE=1` before re-running these scripts.
