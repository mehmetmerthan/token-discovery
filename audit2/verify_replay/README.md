# Blind re-derivation of the taker-reality replay (verify_replay)

Written 2026-09-25 by a verifier who did not read `audit2/replay/replay.py`,
`scripts/analyse_*.py`, `docs/*.md` or `docs/evidence-2026-09-24/`. Everything
below is computed from the raw rows of `out/taker_reality_pop_day2.jsonl` and
`out/taker_reality_final.jsonl` with the code in this folder, then compared
with the audit's own results in `audit2/replay/results/*.json`.

## Verdict first

- **The audit's replay is reproduced.** Every required cell agrees within the
  tolerance ($1.00 or 10% of delivered, 10% of trades) except one 1-second
  variant (POP day 2, every row) which differs by $1.97 (5.9%). AKE, MUBARAK,
  TOKEN and AIOZ at the engine cadence match to the cent; AKE and MUBARAK at
  1-second cadence have identical trade lists.
- **The one difference is the book-memory identity rule, not the trade
  arithmetic.** Three of the audit's trades recomputed by hand from the raw
  rows reproduce its decided and delivered profit to six decimals. The audit
  identifies a consumed order by the size it had *when consumed*; the model as
  written to me says "the vanished level's last size", which I implemented
  literally. Switching my replay to the audit's rule reproduces MUBARAK exactly
  and moves every POP cell onto the audit's numbers. Neither rule is uniformly
  conservative; the dollar effect on every cell is at most $2.
- **Nothing in the comparison changes the conclusions.** POP passes the gate in
  both files under both implementations at about $30 a day (day 2, engine
  cadence: mine $29.58 on 199 trades, audit $30.33 on 203); AKE and MUBARAK
  lose money at both cadences in both implementations.
- **The model is more optimistic than pessimistic against reality**, mostly
  through what a recording cannot contain: the counterparty's reaction to
  being hit (the whole POP result is 189 fills of one bot's re-quoted
  $16–45 ask), the age of the polled snapshot, fees only if the KCS discount is
  active, and transfers and inventory risk that sit outside this model. The
  list with rough dollar sizes is at the end.

## What was done

| step | file | notes |
|---|---|---|
| parse each raw file once into a per-route pickle | `parse_cache.py` | 40,501 + 213,830 rows; both files strictly time-ordered; gas 0.006 (day 2) / 0.15 (final); latency 2.0; max_notional 1,000; kcs 0.2 |
| implement the model exactly as briefed | `replay_verify.py` | `--memory last` is the brief; `--memory ident` and `--memory pair` are diagnostic variants; `--latency`, `--halflife`, `--cex-delay` are sensitivities |
| diff trade lists against the audit's, by decision time | `compare_trades.py` | common / mine-only / audit-only, with per-trade deltas |
| hand recompute of three audit trades | `hand_check.py` | explicit arithmetic; output quoted below |
| rough dollar sizes for the bias list | `bias_stats.py` | still-at-+1 s share, tick sensitivity, profit on vanished levels |
| results of every cell on the final build | `results.jsonl`, `trades/*.jsonl` | trade files have t, side, notional, qty, decided, delivered, consumed, p_dec, p_land, spread, impact |

## Comparison table (memory S, impact 2,000 s, strict false, phase 0, latency 2.0 s)

"mine" is `--memory last` (the brief, literally). Delivered and decided in dollars; kept = delivered / decided.

| cell | cadence | trades mine / audit | wins | decided mine / audit | delivered mine / audit | kept | still 6 s | buys / sells | KuCoin notional | within tolerance |
|---|---|---|---|---|---|---|---|---|---|---|
| (A) POP, day 2 | engine | 199 / 203 | 192 / 196 | $33.04 / $33.80 | $29.58 / $30.33 | 0.895 / 0.897 | 0.526 / 0.523 | 189+10 / 193+10 | $5,605 / $5,827 | yes (−$0.75, −2.5%; trades −2.0%) |
| (A') POP, day 2 | every row | 249 / 264 | 223 / 236 | $49.07 / $49.13 | $35.63 / $33.66 | 0.726 / 0.685 | 0.367 / 0.404 | 221+28 / 235+29 | $8,536 / $8,294 | **no** (+$1.97, +5.9%; trades −5.7%) |
| (B) POP, final | engine | 52 / 54 | 52 / 54 | $23.31 / $23.51 | $18.96 / $19.05 | 0.813 / 0.811 | 0.523 / 0.524 | 27+25 / 30+24 | $3,813 / $3,780 | yes (−$0.09) |
| (B') POP, final | every row | 79 / 74 | 75 / 70 | $38.12 / $38.65 | $22.48 / $22.98 | 0.590 / 0.595 | 0.598 / 0.569 | 34+45 / 37+37 | $5,979 / $5,934 | yes (−$0.50, −2.2%; trades +6.8%) |
| (C) AKE, final | engine | 4 / 4 | 1 / 1 | $6.47 / $6.47 | −$2.54 / −$2.54 | −0.392 | 0.000 | 1+3 | $1,096 | exact |
| (C') AKE, final | every row | 20 / 20 | 2 / 2 | $28.43 / $27.78 | −$15.31 / −$14.74 | −0.538 / −0.531 | 0.060 / 0.062 | 5+15 | $5,248 / $5,062 | yes (−$0.57, 3.9%) |
| (D) MUBARAK, final | engine | 3 / 3 | 0 / 0 | $5.63 / $5.63 | −$6.73 / −$6.73 | −1.195 / −1.194 | 0.334 | 1+2 | $903 | exact |
| (D') MUBARAK, final | every row | 26 / 26 | 0 / 0 | $59.53 / $59.88 | −$53.26 / −$54.24 | −0.895 / −0.906 | 0.057 | 15+11 | $6,770 / $6,801 | yes (+$0.98, 1.8%) |
| TOKEN, final (extra) | engine | 1 / 1 | 1 / 1 | $0.03 | $0.03 | 0.999 | 0.000 | 1+0 | $10.05 | exact |
| AIOZ, final (extra) | engine | 6 / 6 | 5 / 5 | $3.05 | $1.03 | 0.339 | 0.512 | 5+1 | $824.60 | exact |

Trade-list diff (matched by decision time):

| cell | common | mine only | audit only | delivered on common trades, mine − audit |
|---|---|---|---|---|
| (A) POP day 2 engine | 184 | 15 ($1.50) | 19 ($2.29) | +$0.05 |
| (A') POP day 2 every row | 200 | 49 ($6.04) | 64 ($6.06) | +$1.98 |
| (B) POP final engine | 47 | 5 ($0.28) | 7 ($0.47) | +$0.09 |
| (B') POP final every row | 67 | 12 ($1.52) | 7 ($0.61) | −$1.41 |
| (C') AKE every row | 20 | 0 | 0 | −$0.57 (4 trades differ in size or price) |
| (D') MUBARAK every row | 26 | 0 | 0 | +$0.99 (8 trades differ in size or price) |

In (A') the extra $1.97 is almost entirely the +$1.98 on common trades: the
audit's extra fills accumulate more own impact, so its decision prices sit
1–2 bps lower on the same later trades. The impact formula itself agrees
(the exact-match cells have identical p_dec and p_land on every trade).

## Where the difference comes from: the identity of a consumed order

The brief's memory rule: a consumed quantity is subtracted from its price
while the price is shown; when the price disappears the level is kept for
300 s as "vanished", and a level that newly appears with exactly *the vanished
level's last size* inherits the consumption. I took "last size" as the size
last shown at that price. The audit takes it as the size the level had when
it was consumed (or last relocated). The two readings differ only when the
shown size at a consumed price changes while the price stays:

- **Partial fill or re-quote at the same price (POP, MUBARAK):** the walker
  taken at 0.001842 with 8,947 POP later showed 8,866 at the same price, then
  vanished, and 66 s later a level of 8,866 appeared at 0.001866 and walked
  down one tick a second. Under "last shown size" the consumption follows it
  (my replay: no trade); under "size when consumed" the memory looks for
  8,947, never finds it, and the audit re-eats the same order at 0.001851
  (audit-only trade, +$0.16). MUBARAK: the 468.1 order taken at 0.07153 became
  456.9 at 0.07061 and the audit takes it again at 0.06917 (its trade
  t=…668.418 is $271.64 against my $240.04).
- **Two grid orders sharing a price (AKE):** the 4,121 order partly taken at
  0.0506439 later shared a price with a 1,171 order; when the 4,121 left, the
  price still showed 1,171, so under "last shown size" the consumption stayed
  put and then followed the *wrong* order (my chain ends at t=1790108065 on a
  level whose size went 1,171 → 1,140), while the audit's size-at-consumption
  rule followed the 4,121 through 2,682 s of re-quotes to 0.0504793 and had
  only 1,058.8 of it available at t=1790110092 (audit notional $303.37 vs
  mine $303.41). The same happened to the 3,909 order (merged into a 4,934
  level at t=1790134253), which is why the audit's trade at t=1790134444 is
  $99.99 and mine $285.48.

Test of the diagnosis — my replay with the audit's rule (`--memory ident`):

| cell | mine (last shown size) | mine with size-when-consumed | audit |
|---|---|---|---|
| POP day 2 engine | 199 / $29.58 | 204 / $30.48 | 203 / $30.33 |
| POP day 2 every row | 249 / $35.63 | 269 / $34.03 | 264 / $33.66 |
| POP final engine | 52 / $18.96 | 55 / $19.23 | 54 / $19.05 |
| POP final every row | 79 / $22.48 | 75 / $23.28 | 74 / $22.98 |
| AKE every row | 20 / −$15.31 | 20 / −$15.31 (notional $5,235) | 20 / −$14.74 (notional $5,062) |
| MUBARAK every row | 26 / −$53.26 | 26 / −$54.24 | 26 / −$54.24 |

MUBARAK reproduces exactly and POP moves onto the audit's numbers (residual
≤ 5 trades, ≤ $0.37: tie-breaks when several same-size levels appear in one
poll). AKE keeps a $0.57 residual under either rule: inside a market-maker
grid of identical 4,121 / 1,856 / 1,092-token orders the assignment of a
vanished entry to one of several equal-size newcomers is a tie the brief does
not settle; the audit resolves it differently from my book-order iteration.

**Which implementation follows the model as briefed?** Mine, on the letter of
"the vanished level's last size". The audit's reading is the more physical one
for grid orders that merge and split at a price (it tracks the order, not the
price level), and the literal reading is the more physical one for an order
that was partly filled before it moved. Neither is uniformly the lower figure
(the audit re-eats a moved walker in POP and MUBARAK but keeps more of the AKE
grid eaten), and the effect is at most $2 on any cell. The cells stand as
reported.

Other things I had to decide where the brief is silent (none changes a
matched cell): memory is observed at every polled row even when the 6 s
after-trade rule blocks trading; the impact of a swap is dated at its landing
row and computed on the landing-priced pool; on the ask side the pool spend is
$300 and the KuCoin notional is whatever the bids pay for the delivered
tokens (this gives the audit's medians of $301–302, confirmed in check 3);
the landing leg re-prices the decision row's reserves; a trade without a
landing row within 5 s is dropped without touching memory or impact (0–2
cases); still-6 s uses the shown size, not the size net of memory; new levels
are matched to vanished entries in book order. The audit's cells carry
`stale_filter: true`, which the brief does not define; the exact matches on
AKE, MUBARAK, TOKEN and AIOZ show it changed nothing there.

## Hand checks (from `hand_check.py`; the audit's own P_dec and P_land are taken as given because they depend on the whole prior trade path through the impact factor)

**Check 1 — POP day 2, every row, audit trade t=1790244394.191 (audit-only, bid side).**
Row: reference 0.00187648719, slip 10.02 bps, pool fee 1 bp, KuCoin class-3
30 bps, breakeven 35.2204, recorded gas 0.006.
spread = max(20, 35.2204 − 1e4 × (0.006 − 0.0057)/300 + 30) = 65.2104 (audit 65.2104).
P_dec = reference × (1 − 1.9759 bps) = 0.001876116404 (audit's value reproduced from its impact).
Buy limit = P × (1 − 0.00652104) = 0.001863882; asks at or below it: only (0.001851, 8,866).
Notional 0.001851 × 8,866 = $16.41; fee 24 bps = $0.04; gas $0.0057; cost $16.46 (16.456052).
Reserves from the $300 slip: R_base = 159,378,273 POP, R_quote = $299,071.29; at P_dec R_base = 159,409,772.
Pool sale of 8,866: $16.63 (16.631060). Decided 16.631060 − 16.456052 = **0.175007 (audit 0.175007)**.
Landing row = first row ≥ t + 2 s = t=…396.730, spot 0.001875077, P_land = spot × (1 − 1.9742 bps) = 0.00187470701.
Pool sale at P_land $16.62 (16.618567). Delivered = **0.162514 (audit 0.162514)**.
Why my replay has no trade here: the memory chain above (8,947 → 8,866 at
0.001842 from t=…198, vanished t=…292, reappeared as 8,866 at 0.001866 at
t=…358, walked to 0.001851 by t=…394). Arithmetic identical; the memory rule differs.

**Check 2 — MUBARAK final, every row, audit trade t=1790139668.418 (triangular, bid side).**
Row: reference = spot 8.85155e-05 × bridge 794.0675 = 0.0702872669; slip 1.763 bps; pool fee 25 bps; KuCoin 10 bps; bridge 10 bps; breakeven 135.1494; gas 0.15.
spread = max(20, 135.1494 − 1e4 × (0.15 − 0.0057)/300 + 30) = 160.3394 (audit 160.3394).
P_dec (audit) 0.07029794; buy limit 0.06917079; the six asks at or below it hold 3,942.7 tokens for $271.64 — exactly the audit's consumed list.
Fee 8 bps $0.22, gas, cost $271.87 (271.866483). Reserves R_quote $1,697,091.56; at P_dec R_base 24,141,411.
Pool sale of 3,942.7 at 25 bps: $276.43; less the bridge leg 10 × 0.8 + 1 = 9 bps: $276.18. Decided **4.310494 (audit 4.310494)**.
Landing row t=…670.445: spot × bridge 0.06733078, P_land = that × (1 + 1.5179 bps) = 0.06734100. Pool sale $264.56. Delivered **−7.304545 (audit −7.304545)**.
The sixth level (0.06917, 456.9) is, in my memory, the 468.1 order taken at 0.07153 at t=…608 which showed 456.9 at 0.07061 from t=…639; without it the trade is 3,485.8 tokens for $240.04, which is my replay's figure. Arithmetic identical; memory rule differs.

**Check 3 — AKE final, every row, audit trade t=1790110092.609 (triangular, ask side).**
Row: reference 0.0498904228; slip 1.816 bps; pool fee 1 bp; KuCoin 30 bps; bridge 10 bps; breakeven 39.8953; gas 0.15 → spread 65.0853 (audit 65.0853).
P_dec (audit) 0.04989756; sell limit = P × (1 + 0.00650853) = 0.05022232; all ten bids are above it (24,020 tokens).
Reserves R_quote $1,651,517.21; at P_dec R_base 33,098,153; buying with $300 at 1 bp delivers q_dec = **6,010.624555 tokens (audit 6,010.624555)**.
Selling them into the audit's consumed list gives $303.37 (303.369180, audit 303.369180); into the raw book with nothing consumed at 0.0504793 gives $303.41 (303.410948; my replay 303.410918).
Proceeds = notional × (1 − 24 bps) = $302.64; spend = 300 × (1 + 9 bps) + 0.0057 = $300.28. Decided **2.365394 (audit 2.365394)**.
Landing row t=…094.630: P_land 0.05045178 (spot × bridge 0.05044456 plus impact); q_land = 5,944.60; 66.03 tokens short bought at P_land = $3.33. Delivered 2.365394 − 3.331165 = **−0.965772 (audit −0.965772)**.
The audit's 1,058.8 available of the 4,121 shown at 0.0504793 is the 3,062.2 partial take of the 4,121 grid order at 0.0506439 from the first AKE trade (t=1790107410, 2,682 s earlier), which the size-when-consumed rule carried through every re-quote in between; my chain followed it through about 95 re-quotes (191 vanish/relocate events) and lost it at t=1790108065 as described above. Arithmetic identical; memory rule differs.

## Sensitivities run on my replay (POP, engine cadence; day 2 first, final second)

| change | trades | delivered | note |
|---|---|---|---|
| as briefed | 199 / 52 | $29.58 / $18.96 | |
| pool leg lands at 3 s instead of 2 s | 200 / 52 | $28.35 / $20.18 | POP's gaps stand; latency is not the lever it is for AKE and MUBARAK |
| pool leg at 4.5 s | 133 | $20.63 | 495 decisions dropped by the 5 s landing window, so not comparable; 6 s drops everything |
| no own impact | 298 | $49.14 | |
| impact half-life 300 s | 265 | $41.06 | |
| KuCoin leg filled against the book 1 s after the decision, same limit | 207 / 60 | $32.82 / $20.49 | the one-second-later book is on average as good; see O1 for the other view |
| audit's own cells for context: no memory / price-keyed / size-keyed, no impact | 1,916 / 555 / 294 | $394.92 / $113.93 / $48.79 | the memory rule is worth 13× the result; the impact assumption 1.6× |

## Where the model is optimistic or pessimistic against a real KuCoin VIP0 taker and a real PancakeSwap V3 swap

Dollar figures are per day on POP day 2 (engine cadence, $29.58 on 199 trades, $5,605 of KuCoin notional, 189 buys on KuCoin / 10 sells) unless stated; they are rough sizes, not measurements.

Optimistic (the model books more than a real taker would get):

1. **The counterparty does not react.** 189 of 199 fills lift one bot's
   $16–45 ask that re-quotes one tick a second around the KuCoin mid, 65–135
   bps under the pool. The recording cannot show what that bot does after
   being hit at that discount; a market maker that keeps getting picked off
   skews or pulls its quote. The memory rule assumes each order is eaten once
   and never replaced; no memory assumes it is replaced instantly ($395 a day).
   Truth is between and probably below $30 once the bot adapts. Size: −$10 to
   −$30 a day (most of the result), or up to +$80 if the bot is naive. This
   is the dominant unknown and it is not measurable from a recording.
2. **Zero-latency, no-queue CEX fill at a REST snapshot.** The polled book is
   100–500 ms old when read and the order takes another 100–300 ms; 35% of
   the taken notional is no longer shown at the same price one second later
   (day 2), 47% six seconds later. Trades whose levels are entirely gone at
   +1 s carry $7.29 (final file: $0.82); at +6 s $11.13 ($5.84). Filling
   against the +1 s book instead recovers most of it because the walker steps
   down as often as up. Size: −$0 to −$7 a day for a sub-second sender, about
   −$11 for a 6-second REST poller.
3. **Fees assume the KCS discount is on.** Class-3 base 30 bps × 0.8 = 24 bps
   needs a KCS balance and the toggle; at 30 bps the day costs 6 bps × $5,605
   = −$3.36. Pool fee 1 bp and gas $0.0057 are measured, not assumed.
4. **No transfers or rebalancing.** The flow is one-way: POP piles up on
   KuCoin and USDT on chain at ~$5,600 a day. Continuing needs POP withdrawn
   (700 POP fee, about $1.30, 15–60 confirmations) and USDT moved back ($1),
   with the bucket idle meanwhile. Size: −$3 to −$8 a day with $4,000 and
   batched moves; more with $1,000 buckets that empty five times a day.
5. **Inventory is unhedged and price risk is excluded.** About $2,000 of POP
   must sit on chain and on KuCoin; POP's median daily move is 9.8%, about
   ±$196 a day against $30 of edge. Not a bias in the trade P&L but the term
   that decides whether the $30 is real money.
6. **Pool depth is the model's slip, not a quoter call per row.** The
   constant-product reserves are fitted to one $300 slippage figure from
   arbsim's V3 depth model (within ~1 bp of real routers on 54 of 57 pools);
   for $10–45 trades the error is a fraction of a basis point, under $1 a day.
   One-way flow of $5,600 a day into a V3 range could run the active tick
   out; unquantified, probably small at a 0.5% cumulative move.
7. **Tick and rounding.** Fills are booked at the level's exact price. One
   tick worse on every fill is −$3.07 a day (10% of the result); 107 of the
   199 trades are under $20, so per-trade overheads matter more than usual.

Pessimistic (the model books less than a real taker would get):

8. **Own impact with a 2,000 s half-life.** Each pool sale moves the pool
   about 1.1 bps and the model lets it sit for half an hour; no impact gives
   $49.14, a 300 s half-life $41.06. If anyone else restored the pool the
   model is pessimistic by $11–20 a day; on POP nobody arbitraged the pool
   for hours, so the slow decay is defensible. Sign uncertain, ±$10.
9. **A level at an unchanged price stays eaten indefinitely.** The mirror of
   item 1: if the bot does re-post, the model forgoes those fills. Covered by
   the range in item 1.
10. **still-6 s counts a walker one tick away as gone.** The gate metric
    (52%) understates the persistence of an order that moves one tick a
    second; the size-identity chains show it is still there. No P&L effect.
11. **Latency 2 s.** At 3 s the day changes by −$1.23 (day 2) and +$1.22
    (final); a faster sender would not gain on POP either. Neutral for POP;
    for AKE and MUBARAK latency is the whole loss and the 1-second cadence
    only deepens it (−$15.31 and −$53.26).

Neutral: the 5 s landing window (0–2 skips); the decision row's reserves
re-priced for the landing leg; a reverting swap with a tight minOut would cost
gas only but leave the KuCoin fill unhedged, about the same as the adverse
move the model charges (7 of 199 trades are negative).

## Files

- `audit2/verify_replay/parse_cache.py`, `cache/*.pkl` — compact per-route caches (not for git).
- `audit2/verify_replay/replay_verify.py` — the independent replay; `--memory last` is the brief.
- `audit2/verify_replay/compare_trades.py`, `hand_check.py`, `bias_stats.py`, `rows.py`.
- `audit2/verify_replay/results.jsonl`, `trades/<file>_<ROUTE>_<cadence>.jsonl` — my cells and trades.
