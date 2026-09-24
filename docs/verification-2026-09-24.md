# Verification of 2026-09-24: correct, profitable, ready for a live test?

Asked: examine the system, the code and every result; confirm that it works,
that it makes money, and that it is ready for a live test; fix what is wrong.
Method: independent agents with no stake in earlier conclusions audited the
engine and the live path, re-derived every recorded result from the raw
files with fresh code, measured who takes the fast gaps on chain, researched
eight other exchanges and Solana, built and ran a multi-venue scanner, and
checked hedging, inventory and an inventory-free design. Every fix was
reviewed adversarially twice. The agents' full reports and the replay code
are in `docs/evidence-2026-09-24/`.

## The answer

1. **Correct: now, yes, after 21 fix commits.** On the morning of 2026-09-24 it was
   not: the report called gross profit "net", the drift model booked losing
   routes as winners, and the live path would not have completed a single
   cycle. All three are fixed on `main` and covered by 592 new tests (1,720
   pass; the paper selftest passes).
2. **Profitable: no.** One route, POP, clears every cost, at about $56 a day
   on $4,000 of capital. It needs about $2,000 of POP held at all times, POP
   cannot be hedged anywhere, and POP's typical daily move on that holding is
   about $196. Every other KuCoin route is taken inside one BSC block by
   bots we cannot outrun. Eight other exchanges, screened overnight, show
   nothing better.
3. **Ready for a live test: only for a $10–50 test of the plumbing**, and only
   after three steps that need you (below). Such a test cannot show a profit;
   it can show whether one displayed KuCoin POP order fills.

## What was overturned (errors in earlier work, stated first)

| earlier claim | what is true | found by |
|---|---|---|
| `runs/real1` made $69.68 net | $69.68 was **gross**; $39.76 of transfers leave **$29.92 net**. POP netted $9.62; AIOZ, UNI and MOG lost money. The "$109.44 gross" never existed | engine audit (report never subtracted transfers) |
| the drift model charges the reversal routes | it was triggered by the lagged feed and fell back to a coin flip: on the real 12-hour recording it booked **+$5.06 on trades that delivered −$4.14**; AKE and MUBARAK came out as winners | engine audit, replay through the engine's own bot |
| POP trades 3 times in 12 h in the engine | the exchange depth cap was measured from the mid on both sides and zeroed size on any book wider than ~100 bps; the engine could not confirm or refute its only passing route | engine audit |
| the live path is scaffolding that works unarmed | armed, it would have sent nothing (gas estimate rejected by BSC's main node, V2 output misread, approvals filling the only position slot); past those, a lost hedge answer became up to three real orders and several failures left exposure unrecorded | live-path audit, then two reviews |
| UB and HANA pools lag KuCoin for several blocks | on chain, 9–12 bot contracts restore UB, HANA, AKE and MUBARAK inside **the first block** after a KuCoin move, at transaction index 1 (the bundle slot) | on-chain study of 8,000 blocks + 45 min live |
| POP is worth "$24 a day" (re-scan) | $24 was a **7.7-hour** figure. Scaled per day with real gas, POP is $40–77 before inventory, $56 after inventory limits | re-derivation |
| gas $0.15 per BSC swap | **$0.0057** (0.05 gwei × ~150k gas); 26× lower. The engine now reads it from the chain | re-derivation, engine fix |
| UB passes at one block | UB's value included trades made on a KuCoin book **356 s stale** after the recorder's outage; without them UB keeps 31–45% and fails | re-derivation |
| the 12-hour "final recording" covered 09:00–21:00 UTC | it ran **19:33–07:33 UTC** (night) | re-derivation |

Held up: the per-trade arithmetic of all four cycle types (hand-derived to
1e-9); the class fees with the KCS discount (KuCoin's own page confirms the
20% applies to class 2 and 3); token identity for every route; POP's pass,
AKE's and MUBARAK's fail; the re-scan's moved-order finding.

## What was fixed (all on `main`, nothing pushed)

**Engine** (`686d0d7`, `8cf580c`, `e5f0f65`, `eef6e61`, `705d07f`): report shows
gross, transfers and net everywhere, and dollars as `-$0.85`; drift is
conditioned on the chain-confirmed trade, a route charges its own reversals,
with no borrowed drift before its first own sample and the worst of fewer
than eight; own pool impact is kept and decays with a 2,000 s half-life (the
slowest measured recovery); a sent trade is booked even if it lands below the
floor; exchange depth is measured from the touch of the side walked; book
memory follows a moved order by its size and keeps subtracting from a level
that grows; one memory per market, shared by all routes; gas read from the
chain; the ranking counts losses. On the 12-hour recording the engine now
books $1.09 against $7.68 recorded at real gas: pessimistic, with the right
sign on every route.

**Live path** (`89871f7` … `30ab492`, 16 commits): hex gas estimate with
endpoint failover; V2 output decoded; approvals booked as gas; hedge as a
bounded IOC limit, rounded to KuCoin's increments and checked against its
minimums before the swap; one clientOid per hedge and **never** a resend
after an uncertain answer; the transaction hash written down before sending;
any unknown outcome halts; V3 swaps carry a deadline; the hedge sized on what
the wallet actually received; the exchange leg under the safety rails; a key
that can withdraw is refused; arming sealed at construction (slots, no
`vars()` bypass); secrets kept out of tracebacks; a lock against two live
processes; reconciliation per cycle with absolute tolerances. New:
`scripts/live_once.py` (one cycle, unarmed, typed confirmation),
`scripts/live_status.py` (status, unwind planner, `--resolve`),
`scripts/kucoin_preflight.py` (read-only account check),
`scripts/rehearse_live.py` now runs `execute()` itself under state overrides
in both directions for V3 and V2 (23/23 pass on POP), and
`docs/live-runbook.md`.

**New tool** (`edc96d3`): `scripts/scan_venues.py` + `scripts/analyse_venues.py`,
a screen of eight exchanges against on-chain pools, reviewed adversarially
twice before any figure was read from it.

## The profit question, route by route

Best defensible figures, from independent replays of the two recordings
(12 h night at 1 s; 7.7 h day at block resolution), with relocation-aware
book memory, our own pool impact, real gas and the market's own fee.

| route | result | why |
|---|---|---|
| POP | passes the gate; **$56/day on $4,000**, before inventory price risk | the only pool no bot patrols; capacity is KuCoin's book ($7–43 within 0.5% of mid); no perp, no lender, no other exchange lists it |
| HANA | about $0 a day, plus $80–100 per crash-type event (one seen in 19.7 h) | patrolled inside one block in the evening sample; hedgeable (perp funding pays shorts ~47%/yr) |
| UB | fails (31–45% kept) | stale-book trades removed; 13 of 13 KuCoin-led openings answered in block +0 |
| AKE, MUBARAK | lose at every latency, every size | restored within one block by 9–12 bots |
| AIOZ, TOKEN | too few trades; small-trade variants exist only if our impact recovers within ~30 s, which is faster than measured | not hedgeable |

**POP in detail.** At $1,000 per bucket ($2,000 USDT and $2,000 POP across
KuCoin and the chain) it captured 82% of its unbounded value, $56–57 a day,
with 4–8 transfers per window. The flow runs one way within a session
(night: POP sold on KuCoin; day: bought) and reversed between the two
windows, which saved transfers on this one pair of windows. Against it: POP's
median daily move over 14 days was 9.8% (about $196 on $2,000), its daily
standard deviation 28.8%, and it fell 75% between 31 August and 10 September.
The income exceeds a one-standard-deviation swing only after about 100 days
of both the edge and the volatility holding. There is no instrument to hedge
it: no POP perpetual on nine exchanges, Aster or Hyperliquid; no lender;
CoinGecko lists only KuCoin and the PancakeSwap pool.

**Inventory-free POP does not work** (`reports/15-pop-inventory-free.json`).
Buying on the pool, depositing and selling on KuCoin: KuCoin credits after 15
confirmations (6.75 s at 0.45 s blocks) plus its own unpublished delay, and
the gap closes first: the bid falls 28 bps within 15 s and 85 bps within
30 s. $0.74/day at a 10 s delay, negative from 15 s. Buying on KuCoin and
withdrawing: the flat 700 POP fee ($1.33) is 7–10× a trade's edge; batched,
at most $5/day expected, still holding $70–320 of POP.

## The levers you asked about

- **Paid RPC: would not help.** Public nodes already see a new block a median
  155 ms after it is sealed. The race is lost at the KuCoin feed (150 ms late
  from Istanbul) and at the block builder: the winners sit at transaction
  index 1, right after 48Club's own transaction, paying floor gas, which is
  what bundles sent to builders get. Competing needs a server next to KuCoin
  (AWS Tokyo), bundles to 48Club/BlockRazor, and fees below VIP0 (the bots
  react to 15–20 bps moves; our break-evens are 24–64 bps), against 9–12
  bots per pool for a few dollars an hour. Not recommended.
- **Hedged HANA or UB: no** (daytime repeat, 09:56–10:56 UTC, independently
  verified; `reports/17-18`). They are the only routes whose inventory a
  perp can hedge, so this was the last path to a hedged business. The
  daytime block recording's HANA and UB value came from two directional
  events (HANA's 14:09 crash, 45 of 60 trades; UB's 15:03 rally, 77 of 93);
  their routine trades delivered −$7.34 and −$0.95 at +1 block. Moves that
  KuCoin shares with the market (the pools follow the Binance perp) are
  taken in block 0 at index 1; what survives is KuCoin's own dislocation,
  chiefly HANA's standing ~47 bps discount to the perp, 5–9 bps over
  break-even, below the trade condition, one-directional (tokens must be
  withdrawn again and again), worth cents to dollars a fill. Nuance on the
  evening study: "restored at index 1" holds for moves below our executable
  break-even; in routine daytime hours the HANA/UB pools drift after
  KuCoin over seconds, but the edge left is too small to trade.
- **Solana: not justified by anything measured.** Execution is cheap (cents,
  0.3–0.8 s to land), but contested arbitrage there pays 50–70% of profit in
  Jito tips, and the keyless Jupiter quote is 0.5 requests per second, so the
  scan confirmed at most 8 Solana routes a minute. In the night half of the
  scan no Solana route was worth more than cents (DBR, MYRO) or survived its
  checks (NEON was a pump that every exchange led). A paid Jupiter key would
  make the screen complete; build nothing for execution first.
- **More exchanges: screened, nothing found so far.** Night half of a 23-hour
  scan (2,000+ routes on KuCoin, MEXC, Gate, Bitget, HTX, BingX, Bybit, OKX
  against bsc/base/ethereum/arbitrum/solana pools): the routes that clear
  every cost with every leg priced make $49.25 in 8.5 hours **in total across
  102 routes**, about $0.10–0.15 per $100–300 trade, 48 of them losing after
  transfers, most of it single one-minute snapshots. The large gaps (MEXC ZKJ,
  CELL, GLQ at 15–20%) are exchanges whose deposits are almost certainly
  suspended or listing another asset; MEXC publishes transfer status only to
  a read-only API key. The daytime half ends 21:30 UTC today (see below).

## Ready for a live test?

What exists and has been checked without money: the full cycle runs end to
end unarmed on real BSC state and real KuCoin books; every failure after the
first leg is recorded and halts; recovery tools and a runbook exist. Nothing
in the code can arm: every trader is built with the literal `armed=False`,
there is no flag, variable or config key that changes it, and a test fails
if one is added.

Before any authorised test, in this order (the runbook has details):
1. **You run** `python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=100`
   in your own shell with a KuCoin key that can trade but **not withdraw**.
   If it reports a high-frequency (HF) account, stop: the trader speaks only
   the classic endpoints (which KuCoin marks "abandoned"), and a port to
   `/api/v1/hf/orders` would be new code on the order path needing its own
   review.
2. **Settle the fee setup**: KCS Pay Fees on with KCS held (24 bps on POP), or
   `holds_kcs: false` (30 bps). How KuCoin reports a KCS-paid fee on a fill
   has not been seen; the books err toward overstating the fee.
3. **Your explicit authorisation and your own keys**, then a session adds the
   arming step described in the runbook. Nothing in this session arms.

Expect `live_once` to refuse often: in all three dry runs on 2026-09-24
KuCoin held only 8,398–20,938 of the ~26,400 POP a $50 hedge needs inside its
25 bps limit. A $10–20 notional in the 09:00–12:00 UTC window is the realistic
probe. What it can show: whether a displayed POP order fills, how the fee is
reported, the end-to-end latency. What it cannot show: profit (one cycle is
worth cents), or whether makers re-post (that needs many fills).

## Still unverified (from the completeness critic)

- Every POP figure assumes displayed KuCoin orders fill with no queue and
  that a moved order can be recognised by its size (POP's grids repeat
  sizes). The difference spans $21 to $134 per 7.7 daytime hours.
- Our own pool impact's recovery was never measured (inferred from others'
  swaps); the 2,000 s half-life is the conservative choice.
- One date. POP's pass needs a second day by the project's own rule: a POP
  recording is running for that (below). HANA's value is one event; the speed
  study is one evening; the engine's drift fix was tuned and checked on the
  same 12-hour file.
- KuCoin crediting and withdrawal times were researched, not measured.

## Running now, and what to do with it

- `out/venues_day1.jsonl` (venue scan, ends about 21:30 UTC):
  `python -m scripts.analyse_venues out/venues_day1.jsonl`
- `out/taker_reality_pop_day2.jsonl` (POP, 1 s, second day, daytime, ends
  about 21:30 UTC): `python -m scripts.analyse_taker_reality out/taker_reality_pop_day2.jsonl`
  and the relocation-aware replay in `docs/evidence-2026-09-24/code/rederive/`.
