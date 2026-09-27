# Draft sections (to be merged into docs/independent-audit-2026-09-26.md; PENDING = needs final data)

## 3. Correctness findings

### 3.1 Verified correct, by running code

| mechanism | how it was checked | result | evidence |
|---|---|---|---|
| all four taker cycles, every leg once | engine `execute_taker_cycle` against an independent implementation (`audit3/replay/replay3.price_cycle`, written from the paper's Eq. 32-43) on 400 random cycles: two-point and triangular, both directions, random pools, books, fee classes, gas, notionals | agree to 1 ppm of notional (the only residue is the engine's bisection for the bridge repurchase, 5e-9 relative) | `audit3/phase1/test_cycles_differential.py` |
| exchange fee by symbol class, KCS discount | allTickers read 2026-09-26: `takerFeeRate` x `takerCoefficient` for every market the engine simulates, against the fee the engine adopted | 0 of 91 route markets differ; 840 USDT markets are 367 / 220 / 253 in classes 1 / 2 / 3; maker = taker on all 840; the engine charges x 0.8 | `audit3/phase1/fees_gas_clock.txt` |
| pool fee | declared fee read from chain for every V3 pool (85 routes); V2 fees are protocol constants (Pancake 25 bps, Uniswap 30 bps) | correct; the 50 "assumed" fees are V2 constants and the unreadable V4/Curve pools | discovery log, `audit3/phase1/router_depth.txt` |
| pool depth against the router | engine model (half the feed TVL each side at the chain price) against PancakeSwap QuoterV2 0xB048..., slot0 and every quote in one block (Multicall3), 35 BSC V3 routes, $10-$1,000 both ways | within +/-4 bps at <= $300 on 33 of 35; BR -20 bps at its $50 cap and BLUAI -21 bps at its $25 cap (inside the engine's 25 bps tolerance); the model is conservative at large sizes on most pools (ASTER +58 bps at $1,000) | `audit3/phase1/router_depth.txt` (sequential reads showed +-27 bps on POP: the pool moved between calls, `router_depth_sequential.txt`) |
| gas from the chain | eth_gasPrice x 150k x native mid, 2026-09-26 ~10:15 UTC | BSC 0.05 gwei, $0.0058 a swap; Ethereum $0.026; Base $0.0024; Arbitrum $0.0081 -- what the engine reads | `audit3/phase1/fees_gas_clock.txt` |
| withdrawal fees | KuCoin /api/v3/currencies against the per-route fee the engine uses | 0 mismatches (POP 700 POP, min 1,400; WOD 90; Q 28; FLOKI 11,000; USDT BEP20 $1) | NOTES |
| report gross / transfers / net | report.json and report.txt against trades.jsonl at each hourly checkpoint | gross = sum of trades; net = gross - transfers; all three printed side by side (PENDING: final) | `audit3/engine_full/report.json` |
| drift conditioning | code: the sample opens only when the chain-confirmed candidate is marketable, closes at the next chain read | correct; magnitude problems below (A2) | `arbsim/sim/drift.py`, `bot.py:1118-1136` |
| look-ahead | the engine decides only on data fetched in the tick | none; the problem is the opposite -- staleness (A1) | `audit3/analyse_engine.py` |
| live path | read-only review, 521 live tests, offline reproductions | unarmed code produces 0 broadcast payloads and 0 order requests; arming needs two objects built armed | `audit3/review/live/live_safety.md` |

### 3.2 New findings of this audit

| # | severity | direction | where | finding | dollar effect | reproduction |
|---|---|---|---|---|---|---|
| A1 | high | overstates | `arbsim/sim/engine.py:598-610` (books fetched by REST at the start of the tick), `bot.py` (priced as fetched) | the exchange leg is priced on a book that is a median 2.4 s old at the decision (p90 3.8 s, clock-corrected) when every flagged route is priced (~45 books a tick at 9/s); the levels the engine takes are gone 0.3 s after the decision on most booked trades | 26 h engine run: re-pricing the 708 booked trades on the book fetched 0.3 s after the decision moves them by -$34.30 (decided $483.31); taken levels still at their price 0.3 s later on 44% of the notional. Replay: POP 09-25 $9.36 at the decision book vs -$1.40 deciding on a 2.4 s-old book and filling on arrival (`rest_engine`) | `audit3/run_engine.py` shadow checks, `audit3/analyse_engine.py`; replay cells `arrive`, `rest_engine` |
| A2 | medium | both | `arbsim/sim/drift.py:381-388` | below 8 own follow-ups the draw is the most adverse one, never scaled down: Q was charged 658 bps on every trade (booked -$23.86 on 6 trades decided +$4.30; the market delivered -$3.30); on Ethereum a follow-up in the same block draws 0 (finding 3: ATH booked +$0.62, market -$0.37) | 26 h: the drift model charged -$645.23 on the 708 booked trades where the pool's actual move at +2 s was -$402.39 (-$498.55 with the book at +0.3 s): the model over-charges by $147-$243 over the run, most on Q (-$260.44 vs -$205.53), QNT (-$173.71 vs -$91.89), ATH, MUBARAK, LDO, TRAC | shadow checks |
| A3 | medium | overstates (scanner) | `scripts/scan_venues.py` evaluate/confirm path | a route whose router quote fails is booked open on the spot price with half-TVL depth: ROBO/Ethereum open and clean on 6 venues in every sample ($11.46 per $1,000 on KuCoin) though a sell into the pool returns 0 USDC (no liquidity below the tick) | 8 of 97 open routes in the first hour rested on unquoted prices; in the full 24 h scan the project's own analyser counts 48 route-directions as 'looked open but not executably priced' (ROBO on 6 venues: $3.76-$8.99 median best net as written) -- the analyser catches them, the scanner's open flag does not | `audit3/phase1/robo_phantom.py` |
| A4 | low-medium | understates (scanner) | `scripts/scan_venues.py --sizes` default 100,300,1000 | routes profitable only at $10-$50 (the POP type) never show open; the 2026-09-24/25 scans used the default | in this audit's partial scan 1,216 of 4,094 open rows (30%) were open only below $100; 121 of 227 open routes had such a sample; over the full 24 h the project's analyser gives clean episodes $251.37 net of transfers with sizes from $10 (C10's $30-41 a day used the default sizes) | `audit3/venues_full.jsonl` vs `venues_full_pre.jsonl` |
| A5 | low | coverage | engine confirmation | 32 of 136 routes (24 tokens: Uniswap V4 and Curve pools on Ethereum) can never be read on chain and are never priced; a third of flagged route-ticks are dropped for it | 334,036 of 1,024,329 flagged route-ticks over 26 h; this audit's recorder reads 29 of the 30 V4 routes through StateView (batch 2) | `audit3/analyse_engine.py` |
| A6 | info | coverage | 30 bps target margin | many routes show a small positive net edge at the touch below the margin (FLOKI 65% of ticks at ~8 bps on $100); a design choice, measured by the replay's `margin_10` cell | PENDING | `audit_ticks.jsonl` net_pos |
| A8 | high | overstates | `arbsim/sim/bot.py` / `execution.py` (both legs settle at the decision) vs `arbsim/live/cycle.py` (swap first, then one IOC limit at the decided price +/- 25 bps once the swap has landed; a partial fill halts the bot) | the simulator books the exchange leg on the decision book; the project's own live design sends it about 2.3 s later, after the swap, bounded at 25 bps: the levels a POP cycle takes are mostly gone by then | POP 09-24 day (11.5 h): decided $25.35, engine-rule delivered $22.26, live design $11.34 (25 of 128 cycles halt); POP 09-25 $9.88 / $9.36 / $3.36; WOD 09-25 $13.06 / $11.39 / $6.75; at $1,000 per bucket net of transfers POP makes $1.69-$5.74 per recorded window | replay cells `live_ioc*` (`audit3/replay/results/live_*.json`) |
| A9 | medium | overstates (method) | the project's pass rule (CLAUDE.md "Decision rule, per route") | it measures whether latency eats the edge, not whether the gap can be closed at all: a gap held open by suspended transfers, a tax or a different asset also survives 2 s and passes (see 3.6) | batch 1: MEXC ANTFUN 454 trades, $2,074 decided in 3.2 h; MEXC FET $460; Gate LUCIC $1,272 (untaxed replay) | `audit3/replay/forensics.py`, `cross_venue_now.py` |
| A7 | info | measurement | project tools | KuCoin's clock ran 0.66 s ahead of this machine; any book age computed as local time minus KuCoin's timestamp carries the machine's offset (the project's block file shows negative ages) | -- | `audit3/phase1/fees_gas_clock.txt` |

### 3.3 The 2026-09-25 audit's 16 findings (re-checked; full table in `audit3/review/findings16/findings.md`)

All 16 reproduce on the unchanged code. Corrections: F2's line citation; F5's dollars (token mark-to-market +$263.93 in real1, not +$201.41, plus -$10.07 of bridge); F6's dollars ($0.25/$0.48 are the charges; dropping reconciliation would add up to $47.42 of cost to their 2-hour run); F13's direction (ignoring a fee overstates profit); F14's evidence (`runs/full24` does not reconcile: 682 vs 648 trades, from a killed run).

### 3.4 New code defects from the review (N1-N12, `audit3/review/findings16/findings.md`)

N1 (medium): the depth audit prices Uniswap-V3 forks through Uniswap's quoter, which quotes Uniswap's own pool (LINK SushiSwap V3 "verified" to $1,000 from Uniswap's pool). N2 (medium): one transient RPC failure marks a pool unreadable for the whole run. N3 (low-medium): Solidly stable pools priced as x*y=k ($9.70 phantom on $250 in the reproduction). N4-N12 low/info (liquid-staking bridges, report labels, capacity column, feed-based ranking -- ETHFI ranked #2 with 0 trades in this run's first report --, fallback gas table, stablecoin par).

### 3.5 Corrections to this audit's own tools (caught before any result was reported)

| # | tool | defect | effect when caught | fix |
|---|---|---|---|---|
| S1 | replay (`replay3.py`) | token transfer taxes ignored (the scanner charges them; the engine drops taxed tokens) | Gate LUCIC (GoPlus 4.5%/4.5%) booked $1,271.71 decided in 3.2 h; 14 batch-1 routes taxed (0.3%-10%) | a sell tax shrinks the tokens reaching the pool, a buy tax the tokens received; the tax enters the decision threshold; readings for all 920 routes (`candidates/tax_lookup.py`: GoPlus, then the engine's getter probe) |
| S2 | replay, live-design cell | an unfilled IOC remainder was marked at the touch whatever its size | RWA's pump booked $71.46 on decided $42.34 | the remainder is an immediate unwind walking the rest of the book |
| S3 | replay, landing | "the pool 2 s later" re-read the same Ethereum block (12 s) or the same 5 s Solana aggregate price, so delivered = decided by construction there | Ethereum POND delivered $23.61 -> $7.99; MEXC PHA $20.70 -> -$14.29; Solana EACC $37.31 -> -$10.06 (4 h) | the swap lands on the first new pool observation at or after decision + latency (a later block; a price observed after the landing time) |
| S4 | replay, arrival cells | the exchange leg walked the next book for the whole notional (a market order); the live design sends one IOC limit at the decided price +/- 25 bps after the swap | HTX AUDIO (median spread 449 bps, tick 52 bps) arrival -$270.76 on decided +$296.67 | new cells `live_ioc*` model the live design (swap first, IOC, a partial fill halts the bot); arrival cells kept as the CEX-first bound |
| S5 | Solana pricing (recorder + replay) | the recorder prices a Solana pool at Jupiter's aggregate USD price (5 s cache) with a synthetic half-TVL pool; executable quotes sit far from it | NATIX $100 round trip -187 bps vs -75 bps modelled; executable buy +237 bps / sell +45 bps against the aggregate price at the same second | measured per-mint excess charged per leg (`jupiter_match.py`); a triggered executable-quote test replaces the batch-2 replay for Solana routes (`jupiter_triggered.py`) |
| S6 | turnover helper | infinite loop on a fractional end time | about 3 KuCoin requests/s above the budget for a few minutes | fixed (`end_i = int(end) + 1`) |
| S7 | on-chain tool | Aerodrome/Velodrome Swap topic missing | 0 swaps reported on a pool with 613 | topic added |

### 3.6 What the project's pass rule cannot see

The rule (>= 10 trades, delivered >= half of decided, >= 30% of the taken notional still there 6 s later) measures whether latency eats the edge. A gap that nobody can close -- transfers suspended, a different asset under the ticker, a tax -- also survives 2 s, so it passes: in batch 1's first hours MEXC ANTFUN passed with 454 trades and $2,074 decided in 3.2 h; MEXC FET (a large cap) passed with $460 while MEXC's FET traded 3-7% above OKX's for three hours and snapped back at ~15:00 UTC. The engine re-reads KuCoin's transfer status; for other venues the rule needs a closability test: this audit adds a standing-gap test (one side open in >= 70% of samples with an unbroken stretch >= 60 min) and a cross-venue check on the same contract.

## 5. Claims C1-C14 (PENDING numbers marked)

| claim | their verdict | my verdict | their number | my number | evidence |
|---|---|---|---|---|---|
| C1 real1 $69.68 gross, $39.76 transfers, $29.92 net | confirmed | confirmed | as stated | $69.678 / $39.76 / $29.92 | `audit3/review/findings16/f01_f02_real1.out` |
| C2 post-fix drift pessimistic with the right sign | partly | partly: pessimistic on the whole, not everywhere | | 26 h, 708 booked trades: drift charged -$645.23 where the pool's move at +2 s was -$402.39 (over-charge $147-$243); but on Ethereum a follow-up read in the same block draws 0, so those trades are booked above the market (ATH booked +$0.62, market -$0.37) | `audit3/engine_full_analysis.txt` |
| C3 code correct, legs, fees, report | confirmed | confirmed | | differential test 400/400; report reconciles | 3.1 |
| C4a only POP (+WOD) clears all costs | partly | PENDING | | | recordings |
| C4b POP $32-39 a day on $4,000 | partly (lower) | not confirmed: lower again | $38.59 / $33.58 / $32.40 | at $1,000 per bucket ($4,000), net of transfers, per recorded window: engine's rule $10.43 (night, 12.0 h) / $16.13 (day 2, 11.5 h) / $8.08 (09-25, 8.5 h); under the project's own live design (swap first, IOC hedge) $3.62 / $5.74 / $1.69 | `audit3/replay/results/live_*.json`, `hist_table.txt` |
| C4c replay 56-77% of POP turnover | partly | confirmed order of magnitude | 53/34/28/23% | 33% night, 41% day 2, 19.5% 09-25 (engine cell); 27-57% at 1 s | `audit3/phase3/turnover_shares_hist.txt` |
| C4d POP cannot be hedged | confirmed | confirmed | 0 of 6,817 | 0 of 6,812 perpetuals on 10 venues (also WOD, PAAL) | `audit3/phase3/hedge_check.py` |
| C5 naive memory inflates POP | partly 2.4-4x | confirmed, ~2x under engine rules | 2.4-4.0x | 1.9x (day 2), 2.3x (night), 2.0x (09-25) with impact and repeat guard on | `hist_table.txt` |
| C6 AKE/MUBARAK lose; HANA/UB fail | confirmed | confirmed | | AKE -$2.11 / MUBARAK -$5.21 night (engine cell), -$18.57 / -$54.42 at 1 s; HANA 8 trades; UB 0 | `hist_table.txt` |
| C7 infrastructure would not help | confirmed as far as measurable | PENDING (batch results) | | POP under the live design at $1,000 per bucket: co-located (swap in 1 s, hedge 20 ms after) $9.47 / $7.89 / $0.55 per window; co-located with fees halved $8.76 / $15.64 / $1.04 | `live_*.json`; batch cells `tokyo_live*`, `*_fee_half` |
| C8 BSC gas ~$0.0057 | confirmed | confirmed | $0.0057 | $0.0058 (0.05 gwei, BNB $771.73) | `fees_gas_clock.txt` |
| C9 inventory-free POP fails | not re-tested | not re-tested | | deposit route: 15 confirmations to credit; 700 POP withdrawal fee | KuCoin currencies |
| C10 8-exchange scan ~$30-41 a day | partly | not a profit figure; the ceiling is higher with small sizes and falls apart on replay | $30-41 a day | the project's own analyser on this audit's 24 h scan (sizes $10-$1,000): clean episodes $251.37 net of transfers, $98.36 with all legs priced (-$55.04 if every episode is taken); the analyser calls it a ceiling. The recorded replays of the open routes (section 4) PENDING | `audit3/venues_full_projanalysis.txt` |
| C11 funding carry 1.6-2.1% APR | confirmed | confirmed | 2.45% (Binance) / 2.24% (Bybit) gross | Bybit 2.25% equal-weight gross (BTC 2.88, ETH 2.59, SOL 1.29) over 179 days | `audit3/phase3/funding_carry.txt` |
| C12 CEX-CEX ~$0 | partly | not re-tested | | | |
| C13 market making / LP lose | confirmed as measured | maker fee part confirmed | | maker = taker on 840 of 840 KuCoin USDT markets | `fees_gas_clock.txt` |
| C14 live path unarmed | partly verified | confirmed, plus armed-path review | | 0 broadcast payloads unarmed; 521 live tests pass; if armed: KuCoin order endpoints unverified (high), placeholder credentials in live_once (medium), stale hedge price (medium) | `audit3/review/live/live_safety.md` |

## 6. What remains unknown (draft)

- Whether a displayed KuCoin order fills for an outside taker sent ~0.2 s after it is seen (from this machine the round trip to KuCoin is 0.42 s). The event-log replays measure how often the level is still displayed at +0.2 s; only a real order shows whether it fills and at what queue position.
- KuCoin's real deposit credit time and withdrawal latency (assumed 600-900 s; BSC deposits need 15 confirmations to be credited).
- MEXC transfer status and token identity (needs a read-only key: /api/v3/capital/config/getall gives per-network deposit/withdraw flags, fees and contract addresses).
- Solana pools at 1 s (needs a Jupiter key or per-AMM account parsing); recorded here at 5 s from Jupiter's aggregate price only.
- Weekend vs weekday: the engine run and first batch are Saturday-Sunday.

## 2. Coverage (draft; recording numbers PENDING)

| stage | what | count | evidence |
|---|---|---|---|
| exchange universe | KuCoin markets / USDT markets, 2026-09-26 | 996 / 840 | engine discovery log |
| engine discovery (shipped filters, EVM chains) | token candidates, tokens with pools, pools accepted, routes (two-point / triangular) | 224, 94, 232, 136 (50 / 86) over 91 tokens | `audit3/engine_full/report.txt` |
| all chains, shipped filters | routes; on chains without an RPC reader | 210; 71 (Solana 63, Sui 5, Tron 2, zkSync 1) | `audit3/discover_allchains/routes.json` |
| floors halved (EVM) | routes; only with halved floors | 202; 65 | `audit3/discover_halved/routes.json` |
| engine run | 26.00 h, 14,905 ticks, cap raised to 1,000 | every flagged route priced each tick; 1,024,329 flagged route-ticks on 131 routes, 690,261 priced, 334,036 dropped because the pool can never be read (32 Uniswap V4 / Curve routes), 32 unconfirmed | `audit3/engine_full_analysis.txt` |
| engine: positive net edge at the touch | route-directions / routes | 143 / 82 | same |
| engine: trades | routes / trades | 37 / 708 | `audit3/engine_full/trades.jsonl` |
| venue scan | 8 exchanges x 5 chains, 24.00 h, 1,326 samples (0 lost), sizes $10-$1,000 | 2,567 route-directions screened, 1,098 ever open (354 clean) | `audit3/venues_full_analysis.txt` |
| recorded at 1 s, batch 1 | 2026-09-27 12:10-21:10 UTC (Sunday) | 920 routes: 103 engine universe, 54 halved floors, 63 KuCoin Solana, 700 scan candidates (all venues by public websocket; KuCoin book changes and trade prints logged) | `audit3/recordings/b1` |
| recorded at 1 s, batch 2 | 2026-09-28 (Monday) PENDING | batch 1 + 29 Uniswap V4 routes (StateView) + halved-scan candidates | `audit3/recordings/b2` |
| not recorded | why | ROBO x6 (one-sided pool), IMX/HTX, RLC/KuCoin, DEP/MEXC (router short at $10), 2 MEXC tokens with non-ASCII ids, SKY/WBTC V4 (no pool record), Curve pools (6 engine routes), Sui/Tron/zkSync (8 KuCoin routes) | `audit3/candidates/` |
