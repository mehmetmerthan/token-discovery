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

**`runs/real1` (24 h, 6 s, 2026-09-21 18:00 to 09-22 18:00 UTC) is the
first full run on the audited build: $69.68 gross on 174 trades, 14
tokens, all at 99–100% win; $39.76 of transfers leave $29.92 net.** (The
report printed the $69.68 as "net profit"; the transfers were never taken
out of it, so the $109.44 "gross" quoted earlier never existed.) It is not
a result: reading it against outside sources
found four more holes, all fixed since (`docs/run-real1-2026-09-22.md`):
KuCoin suspended COQ transfers during the run and the engine never
re-checked; the drift model was conditioned on the 10 bps screening gap
instead of the trade condition, so it charged almost nothing; transfers ate
57% of gross ($2.50 to enable a $0.11 MOG trade); and unchanged book levels
were forgotten after two minutes and eaten again. The numbers in
`runs/full24` and `runs/long1` are pre-audit and wrong; keep all of them
as evidence, quote none of them as results.

**Still open in the engine (found 2026-09-23, `docs/rescan-2026-09-23.md`):**
`arbsim/sim/bookmemory.py` forgets a consumed level when its price leaves
the snapshot, so an order that its owner moves (a bot walking a small ask
down the book, a market maker re-quoting a grid) is eaten again at every
new price. The block and 1-second analysers now bracket this with a
"moved order counted once" replay (`RELOCATION_WINDOW_S` in
`scripts/analyse_blocks.py`); the engine does not, so `runs/real1`'s POP
result ($25.53 on 69 trades, 98 forgotten levels) is an upper bound. If
the engine is run for a decision again, port the rule first (recognise a
level of exactly the size just consumed, at another price, inside a
window, and treat it as taken).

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
- **The 1-second measurement of 2026-09-21 12:58–15:57 UTC**
  (`docs/measurement-2026-09-21.md`, raw `out/taker_reality_1.jsonl`):
  AKE's gaps are reversal spikes, closing by 135 bps within 2 s of
  opening (n=22); BR's standing gap is its own 1% pool fee; HANA, UB and
  RAIN never clear their corrected costs. Replayed at the engine's cadence
  with the DEX leg one latency late, the six routes made about $5.65 in
  three hours on eleven trades (AKE +$4.55 of a decided +$13.59; polled
  every second AKE loses $10.92). The drift model now charges a follow-up
  move in full for any latency shorter than the follow-up interval,
  because the reversal completes inside 2 s.
- BR's gap decays after opening: −0.6 bps at 2 s, −1.8 at 6 s, −9.4 at
  30 s (mean, n=902, `out/persist2.jsonl`).
- All five V3 swap-router addresses: `factory()` matches real pools. Pool
  fees are read from chain (the table was wrong for 49 of 128).

## Verdict (2026-09-23): no, not as a business

`docs/verdict-2026-09-23.md`. The final 12-hour recording (`out/
taker_reality_final.jsonl`, keep it) replayed as the engine trades: MUBARAK
0 of 19 opportunities survive a 2-second latency (reversal +183 bps), AKE
delivered −$3.60 on decided +$6.62 (reversal +76 bps, reproducing the
first recording), TOKEN never fired, AIOZ three trades in twelve hours.
POP passes the pre-set rule (41 trades, +$37.64 delivered of +$42.76
decided, bids still there 6 s later 88% of the time) but is one thin
meme token, one-directional, capped by KuCoin's book at roughly $10–40 a
day net of transfers with $4,000 or more across the venues, in unhedged
inventory that moved 8% in the same twelve hours. The re-scan of
2026-09-23 (`docs/rescan-2026-09-23.md`) lowers even this: with a moved
order recognised by its size, POP's twelve hours are worth $26.40, and
the same doubt applies to the engine's own book memory. The project's lasting
output is the audited simulator and the two measurement tools.

## Block-resolution recording (2026-09-23, 7.8 h daytime): answered, then corrected

`out/blocks_final.jsonl` (keep it), `docs/fast-executor-plan.md` "From
the full recording", **corrected by `docs/rescan-2026-09-23.md`** (a
neutral re-scan with an independent auditor; read it before quoting any
figure from the plan). With the swap landing one block later the script
says POP kept 99% of decided value on 218 trades, HANA 71% on 61, UB 71%
on 102; AKE −38% on 41 and MUBARAK 6% on 16. The re-scan found that the
book-memory rule (forget a consumed level when its price disappears)
re-eats an order that its owner moves: POP's $91 is mostly one bot's $2–9
order walking down a dead book (real liquidity below the pool price about
$34 in its best half hour) and UB's $90 is a market maker's $300 grid
re-quoted upward. With a moved order recognised by its unchanged size
(and the auditor's partial-take bug fixed): POP $24, UB $35, HANA $171
(one 12% crash at 14:13 UTC, genuine flow), AKE −$21. The auditor's
largest finding: the replay sells half of the flow that actually closed
HANA's gap without moving the pool; carrying our own impact forward HANA
is $39 with a 30 s pool recovery and $7 with 120 s, UB $18 and $10, POP
unchanged. Inventory-bounded at $4,000 per bucket, net of transfers and
before own impact: POP $21, HANA $48, UB $15 in 7.8 hours, on $48,000 of
inventory whose token half ranged 14–24% that day. AKE's and MUBARAK's
pools are restored within a block by searchers whatever moved first. No
route meets the gate for a next-block executor once own impact is
charged; the plan's "POP alone, $40–80 a day" is withdrawn.

## The open question (2026-09-23): is a block-speed system worth building?

The verdict above is for *this* system: six-second REST polling, a swap
landing two seconds after the decision. The measurements say the spread
exists and is large -- MUBARAK +$44.90 and AKE +$27.85 of decided value in
twelve hours at one-second sampling -- and that it is taken within about
two seconds by someone faster. Whether a next-block executor (websocket
book, block-level pool reads, fast RPC, pre-approved tokens) would capture
it is decided by one block-resolution recording, 12 hours, daytime, with
nothing else running:
```
python -m scripts.record_blocks --duration 43200 --output out/blocks_final.jsonl
python -m scripts.analyse_blocks out/blocks_final.jsonl
```
Gate: if a route keeps at least half of its decided value with the swap
landing one block later, on at least ten trades, build the fast execution
layer (a paid node, the operator's keys, a small live test). If the value
is gone at +1 block, the gap is taken inside the block it opens in by
searchers bundling with the builder, and it is not reachable from a
CEX-DEX bot. The other lever, independent of speed, is more venues: POP-type
standing gaps were found on one of 94 KuCoin tokens at 24 bps class-C
fees; exchanges with many thin altcoin books and lower fees (MEXC, Gate,
Bitget) multiply that set without changing the engine's core.

## Where the evidence points

After the audit and the 1-second measurement, the expected outcome is
**no** at this capital, polling speed and fee tier: the routes that carried
the earlier profit either do not clear their real costs (HANA, UB, RAIN,
BR) or offer reversal spikes that close faster than a transaction lands
(AKE), leaving on the order of $1–2 an hour across six routes with $6,000
of capital, on a handful of trades whose uncertainty exceeds the figure.
What would have to change for a yes: execution inside one block
(websocket book plus block-level pool reads and a private RPC, i.e.
competing with MEV searchers), a fee tier well below class-3 VIP0, or a
different venue pair where gaps persist. The two 12-hour runs below are
still worth doing because they are cheap and settle it with the engine's
own accounting; do not expect them to overturn this.

## The final test, and the rule that decides it (fixed 2026-09-22)

No further 24-hour simulations. `runs/real1` already supplies what a
simulation can: a full day of trade frequency and size per route with the
mechanics working. The one thing it cannot supply is whether the quotes on
the routes that carried it are still there when a transaction lands, and
that is measured from real books and real pools, not simulated.

**One recording**, 12 hours, from 12:00 to 24:00 Istanbul time (09:00 to
21:00 UTC, both active windows), with nothing else running on the machine:
```
python -m scripts.measure_taker_reality --duration 43200 --output out/taker_reality_final.jsonl
python -m scripts.analyse_taker_reality out/taker_reality_final.jsonl
```
Default tokens: POP, MUBARAK, AIOZ, WOD, TOKEN, AKE. About 350 MB on disk;
KuCoin request budget about 55% used.

**Decision rule, per route, from the replay "every 6 s, as the engine":**
PASS only if delivered profit is positive on at least 10 replayed trades,
delivered is at least half of decided (latency does not eat the edge),
and at least 30% of the notional a fill would have taken is still in the
book 6 s later (its quotes sit long enough for a 6-second poller). A
passing route's daily figure is real1's gross for that route times the
recording's delivered-to-decided ratio, less the transfers the new policy
would have allowed. Everything else is a FAIL and the answer for the
strategy is no. Already decided without this recording: AKE, BR, HANA,
RAIN and UB fail (3-hour recording of 2026-09-21); COQ fails (transfers
suspended). A second identical recording on another day confirms a pass;
it is not needed to confirm a fail.

**The ceiling, known now:** even if every real1 trade had been real, the
day's gross was $69.68 across fourteen routes ($29.92 after $39.76 of
transfers), and trade sizes were set
by KuCoin's thin books ($43 median on POP), not by capital. More capital
does not raise it; faster execution than 6-second REST polling would be a
different system.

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
  neither, so the engine has to carry its own footprint forward. An
  unchanged order is the same order, however long it sits.
- **An order that moves is still the same order.** A memory keyed by
  price cannot see it; the re-scan found one bot's $2–9 ask, walked down
  a dead book one tick every ten seconds, booked 86 times in half an
  hour. Size is the next-best identity; bracket with and without it, and
  quote the lower figure. Look at the actual book behind any route whose
  trades are small and many.
- **Condition a model on the event it is used for.** A drift sample
  conditioned on the screen's 10 bps gap was noise around zero; on the
  trade's own condition the same routes reverse by 135 bps.
- **Anything checked once at discovery can change during a run.** COQ's
  transfers were suspended mid-run; fees and transfer status are now
  re-read while running.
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
python -m pytest                      # 1,128 tests, ~1.5 min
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
`runs/long1`, `runs/invsmoke`, `runs/audit-smoke`, `runs/real1`,
`out/dc_universe.jsonl`, `out/dc_confirmed.jsonl`, `out/persist2.jsonl`,
`out/taker_reality_1.jsonl`: they are the evidence the audit and the
measurement documents cite.

## Working with the user

- Wants honest negative results, stated first, and clear recommendations
  rather than option lists.
- Reads `.` as a thousands separator: write dollar amounts unambiguously
  (`$3.25`, not `$3.2543`).
- Runs long tests themselves from CMD; give the exact command to paste,
  how long it takes, and what to send back.
