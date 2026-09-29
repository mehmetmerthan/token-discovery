# Skeptic's verification of the replay3 review (audit4/review/replay3)

Status: final (2026-09-29).

Source checksums match the reviewer's `source_md5.txt`. The reviewer's 9
tests pass; this folder's 5 tests pass:
`venv/Scripts/python.exe -m pytest audit4/review/replay3/verify/test_verify.py -q -o addopts="" -p no:cacheprovider`.
The reviewer's rerun totals (`results/b1_rerun*.json`) re-sum to the
figures in their table (checked for every variant).

## Verdicts

| id | verdict | why |
|---|---|---|
| F1 | confirmed, with corrections | defect is real, and no EVM route earns 2x the fee (the best Sunday EVM route realised $80.66), so ETH/BNB-bridged quote buckets never refill. But the figures are wrong: b1's ETH is $2,714.69, BNB $781.20 (`f1_fees_b1.txt`); KuCoin Ethereum routes carry 5.5 USDT x ETH = $14,930 median, up to $23,542.83; Avalanche routes carry $11.01 and CAN refill, so "every EVM triangular route" is too broad. The reviewer's fix uses KuCoin's bridge fee as a proxy for every venue. |
| F2 | confirmed | `scripts/live_once.py:176` (`--slippage-bps` 50) and `:417` pass `min_out_raw(quote, 50)` (`arbsim/live/once.py:379-383`); `cycle.py:12-16` says a revert costs gas only. replay3's `hedge_ioc` has no such limit. The patch's revert branch is correct in the read-through (no inventory move, no impact, no memory, gas charged). |
| F3 | confirmed as a deviation; reviewer's central "touch" figure overstated | The walk differs from the live code (halt and hold). But the reviewer's `touch` values the remainder at `bids[0]`/`asks[0]` of the book **before** our IOC: when the IOC emptied the top level and stopped at the next one, the remainder is priced on the level we just emptied, at or better than the IOC's own limit, i.e. the halt costs nothing (`test_f3_touch_equals_no_halt_when_ioc_filled_top`). A corrected variant `next` (the remainder at the best level left after the IOC, with fee) on the 8 routes carrying most of the effect: touch - orig $477.37, next - orig $396.16 (gate READY $49.52 touch vs $33.07 next; mexc CREPE1 $20.51 vs $8.30; mexc EACC -$39.42 vs -$64.80). Also: the live code stops trading after a halt, and replay3 keeps trading; a faithful "hold" model would remove later trades too, so the direction is not purely "understates". |
| F4 | confirmed, with corrections | The IOC does leave at `later.t + 0.3` s, a median 5.0 s after the decision (reproduced). But the pool price that row lands on was fetched a median 4.24 s after the decision (p10 2.24, p90 6.24; `f4_obs_times.txt`), and on CLOUD it equals the decision's price 86% of the time (edge-cached). replay3's timing is internally consistent (pool at ~4.2 s, book at ~5.3 s); the reviewer's fix (book at 2.3 s, pool still at ~4.2 s) is the reverse mismatch. The +$334 Sunday effect is therefore an estimate, not a correction. |
| F5 | confirmed | b1 row for MET\|triangular\|solana: `"strategy": "two_point", "bridge": 1.0, "bridge_taker_fee_bps": 0.0`, spec too; `run_batch.py:123` makes it triangular and `replay3.py:170` turns 0 into 10 bps. Aggregate effect small (-$8.63 vs -$6.49) and mixed per route (PENGU: -$0.95 as triangular vs -$3.63 as two-point). |
| F6 | confirmed | `jupiter_match.py:58` uses `rids[0]`; specs give MEXC/Bybit/OKX MET 100 bps vs the source route's 30 bps, so the mint excess is 70 bps off for them. Per-route recomputation is the right correction. |
| F7 | confirmed, with corrections | Numbers reproduce with an independent script (`f7_check.py`). But per route the rule's picks earn more on Monday (mean $3.15, median $3.04) than the gate-only failures (mean $1.96, median $0.78); two gate-only routes carry $75.29 of $144.92, and one of those is a standing gap on Monday. It is a selection-rule critique, not an understatement of any figure; the rule was pre-registered. |
| F8 | uncertain | Sensitivity numbers are real, but the 2,000 s half-life is a measured value (slowest recovery of others' moves, CLAUDE.md). Nothing shows these thin pools recover in 300 s; where our flow is the only arbitrage flow, recovery could be slower. |
| F9 | refuted as a defect | The retention is the engine's documented rule ("a taken level stays reduced while it stands ... keeps subtracting from a level that grows", CLAUDE.md), adopted after the re-scan found a grid market maker's re-quoted order being re-eaten. The recorded book never contains our fills, so a level still shown is not evidence it was refilled after us. Sensitivity only. |
| F10 | confirmed | variant totals re-sum from the reviewer's JSON. |
| F11 | confirmed | `final_table.py:188` uses engine notional (AIXBT b2 $21,103.23 vs verdict cell $12,996.17); `:216,237` count 5 buckets by id; `:87` reads `trade_log_live` (unbounded `live_ioc`); b2 has 54 traded routes with tax "none", 6 fail on it alone ($79.42), none recorded in b1. |
| F12 | confirmed | `replay3.py:1034` walks the decision book from the top for the kept notional; walking from the top is always at least as good as the kept fills (`test_f12_top_of_book_repricing_is_an_upper_bound`). Strict cells only. |

## Missed by the reviewer

- M1 (proven, affects the review's headline): the `touch` and `fair_touch`
  rows of the review price an unfilled remainder on the pre-IOC touch (see
  F3). `fair_touch` is the review's "central" figure (Sunday $2,567.60,
  PROFITABLE 52 / $1,041.12; Monday $1,216.16). Corrected totals, all 428
  Sunday routes (`b1_next_all.json`, `b1_next_summary.txt`):

  | Sunday b1, 9.0 h | reviewer | corrected (`next`) |
  |---|---|---|
  | F3 alone, all routes | touch $627.04 | next $361.93 (orig -$230.73) |
  | F3 alone, PROFITABLE | 51, $816.44 | 51, $761.35 |
  | combined, all routes | fair_touch $2,567.60 | fair_next $2,338.93 |
  | combined, PROFITABLE | 52, $1,041.12 | 52, $1,001.41 |
  | combined, de-duplicated | 43, $903.15 | 43, $868.95 |

  | Monday b2+b2b, 12.0 h | reviewer | corrected (`next`) |
  |---|---|---|
  | F3 alone, all routes | touch -$304.76 | next -$473.92 (orig -$1,285.73) |
  | F3 alone, PROFITABLE | 39, $257.36 | 38, $224.91 |
  | combined, all routes | fair_touch $1,216.16 | fair_next $1,020.91 |
  | combined, PROFITABLE | 38, $252.34 | 37, $227.40 |
  | combined, de-duplicated | 32, $233.52 | 31, $212.02 |

  Monday was re-run on the 232 routes whose orig cell halted
  (`b2_halt_ids.txt`, both recording directories; orig, touch and
  fair_touch match the reviewer's file on all 232); the other 227 routes
  take the reviewer's touch figures (they have no halts in orig; 19 halts
  in their fair_touch cells are left at the touch value, so fair_next is
  slightly high). Two-day pass counts were not recomputed.

  In 966 of 2,024 halts priced (48%) on Sunday, and 799 of 1,808 (44%) on Monday, the IOC had already emptied at least
  one level, which is exactly the case where `touch` books the remainder
  at the IOC's own fill price. The review's F3 improvement over orig
  shrinks from $857.77 to $592.66 on all routes, and its PROFITABLE gain
  from $128.84 to $73.75. The review's direction (understates) survives;
  the size is about a third smaller on all routes and 43% smaller on the
  PROFITABLE set.

## Files

- `f1_fees.py` / `f1_fees_b1.txt`: quote withdrawal fee per triangular route class in b1.
- `f4_obs_times.py` / `f4_obs_times.txt`: Solana landing row vs price fetch time.
- `f7_check.py` / `f7_check.txt`: independent out-of-sample check.
- `replay3_verify.py`: the reviewer's patched copy plus `halt_mark="next"`.
- `rerun_verify.py`, `summarise_verify.py`: reruns with `next`/`fair_next`.
- `f3_next_b1.json` / `.log`: the 8-route comparison.
- `test_verify.py`: 5 tests.
