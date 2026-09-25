# Phase 0 baseline (2026-09-25, branch `independent-audit`)

Interpreter: `venv\Scripts\python.exe` (Python 3.10). Secrets unset for every child process.

## Test suite and selftest

| check | result | evidence |
|---|---|---|
| `python -m pytest -q -o addopts=""` | 1,720 passed in 74 s, exit 0 | `audit2/pytest_baseline.log` |
| `python -m arbsim selftest` | all 8 check groups pass (paper's worked example, Eq. 7, Eq. 34, Fig. 1, sizing) | `audit2/selftest_baseline.log` |

## Raw recordings (`audit2/inventory_raw.py`, output `audit2/raw_inventory.json`)

| file | rows | window (UTC) | span | routes | notes |
|---|---|---|---|---|---|
| `out/taker_reality_1.jsonl` | 62,634 | 2026-09-21 12:58:03 to 15:57:59 | 3.00 h | BR, UB, AKE, RAIN, HANA, COQ | old schema: no per-row dex fee, gas, latency or depth cap; max gap 6.4 s |
| `out/taker_reality_final.jsonl` | 213,830 | 2026-09-22 19:33:30 to 09-23 07:33:30 | 12.00 h (night) | MUBARAK, AKE, TOKEN, AIOZ, POP | WOD absent; one 15 s gap at 06:02; gas recorded at $0.15 |
| `out/taker_reality_pop_day2.jsonl` | 40,501 | 2026-09-24 09:53:14 to 21:23:13 | 11.50 h (day) | POP | 897 gaps over 1.5 s, one of 17 s at 16:38; gas $0.006 |
| `out/blocks_final.jsonl` | 419,211 | 2026-09-23 10:42:03 to 18:31:49 | 7.83 h (day) | UB, AKE, MUBARAK, TOKEN, AIOZ, HANA, POP | blocks 123,550,898 to 123,613,508; 59,889 distinct, 2,722 missing (4.3%); one 356 s gap at 17:09 |
| `out/venues_day1.jsonl` | 217,220 | 2026-09-23 22:27:01 to 09-24 21:26:37 | 22.99 h | 8 venues | 1-minute samples; one 179 s gap at 09:33 |
| `out/persist2.jsonl` | 10,722 | 2026-09-19 22:30 to 23:00 | 0.50 h | 6 | |
| `out/dc_universe.jsonl` | 16,398 | 2026-09-19 18:03 to 18:43 | 0.66 h | 63 | 126 unparseable lines; 1,423 negative time steps (interleaved routes) |
| `out/dc_confirmed.jsonl` | 224 | 2026-09-19 17:57 to 17:59 | 0.04 h | 7 | |

No exact duplicate lines in any file. Every row parses except the 126 in `dc_universe`.
Half of the POP rows repeat the previous KuCoin sequence number (22,640 of 42,766 in the night file; 20,772 of 40,501 on day 2): the book was idle, not cached (books with equal sequence are identical).

The window claims in `CLAUDE.md` hold: the "final" 12-hour recording is a night run, the block file is 7.8 daytime hours with a 356 s outage, day 2 is daytime.

## C1 arithmetic (`runs/real1`)

Sum of `profit_usd` over the 174 rows of `runs/real1/trades.jsonl` = $69.68, printed as "simulated net profit"; the TRAVEL$ column of the same report sums to $39.76 and is described as "taken from profit" although the headline never subtracted it. Net = $29.92. Confirmed from the files.

## Live checks done directly (2026-09-25 12:37 UTC)

- BSC `eth_gasPrice` 0.05 gwei, BNB $778.90: $0.0058 per swap at 150k gas ($0.0045 at 116k, $0.0064 at 164k). C8 confirmed.
- POP/USDT pool `fee()` = 100, i.e. 1 bp. Recorder's `dex_fee_bps` = 1.0 agrees.
- KuCoin POP-USDT: class 3 (`takerCoefficient` 3), 24 h turnover $49,625, which is under the $50,000 discovery floor, so today's recorder dropped POP; recorded separately through `audit2/record_pop.py` (floor lowered to $10,000 for that process only).
- KuCoin POP BEP20: deposits and withdrawals open, withdrawal fee 700 POP, minimum 1,400, 60 confirmations (15 pre-confirms).
