# Live-path safety review (read-only), 2026-09-26

Scope: arbsim/live/* (all 12 modules), the write half of arbsim/exchanges/evm_rpc.py,
scripts/live_once.py, live_status.py, kucoin_preflight.py, rehearse_live.py, run_shadow.py,
and tests/test_live_scripts.py. Code at commit 7b7b34a (`git status` shows nothing modified
under arbsim/, scripts/ or tests/). No network request was made. The key variables
(ARBSIM_EVM_PRIVATE_KEY, KUCOIN_API_KEY/SECRET/PASSPHRASE, plus ARBSIM_EVM_ADDRESS and
KUCOIN_API_KEY_VERSION) were unset before every command. No repo file was modified. Nothing
was armed: the runtime demonstrations below write `rpc`/`rails`, never `armed`, and the
tripwire probes only parse snippet text.

## 1. Verdict

**No. The unarmed code cannot broadcast a transaction or place an order.** In the whole
repo (venv excluded) there is exactly one write site per venue:

- **EVM.** The only `eth_sendRawTransaction` is `EvmRpcClient.send_raw`
  (arbsim/exchanges/evm_rpc.py:605-614). Its only caller is
  `EvmTrader._send_and_confirm` (arbsim/live/evm_trade.py:1380). That is reached only
  from `_broadcast` (1277), which is called in two places:
  - from `_send`, straight after `if not armed: return ... "not armed"`
    (1255-1272). `armed` is read once, before any await (1216).
  - from `cancel`, after the same test (1570, 1581-1588).
- **KuCoin.** The only order request is `place_limit_ioc` building
  `POST /api/v1/orders` (arbsim/live/kucoin_trade.py:899). It is transmitted by `_send`,
  which returns a dry result for every non-GET while `self.armed` is false. That check
  runs at the moment of transmission (617-622). The trader has no cancel, margin,
  HF-order, transfer or withdrawal call. Every other POST in the repo is a read:
  JSON-RPC `eth_call`/`eth_getLogs`/`getSlot`, KuCoin `bullet-public`, Hyperliquid `/info`.

**A send needs arming on two objects, and a full cycle on three.** An armed trader must be
built with rails (evm_trade.py:814-818; kucoin_trade.py:569-573). At the send, the rails
are asked with `rehearsal=not armed` (evm_trade.py:1221, 1572; kucoin_trade.py:962), so
they must be armed too. `SafetyRails.check` raises "live trading is not armed" otherwise
(safety.py:393-394). `CycleRunner` refuses a swap and a hedge armed differently
(cycle.py:318-323). An armed EvmTrader cannot be built on the state-overridden rehearsal
RPC (evm_trade.py:819-823).

**Every such object is built unarmed.** Every EvmTrader, KuCoinTrader and SafetyRails
construction outside tests passes the literal `armed=False`:
- live_once.py:205, 321, 328, 445, 539
- live_status.py:205, 268, 295, 309
- kucoin_preflight.py:106
- rehearse_live.py:364, 402, 406, 430, 553

**Nothing reads an arming switch.** No flag, env var or config key does it. The only
environment reads are the credential loaders (credentials.py:95, wallet.py:190).
config.yaml and arbsim/config.py mention no arming. No script option contains "arm".

**The engine cannot reach the traders.** Nothing in arbsim/sim or the engine imports the
traders; only the read-only `arbsim.live.dex_quote` (`eth_call`) is imported, from
arbsim/discovery/depth.py:42.

**Reproduced offline.** Unarmed, `execute()` and `cancel()` go through the real `LiveRpc`
dispatch, which produced 0 `eth_sendRawTransaction` payloads (it signs, then stops).
`place_limit_ioc` produced 0 HTTP requests (`dry=True`). Nothing was booked on the rails
and nothing was written to the audit log.

**What does not hold as strongly as documented.** The AST tripwire and the runtime seals
guard against accidental arming, not a deliberate edit (F1, F2). If the code were armed,
the largest risks are:
- the KuCoin order endpoints are unverified, possibly abandoned (C1);
- a placeholder-credential fallback would let a swap go out with a hedge that cannot
  succeed (C2);
- a hedge limit fixed from a book up to about 30 s old (C3).

Each ends in an unhedged position of at most $52.50 plus the token's move, and then a halt.

## 2. Findings

Severity: **safety-critical** means the unarmed code can trade, or a secret leaks in normal
operation. There are **none**. "If armed" is the consequence were the literals flipped as
docs/live-runbook.md:336-346 describes. Dollar figures use the default rails: $50 a trade,
a hedge up to $52.50 (5% tolerance), $500 a day, one open position, and a $25 realised-loss
halt. Every failure below ends in a halt, with at most one position open.

### A/B/D: can it arm, can it leak (unarmed code)

| id | severity | file:line | what | reproduction | if armed |
|----|----------|-----------|------|--------------|----------|
| F1 | low | tests/test_live_scripts.py:31-34, 47-67, 87-94, 154-166 | The AST tripwire scans only live_once, live_status, rehearse_live and kucoin_preflight. It does not scan arbsim/live/*.py, run_shadow.py or any new script. It also misses 8 kinds of edit (see the list after this table). The CLAUDE.md claim ("fails if any call passes `armed=` anything but the literal False") holds only for the keyword spelling. | `repro_guard_bypass.py`: all 8 edits print "PASSES THE TRIPWIRE"; the project's 3 controls are "caught"; the unmodified script is clean | n/a. It guards arming itself. Every bypass needs a deliberate source edit. |
| F2 | low | evm_trade.py:833-843; kucoin_trade.py:546-595; safety.py:226-275 | The runtime seals stop plain assignment, re-running `__init__`, `vars`/`__dict__`, `copy` (the copy stays sealed and unarmed) and pickling a trader whose wallet holds a key. They do not stop `object.__setattr__` or the slot member descriptor's `__set__`. `armed`/`_armed` are the same `member_descriptor` type as `rpc`/`rails`. | `repro_runtime_seals.py`: `EvmTrader.rpc.__set__` and `object.__setattr__` replaced the sealed `rpc`; `KuCoinTrader.rails.__set__` was accepted; `armed` stayed False throughout | n/a (needs deliberate code) |
| F3 | low | safety.py:244-255, 267-275, 293-310, 465-470; docstring safety.py:7-8 | The rails' caps (`max_trade_usd`, `max_daily_notional_usd`, `max_open_positions`, `max_daily_loss_usd`, `max_orders_per_day`) are unsealed and have no ceiling as constructor arguments. `_halted_reason` can be cleared by assignment; an audit or books write failure sets it without writing a KILL file. The docstring says the constraints are "not configurable at runtime". | `repro_runtime_seals.py`: caps raised to 1e9 by assignment, then a $500,000,000 swap passed `check(..., rehearsal=True)`; an in-memory halt was cleared (True -> False) | The caps are whatever the constructing code passes. live_once uses the defaults. |
| F4 | low (latent) | kucoin_trade.py:395, 486-498; credentials.py:69-71 | `OrderResult.request` keeps the `SignedRequest`. Its headers hold the API key in clear, the request's signature and the signed passphrase, which is the same on every request. `repr`/`str` are redacted (371-378), but `dataclasses.asdict(order)` walks into the headers. `asdict(credentials)` shows the API key; secret and passphrase stay `<redacted>`. `repr(credentials)` prints the key's first 4 characters. No current code serialises either: live_once.py:549-550 copies only method, endpoint and body, and logs print no headers. | `repro_unarmed_and_secrets.py`: `json(asdict(order))` contains the API key, KC-API-SIGN and the signed passphrase; repr, str, logs and hedge_preview contain none of them; signed passphrase identical across requests: True | Only if a future edit dumps `asdict`: the key id plus a signature replayable within KuCoin's 5 s window. Never the secret. |
| F5 | low (edge) | wallet.py:214 (unguarded) vs 111-120 (guarded) | `wallet.load()` calls `Account.from_key` without the sanitising wrapper that `sign_transaction` has. For a 64-hex value that is not a valid scalar (0, or at least the curve order), eth_account raises a ValueError whose message is clean, but its frames hold the key in locals (`private_key`, `hb_key`, `key`). A reporter that captures locals would print it. A real funded key is never such a value. | `repro_key_load.py` (dummy all-zero and all-f keys): "message contains the value: False"; frames `eth_account/account.py:from_key ['private_key']`, `_parse_private_key ['hb_key', 'key']` | none |
| F6 | info | evm_trade.py:1223-1270; kucoin_trade.py:608-617, 678-680 | With a real ARBSIM_EVM_PRIVATE_KEY, an unarmed live_once signs real transactions at the wallet's next nonce: the approval, which has no deadline, and the swap, which has a 120 s deadline. The signed bytes live only in the local `raw`; the rehearsal record keeps fields and hash (evm_trade.py:1261-1270). `eth_call`/`eth_estimateGas` show the address and calldata to public RPCs. With a KuCoin key set, signed GETs (key record, account type, balances) are transmitted unarmed, by design. | `repro_unarmed_and_secrets.py`: key and signed bytes found in result, rehearsal, logs, audit: none | none |
| F7 | low (fails closed) | wallet.py:172-180; evm_trade.py:991-997, 1107; cycle.py:352-356; exchanges/dexscreener.py:187-189; live_once.py:404, 416 | `check_transaction` accepts an all-lowercase `to`, but eth_account refuses to sign one. The approval's `to` is `plan.token_in`, taken verbatim from DexScreener with no checksum normalisation. `SigningFailed` (a ValueError) escapes `execute()`, which has no handler around `ensure_approval`, and `CycleRunner.run`, which catches only UnsafePlan, LimitBreached and TradingHalted. This happens before any send. The swap's `to` comes from the checksummed router table, so the swap is unaffected. | `repro_unarmed_and_secrets.py` "[lowercase token_in, approval needed]": RAISED SigningFailed; eth_sendRawTransaction payloads: 0 | The cycle crashes with a traceback before sending. $0. |
| D1 | info | (no tests/conftest.py) | There is no suite-wide network block. Tests that build armed traders use fake RPCs and sessions and the public Hardhat key (e.g. tests/test_evm_trade.py:142-149, test_live_cex_idempotency.py:202, test_live_rails_both_legs.py:109), checked by reading. A future armed test given a real session would transmit. | reading; 521 live tests pass offline | n/a |
| D2 | info | override.py:169-178, 202-205 | `OverrideRpc.__getattr__` refuses `_` names, but the wrapped client is an instance attribute, so `view._rpc.send_raw` would reach the network. That takes deliberate code. The armed-on-fictional guard (evm_trade.py:819-823) does not depend on it, and rehearse_live signs only with the public Hardhat key (rehearse_live.py:105-106, 552). | reading | n/a |
| D3 | info | live_status.py:134-140; status.py:233-268 | `live_status --resolve` appends to the audit log without taking the LiveLock, so it could interleave with a running live_once. | reading | Books only; nothing is sent. |

The eight edits F1 lets through:
1. `T = EvmTrader; T(view, wallet, rails, True)`
2. `KuCoinTrader` called the same way (aliased, `True` positional)
3. `SafetyRails` called the same way (aliased, `True` positional)
4. `replace(x, **{'armed': True})`
5. `Cls.armed.__set__(obj, True)`
6. a subclass that overrides `armed`
7. `exec(...)`
8. `from os import environ`

### C: what would be wrong if armed (not fixed; listed)

| id | severity | file:line | what | reproduction | if armed: consequence, rough $ |
|----|----------|-----------|------|--------------|------|
| C1 | high (known, open) | kucoin_trade.py:716, 899, 982, 1028, 1045, 785-797; docs/live-runbook.md:374-381 | The trader speaks only the classic `/api/v1/orders`, `/api/v1/orders/{id}` and clientOid endpoints. The runbook records that KuCoin lists them as "abandoned" and that it is unknown whether any account passes the preflight, which refuses HF accounts. The preflight is GET-only, so nothing short of a real order exercises the order endpoint. The hedge is sent only after the swap has settled (cycle.py:351-396). | reading | The first armed cycle can leave the swap unhedged if the endpoint refuses, which is a refusal code, so OrderRejected, then exposed and halted. Up to $52.50 of token plus its move (POP median daily move 9.8%, about $5 on $50). |
| C2 | medium | live_once.py:126-128, 245-251, 321, 458-462; kucoin_trade.py:561-585, 835 | With no KuCoin key, live_once signs the hedge with `PLACEHOLDER_CREDENTIALS` and skips the KuCoin preflight. KuCoinTrader accepts being armed with any credentials, and `_key_refusal` is set only by `preflight()`. The EVM side refuses simulated funds when armed (evm_trade.py:819-823); the KuCoin side has no equivalent. The runbook's conditions (both keys present, preflight passes; live-runbook.md:336-343) are not enforced in code. | reading | If the literals are flipped as the runbook sketches but a key is missing, the swap goes out, KuCoin refuses the key (400003/400004, which counts as a refusal), and the position is exposed and halted. Up to $52.50 plus the move. |
| C3 | medium (economic) | live_once.py:332-333, 427, 498-506; once.py:71; cycle.py:276-283, 317; evm_trade.py:294 | The hedge's IOC limit is fixed from the book at decision time. The book is not re-read after the confirmation (which may take up to 30 s), the approval wait, or the swap's receipt (polled every 2 s). The project's own measurements have these gaps closing in about 2 s. | reading | A move past the 25 bps margin gives no fill or a partial fill, then exposure and a halt. It is never unwound automatically. Up to $52.50 plus the move per incident; likely on the measured routes. |
| C4 | low | evm_trade.py:1216-1253, 1277-1336, 1380; config.py:530 | The KILL file and caps are read at the top of `_send` (1221). Then chain id, nonce, estimate, base fee and tip are awaited, and `_broadcast` writes the intent and books the order. `is_halted()` is not read again before `send_raw`. Each RPC call can take 10 s per endpoint, with nested failover (LiveRpc._result over `_post`, 2 BSC endpoints). The KuCoin leg has no await between its check and the send (kucoin_trade.py:879-900). | reading | A halt made during that window (about 1 s typically, tens of seconds at worst) does not stop that one send. One trade, up to $50. |
| C5 | low | evm_trade.py:1062-1139 (recipient only encoded, 694-723) | `execute()` never checks that `plan.recipient` is the wallet. A caller bug would send the output elsewhere, found only afterwards (delivery reads 0, so exposed and halted; cycle.py:430-435). live_once and rehearse_live set it to the wallet. | reading | The swap's output, up to $50. |
| C6 | low | evm_trade.py:658-659, 1333-1334 | `SwapPlan.deadline` has no upper bound when a caller sets it; only 0 defaults to now + 120 s. A far deadline also stretches the receipt wait. live_once does not set it. | reading | A late swap. `min_out` still bounds the price. |
| C7 | low (unverified venue assumption) | kucoin_trade.py:54-55, 511-512, 951-959; cycle.py:74-79, 574-587 | HTTP 429 or code 429000 on an order POST is taken as proof that no order exists. The same order, with the same clientOid, is resent up to 2 times after 1 s. A resend is booked once and not re-checked against the caps. This rests on KuCoin's limiter always rejecting before acceptance, which was not measured. The code does not rely on clientOid de-duplication on the classic endpoint, and that is not verified either. | reading (bounded resend covered by tests/test_live_cex_idempotency.py) | If the assumption fails: up to 3 orders for one hedge, up to $157.50. |
| C8 | low (known) | cycle.py:646-685 | A fee-on-transfer token is caught after the swap (delivery below the minimum, then booked and halted), not screened before it. | reading | That token's transfer tax on one trade. |

**Checked and correct (as far as reading and the tests show):**
- **Approvals** are exact: headroom capped at 1-10x, default 1x (evm_trade.py:965-997).
- **Minimum output** must be above 0 and at most 100 bps below the quote (624-644).
- **Deadline** on every router family (677-725; `multicall(deadline)` on SwapRouter02).
- **Router** verified against the pool's `factory()` (847-892).
- **Chain id** read from the node and required to match the table (1450-1464).
- **Gas ceiling** per chain, which cannot be switched off (1420-1448).
- **Nonce** read as `pending` (evm_rpc.py:544-555).
- **Resending the signed bytes** is idempotent: the same hash, computed locally before the
  send (1303, 1380-1389).
- **After a send, every failure or silence** is recorded as "unknown", then halted, and
  looked up by hash (1335-1352, 1466-1510). A mined revert is detected (1512-1527).
- **KuCoin orders:**
  - IOC limit only;
  - size floored to the base increment;
  - price rounded toward the stricter side;
  - minimum size and funds checked before the swap (kucoin_trade.py:301-355, 879-884;
    cycle.py:500-553).
- **Idempotency:** one clientOid per hedge. An answer that went missing is looked up
  (active and done) and never resent (cycle.py:555-625; kucoin_trade.py:501-528,
  1012-1061).
- **Partial fill:** recorded as exposure and halted; no automatic unwind
  (cycle.py:470-496, 751-805).
- **live_status** prints unwind orders and has no send path.
- **One process per live directory** (safety.py:100-155), and one cycle per invocation.
- **Bounded:** there is no loop anywhere. Retries are capped at 2 CEX resends, 3 lookups
  and 5 fill reads.

## 3. What was run

All commands were run from the repo root with the six variables unset. Outputs are saved
next to each script.

1. `venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider tests/test_live_scripts.py tests/test_evm_trade.py`
   gave **93 passed in 1.57s**.
2. The same command over the other 19 `tests/test_live*.py` files plus
   `tests/test_transfer_status.py` gave **428 passed in 6.41s**. The whole suite was not
   run.
3. `venv/Scripts/python.exe -B audit3/review/live/repro_guard_bypass.py`, output in
   `repro_guard_bypass.out`. It parses snippets appended as text to live_once's source and
   runs the tripwire's own checks on them.
   - Controls, all caught: `replace(trader, armed=flag)`, `object.__setattr__`,
     `vars()[...]`.
   - PASSES THE TRIPWIRE, all eight: alias + positional (EvmTrader, KuCoinTrader,
     SafetyRails), `replace(**{'armed': True})`, slot `__set__`, a subclass overriding
     `armed`, `exec`, bare `environ`.
   - Baseline: clean.
4. `venv/Scripts/python.exe -B audit3/review/live/repro_runtime_seals.py`, output in
   `repro_runtime_seals.out`.
   - Refused: plain assignment and re-running `__init__`.
   - Allowed: `EvmTrader.rpc.__set__` and `object.__setattr__` both replaced `rpc`, and
     `KuCoinTrader.rails.__set__` was accepted. `armed`, `_armed` and `rpc` are all
     `member_descriptor`.
   - `copy` stays sealed and unarmed; pickling a trader with a key is refused ("a secret is
     not pickled").
   - The rails' caps are assignable ($500M rehearsal check passed), and the in-memory halt
     can be cleared.
   - `armed` was False at the end on every object.
5. `venv/Scripts/python.exe -B audit3/review/live/repro_unarmed_and_secrets.py`, output in
   `repro_unarmed_and_secrets.out`. It uses the real `LiveRpc` dispatch with a recording
   `_post` and an `https://nowhere.invalid` endpoint, and a recording fake KuCoin session.
   - EVM, allowance in place: `reason='not armed'`; RPC methods were eth_call, chainId,
     estimateGas, getBlockByNumber, getTransactionCount and maxPriorityFeePerGas; 0
     `eth_sendRawTransaction`; 1 transaction signed; rails booked 0; audit lines 0; key and
     signed bytes found in result, rehearsal, logs or audit: none.
   - EVM, no allowance: `'approval did not succeed: not armed'`, with the same zeros.
   - `cancel()`: `'not armed'`, 0 sends.
   - Lowercase `token_in`: `SigningFailed` raised by `execute()`, 0 sends.
   - KuCoin: `place_limit_ioc` returned `dry=True`; session requests: []; dry_requests=1;
     requests_sent=0; rails booked 0. `order_status` (a signed GET) is transmitted unarmed.
   - Credential appearances: nothing in repr(order), str(request), repr(credentials),
     hedge_preview or logs. `json(asdict(order))` contains the API key, KC-API-SIGN and the
     signed passphrase. `json(asdict(credentials))` contains the API key.
6. `venv/Scripts/python.exe -B audit3/review/live/repro_key_load.py`, output in
   `repro_key_load.out`. It calls `wallet.load({'ARBSIM_EVM_PRIVATE_KEY': dummy})` for dummy
   keys of 64 zeros and of 64 f's (no environment read). Both raised ValueError.
   - message contains the value: False
   - frames whose locals hold it: `eth_account/account.py:from_key ['private_key']` and
     `_parse_private_key ['hb_key', 'key']`
7. Read-only searches, all with venv excluded:
   - `send_raw|sendRawTransaction|eth_send*|_broadcast(`: production hit at evm_rpc.py:614
     only.
   - KuCoin private paths, `hmac|KC-API|private_key|web3`, and every `.post(`: all other
     POSTs are reads.
   - `armed\s*=`: `armed=True` appears only in tests, with fakes.
   - `EvmTrader(|KuCoinTrader(|SafetyRails(|CycleRunner(` outside tests: only the literal
     False calls listed in section 1.
   - `os.environ|getenv`: credentials.py:95 and wallet.py:190 only.
   - `add_argument` options: none mention arming.
   - `arbsim.live` importers: the engine side uses only `dex_quote`.
