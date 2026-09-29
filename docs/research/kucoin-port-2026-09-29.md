# KuCoin trader ported to the current spot API (2026-09-29)

Input: `docs/research/kucoin-api-2026.md` (the "rows" below are its section 7).
Worktree `token-discovery-live`, branch `live-ready`, changes uncommitted for
review. **Nothing was armed. No signed request and no order of any kind was
sent, and no request at all went to KuCoin's API**: the response shapes were
taken from KuCoin's documentation pages (`https://www.kucoin.com/docs-new/...md`,
read 2026-09-29), and every fake in the tests answers as those pages show.
`tests/test_live_scripts.py` passes unchanged.

## Read first

1. **Fixed: the preflight would have passed a key that can withdraw.** KuCoin
   calls withdrawal `Transfer`; the check searched for the word "withdraw".
   It is now an allowlist (General and Spot only), tested with KuCoin's own
   permission strings.
2. **Found, not fixed (outside this task's scope): `live_once` ignores
   `holds_kcs: false`.** It builds `Config()` from the code's defaults
   (`scripts/live_once.py:286`) and never reads `config.yaml`, and the default
   applies the 20% KCS discount (`arbsim/config.py:218`). So the runbook's
   "set `holds_kcs: false`" cannot reach the decision: with "Pay Fees with
   KCS" off, `live_once` decides POP at 24 bps while the account pays 30 bps
   (6 bps optimistic, about 3 cents on $50). One line in `live_once` fixes
   it (load `config.yaml`, or pass the flag); I was told to touch
   `live_once` only for the balances. The new preflight prints both fees and
   a WARNING, and the runbook says so.
3. **Everything else in the port is still unseen on a real account.** The
   fakes follow KuCoin's documented examples; the items only the operator's
   key can settle are listed under "Open items for the operator".

## Rows of `kucoin-api-2026.md` section 7: done or left

| # | state | where |
|---|---|---|
| 1 | done: permission allowlist (General, Spot); any other permission, including one KuCoin adds later, refuses the key; `can_withdraw` recognises `Transfer` | `arbsim/live/kucoin_trade.py:119` (`ALLOWED_PERMISSIONS`), `:132`, `:1083-1141` (`_key_problems`) |
| 2 | done: fixtures use `"General,Spot,Transfer"`, `"General,Spot,InnerTransfer"`, `FlexTransfers`, `Margin`, `Futures`, `Unified`, `Earn`, an unknown name, and KuCoin's own example record | `tests/test_live_preflight.py` (`test_any_permission_but_general_and_spot_is_refused` and the two tests before it) |
| 3 | done: the hedge goes to `POST /api/v1/hf/orders/sync`, same body; `status`, `dealSize` and `canceledSize` of its answer are kept on `OrderResult` | `kucoin_trade.py:68` (`ORDER_ENDPOINT`), `:584-592`, `:1275-1313` |
| 4 | done: `order_status(order_id, symbol)` reads `GET /api/v1/hf/orders/{orderId}?symbol=` | `kucoin_trade.py:1368` |
| 5 | done: `confirm_fill(order_id, symbol, *, checks, delay, matched_size)`; the cycle passes `cex_symbol` and the placement's own `dealSize` once its `status` is `done`; a record that disagrees with it is read again and then leaves the fill unknown (halt) | `kucoin_trade.py:1383`, `arbsim/live/cycle.py:162` (`_matched_size`), `:471-486`, `:591-635` (`_place_hedge` now also returns the placement) |
| 6 | done: `GET /api/v1/hf/orders/client-order/{clientOid}?symbol=` (finds done orders too); "not found" is still `UNKNOWN`, never a resend; without a symbol nothing is read and the answer is `UNKNOWN`; a record counts only if it carries our clientOid and no other market | `kucoin_trade.py:1431-1465`, `:1495` (`_names`) |
| 7 | done: `GET /api/v1/hf/orders/done?symbol=&limit=100`, `data.items`, following `data.lastId` for up to 3 pages | `kucoin_trade.py:167-173`, `:1467-1492` |
| 8 | done: `GET /api/v1/hf/orders/active/page?symbol=&pageNum=&pageSize=50` (up to 4 pages, KuCoin's 200-order limit); without a symbol `GET /api/v1/hf/orders/active/symbols` first, each name checked before it goes into a URL | `kucoin_trade.py:924-967`; `scripts/live_status.py:285` |
| 9 | done: `GET /api/v1/hf/accounts/opened` selects `trade_hf` (true) or `trade` (false) and is remembered; no longer a refusal. `Preflight.balance_account` carries it; `live_once`'s reconciliation, `live_status` and `accounts()` read the same account; a preflight that cannot read the flag reads no balance (the wrong account reads empty) | `kucoin_trade.py:879-921`, `:969`; `scripts/live_once.py:703`; `scripts/live_status.py:280` |
| 10 | done: `GET /api/ua/v2/account/mode`; only `CLASSIC` passes, `UNIFIED` (or unreadable) refuses the key; printed | `kucoin_trade.py:137`, `:1153`, preflight body `:1017-1027` |
| 11 | done: `siteType` and `region` read and printed; anything but `global` refuses the key, a missing `siteType` too; the TR refusal names `https://api.kucoin.tr` | `kucoin_trade.py:143`, `:1122-1141` |
| 12 | done: `order_is_active()` reads `active` or `isActive` (strings "true"/"false" too; absent or contradictory is unreadable, not done); `live_status` prints ACTIVE / done / state unreadable and the cancelled size | `kucoin_trade.py:375`, `:397`; `scripts/live_status.py:307-319` |
| 13 | done: the unwind plan prints the HF clientOid lookup, the done list, the 2-day/7-day retention and both ledger endpoints | `arbsim/live/status.py:448-480` |
| 14 | done: runbook "resolve within 48 hours", ledgers afterwards | `docs/live-runbook.md`, "Exposed, outcome unknown", items 3-4 |
| 15 | done: `102421` and `600203` added as plain refusals (a denial "due to there being insufficient funds" is answered at once; a market not enabled for trading has nothing to accept an order). `230003` kept as before; `400413` stays uncertain (a test asserts it) | `kucoin_trade.py:82-117`; `tests/test_live_round_two.py` |
| 16 | done: the preflight prints `apiVersion` and refuses a mismatch with the exact `KUCOIN_API_KEY_VERSION=<n>`; when the key's record cannot be read at all and requests declare 2, the refusal says keys created now are version 3. The default stays "2" (`test_two_is_the_default`); the runbook tells the operator to set it | `kucoin_trade.py:1117-1121`, `:1143`; `arbsim/live/credentials.py` (texts) |
| 17 | no change needed (the 3 s cap is stricter); the "5,000 ms" claim was removed from the text since the current docs state no tolerance | `kucoin_trade.py:189` |
| 18 | no change (stricter than documented) | - |
| 19 | done (optional row): `SymbolRules.price_limit_rate` from `priceLimitRate`, printed by the preflight; the cycle refuses **before the swap** a hedge margin at or beyond it (POP: 5% against a margin of at most 1%, so it cannot bite there) | `kucoin_trade.py:431`, `:479`; `cycle.py:556-564` |
| 20 | runbook done (KCS pay off for the $10-50 test); **`holds_kcs: false` does not reach `live_once`** (see "Read first" 2) | `docs/live-runbook.md` precondition 4 |
| 21 | no change (recorder stores what arrives) | - |
| 22 | left: the simulator's `GET /api/v1/symbols` (`arbsim/exchanges/kucoin.py:54`) is outside the live path and this task | - |

Section 4 (fees): done. The preflight reads the account's actual rate with
`GET /api/v1/trade-fees?symbols=` (signed, ten markets a request) and the
ticker's class fee with the public `GET /api/v1/market/stats?symbol=`
(`takerFeeRate` x `takerCoefficient`, exactly as `fees_from_ticker` computes
it); `scripts/kucoin_preflight.py` prints the account's rate, the class fee
and the fee `live_once` decides with (`Config().fees`, the same defaults
`live_once` builds), with a WARNING wherever they differ
(`kucoin_trade.py:237` `FeeCheck`, `:1161` `_fee_checks`;
`scripts/kucoin_preflight.py:71` `fee_lines`). A fee is a cost, not a safety
property, so it never refuses.

## Other changes

- `scripts/kucoin_preflight.py`: new lines for site and region, account
  mode, account type (flag and balance account), refused permissions, price
  protection, the fee table and WARNINGS; a closing "Send back: ..." line
  and the reminder to run it again on the day. Still one trader, built with
  the literal `armed=False`.
- `arbsim/live/credentials.py`: texts only (General and Spot; `Transfer` is
  withdrawal; keys created now are version 3).
- `arbsim/live/cycle.py`: docstrings for the new lookup semantics.
- `docs/live-runbook.md`: preconditions 1, 2 and 4 rewritten (key version,
  General and Spot only, Classic account on the global site, account type
  selects the balances, KCS off and the `holds_kcs` caveat), preflight step
  (what to send back; run it again on the day), `live_once` step (second
  pricing; the hedge's endpoint), swap deadline 20 s on BSC (table and two
  recovery steps), the hedge-unknown recovery on the HF endpoints with the
  48-hour limit and the ledgers, the open items before arming, and a new
  section "Changes of 2026-09-29" covering this port and commit `579afd0`
  (websocket book, pricing again at send time, private send route per chain
  with `--send-rpc`, 20 s swap deadline on BSC, 0.25 s receipt polling,
  legacy gas price on BSC).

Not touched: `arbsim/live/evm_trade.py`, `arbsim/live/ws_book.py`, and every
part of `scripts/live_once.py` but the one balances call (`:701-703`).
`CLAUDE.md` was left alone on purpose; its line 81-82 ("stop if HF account:
the order path would need a port to `/api/v1/hf/orders` and a review") is
now out of date and is the lead engineer's to change.

## Behaviour changes worth a reviewer's eye

- A finished order record whose `dealSize` differs from the synchronous
  answer's is re-read `FILL_CHECKS` times, then the fill is unknown and the
  cycle halts. Safe, but a record that lags with a *different* size (not
  documented) would halt a cycle that in fact completed.
- An answer to the order naming another clientOid is uncertain: looked up by
  our own clientOid, never trusted. An answer with no clientOid is accepted.
- `find_order` no longer reads anything without a symbol (the old active
  lookup did not need one); the cycle and `live_status` always have it.
- `balances()` with no account type reads the flag first (one GET, weight 30)
  and remembers it; `test_live_execution.py` was updated for the extra read.
- The account mode and the site are fail-closed: an error reading either
  refuses the key. If KuCoin serves `/api/ua/v2/account/mode` only to some
  accounts, this is a false refusal; the operator's message will say.

## Tests

- Before: 1,745 passed. After: 1,812 passed (see "Test count" below).
- `tests/test_live_cex_idempotency.py` rewritten around a fake that answers
  as the HF documentation shows (sync answer, order record, clientOid lookup
  returning done orders, done list with `lastId`), with the lags that make
  the rule necessary. New cases: the placement's answer is kept; a record
  that disagrees with it halts; a settled hedge found by clientOid alone;
  the lookup catching up on a later try; `500000`, `102426`, HTTP 503, no
  orderId and another clientOid each looked up and booked once, never
  resent; `230005` halting as unknown; both kinds of "not found" answer
  unknown; refusals `102421` and `200004`; a record for another clientOid
  or market not taken; done-list paging by `lastId`; no lookup without a
  market.
- `tests/test_live_preflight.py`: the allowlist cases (rows 1-2), the HF
  flag selecting `trade_hf` and being remembered, an unreadable account type
  reading no balance, UNIFIED and unreadable mode refused, every non-global
  site refused (TR names `api.kucoin.tr`), the version hint, fee reading and
  fee warnings, and the command's printed lines.
- `tests/test_live_status.py`: the unwind plan's HF endpoints, 48 hours and
  ledger; open orders by page, over several pages, without a symbol through
  `active/symbols`, and a malformed market name from the exchange refused.
- `tests/test_live_ioc.py`: the sync answer and order record in the fake;
  `cancelledSize`/`canceledSize`; `active`/`isActive` including strings and
  contradictions; the fill read on its market.
- `tests/test_live_symbol_rules.py`: `priceLimitRate` parsed, and a hedge
  limit at or past it refused before the swap.
- `tests/test_live_cycle.py`: the cycle passes the symbol and the matched
  size (done, open, unstated).
- `tests/test_live_round_two.py`: `102421` and `600203` are refusals,
  `400413` is uncertain.
- Fakes' `confirm_fill` signatures in `test_live_accounting.py`,
  `test_live_cycle.py`, `test_live_delivery.py`, `test_live_round_two.py`,
  `test_live_second_review.py`; the order POST path in
  `test_live_rails_both_legs.py`.

## UNCONFIRMED (no KuCoin source states it, or only a real account can)

- That `POST /api/v1/hf/orders/sync` answers this account as documented, and
  that its `clientOid` echoes ours. (Documented, `x-abandon: normal`.)
- What `GET /api/v1/hf/orders/client-order/{clientOid}` answers for an order
  it cannot show (an error code or `data: null`); both are handled as
  `UNKNOWN` and tested.
- Which code a short balance draws on the HF endpoints (`102421`, `200004`
  or `400100`; all three are refusals) and whether a duplicate clientOid
  draws `102426` there (uncertain either way).
- Whether a partly filled IOC counts as "Canceled" (kept 2 days) or "Filled"
  (7 days); the runbook takes 48 hours for every hedge.
- Which ledger holds a `trade` account's HF trades
  (`/api/v1/hf/accounts/ledgers`, documented for `trade_hf` and 7 days, or
  `/api/v1/accounts/ledgers`, documented for `TRADE`); the runbook says read
  both.
- That `/api/v1/trade-fees`' `takerFeeRate` is the rate before any KCS
  rebate (assumed; with KCS pay off it is the whole fee either way), and that
  `/api/v1/market/stats`' `takerCoefficient` equals the `allTickers` field the
  engine reads (the documentation shows the same four fee fields on both).
- That a VIP0 Classic account on the global site can read
  `/api/ua/v2/account/mode` (documented: General permission, sites MAIN and
  ALL); if not, the preflight refuses and says so.
- `230003` stays in the refusal list; KuCoin's current tables list it only
  for transfers. Removing it would be the stricter choice (a `230003` would
  then be looked up and halt as unknown instead of as refused); both halt.

## Open items for the operator (own key, own shell)

1. Create a key with **General and Spot only**, IP-restricted to this
   machine, and set `KUCOIN_API_KEY_VERSION` to the version API Management
   shows (keys created now: 3).
2. Turn **"Pay Fees with KCS" off** in the account settings for the test.
3. Run `python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=55 --need POP=27000`
   and send back the whole output: site, account mode, account type
   (`hf/accounts/opened` and the balance account), permissions, key
   version, the taker-fee line and any WARNING.
4. Run it again on the day of the test, right before `live_once`: KuCoin
   5.0 moves accounts to the Unified mode "from October 2026", and a moved
   account is refused.
5. Optional, only in the session that authorises arming:
   `POST /api/v1/hf/orders/test` proves the signed order path without
   matching. The code has no such call; it would be added there.

## Test count

Run from the worktree root on 2026-09-29, after the last edit:

- `python -m pytest -q -p no:cacheprovider`: exit status 0 (the double
  `-q`, with `addopts = -q` in `pytest.ini`, suppresses the summary line).
- `python -m pytest -p no:cacheprovider`: **1,812 passed** in 74 s (1,745
  before the port: 67 more).
- `python -m arbsim selftest`: all 8 check groups passed.
- `tests/test_live_scripts.py`: unchanged, passes.
