# audit4 working notes (third independent audit, started 2026-09-28 22:20 UTC)

Every figure and decision in the order it was made. Times UTC unless stated.

## Phase 0: baseline (2026-09-28 ~22:20-22:40 UTC)
- Branch: `independent-audit-4` created from `independent-audit-3` HEAD f88fbf9. The brief's
  `git checkout -b independent-audit-3 independent-audit-2` is stale: `independent-audit-3` already
  exists and holds the latest audit (audit3/, docs/independent-audit-2026-09-26.md); branching from
  independent-audit-2 would remove audit3's tracked files from the working tree (same reason the brief
  gives for not checking out main).
- `git diff --stat main -- arbsim scripts tests config.yaml`: empty (system identical to main).
- `python -m pytest`: 1,720 passed, exit 0 (audit4/pytest_baseline.txt).
- `python -m arbsim selftest`: ALL 8 CHECK GROUPS PASSED (audit4/selftest_baseline.txt).
- Disk: 262 GB free of 953 GB. Recordings b1 54 GB, b2 49 GB, b2b 21 GB.
- Nothing else running (only VS Code's black formatter).

## Fresh scan (out-of-sample openers for Phase 4)
- Started 2026-09-28 22:25:15 UTC, PID 40252, 30,000 s (ends ~06:45 UTC):
  `audit3/run_scan.py --duration 30000 --interval 60 --output audit4/scan_fresh.jsonl --dex-rate 1.5
  --fee-discount --sizes 10,25,50,100,300,1000 --min-volume 10000 --min-liquidity 25000`
  (the project's scanner unchanged; KuCoin at 3 req/s; floors halved = superset of the shipped floors;
  sizes down to $10 per finding A4). Night/Asia hours.

## Reviews launched (workflow wf_de0cd4e6-1c2, 2 agents + 2 refuters)
- audit4/review/recorder/: the audit3 recorder + Solana trigger harness, before reuse.
- audit4/review/replay3/: line-by-line review of audit3/replay/replay3.py and verdict code.

## Phase 4 candidate selection (decided 2026-09-28 ~22:50 UTC, before any new data)
- Source for selection only (not for any reported number): audit3's replay outputs b1.json, b2.json.
- Counts: b1 919 routes, b2 874; union 1,113. Routes with >= 1 trade in ANY of audit3's cells on either
  day: 801 (ethereum 410, solana 173, bsc 153, base 55, arbitrum 7, avalanche 3). Non-Solana 628
  (mexc 199, kucoin 153, gate 84, htx 63, bingx 53, bybit 44, okx 32).
- Narrower criteria considered: positive net in any cell 491 (b1) / 526 (b2); live $1,000 net > 0
  205 / 245; >= 5 engine trades with positive delivered 141 / 150.
- DECISION: record every non-Solana route that traded in any cell on either day (628), plus every
  fresh-scan opener not already covered (after the depth audit). Routes that never traded in 2 days
  contribute ~$0 to a system total; recording "everything that trades" makes the system total over
  all traded routes close to what "trade everything it decides" earns, not a winners-only figure.
  Solana routes (173 + fresh Solana openers): the Jupiter trigger test, not the recorder (keyless
  Jupiter budget 0.5 req/s cannot serve both).
- Disk: b2 rows ~5.9 MB per route-hour; gzip -1 11x (0.2 s per 56 MB), gzip -6 17x (0.45 s). Plan:
  compress each finished day (own data) -> ~4 GB/day kept.

## Own replay: audit4/replay4 (written 2026-09-28 22:50-23:40 UTC, independent of arbsim and audit3)
- market.py (book walk, IOC walk, constant-product pool, cycle pricing both directions two-point and
  triangular with bridge book, taxes, marginal edge, golden-section sizing), data.py (rows, KuCoin events,
  joined recordings, .gz), sim.py (per-route bot: decision every `cadence` s on the row's book with own
  fills removed and the row's pool plus own footprint; execution designs instant / live (swap first,
  IOC at worst decided level +/- 25 bps after landing, rest unwound) / cex_first / simul; landing =
  first row >= t + latency - 0.25 s with a newer block; swap reverts past a 0.5% slippage limit; KuCoin
  hedges on the recorded book events, other venues on the next row; book memory with size relocation;
  own impact models absorb / half-life / persist / none; inventory buckets with patience, delays,
  withdrawal fees and the engine's earn-multiple rule), variants.py (REAL + 36 one-change ablations +
  ENGINE_LIKE + LOOSE sets), run.py (multiprocessing), trace.py (leg-by-leg check).
- 15 hand-calculated tests pass (audit4/replay4/test_replay4.py).
- REAL = websocket bot, decision each second, live design (swap first, IOC +/- 25 bps), landing next
  row with newer block (~1 s), margin 30 bps, min profit $0.10, max $300, gas <= 2%, slippage <= 0.5%/side,
  edge cap 1,000 bps, repeat guard 5 bps, own impact 'absorb' (a recorded move in our push direction
  closes our footprint), book memory by price + size relocation 300 s, $1,000 buckets, refill after
  600 s below 25%, withdrawal 900 s / deposit 600 s, earn multiple 2x.
- POP b2 (Monday, 12 h) first look: REAL +$0.72 (38 trades, 20 hedges unfilled at the limit), X_instant
  +$19.45, ENGINE_LIKE (6 s, instant) +$11.58, X_cex_first +$7.14, LOOSE -$34.25. Traced trades: the
  losses are asks that vanished within 1 s (KuCoin events) -- the A8 mechanism reproduced.
- Dropped variant rem_hold (values an unhedged remainder at the mid: not a tradeable price).
- Landing fix: rows are sampled a few ms off the second; 'latency 1 s' must mean the next row (tolerance
  0.25 s).
- First full runs started 23:05 UTC: audit4/results/b2_full_v1.json then b1_full_v1.json (withdrawal
  fees: all $1.00 assumed in v1; the fee table came after launch).

## Withdrawal fees and transfer status (public, 2026-09-28 22:45 UTC)
- audit4/data/withdraw_fees.py: KuCoin /api/v3/currencies (1,847 chain rows), HTX /v2/reference/currencies
  (1,103), Gate /api/v4/spot/currencies (4,511, status only, no fees). MEXC/Bybit/BingX/OKX: nothing public.
  Examples: KuCoin POP BEP20 700 POP; USDT BEP20 $1.00, ERC20 $5.50; COQ AVAX 5,000,000 COQ; HTX USDT BEP20
  0.01, ERC20 0.30; HTX PAYAI 97.45. Unknown fees -> $1.00 assumed (labelled).

## Phase 4 infrastructure (prepared 2026-09-28 ~23:40 UTC)
- audit4/recorder/record.py, ws_venues.py: copies of audit3's recorder (md5 850b030a..., 14d6b0b4...) plus
  a pools_meta sidecar (token order, decimals, kind). Review fixes to follow (audit4/review/recorder).
- audit4/solana/trigger.py: adapted from audit3's jupiter_triggered.py: own decision (market.py), fires at
  marginal edge > 10 bps, two quotes per trigger (at the trigger and +2 s = landing proxy), exchange books
  saved at trigger / q1 / q2, per-route firing seconds and episodes counted, prices every 10 s, <= 0.45 req/s.
- audit4/week/launch_week.ps1: days 1-7 = 2026-09-29..10-05, 09:00-21:00 UTC; busy check; >= 80 GB free;
  recorder restarts into the same directory on a crash; then gzip (verified) and replay.
- audit4/week/compress_day.py: gzip -6 per file, read back and compared before deleting the plain file.

## Correction to times above
- The session clock: the fresh scan started 22:25 UTC; the replay v1 run started ~22:47 UTC (not 23:05);
  the notes' "~23:40" infrastructure time is ~22:55 UTC.

## Recorder review, interim (audit4/review/recorder/README.md, 2026-09-28 ~23:00 UTC)
- Pool fee is the spec's static figure, never read from chain; wrong on 8 routes in the overstating
  direction incl. CLANKER tri (100 bps actual vs 30) and DEUS tri (100 vs 30) of audit3's 16 passes;
  V4 protocol fee missing. Arbitrum 'block' = L1 block number. BingX book_ts always 0. OKX books are 5
  levels. Gate sends no snapshot on subscribe for quiet books; after a reconnect a stale book is kept.

## Pool fees read from chain (audit4/data/pool_fees.py, 2026-09-28 ~23:00 UTC)
- 484 pools of batch1+batch2 specs; 44 differ from a spec by > 0.5 bps, in both directions:
  100 bps actual vs 25-30 in the spec on 6 pools (4STOCK 0x90c3, CLANKER 0xc1a6, DEUS 0x3e97, MARSCOIN
  0xeee6, 0x241f, 0x8418); every Uniswap V4 pool carries a ~5 bps protocol fee (34.98 vs 30, 109.9 vs 100);
  PancakeSwap V3 1-bp pools recorded at 25 bps by scanner specs (understates); Base 0x17f7 4.5 vs 24.5.
- Replay now charges the chain fee (depth still backed out with the recorded fee); a V4 pool reading 0
  (hook) keeps the spec fee. Arbitrum landing: no newer-block requirement (L2 blocks 0.25 s).
- New variant mev_worst (a sandwich takes the swap down to its 0.5% limit on every trade).

## Phase 1 results (workflow wf_9f462d79-803, done 2026-09-28 23:20 UTC)
- Engine differential (audit4/phase1/, own reference ref.py, no arbsim/audit3 imports): 37,200 random
  cases (5,000 per taker group + 5 x 400 edge cases), all four taker cycles incl. bridge repurchase, maker
  cycle; max difference $0.0000174 = 0.74 ppm (triangular buy-DEX, engine bisection tolerance 1e-9);
  0 abort disagreements. Rotation: 12 hand-computed scenarios pass. Reports reconcile: offline synthetic
  engine run (14 trades, gross $64.33, transfers $8.12, net $56.21); audit3/engine_full -$161.92 / $35.26 /
  -$197.18; runs/real1 $69.68 gross, $39.76 transfers, $29.92 net. Inputs today: fee class 13/13 symbols,
  pool fee() 5/5, withdrawal fees 37 routes (AWE base changed at KuCoin since). 38 tests pass.
- Discrepancies (small): stable conversion 1 bp vs 8 bps if done on KuCoin USDC-USDT ($1.71 on
  engine_full); report cost breakdown lines don't sum exactly (profit unaffected); L2 gas (Base L1 data
  fee, Arbitrum) unmeasured, likely cents; latent: concentration_factor > 1 can pay more than the pool
  holds (off by default), Solidly stable priced as CPMM (none traded), missing takerCoefficient -> class 1.
- Guard inventory (audit4/review/guards/README.md, guards.json): 166 items: engine E1-E82, scanner S1-S42,
  audit3 replay/verdict R1-R42, interactions I1-I14. Notable: E26 tax screen drops any token whose fee
  getters return non-zero OR cannot be probed; E27 one quoting exception sets the depth ceiling to $0 for
  the whole run; E32 one empty chain read blocks a route for the run; E43+E64 routes flagged on lagging
  DexScreener price and refused if the implied gap exceeds any seen on that price (chain-only gaps removed
  twice); E17 pool without creation time = age 0 (fails 14-day floor); E76 a refill needs the source
  bucket >= $312.50 while buckets start at $250 ($166.67 CEX side tri) + E77 twice-earned rule; E79
  wrapping fees configured but never charged; config.py-only keys max_participation_rate 0.10 etc.;
  R25 audit3 prices a triangular route's quote-asset withdrawal as KuCoin's USDT fee in units x bridge
  price (~1 AVAX / ~1 ETH per refill instead of 0.06 AVAX / 0.0001 ETH) -> tri refills effectively never
  paid; R31 audit3's engine cell: unbounded inventory, $300 cap vs engine buckets $250/$166.67, verdict's
  inventory from $1,000 buckets; R40/R41 turnover 'not credible' and 'unverifiable transfers' were manual.

## Reviews done (workflow wf_de0cd4e6-1c2, 2026-09-28 ~23:25 UTC); each finding put to a refuter
Recorder (audit4/review/recorder/README.md, verify/README.md): GO-WITH-FIXES. Books and pool prices read
correctly (ws vs REST 44/48 equal, misses = books changing within 0.5 s; no decimals/orientation errors on
874 routes; 14 pools re-read on chain agree). Confirmed: R1 static spec pool fee (9 routes under-charged,
CLANKER and DEUS 100 bps recorded 30 -> both drop out of audit3's 16 passes; V4 protocol fee missing;
depth_check read fee() and threw it away); R2 V3/V4 depth = half static TVL, in-range L ignored (BOBA
$20,550 a side vs $58.88 in range; real $10 sell -1,457 bps; audit3 had already excluded BOBA; the in-range
ratio overstates the problem on BR); R3 Arbitrum L1 block (median wait 8.0 s; negligible effect); R4 no
liveness watchdog, pre-drop books kept (Gate drop 18:15 UTC: 37/121 routes on a pre-drop book, median 13 s,
max 134 s); R5 flush/resolve unguarded, b2 crash cause unproven; R6 BingX ts field; R7 OKX 5 levels
(~$0 effect); R8 'USD₮0' not a stable (3 Arbitrum routes recorded nothing); R9 StateView Ethereum only;
R10 clock steps ~1.3 s once a day; R11 one slow chain delays all rows (~1.2% seconds missing); R12
Solana harness judged on exe not after: bingx VINE +$0.91 exe, -$1.88 after (flips a pass).
Replay3 (audit4/review/replay3/README.md, verify/README.md): arithmetic correct, reproduces audit3 to the
cent (b1 428/428 routes; b2 459). Too pessimistic, confirmed: F1 triangular quote-side refill fee = USDT
fee units x bridge price ($2,714.69 ETH, $781.20 BNB, KuCoin Ethereum ~$14,930) -> tri quote buckets never
refilled; F2 swap has no amountOutMin (live default 50 bps) -> never reverts; F3 unfilled IOC remainder
walked through the book at once (live code halts and holds); F4 Solana IOC ~5.3 s after decision (price
polled every 5 s); F5 zero fee -> default, Solana '|triangular|' replayed as triangular; F6 Solana Jupiter
correction per coin applied to every route (~70 bps off); F7 gate in the engine cell (>= 10 trades per
window) drops routes whose profit recurs (Sunday gate-only failures made $144.92 Monday vs $69.39 for the
rule's 22 picks; but per route the rule picks better routes); F8 2,000 s half-life = measured slowest,
sensitivity only; F9 refuted (engine's documented memory rule). Verifier's own find M1: the reviewer's
'touch' valuation used the pre-IOC top level; corrected: Sunday all routes -$230.73 -> $2,338.93 (combined
fixes), PROFITABLE 52 routes $1,001.41; Monday all -$1,285.73 -> $1,020.91, PROFITABLE 37 $227.40.
Checked and helpful (not too strict) in replay3: repeat guard, follow-up rule, 6 s cadence, 30 bps margin.

## Changes made in response (2026-09-28 23:30-23:45 UTC)
- Recorder copy: KuCoin and all ws venues forget a dropped connection's books; 30 s silent-feed watchdog
  (any frame incl. pongs resets it); Gate REST seed after subscribe; Bybit delta book reset on drop; BingX
  'timestamp'; Arbitrum L2 block via ArbSys.arbBlockNumber (0xa3b1b31d); per-row 'inrange_base' (V3/V4
  in-range virtual reserve of the base token); flushes guarded; pools_meta sidecar.
- Replay: chain pool fees; in-range base from L + audit4/data/pool_meta.json (484 pools) for old
  recordings; guard 'l_guard' 0.25 (no decision while in-range L < 25% of the recording's first L); variants
  depth_inrange (min of half-TVL and in-range depth) and lguard_off; trigger.py quiet-book limit 10 -> 120 s.
- v1 and v2 replay runs were stopped (superseded); v3 started 23:40 UTC (b2 then b1, 10 workers).

## Recorder smoke test (2026-09-28 23:40-23:42 UTC, 90 s, 12 routes: Arbitrum x2, Gate x2, BingX, OKX,
## Bybit, HTX, MEXC, KuCoin V4, KuCoin triangular, POP)
- 86 samples, 1,029 rows, 3 skipped. Arbitrum block = L2 (509,860,113; new block 99% of seconds);
  BingX book_ts filled; Gate quiet books present; V4 APE fee 34.985 bps (chain); inrange_base written for
  every V3/V4 row (e.g. POP 170.9M tokens vs synthetic 189.3M; bybit AAVE 227k vs 42k); OKX 5 levels.
- audit4/week/prepare_day.py (chain fees, DexScreener TVL refresh, audit3 depth_check): day-0 test on the
  628 prior routes in 2 min: 27 fees changed from chain, 611 TVLs refreshed, 4 routes with no size inside
  25 bps of the router quote.
- Launcher now: prepare specs 30 min before 09:00; transfer-status snapshots at start and end; turnover
  fetch after the day; compress; replay.

## Replay v3 on the previous audit's recordings (done 2026-09-29 00:40 UTC)
Files: audit4/results/b2_full_v3.json (+ .closability.json, b2_v3_summary.md), b1_full_v3.json.
Monday b2 (12.0 h, 874 routes, 617 traded under REAL), all traded routes, net of transfers:
  REAL +$1,223.12 (370 positive +$2,442.38, 247 negative -$1,219.26; KuCoin 144 routes +$117.25, other
  exchanges 473 routes +$1,105.88; one route per exchange book 588 routes +$1,260.52).
  Upper/lower bounds: X_instant (both legs at the decision) +$8,479.10; ENGINE_LIKE (6 s, instant)
  +$6,690.31; impact_none +$6,074.67; edgecap_off +$5,118.05 (standing gaps); mev_worst -$907.29;
  margin_10 -$26.06; margin_0 -$757.96; LOOSE -$7,604.95; X_cex_first -$151.61; X_simul -$1,037.43;
  rem_patient +$707.50; fee_half +$1,446.20; colo +$1,333.20; cadence_6 +$1,260.68; inv_2000 +$1,697.00;
  transfer_fast +$2,003.66; earn_off +$12.60; repeat_off +$864.70; depth_inrange +$928.25.
Closability (audit4/analysis/closability.py; standing = open >= 50% with a run >= 60 min; venue_off /
pool_off by cross-venue median on the same contract):
  Monday REAL: standing 50 routes +$1,008.63 (MEXC SIREN +$861.50, BingX BLUAI +$102.64, MEXC WKC, VISTA,
  PEIPEI, BOBA x3 ...); closable ('other') 560 routes +$309.63; venue_off 5 -$88.30; pool_off 2 -$6.84.
  Sunday REAL (9.0 h, non-Solana): standing 35 +$665.05 (SIREN +$428.65, MAME +$169.00 ...); other 364
  +$504.24; venue_off 8 -$560.52 (HTX AUDIO -$462.27: 167 of 199 hedges unfilled; HTX books off 100-600 bps).
Out of sample Sunday -> Monday, routes closable on both days (REAL): 304 routes on both; Sunday > 0: 158
  routes -> Monday +$403.67 (124 of 158 positive); Sunday <= 0: 146 -> Monday -$257.58; Sunday > $5: 25 ->
  Monday +$194.40. Monday median of the 158: $1.07 per route per 12 h; top 10 = 55%. Winners include AIXBT
  tri (120/120 wins; audit3: volume > KuCoin turnover), QI tri x2 (one KuCoin book), LINEA x4 venues (one
  pool) -> not additive. Token inventory MTM ranges per route (-$311..+$764) exceed each route's profit.
  Same test, other designs: X_cex_first Sunday>0 139 -> Monday +$252.87 but all routes -$1,698.75; colo
  +$418.36; fee_half 221 -> +$680.46; inv_2000 +$452.05; mev_worst 40 -> -$124.48.
Reading: the guards of the engine help (margin 30 bps, repeat guard, slippage caps; LOOSE loses); the
swap-first live design with a reverting swap is the best of the four designs; exchange-first loses because
the pool is taken before the swap lands.

## PRE-REGISTERED EVALUATION RULES FOR THE WEEK (fixed 2026-09-29 ~01:00 UTC, before any week data exists)
Data: days 1-7 = 2026-09-29 .. 10-05, 09:00-21:00 UTC each (plus b1 Sunday 09-27 9.0 h and b2 Monday 09-28
12.0 h as prior days 'sun' and 'mon'). Replay: audit4/replay4 at the code version used on day 1 (any later
change is re-run on all days and reported as such).
1. Reference variant: REAL (websocket bot, decision each second, swap first with a 0.5% amountOutMin,
   one IOC at the decided worst level +/- 25 bps, rest through the book; engine guards; own impact
   'absorb'; book memory with size relocation; $1,000 buckets with transfers; in-range L guard).
   Reported beside it, never instead of it: colo, fee_half, inv_2000, transfer_fast, rem_patient,
   depth_inrange, mev_worst, X_instant and ENGINE_LIKE (upper bounds), LOOSE, the exchange-first designs.
2. Closability: a route classed standing, venue_off or pool_off on a day is reported in a separate
   'not closable' line for that day and excluded from the closable totals.
3. Per day: system total over all routes that traded; the closable total; the closable total with one
   route per exchange book and per pool (the route with most trades kept).
4. Out of sample, each day d judged only with data from recordings before d (sun, mon, then days):
   (a) prev_day: routes with closable net > 0 on the previous recording;
   (b) cumulative: routes with pooled closable net > 0 over all previous recordings;
   (c) cumulative2: as (b) and traded on >= 2 previous recordings;
   (d) top20: the 20 routes with the highest pooled closable net per previous recording traded.
   Reported per day and summed over days 1-7, with the number of selected route-days.
5. A route PASSES only if: pooled REAL net over days 1-7 > $0; positive on >= 4 of the days it traded,
   and traded on >= 4 days; closable on >= 5 of 7 days; median notional / venue turnover < 25%; not
   dominated by a route on the same book or pool (the other one kept). Its figure: pooled net per 12-h
   window (days 1-7 average), a daily figure stated as 'window only' (night not recorded, taken as $0) and
   'if the night equals the day' (x2), with the capital (buckets) and the token-inventory MTM range.
6. System verdict: 'profitable' only if rule (b) is positive on >= 5 of the 7 days AND its 7-day sum
   exceeds the T-bill return (4.1% APR) on the capital it ties up; the token-inventory mark-to-market
   of the selected set is reported per day beside it. Otherwise, 'unprofitable' if the realistic
   variants are <= 0 out of sample, or 'inefficient' if a specific realistic change (a named variant)
   makes rule (b) pass where REAL does not.
