# Live runbook: running the route, and what to do when it goes wrong

**Live trading was authorised by the operator on 2026-09-29** ("Do everything
necessary to get it running live"). Two commands can send real orders, each
only with `--arm`, after the same gate passes and the operator types the
session's phrase at the terminal: `scripts/live_run.py` (one route, section
"Running live") and, since 2026-10-02, `scripts/multi_trade.py` (the
multi-route system, which also moves money between the venues; section
"Running the multi-route system"). Every other script builds its traders with
`armed=False` as a literal, and `tests/test_live_scripts.py` fails if that
changes or if either arms any other way. The sections after these two are the
single-cycle tools, the checks, and the recovery steps.

## Running live

Commands run from `C:\Projects\Finance\token-discovery` in CMD, with
`python` meaning `C:\Projects\Finance\token-discovery\venv\Scripts\python.exe`.

**Once:**

1. **KuCoin API key.** API Management, create a key with the **General**,
   **Spot trading**, **Withdraw** (`Transfer` in the API) and **Universal
   Transfer** (`FlexTransfers` in the API: moving funds between your own
   Funding and Trading accounts) permissions. The multi-route system moves
   funds itself; KuCoin requires an IP whitelist on any key that can
   withdraw (its change log, 2026-08-12), so the key carries this machine's
   IP. Not Margin, Futures or Earn: the preflight refuses those. Note its
   passphrase and version (new keys are 3). "Pay fees with KCS" may be on:
   run with `--kcs-discount` (fee step 4 below).
2. **The key file** `%USERPROFILE%\arbsim-keys\.env`, created with empty
   values: `notepad %USERPROFILE%\arbsim-keys\.env`, paste the key, secret
   and passphrase after the `=` signs, save. It lives outside the project so
   git never sees it; never paste its contents anywhere. Every operator
   script reads it (`--env-file` for another path, `none` for none); a
   variable already set in the shell wins over the file.
3. **The wallet.** `python -m scripts.new_wallet` writes a new wallet's key
   into the key file and prints the address. The key file *is* the wallet:
   back it up. It never replaces a key already there.
4. **Funding.** The single-route `live_run` moves no money between the
   venues (the multi-route trader does: `docs/multi-route-plan.md`), so for
   it fund both once:
   - KuCoin, **Trading** account (deposits land in Funding; move them across
     inside KuCoin): USDT. At start the runner buys the WOD it needs there to
     hedge a buy on chain (about 1.04 × the notional), from this USDT, and
     the rest pays for hedges that buy on KuCoin.
   - The wallet, on **BNB Smart Chain (BEP-20)**, withdrawn from KuCoin's
     site by hand: USDT (the notional plus a dollar) and $1-2 of BNB for gas.
   - For `--notional 10`: about $25 of USDT on KuCoin, $11 of USDT and $1.50
     of BNB in the wallet.

**Each session:**

1. `python -m scripts.kucoin_preflight --symbols WOD-USDT`: must end
   `RESULT: PASS` (Classic account, global site, no permission beyond
   General, Spot, Transfer and FlexTransfers; `can withdraw` says which).
2. A dry run, a few minutes, sends nothing:
   `python -m scripts.live_run --token WOD --pool 0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4 --notional 10 --hours 0.1`
3. Live: the same with `--arm` (the first time also `--max-cycles 1`). Read
   the summary it prints -- balances, your WOD position on both venues, the
   WOD it will buy, the approvals, the caps -- and type the phrase it asks
   for (`LIVE WOD 10.00 ` and a four-digit code that changes every time).
4. Stop:
   - **Ctrl+C** finishes the step it is on, then stops. A second Ctrl+C stops
     at once, except while a cycle is in flight: a swap that has settled is
     always hedged first.
   - **Create `runs\live\KILL`**: no new cycle, inventory buy or approval
     starts. A hedge that closes a swap already settled still goes through,
     so KILL never leaves a swap unhedged.
   - **By itself** at `--max-cycles` (default 5), `--hours` (default 4), a
     realised loss of `--max-daily-loss` (default $5), when the market
     closes to trading, and on any halt: an exposure, a reconciliation that
     disagrees, 20 refusals in a row.
   - **While a session runs:** do not deposit, withdraw or trade by hand on
     either venue. The reconciliation would see a balance it cannot
     explain and halt. Only one armed session per wallet can run at a time.
5. After: `python -m scripts.live_report` and
   `python -m scripts.live_status --live-dir runs/live --symbol WOD-USDT`; keep
   `runs\live\journal\` and `runs\live\live_run.jsonl`.

**What a cycle needs.** The gap must clear two thresholds:
- **The engine's condition:** break-even plus a 30 bps margin. For WOD at
  $10 that is about 67 bps.
- **`--min-profit`:** at least this much after fees and gas, default $0.01.

The engine's own default minimum, $0.10, is sized for large trades. At $10
it demanded about 137 bps, so the first live session (2026-09-30, 4 h)
refused every signal it saw. The status line prints the larger of the two
thresholds. A signal the priced cycle refuses is a "near miss": it goes to
the journal with its reason and the book, and to the screen at most once a
minute. `live_report` groups near misses by reason.

**The swap may lose only the decided profit above the minimum.** Its
minimum output is set that far below the quote, and never more than
`--slippage-bps`. If the pool moves further before the block, the swap is
refused at its simulation (free) or reverts (the gas). The first dry run
saw the pool move 22.3 bps against a decided $0.035 cycle within 0.37 s.

**What it does by itself:** it reads the book (websocket) and the pool
every second and takes `live_once`'s decision on them. When the decision
is to trade and both venues can fund that direction, it runs one cycle:
the swap sent privately, then the IOC hedge. It then reconciles both
venues, records the market for `--observe-seconds`, and waits
`--cooldown`. A direction the balances cannot fund is skipped and logged.
Cycles in opposite directions refill each other.

**The position.** The WOD it holds is yours to carry: its price moves are
not hedged, and the loss limit counts only realised P&L. The position is
capped at one cycle's worth on each venue, two in total:
- one on KuCoin, for a cycle that buys on chain;
- one in the wallet, for a cycle that sells on chain.

The inventory buy tops KuCoin up only within that cap, priced from the book
at the moment it is placed. The first session priced it from the summary,
seven minutes earlier, and it bought nothing. The summary prints the
position and its dollar value each session.

**Both directions need both venues funded.** On 2026-09-30, 11 of the 12
signals were buy on KuCoin, sell on chain. That direction sells WOD from
the wallet, and the wallet held none. For both directions at $10:
- the wallet holds about $10 of USDT and about $10 of WOD;
- KuCoin holds about $10.50 of WOD and about $10.50 of USDT.

**What it never does:**
- withdraw, or move money between the venues;
- trade more than `--notional` a cycle (the rails cap it at 110% of it, and
  at $50);
- trade on after a halt;
- trade on a book the stream has not updated for 3 s without reading it
  again over REST.

The router keeps an allowance of up to ten cycles' input after a session.
If you stop for good, revoke it with any wallet tool.

## Running the multi-route system (since 2026-10-02)

Two processes, each in its own CMD window, sharing `runs\multi\state.db`:
the **scanner** (`scripts/multi_scan.py`: watches every KuCoin + BSC route
and the MEXC and Gate ones, paper-trades them at our latency, writes the list
every 10 minutes; no key) and the **trader** (`scripts/multi_trade.py`:
funds what the list's allocation says, moves money between KuCoin and the
wallet, trades). The trader will not start on a list older than 3 hours.

**Once:**

1. The KuCoin key of "Running live" step 1: General, Spot trading, Withdraw
   (`Transfer`) and Universal Transfer (`FlexTransfers`). KuCoin requires an
   IP whitelist on a key that can withdraw: this machine's IP. Into the key
   file as in step 2.
2. `python -m scripts.kucoin_preflight --symbols WOD-USDT,BNB-USDT,KCS-USDT`
   must end `RESULT: PASS` and say the key can withdraw.
3. Money: deposit USDT to KuCoin. What lands in the Funding account the
   trader moves to Trading itself (Universal Transfer). What already sits on
   both venues counts toward `--capital` (the trader says so when the
   holdings are worth less than 90% of it). Deposit before a session, never
   during one.

**Window 1, the scanner -- keep it running:**
`python -m scripts.multi_scan --hours 0` (until Ctrl+C). The trader stops
funding new routes once the list is 3 hours old. Windows pauses both
processes while the computer sleeps: set Settings > System > Power > "put my
device to sleep after" to Never while they run (on the night of 2026-10-02
the scanner lost 8.6 of 19 hours to sleep, and the list's dollars a day then
rest on daytime hours alone, which are the busy ones).

**Window 2, the trader:**

- Dry run, sends nothing (with the key it reads both venues and builds every
  order and transfer it would make, signs the deposits, sends none):
  `python -m scripts.multi_trade --capital 200 --test-top 3 --kcs-discount --hours 0.25`
- Armed: the same with `--arm` and `--hours 6` (or without `--hours`: until
  stopped). It prints the allocation and the caps, then asks for the phrase
  `LIVE MULTI 200.00 LOSS 10.00 ` and the tokens it funds, alphabetically
  (`HANA+SUP+WOD` on 2026-10-02), then a four-digit code.
- Caps: `--max-trade` (default $50; the rails allow at most $100),
  `--max-transfer` ($100; at most $500), `--max-daily-loss` ($10; at most
  $50; the whole portfolio's fall over the UTC day, price moves included),
  `--patience-minutes` (10).
- The daily loss limit counts what the system manages: USDT, BNB, KCS and
  its routes' tokens on both venues, money in transit included; anything
  else on your account is not its money and is not counted. The day's
  starting value is kept in the state file, so a restart after a halt does
  not start a new budget; after you have moved money by hand, an armed
  session with `--new-day-start` starts the day afresh (written to the audit
  log). No cycle runs before the session's first funds round has looked at
  the day. A holding it cannot price for 10 minutes halts it.
- KuCoin's site withdraws from the Funding account: when KuCoin says less
  is withdrawable than a transfer needs, the trader first moves the
  shortfall from Trading to Funding (Universal Transfer), then withdraws.

**What it does by itself:**

- every 10 minutes (each list the scanner writes), the allocation: routes, token
  dollars, trade size, each route's USDT batch, gas and KCS floats;
- every minute: follows open transfers; buys or sells inventory on KuCoin
  (one IOC at a time, at most one trade's worth); keeps BNB for gas and KCS
  for fees; approves the routers; then at most one transfer. A side below one
  trade's worth for `--patience-minutes` (at once just after an allocation)
  is refilled from the other venue: KuCoin to the wallet by withdrawal (only
  ever to the wallet in the key file), the wallet to KuCoin by a token
  transfer to KuCoin's deposit address;
- a route it no longer funds is wound down: its wallet tokens go back to
  KuCoin and everything it holds there is sold, down to $1 (under that is
  dust); when an allocation funds nothing at all, the wallet's USDT goes
  back to KuCoin too. Only the BNB for gas stays in the wallet. So a session
  whose list funds nothing gathers all the money on KuCoin, as USDT (and the
  KCS for fees);
- every second: the live decision on every funded route; the best trade that
  earns more than the part of a future transfer it uses up is carried out as
  `live_run`'s cycle (the swap sent privately, then one IOC hedge, then the
  reconciliation), one cycle at a time. At $10 a side a $10 trade owes about
  $0.23 of a 1 USDT withdrawal, so small capital takes only the larger gaps;
  the rest wait for the gap to turn and refill the side for free. A route
  whose money is in transit is not traded.

**What the allocator funds (2026-10-02).** KuCoin charges 1 USDT for every
USDT withdrawal on BEP20 (minimum 10). A route that buys on chain drains the
wallet's USDT, which only comes back by withdrawal; it pays only with a large
USDT batch in the wallet. On the evidence of 2026-10-02 nothing clears its
hurdle at $200-500; from $1,000 SUP does. Two test options fund routes
whatever their hurdle, at their smallest ($20 of tokens, $10 trades):
`--test-top N`, the N best-ranked tradable routes that made money on paper,
re-chosen as the list changes (a route held stays while it ranks within
N + 2); and `--test-route SYMBOL`, one route pinned for the session.

**Stop:** Ctrl+C (after the current step; a second press stops at once,
except during a cycle); create `runs\multi\live\KILL`; or by itself at
`--hours` or `--max-cycles`, at the daily loss limit, or on a halt: a
reconciliation that disagrees, an exposed swap, a transfer of unknown fate.

**After, or whenever:**

- `python -m scripts.multi_report`: money per route and in total, price moves
  apart, transfers, idle capital, return beside T-bills; dry runs apart.
- `python -m scripts.live_report --dir runs/multi/live/journal`: the latest
  session, cycle by cycle.
- `python -m scripts.multi_transfers`: the transfers. A run stopped in the
  middle of one leaves it to the next run, which looks it up by itself (a
  withdrawal by its remark, a deposit by its hash). One of unknown fate
  (`uncertain`, a halt): look it up (KuCoin's withdrawal or deposit
  history; its remark is `arbsim` and the first 12 characters of its id; or
  the chain by its hash), then
  `python -m scripts.multi_transfers --resolve <id> --as credited|failed --note "..."`,
  then "Clearing a halt" below with `--live-dir runs/multi/live`.
- `python -m scripts.live_status --live-dir runs/multi/live`: must end
  `NOTHING OPEN.`

**While it runs, do not** deposit, withdraw or trade by hand on either venue,
and do not run `live_run` on the same wallet (one armed session per wallet).

**What a live test can show.** The project's verdict of 2026-09-23 stands.
At this polling speed and fee tier, no route clears its costs by enough to
be a business. POP, the one route that passed, is capped by KuCoin's book.
On 2026-09-24 the POP-USDT book held 11,088 to 19,338 POP (about $21 to $37)
within 25 bps of the best ask. A $50 cycle therefore tests the plumbing: that
the swap, the hedge, the books and both venues' balances agree. The
reconciliation's tolerances are absolute and sized to one cycle: one raw
unit for the wallet's tokens, the receipts' gas plus the preflight's gas
budget for its BNB, one size step of the base on KuCoin, one cent of USDT,
and a tenth of a cent of KCS. It does not test a source of profit.

## The tools

| command | what it does | sends |
|---|---|---|
| `python -m scripts.kucoin_preflight` | reads the key's record (permissions, version, site, region), the account's mode (Classic or Unified) and type, the balances, each symbol's rules, the account's own taker fee beside the one `live_once` decides with, and the clock | GETs only |
| `python -m scripts.rehearse_live` | runs `EvmTrader.execute()` against the real pool under state overrides: both directions, V3 and V2, approval then swap | `eth_call` and `eth_estimateGas` only |
| `python -m scripts.live_once` | runs one full cycle: fresh market, the engine's decision, sizing, preflight, typed confirmation, `CycleRunner`, reconciliation, one log line | nothing (unarmed) |
| `python -m scripts.live_status` | reads the books, the audit log, both venues' balances, the wallet's nonces and open orders, looks up a hedge whose fate is unknown, then prints an unwind plan. With `--resolve`, first appends one `resolved` record to the local audit log | GETs and reads only |
| `python -m scripts.live_report` | reads one run's journal and prints its timeline, the P&L split by cause, the latencies, the market after the hedge and the swaps around ours (see "The journal"); a `live_run` session cycle by cycle | nothing: it reads a file |
| `python -m scripts.live_run` | the live loop (section "Running live"); without `--arm` a dry run of the same loop | with `--arm` and the typed phrase: swaps, hedges, the inventory buy and router approvals |
| `python -m scripts.new_wallet` | writes a new wallet's key into the key file and prints its address | nothing |
| `python -m scripts.multi_scan` | the scanner: every route watched, paper-traded and ranked; the list every 10 minutes | nothing (public data only) |
| `python -m scripts.multi_rank` | prints the list from the state file, with every figure of a route (`--route`) | nothing |
| `python -m scripts.multi_validate` | checks the ranking out of sample: each day's list decided on the days before, judged on the day (funded routes, the best-scored, every route; Spearman) | nothing: it reads the state file |
| `python -m scripts.multi_trade` | the multi-route trader; without `--arm` a dry run of it | with `--arm` and the typed phrase: swaps, hedges, inventory orders, approvals, withdrawals and deposits |
| `python -m scripts.multi_report` | the multi-route money: per route and in total, price apart, transfers, idle capital, return | nothing: it reads files |
| `python -m scripts.multi_transfers` | lists the transfers; `--resolve` closes one of unknown fate after the owner looked it up | nothing: it writes the local state file |

## Preconditions, all of them, before any authorised session

1. **The operator's own keys, in the environment, and nowhere else.**
   `ARBSIM_EVM_PRIVATE_KEY`, `KUCOIN_API_KEY`, `KUCOIN_API_SECRET`,
   `KUCOIN_API_PASSPHRASE` and `KUCOIN_API_KEY_VERSION`. Keys are never read
   from `config.yaml`, never passed as arguments, never pasted into a chat
   and never written to a file in the repository. Set them in the shell that
   runs the command, and close that shell afterwards.
   - **The key version.** Set `KUCOIN_API_KEY_VERSION` to the version KuCoin's
     API Management page shows for the key. Keys created now are version 3;
     unset, requests declare version 2, and KuCoin refuses a request that
     declares the wrong version, so the very first read can fail before
     anything else is checked (the preflight's refusal then says to set 3).
     When the key's record can be read, the preflight prints its own version
     (`apiVersion`) and refuses a mismatch with the exact value to set.
2. **The KuCoin key has General, Spot, Transfer and FlexTransfers, and
   nothing else.**
   - KuCoin's API names the withdrawal permission `Transfer` ("Transfer
     (Withdrawal)" in its change log) and the move between your own Funding
     and Trading accounts `FlexTransfers` (`InnerTransfer` in some key
     records); `Margin`, `Futures`, `Unified` and `Earn` are the others.
     Since the owner's decision of 2026-10-02 the system withdraws and
     deposits by itself, so `kucoin_preflight` accepts `General`, `Spot`,
     `Transfer` and `FlexTransfers` (or `InnerTransfer`), says `can withdraw
     yes` when it can, and refuses any other permission, including one
     KuCoin adds later. (Until 2026-09-29 it looked for the word "withdraw";
     from then until 2026-10-02 it refused any key that could withdraw.)
   - An IP whitelist with this machine's address: KuCoin requires one on a
     key with `Transfer`. The preflight prints `IP restricted yes`.
   - **A Classic account on KuCoin's global site.** The trader places and
     reads orders through KuCoin's current spot order API,
     `/api/v1/hf/orders*` (ported on 2026-09-29; the `/api/v1/orders` family
     it used before is listed by KuCoin as abandoned). The preflight refuses:
     - an account in the **Unified Trading Account** mode
       (`GET /api/ua/v2/account/mode` answers `UNIFIED`): it trades through
       a different API (`/api/ua/v2/...`) that this trader does not speak.
       KuCoin 5.0 makes Unified the default "from October 2026", with a
       guided migration for existing accounts, so this can change between
       one day and the next;
     - a key of any **site** but the global one (`siteType` in the key's
       record must be `global`). KuCoin Türkiye is a separate site whose API
       is `https://api.kucoin.tr`; this trader sends everything to
       `https://api.kucoin.com` and does not support it. The preflight prints
       the site and the KYC region.
   - The account **type** is no longer a reason to refuse. KuCoin merged its
     classic and high-frequency spot systems in 2024; every classic account
     orders through `/api/v1/hf/orders`, and `GET /api/v1/hf/accounts/opened`
     only says where the spot balances are kept: `true` under `trade_hf`
     (accounts that opened high-frequency trading before 2024), `false` under
     `trade`. The preflight, `live_once`'s reconciliation and `live_status`
     all read the balances from the account type it names.
3. **A fresh wallet funded with the test amount only.** Create a new address
   for this and never reuse it. Every bug is bounded by what the address
   holds, so keep that small:
   - Buy on chain, sell on KuCoin (`buy_dex_sell_cex`): $50 of USDT (BEP-20)
     in the wallet, plus about 27,000 POP on KuCoin. The hedge sells what the
     swap delivers, and the preflight asks for 1% headroom above the quote.
   - Sell on chain, buy on KuCoin (`buy_cex_sell_dex`): about 26,500 POP in
     the wallet, plus $50 of USDT on KuCoin (hedge size × limit × (1 + fee)).
   - Gas: 0.002 BNB, about $1.50. One approval and one swap estimated at
     46,588 and 165,078 gas on 2026-09-24. At BSC's 0.05 gwei they cost well
     under a cent. The preflight budgets 430,000 gas at twice the current
     price.
   - Nothing else. No NFTs, no LP positions, no approvals the operator did
     not make through this tool.
4. **The fee: with "Pay Fees with KCS" on (the operator's setting since
   2026-10-01), run with `--kcs-discount` and hold some KCS.**
   - Seen on the first real fill: the fill reports its fee in USDT, USDT is
     not charged it, and KCS worth 56% of it is taken instead (KuCoin's help
     page says 80%). The KCS may come from the Trading or the Funding
     account; the balances read both. The reconciliation accepts a KCS
     deduction worth 30–105% of the fee and reports the fee as paid.
   - With KCS pay off, the fill's own fee in USDT is the whole cost of the
     hedge; leave `--kcs-discount` out.
   - `live_once` and `live_run` decide with the full class fee (POP's class
     3: 30 bps, not 24) unless run with `--kcs-discount`; `holds_kcs` comes
     from that option, not from `config.yaml` (changed 2026-09-29, `0f569cb`).
   - The preflight reads the account's actual taker fee on the symbol
     (`GET /api/v1/trade-fees`) and prints it beside the class fee the
     engine reads from the ticker and the fee `live_once` decides with,
     with a WARNING where they differ. A difference between the first two
     means the VIP level or the market's class is not what the engine
     assumes: find out why before any test.
5. **Clean books.** `python -m scripts.live_status --live-dir runs/live`
   exits 0: not halted, no open position, no unresolved transaction, no
   settled swap without a cycle record, no pending nonce, no open KuCoin
   order. `live_once` checks the audit log itself and refuses to start
   while it shows an unresolved exposure, an unresolved transaction or a
   settled swap no cycle accounts for.

## The commands, in order

Each command is pasted into CMD from the repository root. Send back the
full output of each one.

1. **Tests and paper replication**, about 1.5 minutes:
   ```
   python -m pytest
   python -m arbsim selftest
   ```
   Every test must pass and all 8 check groups must match the paper.
2. **Rehearsal against the real pool**, about 2 minutes, no keys needed:
   ```
   python -m scripts.rehearse_live --token POP --pool 0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142 --notional 50
   ```
   Every line must read `[PASS]`: V3 and V2, sell and buy, approval and
   swap.
3. **KuCoin preflight**, a few seconds, with the operator's key:
   ```
   python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=55 --need POP=27000
   ```
   It must end `RESULT: PASS`. Send back the whole output; the lines that
   matter are `site` (must be `global`), `account mode` (must be
   `CLASSIC`), `account type` (the `hf/accounts/opened` flag and where the
   balances are), `permissions` (General, Spot, Transfer, FlexTransfers at
   most), `key version`, and
   the `taker fee` line with any WARNING under it. **Run it again on the day
   of the test, immediately before step 5**: KuCoin moves accounts to the
   Unified mode from October 2026, and a migrated account is refused (the
   trader would need a port to the UTA API first).
4. **Status before the cycle**, a few seconds:
   ```
   python -m scripts.live_status --live-dir runs/live --token POP=0xa3cfb853339b77f385b994799b015cb04b208fe6 --token USDT=0x55d398326f99059fF775485246999027B3197955
   ```
   Must end `NOTHING OPEN.`, with the wallet showing the funded amounts.
5. **One cycle**, about 2 minutes, with both keys set:
   ```
   python -m scripts.live_once --token POP --pool 0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142 --notional 50
   ```
   - It prints the market and both directions priced from the pool's
     quoter and from the book walked to the hedge's limit. It then prints
     the decision.
   - When the decision is `TRADE`, it shows the preflight of both venues,
     the swap, the hedge and the caps, then asks for `POP 50.00` to be typed
     at the terminal. Piped input is refused. The phrase must be typed
     within 30 s of the decision. After that the book it was priced on is
     stale, the cycle is refused, and the command has to be run again.
   - After the confirmation it prices the cycle again, on the websocket
     book and a fresh quote from the pool, and goes on only if the same
     decision still trades in the same direction; the swap's minimum, its
     deadline and the hedge's limit are then set from those prices.
   - Unarmed, it builds, estimates and signs the approval and the swap, and
     builds the hedge order (`POST /api/v1/hf/orders/sync`, an
     immediate-or-cancel limit). It prints all three and sends none of them.
   - Before the cycle runs it writes a `cycle_start` record to the audit log
     with both venues' balances, the market and the swap's deadline.
     `live_status` prints them, so they are on disk even if the process
     dies mid-cycle.
   - It reconciles both venues and appends one line to
     `runs/live/live_once.jsonl`.
   - It holds `runs/live/live.lock` for its whole run. A second `live_once`
     on the same directory is refused. The one-open-position cap only holds
     for one process at a time. A lock left by a process that died is
     reported, never removed by the tool. Check both venues with
     `live_status`, then delete it by hand.
   - With `--rehearse-direction buy_dex_sell_cex` (or `buy_cex_sell_dex`),
     a cycle the decision refused is still carried through, dry, so the
     whole path can be inspected on a quiet market. That option refuses to
     run if any trader is armed.
6. **Status after every cycle**:
   ```
   python -m scripts.live_status --live-dir runs/live
   ```
7. **The run's journal**, after every cycle, whatever its result:
   ```
   python -m scripts.live_report
   ```
   Send back its whole output, and keep the file it names
   (`runs/live/journal/…_TOKEN.jsonl`): a loss is explained from it.

Without `ARBSIM_EVM_PRIVATE_KEY`, `live_once` builds the swap for the
public Hardhat account #0 and writes its balances in by state override. The
log line records this as `"funds": "simulated by state override"`. Without
KuCoin keys it skips the exchange preflight. It builds the hedge with a
placeholder key, and that request is never transmitted.

## The journal: every step of a run, and how to explain a loss

Every `live_once` run writes `runs/live/journal/<UTC time>_<TOKEN>.jsonl`.
The path is printed at the start; `--journal-dir` puts it elsewhere. It is
one JSON line per event. `t` is the wall clock in UTC seconds; `mono` is
seconds on a monotonic clock, so latencies between steps are exact. Every
log message of the live code, down to DEBUG, goes into the same file in
order. The console shows errors only. The audit log (`audit.jsonl`: intents,
outcomes, exposures, halts) and the one summary line per run in
`live_once.jsonl`, which now names its journal, are unchanged.

| event | what it records |
|---|---|
| `run_start` | the command's options and the code's commit (`+dirty` if files differ from it) |
| `route` | chain, DEX, pool, symbol, tokens, the wallet's address, the private send route |
| `market` (`decision`) | the KuCoin book, 20 levels a side, with its source and age; the pool's price and reserves; the fee class and fee; gas; the native token's price |
| `decision` | both directions priced (swap quote, hedge walked to its limit, fee, gas, P&L), the decision and its reason, the tokens' decimals |
| `preflight` | wallet and KuCoin balances, allowance, gas budget, problems found |
| `confirm_asked`, `confirm_answered` | the phrase, and how long it took to type |
| `approval` | the approval transaction, when one was needed |
| `market` (`send`) | the book and the pool again after the confirmation, the fresh quote, the cycle priced again, the hedge's limit |
| `cycle_begin` | the swap as sent (amount, quote, minimum, deadline); the hedge's decided price and limit |
| `swap_simulated`, `tx_built`, `relay_send`, `tx_sent`, `tx_outcome` | the simulation before signing; the transaction as signed (nonce, gas, fees, hash); each relay's answer and time; the receipt (block, position in the block, gas used, price paid) |
| `swap_delivered` | what reached the wallet, against the quote and the simulation |
| `cycle_hedge`, `kucoin_call`, `cycle_hedge_placed`, `cycle_fill` | the hedge as decided; every KuCoin request (body, status, answer, time; headers are never written); the placement's answer; the fill's size, funds and fee |
| `cycle_pnl` | the booked P&L in its parts: the swap's flow, the hedge's flow, fee, gas, remainder |
| `cycle_outcome`, `reconcile` | the outcome as booked; both venues' balances before and after, and any difference |
| `tape_book`, `tape_pool` | the KuCoin book (10 levels) on every change and the pool twice a second, from the swap until 60 s after the cycle (`--observe-seconds`) |
| `pool_logs` | every swap on the pool from two blocks before ours to two after: position in the block, amounts, sender, gas price |
| `run_end` | the exit status and why the run stopped |

Nothing secret is written. A field named like a key, secret, passphrase,
signature or private key is replaced by `[redacted]` at any depth, and the
signed request headers are never passed in (`tests/test_live_journal.py`).
A failure to write never reaches the cycle: the journal cannot stop a hedge.

`python -m scripts.live_report` reads the latest journal (or the file
named). Under WHERE THE MONEY WENT it prints the P&L as decided, as priced
again at send time, and as realised. It then splits realised minus send-time
into parts that add up exactly; the `unexplained` line should read $0.0000.

| part | a loss here means |
|---|---|
| decided → send (above the split) | the market moved while the phrase was typed |
| swap | a sale on chain returned less than its quote: the pool moved before the swap landed |
| hedge size | a buy on chain delivered fewer tokens than priced, or the hedge filled only in part |
| hedge price | the hedge filled below (a sale) or above (a buy) the book at send time: the book moved before the order reached it |
| fee | the account paid more than the fee priced: compare `kucoin_preflight`'s fee column |
| gas | the transaction paid more gas than priced |
| residual | base left over after the hedge, valued at the decided price |

**Price or trading.** A `live_run` session values everything it holds on
both venues (WOD, USDT, BNB, KCS) at its start and at its end. WOD is
marked at KuCoin's mid, or at the pool's price when there is no book; BNB
and KCS at their tickers. The change in value splits exactly in two:

- **from prices**: the end holdings revalued from the start's prices to the
  end's, with nothing traded. This is the token's price moving against the
  inventory, and it does not depend on the arbitrage;
- **from trading**: the change in holdings, valued at the start's prices.
  This is the arbitrage with its fees and gas, with the price held still.
  It is set beside what the cycles booked; the rest is shown as "outside
  the cycles": a discounted fee paid in KCS, gas of refused swaps, money
  moved by hand.

`live_run` prints the split when it stops, and `live_report` prints it with
a line per asset and the value's low and high through the session (from the
balances recorded every minute). The setup's inventory buy and approvals
happen before the start value is taken, and are listed apart.

Two sections help find the cause.

- **WHO ELSE TRADED THE POOL AROUND OUR SWAP** lists every swap in our block
  and the two either side. A swap in our direction at a lower index in our
  block means someone else took the gap first. The speed study found this
  at index 1 of the first block on AKE, MUBARAK, UB and HANA.
- **THE MARKET AFTER THE HEDGE** shows the KuCoin mid and the pool 5, 30 and
  60 s after the hedge answered. If they keep moving against the trade,
  the gap was the start of a move, not a mispricing. The replays called this
  reversal.

## Caps

These are the `SafetyRails` defaults. They cannot be changed at runtime:
changing one means editing the code.

| limit | value |
|---|---|
| per trade | $50; a hedge may run 5% over, since it is sized on the delivery at the limit price. Before the swap the rails clear the hedge at the quote plus 1%, and the hedge is never sent larger than what they cleared: a delivery above that leaves a recorded residual |
| per day, swaps | $500 of notional |
| per day, the exchange | $500 of hedge notional, with the same 5% tolerance |
| open positions | 1 |
| daily realised loss | $25; reaching it **halts** the bot, it does not just refuse one order |
| transactions and orders per day | 100 (an approval counts) |
| gas price ceiling | 5 gwei on BSC (1 on Base, Arbitrum and Optimism, 20 on Ethereum); cannot be switched off |
| swap slippage | 50 bps in `live_once`; the trader refuses more than 100 |
| hedge price margin | 25 bps past the decided price; at most 100 |
| swap deadline | 20 s on BSC (30 s on the L2s and Avalanche, 120 s on Ethereum), carried in the calldata (`multicall(deadline, [swap])` on the SmartRouter) |
| approval | exactly the trade's amount, never unlimited |
| dust | an unhedged remainder under $0.50 is inventory, not a position |

## When something goes wrong

The bot halts on every state below except a reverted swap. A halt writes
`runs/live/KILL` with the reason, and nothing more is sent until a human
deletes that file. Run `live_status` first every time. It prints what is
open and the orders that would close it, and it sends nothing.

### Exposed, outcome unknown: a swap was sent and nobody knows whether it ran

The log shows `EXPOSED ... outcome is unknown`, and the audit log holds
the swap's `intent` with no `mined` record after it. `live_status` lists it
as unresolved, together with its nonce state.

1. **Do not hedge.** Hedging a swap that never ran opens the position the
   hedge was meant to close.
2. Look the hash up on BscScan, or read `live_status` again, which asks
   for the receipt.
   - **Mined and succeeded**: the tokens moved and nothing hedged them.
     `live_status` reads the amount the swap moved from the receipt's
     Transfer events. It prints `the swap is MINED and succeeded: it moved
     N POP`, followed by the IOC order for exactly that amount at the
     current book less the margin. Place that order by hand, then
     reconcile. If the wallet's token address is not known to
     `live_status` (no `--token` and no cycle record), it prints only the
     receipt step. Take the amount from the receipt on BscScan.
   - **Mined and reverted**: only gas was spent. Nothing needs flattening.
   - **Not mined, nonce held in the mempool**: the swap carries a deadline
     (20 s on BSC). Mined after that, it reverts and costs only gas. To free the
     nonce sooner, send the cancel that `live_status` prints (step 2 of its
     plan): a zero-value transfer to the wallet itself at the same nonce,
     with both prices raised 12.5% (`EvmTrader.cancel`). There is no CLI for
     sending it, and sending it requires arming.
   - **Not mined, nonce free** (at or above the pending nonce): the endpoint
     asked holds nothing at that nonce. That is not proof that nothing
     happened. A swap declared unknown seconds after it was sent (a Ctrl-C
     in the receipt wait, a lost answer) may not have reached that endpoint
     yet, and it can be mined until its deadline. The intent record
     carries the deadline, and `live_status` reads it:
     - before the deadline plus 60 s, it prints `WAIT n s and read again`.
       Do that.
     - after it, it prints `the nonce is free`. Mined now, the swap would
       revert, so nothing can have swapped. Confirm the wallet balance.
     - with no deadline recorded (an approval, or a record from before this
       field existed), it concludes nothing. Take the nonce with a cancel
       before treating the transaction as never sent.
3. A hedge that **may or may not exist** (`hedge_unknown`): **resolve it
   within 48 hours.** Find it by its clientOid, on its market:
   - `GET /api/v1/hf/orders/client-order/<clientOid>?symbol=POP-USDT`
     returns the order active or done;
   - `GET /api/v1/hf/orders/done?symbol=POP-USDT&limit=100` lists the
     market's done orders, newest first (`lastId` pages further back).

   `live_status` prints both and reads them itself when the KuCoin key is
   set. KuCoin keeps a cancelled order (an IOC that filled nothing) for 2
   days and a filled one for 7; after that neither read can find it.
   Whether a partly filled IOC counts as cancelled or filled is not
   documented, so 48 hours is the limit for every hedge. "Not found" proves
   nothing: placement is asynchronous and both reads can lag the order. So
   never place the hedge again because a lookup did not find it. The cycle itself never resends one: a second placement
   is how one hedge becomes two, or three. KuCoin answers other than a clear
   refusal (`500000` in an HTTP 200, `230005` "system busy", `102426`
   "duplicate clientOid", an HTTP 5xx, any code not on the trader's refusal
   list, an accepted order without an id, or an answer naming another
   clientOid) also end in this state, never in "not placed". (The abandoned
   `GET /api/v1/order/client-order/<clientOid>` saw only active orders; the
   trader no longer uses it.)
4. **The hedge is in neither list**, or 48 hours have passed. Settle it
   from the balances and the ledger. The `cycle_start` record holds
   KuCoin's base and quote balances from before the cycle, and
   `live_status` prints them under "balances before the latest cycle".
   Read the account now (`live_status` with the key set; it reads the
   account type the balances are under).
   - A sale hedge that filled lowered the base by its size and raised the
     quote by its funds less the fee.
   - A buy hedge moved them the other way.
   - Unmoved balances mean it did not fill.
   - A partial move is a partial fill. Flatten the rest as below.
   - The ledger shows each trade: `GET /api/v1/hf/accounts/ledgers?currency=POP&bizType=TRADE_EXCHANGE`
     (the last 7 days) for balances under `trade_hf`, or
     `GET /api/v1/accounts/ledgers?currency=POP&bizType=TRADE_EXCHANGE`
     (24 hours a request, a year back) for balances under `trade`. Which of
     the two holds a `trade` account's HF orders has not been checked on a
     real account: read both.

### A settled swap no cycle accounts for

`live_status` lists `settled swaps no cycle record accounts for`: the audit
log shows the swap `mined` and succeeded, and nothing after it. The process
was killed between the swap and the cycle's own record. An interruption
the process can catch (Ctrl-C, a cancelled task) is recorded as an
exposure and halts, including one while the delivery is being measured.
Treat it as an open, unhedged position:

1. Read the wallet and the KuCoin balances and orders.
2. Compare them with the balances before the cycle.
3. Hedge what the swap moved, by hand.
4. Resolve it by its hash.

`live_once` refuses to start until then.

### Partial fill: the hedge filled in part, or not at all

The log shows `the hedge filled X of Y`, `EXPOSED` and an `exposed` audit
record. After a buy on chain, the unfilled POP is still in the wallet. After
a sale on chain, it is owed.

1. `live_status` prints the remainder and two ways to flatten it:
   - an IOC limit order on KuCoin at the current top of book, 25 bps worse,
     rounded to the size step;
   - the swap back on chain.
2. Pick one, by hand. On a book as thin as POP's, the IOC may itself fill
   only in part: check again after it.
3. A remainder below KuCoin's minimum can only be flattened on chain, or
   held and written down.

### Reverted swap

The receipt status is 0 and the log shows `mined but reverted`. Gas is
spent and nothing swapped. The cycle books the gas as a loss through
`note_settled` and frees the position slot. This is the one failure that
does not halt, because it opens no position. Find the cause before the next
run: the minimum output after the pool moved, an expired deadline, the
allowance, or the balance. Two reverts in a row mean stop.

### Stuck transaction

`live_status` shows `N transaction(s) waiting in the mempool`, usually
because the gas price was undercut.

- **A stuck swap** is bounded by its deadline. Past it (20 s on BSC) it
  can only revert.
- **A stuck approval** is harmless, but it holds the nonce, and every later
  transaction queues behind it.
- **To free the nonce**, send the cancel above. The gas ceiling is raised by
  the same 12.5% for a replacement, so a transaction sent at the ceiling can
  still be replaced.

### Delivery below the minimum, or not measured

- **Below the minimum**: the swap delivered less than the router enforced
  on the pool's output. The token takes a cut in transfer. The cycle is
  booked at what arrived and the bot halts, because every later trade would
  repeat the cut. Do not trade that token again with this tool.
- **Not measured**: the hedge was sized on the simulation. Read the wallet
  balance and flatten any difference by hand.

### Reconciliation mismatch after a cycle

`live_once` prints `reconcile:` with each difference, how far off it is and
what was allowed, and halts if anything was sent. Either the books or a
venue is wrong. Find out which from the venues' own histories before
anything else is sent. A balance that could not be read after the cycle is
a difference too. An agreement prints which reading matched: `as
reported`, or `the fee paid in KCS at the discount`.

### Clearing a halt

Clear a halt only after both venues are reconciled and every step above is
done. Then:

1. Write down what happened and what was done.
2. If a position was closed by hand, edit `runs/live/exposure.json`. Set
   `open_positions` to the number really open, usually 0, and add any
   realised loss to `realised_pnl_usd`.
3. Resolve the exposure in the audit log, naming the swap's hash or the
   hedge's clientOid as `live_status` printed them:
   ```
   python -m scripts.live_status --live-dir runs/live --resolve 0x<swap hash> --note "sold 13378 POP by hand at 0.00186; exposure.json set to 0 open"
   ```
   The audit log is append-only. Without this record `live_status` keeps
   reporting the exposure and reprints its unwind order, which would be a
   second flattening of a position already closed. The command refuses a
   reference that names nothing open and a note that is empty. Resolve each
   unresolved transaction and each settled swap no cycle accounts for the
   same way, by its hash, once its receipt is known and booked. `live_once`
   reads the audit log and refuses to start while any of them is open,
   whatever `KILL` and `exposure.json` say.
4. Delete `runs/live/KILL`.
5. Run `live_status` again: it must end `NOTHING OPEN.`

## How arming works (since 2026-09-29)

Authorised by the operator in writing on 2026-09-29 ("Do everything
necessary to get it running live ... I should be able to hold USDT on KuCoin
and run the system directly"), with the keys supplied by the operator in the
key file. Arming is confined to `scripts/live_run.py`:

- **One flag, `--arm`, decided in one place.** `arbsim.live.runner.arming_gate`
  returns armed only when all of these hold, and `live_run` stops (it does
  not fall back to a dry run) when any fails:
  1. the wallet's key is set and can sign; the funds are the wallet's own;
  2. the KuCoin key is set and its preflight found nothing at all;
  3. `--rehearse-direction` is not given;
  4. the chain has a private send route (`live_run` takes no option to
     change it);
  5. the audit log is readable line by line and shows nothing open; the
     rails' books show no open position; today's loss is under the limit;
     nothing is halted;
  6. the operator typed the session's phrase, with its one-time code, at a
     terminal (piped input is refused, and `main()` refuses an answer handed
     in by its caller when `--arm` is given).

  The trader that will place the orders runs the KuCoin preflight a second
  time before any order is sent, and the loop is built before anything is
  bought or approved.
- **One set of rails** for everything: `SafetyRails(runs/live, armed=armed,
  max_trade_usd=min(50, 1.1 × notional), max_daily_loss_usd=--max-daily-loss)`,
  passed to both traders. `CycleRunner` refuses two sets of books, and a swap
  armed without its hedge or the reverse; an armed `EvmTrader` refuses a
  state-overridden RPC.
- **A loop, within stops.** Each decision to trade runs one cycle; the
  session stops at its cycle and time limits, the loss limit, any halt, or
  Ctrl+C. One process per live directory (the lock).
- **The tripwire.** `tests/test_live_scripts.py` still holds every other
  script to the literal `armed=False`. For `live_run.py` it allows
  `armed=armed` only where `armed` is bound exactly once, as the first
  value unpacked from `arming_gate(...)` called with keywords. The option
  list must mention arming only as `--arm`. No script may assign arming,
  the rails or the RPC after construction, reach for `setattr`, `vars` or
  `__dict__`, or read the environment itself. Edits that would arm another
  way are listed in the test and each is caught.
  - Every script that names a trader class is on the scanned list.
  - The classes are called only by name, with at most their one or two
    leading arguments positional, so arming can pass only by keyword. No
    aliases, and no class names in strings.
  - `tests/test_live_run_session.py` runs `live_run`'s own setup against
    fakes and checks which objects are built armed in each session:
    confirmed, a wrong phrase, a preflight problem, no wallet key, an open
    position, no `--arm`, a caller answering for the operator, a bad
    option. Feeding the gate `confirmed=True`, an empty problem list or a
    fake wallet makes one of them fail (each tried, 2026-09-29).

The first complete cycle (2026-10-01 14:40 UTC, WOD, $9, buy on KuCoin and
sell on chain), on the real venues:
- **The swap** went to BlockRazor in 0.27 s and was mined 1.40 s later, at
  position 49 in its block. It delivered exactly its quote: 8.998519 USDT for
  1,602.6 WOD. No other swap touched the pool within two blocks.
- **The hedge** answered 0.67 s after the receipt. It filled 1,602.6 WOD in
  full at the decided price, 0.00558 (limit 0.00559).
- **P&L:** decided +$0.0285; booked +$0.0236 at the reported 0.0268 USDT fee;
  about +$0.0354 with the fee as paid.
- **The fee with "Pay Fees with KCS" on:**
  - the fill reports 0.026827524 USDT, and USDT is not charged it;
  - 0.00203928 KCS is taken instead: 56% of the fee at KCS 7.38, not the 80%
    KuCoin's help page states.

  The reconciliation now accepts a KCS deduction worth 30–105% of the fee.
  It reports the fee as paid beside the one booked (`fee_as_paid` in the
  journal, "with the fees as paid" in the summary). That cycle halted the
  session because the reading then expected 80%.
- **The end-of-session valuation** read the wallet's dollars and gas coin
  from before the swap and its token from after it. Public endpoints sit
  behind load balancers whose nodes lag one another. The wallet's balances
  are now read at one block, never older than our last swap's, and asked
  again when a node lacks it.

What the first armed session (2026-09-30, 17:39–21:39 UTC) showed on
the real venues:
- **The KuCoin order path works.** One IOC buy went through
  `POST /api/v1/hf/orders/sync` in 0.40 s. It was unfilled, since its limit
  was stale, and the answer read `status done, dealSize 0, canceledSize
  76.5`. The order's record (`GET /api/v1/hf/orders/{id}`, 0.41 s) read
  `dealSize 0, dealFunds 0, fee 0, feeCurrency USDT`. Both were booked
  correctly.
- **The private send route works.** Two approvals went to BlockRazor, which
  accepted each in about 0.09 s. They were mined 0.9 s and 1.3 s after the
  send, at positions 18 and 33 in their blocks, for 46,206 and 46,977 gas
  at 0.05 gwei ($0.0036 together).

Still open:

- **KuCoin, not yet seen on a real account:**
  - what the clientOid lookup answers for an order it cannot show;
  - which code a short balance draws (102421, 200004 or 400100 are all
    read as refusals);
  - what a fill's `fee` and `feeCurrency` say with KCS pay on;
  - a filled IOC's record. Run
  `kucoin_preflight` with the operator's key before anything else, and
  again on the day. If the authorising session wants the signed order path
  proven without trading, KuCoin's `POST /api/v1/hf/orders/test` accepts
  the same body and "the order will not enter the matching system"; it is
  still a POST, so it needs that session.
- **Latency.** Every cycle sends an exact-amount approval (mined before the
  cycle is priced again at send time, so it cannot run the swap's 20 s
  deadline out); receipts are polled every 0.25 s on BSC.
- **Fee-on-transfer tokens.** A token that takes a cut is caught after the
  swap (the delivery falls below the minimum and the bot halts), not avoided
  before it.
- **One check per run.** `live_once` reads the market once and exits on
  `NO TRADE`; on a quiet route most runs end there. A read-only wait for
  the trade condition, followed by the same typed confirmation, would make
  a test practical; it belongs in the authorising session with the flag.

## Changes of 2026-09-29

Three sets of changes, all unarmed; `tests/test_live_scripts.py` passes
unchanged.

**The journal** (the section "The journal" above): `arbsim/live/journal.py`
writes one JSON line per step, as described there. The swap, the relays,
the receipts, every KuCoin request, the cycle's legs and its booked P&L's
parts each write events. `live_once` records the market at the decision
and at send time, the book and the pool from the swap until 60 s after,
and the pool's swaps around ours. `scripts/live_report.py` explains a run
from its file. The reading side gained `logs()` and `transaction()` on the
RPC client (`eth_getLogs`, `eth_getTransactionByHash`).

**Committed as `579afd0`** (the live path's speed and privacy):

- **Websocket book.** `arbsim/live/ws_book.py` keeps KuCoin's public
  `/spotMarket/level2Depth50` book current in memory (no key; nothing sent
  but the subscription and pings). A market that stays quiet is seeded once
  from REST (`level2_100`) after 3 s, since this channel sends nothing until
  a book changes; a book is served only while its connection is alive (a
  frame, even a pong, within 30 s) and is forgotten on a drop.
- **Priced again at send time.** `live_once` decides on the websocket book.
  After the typed confirmation it reads the book and a fresh pool quote
  again and sends only if the same decision still trades in the same
  direction; the swap's minimum output, its deadline and the hedge's limit
  are set from those prices, and an approval an armed run needs is mined
  before this second pricing.
- **Private send route per chain.** Signed transactions go only to a
  private relay: BlockRazor's full-privacy endpoint on BSC, Flashbots
  Protect on Ethereum, the sequencers' own endpoints on Base, Arbitrum and
  Optimism (no public mempool there). There is no public fallback; a chain
  with no route is refused before anything is signed or recorded, and a
  relay that reports another chain id is refused. `--send-rpc chain=url`
  replaces a chain's route. Every read stays on the public nodes.
- **20 s swap deadline on BSC** (30 s on the L2s and Avalanche, 120 s on
  Ethereum), with the receipt wait following it.
- **Receipts polled every 0.25 s** on BSC and Arbitrum (0.5 s on Base,
  Optimism and Avalanche, 1 s on Ethereum), so the hedge is not left a
  second behind the swap.
- **Legacy gas price on BSC**, never below 0.05 gwei, the floor BSC's
  private relays accept.

**This port** (KuCoin's current API, `docs/research/kucoin-port-2026-09-29.md`):

- **Key permissions are an allowlist**: General and Spot then; since
  2026-10-02 also Transfer (withdrawal) and FlexTransfers, for the
  multi-route system's own transfers. KuCoin calls withdrawal `Transfer`,
  which the old check (the word "withdraw") passed.
- **Orders on `/api/v1/hf/orders*`.** The hedge is placed with
  `POST /api/v1/hf/orders/sync` (same body), whose answer says `done` and
  how much matched; the order is read back with
  `GET /api/v1/hf/orders/{orderId}?symbol=` for its funds and fee, and a
  record that disagrees with the answer leaves the fill unknown. An order
  whose answer was lost is looked up with
  `GET /api/v1/hf/orders/client-order/{clientOid}?symbol=` (which now finds
  done orders too) and in `GET /api/v1/hf/orders/done?symbol=&limit=100`;
  open orders with `GET /api/v1/hf/orders/active/page`, and without a
  symbol through `GET /api/v1/hf/orders/active/symbols` first. Every
  idempotency rule stands: an ambiguous answer is looked up, never resent.
  `102421` (insufficient balance) and `600203` (symbol not tradable) are
  read as plain refusals.
- **The account type selects the balances** (`trade_hf` or `trade`)
  instead of refusing `trade_hf`; the preflight, `live_once`'s
  reconciliation and `live_status` read the same one.
- **The preflight also refuses** a Unified (UTA) account and any site but
  `global`, prints `apiVersion` with the value to set, reads the account's
  actual taker fee beside the class fee and the fee `live_once` decides
  with, prints `priceLimitRate`, and the cycle refuses before the swap a
  hedge limit at or beyond a market's price protection.
- **Recovery** prints the HF endpoints and the 48-hour limit, and the
  ledger to read afterwards.
- **The fee `live_once` decides with is the class fee in full** unless it
  is run with `--kcs-discount` (and `kucoin_preflight` shows the same
  column). `live_once` builds its configuration from the code's defaults,
  not `config.yaml`, and those used to assume the KCS discount; with "Pay
  fees with KCS" switched off for the first test, as above, the account pays
  the full fee.
