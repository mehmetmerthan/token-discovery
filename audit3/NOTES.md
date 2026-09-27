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
