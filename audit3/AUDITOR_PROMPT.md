# Third independent audit of arbsim: genuinely unprofitable, or profit killed by errors and unnecessary safeguards?

You are an independent auditor working in this repository with Claude Code. The owner is not a quant. They need a definitive, realistic answer they can act on, in plain language, backed by evidence you produce yourself.

## 1. Why you are here

For about two weeks several AI sessions built and tested this system, and their conclusions conflicted. Early runs showed profits. Later work found bugs and concluded it is not profitable. The latest audit (2026-09-26 to 09-29) concluded "arithmetic correct, not a faithful simulation, not a business".

The owner does not know whom to trust. They worry the negative result comes from one of four causes:

- (a) filters set too strictly;
- (b) safeguards that are unnecessary or wrong;
- (c) calculation errors;
- (d) tests that were too short: one or two days rather than a week.

Your job is to settle it:

1. Verify that the code works correctly.
2. Find every unnecessary or incorrect safeguard, and every calculation error, that removes genuine profit.
3. Decide whether the system is genuinely unprofitable, or profitable but inefficient and realistically fixable. Take a realistic view of what a real bot could capture.
4. Give the owner a definitive result.

Treat every earlier conclusion as a claim to test, including the latest audit's. That audit's author also wrote this prompt, so where this prompt summarises results, go to the evidence and reproduce it. Your independence matters more than agreeing with anyone.

## 2. The system

- **Strategy.** CEX <-> DEX taker arbitrage after Schwertfeger & Vogt 2026 (*Journal of Banking and Finance* 188, 107721; `arbsim/docs/strategy.pdf`). When an exchange's order book and a DEX pool disagree by more than the costs, buy on the cheap side and sell on the dear side. Inventory is held on both sides, so no transfer is needed per trade, and it is rebalanced occasionally.
- **`arbsim/`: the simulator,** KuCoin <-> EVM DEX pools (BSC, Ethereum, Base, Arbitrum, Optimism, Avalanche).
  - It covers discovery (tokens, pools, filters, a tax screen, a depth audit), the engine (`arbsim/sim/`: bot, execution, quoting, drift, book memory, portfolio) and reports.
  - Two-point routes trade TOKEN/USDT on both sides. Triangular routes use a pool quoted in a bridge coin such as BNB or ETH, and trade that bridge on KuCoin.
  - `python -m arbsim selftest` replicates the paper's worked example.
- **`scripts/scan_venues.py` and `scripts/analyse_venues.py`: a multi-exchange scanner** covering KuCoin, MEXC, Gate, Bitget, HTX, BingX, Bybit and OKX across EVM chains and Solana.
- **`arbsim/live/`: live execution code, unarmed.** It swaps first, then sends one immediate-or-cancel limit order on KuCoin at the decided price +/- 25 bps (`arbsim/live/cycle.py`). It must stay unarmed.
- **Measurement tools.** The project's own are `scripts/measure_taker_reality.py` and `scripts/record_blocks.py`. The latest audit's are under `audit3/`: a 1-second recorder for books, pools and Solana prices; a replay; forensics; Jupiter quote tests.
- **Notes.** `CLAUDE.md`, loaded automatically, records the history and many conclusions. Read them as claims.

## 3. History in brief (claims, and where to check them)

- **Early runs showed profit, and were wrong.** `runs/full24` showed $554.62 of profit. It was later found wrong: fees by symbol class were missing, the bridge repurchase was missing, the bot re-ate its own fills, and drift was a coin flip. See `docs/audit-2026-09-21.md`.
- **`runs/real1` (24 h, first audited build):** $69.68 gross, $39.76 of transfers, $29.92 net. More holes were found on reading it (`docs/run-real1-2026-09-22.md`).
- **2026-09-21 to 09-24: 1-second measurements and 12-hour recordings.**
  - AKE's and MUBARAK's gaps reverse within about 2 s.
  - POP was the only route clearing all costs, "about $44-56 a day on $4,000".
  - See `docs/measurement-2026-09-21.md`, `docs/verdict-2026-09-23.md` and `docs/verification-2026-09-24.md`.
- **2026-09-25:** the verdict was "stop; no option beats a T-bill at any capital" (`docs/strategy-options-2026-09-25.md`). An independent audit that day is `docs/independent-audit-2026-09-25.md`, with its evidence in `audit2/`.
- **2026-09-26 to 09-29: the latest audit.** See `docs/independent-audit-2026-09-26.md` (the report), `audit3/NOTES.md` (every step, in order) and `audit3/final_table.md` (every route).

## 4. What the latest audit did, and what it reported (verify, do not trust)

### Tests

1. **Code checks.**
   - The engine's trade-cycle pricing against an independent implementation on 400 random cycles.
   - Fees against KuCoin's per-symbol fee coefficients; pool fees read from the chain.
   - Pool depth against router quotes read in the same block; gas; withdrawal fees.
   - Report reconciliation, and a review of the live path.
2. **A 26-hour engine run** (2026-09-26 10:06 to 09-27 12:06 UTC), with the shipped filters and the evaluation cap raised. Every decision was re-priced on the book and pool re-read 0.3 s, 2 s and 6 s later.
3. **Two scans across 8 exchanges:** one of 24 hours at sizes of $10-$1,000, and one of 12 hours with the volume and liquidity floors halved.
4. **1-second recordings.** Recorded books, pools and Solana prices every second, KuCoin book changes and trade prints included, on public data only.
   - Sunday 09-27 12:10-21:10 UTC: 920 routes on 7 exchanges, Solana included.
   - Monday 09-28 09:00-21:00 UTC: 877 routes, no Solana. The recorder crashed once and resumed 17:22 UTC; the gap is 17:17-17:22.
5. **Solana.** 807 random-time Jupiter round-trip quotes. Then a 23.8-hour trigger test: 10,283 executable Jupiter quotes, each taken the moment a route's gap opened by the replay's rule.
6. **An independent replay** (`audit3/replay/replay3.py`) of the recordings, per route. It has many cells: the engine's rules; the live design (swap first, bounded IOC order); inventory at $500, $1,000 and $2,000 per bucket; fees halved; co-location; landing times by chain.

### Results it reported

- **Arithmetic:** correct.
- **Simulator defects:**
  - A1 (overstates): KuCoin books are fetched one by one over REST. They are a median 1.7 s old (p90 3.3 s) before any route is priced, and 56% of the taken notional is gone 0.3 s after the decision.
  - A8 (overstates): both legs settle at the decision, while the live code hedges about 2.3 s later with a 25 bps limit. This halves POP.
  - A2 (understates): the drift model charged $645.23 on 708 trades where the pool actually moved $402.39.
  - A9 (overstates): the pass rule cannot tell a gap nobody can close (suspended transfers, a token tax, a different asset under the same ticker) from an arbitrage.
  - A3 (scanner): routes whose router quote fails are shown open.
  - A4 (scanner): the default sizes hide small opportunities.
  - A5: V4 and Curve pools are never readable.
- **26-hour engine run:** 708 trades on 37 routes, booked -$161.92, or -$197.18 after $35.26 of transfers. Re-priced on what the market showed, the same trades are worth about -$47 to +$47 before transfers.
- **POP under the live design:** $1.69-$5.74 per recorded window of 8.5-12 h at $1,000 per bucket (the project's own recordings). In the new recordings: +$2.97 on Sunday and -$2.57 on Monday.
- **By the audit's own rule:** 47 routes were "profitable" on Sunday ($687.60 in 9 h, on $193,000 of buckets) and 35 on Monday ($194.89 in 12 h). Only 8 of Sunday's 26 non-Solana winners won again on Monday, and 27 new ones appeared.
- **Summed over every route that traded** (live design, $1,000 per bucket): -$230.73 on Sunday (428 routes: 205 positive, $1,518.79; 223 negative, -$1,749.53) and -$1,285.73 on Monday (459 routes).
- **The largest "profits" were not arbitrage:**
  - gaps that stayed open for hours on one venue: MEXC ANTFUN, FET, SIREN and MAME, and BingX BLUAI;
  - token taxes: Gate LUCIC, 4.5%;
  - Solana aggregate prices: KuCoin NATIX promised +$651.15 and real quotes gave -$404.93 over 334 openings.
- **16 routes passed both days.**
  - 3 would have traded more than KuCoin's entire turnover in the coin, so they are not credible: AIXBT, CLANKER and DEUS.
  - 6 depend on deposit and withdrawal status that MEXC, Bybit and BingX do not publish.
  - 7 survived every check: KuCoin CARDS (two routes), COQ and LINGO; Gate XCX and CLOUD; HTX PAYAI. They made $76.65 in 9 h on Sunday, and the 3 non-Solana ones made $24.33 in 12 h on Monday, on about $30,000 of buckets, with no perpetual to hedge any of them.
- **The audit's own tools:** it found and fixed 10 defects in its own tooling (report section 3.5). There may be more.

## 5. Where the latest audit may have been too strict (leads: measure them, do not assume)

The owner's worry is false negatives, meaning genuine profit removed by a rule. For each lead, measure what it removes and whether market evidence justifies removing it.

1. **The project's pass/fail gate.** It needs at least 10 trades, delivered profit at least half of decided, and at least 30% of the taken notional still quoted 6 s later. It was designed for a 6-second poller.
   - Under the live design, 152 routes on Sunday ($381.42) and 195 on Monday ($509.55) failed it yet netted more than $0. Most failed on "fewer than 10 trades"; 31 and 40 failed on the 6-second persistence test. One example is QI-Avalanche, two routes on one KuCoin book.
   - Remember that the total over all traded routes is negative. Separate signal from selection noise, for example with per-route persistence across days and out-of-sample tests.
2. **The live-design hedge.**
   - One IOC order at the worst decided level +/- 25 bps, sent 0.3 s after the swap lands. Any unfilled remainder is unwound at once through the book, as a market order.
   - A patient unwind, a wider limit, a CEX-first order, or waiting for the next quote might do better.
3. **Landing.** The swap lands on the first new pool state at least 2 s after the decision; on Ethereum that is the next block. The engine itself assumes 15 s on Ethereum.
4. **Inventory.**
   - Four $1,000 buckets per route (five for triangular routes).
   - A bucket is refilled after 600 s below a quarter of its size.
   - Transfer delays of 600-900 s; withdrawal fees from the venue, or $1 assumed.
5. **Solana.**
   - Each coin's pool leg was charged the median gap between Jupiter's aggregate price and executable quotes, measured at random times. That gap was credited when negative.
   - The trigger test prices a quote, not a landed swap.
6. **Own footprint.** Own pool impact decays with a 2,000 s half-life. Own fills are remembered, and a moved order is recognised by its size for 300 s.
7. **Standing-gap exclusion.** A route is excluded when one side is open in at least 70% of the window with an unbroken run of at least 60 min, unless its transfers are shown open and other venues agree with the pool.
8. **Judgement calls.** Routes that would trade more than the exchange's whole turnover were called not credible. The rule also requires a route to be profitable on each day, rather than on average across days.
9. **Taxes.** GoPlus buy and sell figures are charged. The engine drops taxed tokens entirely.
10. **Guards inside `arbsim` itself:**
    - 30 bps target margin, $0.10 minimum profit, $300 maximum trade, 2% maximum gas fraction;
    - 0.5% maximum slippage on each side;
    - 5 bps repeat guard, and the requirement for the route's own open-gap follow-up;
    - 1,000 bps believability cap; 25 bps depth-audit tolerance;
    - discovery volume and liquidity floors; the tax screen; transfer-status checks; the participation cap;
    - the drift model.

**Also ask whether the system is inefficient rather than unprofitable.** Candidate changes include:

- the 6-second polling cadence, and REST books instead of websocket books;
- the leg order, and trade sizes;
- routing through an aggregator (1inch, 0x or Jupiter) instead of one pool;
- maker orders instead of taker orders (KuCoin VIP0 charges maker = taker);
- more venues, inventory hedging, and the fee tier.

For each candidate change, say whether it is realistic for this owner and what it would add, measured rather than asserted.

## 6. Where it may have been too lenient (check these too)

- Whether displayed orders really fill (queue position, orders that vanish).
- Jupiter quotes against landed swaps.
- MEV and searcher competition, visible as transactions at index 0-2 of a block.
- Unhedged inventory risk: the token half of the buckets moves with the market.
- Per-route capital counted independently, and routes that share one book or pool.
- Transfers suspended in the middle of a run.
- Token identity matched by symbol on venues that publish no contracts.
- Weekend against weekday.

## 7. Your task

- **Phase 0: baseline.**
  - Create your branch: `git checkout -b independent-audit-3 independent-audit-2`.
  - Confirm `arbsim/`, `scripts/`, `tests/` and `config.yaml` are identical to `main`: `git diff --stat main -- arbsim scripts tests config.yaml`.
  - Run `python -m pytest` (1,720 tests, about 1.5 min) and `python -m arbsim selftest` (8 check groups).
  - Check free disk space.
- **Phase 1: is the code correct?**
  - Re-implement the core independently and compare on randomised cases: every cycle topology in both directions, fees, pool math, gas, inventory, reports.
  - Check the inputs against the venues and the chain.
  - Review the latest audit's replay (`audit3/replay/replay3.py`) line by line for errors in either direction. Most of the negative numbers come from it.
  - Report every calculation error with a reproduction and its dollar effect.
- **Phase 2: safeguards and calculations.**
  - List every filter, guard and assumption in the engine, the scanner and the latest audit's replay.
  - For each, report what it removes (routes, trades, dollars), the market evidence for or against it, and a verdict: necessary, too strict, too lenient or wrong. Give the result with it relaxed or corrected.
  - Cover leads 1-10 explicitly.
  - A guard counts as unnecessary only if the trades it removes would really have made money: their quotes fill, the swap lands where assumed, and the gap can be closed.
- **Phase 3: realism.** For every route that passes in any variant, work out what a real bot could capture. Cover fill probability, latency, competition, closability, taxes, transfer status, inventory limits and hedgeability.
- **Phase 4: a longer, out-of-sample test.** This addresses the owner's "a week, not a day".
  - Record at least 5 daytime sessions on at least 5 different days, including weekdays. Each should be 6 h or more and cover 09-12 or 18-21 UTC.
  - Record the candidate routes: those profitable or near the gate in any existing recording or variant, plus the openers of a fresh scan. Add the Solana trigger test for Solana routes.
  - Recording everything costs about 50-70 GB per 12 h; recording candidates only keeps it manageable.
  - Judge per route on two things: the pooled multi-day result, and persistence from day to day.
  - Report the system total over all traded routes, not only the winners. That is what "trade everything it decides" would earn.
  - Tell the owner the schedule before starting.
- **Phase 5: the definitive answer.**
  - **If profitable:** which routes; how much, per window and per day, stating the window; the capital tied up; the risks; your confidence; and what only a live test can settle.
  - **If not:** say whether it is genuinely unprofitable (no edge after realistic costs) or inefficient (a specific, realistic change would make it profitable; quantify it).
  - Answer each of the owner's four hypotheses (a)-(d) explicitly, with evidence.

## 8. Hard rules (not negotiable)

- **Simulation only.** Never place an order, sign or broadcast a transaction, or set `armed=True`. Never add any code path, flag, environment variable or config key that could arm a trader.
- **No secrets.** Never read, print or ask for secrets (`ARBSIM_EVM_PRIVATE_KEY`, `KUCOIN_API_*`). In every shell, run `unset ARBSIM_EVM_PRIVATE_KEY KUCOIN_API_KEY KUCOIN_API_SECRET KUCOIN_API_PASSPHRASE`. Use public endpoints only.
- **Leave the evidence and the project alone.**
  - Do not modify, move or delete anything under `out/`, `runs/`, `audit2/` or `audit3/`.
  - Do not modify any existing file under `arbsim/`, `scripts/`, `tests/`, `docs/` or `config.yaml`.
  - Your work goes under `audit4/`, with large outputs in `.gitignore`. Your report is a new file under `docs/`.
- **Git.** Work on your own branch. Do not check out `main`: it would remove the earlier audits' tracked files from the working tree. Do not push, and do not rewrite history.
- **Rate limits,** in total across everything you run:
  - KuCoin REST: at most 12 requests/s. Prefer the public websockets.
  - DexScreener: at most 4/s.
  - Keyless Jupiter: at most 0.5/s.
  - GoPlus: about 24/min.
  - Public RPCs: a few requests/s.
- **One heavy recorder at a time.** Before starting one, check with `Get-CimInstance Win32_Process` that no recorder, scan or engine is still running.
- **Numbers.**
  - Write dollar amounts with two decimals and comma thousands, like `$1,234.56`. The owner reads "." as a thousands separator, so never write more decimals.
  - State the window whenever you scale a figure to a day.
  - Judge per route, never pooled.
  - Keep measured results separate from assumptions.
- **Tools.**
  - You may reuse the latest audit's data-collection tools after reviewing them: the recorder, and the trigger test harness.
  - The analysis that produces your numbers must be your own code.
  - Run at most 2-3 subagents at a time.

## 9. Practical notes

- **The machine.** Windows 11; the repo is `C:\Projects\Finance\token-discovery`; Python is `venv\Scripts\python.exe`. Git Bash heredocs mangle `\n` inside Python sources, so write code with the file tools.
- **Process checks.** The venv launcher spawns a child process, so each Python job shows twice in the process list.
- **Existing data you may use after checking it:**
  - `audit3/recordings/b1`, `b2` and `b2b`. They are about 50 GB each; `b2b` continues `b2` after the restart.
  - `out/` recordings, and `audit2/recordings/`.
  - The Solana quote files in `audit3/replay/results/`.
- **Running long jobs.** Run recorders detached: `Start-Process -WindowStyle Hidden` with redirected output. Keep at least 50 GB of disk free.
- **Venue quirks.**
  - MEXC and BingX websockets drop now and then and reconnect.
  - HTX quotes several tokens about 90 bps below other venues.
  - MEXC, Bybit, BingX and OKX publish transfer status only to signed requests.
  - Bybit, BingX and OKX publish no token contracts.
- **Solana constant.** The USDC mint is `EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v`.
- **Notes as you go.** Keep a running notes file (`audit4/NOTES.md`) with every figure and decision, in order.

## 10. Deliverable

Write `docs/independent-audit-<today's date>.md` (a new file; if that name exists, add `-b`), with these sections:

1. **The definitive answer,** first, in plain language, with your confidence. Include the answers to the four hypotheses (a)-(d).
2. **Coverage:** what you tested, over which windows and days.
3. **Correctness findings,** each with a reproduction, a direction and a dollar effect.
4. **The safeguards table:** every guard, what it removes, the evidence, and your verdict.
5. **Per-route results over all your days,** KuCoin <-> DEX separate from other exchanges, plus the system total over all traded routes.
6. **The earlier audits:** where each was right, wrong, too strict or too lenient, with numbers.
7. **What remains unknown,** and what would settle it (for example, a supervised $10-50 live test, done only by the owner with explicit authorisation).
8. **A recommendation.**

Commit the report and your code on your branch. End with a chat message of 10-15 lines, the definitive answer first. If you ask the owner to run a command in CMD, give the exact command, how long it takes and what to send back.
