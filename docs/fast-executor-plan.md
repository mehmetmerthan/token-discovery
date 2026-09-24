# The system that could capture it: a next-block executor for exchange-led dislocations

> **Superseded, 2026-09-24** (`docs/verification-2026-09-24.md`): do not
> build this. Swap logs show 9–12 bot contracts restoring UB, HANA, AKE and
> MUBARAK at transaction index 1 of the first block after a KuCoin move
> (builder bundles, floor gas); UB and HANA do not lag as this plan
> assumed. POP, the one unpatrolled pool, is limited by KuCoin's book, not
> by speed.

Written 2026-09-23 while the block-resolution recording ran, so that the
decision on the full file is a build decision. Numbers below are from the
first 4.5 hours of `out/blocks_final.jsonl`; the final section is filled in
from the complete file.

## What the recording shows the opportunity is

Two kinds of gap, separated by who moved first over the block that opened
them:

- **Pool-led.** A large swap moves the pool; KuCoin stands still. One block
  later the pool is back: a searcher restores it inside the next block. AKE:
  35 episodes, 23 pool-led, a next-block swap lost on 32 of 37 trades.
  **Not reachable** without bundling with the block builder.
- **Exchange-led.** KuCoin's quote moves first and the pool lags for several
  blocks. HANA kept 82% of decided value one block later, UB 76%, POP 99%,
  and the exchange leg can even be a block late as well. **Reachable** by a
  system that sees each block, decides, and lands the swap in the next one.

The value is concentrated in events. HANA's $195 came in 27 minutes of a 7%
drop; UB's $86 in one hour. In quiet hours the same routes earn cents. This
is a volatility harvest: it pays when a token moves sharply and the exchange
leads the chain, which is unpredictable and, on the evidence of fifteen
quiet hours of one-second recording, not daily on any one token.

The binding constraint is inventory, not speed. Every HANA and UB
opportunity ran the same direction (buy at KuCoin, sell on chain), so the
capturable share of an event is the token already held on chain when it
starts; a transfer to refill takes ten minutes and arrives after the event.
With $1,000 in each bucket UB captured $3.59 of $86; with $4,000, $25.94.

## Architecture

1. **Market data.** KuCoin's public websocket `level2Depth50` for every
   market in the basket (a 50-level snapshot on every change, ~100 ms). The
   chain head by websocket `newHeads` from a paid node (QuickNode, Alchemy,
   Chainstack; $50–100 a month), and every pool read in one Multicall3 call
   pinned to the new block (Multicall3 is deployed on BSC at
   `0xcA11bde05977b3631167028862bE2a173976CA11`). Today's recorder does this
   with HTTP polling and 85 ms reads; a node subscription removes the poll.
2. **Decision, per block, per route.** The engine's taker condition at the
   market's own fees (`arbsim/sim/quoting.py`), sized to the crossing depth,
   the depth ceiling and the inventory buckets, and **only on routes whose
   measured next-block survival is high** (see "From the full recording":
   the pools searchers patrol lose the whole gap within a block whatever
   opened it; the quieter pools keep it). The recorder keeps running beside
   the executor so that a route whose survival decays is dropped.
3. **Execution.** Both legs at once. CEX leg: an immediate-or-cancel limit
   order at the seen price plus a small margin, over KuCoin's REST order
   endpoint (~100–300 ms); a market order in a crashing book can fill worse
   than the snapshot. DEX leg: a pre-approved, bounded router allowance and
   pre-built calldata, an EIP-1559 transaction with a competitive priority
   fee, submitted through a private relay so it lands in the next block and
   never sits in the public mempool (48Club Puissant on BSC has a free
   tier; bloxroute is the paid alternative). The swap's minimum output is
   the decided edge less a margin, so a gap that closes before landing
   reverts and costs gas rather than a loss. A reverted swap triggers the
   existing half-failed-cycle handling (`arbsim/live/cycle.py`): unwind the
   exchange leg at once.
4. **Inventory.** A basket of the routes the recording validates, each with
   token and quote held on both venues. Transfers through KuCoin's
   withdrawal and deposit API when a bucket drains, at the fees and delays
   already modelled (`arbsim/sim/portfolio.py`). The tokens are held; their
   price risk is the operator's, and it is larger than the arbitrage income
   on any single day.
5. **Safety.** The rails that exist (`arbsim/live/safety.py`: arming at
   construction, per-trade and daily caps, daily loss halt, kill file) plus
   a per-token inventory cap and a per-event cap.

## What it costs

Node with websocket subscriptions: $50–100 a month. Private relay: free tier
to start. Capital: the recording says $4,000 per bucket per token is where
the inventory stops being the constraint on a $10k event; four buckets,
five tokens, is $80,000 of meme-token and stablecoin inventory, of which
half is tokens exposed to their own price. A smaller start is one token at
$4,000 per bucket, $16,000, on the route the full recording ranks first.

## Gate and phases

1. **Gate, on the full 12-hour file:** a route qualifies if its exchange-led
   episodes keep at least half of decided value one block later on at least
   ten trades, and its inventory-bounded net at $4,000 per bucket is
   positive. A second day's recording confirms event frequency; it is
   cheap and should be run before capital is committed.
2. **Build (about a week):** the data layer (node subscription + Multicall
   reads + the depth feed, already written for the recorder), the decision
   loop (the engine's condition, inventory-aware, exchange-led only), the
   executor (IOC order + private-relay swap + unwind), the rails.
3. **Shadow phase (one day):** run it unarmed against live feeds, logging
   every decision it would have sent, and compare with the recorder's
   replay. If they disagree, the executor is wrong, not the market.
4. **Live test:** the operator's keys and capital, one token, strict caps,
   a few events. This is the only way to learn whether KuCoin's asks fill
   as displayed during a sell-off and whether the private relay lands the
   swap next block. Nothing before this step involves money.
5. **Scale** by tokens and buckets only as events prove out.

## The honest bottom line

This is a system that holds volatile tokens and earns a rebate on their
sharpest moves. The rebate is real and measurable, on the order of tens of
dollars per event at $4,000 per bucket, with events a few times a day
across a basket on volatile days and none on quiet ones. Whether that is a
business depends on the inventory P&L, which nothing here controls.

## From the full recording (7.8 hours, 2026-09-23 10:42–18:31 UTC)

The connection dropped at 17:09 UTC for six minutes and again for good at
18:31, so the daytime window is complete and the evening is missing.
59,889 blocks per route, 4.5% missed. Replayed with the swap landing one
block later, at the market's own fees, the engine's book memory and its
$0.10 floor:

| route | trades | decided | delivered +1 block | kept | events | largest event | net, $1,000 buckets | net, $4,000 buckets |
|---|---|---|---|---|---|---|---|---|
| POP | 218 | $91.98 | $91.24 | 99% | 14 | 58% | +$38.18 | +$78.24 |
| HANA | 61 | $260.75 | $186.10 | 71% | 8 | 104% (one sell-off) | −$14.95 | +$48.16 |
| UB | 102 | $126.60 | $89.61 | 71% | 6 | 89% | −$3.74 | +$22.69 |
| MUBARAK | 16 | $29.93 | $1.94 | 6% | 6 | | −$4.59 | +$1.94 |
| AKE | 41 | $64.33 | −$24.46 | −38% | 13 | | −$35.04 | −$29.06 |
| AIOZ | 2 | $4.54 | $3.93 | | 1 | | +$3.93 | +$3.93 |
| TOKEN | 1 | $0.15 | $0.15 | | 1 | | +$0.15 | +$0.15 |

**Survival is a property of the route, not of who moved first.** Split by
the side that opened each episode, POP kept 100% (exchange-led) and 99%
(pool-led), HANA 87% and 66%, UB 65% and 88%; AKE −12% and −51%, MUBARAK
13% and −46%. On AKE and MUBARAK a searcher restores the pool within a
block whatever opened the gap; on POP, HANA and UB nobody does. The
executor's selection rule is therefore the recorder's own per-route
next-block survival, measured over a day, not the episode's leadership.
Section 2 above is corrected by this: trade the routes the recorder shows
survive, and keep recording them so a pool that becomes patrolled is
dropped.

**Net across the surviving routes with $4,000 in each bucket: $155 in 7.8
hours**, of which POP $78 spread over the day and HANA and UB $71 from one
sell-off each. POP's replay sold $10,590 of POP into KuCoin in 7.8 hours,
about twice what a 10% share of its daily volume allows, so POP's figure
should be read as roughly half. Inventory to run six routes at $4,000 per
bucket is $96,000, half of it in tokens whose price ranged 14–24% during
the same window.

**Decision (superseded the same day, see `docs/rescan-2026-09-23.md`):**
the paragraph that stood here said the gate was met by POP, HANA and UB
and recommended POP alone at $4,000 per bucket for "$40–80 a day". The
re-scan found POP's replay value to be mostly one bot's small order eaten
repeatedly as it moved down the book, and UB's to be a market maker's
grid re-quoted upward; with a moved order recognised by its size, POP is
worth $24 and UB $35 for the day, and $21 and $15 inventory-bounded at
$4,000 per bucket. HANA's one crash ($171 gross, $48 bounded) assumes we
could sell half of the flow that closed the gap without moving the pool;
with our own impact carried forward it is $39 (30 s pool recovery) or $7
(120 s). No route meets the gate once own impact is charged. The
recommendation to build for POP is withdrawn; the honest ceiling across
the surviving routes is tens of dollars a day on about $48,000 of
inventory.
