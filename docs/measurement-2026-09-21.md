# What a taker actually faced: the 1-second measurement of 2026-09-21

Recorded by `scripts/measure_taker_reality.py` from 12:58 to 15:57 UTC
(15:58 to 18:57 Istanbul), 10,439 samples per route, one per second, for the
six routes that carried the earlier runs' profit and were routable that day
(DEUS was not). Raw series: `out/taker_reality_1.jsonl` (62,634 rows, not in
git; keep it). Public endpoints only.

The recording had one defect, corrected in this analysis: the tool priced
the taker condition at the venue table's DEX fee, not the pool's declared
fee. BR's pool charges 1% (table 0.25%); AKE, UB, HANA and RAIN charge 0.01%
(table 0.25% or 0.30%). The tool now uses the declared fee and records
enough per row to replay profit automatically.

## Edge and the corrected taker condition

| route | class fee after KCS | declared DEX fee | break-even at $300 | top-of-book gap p50 / p90 / p99 | condition met at 6 s cadence |
|---|---|---|---|---|---|
| AKE | 24 bps | 1 bp | ~56 bps | 18 / 33 / 58 bps | 7 times in 3 h |
| BR | 16 | 100 | ~122 | 48 / 94 / 112 | never |
| COQ | 16 | 30 | ~131 (thin KuCoin book) | 31 / 89 / 120 | 3 times |
| HANA | 24 | 1 | ~36 | 30 / 37 / 43 | never |
| RAIN | 24 | 1 | ~65 | 12 / 35 / 55 | once |
| UB | 16 | 1 | ~25 | −2 / 6 / 11 | never |

BR's standing gap (open 24% of the time at the wrong fee) is the pool's own
1% fee: nobody arbitrages it because nobody can.

## What happens after a gap opens

Pool move toward closing after the condition was met, in bps (+ is adverse):

| route | n | +2 s | +4 s | +6 s | +15 s |
|---|---|---|---|---|---|
| AKE | 22 | mean +135, median +111, p90 +231 | +163 | +162 | +149 |
| BR | 2,516 | +1.7 (median 0) | +2.7 | +3.6 | +7.3 |
| COQ | 18 | +0.8 (median 0) | +0.8 | +1.6 | +14.9 |

AKE's gaps are reversal spikes: a swap moves the pool, the exchange does not
follow, and the pool is back within a block or two. A transaction sent when
the gap is seen lands after it has closed. The whole reversal happens inside
2 s, so a drift model that scales a 6 s follow-up down to 2 s by the square
root of time (93 bps) or linearly (54) understates it; the model now charges
the follow-up move in full for any latency shorter than the follow-up
interval.

Of the book levels a fill would have taken, still present 6 s later: AKE 7%
of levels (3% of notional), BR 13% (16%), COQ 33% (20%). The venue sequence
was unchanged across 6 s in 0% of windows on BSC and 3% on Avalanche. The
KuCoin books churn; the book memory subtracts little at these hours and the
sequence refusal almost never fires.

## What each opportunity would have paid

CEX leg against the book at the instant, DEX leg at the pool price one chain
latency later (2 s BSC and Arbitrum, 4 s Avalanche), at the corrected fees,
the route's slippage at $300, its gas and its depth ceiling; one trade per
polling cycle. "Decided" is the same cycle priced with no latency, which is
what every run before the audit booked.

| route | cadence | trades | decided | delivered | won | per hour |
|---|---|---|---|---|---|---|
| AKE | 6 s (the engine) | 7 | +$13.59 | +$4.55 | 57% | +$1.52 |
| AKE | 1 s | 21 | +$39.56 | −$10.92 | 14% | −$3.64 |
| COQ | 6 s | 3 | +$1.12 | +$1.05 | 100% | +$0.35 |
| COQ | 1 s | 6 | +$2.56 | +$2.30 | 100% | +$0.77 |
| BR | 1 s | 1 | +$0.59 | −$0.23 | 0% | −$0.08 |
| RAIN | 6 s | 1 | +$0.05 | +$0.05 | | +$0.02 |
| HANA, UB | | 0 | | | | |

The seven AKE trades the engine would have taken: three won roughly what
they decided, two turned from a $2.52 and a $1.50 win into a $1.16 and a
$0.83 loss, one went from $2.61 to $0.05, one small one lost. Polling faster
loses more: a one-second poller catches the spikes at their peak.

Total across the six routes at the engine's cadence: about $5.65 in three
hours on eleven trades, over six routes each holding $1,000, before book
memory, participation limits, transfer costs and failed transactions, all of
which can only lower it. The uncertainty on that number is larger than the
number.

## What this window cannot say

Three hours, one afternoon, not the 09:00–12:00 UTC window that carried a
third of the 16.8-hour run's profit. Eleven trades. It says with confidence
that AKE's opportunities are reversals faster than our execution and that
four of the six routes do not clear their corrected costs; it does not give
a rate of profit that could be relied on either way.
