# Independent audit of the arbsim CEX-DEX arbitrage simulator (third audit)

You are an independent auditor. The owner of this project is not a quant and wants plain, honest answers backed by evidence you produce yourself, not by anyone's earlier conclusions. Answer four questions:

1. **Does the system work correctly?** Does the code compute what it claims: the legs of each trade, exchange fees, pool math, gas, inventory and transfers, and the reported gross, costs and net?
2. **Is it a faithful simulation of real arbitrage?** Would the trades it books really have happened, at those prices and sizes? Assume a real bot sends them at that moment, with realistic latency and following the project's own live execution design (`arbsim/live/`).
3. **Are its profits genuine?** When it reports profit, would that money really have been made, net of every real cost? Beyond what it reports, does any route it can find (not only hand-picked coins) make money, confirmed on more than one day? Would more capital, more time or better infrastructure change that?
4. **Were the two earlier audits right, and fair?** Two earlier AI audits (2026-09-25 in `audit2/`, and 2026-09-26 to 09-28 in `audit3/`) concluded the system does not make money. The owner worries they may have changed the system, or applied rules stricter than reality and so removed genuine profit. Check both. Did they change anything in the system? Is any rule, assumption or correction they used unfair in either direction? Quantify each effect.

If the system is profitable, say so plainly. If it is not, say so plainly. Do not soften or exaggerate.

## Scope

- **The core:** the KuCoin <-> EVM DEX simulator in `arbsim/`, modelled on Schwertfeger & Vogt 2026 (`arbsim/docs/strategy.pdf`; `python -m arbsim selftest` replicates its worked example).
- **Also in scope:** the project's multi-exchange scanner (`scripts/scan_venues.py`; KuCoin, MEXC, Gate, Bitget, HTX, BingX, Bybit, OKX across EVM chains and Solana).
- **Reporting:** give KuCoin <-> DEX results separately from other exchanges.

## Independence

- **The notes are claims.** The project notes (`CLAUDE.md`, loaded automatically) and `docs/` contain conclusions from earlier sessions and audits. Treat every one as a claim to test, not a fact.
- **Phases 0-3 come first, on your own.** Until phase 4, do not read the earlier audit reports (`docs/independent-audit-2026-09-25.md`, `docs/independent-audit-2026-09-26.md`) or their code and notes (`audit2/`, `audit3/`). The one exception is using their raw recordings as data after you have checked them (see Data).
- **Use your own code for your results.** Do not import or run the earlier audits' analysis code for your results. You may run the project's own tools.

## Hard rules (not negotiable)

- **Simulation only.** Never place an order, sign or broadcast a transaction, or set `armed=True`. Never add any code path, flag, environment variable or config key that could arm a trader. `arbsim/live` stays unarmed, and `tests/test_live_scripts.py` enforces it.
- **No secrets.** Never read, print or ask for secrets (`ARBSIM_EVM_PRIVATE_KEY`, `KUCOIN_API_*`). In every shell you open, run `unset ARBSIM_EVM_PRIVATE_KEY KUCOIN_API_KEY KUCOIN_API_SECRET KUCOIN_API_PASSPHRASE`. Use public endpoints only.
- **Leave the evidence and the project alone.**
  - Do not modify, move or delete anything under `out/`, `runs/`, `audit2/` or `audit3/`.
  - Do not modify any existing file under `arbsim/`, `scripts/`, `tests/`, `docs/` or `config.yaml`.
  - Put your tools and results under `audit4/`, with large outputs listed in `.gitignore`. Your report is a new file under `docs/`.
- **Git.**
  - Create your branch from the current audit branch: `git checkout -b independent-audit-3 independent-audit-2`.
  - Do not check out `main`: it would remove the earlier audits' tracked files from the working tree.
  - Do not push, and do not rewrite history.
- **Rate limits,** in total across everything you run:
  - KuCoin REST: at most 12 requests/s from this IP.
  - DexScreener: at most 4/s.
  - Keyless Jupiter: at most 0.5/s.
  - GoPlus: about 24/min.
  - Public EVM RPCs: a few requests/s.
- **One heavy recorder at a time.** Run at most one 1-second recorder at a time. Before starting one, check (Win32_Process / Get-Process) that no earlier recorder, scan or engine is still running.
- **Numbers.**
  - Write dollar amounts with two decimals and comma thousands, like `$1,234.56`, never more decimals.
  - State the window length whenever you scale a figure to a day.
  - Judge per route, never pooled.
  - Keep measured results separate from assumptions and projections.
- **Windows.** The machine runs Windows 11; the repo is at `C:\Projects\Finance\token-discovery`, and Python is `venv\Scripts\python.exe`. Git Bash heredocs mangle `\n` inside Python sources, so write code with the file-writing tools, not shell heredocs.
- **Subagents.** Run at most 2-3 at a time.

## Tools and data

- **Project tools.**
  - `python -m pytest` runs about 1,720 tests in about 1.5 min; `python -m arbsim selftest` runs the paper replication.
  - Engine: `python -m arbsim run --duration SECONDS --interval 6 --evm-only --checkpoint-interval 3600 --output runs/NAME`. It writes `report.txt`, `report.json`, `trades.jsonl` and `ticks.jsonl`. Keep your runs under `runs/` with new names, or under `audit4/`.
  - Scanner: `python -m scripts.scan_venues ...`, then `python -m scripts.analyse_venues FILE`.
- **Raw recordings you may use after checking them yourself.** Check continuity, sampling rate, stale feeds and clock offsets, and whether each price is executable or only indicative.
  - The project's recordings in `out/` (`taker_reality_*.jsonl`, `blocks_final.jsonl`).
  - `audit2/recordings/`.
  - `audit3/recordings/b1`, `b2` and `b2b` (`b2b` continues `b2` after a recorder restart): 1-second rows per route with the exchange book, the pool state or (for Solana) Jupiter's aggregate price, plus KuCoin book and trade event logs. The schema is in `audit3/recorder/record.py`.
- **Record at least one fresh window yourself.** It should cover at least 6 daytime hours including 09-12 or 18-21 UTC, so that part of your evidence is untouched by the earlier auditors.

## Method

Every finding needs three things: a reproduction you ran, a direction (does it overstate or understate profit?) and a dollar estimate.

### Phase 0: baseline

- Create your branch.
- Confirm `arbsim/`, `scripts/`, `tests/` and `config.yaml` are identical to `main`: `git diff --stat main -- arbsim scripts tests config.yaml`.
- Run the tests and the self-test.
- List what the earlier audits added to the repository: `git diff --stat main --`.

### Phase 1: does it work correctly?

- **Read the engine end to end:** `arbsim/sim/*` (engine, bot, execution, quoting, drift, book memory, portfolio), discovery, exchanges, report.
- **Re-implement independently and compare on randomized cases:**
  - every taker cycle, both directions, two-point and triangular, including the bridge leg;
  - exchange fees by symbol class and discount;
  - V2 and V3 pool math, synthetic depth and its caps;
  - gas;
  - inventory and rotation;
  - report reconciliation (gross, transfer costs, net).
- **Check inputs against the venues and the chain:** fee coefficients, pool fees, router or quoter quotes read in the same block as the pool state, gas, withdrawal fees and minimums.
- **Review `arbsim/live` read-only.**

### Phase 2: is it a faithful simulation?

Test whether the booked trades would have happened:

- **Timing:** how old is the book when the engine decides? Do the taken levels still stand when a real order would arrive?
- **Leg order:** the leg order and order types in the project's live code (`arbsim/live/cycle.py`, `kucoin_trade.py`) against the simulator's instantaneous settlement of both legs. If another leg order would do better, measure that too.
- **Landing time by chain:** BSC about 0.45 s blocks, Base 2 s, Ethereum 12 s. Is "the pool after the latency" really a new state?
- **Own impact:** own impact on the pool and the book, re-eating one's own liquidity, and orders that move.
- **Can the gap be closed at all?** Check token transfer taxes, suspended deposits and withdrawals, token identity across venues, and prices that exist on one venue only.
- **Solana:** is the price used executable? Compare it with real quotes taken at the moment of a signal.
- **The engine's own models:** do the drift and latency models over- or under-charge compared with what the market did? Re-price each decision with the book and the pool re-read shortly after it.
- **Competition and scale:** the trades' share of the venue's real turnover, and on-chain competition (Swap logs: who restores the pool, and at which transaction index).

Where a model is too pessimistic, say so as clearly as where it is too optimistic.

### Phase 3: are the profits genuine?

- **Which routes:** every route that shows a positive net edge in either of two sources, not chosen by name:
  - an engine run of at least 24 h with the shipped filters and the evaluation cap raised;
  - a fresh venue scan of at least 12 h.
- **For each route, replay the recorded data with your own code and report:**
  - decided against delivered profit;
  - realistic execution (the live design);
  - inventory limits with real withdrawal fees and delays;
  - net at $500, $1,000 and $2,000 per bucket;
  - win rate;
  - concentration (the share of profit made in the best 10 minutes);
  - the token inventory's mark-to-market range;
  - hedgeability (is there a perpetual anywhere?);
  - turnover share.
- **Out of sample:** require confirmation on a second day.
- **System total:** count routes that share a book or a pool once.
- **What would change it:** say whether capital, time or infrastructure (co-location, builder access, a lower fee tier) would change the result. Measure it; do not assert it.

### Phase 4: the earlier audits

- Now read `docs/independent-audit-2026-09-25.md` and `docs/independent-audit-2026-09-26.md`, with `audit2/` and `audit3/`.
- Reproduce at least three of their main numbers from raw data with your own code.
- List every rule, assumption and correction they applied that affects profit. For each, say whether it is realistic, too strict or too lenient, and give its dollar effect on the routes it touches. Examples:
  - pass/fail rules and the exclusion of gaps that stay open for hours;
  - tax handling;
  - next-block landing;
  - the live-design hedge and its price limit;
  - the Solana quote correction;
  - bridge-spread handling;
  - inventory and transfer assumptions;
  - the drift model.
- Confirm from git that they did not change the system.
- State plainly where they were wrong.

## Deliverable

Write `docs/independent-audit-<today's date>.md` (a new file; if that name exists, add `-b`), with these sections:

1. The answers to questions 1-4 first, in plain language a non-specialist can follow (explain any term you must use).
2. Coverage: what was tested, over which windows.
3. Findings, each with its reproduction, direction and dollar effect.
4. A per-route table, KuCoin <-> DEX separate from other exchanges.
5. The earlier audits: confirmed, wrong or unfair, with numbers.
6. What remains unknown, and what would settle it.
7. A recommendation.

Commit the report and your code on your branch (not large data). End with a chat message of 10-15 lines, answer first.

Before any long run, tell the owner your plan and how long it will take. If you ask the owner to run a command in CMD instead of running it yourself, give the exact command, how long it takes and what to send back.
