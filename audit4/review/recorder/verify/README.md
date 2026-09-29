# Skeptic's check of the recorder review (audit4/review/recorder, R1-R13)

Status: DONE, 2026-09-29. Nothing was signed or sent, no keys were read, and nothing outside this folder was
written. Network use: about 60 public eth_calls in total, one 12-second BingX public websocket, and no KuCoin or Jupiter
calls.

## Verdicts

| id | verdict | one line |
|---|---|---|
| R1 fee from spec | CONFIRMED | Re-read on chain with my own calls, including historical blocks. The replay uses the row fee. CLANKER and DEUS fail with the right fee. |
| R2 depth = half TVL | CONFIRMED with corrections | BOBA is reproduced exactly. But audit3 had already rejected BOBA, and the in-range ratio is only a screen. |
| R3 Arbitrum L1 block | CONFIRMED with corrections | The wait is a median of 8.0 s (mean 8.4 s, p90 14 s), not about 12 s. Arbitrum routes barely trade, so the dollar effect is negligible. |
| R4 no feed watchdog | CONFIRMED | Code, test and Gate figure reproduced. 21 of 36 stale Gate books had a different best bid/ask when refreshed. |
| R5 crash / unguarded | CONFIRMED with corrections (cause still unproven) | Flush and resolve() are unguarded and nothing restarts the recorder. But gas refresh is inside a try, and pool-read exceptions are caught by gather(return_exceptions=True). |
| R6 BingX ts | CONFIRMED | Live probe: the field is `timestamp`. Every sampled BingX row has book_ts 0. |
| R7 OKX 5 levels | CONFIRMED with corrections | The 31.6% is reproduced exactly. But the replay sizes each trade to the crossing levels, so the books are not "treated as exhausted". Effect is probably about $0. |
| R8 USD₮0 | CONFIRMED | On-chain symbol is 'USD₮0'. 3 route files are 0 bytes. |
| R9 StateView / Algebra | CONFIRMED with correction | The KeyError drops the whole chain and is logged only at DEBUG. But kind-None pools are counted in the INFO resolve line, so they are not dropped "without notice". |
| R10 wall clock | CONFIRMED with corrections | The step is +1.31 s at 13:35:20 UTC. Drift is about 0.05 s/h, not 0.11. The "venue 0.9 s ahead" is the local clock lagging. |
| R11 slowest chain | CONFIRMED | Reproduced: 98.78% of seconds covered, 220 gaps > 1.5 s, 60 gaps of 3 s or more, max 9.01 s. |
| R12 Solana harness | CONFIRMED, with a measured effect the review lacked | Judged on `after`, bingx:VINE-USDT:solana (one of audit3's 16 passes) fails: exe +$0.91, after -$1.88 over 43 triggers. Points (3) and (5) had no effect in this file. |
| R13 no units errors | CONFIRMED | 80 random b2b routes: median 28.5 bps from the mid, p90 125 bps, no 10^k factor. BOBA's recorded spot equals the chain value exactly. |

## Evidence

### R1: the pool fee comes from the spec, not the chain
- `chain_fee_check.py` (output in `chain_fee_check_out.json`) makes a plain eth_call per pool. `fee()` results:
  - CLANKER 0xC1a6 (Base) returns 10000 (100 bps); the spec says 30.
  - MARSCOIN 0xEEE6 returns 100 bps; spec 30.
  - WLD 0x8418 returns 100 bps; spec 30.
  - PIN 0x241f returns 100 bps; spec 30.
  - 4STOCK 0x90c3 returns 100 bps; spec 25.
  - Controls match their specs: MARSCOIN 0x14ca 25, 4STOCK 0x2Fe1 25, BOBA 30.
- DEUS 0x3E97: stable() = 0 and the factory is 0x420dd381. `getFee(pool,false)` returns 100 (Aerodrome's unit is bps). The same 100 comes back at Base blocks 51,869,338, 51,882,138 and 51,898,338 (b1 and the b2 start), so it applied during both recordings. A V3 fee() never changes.
- The scanner's own specs for CLANKER (mexc/htx/bingx, same pool) already carry 100. Only the KuCoin engine-table spec has 30.
- replay3 takes the fee from the row: replay3.py:93, 171, 435 and 955. `fee_source` in run_batch.py:49-62 is the withdrawal fee, not the pool fee.
- The notional, recomputed from `b1.json`/`b2.json` cell `live_ioc_inv1000`:
  - CLANKER b1: $2,000.00 notional, net $6.43. The missing 70 bps is $14.00.
  - CLANKER b2: $4,199.45 notional, net $12.03. The missing 70 bps is $29.40.
- V4 protocol fee:
  - StateView getSlot0 now returns protocolFee 2048500 on 30-bps pools and 4097000 on the 99-bps WLFI pool.
  - eth.drpc.org gives the same 2048500 at Ethereum blocks 26,040,000 and 26,070,000.
  - b2's traded V4 notional is $55,998.47, so the missing fee is about $28.
  - QNT dominates that notional and is already at -$140.34. No V4 verdict changes.
- Extra evidence the review did not cite:
  - `make_v4_specs.py:80` decodes getSlot0 and throws away the protocolFee field.
  - `depth_check.py:72` reads the pool's `fee()` and prices its model and quotes with it, but never writes it back to `fee_bps`. The right fee was in hand at spec time.
- Route count: 9 routes are below chain (CARV counts 3 routes), not 8.

### R2: V3/V4 depth is half the static TVL
- BOBA 0x256b, my own QuoterV2 calls now:

  | size | sell (vs mid, incl. fee) | buy |
  |---|---|---|
  | $10 | -1,457 bps | -145 bps |
  | $50 | -4,568 bps | -150 bps |
  | $300 | -8,342 bps | -171 bps |

  The recorded spot 8.350796549296235e-06 and L 7,593,757,276,511,975,929 equal the chain values exactly.
- BOBA's liquidity history (eth.drpc.org):
  - L was 7.59e18 at blocks 26,040,000 and 26,055,000.
  - L was 1.52e22 at 26,070,000 (09-27 16:31 UTC).
  - L was back to 7.59e18 at 26,074,000 (09-28 05:56 UTC).
  - So depth_check "verified" a deep pool, and the pool was shallow for all of b2.
- Corrections:
  - audit3's final table rejected all four BOBA routes ("standing gap, other venues disagree"), so no audit3 pass depends on BOBA.
  - None of the 16 passes is a V3 route with a ratio below 0.25: CLANKER 0.45, XCX 0.46 (capped at $50), LINGO 1.00. The rest are V2 or Solana.
  - A small in-range L next to deep ticks costs at most the distance to the tick edge. BR has ratio 0.011, but depth_check measured -3.9 bps at $10. So the 26-route count is a screen, and "min(synthetic, in-range)" would be over-strict.

### R3: the Arbitrum block number is L1's
- The same second on Arbitrum:
  - `eth_blockNumber` returns 509,851,478.
  - `ArbSys.arbBlockNumber()` (a3b1b31d) returns 509,851,484.
  - Multicall3 `getBlockNumber()` returns 26,079,111, while Ethereum's own block number is 26,079,112.
- `arb_blocks.py` on htx_rainusdt_arbitrum (b2), using replay3's `_landing` rule with a 2 s latency:
  - 93.35% of rows repeat the previous block.
  - The block changes every 15.0 s (median).
  - The landing wait is 8.01 s at the median, 8.4 s mean, 14.02 s at p90 and 30 s at most.
  - On BSC the same wait is 2.56 s.
- b1/b2 Arbitrum routes barely trade:
  - The largest is htx:magicusdt, where the engine kept $14.46 of $14.89 decided even with the delay.
  - The effect on audit3's results is negligible.

### R4: no liveness watchdog on the feeds
- ws_venues.py:281-284: a receive timeout just continues, and `latest` is never cleared. The reviewer's 5 tests pass.
- `reconnect_stale.py` reproduces the Gate figure: 37 of 121 routes, median 13 s, max 134 s.
- `reconnect_changed.py`: of the 36 distinct Gate symbols still stale, 31 had a different top 5 and 21 a different best bid/ask when the first refresh arrived. Pushes only come on change, so part of that difference arose after the reconnect.
- KuCoin is handled: `_seed` re-seeds by REST any symbol with no push since resubscribing.

### R5: the recorder dies on anything outside the per-route guard
- Unguarded and confirmed:
  - `h.flush()` at record.py:683-687.
  - `resolve()` at :568.
  - Opening the files.
  - `start_batch2.ps1` launches once and never restarts.
- Wrong in the review:
  - The gas refresh (:621-630) is entirely inside try/except.
  - Pool-read exceptions come back through `asyncio.gather(..., return_exceptions=True)` (:631-642). They drop that chain's rows (R9) but do not end the recording.
- The b2 traceback was produced by the old file (line 721, where the file is now 732). That version had no per-route try, so a per-route exception, as audit3 assumed, is as likely as an OSError on flush. The cause is not proven.
- Disk: rows 43 GB + 19 GB and events 5.7 GB + 2.1 GB over 11.9 h. 257 GB free on C:.

### R6: BingX book_ts is always 0
- Live BingX websocket, BTC-USDT@depth20:
  - Message keys: code, data, dataType, success, timestamp. There is no `ts`.
  - Data keys: asks, bids, lastUpdateId.
- In b2, all 200 of the first rows in each of 5 BingX files have book_ts 0.

### R7: OKX books are 5 levels
- The b2 OKX rows have 5 levels a side. My sampling of 2,478 rows across all 42 OKX files gives 31.6% with a side under $300.
- replay3.py:977-1001 sizes each trade to `crossing_notional`, i.e. the levels that beat the target price, and caps it at $300 / max_notional. Truncation matters only when the crossing run goes past level 5, so R7 is not proven to cost any trades.

### R8: USD₮0 is not a stable
- The Arbitrum `symbol()` of 0xfd086bc7 is 'USD₮0'; STABLES (make_specs.py:30) has only 'USDT0'.
- The 3 specs are triangular with bridge_symbol None; `build_row` returns None (record.py:476-477).
- The 3 files are 0 bytes.

### R9: StateView only on Ethereum; Algebra pools unresolved
- Confirmed by code (record.py:71-73, 188-191) and by the test.
- The per-second failure is logged at DEBUG (:640), so it is invisible in the INFO log.
- Kind-None pools are counted in the INFO line (:569-570). b1 and b2 show `None: 0` on every chain.

### R10: row times use the wall clock
- mexc_MANAUSDT_ethereum (b2):
  - At 13:35:20 UTC one row interval is 2.562 s, and the venue-minus-local offset goes from 1.163 to -0.147.
  - Hourly medians: 0.933, 0.990, 1.038, 1.098, 1.135, then after the step -0.097, -0.039, 0.016.
  - So the drift is about 0.05 s/h, not 0.11 s/h. After the step MEXC's timestamp is behind local receipt, as it should be.
- Every replay time is local, so only the step matters.

### R11: every chain waits for the slowest
- bingx_AGT-USDT_bsc: 29,453 rows, 98.78% of seconds covered, 220 gaps > 1.5 s, 60 of 3 s or more, max 9.01 s (at 17:09:00 UTC).

### R12: the Solana trigger harness
- jupiter_triggered.jsonl:
  - 10,283 quotes over 23.76 h, which is 0.120 req/s.
  - It is one file from 09-27 21:14 to 09-28 21:00: 2,040 quotes on 09-27 and 8,243 on 09-28.
- The rule is `analyse_triggered.py:60` `passes_rule = n >= 10 and sum(exe) > 0`.
- Of the 8 Solana passes, 7 stay positive on `after`:
  - CARDS: $12.41 and $21.22
  - EYE: $56.98
  - FWOG: $12.75
  - CLOUD: $109.16 and $46.18
  - payai: $55.27
- **bingx:VINE-USDT:solana: exe +$0.91 but after -$1.88 (43 triggers, 49% positive), so it fails on the live order.** audit3 lists it as PASS (final_table.md:915).
- Rows without `exe_profit`: 0 on every route, so point (5) had no effect in this file.
- Point (3) is a latent hazard for a reused file.

## Missed by the review
1. **The fee was already in hand and was thrown away** (a suspicion only of process, the code is proven):
   - `depth_check.py:72` reads `fee()`, uses it for the model and the quotes, and never updates `fee_bps`.
   - `make_v4_specs.py:80` decodes `protocolFee` and discards it.
   - Fix: write the chain fee back at spec time too, and refuse a spec whose fee differs from the chain.
2. **Jupiter "executable" is a quote at trigger time, not a landed swap** (suspicion):
   - jupiter_triggered.py:221-236 compares the quote's `outAmount` (the expected amount, not the slippage-bounded minimum) with the book.
   - Nothing models the 1-2 s until a Solana swap lands. The project's own measurements show reversal gaps close within 2 s.
   - Routes whose exe per trigger is near zero, like VINE ($0.02 per trigger), are within that noise.
3. **V2 fees on non-Aerodrome forks are not verified** (suspicion):
   - kucoin:DEUS-USDT:base pool 0x58dB is labelled aerodrome, but its `factory()` is 0xf8f2eb49…, not Aerodrome's, and `getFee` reverts.
   - The 30 bps assumed there is unverified. The review's fix table would call it `assumed`, which is the right label.

## Files
- `chain_fee_check.py` → `chain_fee_check_out.json` (R1, R3 chain reads)
- `arb_blocks.py` (R3 landing wait)
- `reconnect_changed.py` (R4: did the stale books differ)
- Inline commands in this session: BOBA QuoterV2 and history, V4 protocolFee history, the V4 notional sum, the OKX depth sample, the BingX probe, the clock offsets and the Jupiter exe/after table.
