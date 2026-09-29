# Review of the audit3 1-second recorder before reusing it for a week (audit4)

Reviewed: `audit3/recorder/record.py`, `ws_venues.py`, `make_specs.py`, `make_v4_specs.py`, `make_solana_specs.py`,
`depth_check.py`, `plan_batches.py`, `audit3/start_batch2.ps1`, the logs `audit3/recordings/b1.log`, `b2.log`,
`b2b.log`, `audit3/NOTES.md`, and the Solana trigger harness `audit3/replay/jupiter_triggered.py`
(+ `test_jupiter_triggered.py`, `analyse_triggered.py`). Evidence: `audit3/recordings/b2` (09:00-17:17 UTC 09-28),
`b2b` (17:22-21:00 UTC), live read-only probes run 2026-09-28 22:30-23:10 UTC. Nothing was signed, sent or
armed; no keys were read; nothing under audit3/, out/, runs/ was modified.

## Verdict: GO-WITH-FIXES

The books are parsed correctly on all seven venues (a live comparison with each venue's REST book agreed on
44 of 48 checks; the 4 differences were books changing within 0.5 s), and the pool prices are read correctly:
no route in b2 has a decimals or orientation error (worst per-route median disagreement with the exchange mid is
36%, no factor of 10^k, no inversion; 14 pools re-read independently on chain today agree with the recording).
But the rows carry **cost and depth inputs that are not what the pool charges or holds**, and those errors
favour profit on exactly the routes a replay selects:

1. **The pool fee in every row is the spec's, never the chain's.** 8 routes are recorded below their
   real fee, among them two of audit3's 16 "passes every recording" routes: CLANKER KuCoin triangular
   (Uniswap V3, `fee()` = 10000 = 100 bps, recorded 30) and DEUS KuCoin triangular (Aerodrome V2,
   `factory.getFee(pool,false)` = 100 bps, recorded 30). The missing 70 bps x traded notional is larger than
   each one's live-design net in both recordings (table 4). Uniswap V4's protocol fee (4-10 bps, on chain in
   `StateView.getSlot0`) is missing on all 29 V4 routes.
2. **Depth for V3/V4 pools is half the spec's static TVL; the in-range liquidity the recorder already writes
   (`v3_liquidity`) is ignored.** On 26 of 558 V3/V4 routes the in-range depth is < 25% of the synthetic one.
   BOBA (4 venues, replay "PASS" +$11.76..+$29.20 each in b2): synthetic $20,550 a side, in-range $58.88;
   a real $10 sell into that pool now returns 1,476 bps below the recorded price, $300 returns 8,362 bps below.
   The depth audit that marked BOBA "verified to $1,000" ran once, at spec time.
3. **Arbitrum `block` is the L1 block number** (Multicall3 `getBlockNumber` returns Arbitrum's `block.number`,
   which is L1's): recorded 26,074,915 on Arbitrum vs 26,074,916 on Ethereum in the same second; the real L2 block
   was 509,845,141. The replay's fresh-landing rule then waits for the next L1 block (93.4% of Arbitrum rows repeat
   the previous row's block; BSC 0.1%, Base 50.6%) -- Arbitrum trades land ~12 s late instead of 2 s.
4. **Feeds have no liveness check and are not invalidated on disconnect.** A feed that goes silent without closing
   is never detected (offline test: after 25 s the first book is still served, 0 reconnects). After a real drop the
   pre-drop books keep being written as current: Gate 18:15:32 UTC (b2b) 37 of 121 routes still on a pre-drop book
   3 s later, median 13 s, max 134 s (Gate sends no snapshot on subscribe for a quiet book); HTX drops 35-42 of 69
   routes for 7 s. Nothing in the row marks it.
5. **The recorder dies on anything outside the per-route guard** (flush, disk full, a chain reader exception) and
   nothing restarts it. b2 died at 17:17:20 UTC after 15 minutes of degraded sampling (199-243 samples per 300 s,
   p90 sample latency 0.43-0.48 s vs 0.22-0.24 s before; Volsnap 25 "IO load" 35 s earlier); the traceback's last
   frames are missing, so the cause is not provable, but the unguarded code is still there.

None of these is hard to fix; with the fixes below the recorder is fit for a week of daily 12-hour runs.
Without fixes 1 and 2 a week of rows would reproduce the CLANKER/DEUS/BOBA artefacts on new routes.

## 1. Exchange books (all seven venues)

| venue | channel | kind | levels | venue ts in row | live probe vs REST (top 5) | notes |
|---|---|---|---|---|---|---|
| KuCoin | `/spotMarket/level2Depth50` | full snapshot, pushed on change | 20 of 50 | `timestamp` ms, correct | 8/8 equal, ws age up to 28.7 s | REST seed (`level2_20`, `time` ms) only for books with no push since (re)subscribe, 0.5 s per symbol |
| Gate | `spot.order_book` 20 / 100ms | full snapshot, on change | 20 | `t` ms | 3/3 equal (no book at all for >45-70 s after subscribe on quiet pairs) | no seed; pre-drop book kept after reconnect |
| OKX | `books5` | snapshot, on change (+60 s re-push) | **5** | `ts` ms | 7/8 equal (1 changing) | 31.6% of OKX rows hold < $300 on a side in the 5 levels (vs 0.2-11.5% elsewhere) |
| Bybit | `orderbook.50` | snapshot + deltas | 20 of 50 | msg `ts` | 8/8 equal; 110 s probe on PEPE/DOGE/WIF/SUI: dicts stay at exactly 50 levels, top 20 identical to REST | deltas correct, deletes arrive for levels leaving the window |
| HTX | `mbp.refresh.20` | snapshot, on change | 20 | `ts` ms | 8/8 equal (ws age to 52 s) | server CLOSE (`htx ws 8`) 2-5 times per 9-12 h, 7 s outage each |
| BingX | `depth20` | snapshot, every ~10 s + on change | 20 | **always 0** (field is `timestamp`, code reads `ts`) | 8/8 equal | asks re-sorted ascending: correct |
| MEXC | `limit.depth.v3.api.pb@20` | protobuf snapshot every 0.5 s | 20 | sendTime ms | 5/8 equal (AAVE changing at 0.1-0.5 s) | 11 connections for 260 symbols |

Units: all prices/sizes are base-currency sizes on spot (no contract multipliers apply to these spot channels).
Crossed books are skipped by `build_row` (b2: about 1,479 skipped rows in 8.3 h outside the 3 dead routes).

**Book age at row time (b2, 400 sampled rows per route, all 874 routes with rows):**

| venue | routes | median age p50 (s) | median age p90 (s) | rows > 2 s | rows > 5 s | rows > 30 s | venue ts missing |
|---|---|---|---|---|---|---|---|
| KuCoin | 242 | 0.34 | 2.40 | 19.2% | 8.6% | 0.00% | 0% |
| MEXC | 257 | 0.23 | 0.45 | 0.1% | 0.0% | 0.00% | 0% |
| Bybit | 60 | 0.46 | 2.53 | 19.0% | 8.1% | 0.54% | 0% |
| OKX | 42 | 0.71 | 4.10 | 30.6% | 16.3% | 3.44% | 0% |
| Gate | 121 | 1.01 | 5.98 | 36.2% | 21.4% | 3.64% | 0% |
| HTX | 69 | 0.49 | 3.02 | 28.7% | 18.2% | 4.51% | 0% |
| BingX | 83 | 2.52 | 7.61 | 53.1% | 25.1% | 0.01% | **100%** |

Old books are mostly *quiet* books, not stale ones: every live comparison of an old websocket book (up to 52 s)
with the REST book found them identical. `book_got_at` is in every row, but a replay cannot tell "quiet" from
"disconnected"; replay3 does not read `book_got_at` at all. Oldest books in b2: HTX somiusdt 841 s, Gate LADYS
667 s. Clock: every venue's timestamp runs ~0.9 s ahead of local receipt (median); the local clock loses about
0.11 s an hour and Windows steps it once a day (b2: +1.31 s at 13:35:20 UTC, one row interval of 2.56 s;
b1: +1.95 s at ~13:30 UTC). The replay uses local receive times throughout, so only that step matters.

KuCoin events (`events/SYM.jsonl`): book lines `ts` = KuCoin ms, `rx` = local; trade lines `ts` = match `time`
ns // 1e6 ms; replay3 uses `rx` only (correct). Only token markets, not bridges, are logged.

## 2. Pools

- V3 (`slot0` sqrtPriceX96, `(s/2^96)^2 x 10^(d0-d1)`), V2 (`getReserves`), V4 (StateView `getSlot0`/`getLiquidity`
  by pool id; native ETH = currency 0x0, 18 decimals): verified. chain_check.py re-read 14 pools independently
  (separate eth_calls, own decimals, price also from the tick: agrees with sqrtPrice to <= 1 bp): recorded
  last price vs now 0.979-1.009, orientation right on all 14 (incl. V4 with native ETH, Aerodrome V2, Camelot V2,
  TraderJoe, a 8-decimal GMT pool, VIRTUAL-bridged AIXBT).
- No Solidly/Aerodrome/Camelot *stable* pool among the 166 V2 pools of b2 (pool_flags.py); none unclassified.
  Algebra pools (Camelot V3, QuickSwap, Thena: `globalState`, no `slot0`) would resolve to kind None and be
  dropped silently; V4 specs exist only for Ethereum (`STATEVIEW` has no other chain) and a V4 spec on another
  chain raises KeyError inside `PoolReader.read`, which removes *every* route of that chain (test).
- Triangular: `reference = pool price x bridge mid`; the bridge field equals the mid of the recorded bridge book on
  all 598 triangular routes (max deviation 0.0 bps); the bridge book's own age is not recorded.
- Pool vs exchange mid (b2, per-route median of |pool/mid - 1|): median 35.95 bps, p90 94.4, 78 routes > 100 bps,
  19 > 500 bps for most of the window. None is a units/orientation error (no 10^k factor, no inversion; chain
  re-reads confirm). They are: venue-specific premiums or different tokens on MEXC (ZKJ +3,593, GLQ +2,669,
  WMTX +2,608, CELL +2,450, MAME -2,042, SMARS +2,005 (10% tax), ELF -1,008, SIREN -653, PIG +627, TATSU -165 (5% tax));
  taxed tokens (Gate LUCIC +574, 4.5%; MEXC AIDOGE +802, 8%); and **dead pools whose price did not move all day**
  (BOBA x4 venues +866..+964: identical spot and L in every b2/b2b row, in-range depth $58.88; KuCoin SPK V4 USDC pool
  +1,496: unchanged, in-range depth $1.70 while SPK's ETH pool agrees with KuCoin to +0.4%; VISTA EtherVista -620;
  BingX TOWER Aerodrome CL -563).

## 3. Row timing (b2, full scan of 30 routes: one per venue x chain)

| measure | value |
|---|---|
| rows per route | 29,441-29,453 over 8.28 h |
| seconds with a row | 98.76-98.78% (gaps are global: all routes lose the same seconds) |
| gaps > 1.5 s / >= 3 s / >= 10 s | 219-220 / 60 / 0; max 9.0 s; clustered in RPC-slow episodes (e.g. 12:34-12:36) |
| row time after the tick (read latency of the slowest chain) | p50 0.223 s, p90 0.373 s, p99 0.475 s |
| last 15 min before the crash | 239, 199, 243 samples per 300 s; p90 latency 0.43-0.48 s |
| block repeats previous row | Ethereum 91.6%, Arbitrum 93.4% (L1 number), Avalanche 76%, Base 50.6%, OP 49.6%, BSC 0.1% |
| block goes backwards | Base 44 (1-3 blocks, load-balanced RPC), Ethereum 5, BSC 1, others 0 |
| duplicate seconds | 0 |

`block` is the block the state was read at (same multicall), except on Arbitrum. A failed chain read skips that
chain's routes for the second (no stale pool is written), but `asyncio.gather` makes every chain wait for the
slowest (4 s timeout x up to 3 URLs). Gas refresh (every 600 s) did not produce periodic gaps. L2 gas is
`eth_gasPrice x 150k` (no OP-stack L1 data fee): a small understatement.

## 4. Pool fee recorded vs charged (pool_flags.py, chain reads 2026-09-28 ~23:00 UTC)

Recorded below the chain (overstates profit):

| route | recorded | chain | b1 live net / notional / missing fee | b2 live net / notional / missing fee |
|---|---|---|---|---|
| CLANKER KuCoin tri (Base Uni V3) | 30 | 100 | $6.43 / $2,000.00 / $14.00 | $12.03 / $4,199.45 / $29.40 |
| DEUS KuCoin tri (Aerodrome V2) | 30 | 100 | $5.57 / $2,369.91 / $16.59 | $12.64 / $5,926.40 / $41.48 |
| MARSCOIN KuCoin (BSC Uni V3) | 30 | 100 | $3.50 / $2,666.98 / $18.67 | $17.09 / $7,776.78 / $54.44 |
| WLD KuCoin tri (Eth Uni V3) | 30 | 100 | $0.79 / $2,800.00 / $19.60 | $1.37 / $1,590.04 / $11.13 |
| 4STOCK KuCoin 0x90c3 (BSC Pancake V3) | 25 | 100 | $0.30 / $121.89 / $0.91 | $3.15 / $933.89 / $7.00 |
| PIN KuCoin tri (Eth Uni V3) | 30 | 100 | - | $1.66 / $248.12 / $1.74 |
| CARV (HTX, Bybit, MEXC; Base) | 1.6-2.6 | 4.2 | no trades | no trades |

(First order: with the right fee most of these trades would not fire at all, so the corrected result is about $0,
not the negative difference.) Uniswap V4 protocol fee, all 29 V4 routes: 5 bps on 30-bps pools, 10 bps on 1%
pools, 4 bps on 25-bps pools; on b2's V4 routes that traded, $27.93 on $56,000 of notional. ETHFI's V4 pool is
dynamic (lpFee now 0; recorded as an assumed 30).
Recorded above the chain (conservative): 1-bp BSC pools recorded at 25 on the scan copies (BingX XPIN, Bybit/BingX
CGPT, BingX/OKX CAT, MEXC STBL, Gate CESS, BingX TA), MEXC TRUST 24.5 vs 4, VIRTUAL (HTX, BingX) 4.51 vs 1,
MEXC AIDOGE Camelot 100 vs 50. Several Base V3 fees are fractional (21.74, 24.5, 30.39, 80.2 recorded; chain
20.9, 4.0, 30.03, 80.0): dynamic-fee pools, which need a per-second read.

## 5. Depth (depth_vs_liquidity.py, last row of each V3/V4 route in b2b)

In-range virtual reserve one side / synthetic half TVL over 558 V3/V4 routes: p10 0.458, median 1.340, p90 6.515
-- the synthetic model is conservative on most routes and wildly optimistic on a few: 26 routes < 0.25 (SPK V4 USDC
0.000, BOBA x4 0.003, BR 0.011, BLUAI 0.032, RION 0.057, NAORIS 0.093, CHECK x3 0.094 unverified, AGRS 0.102,
SPK V4 ETH 0.126, CESS 0.145-0.158, BTCMT, NEXO x3, FOREST, ARIA, CHIP ...). Most are protected by the depth cap
set at spec time; BOBA (cap $1,000, "verified") and the unverified ones are not. QuoterV2 now, BOBA/WETH 0.3%:
sell $10 -1,476 bps, $50 -4,605 bps, $300 -8,362 bps vs the recorded price (buy side +147..+174 bps).

## 6. The b2 crash and a week of runs

- Tail of b2.log: all 19 websockets report `CLOSED` (257) in the same 6 ms at 20:17:20 local (17:17:20 UTC),
  then a traceback that stops at `return future.result()`: the exception came out of `run()` (the session
  closed first), and the frames/message were never written. Last row in every route file 17:17:20. No partial
  last lines remain in b2 today (all 874 non-empty files end in parseable JSON). Windows: Volsnap 25 at 17:16:45
  UTC ("reduce the IO load"), no resource-exhaustion event; audit3's replay scripts were being edited/run then.
- Still unguarded in record.py: `h.flush()` for 877 row + 181 event files (lines 683-687), the gas refresh's
  success path, the status log line, `PoolReader.read` KeyError path (chain-wide), `resolve()` at start (no retry).
  An OSError on flush (disk full, AV lock) ends the recording. The launcher does not restart it.
- No memory growth found by reading: rows are not retained; Bybit dicts are bounded at 50 levels (probe); KuCoin
  `_seed` tasks are created without a kept reference (can be garbage-collected mid-run; harmless but sloppy).
- Disk (b2 + b2b, 11.9 h, scaled to 12 h): rows 77.3 MB per route (p90 85.2, max 100.6), events 31.7 MB per KuCoin
  token market (p90 99.2, max 271.5). 877 routes = 66.3 GB + 8.3 GB a day; 7 days = about 520 GB vs 262 GB free
  on C: today. At <= 250 routes a week needs about 150 GB.

## 7. Solana path

- record.py's Solana rows price the pool at Jupiter's aggregate USD price (5 s edge cache) with half-TVL depth;
  audit3 measured that this is not the executable price (NATIX $100 round trip -187 bps; at triggers exe vs
  aggregate +237/+45 bps). Do not use those rows as profit evidence.
- Rate: SolanaPrices alone <= 0.476 req/s (3+ chunks) or 0.2 req/s (1 chunk); jupiter_triggered alone: one shared
  2.2 s budget (<= 0.455 req/s); measured over 23.8 h: 10,283 quotes = 0.120 req/s + prices, max 17 quotes in a
  minute, 0 quote errors. Running both at once could reach ~0.93 req/s: never do it.
- jupiter_triggered: directions and sizes are right (buy_cex: token->USDC quote for the tokens bought; buy_dex:
  USDC->token for the notional, sold into bids); tests pass (4/4). Gaps: the quote's return time and the later
  book's age are not written; routes stop triggering when a (valid, quiet) book is older than 10 s; the quote
  count carried over from earlier days in the same --out file puts routes into 2-minute sampling from day 2
  (BUSY_AFTER=30); analyse_triggered's rule uses `exe` (trigger-time book), not `after` (the live order),
  and drops rows without an `exe` value; USDC is counted as USDT (~1 bp). `lite-api.jup.ag` answered today.

## Fixes to apply to the copy (must-fix first)

1. Fees from chain, in every row: V3 `fee()` read each second in the same multicall (dynamic-fee pools);
   V4 effective fee = protocolFee(direction) + lpFee - protocolFee x lpFee / 1e6 from `getSlot0` each second;
   Aerodrome/Velodrome V2 `factory.getFee(pool, stable)` at start; Camelot V2 the two fee percents in
   `getReserves` (per direction); Uniswap/Pancake/Sushi V2 by a factory-address table, else `fee_source: assumed`.
   Write `dex_fee_bps` (chain) and `spec_fee_bps`; log every mismatch at start.
2. Depth from the pool: write the in-range virtual reserves (x = L/sqrtP, y = L*sqrtP, in USD) every row, and have
   the replay use min(synthetic, in-range) until a tick-walking model exists; re-run depth_check at every daily
   start and drop or cap routes that fail.
3. Arbitrum block: `ArbSys(0x0000000000000000000000000000000000000064).arbBlockNumber()` (0xa3b1b31d) in the multicall.
4. Feed liveness: per connection, reconnect if no frame (data or pong) for 30 s; on any disconnect drop the
   connection's symbols from `latest` (or write `feed_epoch` / `book_valid`) until a fresh push or REST seed;
   REST-seed Gate (and every venue) after (re)subscribe as for KuCoin.
5. BingX: `ts = msg.get("timestamp")`.
6. Hardening: one try/except around the whole per-second body (flush, gas, status); free-disk check every 10 min
   with a clean stop below 30 GB; `faulthandler` to its own file; a heartbeat file; the launcher restarts the
   recorder into `<day>_partN` if it exits before the deadline; guard V4 specs to chains with a StateView;
   log and drop kind-None pools; retry `resolve()`.
7. Specs: normalise stable symbols (`USD₮0` on Arbitrum made 3 routes record nothing all day: Bybit LAVA,
   Bybit CORN, MEXC CORN); drop triangular specs without a bridge symbol at build time.
8. Record `bridge_got_at`/`bridge_ts`; record `t_mono` (monotonic) and log the KuCoin server-time offset hourly.
9. Per-chain sampling timeout (~0.9 s) so one slow chain does not delay all rows; or record `pool_read_at` per chain.
10. OKX: mark rows `levels_truncated` (5 levels) or switch to the incremental `books` channel with checksum.
11. Keep the week <= ~250 routes or compress rows (static fields repeat in every row); one output dir per day.
12. Solana: record via jupiter_triggered only; one output file per day; write quote-return time and later-book
    age; judge on `after`; count exhausted books / quote failures as failed triggers.

## Files

- `sample_rows.py` -> `b2_sampled_routes.csv`, `b2b_sampled_routes.csv` (400 / 200 rows per route: staleness,
  pool vs mid, bridge consistency)
- `full_scan.py` -> `b2_fullscan.jsonl` (`fullscan_pick.txt`: 30 routes) row timing, blocks, book-age runs
- `chain_check.py` -> `chain_check_out.json` (14 pools re-read independently + KuCoin mid)
- `pool_flags.py` -> `pool_flags_out.json` (stable flags, unclassified pools, V3 fee() vs spec)
- `depth_vs_liquidity.py` -> `depth_vs_liquidity_out.json`
- `ws_probe.py` -> `ws_probe_out.json` (7 venues x 2 quiet symbols, websocket vs REST); `bybit_probe.py` ->
  `bybit_probe_out.json`
- `reconnect_stale.py` (pre-drop books after the logged drops)
- `test_recorder_review.py` (5 tests, all pass = defects present: V4 KeyError kills a chain, BingX ts, OKX 5
  levels, spec fee in row / no bridge age, silent feed never detected)

Reproduce: `venv/Scripts/python.exe -m pytest audit4/review/recorder/test_recorder_review.py -q`;
`venv/Scripts/python.exe audit4/review/recorder/pool_flags.py audit3/recordings/b2/specs.json`;
`venv/Scripts/python.exe audit4/review/recorder/depth_vs_liquidity.py audit3/recordings/b2b`.
