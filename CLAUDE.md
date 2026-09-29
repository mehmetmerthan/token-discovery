# arbsim — handoff notes for any session working on this project

CEX↔DEX arbitrage simulator (KuCoin vs EVM AMM pools), after Schwertfeger &
Vogt 2026, *Journal of Banking and Finance* 188, 107721
(`arbsim/docs/strategy.pdf`). The paper's model is implemented in `arbsim/`
with equation numbers cited in docstrings, and `python -m arbsim selftest`
replicates the paper's worked example (8 check groups; must stay green).

## Hard constraints — read before anything else

- **Live trading is authorised, and the operator runs it (2026-09-29).**
  The user wrote "Do everything necessary to get it running live ... I
  should be able to hold USDT on KuCoin and run the system directly".
  - The one armed path is `python -m scripts.live_run ... --arm` (branch
    `live-ready`): `arbsim.live.runner.arming_gate` must pass, and the
    operator types the session's phrase at a terminal
    (`docs/live-runbook.md`, "Running live").
  - A session never runs it with `--arm`, never places an order, and
    never funds anything. It runs dry runs only, and only by calling a
    script's `main()` directly, so no key file is loaded.
  - `tests/test_live_scripts.py` holds every other script to the literal
    `armed=False`. It holds `live_run` to the single binding
    `armed, problems = arming_gate(...)`. Change it only on the user's
    word, in the commit that changes arming.
- **Keys:** the environment, or the user's key file
  `%USERPROFILE%\arbsim-keys\.env`, which only the operator scripts'
  `__main__` blocks load (`arbsim/live/envfile.py`: whitelisted names, and
  the environment wins).
  - **Never open, read, list or search `%USERPROFILE%\arbsim-keys\`**.
  - Never log a key, never put one in config or the repository, and never
    ask the user to paste one into the chat.
  - The KuCoin key must have General and Spot permissions only; the
    preflight refuses anything else, so the system can never withdraw.
- `scripts/rehearse_live.py` runs the whole live path against the real
  chain and stops before broadcasting; it has no arming flag by design.

## Live (2026-09-29): the runner, and what the operator sends back

- **What exists.** `scripts/live_run.py` watches WOD (KuCoin WOD-USDT
  against the PancakeSwap V3 pool `0xCF39e58e...`, 1 bp) every second and
  trades when `live_once`'s decision says so, within the rails. `docs/live-runbook.md`
  has the procedure, and every run writes a journal that
  `scripts/live_report.py` reads.
- **Checked unarmed.** Both directions were rehearsed unarmed on the real
  market (swap built and signed, hedge built, nothing sent).
- **What to expect.** The decision refuses a cycle whose hedge the book
  cannot fill in full inside 25 bps. On 2026-09-29 the WOD bids inside
  25 bps held about $15, so `--notional 10` fits more often than 20.
- **Latency.** From the decision to a signed swap takes about 0.6–1.2 s of
  chain reads (more on the first cycle; the runner warms its caches at
  setup). The replay assumed the swap lands about 1 s after the decision.
- **What the operator sends back.** The output of `python -m scripts.live_report`
  and of `live_status`; judge each loss from its parts, not the total.
- **Verdict unchanged.** The business verdict below stands: the live test
  measures execution. The replay's WOD figure was +$0.70 to +$6.08 a day at
  about $46 a trade.

## What next (2026-09-25): stop; no option beats a T-bill at any capital

`docs/strategy-options-2026-09-25.md` (reports 23–28). Market structure
(three Ethereum searchers take ~3/4 of CEX-DEX arbitrage; two BSC builders
build 96% of blocks and arbitrage themselves), funding carry (majors 1.6–2.1%
APR over 179 days, alt rotations negative), CEX-CEX (≈$0 at $1–10k; noisy at
$100k on unhedged small caps), market making (VIP0 maker = taker, adverse
selection) and LP (alt pools lose to LVR) were each measured; none scales
with capital above T-bills. More capital, longer tests or inventory
management do not change it; only co-location, builder access and a
professional fee tier would, which is a different company.

## Where things stand (2026-09-24, after the verification): read this first

`docs/verification-2026-09-24.md`; agents' reports and replay code in
`docs/evidence-2026-09-24/`. **Correct now; not profitable; ready only
for a $10–50 plumbing test after the operator's own steps.**

- Overturned that day: `runs/real1` was $69.68 *gross*, $29.92 net (the
  report never subtracted transfers); the drift model booked AKE and
  MUBARAK as winners (+$5.06 booked on trades that delivered −$4.14); the
  exchange depth cap zeroed POP's size; the live path would not have
  completed a cycle and could triple a hedge; UB and HANA are patrolled
  inside one block like AKE and MUBARAK; the re-scan's "$24 a day" for POP
  was a 7.7-hour figure; BSC gas is $0.0057, not $0.15; UB's pass rested on
  a 356 s-stale book; the "final" 12-hour recording ran at night
  (19:33–07:33 UTC), not 09:00–21:00.
- POP is the only route that clears every cost: about $44–56/day on $4,000
  ($1,000 per bucket), holding ~$2,000 of POP that nothing can hedge (no
  perp on nine venues, Aster or Hyperliquid; no lender; no other exchange
  lists it). POP's median daily move over 14 days was 9.8% (~$196 on
  $2,000); it fell 75% from 08-31 to 09-10. Inventory-free cycles fail
  (deposit route dead from a 15 s delay; withdrawal fee 7–10× a trade's
  edge).
- Speed: 9–12 bot contracts restore AKE, MUBARAK, UB and HANA at
  transaction index 1 of the first block after a KuCoin move (the builder
  bundle slot). A paid RPC does not help; competing needs co-location with
  KuCoin, bundles and a lower fee tier. Do not build the block-speed
  executor. A daytime repeat (reports 17–18) refines this: "index 1" holds
  for moves below our executable break-even; HANA and UB's kept value was
  two directional events, routine trades lost; a perp-hedged HANA/UB route
  captures nothing worth trading (HANA's standing ~47 bps KuCoin discount
  to the perp is the only lead, below the trade condition).
- POP's second day (`out/taker_reality_pop_day2.jsonl`, 09-24 daytime,
  reports 21–22) confirms the pass on the same basis: $44–47 a day pooled
  over both days on $4,000 (moved order within 1% of size counted once),
  ~$30–35 if only levels still showing a second later fill; the replay
  would be 56–77% of KuCoin's POP turnover; one-way flow all day.
- More venues: `scripts/scan_venues.py` over KuCoin, MEXC, Gate, Bitget,
  HTX, BingX, Bybit, OKX × bsc/base/ethereum/arbitrum/solana, 22.9 h
  (`out/venues_day1.jsonl`, reports 19–20): $30–41 a day under strict
  rules across all fully-costed routes; no route merits a recording. Only
  open item: MEXC ANTFUN (Solana) if MEXC's deposits for it are open
  (needs a MEXC read-only key or a manual look).
- Before any live test: operator runs `scripts/kucoin_preflight.py` with a
  key that has General and Spot only (it refuses anything else, a non-global
  KuCoin site such as Turkiye's api.kucoin.tr, and a Unified-mode account);
  "Pay fees with KCS" off; explicit authorisation. `docs/live-runbook.md` has
  the rest. Since 2026-09-29 (branch `live-ready`, unarmed) the trader uses
  KuCoin's current `/api/v1/hf/orders*` endpoints, the cycle is priced again
  on a websocket book at send time, and swaps go to a private relay per chain
  (runbook, "Changes of 2026-09-29").

## Where things stood (2026-09-21, after the independent audit)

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

**Fixed 2026-09-24 (was open since the re-scan):** `BookMemory` follows a
moved order by its size for `book_memory_relocation_seconds` (300 s),
one-to-one, including an order that flickers back to its own price, and
keeps subtracting from a level that grows; one memory per market, shared
by every route (`686d0d7`, `eef6e61`). `runs/real1`'s POP result ($25.53
gross, $9.62 net, on the old build) remains an upper bound.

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
- 2026-09-24: KuCoin's KCS 20% discount applies to class 1, 2 and 3 pairs
  at VIP0 (support article 30380295503769); 236 of 840 USDT markets are
  class 3. BSC gas 0.05 gwei, swap ~116k–164k gas, $0.0057 a swap.
  KuCoin POP/USDT on BEP20: preConfirms 15, confirms 60, withdrawal 700
  POP (min 1,400), USDT $1. BSC blocks 0.45 s; public nodes see a head
  ~155 ms after it is sealed. Who restores each pool, from 8,000 blocks of
  Swap logs: `docs/evidence-2026-09-24/reports/04-speed-who-takes-gaps.json`.
- 2026-09-24, the live path against real BSC state with state overrides
  (nothing sent): V3 SmartRouter multicall(deadline) and V2 router, both
  directions, approval then swap, 23/23 checks (`scripts/rehearse_live.py`).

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

## The open question (2026-09-23): is a block-speed system worth building? Answered 2026-09-24: no

Answered by the on-chain speed study (see the top section): the reachable
routes are taken at transaction index 1 of the first block by 9–12 bots;
the gate below was also failed once stale-book trades and own impact were
charged. Kept for the record:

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

## Where the evidence pointed (2026-09-22; superseded by the top section)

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
KuCoin request budget about 55% used. **It actually ran 2026-09-22 19:33
to 09-23 07:33 UTC (night), and WOD is absent from the file.** POP's pass
was confirmed on a second day by `out/taker_reality_pop_day2.jsonl`
(2026-09-24 09:53–21:23 UTC, daytime).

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
ticker, not from an account); gas read from the chain every 600 s
(`gas:` in config.yaml; `CHAIN_GAS_USD` is the dated fallback);
V3 depth = synthetic balanced reserves, capped at the router-measured
ceiling; drift = the route's own conditional follow-ups triggered by the
chain-confirmed trade condition, the worst of them while fewer than 8, no
chain-priced taker trade before a route has one, favourable moves scaled
down by sqrt(latency/elapsed) and adverse moves kept whole; own pool
impact decaying with a 2,000 s half-life (the slowest measured recovery
of other traders' moves); no sandwich (impact ≤ 0.5%); book memory: a
taken level stays reduced while it stands, a moved order is recognised by
its size for 300 s, one memory per market (the report counts levels
gone / refilled / held / moved); rotation delays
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
- **A headline must say what it sums.** "Simulated net profit" summed
  trades and never subtracted transfers; three documents built on it.
  Print gross, costs and net side by side.
- **Before building for speed, look at who wins on chain.** Swap logs show
  the sender, the transaction index and the gas paid; one evening of them
  settled a question a week of engineering would have.
- **An order retried after an uncertain answer is a second order.** Never
  resend; halt and look it up where settled orders are listed.
- **Validate a replay on start times other than the first hour.** The drift
  fix looked right until 55 fresh engines at other start hours booked the
  reversal routes as winners again.
- On Windows, heredocs mangle `\n` inside Python sources: edit files with
  the Edit tool, not shell-generated Python.

## Running things

```
python -m pytest                      # 1,720 tests, ~1.3 min
python -m arbsim selftest             # paper replication
python -m arbsim run --duration 43200 --interval 6 --evm-only \
    --checkpoint-interval 3600 --output runs/NAME
python -m arbsim run ... --no-rotation     # comparison: buckets never refill
python -m scripts.measure_taker_reality --tokens AKE,COQ --duration 3600
python -m scripts.scan_venues --duration 43200 --interval 60 --output out/NAME.jsonl
python -m scripts.analyse_venues out/NAME.jsonl
python -m scripts.rehearse_live --token POP --pool 0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142 --notional 50
python -m scripts.live_once          # one cycle, unarmed dry run, typed confirmation
python -m scripts.live_status        # status, unwind planner, --resolve
python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=100   # operator's key only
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
`out/taker_reality_1.jsonl`, `out/taker_reality_final.jsonl`,
`out/blocks_final.jsonl`, `out/venues_day1.jsonl` (+ `.log`),
`out/taker_reality_pop_day2.jsonl`: they are the evidence the audit, the
measurement documents and the 2026-09-24 verification cite. The agents'
reports and the from-scratch replay code are in git under
`docs/evidence-2026-09-24/`.

## Working with the user

- Wants honest negative results, stated first, and clear recommendations
  rather than option lists.
- Reads `.` as a thousands separator: write dollar amounts unambiguously
  (`$3.25`, not `$3.2543`).
- Runs long tests themselves from CMD; give the exact command to paste,
  how long it takes, and what to send back.
