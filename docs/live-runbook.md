# Live runbook: one cycle, by hand, and what to do when it goes wrong

**Nothing in this repository can send an order or a transaction today.**
Every trader in every script is built with `armed=False` as a literal, and
`tests/test_live_scripts.py` fails if that changes. This runbook describes
the checks, commands and recovery steps for a first live test. That test
happens only if the operator authorises it in writing, in the session that
adds arming (the last section).

**What a live test can show.** The project's verdict of 2026-09-23 stands.
At this polling speed and fee tier, no route clears its costs by enough to
be a business. POP, the one route that passed, is capped by KuCoin's book.
On 2026-09-24 the POP-USDT book held 11,088 to 19,338 POP (about $21 to $37)
within 25 bps of the best ask. A $50 cycle therefore tests the plumbing: that
the swap, the hedge, the books and the reconciliation agree to the cent. It
does not test a source of profit.

## The tools

| command | what it does | sends |
|---|---|---|
| `python -m scripts.kucoin_preflight` | reads the key's permissions, the account type, balances, symbol rules and the clock | GETs only |
| `python -m scripts.rehearse_live` | runs `EvmTrader.execute()` against the real pool under state overrides: both directions, V3 and V2, approval then swap | `eth_call` and `eth_estimateGas` only |
| `python -m scripts.live_once` | runs one full cycle: fresh market, the engine's decision, sizing, preflight, typed confirmation, `CycleRunner`, reconciliation, one log line | nothing (unarmed) |
| `python -m scripts.live_status` | reads the books, the audit log, both venues' balances, the wallet's nonces and open orders, looks up a hedge whose fate is unknown, then prints an unwind plan. With `--resolve`, first appends one `resolved` record to the local audit log | GETs and reads only |

## Preconditions, all of them, before any authorised session

1. **The operator's own keys, in the environment, and nowhere else.**
   `ARBSIM_EVM_PRIVATE_KEY`, `KUCOIN_API_KEY`, `KUCOIN_API_SECRET`,
   `KUCOIN_API_PASSPHRASE` and, if the key is not version 2,
   `KUCOIN_API_KEY_VERSION`. Keys are never read from `config.yaml`, never
   passed as arguments, never pasted into a chat and never written to a file
   in the repository. Set them in the shell that runs the command, and close
   that shell afterwards.
2. **The KuCoin key has spot trading and nothing else.**
   - No withdrawal permission. `kucoin_preflight` refuses a key that can
     withdraw.
   - An IP whitelist containing only this machine's address. The preflight
     prints `IP restricted yes`.
   - A classic trading account. A high-frequency account is refused, because
     the trader speaks only `/api/v1/orders`.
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
4. **The fee assumption matches the account.** The decision applies the
   KCS discount (`config.fees.holds_kcs`). If the account holds no KCS,
   POP's class-3 fee is 30 bps, not 24. Set `holds_kcs: false`, or the
   decision is 6 bps optimistic. A fee KuCoin takes in KCS is priced from
   the KCS-USDT ticker and reconciled against the account's KCS balance.
   Whether KuCoin reports the discounted fee in KCS has not been seen on a
   real fill.
5. **Clean books.** `python -m scripts.live_status --live-dir runs/live`
   exits 0: not halted, no open position, no unresolved transaction, no
   pending nonce, no open KuCoin order.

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
   It must end `RESULT: PASS`.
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
   - Unarmed, it builds, estimates and signs the approval and the swap, and
     builds the hedge order. It prints all three and sends none of them.
   - It reconciles both venues and appends one line to
     `runs/live/live_once.jsonl`.
   - With `--rehearse-direction buy_dex_sell_cex` (or `buy_cex_sell_dex`),
     a cycle the decision refused is still carried through, dry, so the
     whole path can be inspected on a quiet market. That option refuses to
     run if any trader is armed.
6. **Status after every cycle**:
   ```
   python -m scripts.live_status --live-dir runs/live
   ```

Without `ARBSIM_EVM_PRIVATE_KEY`, `live_once` builds the swap for the
public Hardhat account #0 and writes its balances in by state override. The
log line records this as `"funds": "simulated by state override"`. Without
KuCoin keys it skips the exchange preflight. It builds the hedge with a
placeholder key, and that request is never transmitted.

## Caps

These are the `SafetyRails` defaults. They cannot be changed at runtime:
changing one means editing the code.

| limit | value |
|---|---|
| per trade | $50; a hedge may run 5% over, since it is sized on the delivery at the limit price |
| per day, swaps | $500 of notional |
| per day, the exchange | $500 of hedge notional, with the same 5% tolerance |
| open positions | 1 |
| daily realised loss | $25; reaching it **halts** the bot, it does not just refuse one order |
| transactions and orders per day | 100 (an approval counts) |
| gas price ceiling | 5 gwei on BSC (1 on Base, Arbitrum and Optimism, 20 on Ethereum); cannot be switched off |
| swap slippage | 50 bps in `live_once`; the trader refuses more than 100 |
| hedge price margin | 25 bps past the decided price; at most 100 |
| swap deadline | 120 s, carried in the calldata (`multicall(deadline, [swap])` on the SmartRouter) |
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
   - **Mined and succeeded**: the tokens moved. Hedge the delivered amount
     by hand, with the IOC order `live_status` prints. Then reconcile.
   - **Mined and reverted**: only gas was spent. Nothing needs flattening.
   - **Not mined, nonce held in the mempool**: the swap carries a 120 s
     deadline. Mined after that, it reverts and costs only gas. To free the
     nonce sooner, send the cancel that `live_status` prints (step 2 of its
     plan): a zero-value transfer to the wallet itself at the same nonce,
     with both prices raised 12.5% (`EvmTrader.cancel`). There is no CLI for
     sending it, and sending it requires arming.
   - **Not mined, nonce free** (at or above the pending nonce): no node holds
     the transaction. Nothing happened. Confirm the wallet balance.
3. A hedge that **may or may not exist** (`hedge_unknown`): find it by its
   clientOid among the market's done orders
   (`GET /api/v1/orders?status=done&symbol=POP-USDT`, printed by
   `live_status`, which reads it itself when the KuCoin key is set). Do not
   rely on `GET /api/v1/order/client-order/<clientOid>`. It sees only active
   orders, and KuCoin answers "order not exist" there for a settled order
   too. An IOC hedge settles at once, so that answer proves nothing. Never
   place the hedge again because a lookup did not find it. The cycle itself
   never resends one: a second placement is how one hedge becomes two, or
   three.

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

- **A stuck swap** is bounded by its deadline. Past 120 s it can only
  revert.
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

`live_once` prints `reconcile:` with the difference and halts, if anything
was sent. Either the books or a venue is wrong. Find out which from the
venues' own histories before anything else is sent.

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
   unresolved transaction the same way, by its hash, once its receipt is
   known and booked.
4. Delete `runs/live/KILL`.
5. Run `live_status` again: it must end `NOTHING OPEN.`

## How arming would be added (described, not implemented)

Arming is a code change made in a session the operator has authorised in
writing, with the keys supplied by the operator in their own shell. Nothing
in this repository reads an arming flag, an environment variable or a
config key, and none should be added for convenience. The change would be
confined to `scripts/live_once.py`:

- **One flag**, for example `--arm`, on `live_once` only. It would be
  honoured only when all of the following hold:
  1. both keys are present and the wallet can sign;
  2. the KuCoin preflight passes with no problem at all;
  3. the funds are the wallet's own, not simulated;
  4. `--rehearse-direction` is not given;
  5. the decision is `TRADE`;
  6. the typed confirmation matches.
- **One set of rails** for everything. Build
  `SafetyRails(runs/live, armed=True)`, then pass that same object to
  `EvmTrader(..., armed=True)` and `KuCoinTrader(..., armed=True)`.
  `CycleRunner` refuses two sets of books, and refuses a swap armed without
  its hedge or a hedge armed without its swap. An armed `EvmTrader` already
  refuses to be built on a state-overridden RPC.
- **One cycle per invocation.** No loop, and no retry of a refused
  decision.
- **The tripwire moves deliberately.** `tests/test_live_scripts.py`
  asserts that every trader in the live scripts is built with the literal
  `armed=False`, that every call naming `armed` passes that literal, that
  no script assigns arming, the rails or the RPC after construction or
  reaches for `setattr` or `__dict__`, and that no option mentions arming.
  Both traders and the rails also refuse those assignments at runtime. The
  authorising session
  changes that test in the same commit as the flag, and the commit message
  cites the authorisation.
- **The first armed run is one $50 cycle.** Reconcile both venues to the
  cent with `live_status` and write the result down before any second
  cycle. Loops, larger sizes and other routes each need their own
  authorisation.

Before a first armed run, three items from the 2026-09-24 reviews are
still open:

- **KuCoin's endpoints and account type, unverified.** KuCoin lists every
  endpoint this trader uses (`POST /api/v1/orders`,
  `GET /api/v1/orders/{orderId}`, the clientOid lookup) under "abandoned
  endpoints", and merged its classic and high-frequency spot systems in
  2024. The preflight refuses a high-frequency account, and it is not known
  whether any account still passes. Run `kucoin_preflight` with the
  operator's key before anything else. If it reports `hf`, the trader has
  to be ported to `/api/v1/hf/orders` before any live test.
- **Latency.** Every cycle sends an exact-amount approval, and receipts are
  polled every 2 s.
- **Fee-on-transfer tokens.** A token that takes a cut is caught after the
  swap (the delivery falls below the minimum and the bot halts), not avoided
  before it.
