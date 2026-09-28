# audit3 working notes (independent audit 2026-09-26) -- facts established, with evidence paths

## Setup
- Branch independent-audit-2 from independent-audit (= main + 2026-09-25 audit files; arbsim/, scripts/,
  tests/, config.yaml byte-identical to main). Checking out main would have deleted 149 tracked audit2 files.
- Clock: KuCoin 0.659 s ahead of this machine, RTT 0.42 s (audit3/phase1/fees_gas_clock.txt).
- Rate budget: engine KuCoin 9/s (audit3/config_engine.yaml), scan KuCoin 3/s (audit3/run_scan.py),
  DexScreener 2.5 + 1.5. Recorder uses KuCoin websocket (no REST).

## Long runs
- Engine: audit3/engine_full (started 2026-09-26 10:04:32 UTC, --duration 93600, --max-evaluations 1000,
  --evm-only, hourly checkpoint) via audit3/run_engine.py (observation-only wrappers: audit_ticks.jsonl,
  audit_cycles.jsonl, audit_verify.jsonl [shadow check +0/+1/+2/+6 s], routes_at_start.jsonl, net_pos probe).
  Earlier partial runs: audit3/engine_pre (15 min, valid shadow checks; +2 s pool reads delayed to ~6 s).
- Scan: audit3/venues_full.jsonl (started 10:05:06 UTC, 24 h, all venues/chains, --fee-discount,
  --sizes 10,25,50,100,300,1000). Partial first 30 min in audit3/venues_full_pre.jsonl (default sizes).
- Halved-floor scan: starts automatically when the main scan exits (audit3/start_halved_scan.ps1,
  waiter PID 32988) -> audit3/venues_halved.jsonl, 12 h, --min-volume 10000 --min-liquidity 25000.

## Phase 0
- pytest 1,720 passed (74 s); selftest 8/8 groups (audit3/pytest_baseline.txt, selftest_baseline.txt).
- Raw files all parse; windows as claimed (audit3/phase0_rawfiles.txt).
- Discovery 2026-09-26 09:47 UTC (EVM only): 996 markets, 840 USDT, 431 low vol, 181 no contract,
  224 candidates, 93-94 tokens with pools, 2,311 pools seen, 229 accepted, 135 routes (49 2pt/86 tri)
  over 90 tokens; tax drop GIGGLE; depth 93 verified/3 capped (BR $50, BLUAI $25, AIXBT $500)/1 dropped
  (SUSHI)/37 unquotable; 133-136 simulated.
- All chains (shipped floors): 210 routes/134 tokens; 71 on chains without an RPC reader (Solana 63,
  Sui 5, Tron 2, zkSync 1) (audit3/discover_allchains/routes.json).

## Phase 1 established
- 4 taker cycles: engine vs independent implementation agree to 1 ppm over 400 random cases
  (audit3/phase1/test_cycles_differential.py).
- Fees: 0 of 91 route markets differ from ticker class; 840 USDT markets 367/220/253 class 1/2/3;
  maker == taker on all (fees_gas_clock.txt).
- Gas (09-26 ~10:15 UTC): BSC 0.05 gwei $0.0058/swap; ETH $0.026; Base $0.0024; Arb $0.008.
- Depth vs PancakeSwap QuoterV2, same block (audit3/phase1/router_depth.txt): 33/35 BSC V3 routes within
  +-4 bps at <= $300; BR -20 bps at its $50 cap, BLUAI -21 bps at its $25 cap (inside the 25 bps
  tolerance -> overstates up to ~20 bps there); model conservative at large sizes on many pools.
  Sequential (non-same-block) reads showed +-27 bps on POP = pool moving between calls
  (router_depth_sequential.txt).
- Withdrawal fees: 0 mismatches vs KuCoin currencies (POP 700/min 1400, WOD 90, Q 28, FLOKI 11000,
  USDT BEP20 $1, USDT ERC20 5.5 + 0.2% rate). BSC deposits credited after 15 blocks (~7 s) vs assumed 120 s.
- Engine book age at decision: median 2.43 s, p90 3.79 s (clock-corrected) with ~45 books/tick at 9/s.
- Shadow checks (first hour): Q booked -$12.03 on 2 trades decided +$1.13 because drift drew -658 bps
  (most adverse of <8 own follow-ups); market at +2 s delivered -$0.66. ATH (engine_pre): drift 0 on an
  Ethereum route (finding 3) booked +$0.62, market -$0.37.
- ROBO phantom (audit3/phase1/robo_phantom.py/.out): scanner "open"/"clean" on 6 venues every sample;
  selling into the pool returns 0 USDC (no liquidity below the tick). 8 of 97 open routes in the first
  hour rested on unquoted spot prices (6 ROBO, MEXC SPELL, VISTA).
- Scanner default sizes (100/300/1000) hide $10-$50 opportunities (POP-type); my scan adds 10/25/50.
- MEXC transfer status: /api/v3/capital/config/getall needs a key; web endpoints blocked. MEXC identity is
  by symbol + pool (not contract).
- Live path (audit3/review/live/live_safety.md): unarmed code cannot broadcast/order; low-severity gaps.
- 16 prior findings (audit3/review/findings16/findings.md): all reproduce; F5/F6/F14 $ wrong; new N1
  (depth audit quotes Uniswap's pool for V3 forks), N2 (one transient RPC failure = unreadable forever),
  N3 (Solidly stable priced as CPMM), N4-N12 low/info. F13 direction: ignoring a fee overstates profit.

## Phase 2/3 tools
- Replay: audit3/replay/replay3.py (+test_replay3.py, 9 tests), run_replay.py (cells), table.py.
  Cross-check vs audit2 (their rules: a2m_* cells): POP day2 -11%, POP 09-25 -3%, WOD 09-25 -18%,
  HANA +6%; no-impact S cell +4%. Engine-faithful cell adds the 5 bps repeat guard + follow-up rule.
- Historical (engine cell, $0.0057 gas): POP night 31 tr $12.81 / day2 127 tr $22.26 / 09-25 43 tr $9.36;
  WOD 09-25 56 tr $11.39; HANA 8 tr $3.39 (fail); AKE, MUBARAK lose (audit3/replay/results/hist_table.txt).
- Recorder: audit3/recorder/record.py (KuCoin ws depth50, REST via scan_venues parsers, Multicall3 pools),
  make_specs.py; 90 s test OK (audit3/recordings/test_90s.jsonl).
- Hedge: audit3/phase3/hedge_check.py -- POP, WOD, PAAL no perp anywhere; FLOKI, Q, ROBO, HANA, UB, AKE, ZAMA
  perps on 6-10 venues.
- Turnover: audit3/phase3/turnover.py (KuCoin 1-min candles). POP 09-25 window $9,297; WOD $40,385.
- Participation budget (10% of min(cex vol, pool vol)): POP ~$255/h, WOD $733/h.

## Added 2026-09-26 ~11:15 UTC
- Checkpoint 1 (11:06 UTC, 581 cycles): report.json gross -$17.405 = sum of 16 trades in trades.jsonl;
  travel $0.0713; net -$17.4763 = gross - travel; report.txt prints gross/transfers/net side by side.
  Suitability ranking uses feed metrics (N7): ETHFI #2 with 0 trades, "SUST$/HR $2.78".
- Arrival fills (replay cells arrive / rest_engine): POP 09-25 engine $9.36 -> arrive $2.80 -> REST-lag
  engine -$1.40 (decided $14.42); POP day2 $22.26 -> $15.10 -> $12.85; POP night $12.81 -> $12.46 -> $10.02;
  WOD 09-25 $11.39 -> $8.30 -> $4.54 (audit3/replay/results/arr_*.json). 1-s rows make "arrival" = next
  second (harsher than 0.2 s); the recorder's --events log gives exact 0.2 s arrival on new recordings.
- Turnover share (audit3/phase3/turnover_shares_hist.txt): POP 33% (night), 41% (day2), 19.5% (09-25) of
  KuCoin POP turnover at the engine cell (27-57% at 1 s); WOD 7.7%; HANA 1.3%; AIOZ 0.6%; AKE/MUBARAK 0.1%.
- Incident: my turnover helper looped on a fractional end time for a few minutes (~3 extra KuCoin
  req/s over the 12/s budget); fixed (int bound) and re-run.
- Candidate selection after ~50 min: engine 32 routes; scan 137 routes to record (MEXC 68, Gate 21,
  BingX 14, KuCoin 12, Bybit 9, HTX 7, OKX 6) + 36 blind spots (Solana etc.).
- Recorder: REST polling decoupled (1 Hz rows; REST book ~0.9 s old at sample); per-venue rates
  (--rest-rates); depth_check.py (engine rule, factory check vs N1) drops ROBO as one-sided.

## Recording plan (prepared Sat 11:40 UTC)
- Engine universe: audit3/candidates/specs_engine.json (103 KuCoin EVM routes; 32 engine routes blocked =
  Uniswap V4/Curve pools the engine can never read). Depth audit (audit3/recorder/depth_check.py):
  74 verified, 5 capped (BR $50, BLUAI $25, CHIP/BRETT/AIXBT $300), 23 V2, 1 no quoter (LINK Sushi V3, N1).
- Halved floors: audit3/candidates/specs_halved.json (55 routes; 24 verified, 3 capped, 28 V2).
- Solana (blind spot): audit3/candidates/specs_solana.json (63 routes / 34 tokens), Jupiter lite price v3
  every 5 s (cached 5 s at the edge), mint = KuCoin-published contract; triangular ones recorded in USD with
  the bridge taker fee added to the pool fee.
- Scan candidates: after the scan ends (Sun 10:05 UTC): select_candidates.py -> make_specs --scan-routes ->
  depth_check -> plan_batches (rates mexc 25, gate/bybit/okx/bitget 15, htx 10, bingx 8).
- Batch 1: Sun ~12:10 -> ~21:10 UTC (after the engine ends ~12:07); batches 2-3 Mon 09:00-15:00, 15:00-21:00.
  Command: venv/Scripts/python.exe audit3/recorder/record.py --specs <batch.json> --duration <s>
           --output audit3/recordings/b<n> --events --rest-rates '{...}'
- Before batch 1: 60 s scale test with all specs (not while the engine runs, rule 5).

## Sat ~11:45 UTC interim
- Engine, first ~1.7 h, 20 booked trades: decided +$16.37; engine drift charged -$35.98 (booked -$19.61);
  market: pool move at +2 s -$18.08, book change at +0.3 s -$3.60, both -$20.81 (market outcome -$4.44).
  Drift model ~2x the pool's real move (Q); Ethereum routes charged 0 drift where the market took $0.30-$1.27.
- A4: in the partial scan 1,216 of 4,094 open rows (30%) were open only below $100; 121 of 227 open routes
  had such a sample -- invisible at the default sizes 100/300/1000 used by the earlier scans.
- Draft report sections: audit3/draft_sections.md.

## Engine run final (2026-09-26 10:06 -> 09-27 12:06 UTC, 26.00 h, 14,905 ticks) -- audit3/engine_full_analysis.txt
- Report: 708 trades on 37 routes, gross -$161.92, transfers -$35.26, net -$197.18 (report.txt/json reconcile).
- Flagged route-ticks 1,024,329 over 131 routes (median 68/tick); evaluated 690,261; dropped 334,068 (all but
  32 = 'blocked': 32 Uniswap V4/Curve routes never readable); 5 routes never flagged. Tick median 6.11 s.
- Positive net edge at the touch: 143 route-directions on 82 routes.
- Book age at decision median 1.74 s, p90 3.33 s (clock-corrected). Taken levels still at price +0.3 s 44%, +1 s 40%.
- Shadow (708 booked): decided +$483.31; engine booked -$161.92; real order (book +0.3 s, pool +2 s) +$46.62;
  pool +6 s instead: -$22.44. Ethereum routes +$97.57 (+2 s) -> +$4.40 (+6 s); non-Ethereum -$50.94 (+2 s).
  Per-chain landing (BSC/Arb +2 s, Ethereum +6 s, generous): about -$47 over 26 h before transfers.
  Positive at +6 s: POP +$21.72 (138 tr), ANYONE +$12.00 (30), PAAL +$9.22 (38), ACN +$4.71 (8), FLOKI-eth +$2.00.
  Losers: Q -$31.97..-$56.10 (109), SOON -$11.1 (18), QNT -$20.62 at +6 s (200 trades; +$33.18 at +2 s).
- Declined by guard (market +2 s, not additive): below floor 1,247 cyc dec $79.95 mkt $55.44; implausible outcome 96
  dec $146.67 mkt $88.92; no own follow-up 19 dec $14.85 mkt -$3.58.
- Scan final (audit3/venues_full.jsonl, 24.00 h, 1,326 samples, 0 lost): 1,098 open route-directions (354 clean);
  >=60 samples 278 (94 clean); >=600 samples 22 (1 clean). Candidates: 559 EVM + 185 Solana scan routes.
- Batch 1 recording started 2026-09-27 12:10:07 UTC (PID 29616), 9 h, 920 routes (audit3/candidates/batch1.json),
  all venues by websocket, KuCoin events, output audit3/recordings/b1.
- Batch 1 data quality (12:20 UTC): median |pool ref / exchange mid - 1| by venue 17-53 bps; 7 routes > 1,000 bps,
  all MEXC transfers-unknown (ZKJ +3,393, SMARS +2,582, GLQ +2,573, CELL +1,941, WMTX +1,525, MAME -1,072, TATSU -1,308).
- V4: recorder reads Uniswap V4 pools via StateView (0x7fFE42C4...); 29 V4 specs (audit3/candidates/specs_v4.json)
  price within their fee bands vs KuCoin (most within +-45 bps). For batch 2.
- Replay at scale: audit3/replay/run_batch.py (multiprocessing; screen cells for all routes, full grid for trading routes).

## Sun 2026-09-27 ~15:30-16:10 UTC: own-pipeline bug, forensics, live-design cell
- OWN BUG (caught before any result): replay3 ignored token transfer taxes. Gate LUCIC (GoPlus 4.5%/4.5%) booked
  $1,271.71 decided in 3.2 h. Fixed: a sell tax shrinks the tokens reaching the pool, a buy tax the tokens reaching us
  (same rule as scripts/scan_venues.py DexLeg); the spread threshold adds the tax of the side that pays it; own impact
  uses what reaches the pool. Tests: test_transfer_tax_in_both_legs_by_hand, test_replay_tax_removes_a_standing_gap.
- Tax coverage batch 1 (920 routes): the scan had a figure for only 464 routes (301 'not_looked_up', 117 GoPlus
  records without a figure, 30 absent). audit3/candidates/tax_lookup.py (GoPlus, 20/min; then the engine's getter
  probe, read-only): 641 GoPlus figure, 276 getters_none, 3 unpriced (USDG Solana: Token-2022 transfer fee, no rate),
  1 honeypot flag (bsc 0x4b8285ab...). 14 taxed routes: SMARS 10%/8.8%, AIDOGE 8%, TATSU 5%, LUCIC 4.5%, FEG 3%/5%,
  MAX 3%, ARCAI 3%, M87 3% (mexc, bingx), KISHU 2%, WKC 2%, FLOKI 0.3% (kucoin tri, gate, htx).
  FLOKI-eth KuCoin tri: 19 trades $19.43 -> 1 trade $1.04 with its 0.3% tax.
- Forensics (audit3/replay/forensics.py on the interim passes, 3.5 h): STANDING gaps, open on one side 77-100% of
  samples with unbroken stretches of 129-197 min: mexc ANTFUN +339 bps, SIREN +767, FET +322, MAME +849, WKC +247
  (tax 2%), TATSU +676 (tax 5%), AIDOGE +538 (tax 8%), gate LUCIC 494-612 (tax 4.5%), bingx BLUAI +137.
  Other venues listing the same contract disagree with these venues and agree with the pool:
  MEXC FET vs OKX FET +363 bps (median, 3.5 h); BingX BLUAI vs KuCoin +167 (KuCoin vs pool +7).
- Cross-venue snapshot 15:41 UTC (audit3/replay/results/cross_venue_now.txt, public tickers): FET now agrees on
  MEXC/OKX/KuCoin (HTX -94 bps). MEXC FET's recorded book is live (a new exchange timestamp every row, age 0-2 s):
  MEXC FET traded 3-7% above OKX 12:10-~15:00 UTC and snapped to OKX by 15:12 -- a temporary venue-specific
  premium that closed within minutes once it closed at all (the signature of suspended transfers, not our feed).
  SIREN: two different tokens -- KuCoin/Gate $0.0376-0.0395, MEXC/BingX/BSC pool $0.0229-0.0246; MEXC 7.8% over
  BingX and the pool. ANTFUN: MEXC now $0.0303 vs Gate $0.0129, KuCoin $0.0127, Meteora $0.0126 (2.4x).
  MAME: MEXC only; pool 24 h volume $827. MEXC transfer status: api v2 coin list 404, website API 'Access Denied';
  not readable without the operator's read-only key (GET /api/v3/capital/config/getall).
- HTX AUDIO arrival -$270.76 vs decided +$296.67 is a MODEL artifact: HTX AUDIO median spread 449 bps, p90 1,272,
  tick 0.0001 on $0.019 (52 bps); the 'arrive' cells walk the next book for the full notional (a market order).
  The live design (arbsim/live/cycle.py) is swap first, then ONE IOC limit at the decided price -/+ 25 bps
  (DEFAULT_CEX_MARGIN_BPS), never a market order; a partial fill halts the bot. New cells: live_ioc (swap lands
  +2 s, hedge +0.3 s after on the book then, limit = worst decided level -/+ 25 bps, unfilled part marked at the
  touch after fee and counted as a halt), live_ioc_inv1000, live_ioc_inv1000_norot (no refill: a closed route),
  tokyo_live (swap +1 s, hedge +20 ms). Test: test_swap_first_ioc_hedge_by_hand. 13/13 replay tests pass.

## PRE-SET VERDICT RULE (fixed 2026-09-27 ~16:20 UTC, before batch 1's full replay and batch 2)
A route counts as PROFITABLE (measured) in a recording only if all hold:
1. the project's gate passes in the engine cell (>= 10 trades, delivered >= 50% of decided, >= 30% of the taken
   notional still at its price 6 s later);
2. the live-design cell with inventory limits, live_ioc_inv1000 (swap first, IOC hedge at the decided price
   -/+ 25 bps, $1,000 per bucket, rotation with the venue's withdrawal fees and delays), nets > $0 after transfers;
3. its tax is known (a GoPlus figure, or no tax getter answers) and not blocked (honeypot etc.);
4. it is not a standing gap (open on one side in >= 70% of samples with an unbroken stretch >= 60 min), or, if it
   is, its transfers on that chain are shown open by the venue's public status (KuCoin, Gate, HTX) and every other
   venue listing the same contract agrees with the pool within 100 bps (otherwise: 'standing, not capturable').
A route PASSES the audit only if it is profitable in batch 1 AND batch 2 (a second day, Monday, incl. 09-12 UTC).
Daily figures: the recording's live_ioc_inv1000 net scaled by 24 / window hours, stated with the window.
Everything else fails; routes are judged one by one, never pooled.

## Sun ~16:30-17:00 UTC: two more own-replay defects fixed (before any final number)
- OWN DEFECT 2 (live cell leftover): halted IOC hedges were marked at the touch whatever its size; RWA's pump
  (15:02-15:06 UTC, +20%) booked live $71.46 on decided $42.34 that way. Now the unfilled part is an immediate
  unwind walking the rest of the book as a market order (test_swap_first_leftover_walks_the_book).
- OWN DEFECT 3 (landing): 'the pool 2 s later' was the row 2 s later even when it re-read the same Ethereum block
  (12 s blocks) or the same Solana aggregate price (5 s cache): delivered ~= decided by construction there. Now the
  swap lands on the first NEW pool observation at or after decision + latency (EVM: block > the decision's block;
  Solana: price observed at or after the landing time), max 60 s (test_fresh_landing_waits_for_the_next_block).
  Default for every cell; 'engine_stale'/'live_ioc_stale' keep the old reading for disclosure; new sensitivity cell
  live_ioc_inv1000_chainlat uses the engine's own landing times (drift.py: BSC/Arb 2 s, Base/OP/Avax 4 s, Eth 15 s;
  Solana 2 s). 15/15 replay tests pass.
- Effect on the interim gate passes (b1 12:10-~16:15 UTC; audit3/replay/results/b1_interim2_fresh_recheck.json):
  BSC/Base/Avalanche routes unchanged. Ethereum: POND delivered $23.61 -> $7.99 (gate fails, live -$1.64);
  MEXC PHA $20.70 -> -$14.29; BingX AUDIO $51.31 -> -$21.82; RAD $11.22 -> -$2.54. Solana: EACC $37.31 -> -$10.06;
  ARX $13.21 -> -$3.45; READY $12.89 -> $2.59; MET(5hbf) $8.62 -> $1.67; Gate NATIX $54.31 -> $23.19;
  KuCoin NATIX $109.42 -> $84.53 (live $1,000/bucket $71.72); MEXC NATIX live $50.27 -> $9.70.
- Remaining non-standing candidates with live $1,000/bucket net > 0 (4 h, before the Jupiter check for Solana):
  KuCoin NATIX-sol $71.72, MEXC NOCK-base $61.97 (transfers unknown), KuCoin RWA-base $32.94 (one pump), MEXC
  PAYAI-sol $25.41, MEXC NATIX-sol $24.83, MEXC ALLINU-sol $22.06, MEXC BGB-eth $12.10, then < $10 each.

## Sun ~16:45 UTC: Solana leg is not the aggregate price; batch 2 plan change (decided before batch 2)
- jupiter_check.py (keyless quotes, 1 per 10 s alongside the recorder's 0.32 req/s): first round trips USDC->token->
  USDC: NATIX $100 -187 bps; ALLINU $100 -240, $300 -306; PAYAI $100 -204, $300 -208. The replay's model implies
  about -75 bps (NATIX, $100). Matched to the recorder's aggregate price at the same second (jupiter_match.py):
  NATIX exe buy +237 bps / sell +45 bps vs the aggregate price (model +38 / -37): the aggregate price is not the
  executable mid, and it is off in either direction at a given moment.
- Random-time quotes miss the selection effect (the replay trades exactly when the aggregate price disagrees with
  the exchange). Decisive test = jupiter_triggered.py: exchange books by websocket + aggregate price every 5 s; on
  the replay's own trigger, an executable Jupiter quote for that direction and size; executable profit with the
  exchange leg on the trigger-time book and on the book when the quote returns (live order). <= 0.5 req/s keyless.
- DECISION (before batch 2): batch 2 records every non-Solana candidate; Solana routes are NOT recorded in batch 2
  (the recorder's aggregate-price polling would use the keyless Jupiter budget); instead jupiter_triggered.py runs
  from the end of batch 1 (~21:15 UTC) through batch 2's day (to Monday ~21:00 UTC) on the Solana candidates. For
  Solana routes the triggered result replaces the batch-2 replay in the pre-set rule's second-day condition; a
  Solana route passes only if its triggered executable profit is positive over >= 10 triggers.
- The batch-1 replay of Solana routes is re-run with the measured per-mint excess (run_batch --jupiter-excess,
  median of jupiter_match at $100, charged per leg in decision and outcome, credited when negative).

## Sun ~17:00 UTC: regression + the live design on the project's own recordings
- Regression: after today's replay changes, every audit2 cross-check cell (engine, a2_S/P/T/none/strict) reproduces
  trade for trade and to the cent on POP day 2, POP 09-25, HANA/MUBARAK/WOD 09-25 (BSC rows carry no block field,
  no tax): audit3/replay/results/regress_*.json vs xcheck_*.json.
- Project's live design (swap first, IOC +/- 25 bps 0.3 s after the swap lands) on its own recordings, $0.0057 gas,
  KuCoin withdrawal fees (audit3/replay/results/live_*.json):
  POP night 09-22 (12.0 h): engine decided $16.63 / delivered $12.81; live $5.53 unbounded (5 halts); net at
    $500/$1,000/$2,000: $0.14 / $3.62 / $4.63; co-located $9.47, + fee half $8.76; engine-rule $1,000: $10.43.
  POP day 09-24 (11.5 h): decided $25.35 / delivered $22.26; live $11.34 (25 halts of 128); net $3.65 / $5.74 / $8.73;
    co-located $7.89, + fee half $15.64; engine-rule $1,000: $16.13.
  POP 09-25 (8.5 h): decided $9.88 / delivered $9.36; live $3.36 (14 halts of 45); net $2.19 / $1.69 / $2.08;
    co-located $0.55, + fee half $1.04; engine-rule $1,000: $8.08.
  WOD 09-25 (8.6 h): decided $13.06 / delivered $11.39; live $6.75 (8 halts); net $3.05 / $6.75 / $6.75; co-located
    $8.13, + fee half $15.03. HANA 09-25: live $3.87 (gate fails: 8 trades). AKE, MUBARAK negative in every cell.
  => C4b (POP $32-39 a day on $4,000) is not reproduced under the project's own live design: $1.69-$5.74 per
     recorded window at $1,000 per bucket, net of transfers, before token mark-to-market.
- Project analyser (scripts/analyse_venues.py, unmodified) on this audit's 24 h scan (Sat-Sun, sizes $10-$1,000):
  clean episodes gross $362.57, net of transfers $251.37 (every episode taken $116.81); clean with all legs priced
  gross $206.51, net $98.36 (every episode taken -$55.04); all classes net $2,687.85 (manual-check class $1,689.15:
  MEXC EACC, Gate Q ...). A ceiling by the analyser's own words (audit3/venues_full_projanalysis.txt).
- Turnover share (public 1-min candles, now all 7 venues: audit3/phase3/turnover.py venue_turnover), interim window
  12:10-16:05 UTC (3.9 h), live-design notional / venue turnover: KuCoin NATIX 34.3% ($11,782 of $34,396), MEXC NATIX
  40.4%, MEXC ALLINU 34.4%, MEXC BGB 28.9%, Gate HUMA 23.7%, BingX STONK 19.8%, MEXC PAYAI 19.4%, Bybit HUMA 15.4%,
  KuCoin ESE 13.3-14.5%, NEON 10.5%, RWA 10.3%, OKX HUMA 8.2%, MEXC NOCK 6.5% ($7,537 of $115,873), MET 5.9%, Gate XCX
  5.6%, HTX PAYAI 3.5%, MARSCOIN 2.5%. KuCoin AIXBT-USDT traded $332 in the window while the AIXBT triangular route
  would take $5,432 (1,636%): a static quote nobody trades; the replay's refills of such quotes are not credible.
- Hedge (8 of 10 venues answered; Binance/Bybit timed out, retry at the end): no perpetual anywhere for NATIX, NOCK,
  RWA, PAYAI, NEON, XCX, CARDS, COQ, TATSU, PAAL, GROK, POP, WOD; perps on 5-7 venues for AIXBT, HUMA, MET, MARSCOIN,
  ARX, IN.
- OWN ASSUMPTION REPLACED: triangular routes priced the bridge leg at mid +/- 1 bp; the recorder keeps the bridge
  book (5 levels): VIRTUAL-USDT's half spread was 3.7 bps at the first AIXBT row. replay3 now walks the recorded
  bridge book (decision row for the decision, landing row for landing/hedge/arrival), mid +/- the cell's half spread
  only where no book was recorded (the project's old recordings: regression unchanged, 0 of 42 cells differ).
  test_bridge_leg_walks_the_recorded_bridge_book; 20/20 replay tests pass.
- QI-Avalanche (2 routes, same KuCoin book): fail the gate on persistence (still at price 6 s later 10-15%), though
  the live design nets $16.55 / $17.69 in 3.7 h. Routes sharing a book, a pool or a Solana mint are not additive:
  final_table.py now also prints a de-duplicated system total.
- Book behind, from 1 s rows (book_behind_rows.py): MEXC NOCK taken levels stood a median 1 s before the decision
  (58% under 2 s), 47% gone within 2 s after it, 68% within 6 s; KuCoin RWA stood 3 s median, 32% gone within 2 s.

## Batch 1 final (2026-09-27 12:10-21:10 UTC, 9.0 h, Sunday; 32,223 samples, 29.6 M rows, 54 GB)
- Replay (all fixes, Jupiter per-mint excess at $100 from 807 quotes): 919 routes; 428 trade in the engine cell;
  58 pass the project's gate; 47 PROFITABLE by the pre-set rule: live design $1,000/bucket net $687.60 on $193,000
  of buckets (de-duplicated: 39 routes $591.19 on $160,000). audit3/final_table_b1.md, results/b1.json (+_forensics,
  _transfers). Excluded: standing gaps ANTFUN, MAME, SIREN, BLUAI, WKC, CHECK; live net <= 0: ZEUS, R2, HTX MET,
  BingX STONK, MEXC READY.
- Of the 47: KuCoin <-> DEX 16 routes $163.64, other exchanges 31 routes $523.95 (MEXC 19 $294.68, Bybit 4 $142.09,
  Gate 2 $43.49, BingX 3 $19.18, HTX 2 $17.82, OKX 1 $6.68). Solana 21 routes $414.14 (12 of them, $245.59, without a
  measured Jupiter correction) -- all pending the triggered test. Transfer status unknown (MEXC/BingX/Bybit/OKX):
  27 routes $462.64. Half or more of the profit in the best 10 minutes: 21 routes $427.41.
- Cleanest subset (not Solana; venue publishes transfer status: KuCoin/Gate/HTX): 12 routes $88.91 in 9 h: KuCoin RWA
  $32.74 (85% in one 10-min pump), AIXBT tri $7.75 (KuCoin AIXBT turnover far below the replay's), HTX BONE $7.20,
  ESE $6.74, CLANKER tri $6.43, Gate XCX $5.74, DEUS tri $5.57, LINGO $4.27, WILD $3.54, MARSCOIN $3.50, POP $2.97, COQ
  $2.46.
- Sensitivities (47 routes): $500/bucket $316.18, $1,000 $687.60, $2,000 $954.24; no refill $517.89; engine landing
  times $694.29; fee half $763.47; co-located $776.75; both $841.59. Unhedged token mark-to-market summed over the 47
  routes at $1,000/bucket ranged -$5,180.54 .. +$8,677.90 within the window.
- OWN RULE WEAKNESS (recorded, not patched after the fact): the standing-gap test needs >= 70% of the window; MEXC FET's
  3-hour episode (MEXC 3-7% over OKX, 12:10-~15:00) is 34% of 9 h, so FET ($38.74) counts as PROFITABLE in batch 1.
  The second-day requirement is the backstop.
- Triggered Jupiter test restarted 21:37 UTC with 119 routes over 50 mints (all 26 Solana gate passes), to Monday 21:00.

## Sun ~22:15 UTC: halved scan done, batch 2 built and scheduled
- Halved-floor scan (audit3/venues_halved.jsonl): 645 samples, 09-27 10:11-22:11 UTC (11.99 h), 0 lost; 2,637
  route-directions screened, 946 ever open (audit3/venues_halved_analysis.txt, candidates/halved.csv).
- select_candidates (batch 1's rule: open in >= 1 sample, recordable EVM chain, not on an engine route's pool): 538
  scan routes; 201 not in batch 1 (118 Ethereum, 59 BSC, 16 Base, 8 Arbitrum). make_specs: 196 (5 non-ASCII ids
  unmatched). Depth audit: 81 verified, 76 V2 reserves, 17 capped, 14 dropped (short at the floor, ROBO etc.), 8 no
  quoter (candidates/specs_halved_scan.json).
- batch2.json: 877 routes = batch 1 without its 239 Solana routes + 29 Uniswap V4 + 182 halved-scan routes (15
  duplicates, 14 depth-dropped): KuCoin 242 (engine 103, V4 29, halved floors 54, scan 56), MEXC 258, Gate 121, BingX 83,
  HTX 69, Bybit 62, OKX 42; Ethereum 506, BSC 246, Base 96, Arbitrum 25, Avalanche 3, Optimism 1.
- 90 s trial (audit3/recordings/b2_smoke): all pools resolved (Ethereum 244 incl. 29 V4 via StateView), 6 venues by
  websocket, 86 samples, 877 route files; V4 pool vs exchange mid median +31 bps (-55..+826).
- Launcher audit3/start_batch2.ps1 started (PID 2864): waits to 2026-09-28 09:00 UTC, refuses to start while a recorder,
  engine or scan runs (waits up to 60 min), records 12 h to audit3/recordings/b2 (log b2.log, status b2.start).

## Mon 2026-09-28: batch 2 crash and continuation
- Batch 2 (audit3/recordings/b2) ran 09:00:11 -> 17:17:20 UTC (8.3 h, 29,413+ samples, 49 GB), then died: every
  websocket of the recorder closed in the same millisecond, then a traceback whose final (exception) line is missing.
  The separate triggered Jupiter test kept its connections and ran on (no network outage). Windows System log 35 s
  earlier: Volsnap 25 (shadow copies deleted, storage could not grow in time) -- disk pressure. 3 row files end in a
  partial line (all Arbitrum routes, the last written); the loader skips them. Disk 201 GB free. Most likely an
  unguarded exception in the per-route row loop (a bad input) or a failed write; not proven.
- Fix (own tool): the per-route row building/writing is guarded (a failure costs that route one sample, logged with
  its traceback at the 1st/10th/100th/1000th occurrence; the status line counts route errors).
- Continuation audit3/recordings/b2b started 17:22:44 UTC (PID 13020) to 21:00 UTC, same specs: batch 2 = b2 + b2b
  (5.4 min gap). run_batch.py and forensics.py accept several directories (comma list) and join each route's rows in
  time order (tested: 09:00 -> 17:24 on 3 routes).

## FINAL (2026-09-29 ~22:00 UTC)
- Batch 2 = b2 (09:00-17:17) + b2b (17:22-21:00 UTC), 877 routes, no Solana: replay 874 routes, 459 trade, 59 pass the
  gate, 35 PROFITABLE $194.89 in 12.0 h on $146,000 (de-dup 29 routes $185.80). KuCoin 10 $80.16; others 25 $114.73.
- Of Sunday's 26 non-Solana PROFITABLE routes, 8 PROFITABLE again on Monday; 18 not (NOCK $77.66 -> -$12.22, FET
  $38.74 -> -$0.57, RWA $32.74 -> $2.19 gate fails, HTX BONE $7.20 -> -$54.85, POP $2.97 -> -$2.57 ...). 27 routes
  PROFITABLE on Monday only ($114.33).
- Trigger test (23.8 h, 10,283 executable quotes, 116 routes): largest Solana paper routes fail (MEXC NATIX -$452.05 /
  413, KuCoin NATIX -$404.93 / 334, MEXC PAYAI -$257.52 / 289, HOODX -$77.83 / 68 with 0% positive, TOAD, COINX x2,
  KuCoin MET, ALLINU, VINE MEXC/OKX, FARTBOY); pass: Bybit CLOUD, Gate CLOUD, HTX PAYAI, MEXC EYE, CARDS x2 (KuCoin),
  MEXC FWOG, BingX VINE (marginal).
- 16 routes pass both days by the pre-set rule (audit3/final_table.md). Not credible: AIXBT, CLANKER, DEUS (KuCoin
  triangular via VIRTUAL/ETH): replay volume 219%/1,307%, 229%/243%, 55%/78% of KuCoin's entire turnover in the coin.
  Transfers unverifiable (MEXC/Bybit/BingX): Bybit CLOUD, MEXC FWOG, OLAS, TATSU (5% tax), EYE, BingX VINE. Survive every
  check (KuCoin/Gate/HTX, turnover 0.5-9%): KuCoin CARDS x2, COQ, LINGO; Gate XCX, CLOUD; HTX PAYAI: Sunday $76.65 in
  9 h (263 trades) on ~$30,000 of buckets; Monday (the 3 non-Solana) $24.33 in 12 h; none has a perpetual; token MTM
  -$266.63..+$1,897.32 (Sun), -$467.50..+$320.12 (Mon). Capital $500/$1,000/$2,000: $39.45/$76.65/$99.70 (Sun);
  fee half $90.80, co-located $94.68, both $109.50 (Sun); Monday both $29.28.
- Report: docs/independent-audit-2026-09-26.md. Answer: arithmetic correct; not a valid simulation of live trading
  (A1, A8 overstate; A2 understates; A9 overstates); not a business.
