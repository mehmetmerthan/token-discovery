# Independent audit, 2026-09-26 to 09-29: is arbsim a valid simulation, and does anything it finds make money?

Branch `independent-audit-2` (from `independent-audit`, whose code under `arbsim/`,
`scripts/`, `tests/` and `config.yaml` is byte-identical to `main`; branching from
`main` would have removed the 2026-09-25 audit's tracked evidence under `audit2/` from
the working tree). Everything this audit produced is under `audit3/` (code and small
results in git; engine output, scans and recordings on disk only, listed in
`.gitignore`). Nothing under `out/`, `runs/` or `audit2/` was touched; no existing file
under `arbsim/`, `scripts/`, `tests/`, `docs/` or `config.yaml` was modified (checked
with `git diff main`); the project's 1,720 tests and the paper self-test pass. Nothing
was armed, no order was placed or signed, no key was read.

Dollar amounts have two decimals. "Per window" figures are for the stated hours only;
nothing here is scaled to a day unless it says so.

## 1. The answer

**Is the simulator correct?** Its arithmetic is. Every leg of every trade, the
exchange fee by coin class and discount, the pool price and fee, gas and the report's
gross, costs and net were re-computed independently and agree (400 of 400 random cycles
within one part per million; fees, gas, withdrawal fees and pool depth match the venues
and the chain).

**Is it a valid simulation of live arbitrage?** No. Four things make its trades differ
from what a real bot would get, in both directions:

1. It prices the KuCoin side on order books fetched one by one over REST: a median
   1.7 s old (p90 3.3 s) by the time a tick's books have all arrived, before any route
   is priced, and it books the fill; 56% of the notional it takes is gone 0.3 s after
   the decision (overstates profit).
2. It settles both legs at the decision. The project's own live code does the swap
   first and sends the KuCoin order only after it lands, about 2.3 s later, limited to
   25 bps from the decided price. That alone halves POP's value (overstates).
3. Its price-move allowance ("drift") charges more than the market moved: $645.23 on
   the 708 trades of a 26-hour run where the pool actually moved $402.39 (understates).
4. Its pass/fail rule tests whether a gap survives a few seconds, not whether anyone can
   close it at all; gaps held open by suspended transfers, taxes or a different coin
   under the same ticker pass it (overstates).

On the 26-hour engine run it booked -$161.92 (-$197.18 after transfers); re-priced on
what the market showed right after each decision, the same trades are worth between
about -$47 and +$47 before transfers. It was not hiding profit; it was wrong both ways.

**Does anything it finds make money?** Not as a business.

- POP, the one route the project had kept, makes $1.69-$5.74 per recorded window of
  8.5-12 hours at $1,000 per bucket ($4,000) under the project's own live design, not
  $32-39 a day; in this audit's recordings it made +$2.97 on Sunday (9 h) and -$2.57
  on Monday (12 h).
- Searching everything the system and its scanner find (920 routes on 7 exchanges
  recorded every second for 9 h on Sunday, 877 for 12 h on Monday), 47 routes looked
  profitable on Sunday ($687.60 in 9 h, on $193,000 of buckets) and 35 on Monday
  ($194.89 in 12 h). Only 8 of Sunday's 26 non-Solana winners were winners again on
  Monday; 27 new ones appeared. That churn is what a zero edge looks like.
- The largest "profits" were not arbitrage: gaps that stay open for hours on one
  venue (MEXC ANTFUN, FET, SIREN, MAME; BingX BLUAI), token taxes (Gate LUCIC, 4.5%),
  and Solana prices no one can trade at (KuCoin NATIX promised +$651.15 over 334 real
  openings and real Jupiter quotes gave -$404.93).
- 16 routes pass on both days by the rule fixed before the second day. Of them, 3
  (AIXBT, CLANKER, DEUS on KuCoin) would have traded more than KuCoin's entire turnover
  in those coins (up to 1,307%): not credible. 6 depend on transfers that MEXC, Bybit
  and BingX do not publish. The 7 that survive every check I could run (CARDS twice,
  COQ and LINGO on KuCoin; XCX and CLOUD on Gate; PAYAI on HTX) made **$76.65 in 9 h on
  Sunday**, and the 3 of them that were re-recorded made **$24.33 in 12 h on Monday**,
  on about $30,000 of buckets, in coins none of which has a perpetual to hedge with;
  their inventory's value moved by up to -$467.50 (Monday) and +$1,897.32 (Sunday) in
  the same windows.

More capital raises the paper figure where flows are one-directional (the 7 routes:
$39.45 / $76.65 / $99.70 at $500 / $1,000 / $2,000 per bucket on Sunday) and raises
the unhedged inventory with it. A server next to KuCoin with builder access and half
the fee tier raises it by 20-43% ($109.50 Sunday, $29.28 Monday). Neither turns tens
of dollars a day, in unhedgeable meme-coin inventory, into a business.

## 2. Coverage

| stage | what | count | evidence |
|---|---|---|---|
| exchange universe | KuCoin markets / USDT markets, 2026-09-26 | 996 / 840 | engine discovery log |
| engine discovery (shipped filters, EVM chains) | token candidates, tokens with pools, pools accepted, routes (two-point / triangular) | 224, 94, 232, 136 (50 / 86) over 91 tokens | `audit3/engine_full/report.txt` |
| all chains, shipped filters | routes; on chains without an RPC reader | 210; 71 (Solana 63, Sui 5, Tron 2, zkSync 1) | `audit3/discover_allchains/routes.json` |
| floors halved (EVM) | routes; only with halved floors | 202; 65 | `audit3/discover_halved/routes.json` |
| engine run | 2026-09-26 10:06 to 09-27 12:06 UTC (26.00 h, Saturday-Sunday), 14,905 ticks, evaluation cap raised to 1,000 | 1,024,329 flagged route-ticks on 131 routes, 690,261 priced, 334,036 dropped because the pool can never be read (32 Uniswap V4 / Curve routes), 32 unconfirmed; 143 route-directions on 82 routes with a positive net edge at the touch; 708 trades on 37 routes | `audit3/engine_full_analysis.txt` |
| venue scan | 8 exchanges, 5 chains, 24.00 h, 1,326 samples (0 lost), sizes $10-$1,000 | 2,567 route-directions screened, 1,098 ever open (354 clean) | `audit3/venues_full_analysis.txt`, `audit3/venues_full_projanalysis.txt` |
| scan, floors halved | 11.99 h (09-27 10:11-22:11 UTC), 645 samples (0 lost) | 2,637 screened, 946 ever open | `audit3/venues_halved_analysis.txt` |
| recorded every second, batch 1 | Sunday 09-27 12:10-21:10 UTC (9.0 h), 32,223 samples, 29.6 million rows | 920 routes: 103 engine universe, 54 halved floors, 63 KuCoin Solana, 700 scan candidates; all venues by public websocket; KuCoin book changes and trade prints logged | `audit3/recordings/b1` |
| recorded every second, batch 2 | Monday 09-28 09:00-17:17 and 17:22-21:00 UTC (11.9 h; the recorder crashed once, section 3.5) | 877 routes: batch 1 without its 239 Solana routes, plus 29 Uniswap V4 routes (read through StateView) and 182 routes found only by the halved scan (depth-audited) | `audit3/recordings/b2`, `b2b` |
| Solana, random-time quotes | Sunday 16:11-20:56 UTC | 807 keyless Jupiter round trips, $100 and $300, 14 coins | `audit3/replay/results/jupiter_check.jsonl` |
| Solana, quotes on the trigger | Sunday 21:15 to Monday 21:00 UTC (23.8 h) | 10,283 executable quotes taken the moment a route's gap opened, 116 routes | `audit3/replay/results/triggered_summary.txt` |
| project's own recordings, re-replayed | 09-22 night, 09-24 day, 09-25 | POP, WOD, HANA, AKE, MUBARAK, AIOZ | `audit3/replay/results/live_*.json`, `regress_*.json` |
| not recorded | why | ROBO (one-sided pool) and 13 other pools the depth audit dropped, 7 tokens with non-ASCII symbols, Curve pools, Sui/Tron/zkSync routes (no reader) | `audit3/candidates/` |

Rate limits: KuCoin requests stayed within the brief's 12 per second in total (the
engine at 9, the concurrent scan at 3; the recorders read KuCoin by websocket) except
once, when a bug in this audit's turnover helper (an endless loop on a fractional end
time) added about 3 requests/s for a few minutes; it was fixed at once. Keyless Jupiter
stayed at or under 0.5 requests/s (the recorder's price polling about 0.32 plus the
random-time quotes 0.1; the trigger test alone afterwards, at most 0.45).

## 3. Findings

### 3.1 Verified correct, by running code

| mechanism | how it was checked | result | evidence |
|---|---|---|---|
| all four taker cycles, every leg once | engine `execute_taker_cycle` against an independent implementation (`audit3/replay/replay3.price_cycle`, from the paper's Eq. 32-43) on 400 random cycles: two-point and triangular, both directions, random pools, books, fee classes, gas, notionals | agree to 1 ppm of notional | `audit3/phase1/test_cycles_differential.py` |
| exchange fee by symbol class, KCS discount | allTickers `takerFeeRate` x `takerCoefficient` for every market the engine simulates | 0 of 91 route markets differ; maker = taker on all 840 USDT markets; the engine charges x 0.8 | `audit3/phase1/fees_gas_clock.txt` |
| pool fee | declared fee read from chain for every V3 pool (85 routes); V2 fees are protocol constants | correct | discovery log, `audit3/phase1/router_depth.txt` |
| pool depth against the router | engine model against PancakeSwap QuoterV2, slot0 and every quote in one block (Multicall3), 35 BSC V3 routes, $10-$1,000 both ways | within +/-4 bps at <= $300 on 33 of 35; the two others inside the engine's 25 bps tolerance | `audit3/phase1/router_depth.txt` |
| gas from the chain | eth_gasPrice x 150k x native mid | BSC $0.0058 a swap, Ethereum $0.026, Base $0.0024, Arbitrum $0.0081: what the engine reads | `audit3/phase1/fees_gas_clock.txt` |
| withdrawal fees | KuCoin /api/v3/currencies against the engine's per-route fee | 0 mismatches | `audit3/NOTES.md` |
| report gross / transfers / net | report.json and report.txt against trades.jsonl | gross = sum of trades; net = gross - transfers ($-161.92 - $35.26 = $-197.18) | `audit3/engine_full/report.json` |
| look-ahead | the engine decides only on data fetched in the tick | none; the problem is staleness (A1) | `audit3/analyse_engine.py` |
| live path | read-only review, 521 live tests, offline reproductions | unarmed code produces no broadcast payload and no order request | `audit3/review/live/live_safety.md` |

### 3.2 New findings of this audit

| # | severity | direction | where | finding | dollar effect | reproduction |
|---|---|---|---|---|---|---|
| A1 | high | overstates | `arbsim/sim/engine.py` (books fetched by REST at the start of the tick), `bot.py` | the exchange leg is priced on a book a median 1.7 s old when the tick's books have all arrived (p90 3.3 s, max 10.9 s, clock-corrected; batch fetch median 3.8 s), older by the time each route is priced; taken levels still at their price 0.3 s later on 44% of the notional | 26 h: re-pricing the 708 booked trades on the book 0.3 s after the decision moves them by -$34.30; replay: POP 09-25 $9.36 at the decision book, -$1.40 deciding on a 2.4 s-old book and filling on arrival | `audit3/run_engine.py`, `audit3/analyse_engine.py`; replay cell `rest_engine` |
| A2 | medium | understates overall | `arbsim/sim/drift.py` | below 8 own follow-ups the draw is the most adverse one, never scaled down (Q charged 658 bps on every trade); on Ethereum a follow-up in the same block draws 0 | 26 h: drift charged -$645.23 where the pool's move at +2 s was -$402.39 (-$498.55 with the book at +0.3 s) | shadow checks |
| A8 | high | overstates | `arbsim/sim/bot.py`/`execution.py` (both legs settle at the decision) vs `arbsim/live/cycle.py` (swap first, then one IOC limit at the decided price +/- 25 bps; a partial fill halts the bot) | the simulator books the exchange leg on the decision book; the live design sends it about 2.3 s later | POP 09-24 (11.5 h): decided $25.35, engine-rule delivered $22.26, live design $11.34 (25 of 128 cycles halt); POP 09-25 $9.88 / $9.36 / $3.36; WOD 09-25 $13.06 / $11.39 / $6.75 | replay cells `live_ioc*` |
| A9 | medium | overstates (method) | the project's pass rule | it measures whether latency eats the edge, not whether a gap can be closed; gaps held open by suspended transfers, taxes or another asset pass | Sunday: MEXC ANTFUN 898 trades, $2,950.09 decided in 9 h; MEXC FET $464.03 while MEXC's FET traded 3-7% above OKX's for three hours | `audit3/replay/forensics.py`, `cross_venue_now.py` |
| A3 | medium | overstates (scanner) | `scripts/scan_venues.py` | a route whose router quote fails is shown open on the spot price with half-TVL depth (ROBO on 6 venues, a pool with no liquidity below the tick) | the project's own analyser counts 48 route-directions as "looked open but not executably priced" in the 24 h scan; the scanner's open flag does not | `audit3/phase1/robo_phantom.py` |
| A4 | low-medium | understates (scanner) | `scripts/scan_venues.py --sizes` default 100,300,1000 | routes open only at $10-$50 never show open; the 09-24/25 scans used the default | 30% of open rows in a partial scan were open only below $100 | `audit3/venues_full.jsonl` |
| A5 | low | coverage | engine confirmation | 32 of 136 routes (Uniswap V4, Curve) can never be read and are never priced | 334,036 of 1,024,329 flagged route-ticks over 26 h | `audit3/analyse_engine.py` |
| A6 | info | design | 30 bps target margin | many routes show a small positive edge below the margin; the replay's `margin_10` cell measures it | see `audit3/replay/results/b1.json` | |
| A7 | info | measurement | project tools | KuCoin's clock ran 0.66 s ahead of this machine; book ages computed from its timestamps carry the offset | -- | `audit3/phase1/fees_gas_clock.txt` |

### 3.3 The 2026-09-25 audit's 16 findings

All 16 reproduce on the unchanged code (`audit3/review/findings16/findings.md`).
Corrections: F2's line citation; F5's dollars (token mark-to-market +$263.93 in real1,
not +$201.41, plus -$10.07 of bridge); F6's dollars; F13's direction (ignoring a fee
overstates profit); F14's evidence (`runs/full24` does not reconcile: 682 vs 648 trades,
from a killed run). New code defects from that review: N1 (medium) the depth audit prices
Uniswap-V3 forks through Uniswap's quoter, which quotes Uniswap's own pool; N2 (medium)
one transient RPC failure marks a pool unreadable for the whole run; N3 (low-medium)
Solidly stable pools priced as x*y=k; N4-N12 low or informational.

### 3.4 How the replay judged a route

A second implementation (`audit3/replay/replay3.py`, written from the engine's
semantics without importing it) replays the 1-second recordings per route and cell.
The engine cell uses the engine's decision rules; the **live-design cell** is the
reference for "real": the swap lands on the first genuinely new pool state at least
2 s after the decision (a later block; a Solana price observed after landing), then
one IOC order on the book as it stands 0.3 s later, limited to 25 bps from the decided
price, the unfilled rest unwound through the book; own pool impact decays with a
2,000 s half-life; own fills are remembered (moved orders by size); token transfer
taxes (GoPlus, else the engine's getter probe) are charged in the pool leg; triangular
routes walk the recorded bridge book; inventory is four buckets per route ($500 / $1,000
/ $2,000 each) refilled with the venue's withdrawal fee and 600-900 s delays. Solana pool
legs carry the measured gap between Jupiter's aggregate price and its executable quotes,
per coin, charged or credited.

The verdict rule was written down before the second day's data existed
(`audit3/NOTES.md`, "PRE-SET VERDICT RULE", 2026-09-27 ~16:20 UTC): a route is
PROFITABLE in a recording only if (1) the project's gate passes, (2) the live design at
$1,000 per bucket nets more than $0 after transfers, (3) its tax is known, and (4) it is
not a standing gap, or its transfers are shown open and other venues agree with the
pool. It PASSES only if PROFITABLE on both days; Solana routes, not re-recorded, need a
positive executable profit over at least 10 triggers of the live quote test instead.

### 3.5 Corrections to this audit's own tools

Each was caught before any number was reported; the cross-check against the
2026-09-25 audit's replay still reproduces to the cent on POP, HANA, MUBARAK and WOD.

| # | tool | defect | effect when caught | fix |
|---|---|---|---|---|
| S1 | replay | token transfer taxes ignored | Gate LUCIC (4.5% tax) booked $1,271.71 decided in 3.2 h | taxes in the pool leg and the decision threshold; readings for all 920 routes |
| S2 | replay, live cell | an unfilled IOC remainder was marked at the touch whatever its size | RWA's pump booked $71.46 on decided $42.34 | the remainder is unwound through the book |
| S3 | replay, landing | "the pool 2 s later" re-read the same Ethereum block or the same 5 s Solana price | Ethereum POND $23.61 -> $7.99; Solana EACC $37.31 -> -$10.06 (4 h) | the swap lands on the first new pool observation |
| S4 | replay, arrival cells | the exchange leg walked the next book like a market order | HTX AUDIO -$270.76 on decided +$296.67 | live-design cells added; arrival cells kept as the exchange-first bound |
| S5 | Solana pricing | the recorder's Solana price is Jupiter's aggregate, not executable | NATIX $100 round trip -187 bps vs -75 bps modelled | per-coin correction; the trigger test replaces the second day |
| S6 | replay, bridge leg | bridge priced at mid +/- 1 bp | VIRTUAL-USDT's half spread was 3.7 bps | walks the recorded bridge book |
| S7 | turnover helper | endless loop | about 3 KuCoin requests/s over budget for minutes | fixed |
| S8 | on-chain tool | Aerodrome Swap topic missing | 0 swaps on a pool with 613 | added |
| S9 | trigger test | always-open routes took most of the quote budget | 12 of 26 target routes tested in the first 26 min | a route quoted 30 times is sampled every 2 min |
| S10 | recorder | no guard around one route's row; batch 2 died at 17:17 UTC with its traceback cut off (a disk warning 35 s earlier; cause unproven) | 5.4 minutes lost; data before intact | a failing route now costs one sample; continuation recorded to 21:00 |

### 3.6 A weakness of this audit's own rule

The standing-gap test needs a gap open in at least 70% of the window. MEXC FET's
three-hour episode was 34% of Sunday's nine hours, so FET counted as profitable on
Sunday ($38.74); on Monday, the episode over, it lost $0.57. The two-day requirement
caught it; a single day would not have.

## 4. Per-route results

Full table, every route that traded, both days: `audit3/final_table.md`
(turnover share, perpetuals, gap test, transfer status, capital and infrastructure
cells). Batch totals under the pre-set rule, live design at $1,000 per bucket, net of
transfers, before token mark-to-market:

| recording | routes PROFITABLE | net | buckets | one route per shared book / pool / Solana coin |
|---|---|---|---|---|
| Sunday 12:10-21:10 UTC (9.0 h) | 47 (16 KuCoin, 31 other exchanges) | $687.60 | $193,000.00 | 39 routes, $591.19 |
| Monday 09:00-21:00 UTC (12.0 h, no Solana) | 35 (10 KuCoin, 25 other exchanges) | $194.89 | $146,000.00 | 29 routes, $185.80 |

The 16 routes that pass on both days (Solana: Sunday's replay plus the trigger test):

| route | Sunday, 9.0 h | Monday, 12.0 h / Solana trigger test | turnover share | perpetual | transfers | assessment |
|---|---|---|---|---|---|---|
| KuCoin AIXBT (Base, via VIRTUAL) | $7.75 | $17.48 | 219% / 1,307% of KuCoin's turnover | 9 venues | open | not credible: more than the whole market traded |
| KuCoin CLANKER (Base, via ETH) | $6.43 | $12.03 | 229% / 243% | 7 venues | open | not credible |
| KuCoin DEUS (Base, via VIRTUAL) | $5.57 | $12.64 | 55% / 78% | none | open | not credible |
| Bybit CLOUD (Solana) | $133.80 (69% in the best 10 min) | trigger: $124.42 over 33 openings, 91% positive | 2.5% | none | Bybit publishes none | unverifiable transfers |
| MEXC FWOG (Solana) | $19.88 (100% in 10 min) | trigger: $15.50 over 43 | 4.3% | none | unknown | unverifiable |
| MEXC OLAS (Ethereum) | $11.16 | $10.19 | 4.6% / 15.6% | none | unknown | unverifiable |
| MEXC TATSU (Ethereum, 5% tax) | $10.06 | $3.90 | 35.9% / 6.0% | none | unknown | unverifiable |
| BingX VINE (Solana) | $9.15 | trigger: $0.91 over 43, 49% positive | 21.2% | none | unknown | unverifiable, marginal |
| MEXC EYE (Solana) | $1.96 | trigger: $60.06 over 127 | 2.7% | MEXC, BingX | unknown | unverifiable |
| Gate CLOUD (Solana) | $37.75 (8 trades) | trigger: $56.05 over 23, 87% positive | 5.3% | none | open | survives |
| KuCoin CARDS (Solana, Raydium) | $13.62 | trigger: $17.72 over 167, 75% positive | 3.9% | none | open | survives (same coin as below) |
| KuCoin CARDS (Solana, Meteora, via SOL) | $2.18 | trigger: $24.01 over 77 | 0.5% | none | open | survives |
| HTX PAYAI (Solana) | $10.62 | trigger: $82.39 over 225 (after the swap: $55.27) | 5.2% | none | open | survives |
| Gate XCX (BSC) | $5.74 | $13.18 (81% in 10 min) | 6.2% / 8.7% | none | open | survives |
| KuCoin COQ (Avalanche, via AVAX) | $2.46 | $9.79 (90% in 10 min) | 4.8% / 7.2% | none | open | survives |
| KuCoin LINGO (Base) | $4.27 | $1.35 | 4.9% / 6.0% | none | open | survives |

Trigger-test sums are over the sampled openings (at most one per route per 20 s, one
per 2 min for routes that stay open), not a day's profit.

The 7 surviving routes: Sunday $76.65 at $1,000 per bucket (263 trades); $39.45 at $500,
$99.70 at $2,000; no refill $82.23; with the engine's own landing times $76.59; half the
fee tier $90.80; co-located (swap in 1 s, order 20 ms after) $94.68; both $109.50. Monday
(the 3 not on Solana): $24.33; with both improvements $29.28. Their token inventory's
value moved between -$266.63 and +$1,897.32 on Sunday and between -$467.50 and +$320.12
on Monday; none can be hedged with a perpetual on 10 venues.

What did not survive, and why: 18 of Sunday's 26 non-Solana winners failed on Monday
(MEXC NOCK $77.66 then -$12.22; KuCoin RWA $32.74 then $2.19 and the gate fails; HTX BONE
$7.20 then -$54.85; POP $2.97 then -$2.57); the Solana routes with the largest paper
profit failed the trigger test (MEXC NATIX -$452.05 over 413 openings, KuCoin NATIX
-$404.93 over 334, MEXC PAYAI -$257.52, HOODX -$77.83 with no opening positive, TOAD,
COINX on two venues, KuCoin MET, ALLINU, VINE on MEXC and OKX); standing gaps were excluded
both days (Sunday: ANTFUN, MAME, SIREN, BLUAI, WKC, CHECK; Monday: ELF, BLUAI, VISTA,
SIREN, WKC, TOWER, BOBA on three venues).

The project's own recordings, re-replayed under the live design at $1,000 per bucket,
net of transfers: POP 09-22 night (12.0 h) $3.62, 09-24 day (11.5 h) $5.74, 09-25
(8.5 h) $1.69; WOD 09-25 (8.6 h) $6.75; HANA fails the gate; AKE and MUBARAK lose in
every cell.

## 5. The 2026-09-25 audit's claims C1-C14

| claim | their verdict | my verdict | my number | evidence |
|---|---|---|---|---|
| C1 real1 $69.68 gross, $39.76 transfers, $29.92 net | confirmed | confirmed | $69.68 / $39.76 / $29.92 | `audit3/review/findings16/f01_f02_real1.out` |
| C2 post-fix drift pessimistic with the right sign | partly | partly | 26 h: charged -$645.23 where the pool moved -$402.39; but Ethereum same-block follow-ups draw 0 and those trades are booked above the market | `audit3/engine_full_analysis.txt` |
| C3 code correct: legs, fees, report | confirmed | confirmed | 400/400 cycles; report reconciles | 3.1 |
| C4a only POP (+WOD) clears all costs | partly | no longer true | POP +$2.97 Sunday, -$2.57 Monday (live design, $1,000/bucket); WOD passes one day ($0.86); others pass both days but are small, bursty or unverifiable | section 4 |
| C4b POP $32-39 a day on $4,000 | partly (lower) | not confirmed: much lower | $1.69-$5.74 per 8.5-12 h window under the live design; engine's rule $8.08-$16.13 | `audit3/replay/results/live_*.json` |
| C4c replay 56-77% of POP turnover | partly | order of magnitude confirmed | 19.5-41% (engine cell) | `audit3/phase3/turnover_shares_hist.txt` |
| C4d POP cannot be hedged | confirmed | confirmed | no perpetual on 10 venues | `audit3/phase3/hedge_check.py` |
| C5 naive memory inflates POP | partly | confirmed, about 2x | 1.9-2.3x under the engine's rules | `audit3/replay/results/hist_table.txt` |
| C6 AKE/MUBARAK lose; HANA/UB fail | confirmed | confirmed | AKE -$2.11, MUBARAK -$5.21 (night, engine cell) | `hist_table.txt`, `live_*.json` |
| C7 infrastructure would not help | confirmed as far as measurable | confirmed | co-location, builder landing and half the fee tier add 20-43% to the 7 surviving routes ($109.50 Sunday, $29.28 Monday) | section 4 |
| C8 BSC gas about $0.0057 | confirmed | confirmed | $0.0058 | `fees_gas_clock.txt` |
| C9 inventory-free POP fails | not re-tested | not re-tested | -- | -- |
| C10 8-exchange scan about $30-41 a day | partly | not a profit figure | the project's analyser on this audit's 24 h scan: clean episodes $251.37 net of transfers ($98.36 with all legs priced); replayed, winners do not repeat (8 of 26 from Sunday to Monday) | `audit3/venues_full_projanalysis.txt`, section 4 |
| C11 funding carry 1.6-2.1% APR | confirmed | confirmed | Bybit 2.25% equal-weight gross over 179 days | `audit3/phase3/funding_carry.txt` |
| C12 CEX-CEX about $0 | partly | not re-tested | -- | -- |
| C13 market making / LP lose | confirmed as measured | maker-fee part confirmed | maker = taker on 840 of 840 KuCoin USDT markets | `fees_gas_clock.txt` |
| C14 live path unarmed | partly verified | confirmed | no broadcast payload unarmed; 521 live tests pass; if ever armed: KuCoin order endpoints unverified, placeholder credentials in `live_once`, stale hedge price | `audit3/review/live/live_safety.md` |

## 6. What remains unknown

- Whether a displayed order fills for an outside taker sent 0.3-2.3 s after it is seen,
  and at what queue position. Only a real order shows it.
- Whether a Jupiter quote is what a swap gets when it lands a second or two later; the
  trigger test prices the quote, not an execution.
- Deposit and withdrawal status on MEXC, Bybit, BingX and OKX: only readable with the
  operator's read-only keys (MEXC `GET /api/v3/capital/config/getall`). Six of the 16
  two-day routes hinge on it.
- Real deposit credit and withdrawal times (assumed 600-900 s).
- Two days only (Sunday and Monday); the churn suggests more days would thin the list
  further, but that is not measured.
- The root cause of the batch-2 recorder crash (its traceback was cut off).

## 7. Recommendation

1. Do not run this as a business. The project's own conclusion of 2026-09-25 (stop)
   stands, with lower numbers than it gave: what survives is tens of dollars a day in
   total, in bursts, on about $30,000 of unhedgeable meme-coin inventory whose value moves
   by hundreds of dollars a day.
2. Before any simulation is used again to decide anything, fix A1 (decide on websocket
   books), A8 (simulate the live design's order: swap, then a bounded IOC), A2 (scale the
   drift draw) and A9 (a closability test: standing gaps, transfer status, cross-venue
   agreement). Keep the replay's corrections S1-S6 in any successor tool.
3. If certainty about the small remainder is wanted: a week of read-only observation of
   the 7 surviving routes. `arbsim/live/shadow.py` (router `getAmountsOut` and KuCoin's
   book, nothing signed) covers the two KuCoin EVM routes (COQ, LINGO); the Solana and
   Gate/HTX routes need this audit's trigger test (`audit3/replay/jupiter_triggered.py`)
   or a new tool, since the live path is KuCoin-only. Then, only with the operator's
   explicit authorisation and keys, the $10-50 plumbing test in `docs/live-runbook.md`.
   Read-only MEXC and Bybit keys would settle the six transfer-unknown routes.
4. Have this audit checked by an independent auditor: the prompt is
   `audit3/AUDITOR_PROMPT.md`.

## How to check this audit

```
git diff --stat main -- arbsim scripts tests config.yaml     # empty: the system is unchanged
python -m pytest                                            # 1,720 passed
python -m arbsim selftest                                   # all 8 check groups pass
python -m pytest audit3/replay -q -o addopts=""             # the replay's own 20 tests
python audit3/replay/run_replay.py --file out/taker_reality_pop_day2.jsonl --out x.json \
    --cells engine,a2_S,a2_P,a2_none,live_ioc,live_ioc_inv1000 --gas 0.0057 --fees audit3/replay/withdraw_fees.json
python audit3/replay/run_batch.py audit3/recordings/b1 --out b1.json --workers 6 \
    --jupiter-excess audit3/replay/results/jupiter_excess.json          # about 17 minutes
python audit3/replay/run_batch.py "audit3/recordings/b2,audit3/recordings/b2b" --out b2.json --workers 6 \
    --jupiter-excess audit3/replay/results/jupiter_excess.json          # about 21 minutes
python audit3/replay/analyse_triggered.py audit3/replay/results/jupiter_triggered.jsonl --results b1.json
python audit3/final_table.py b1.json b2.json --triggered audit3/replay/results/triggered_summary.json --turnover --hedge
```

Running notes, with every intermediate figure and decision in the order it was made:
`audit3/NOTES.md`.
