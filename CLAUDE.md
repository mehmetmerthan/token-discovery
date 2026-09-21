# arbsim — handoff notes for any session working on this project

CEX↔DEX arbitrage simulator (KuCoin vs EVM AMM pools), after Schwertfeger &
Vogt 2026, *Journal of Banking and Finance* 188, 107721
(`arbsim/docs/strategy.pdf`). The paper's model is implemented in `arbsim/`
with equation numbers cited in docstrings, and `python -m arbsim selftest`
replicates the paper's worked example (8 check groups; must stay green).

## Hard constraints — read before anything else

- **Simulation only.** The user's standing instruction: no real swaps, no
  real money. Live execution code exists (`arbsim/live/`) but is **unarmed**
  and must stay that way until the user explicitly authorises a live test
  and supplies keys themselves. Never set `armed=True`, never add an
  `--arm` path, never fund anything. `armed` is now fixed at construction
  on both traders and cannot be flipped afterwards.
- Keys come from the environment only (`ARBSIM_EVM_PRIVATE_KEY`,
  `KUCOIN_API_*`). Never read them from config, never log them, never ask
  the user to paste one into the chat.
- `scripts/rehearse_live.py` runs the whole live path against the real
  chain and stops before broadcasting; it has no arming flag by design.

## Where things stand (2026-09-21, after the independent audit)

The audit is in `docs/audit-2026-09-21.md`. Read it. Its headline: every
run before commit `b96ffda` booked money the venues would not have paid,
in four ways, all now fixed on `main`:

| finding | fix (commit) | effect on the old numbers |
|---|---|---|
| KuCoin charges by symbol class; 13 of the 17 traded symbols are class 2/3 (16–24 bps a leg), the simulator charged 8 bps on all | fees read from the ticker every tick (`3f74c02`) | full24 ledger $554.62 → $469.64; 69 trades under the floor; break-evens up 8–16 bps |
| a triangular buy-DEX-sell-CEX cycle never bought the bridge back: one exchange leg short on 300 of 682 trades | bridge repurchase, Eq. 40–43 (`3f74c02`) | about 8 bps more cost on those trades |
| the same resting KuCoin order was eaten again on the next cycle; up to 55% of AKE's and 45% of COQ's profit was follow-up fills | own-fill book memory + sequence refusal (`d19a463`) | unknown until measured; the report now counts it |
| drift was a coin flip although open gaps close; favourable drift could exceed the widest observed gap (the ZAMA trade) | conditional drift from follow-up chain reads (`8b3e8de`), cap (`d19a463`) | lowers profit where gaps close |

Also fixed: own price impact carried into the next cycle (`d19a463`);
depth audited from the chain in both directions with a TraderJoe quoter
so COQ is measured (`f13fffa`); two-way inventory rotation with delays,
minimums and fees taken from profit (`4697de5`); per-trade counterfactuals
and a "REALISM ADJUSTMENTS" report section (`aa70dd2`).

**No run on the fixed build has finished yet.** `runs/audit-smoke` (20
min, 6 s, 2026-09-21 12:00 UTC) was the machinery check. The numbers in
`runs/full24` and `runs/long1` are the pre-audit ones and are wrong in the
ways above; keep them as evidence, do not quote them as results.

## What has been verified against reality (not just unit-tested)

- KuCoin's per-symbol fee coefficient (`takerCoefficient` 1/2/3 in
  `allTickers`): AKE, HANA, DEUS, RAIN, XPIN, TAG, DGAI, NUMI class 3; COQ,
  UB, VVV, BR, AIOZ class 2; bridges class 1. 213 of 833 USDT markets are
  class 3.
- The COQ/WAVAX pool's `factory()` equals JoeRouter02's `factory()`.
- AKE-USDT's level-2 sequence advances ~330/s and half the top-20 ask
  levels survive one second (one sample, midday UTC).
- Model swap output vs real routers: within ~1 bp on 54 of 57 pools
  (`scripts/measure_depth_curve.py`); with the chain-priced two-way audit,
  ZAMA and SUSHI fail at the $25 floor and BR is capped at $50.
- BR's gap decays after opening: −0.6 bps at 2 s, −1.8 at 6 s, −9.4 at
  30 s (mean, n=902, `out/persist2.jsonl`). AKE's is unmeasured.
- All five V3 swap-router addresses: `factory()` matches real pools. Pool
  fees are read from chain (the table was wrong for 49 of 128).

## What to run next, in order

1. **Measure the market at 1 s during the active window** (09:00–12:00
   UTC, i.e. 12:00–15:00 Istanbul time; hour 11 UTC carried a third of
   full24's profit). About 3 h, public endpoints only:
   ```
   python -m scripts.measure_taker_reality --tokens AKE,COQ,UB,HANA,DEUS,RAIN,BR --duration 10800 --output out/taker_reality_1.jsonl
   python -m scripts.analyse_taker_reality out/taker_reality_1.jsonl
   ```
   Send back the printout. It answers, per route: does the gap close in
   the 2–4 s a transaction takes (conditional drift sign), are the levels
   a fill took still there 6 s later (book memory), how often the book is
   literally unchanged. If the closing mean is materially larger at 2 s
   than the square-root scaling of the 6 s figure implies, switch the
   drift model's mean to linear scaling (`arbsim/sim/drift.py`).
2. **First full run on the fixed build**, same interval as full24:
   ```
   python -m arbsim run --duration 43200 --interval 6 --evm-only --checkpoint-interval 3600 --output runs/real1
   ```
   12 h. Send back `runs/real1/report.txt`, `trades.jsonl`, `routes.csv`.
3. **Second run on a later day**, identical command into `runs/real2`.
4. **Verdict per route, never pooled.** A route counts only if its
   realistic profit is positive with at least 30 trades in both runs.
   Warning signs to print beside it: one-direction share, follow-up share,
   win rate, hour concentration, top-10-trade share. If nothing passes,
   the answer is no, and the REALISM ADJUSTMENTS table says which term
   removed the profit.

## Assumptions the result still rests on (list them with any figure)

Taker fills at the visible level-2 book with no queue; KuCoin VIP0 with
the KCS discount (fee = base rate × class coefficient × 0.8, from the
ticker, not from an account); gas from a static table (`CHAIN_GAS_USD`);
V3 depth = synthetic balanced reserves, capped at the router-measured
ceiling; drift = the route's own conditional follow-ups, square-root
scaled from the 6 s cadence to the chain latency table; no sandwich
(impact ≤ 0.5%); book memory 120 s (the report counts levels gone /
refilled / expired so the window can be judged); rotation delays
(withdrawal 600–900 s, deposit 120–900 s per chain, assumed) and a
600 s wait before paying for a transfer, since one $250 trade empties a
$250 bucket and the first smoke run paid a $2.06 fee to refill what a
$1.56 trade had emptied; token
inventory held unhedged, price risk excluded; no venue outages or
suspended transfers mid-run; per-route independent capital, so the report
total is over N × $1,000, not $1,000.

## Lessons this project paid for — apply them

- **Every serious bug was an assumed value that should have been
  measured** (fees, V3 tiers, depth, inventory, and now the CEX fee
  class, which the venue publishes in a response the engine already
  polled). Prefer asking the chain or venue over any table.
- **A leg missing from a cycle is money the venue never paid.** Check
  every direction of every topology has all its legs (the bridge
  repurchase was missing for a year of commits).
- **A simulator must remove what it takes.** Fills consume book levels
  and swaps move pools; a snapshot refreshed from the venue contains
  neither, so the engine has to carry its own footprint forward.
- **The inverse is also a bug:** do not treat "we could not measure" as
  evidence against a pool. Fail-closed on sizing, not on our own tooling
  gaps.
- **Do not conclude from a single-moment sample.** Activity clusters
  around 09:00–12:00 and 18:00–19:00 UTC; AKE cleared cost in 0.1% of
  1-second samples one evening and 35.6% of cycles the next day.
- **Judge per route, never pooled.** Pooled verdicts were wrong twice.
- **Compare runs at the same `--interval`.**
- A counter that is computed but not printed is invisible; check the
  report shows it. Every guard added in the audit has a report line.
- On Windows, heredocs mangle `\n` inside Python sources: edit files with
  the Edit tool, not shell-generated Python.

## Running things

```
python -m pytest                      # 1,098 tests, ~1.5 min
python -m arbsim selftest             # paper replication
python -m arbsim run --duration 43200 --interval 6 --evm-only \
    --checkpoint-interval 3600 --output runs/NAME
python -m arbsim run ... --no-rotation     # comparison: buckets never refill
python -m scripts.measure_taker_reality --tokens AKE,COQ --duration 3600
python -m scripts.rehearse_live --token HANA --notional 50
```

Outputs: `runs/NAME/report.txt` (readable; has REALISM ADJUSTMENTS and the
per-guard counters), `report.json`, `trades.csv`, `trades.jsonl` (with
legs and the counterfactual block), `ticks.jsonl`. A `run.lock` prevents
two runs sharing a directory. `config.yaml` has `execution:` and
`rotation:` sections for every new mechanism; all on by default, and off
only makes the simulator more optimistic.

`runs/` and `out/` are not in git. Keep `runs/full24` (+ `.log`),
`runs/long1`, `runs/invsmoke`, `runs/audit-smoke`, `out/dc_universe.jsonl`,
`out/dc_confirmed.jsonl`, `out/persist2.jsonl`: they are the evidence the
audit cites.

## Working with the user

- Wants honest negative results, stated first, and clear recommendations
  rather than option lists.
- Reads `.` as a thousands separator: write dollar amounts unambiguously
  (`$3.25`, not `$3.2543`).
- Runs long tests themselves from CMD; give the exact command to paste,
  how long it takes, and what to send back.
