# Study of the rejected alternatives (audit2, 2026-09-25)

Independent re-check, from public endpoints only, of the numbers behind three
claims in `CLAUDE.md` / `docs/strategy-options-2026-09-25.md` (reports 24–28
in `docs/evidence-2026-09-24/reports/`). No keys, no orders, nothing under
`out/`, `runs/`, `arbsim/`, `scripts/`, `tests/`, `docs/` or `config.yaml`
was touched. All files are in this folder. Dollar amounts are written with a
point as the decimal separator ($3.25). Measured results are separated from
assumptions in each section.

## Summary first

| claim | verdict | key number (this study) | window |
|---|---|---|---|
| C11 majors funding carry 1.6–2.1% APR, below T-bills; alt rotations lose | **holds** | Binance BTC/ETH/SOL equal-weight funding 1.20% of notional over 179 days = 2.45% APR gross; 1.38–1.96% APR after one round trip; T-bill 4.04% (DTB3, 09-23) / 4.27% coupon-equivalent (Treasury, 09-24). Bybit's rates are lower still (2.24% gross). Alt rotations not re-run (see 1.4). | 2026-03-30 00:00 to 2026-09-25 00:00 UTC, 537 eight-hour periods per series, no gaps |
| C4d POP cannot be hedged (no perp, no lender) | **holds** | 0 POP contracts among 6,817 perpetuals on 9 venues; the two other "POP" spot listings are different tokens; KuCoin cross margin (65 currencies) and isolated margin (163 pairs) have no POP; Venus core pool no POP | snapshot 2026-09-25 16:57–17:10 UTC |
| C12 CEX-CEX taker: about $0 a day at $1–10k, noisy $150–470 at $100k | **arithmetic reproduces exactly; the "$0 at $10k" is a judgment that depends on excluding two one-venue events** | out-of-sample top-5/10/25/50 = $0.03 / $26.93 / $29.14 / $37.26 per 2 h, reproduced from the reports' own files; with the MHA-on-Bitget route allowed the top-5 becomes $43.70 | one 4-hour window, 2026-09-25 05:58–09:58 UTC |
| C12 live spot check | **no route positive** | XCH and BAL across HTX/Gate/KuCoin: 0 of 90 samples net-positive on any of 8 ordered routes; best gross +11.1 bps (XCH sell HTX, buy Gate) against 40 bps of fees; HTX BAL book updated 3 times in 15 min with a 3,534 bps spread | 2026-09-25 17:02:31–17:17:22 UTC, 90 samples every 10 s |
| C13 market making and LP lose | **holds as measured; the LP part is a realised-variance result, not a structural one** | KuCoin maker fee = taker fee on 840 of 840 USDT markets (today); POP round trip 48 bps vs 48.9 bps median spread; fees/LVR 0.06–0.60 on the five alt pools with the 30-day realised sigma, but 1.27–2.61 for POP, AKE and MUBARAK with a jump-robust sigma | 1.42 h + 0.75 h recordings on 09-25 (theirs); LVR snapshot 09-25 05:38 UTC (theirs) |

## 1. Funding carry (claim C11)

### 1.1 Measured: realised funding, 179 days

Source: `fetch_funding.py` (written by the earlier session of this task, run
2026-09-25 12:39 UTC) → `funding_raw.json`; `analyse_funding.py` →
`funding_summary.json`. Endpoints: Binance
`https://fapi.binance.com/fapi/v1/fundingRate` (paginated by `startTime`),
Bybit `https://api.bybit.com/v5/market/funding/history` (paginated by
`endTime`). Window: 2026-03-30 00:00 to 2026-09-25 00:00 UTC (179 days ×
3 = 537 periods per series; every series has exactly 537 rows on an unbroken
8-hour grid; Binance `fundingInfo` and Bybit `fundingInterval` both confirm
8-hour funding for all three symbols).

Realised carry = sum of the 8-hour rates (what a short perp receives against
a long spot). APR = sum × 365 / 179.

| series | sum over 179 d (% of notional) | APR % | mean 8 h (bps) | periods > 0 | max / min 8 h (bps) |
|---|---|---|---|---|---|
| Binance BTCUSDT | 1.843 | 3.76 | 0.343 | 79.5% | +1.00 / −1.23 |
| Binance ETHUSDT | 1.345 | 2.74 | 0.250 | 75.2% | +1.00 / −2.30 |
| Binance SOLUSDT | 0.420 | 0.86 | 0.078 | 56.6% | +1.00 / −3.88 |
| **Binance equal-weight** | **1.203** | **2.45** | | | |
| Bybit BTCUSDT | 1.405 | 2.86 | 0.262 | 74.3% | +1.00 / −1.62 |
| Bybit ETHUSDT | 1.292 | 2.63 | 0.241 | 73.7% | +1.00 / −1.63 |
| Bybit SOLUSDT | 0.603 | 1.23 | 0.112 | 60.9% | +1.00 / −3.28 |
| **Bybit equal-weight** | **1.100** | **2.24** | | | |

Monthly Binance sums (% of notional): BTC Apr −0.18, May +0.23, Jun +0.20,
Jul +0.57, Aug +0.62, Sep (to 24th) +0.41; ETH Apr −0.14 … Aug +0.48; SOL
Jun −0.38, Aug +0.39. The +1.00 bps maximum is Binance's 0.01% cap-clamped
base rate; funding never exceeded it in this window.

Binance and Bybit agree per period to within 2.2 bps (max) and the 179-day
sums differ by +44 bps (BTC), +5 bps (ETH), −18 bps (SOL).

Comparison with the reports: report 25 (independent verifier) states
BTC 3.76%, ETH 2.75%, SOL 0.91%, equal-weight 2.47% APR on notional. This
study reproduces BTC exactly and ETH/SOL within 0.05 points (its window
starts at 01:00 rather than 00:00).

### 1.2 T-bill baseline (fetched)

- FRED DTB3 (3-month, secondary market, discount basis): **4.04% on
  2026-09-23** (4.01 on 09-22, 4.02 on 09-21, 3.99 on 09-18); page updated
  2026-09-24. Source: https://fred.stlouisfed.org/series/DTB3 (WebFetch; the
  earlier session's CSV download timed out).
- Treasury daily bill rates, 13-week: bank discount 4.15%, **coupon
  equivalent 4.27% on 2026-09-24** (4.18% on 09-18 to 09-22). Source:
  https://home.treasury.gov/resource-center/data-chart-center/interest-rates/TextView?type=daily_treasury_bill_rates&field_tdr_date_value_month=202609
- Over 179 days: 4.04% → 1.98%; 4.27% → 2.09%. Both exceed the gross
  funding collected (1.20% Binance, 1.10% Bybit) before any fee.

### 1.3 Round-trip cost of putting the carry on and off

Both legs are taker trades on entry and on exit: 2 × (spot taker + perp taker).

| venue, tier | spot taker | perp taker | round trip (% of notional) | source |
|---|---|---|---|---|
| Binance VIP0, no discount | 0.100% | 0.050% | **0.300%** | spot: https://www.binance.com/en/fee/schedule ("0.100% / 0.100%" regular user, fetched 09-25); futures: https://www.binance.com/en/support/faq/detail/360033544231 ("Regular User's maker fee is 0.02% and taker fee is 0.05%", fetched 09-25). The futures fee table page itself returned "No records found" to the fetcher. |
| Binance VIP0, BNB | 0.075% | 0.045% | **0.240%** | same pages: spot 25% off, futures 10% off |
| KuCoin VIP0, no discount | 0.100% (class A) | 0.060% | **0.320%** | https://www.kucoin.com/support/48142946141635 (spot A/B/C = 0.1/0.2/0.3%, futures 0.02%/0.06%, fetched 09-25) |
| KuCoin VIP0, KCS | 0.080% | 0.048% | **0.256%** | same page, 20% KCS discount |

Net carry after one round trip, Binance funding (APR on capital):

| cost set | 100% notional | 75% notional |
|---|---|---|
| Binance no discount | 1.84% | 1.38% |
| Binance BNB | 1.96% | 1.47% |
| KuCoin no discount | 1.80% | 1.35% |
| KuCoin KCS | 1.93% | 1.45% |

With Bybit funding: 1.59–1.75% at 100% notional. Report 25's "1.60% APR at
75% notional, 2.14% at 100%" is the same picture (its 100% figure is 0.2
points above mine because it adds a small basis gain and charges slightly
lower fees). Any weekly rebalancing (report 24 charged 5.2 turnovers a
year) lowers it further. **C11 holds: the carry on majors earned less than a
T-bill even before fees.**

### 1.4 Not re-measured

The top-N altcoin rotation backtests of reports 24 and 25 (−0.3% to −60%
APR depending on rule) were not re-run: they need the full Binance perp
archive and depth snapshots. Both reports agree in sign, and report 25's
zero-cost upper bound (no fees, no spread, no liquidations) is 2.2–4.7% APR
on capital, i.e. at most T-bill level. Report 25's own reverse-direction
sketch (long perp, short borrowed spot, +32% to +115% APR carry-only) is
the one open thread; it rests on a single day's borrow snapshot and VIP0
borrow limits of $1,500–11,000 per asset, so it is capped near $20,000 of
notional and was not tested here either.

### 1.5 Assumptions in this section

Fees as published on the venues' pages on 2026-09-25 (fetched through a
summariser, not read from an account). Funding received in full at every
period (no missed settlements). No basis change, no margin interest, no
liquidation. T-bill yield taken as of 09-23/09-24 rather than averaged over
the window (report 25's window average of DTB3 was 3.70%, which gives 1.81%
for the period, still above the gross funding).

## 2. Hedge availability for POP (claim C4d)

### 2.1 Identity

DexScreener pair `0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142` (fetched
2026-09-25 16:57 UTC, `dexscreener_pop_pair.json`): PancakeSwap, BSC,
base token **Zypher Token (POP), contract
`0xA3cfB853339b77F385B994799B015cB04b208Fe6`**, quote USDT; price
$0.001785, liquidity $584,886, 24 h volume $5.20M, FDV $17.9M. KuCoin's
currency record (`hedge_raw.json` → `spot.kucoin_currency_POP`) lists the
same contract on BEP20 (withdrawal fee 700 POP, minimum 1,400; deposit 15
pre-confirmations, 60 confirmations; deposits and withdrawals enabled;
`isMarginEnabled: false`).

### 2.2 Perpetual listings (measured, `scan_hedge.py` → `hedge_raw.json`, 2026-09-25 ~16:58 UTC)

| venue | endpoint | contracts | POP |
|---|---|---|---|
| Binance USD-M | fapi/v1/exchangeInfo | 907 | none |
| Bybit linear | v5/market/instruments-info?category=linear | 885 | none |
| OKX swaps | api/v5/public/instruments?instType=SWAP | 492 | none |
| Bitget USDT-futures | api/v2/mix/market/contracts | 805 | none |
| Gate USDT futures | api/v4/futures/usdt/contracts | 1,013 | none |
| MEXC futures | contract.mexc.com/api/v1/contract/detail | 1,184 | none |
| KuCoin futures | api-futures.kucoin.com/api/v1/contracts/active | 689 | none |
| Hyperliquid perps | POST info {"type":"meta"} | 234 | none |
| Aster | fapi.asterdex.com/fapi/v1/exchangeInfo | 608 | none |

Total 6,817 perpetual contracts, no POP. The symbol match is on the base
asset ("POP" followed by a separator or "USD"), so it would have caught
POPUSDT, POP-USDT-SWAP, POP_USDT and POPUSDTM.

### 2.3 Other "POP" listings are different tokens

- Hyperliquid spot: a HIP-1 token named "POP" ("POP Coin", tokenId
  `0x99ffa3c6ae342dcd532c8431bf4f3474`, `evmContract: null`, not canonical)
  — a native Hyperliquid token, not the BSC contract.
- Gate: currency POP = "Popcoin", BSC contract `0x63bc9770…`, delisted,
  deposits disabled — a different token.
- Bitget: coin id 2899 "POP" with an empty chain list and no spot pair — not
  tradeable, identity unverifiable.
- Binance spot (3,713 symbols), Bybit spot (530), OKX spot (1,415), MEXC
  (1,903), HTX (2,165): no POP at all. KuCoin: POP-USDT only (fee class 3).

### 2.4 Margin and borrowing

- KuCoin cross margin: public `/api/v1/margin/config` lists 65 borrowable
  currencies at up to 5×; POP is not among them
  (`kucoin_margin_config.json`). Isolated margin: `/api/v1/isolated/symbols`
  lists 163 pairs, none with POP. `/api/v3/margin/currencies` (both
  `isIsolated=true` and `false`) answers `400001`, key required, so the
  per-currency borrow config could not be read; the `isMarginEnabled: false`
  flags on both the POP currency and the POP-USDT symbol are public and
  answer the question.
- Binance: `https://www.binance.com/bapi/margin/v1/public/margin/all-pairs`
  returned an empty list (0 rows) to an unauthenticated request — treat as
  blocked. Moot: POP is not listed on Binance spot.
- On-chain lending: Venus core pool on BSC (20 markets) has no POP. Other
  BSC lenders (Lista, Kinza, etc.) and OTC borrow were not checked.

**C4d holds: no perpetual, no exchange margin and no checked lender for
this POP as of 2026-09-25.**

## 3. CEX-CEX taker (claim C12) and market making / LP (claim C13)

### 3.1 Arithmetic of reports 26 and 27 (checked against their own output files)

The reports' scratch files still exist at
`C:/Users/Mert/AppData/Local/Temp/claude/c--Projects-Finance-token-discovery/b363769a-…/scratchpad/strategy/`
(`final_replay_1000.txt`, `final_replay_10000.txt`, `cc_half1_replay_1000.json`,
`cc_half2_replay_1000.json`, `verify_cex-cex/run_out.txt`, `checks_out.txt`,
`checks2_out.txt`). Every figure quoted in report 26 was found in them:

- both-open transient routes, $1,000 a side: 246 routes, **$277.10** net in
  4 h; top 5 = $176.31 (XCH htx←kucoin $47.91, XCH htx←gate $42.33, BAL
  htx←kucoin $34.02, FUEL kucoin←gate $28.81, FUEL gate←kucoin $23.24);
  $10,000 a side: **$490.71**; exit-closed $138.11; half-known $172.04;
  unknown $27.28; suspect −$76.41; standing open/half-known $1,006.50 +
  $3,139.00 + $917.85 = **$5,063.35**, of which OBT $2,351.72 + ETN
  $2,416.13 = **$4,767.85** ("$4,768").
- Naive scaling: $277.10 × 6 = $1,662.60 ("about $1,660"); $490.71 × 6 =
  $2,944 ("$2,950"); 246 routes × $2,000 = $492,000.
- Out of sample (recomputed here from the two half-window files, ranking
  half-1 routes of class on/transient by net, excluding the FUEL and MHA
  routes that sell on Bitget, summing their half-2 net):
  **top 5 $0.03, top 10 $26.93, top 25 $29.14, top 50 $37.26; top 50
  without FUEL $13.64** — identical to report 26 to the cent. × 12 gives
  $0 / $323 / $350 / $447 a day on $10,000 / $20,000 / $50,000 / $100,000;
  without the single FUEL pump $0 / $40 / $66 / $164.
- Report 27's independent replay: $23.53 / $28.75 / $30.34 / $39.15
  (top 50 without FUEL $15.53; × 12 = $186–470). The claim's "$150–470"
  is the union of 26's $164–447 and 27's $186–470, rounded.

Fees as stated: KuCoin class 1/2/3 = 10/20/30 bps with no KCS discount —
confirmed from `allTickers` today (367 / 220 / 253 USDT markets in classes
1 / 2 / 3; XCH, BAL and FUEL are class 2, POP and SNEK class 3). Gate 20 bps
confirmed from the pair record (`fee: "0.2"` on XCH_USDT). HTX 20 bps,
Bitget 10, Bybit/OKX/BingX 10 and MEXC 5 are the venues' published VIP0
taker rates, not re-fetched here. Window as stated: 4 h live on a Friday
morning (05:58–09:58 UTC) plus a 22-minute part 1, and a censored 23-hour
recorded day. Depth as stated: 5 stored levels a side, books walked for
only the top 80 pairs per sample (report 27 measured that the median route
was walked in 40% of its positive samples). Scaling as stated: × 6 and × 12
are labelled "not a forecast" in both reports.

### 3.2 Where the C12 wording is a judgment, not a measurement

The "$0 a day at $1,000–$10,000" rests on the top-5 pick. That pick is
$0.03 (report 26) only because two one-venue events are excluded or
ranked sixth: with the MHA-on-Bitget route allowed (Bitget publishes
deposits open, withdrawals closed, so the buy-elsewhere-sell-on-Bitget
direction is open on paper) the same top 5 becomes **$43.70** in 2 h on
$10,000 (report 27 got $42.06); with report 27's ranking, FUEL kucoin←gate
lands fifth and the top 5 becomes $23.53. So the honest statement at
$10,000 is: **the median route earns cents; single one-venue pumps are
worth $20–45 per 2 h when a stocked route happens to catch one, and they
cannot be picked in advance** (yesterday's top 5 earned −$0.52 to $0.00
today). The sign at $10,000 is not established by one 4-hour window; the
order of magnitude is.

### 3.3 What a direct buy → transfer → sell replay would need (not modelled)

Both replays assume inventory pre-positioned on both venues and charge one
withdrawal fee per inventory turnover plus 30 minutes idle. A replay of the
actual arbitrage cycle (buy on B, withdraw, deposit on A, sell) would need:

1. Transfer latency per chain and venue, from public wallet data read today:
   XCH — KuCoin withdrawal fee 0.3 XCH (about $0.49), minimum 0.6, 35
   confirmations; HTX 0.001 XCH fee, 41 confirmations (about 11–13 minutes
   of Chia blocks at 18.75 s, plus the venue's withdrawal processing). BAL —
   KuCoin ERC20 fee 3.5 BAL (about $0.42), minimum 7, 64 confirmations
   (about 13 minutes); HTX fee 16.17 BAL (about $1.94). Gate has BAL
   delisted (trade and deposit disabled).
2. The gap re-evaluated at arrival, not at decision: the events in report
   26 last 5–15 minutes (SNEK 15 min, FUEL 6+ min), shorter than the
   transfer, so the transient class would mostly be gone; what remains
   are the standing gaps, which are exactly the closed-transfer ones.
3. A fee and a minimum per cycle rather than per turnover, and the USDT
   return leg ($1 plus its own delay) on every cycle.
4. Price exposure on the token during transit, unhedged (no perp on most
   of these names).
5. A verified deposit credit on the receiving venue: four of eight venues
   publish no wallet status without a key, and "open" status did not
   prevent ETN, XCH, OBT and CAMP from standing for days or weeks.
6. Withdrawal limits and KYC tiers per venue.

### 3.4 Live spot check, 15 minutes (measured)

`record_spotcheck.py` → `spotcheck_books.jsonl` (540 rows), `analyse_spotcheck.py`
→ `spotcheck_summary.json`. **2026-09-25 17:02:31 to 17:17:22 UTC, 90
samples every 10 s**, top-20 levels of XCH on HTX, Gate and KuCoin and BAL
on HTX, KuCoin (and Gate, which returned "currency BAL is delisted" on all
90 samples). Fees 20 + 20 bps (HTX 0.2%, Gate 0.2%, KuCoin class 2 0.2%),
no discounts, as in the reports. Requests: one every 0.3 s across three
venues (0.2 req/s per venue).

Books:

| book | median spread (bps) | max | USD in top-20 bids / asks (median) | distinct venue timestamps in 90 samples |
|---|---|---|---|---|
| Gate XCH | 18.5 | 43.1 | $9,574 / $2,428 | 75 |
| KuCoin XCH | 30.7 | 49.2 | $5,239 / $5,737 | 90 |
| HTX XCH | 58.9 | 66.2 | $1,180 / $1,722 | 57 |
| KuCoin BAL | 84.0 | 160.1 | $1,467 / $315 | 90 |
| HTX BAL | 3,534 | 3,534 | $287 / $10,486 | **3** |

Routes (sell at A's bid, buy at B's ask), gross and net top-of-book gap, bps:

| route | gross median / max | net median / max | samples net > 0 | notional inside gap |
|---|---|---|---|---|
| XCH sell HTX, buy Gate | 0.0 / +11.1 | −39.9 / −28.9 | 0 of 90 | $0 |
| XCH sell HTX, buy KuCoin | −12.3 / 0.0 | −52.1 / −39.9 | 0 | $0 |
| XCH sell Gate, buy KuCoin | −30.7 / −18.4 | −70.5 / −58.3 | 0 | $0 |
| XCH sell KuCoin, buy Gate | −18.4 / −12.3 | −58.3 / −52.2 | 0 | $0 |
| XCH sell Gate or KuCoin, buy HTX | −74.6 to −77.0 | −114 to −117 | 0 | $0 |
| BAL sell HTX, buy KuCoin | −1,950 / −1,896 | −1,982 / −1,928 | 0 | $0 |
| BAL sell KuCoin, buy HTX | −1,375 / −1,309 | −1,409 / −1,344 | 0 | $0 |

No ordered route on either token was net-positive in any sample. HTX's
XCH premium seen in the morning window (report 27: $30.90 on htx←gate in
4 h) was absent between 17:02 and 17:17 UTC. HTX's BAL book is the dead
book both reports describe: bid 0.0962 / ask 0.1375 unchanged since
16:51:26 UTC (its `ts`), three updates in fifteen minutes, and the stale
side is now the bid, 19.5% *below* KuCoin, rather than the 17–20% stale
premium seen on 09-25 morning. 24-hour HTX volume: XCH $27,887 (1,106
trades), BAL $2,058 (73 trades); Gate XCH $53,515; KuCoin XCH $22,773,
BAL $7,227 (tickers read 17:02 UTC).

A 15-minute window cannot show event frequency; it shows that the named
routes carry no standing edge at an ordinary hour and that the largest
"standing" figure came from a book that barely trades.

### 3.5 Market making (C13, report 28)

Checked against `mm/rec.txt` and `pop_analysis.txt` in the same scratch
folder, and against KuCoin today:

- **Fee structure (measured today):** `makerCoefficient == takerCoefficient`
  on all 840 KuCoin USDT markets; POP is class 3, so 30 bps a side, 24 bps
  with KCS. Round trip 48 bps against a 48.9 bps median spread (their 1.42 h
  recording, 05:28–06:58 UTC): the arithmetic is right.
- **Simulated quotes:** POP cells −$1.35 to −$6.59 an hour, −24 to −109 bps
  per dollar filled, penny-no-wash −24 to −65 bps — all present in
  `rec.txt`; "about −$42/day" = −$1.768/h × 24 for the $50 penny-no-wash
  quote at the 300 s mark. MEXC UB +$0.35/h × 24 = $8.40 ("$8"); $400 of UB
  at 6.4% daily sigma = $25.60 ("$26"). Markouts at the touch (POP +7.1 bps
  at 60 s, +17.5 at 300 s, both below the 24 bps fee) match.
- **Window and sample:** 1.42 h off-peak plus 0.75 h, 30–126 fills per POP
  cell, 1–39 on the thin MEXC names. The report says so itself; the sign of
  the fee arithmetic is robust, the per-cell dollar figures are not.
- **Not re-measured:** the recordings themselves. Nothing in them
  contradicts the fee finding, which alone settles KuCoin at VIP0.

### 3.6 DEX LP (C13, `lvr_check.py` / `lvr_summary.json`, 2026-09-25 05:38 UTC)

Method: LVR per day = sigma² / 8 × V_full (Milionis et al.), fees per day =
tier × 24 h volume; sigma from 30 days of hourly candles. Their table:

| pool | fee tier | 24 h volume | fees/day | LVR/day | fees/LVR (30-d hourly sigma) | fees/LVR (jump-robust sigma) |
|---|---|---|---|---|---|---|
| POP/USDT | 1 bp | $4.72M | $472 | $7,878 | 0.06 (0.03 on 30-d mean volume) | **2.61** |
| HANA/USDT | 1 bp | $0.71M | $71 | $651 | 0.11 | 0.57 |
| UB/USDC | 1 bp | $2.56M | $256 | $2,453 | 0.10 | 0.41 |
| AKE/WBNB | 1 bp | $17.7M | $1,770 | $8,817 | 0.20 | **1.27** |
| MUBARAK/WBNB | 25 bp | $1.95M | $4,875 | $8,111 | 0.60 | **2.15** |
| WBNB/USDT (v3, 1 bp) | | $111M | $11,062 | $8,577 | 1.29 | 2.54 |
| WETH/USDC (Uni v3, 5 bp) | | $56.6M | $28,302 | $23,001 | 1.23 | 3.58 |

The "0.03–0.68" range in `CLAUDE.md` is the realised-sigma column. It
holds as a statement about the last 30 days, which for POP include a 75%
fall (30-day hourly sigma 34% a day against 3.9% robust). It is not a
structural property of the pools: with jump variance stripped, POP, AKE and
MUBARAK fees exceed LVR. Since jumps are exactly what an LP pays for, the
realised figure is the right one for "did LPs lose", but a calm month would
read the other way, and the formula is an upper bound on LP loss (it assumes
every move is arbitraged against the pool at zero cost). The LP claim should
be quoted as "lost over the 30 days to 2026-09-25", not "loses".

## 4. Files

| file | what |
|---|---|
| `fetch_funding.py`, `funding_raw.json` | funding fetch (earlier session, 2026-09-25 12:39 UTC); 537 rows × 6 series |
| `analyse_funding.py`, `funding_summary.json` | realised carry, costs, T-bill comparison |
| `scan_hedge.py`, `hedge_raw.json` | perp/spot/margin scan across 9 venues (16:58 UTC) |
| `dexscreener_pop_pair.json`, `hl_spotmeta.json`, `binance_margin_all_pairs.json`, `kucoin_margin_config.json` | identity and margin raw responses |
| `kucoin_alltickers.json`, `kucoin_currency_XCH.json`, `kucoin_currency_BAL.json`, `gate_currency_XCH.json`, `gate_currency_BAL.json`, `htx_currency_XCH.json`, `htx_currency_BAL.json` | fee classes and wallet status read 17:00 UTC |
| `record_spotcheck.py`, `spotcheck_books.jsonl`, `spotcheck.log` | 15-minute recording, 90 samples × 6 books |
| `analyse_spotcheck.py`, `spotcheck_summary.json` | route gaps and depth inside the gap |

## 5. Problems and limits of this study

- The earlier session of this task fetched the funding data; I reused its
  file after checking row counts, grid continuity and first/last timestamps
  rather than re-downloading 3,222 rows.
- The Binance futures fee table page did not render for the fetcher; the
  0.02% / 0.05% figures come from Binance's own FAQ page and match report 24's
  secondary source.
- KuCoin's per-currency margin endpoint and Binance's margin pair list need
  a key or returned empty; the public flags used instead are unambiguous
  for POP but are a weaker source.
- The CEX-CEX check is arithmetic on the reports' own replay outputs plus a
  15-minute live look at two tokens; the 4-hour recording was not replayed
  again, and the alt-rotation funding backtests were not re-run.
- Everything live here is one snapshot or one 15-minute window on
  2026-09-25 (a Friday, 17:00 UTC); it cannot speak to event frequency.
