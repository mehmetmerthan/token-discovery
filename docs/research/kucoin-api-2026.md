# KuCoin spot API on 2026-09-29: what the live trader uses vs. what KuCoin documents

Read-only research for the supervised $10–50 live test. Sources: KuCoin's current
API documentation (`https://www.kucoin.com/docs-new/`, read as its published
Markdown, e.g. `.../add-order.md`), KuCoin announcements and help-centre
articles, and KuCoin's public, unauthenticated endpoints. No authenticated
endpoint was called and no key was read. The old documentation root
(`https://www.kucoin.com/docs/...`) now redirects to `docs-new` (checked
2026-09-29), so `docs-new` is the only current reference.

Every claim below has a URL and a short verbatim quote. **UNCONFIRMED** marks
anything no official KuCoin source states. "Observed" marks what I measured on
public endpoints on 2026-09-29 (about 07:30 UTC).

## Headline (read this first)

1. **The trader places orders through abandoned endpoints.** KuCoin lists
   `POST /api/v1/orders`, `GET /api/v1/orders/{orderId}`,
   `GET /api/v1/order/client-order/{clientOid}`, `GET /api/v1/orders` and
   `GET /api/v1/fills` under "Abandoned Endpoints". Each page names a
   replacement under `/api/v1/hf/...`. I found no published shut-off date for
   the spot versions. KuCoin did switch off the equivalent margin endpoints on
   2026-03-04, once the margin migration finished. Whether the old spot
   endpoints still work for a retail account today is **UNCONFIRMED**: it can
   only be tested with a key.
2. **"HF" no longer means a different kind of account.** KuCoin merged its
   low- and high-frequency spot systems in July–September 2024. In October
   2024 it announced "all users can use the high-frequency endpoint". The
   `/api/v1/hf/orders` family is now simply the documented "Classic REST"
   spot order API for every classic account. `GET /api/v1/hf/accounts/opened`
   only decides which balance label to read: `trade_hf` (users who opened HF
   before 2024) or `trade` (everyone else). Refusing `true` and trading
   through `/api/v1/orders` on `false`, as the preflight does, reads a
   compatibility flag as an order-routing rule. The fix is to port to
   `/api/v1/hf/*` for both cases and use the flag only to choose the balance
   label.
3. **Safety bug: the preflight would pass a key that can withdraw.** KuCoin
   reports the withdrawal permission as `Transfer`; the universal-transfer
   permission is `InnerTransfer`. The preflight looks for the substring
   `"withdraw"` (`kucoin_trade.py:768`), and the tests use a made-up
   `"Withdrawal"` value. Fix this before any key is used.
4. **New risk: KuCoin 5.0 (October 2026) makes the Unified Trading Account
   (UTA) the default.** Existing users get a "guided migration". A UTA
   account trades through `/api/ua/v2/...`, not through the Classic
   endpoints. The preflight cannot tell the two account modes apart today.
   `GET /api/ua/v2/account/mode` can (`selfAccountMode: CLASSIC | UNIFIED`).
5. **Check which KuCoin site the account belongs to.** KuCoin Türkiye is a
   separate site with its own API base URL, `https://api.kucoin.tr`. The trader
   hard-codes `https://api.kucoin.com`. From this machine, KuCoin's docs
   redirect with `x=tr_TR`. Which site the operator's account is on is
   **UNCONFIRMED**. `GET /api/v1/user/api-key` returns `siteType`.

---

## 1. The classic spot order endpoints: status

| Endpoint the bot uses | Where it is documented now | Replacement KuCoin names |
|---|---|---|
| `POST /api/v1/orders` (`kucoin_trade.py:899`) | Abandoned Endpoints › Classic › Spot Trading › Orders › "Add Order - Old" | `POST /api/v1/hf/orders` |
| `GET /api/v1/orders/{orderId}` (`:982`) | "Get Order By OrderId - Old" | `GET /api/v1/hf/orders/{orderId}` |
| `GET /api/v1/order/client-order/{clientOid}` (`:1028`) | "Get Order By ClientOid - Old" | `GET /api/v1/hf/orders/client-order/{clientOid}` |
| `GET /api/v1/orders?status=done/active` (`:716`, `:1045`) | "Get Orders List - Old" | `GET /api/v1/hf/orders/active` (for done orders: `GET /api/v1/hf/orders/done`) |
| `GET /api/v1/fills` (not used by the bot) | "Get Trade History - Old" | `GET /api/v1/hf/fills` |

Evidence:

- Abandoned-section definition:
  https://www.kucoin.com/docs-new/abandoned-endpoints/introduction
  — "The endpoints under this directory are no longer recommended. If you are
  still using these endpoints, please switch to new endpoints or functions as
  soon as possible."
- Add Order - Old:
  https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/add-order-old
  — "It is recommended to use the **POST /api/v1/hf/orders** endpoint instead
  of this endpoint". The OpenAPI block carries `x-abandon: abandon`, weight 2.
- Get Order By OrderId - Old:
  https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-order-by-orderld-old
  — "It is recommended to use the **GET /api/v1/hf/orders/{orderId}**
  endpoint instead of this endpoint".
- Get Order By ClientOid - Old:
  https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-order-by-clientoid-old
  — "It is recommended to use the **GET /api/v1/hf/orders/client-order/{clientOid}**
  endpoint instead" and "The system will send a prompt that the order does not
  exist if the order does not exist or has been settled."
- Get Orders List - Old:
  https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-orders-list-old
  — "It is recommended to use the **GET /api/v1/hf/orders/active** endpoint";
  "when you query orders in done status, the start and end time range cannot
  exceed 7 * 24 hours"; "The history for canceled orders is only kept for one
  month. The history for filled orders is only kept for six months."
- Get Trade History - Old:
  https://www.kucoin.com/docs-new/abandoned-endpoints/spot-trading/orders/get-trade-history-old
  — "It is recommended to use the **GET /api/v1/hf/fills** endpoint instead".

**Since when.** The merge of the two systems:
- 2024-07-02, https://www.kucoin.com/announcement/UpgradePlanforSpotHigh-FrequencyAccounts
  — "from July to September, we will be merging and migrating the existing
  low-frequency and high-frequency systems"; "All instances of trade_hf on the
  page will be changed to trade."
- 2024-07-09, https://www.kucoin.com/announcement/NoticeofDelayinSpotHighFrequencyAccountUpgradePlan
  — the second batch moved to "2024.07.10 1:00 - 2024.07.12 10:00 (UTC)".
- 2024-10-15, https://www.kucoin.com/announcement/notification_of_api_updates_1510
  — "The high-frequency upgrade has been completed in spot. Currently, all
  users can use the high-frequency endpoint without whitelisting", and "Spot
  Add: Get User Type endpoint，GET /api/v1/hf/accounts/opened".
- The current docs went online on 2024-12-01
  (https://www.kucoin.com/docs-new/change-log: "The new version of the API
  documentation is now online."). The exact date the spot endpoints were
  first labelled "abandoned" is **UNCONFIRMED**. The Wayback Machine was
  offline on 2026-09-29 ("Internet Archive services are temporarily
  offline"), so the page history could not be checked.

**Do they still work today?** **UNCONFIRMED.** No KuCoin page announces a
shut-off for the spot `/api/v1/orders` family, and the pages are still
published. The precedent points the other way. On 2026-03-04 KuCoin wrote,
after the margin migration:
https://www.kucoin.com/docs-new/change-log — "All low-frequency (LF) accounts
for SPOT Margin have been migrated to HF accounts. Effective immediately,
please use HF APIs" and "**LF order endpoints disabled**: Some LF Margin order
endpoints under Abandoned Endpoints are no longer available." Spot finished
the same migration in October 2024, so the spot LF endpoints can be switched
off without notice. Do not run a live test on them.

## 2. The replacement endpoints (Classic REST, spot)

All are on `https://api.kucoin.com`, use the same signed headers the bot
already builds, and are `x-abandon: normal`. Rate limits are in section 2.7.

### 2.1 Place: `POST /api/v1/hf/orders` (asynchronous)

https://www.kucoin.com/docs-new/rest/spot-trading/orders/add-order

- Required body fields: `symbol`, `type`, `side`; for `limit` also `price` and
  `size`. Optional: `clientOid`, `timeInForce` (`GTC`/`GTT`/`IOC`/`FOK`,
  default `GTC`), `stp` (`DC`/`CO`/`CN`/`CB`), `tags` and `remark` ("length
  cannot exceed `20` characters (ASCII)"; the old endpoint allowed 50),
  `postOnly` ("disabled when the order timing strategy is `IOC` or `FOK`"),
  `cancelAfter`, `allowMaxTimeWindow` plus `clientTimestamp`.
- clientOid: "can only contain numbers, letters, underscores （_）, and hyphens
  （-）… Please do not initiate requests using the same clientOid. The maximum
  length for the ClientOid is 40 characters." This matches the bot's
  `_CLIENT_OID` rule (`kucoin_trade.py:85`); `uuid4().hex` is 32 characters.
- IOC: "Execute as much of the order as possible immediately … Any unfilled
  portion is canceled immediately. The order does **not** enter the order book."
- Lifecycle: "When an order placement request is successful (the matching
  engine receives the order) or denied (due to there being insufficient funds
  or illegal parameter values, etc.), the system will respond to the HTTP
  request. When an order is successfully placed, the order ID is returned."
  An acknowledgement therefore says nothing about the fill.
- Response: `data.orderId` and `data.clientOid`, both marked required (example
  `"orderId": "670fd33bf9406e0007ab3945", "clientOid": "5c52e11203aa677f33e493fb"`).
- Price protection: "If it is exceeded, for limit orders, the order will be
  directly cancelled". The threshold is the symbol's `priceLimitRate`
  (section 5).
- The body the bot builds (`kucoin_trade.py:885-893`: clientOid, symbol, side,
  type=limit, price, size, timeInForce=IOC) is valid for this endpoint as it
  stands. Only the path changes.

### 2.2 Place and wait for matching: `POST /api/v1/hf/orders/sync`

https://www.kucoin.com/docs-new/rest/spot-trading/orders/add-order-sync
— "The difference between this interface and "Add order" is that this interface
will synchronously return the order information after the order matching is
completed."

- Same request body as 2.1.
- Response fields, all marked required: `orderId`, `clientOid`, `orderTime`,
  `originSize`, `dealSize` ("The size of filled transactions, excluding
  fees."), `remainSize`, `canceledSize` ("Cumulative canceled size"),
  `status` (`open` "order is active" | `done` "order has been completed"),
  `matchTime`.
- It returns **no `dealFunds` and no `fee`**, so the order must still be read
  back (2.3) to book the P&L. Spelling differs between the two answers: sync
  says `canceledSize`, the order record says `cancelledSize`.
- For an IOC hedge this is the better call. The answer already says `done`
  and how much filled, which removes the "still active" window that
  `confirm_fill` polls around.

### 2.3 Read one order: `GET /api/v1/hf/orders/{orderId}?symbol=...`

https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-order-by-orderld

- **`symbol` is a required query parameter** ("name: symbol, in: query …
  required: true").
- Fields (all marked required): `id`, `clientOid`, `symbol`, `type`, `side`,
  `price`, `size`, `funds`, `dealSize`, `dealFunds` ("The funds (quote amount)
  of filled transactions, excluding fees."), `fee`, `feeCurrency` ("currency
  used to calculate trading fee"), `timeInForce`, `inOrderBook`,
  `cancelledSize`, `cancelledFunds`, `remainSize`, `remainFunds`, `cancelExist`,
  `active` ("true-The status of the order isactive; false-The status of the
  order is done"), `cancelReason`, `tax`, `createdAt`, `lastUpdatedAt`.
- No `isActive` field. `Fill.from_status` already accepts `active`
  (`kucoin_trade.py:427-428`).
- `cancelReason` enum includes `1` "IOC Partial Fill: Cancellation of an IOC
  (Immediate or Cancel) order after it is not fully filled", `9`
  "Insufficient Balance", `10` "No Counterparty: Taker order cannot find a
  counterparty", `13` "Price Protection".
- **How an IOC is reported:** `active: false`. `dealSize`/`dealFunds` give
  the fill and `cancelledSize`/`cancelledFunds` the unfilled remainder. A
  partial fill has `cancelReason: 1`. Which reason a zero-fill IOC carries (1
  or 10) is **UNCONFIRMED**.
- **Retention:** "Historical orders can only be queried within a limited time
  window by status. | Classic Account | SPOT | Canceled | **2 days** … |
  Classic Account | SPOT | Filled | **7 days**". An unfilled IOC is a
  cancelled order: **after 48 hours the API can no longer find it.** A
  `hedge_unknown` must be resolved within two days, or from balances and
  ledgers afterwards. Whether a partly filled IOC counts as "Canceled" or
  "Filled" for this window is **UNCONFIRMED**.

### 2.4 Read by clientOid: `GET /api/v1/hf/orders/client-order/{clientOid}?symbol=...`

https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-order-by-clientoid

- `symbol` is required. The response is the same as 2.3.
- Unlike the old endpoint, it also returns **done** orders. The page carries
  the same retention table (Canceled 2 days, Filled 7 days) and "Canceled or
  fully filled orders are marked as completed Done status." The bot's premise
  that a settled IOC is invisible to the clientOid lookup
  (`kucoin_trade.py:93-99`, `:1015-1023`; `live-runbook.md:212-216`;
  `status.py:453-457`) is true only of the abandoned endpoint.
- What it returns for a clientOid it does not know (error code or null data)
  is **UNCONFIRMED**. "Not found" still does not prove "never placed",
  because placement is asynchronous (2.1).

### 2.5 Done orders and fills

- `GET /api/v1/hf/orders/done?symbol=...`
  (https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-closed-orders):
  `symbol` required; paginated by `lastId` and `limit` ("Default20，Max100").
  It has no `currentPage`/`pageSize`. The response is `data.lastId` plus
  `data.items`. "The returned data is sorted in descending order according to
  the latest update time of the order." Retention as in 2.3.
- `GET /api/v1/hf/fills?symbol=...[&orderId=...]`
  (https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-trade-history):
  `symbol` required; `orderId` optional ("If orderId is specified，please ignore
  the other query parameters"); `limit` default 20, maximum 100. Per-fill
  fields: `id`, `orderId`, `counterOrderId`, `tradeId`, `side`, `liquidity`
  (taker/maker), `price`, `size`, `funds`, `fee`, `feeRate`, `feeCurrency`,
  `tax`, `taxRate`, `createdAt`. "If the order is not an active order, you can
  only get data within the time range of 7 * 24 hours".
- Open orders: `GET /api/v1/hf/orders/active?symbol=` (symbol required; the
  response `data` is a plain array) and `GET /api/v1/hf/orders/active/page?symbol=&pageNum=&pageSize=`
  (`data.items`, pageSize ≤ 50). The change log of 2025-03-13 says:
  "Deprecated the GET /api/v1/hf/orders/active endpoint. Please use the new
  GET /api/v1/hf/orders/active/page endpoint instead." To find which symbols
  have open orders at all: `GET /api/v1/hf/orders/active/symbols`
  (https://www.kucoin.com/docs-new/rest/spot-trading/orders/get-symbols-with-open-order):
  "This interface can query all spot symbol that has active orders".

### 2.6 Test order: `POST /api/v1/hf/orders/test`

https://www.kucoin.com/docs-new/rest/spot-trading/orders/add-order-test —
"can be used to verify whether the signature is correct and other operations.
After placing an order, the order will not enter the matching system, and the
order cannot be queried." It is still a POST with a Spot-permission key, so
using it is the operator's decision in the authorised session. It is the
cheapest way to prove the signed order path end-to-end without trading.

### 2.7 Rate limits (Classic)

https://www.kucoin.com/docs-new/rate-limit-rule-classic — at VIP0 the Spot
pool is "4000/30s" and Management and Public are "2000/30s". When exceeded:
"the API will return HTTP code 429 with error code 429000". Headers:
`gw-ratelimit-limit`, `gw-ratelimit-remaining`, `gw-ratelimit-reset`. (The page
also speaks of a 1-second window in its text; the table and the text
disagree.) Per-endpoint weights are from each page's `x-api-rate-limit-weight`.

| Endpoint | Pool | Weight |
|---|---|---|
| `POST /api/v1/hf/orders`, `/sync`, `/test` | Spot | 1 |
| `GET /api/v1/hf/orders/{orderId}`, `/client-order/{clientOid}`, `/done`, `/active`, `/active/page`, `/active/symbols`, `GET /api/v1/hf/fills` | Spot | 2 |
| `GET /api/v1/hf/accounts/opened` | Spot | 30 |
| `GET /api/v1/accounts` | Management | 5 |
| `GET /api/v1/user/api-key` | Management | 20 |
| `GET /api/ua/v2/account/mode` | Management | 30 |
| `GET /api/v2/symbols/{symbol}` | Public | 4 |
| `GET /api/v1/timestamp` | Public | 3 |
| `POST /api/v1/bullet-public` | Public | 10 |
| (abandoned) `POST /api/v1/orders`, `GET /api/v1/orders/{id}`, `GET /api/v1/orders` | Spot | 2 |
| (abandoned) `GET /api/v1/order/client-order/{clientOid}` | Spot | 3 |

One order per minute is far below every limit.

### 2.8 Error codes

Classic spot table, https://www.kucoin.com/docs-new/error-code/spot:
- duplicate clientOid: "102426 | Duplicate user-defined unique order ID";
- insufficient balance: "102421 | Insufficient account balance", "200004 |
  Balance insufficient", and "400100 | account.available.amount -- Insufficient
  balance";
- others relevant to one IOC: "200001 | Order creation for this pair
  suspended", "400600 | validation.createOrder.symbolNotAvailable", "600203 |
  Symbol XXX-XXX cant be traded", "500000 | Internal Server Error", "230005 |
  The system is busy, please try again later", "400002 | KC-API-TIMESTAMP
  Invalid".
- Since 2026-08-03 KuCoin rejects the `hidden`/`iceberg`/`visibleSize`
  parameters with "400413" (change log). The bot sends none of them.
- Which of the three balance codes `/api/v1/hf/orders` returns, and whether
  it returns 102426 for a duplicate clientOid, is **UNCONFIRMED**. The table
  is not per endpoint, and the page only asks users "not [to] initiate
  requests using the same clientOid". For comparison, the UTA API uses
  "116151 | Client order ID already exists." (legacy 106151,
  https://www.kucoin.com/docs-new/v2/error-code/uta-api). "230003", which the
  bot treats as a balance refusal, is a legacy *transfer* code (UTA table:
  "332009 | Insufficient balance. | 26010 / 230003").

## 3. Account types today

- **Every classic spot account runs on the former HF system.** The 2024
  announcements are quoted in section 1. The account type flag is
  https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-type-spot
  (`GET /api/v1/hf/accounts/opened`, weight 30): "This interface is a
  compatibility interface left over from the old version upgrade. Only some
  old users need to use it (high frequency will be opened before 2024 and
  trade_hf has been used). Most users do not need to use this interface. When
  the return is true, you need to use trade_hf to transfer assets and query
  assets. When the return is false, you need to use trade to transfer assets
  and query assets." `data` is a boolean ("True means the current user is a
  high-frequency spot user").
- **The `trade` account type still exists.**
  https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-list-spot
  documents `GET /api/v1/accounts?type=` with enum `main` ("Funding account")
  and `trade` ("Spot account"). `trade_hf` is no longer in the enum and
  survives only through the tip above. Rows carry `currency`, `type`,
  `balance`, `available`, `holds`.
- **Key record.** `GET /api/v1/user/api-key`
  (https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-apikey-info)
  returns `uid`, `parentUid`, `region`, `kycStatus`, `subName`, `remark`,
  `apiKey`, **`apiVersion` as an integer** (example `3`), `permission`
  ("Possible values: General, Spot, Margin, Unified, Futures, InnerTransfer,
  Transfer, Earn"), `ipWhitelist`, `isMaster`, `createdAt`, `expiredAt`,
  `thirdPartyApp`, **`siteType`** (`global`, `turkey`, `australia`, `europe`,
  `thailand`). `Transfer` is the withdrawal permission. The change log says:
  "**Transfer** (Withdrawal)" (2026-02-15) and "When the permissions include
  `Transfer (Withdraw)`, `ipWhitelist` is required" (2026-08-12).
- `GET /api/v1/user-info` is not a documented endpoint.
  `GET /api/v2/user-info`
  (https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-summary-info)
  returns the VIP `level` and sub-account counts only, not the account mode.
- **Classic vs Unified (UTA).** `GET /api/ua/v2/account/mode`
  (https://www.kucoin.com/docs-new/v2/rest/ua/get-account-mode; General
  permission; Management pool, weight 30) returns `selfAccountMode`: `CLASSIC`
  or `UNIFIED`, plus lists of classic and unified sub-accounts. Its example
  for a classic master reads `"selfAccountMode": "CLASSIC"`.
- **Which API goes with which mode.** The 2026-06-03 API upgrade announcement,
  https://www.kucoin.com/announcement/en-announcement-of-kucoin-api-upgrade-2026-06-03,
  says: "the UTA API will exclusively support the Unified Trading Account (UTA)
  mode" and, for classic accounts, "Continue using the Classic API for Classic
  Account trading." UTA orders go to `POST /api/ua/v2/unified/order/place` with
  `tradeType: SPOT`, `side: BUY|SELL`, `orderType: LIMIT`, `sizeUnit: BASECCY`
  (https://www.kucoin.com/docs-new/v2/rest/ua/place-order), a different body
  from the Classic one.
- **Who has UTA today.** The sources disagree:
  - The API docs say "Open to VIP1 and above users"
    (https://www.kucoin.com/docs-new/v2/rest/introduction).
  - The launch announcement says "primarily available to VIP 2 and above users"
    (https://www.kucoin.com/announcement/hk-kucoin-unified-trading-account-uta-launch-announcement,
    2026-01-26).
  - The help centre says "in a limited beta testing phase and is only
    available to selected professional and institutional users"
    (https://www.kucoin.com/support/48142946141359, updated 2026-04-01).

  A VIP0 account should therefore still be CLASSIC today.
- **It changes in October 2026.** The KuCoin blog of 2026-09-17,
  https://www.kucoin.com/blog/what-is-uta-kucoin-offers-one-account-for-spot-futures-and-earn:
  "The unified account is central to KuCoin 5.0, rolling out from October 2026.
  New users will use it by default; existing users will receive guided
  migration with the update." This is a blog post, not API documentation. Its
  API consequences for a migrated classic account are **UNCONFIRMED**. Other
  documented facts about switching:
  - "To enable UTA, the account must have no open positions or active orders".
  - "After activation, assets will remain in your Classic Account. Please
    manually transfer funds to the Unified Trading Account".
  - Switching back is possible: "you may also able to switch back to Classic
    Account Mode at any time" (launch announcement).
  - A UTA key needs the Unified option: "When creating an API key, the Unified
    Account option must be selected" (support/48142946141359).
- **How a program should choose (from the above):**
  1. `GET /api/ua/v2/account/mode`: on `UNIFIED`, refuse (the trader has no
     UTA path); on `CLASSIC`, continue.
  2. `GET /api/v1/hf/accounts/opened`: on `true`, read balances from
     `trade_hf`; on `false`, from `trade`.
  3. Place and read orders through `/api/v1/hf/orders*` in both cases.
- **Regional sites.** KuCoin Türkiye documents its own base URL:
  https://www.kucoin.tr/docs/basic-info/base-url — "Spot REST API: Base URL:
  https://api.kucoin.tr", websocket `wss://ws-api-spot.kucoin.tr`. Its order
  docs list only the HF endpoints ("HTTP REQUEST | POST /api/v1/hf/orders",
  https://www.kucoin.tr/docs/rest/spot-trading/spot-hf-trade-pro-account/place-hf-order).
  In `docs-new` each endpoint carries site tags (`MAIN`, `TH`, `TR`, `AU`, `EU`,
  `ALL`). `GET /api/v1/hf/accounts/opened` is tagged `MAIN, AU, EU, ALL`, with no
  `TR`, and `GET /api/ua/v2/account/mode` is tagged `MAIN, ALL`. The meaning of
  the tags is not documented (**UNCONFIRMED**). Whether POP-USDT is listed on
  KuCoin TR is **UNCONFIRMED**.

## 4. KCS fee deduction, and fee fields in fills

- The order record (2.3) and each fill (2.5) carry `fee` and `feeCurrency`;
  fills also carry `feeRate`. The symbol itself states
  `"feeCurrency": "USDT"` for POP-USDT (observed, `GET /api/v2/symbols/POP-USDT`).
- Help centre, "Using KCS to Save 20% on Trading Fees" (last updated
  2025-12-16), https://www.kucoin.com/support/30380295503769:
  - "After enabling Pay Fees with KCS, the 20% discount is offered in rebate.
    For instance, if your trading fee was 1.00 USDT paid using KCS, you'll
    receive 0.20 USDT back in KCS."
  - "For non-KCS market trades, each transaction has three parts: the
    original trading fee, the payment in KCS, and the refunded fee. For
    instance, if trading the BTC/USDT pair incurs a fee of 1.00 USDT, the three
    records shown will be the 1.00 USDT fee, the 0.80 USDT deduction in KCS,
    and the 1.00 USDT rebate."
  - "You can view the original USDT trading fees at any time from Spot Orders
    > Trade History."
  - "the discounted KCS amount is calculated as (1.00 USDT × 80%) / (KCS/USDT
    last market price)"; "due to price fluctuations when converting the
    deduction to KCS, the actual discount may be less than 20%."
  - "If the fee rate for Class A, B, or C is below 0.025%, 0.050%, or 0.075%
    respectively, the discount won't apply, and you'll pay the full fee in the
    quote currency".
  - "Your KCS should be in the Funding Account, Trading Account, or staked in
    KCS Staking." But also: "The discounted KCS for the transaction is
    deducted from the account that made the trade." The two sentences
    disagree about which account pays.
- The spot ledger has matching entry types. `GET /api/v1/hf/accounts/ledgers`
  `bizType` includes `RETURNED_FEES` and `DEDUCTION_FEES`
  (https://www.kucoin.com/docs-new/rest/account-info/account-funding/get-account-ledgers-tradehf;
  change log 2025-02-06: "Add **RETURNED_FEES** and **DEDUCTION_FEES** options").
- **What the order/fill `fee` and `feeCurrency` show when KCS pay is on is
  UNCONFIRMED.** The help centre implies the order keeps the *original* quote
  fee (`USDT`), with the KCS payment and the USDT rebate booked as separate
  ledger entries. No API page says so, and the project has never seen a real
  fill. The bot's P&L books the fill's own fee (`cycle.py:863-872`), which on
  this reading overstates the cost by 20% of the fee. The reconciliation
  accepts either reading (`once.py`, `kcs_fee_reading` and `reconcile_cycle`,
  about lines 641–728; another session was editing that file while this was
  written, so the numbers may shift).
- The per-account fee can be read directly, which removes the fee-class
  assumption: `GET /api/v1/trade-fees?symbols=POP-USDT`
  (https://www.kucoin.com/docs-new/rest/account-info/trade-fee/get-actual-fee-spot-margin,
  General permission): "This interface is for the trading pair's actual fee
  rate". It returns `takerFeeRate` and `makerFeeRate`.
- Observed fee fields on public endpoints disagree. For POP-USDT,
  `GET /api/v1/market/allTickers` gives `takerFeeRate 0.001`,
  `takerCoefficient "3"`, while `GET /api/v2/symbols/POP-USDT` gives
  `feeCategory 3` with `takerFeeCoefficient "1.00"`. The docs describe both
  coefficient fields with the same sentence. Only the ticker field (as the
  engine reads it) or `trade-fees` gives the class-C 0.3%.
- UTA only: `GET /api/ua/v2/account/fee/kcs-deduct?enabled=` toggles KCS
  deduction (https://www.kucoin.com/docs-new/v2/rest/ua/kcs-deduct, "Unified"
  permission). No classic API toggle was found. The classic switch is in the
  web and app UI.

## 5. Order-size rules: `GET /api/v2/symbols/{symbol}` is current

https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-symbol
(Classic REST › Spot Trading › Market Data, `x-abandon: normal`, Public
pool, weight 4). `GET /api/v2/symbols` lists all symbols
(https://www.kucoin.com/docs-new/rest/spot-trading/market-data/get-all-symbols).

- "The baseMinSize and baseMaxSize fields define the min and max order size."
- `baseIncrement`: "The quantity for an order must be a positive integer
  multiple of this increment."
- `priceIncrement`: "The price of an order must be a positive integer
  multiple of this increment."
- "priceIncrement and quoteIncrement may be adjusted in the future. We will
  notify you by email and site notifications before adjustment."
- minFunds: "Limit Buy | [Order Amount * Order Price] >= minFunds", "Limit
  Sell | [Order Amount * Order Price] >= minFunds". `quoteMinSize` is "The
  minimum order funds required to place a market order."
- `priceLimitRate`: "Threshold for price protection". See 2.1: a limit order
  past it is cancelled.
- Observed for POP-USDT (2026-09-29): `baseMinSize 100`, `baseIncrement 1`,
  `priceIncrement 0.000001`, `quoteIncrement 0.000001`, `minFunds 0.1`,
  `quoteMinSize 0.1`, `priceLimitRate 0.05`, `enableTrading true`,
  `feeCategory 3`. The book was 0.001483 / 0.001493, so one price tick is
  about 6.7 bps.
- The UTA API has its own symbol endpoint, `GET /api/ua/v2/market/instrument`.
  The change log of 2025-09-29 says it "Replaces: SPOT: GET
  /api/v2/symbols/{symbol}" *within the UTA API*. The Classic endpoint is
  still `normal`.
- `GET /api/v1/symbols`, used by the simulator's public client, is not
  documented in `docs-new` at all, current or abandoned. It still answered
  (observed: code 200000, 996 symbols, same fields as v2 without the fee
  fields). Its status is **UNCONFIRMED**. It is outside the live path.

## 6. Public websocket level-2 books

Classic WebSocket (the one `scripts/record_blocks.py` uses):
- Token: `POST /api/v1/bullet-public`
  (https://www.kucoin.com/docs-new/websocket-api/base-info/get-public-token-spot-margin),
  `x-abandon: normal`, Public pool, weight 10. "The token is valid for only 24
  hours, and a single connection is expected to be disconnected after 24
  hours." (https://www.kucoin.com/docs-new/websocket-api/base-info/introduction).
  Observed 2026-09-29: `code 200000`, `instanceServers[0]` =
  `wss://ws-api-spot.kucoin.com/`, `pingInterval 18000`, `pingTimeout 10000`.
- Full-snapshot topics:
  - `/spotMarket/level2Depth5:{symbol},{symbol}`
    (https://www.kucoin.com/docs-new/3470069w0): "The system will return the 5
    best ask/bid orders data".
  - `/spotMarket/level2Depth50:{symbol},{symbol}`
    (https://www.kucoin.com/docs-new/3470070w0): "The system will return the
    50 best ask/bid orders data".
  - Both: "A topic supports up to 100 symbols." "If there is no change in the
    market, data will not be pushed". "**Push frequency**: once every 100ms".
    Message: `subject "level2"`, `data.asks`, `data.bids`, `data.timestamp`.
- Incremental: `/market/level2:{symbol}` (https://www.kucoin.com/docs-new/3470068w0),
  "Push frequency: real-time". It needs a REST snapshot plus the documented
  sequence calibration.
- Limits (https://www.kucoin.com/docs-new/rate-limit-rule-classic): "≤ 800
  concurrent connections", "100 messages per 10 seconds" per connection,
  "Spot / Margin: ≤ 400 topics" per connection. Server-side load balancing
  may drop connections "at most once or twice per week".
- **Snapshot on subscribe: not documented; observed NOT to be sent.** I
  subscribed to `/spotMarket/level2Depth50:` (public, no key) on 2026-09-29:
  - Active books sent their first message 15–800 ms after the ack: BTC-USDT
    and AKE-USDT about every 110 ms, POP-USDT 62 messages in 30 s.
  - Quiet books sent their first message only when they next changed:
    RSR-BTC after 10.0 s, OGN-BTC 10.1 s, MANTRA-BTC 10.4 s, XYO-BTC 2.6 s.
    Gaps between messages went up to 29.5 s.
  - Every message carried a full top-of-book (up to 50 levels per side) and
    can be used as a snapshot.
  - So a quiet book has no data until it changes. A consumer that needs a
    book at once must seed it from REST (`/api/v1/market/orderbook/level2_{20,100}`).
  - The untracked `arbsim/live/ws_book.py`, being written by another session
    while this was researched, already assumes exactly this ("this channel
    sends nothing for a market until it changes") and seeds from
    `level2_100` after 3 s. The measurement supports that design.
- UTA WebSocket V2 (public data needs no token): `wss://x-push-spot.kucoin.com`,
  channel `obu`, `depth` `1`/`5`/`50`/`increment`/`increment@10ms`
  (https://www.kucoin.com/docs-new/websocket-api/introduction,
  https://www.kucoin.com/docs-new/3470354w0). "For depth: 1(BBO), 5 or depth:
  50, clients can directly use the received snapshots"; "For depth:
  increment@10ms … this topic will first push a snapshot and then delta
  updates"; `depth: increment` "will be deprecated on 15th July 2026 (UTC)".
  Best 5/50 push every 100 ms. I did not test it. Whether it serves classic
  users is **UNCONFIRMED**: public market data should not depend on the
  account, but no page says so.

---

## 7. Where the bot's assumptions differ from the documentation

Paths are relative to `C:\Projects\Finance\token-discovery-live`. Severity:
**B** = blocks a live test, **S** = safety, **M** = minor or cosmetic.

| # | File:line | Bot assumes | Documentation says | Change needed | Sev |
|---|---|---|---|---|---|
| 1 | `arbsim/live/kucoin_trade.py:767-772` | withdrawal permission contains "withdraw" | `permission` values are "General, Spot, Margin, Unified, Futures, InnerTransfer, Transfer, Earn"; **`Transfer` = withdrawal** (2.8/§3) | Replace the substring test with an **allowlist**: refuse any permission other than `General` and `Spot`. That refuses `Transfer`, `InnerTransfer`, `FlexTransfers`, `Margin`, `Futures`, `Unified` and `Earn`. | **S** |
| 2 | `tests/test_live_preflight.py:157, 207, 254` | a withdrawal key reports `"Withdrawal"` | the API reports `Transfer` | Use the documented values in the fixtures (`"General,Spot,Transfer"`, `"General,Spot,InnerTransfer"`) so the tests exercise the real value. | **S** |
| 3 | `arbsim/live/kucoin_trade.py:899`, `:910` | orders go to `POST /api/v1/orders` | abandoned; use `POST /api/v1/hf/orders` (or `/sync`) | Change the path (and the error text). The body at `:885-893` is already valid. Prefer `/api/v1/hf/orders/sync`: read `status`/`dealSize`, then fetch the order for `dealFunds`/`fee`. | **B** |
| 4 | `arbsim/live/kucoin_trade.py:978-985` | `GET /api/v1/orders/{orderId}` with no symbol | `GET /api/v1/hf/orders/{orderId}?symbol=` — **symbol required** | Add a `symbol` argument and query string (validate it with `_SYMBOL`). | **B** |
| 5 | `arbsim/live/kucoin_trade.py:987-1010`; caller `arbsim/live/cycle.py:463-465` | `confirm_fill(order_id)` | the order read needs the symbol | `confirm_fill(order_id, symbol, ...)`; pass `cex_symbol` from the cycle. `OrderResult` already carries `symbol`. | **B** |
| 6 | `arbsim/live/kucoin_trade.py:93-99`, `:1012-1037` | the clientOid lookup sees only active orders and "order not exist" means nothing | the HF lookup `GET /api/v1/hf/orders/client-order/{clientOid}?symbol=` returns **done** orders too (Canceled ≤2 days, Filled ≤7 days) | Use the HF path with the symbol, which is then required: `symbol=None` can no longer do the first read. Keep "not found = UNKNOWN", since placement is asynchronous. | **B** |
| 7 | `arbsim/live/kucoin_trade.py:1044-1046`, `:101` | `GET /api/v1/orders?status=done&…&currentPage=1&pageSize=50` | `GET /api/v1/hf/orders/done?symbol=&limit=` (≤100, `lastId` paging, `data.items` + `data.lastId`) | New path; `limit=100`. The parsing of `data.items` stays. | **B** |
| 8 | `arbsim/live/kucoin_trade.py:707-727`; caller `scripts/live_status.py:273` | `GET /api/v1/orders?status=active[&symbol=]` without a symbol lists everything | abandoned; HF open-order reads **require a symbol** | With a symbol: `GET /api/v1/hf/orders/active/page?symbol=&pageSize=50` (`data.items`). Without one: `GET /api/v1/hf/orders/active/symbols` first, then per symbol. | **B** |
| 9 | `arbsim/live/kucoin_trade.py:785-797` (+ docstrings `:161-162`, `:740-752`; `scripts/kucoin_preflight.py:18-19`; `docs/live-runbook.md:44-45`, `:374-381`) | `hf/accounts/opened == true` = an account the trader cannot use; `false` = classic `/api/v1/orders` | the flag only selects `trade_hf` vs `trade` for balances and transfers; both place orders via `/api/v1/hf/orders` | After the port, stop refusing `true`: use `trade_hf` balances when true and `trade` when false. `:799` already does this inside the preflight. The other callers read the default `trade` (`scripts/live_once.py:659` `cex.balances()`, `scripts/live_status.py:270`, `kucoin_trade.py:731` `accounts()`) and must be given the preflight's account type. Update the texts. | **B** |
| 10 | `arbsim/live/kucoin_trade.py:733-836` (preflight) | account mode is not checked | Classic vs UTA is `GET /api/ua/v2/account/mode` → `selfAccountMode`; UTA needs a different API; KuCoin 5.0 migrates users "from October 2026" | Add the read and refuse `UNIFIED`. Print it. Re-run the preflight on the day of the test. | **B** |
| 11 | `arbsim/live/kucoin_trade.py:49` | `https://api.kucoin.com` for every account | KuCoin TR's base URL is `https://api.kucoin.tr`; the key record has `siteType` | The preflight reads and prints `siteType` and `region` from `/api/v1/user/api-key` and refuses anything but `global` until the site is confirmed. | **B** (if TR) |
| 12 | `scripts/live_status.py:299` | `order.get('isActive')` | HF orders have `active` | Read `active` (or both, as `Fill.from_status` does). As written, an active HF order is printed as "done". | M |
| 13 | `arbsim/live/status.py:448-469` (esp. `:464-466`) | tells the operator to use `/api/v1/orders?status=done…` and `/api/v1/order/client-order/…` | abandoned; the HF clientOid lookup finds done orders | Print `/api/v1/hf/orders/client-order/{clientOid}?symbol=` and `/api/v1/hf/orders/done?symbol=&limit=100`. Rewrite the "sees only active orders" text. | M |
| 14 | `docs/live-runbook.md:209-221` | recovery via classic endpoints; no deadline | done orders are queryable 2 days (cancelled) / 7 days (filled) | Add: "resolve a `hedge_unknown` within 48 h, or the API can no longer find an unfilled IOC; afterwards use balances and `GET /api/v1/hf/accounts/ledgers`". | M |
| 15 | `arbsim/live/kucoin_trade.py:57-74` | the refusal allowlist | the table also has "102421 Insufficient account balance", "600203 Symbol … cant be traded" and "400413" (hidden/iceberg); "230003" is a transfer code | Optional: add 102421 and 600203 so a plain refusal does not halt as "uncertain". Leaving them out is fail-safe (they end in a lookup and a halt). | M |
| 16 | `arbsim/live/credentials.py:36`; `scripts/kucoin_preflight.py:8` | key version "2" by default | `apiVersion` is an integer and the docs' examples and code samples use `3` | Tell the operator to set `KUCOIN_API_KEY_VERSION=3` for a key created now (the preflight prints the key's own version). A v2 default on a v3 key may fail the first signed read. | M |
| 17 | `arbsim/live/kucoin_trade.py:108-110` | KuCoin refuses more than 5,000 ms of skew | the current docs state no tolerance (only "400002 KC-API-TIMESTAMP Invalid") | None needed: the 3 s cap is stricter. The 5 s figure is **UNCONFIRMED** in the current docs. Observed skew of this machine: about 0.8 s behind KuCoin. | M |
| 18 | `arbsim/live/kucoin_trade.py:277-295`, `:349` | the value floor is `max(minFunds, quoteMinSize)` | for limit orders "[Order Amount * Order Price] >= minFunds"; `quoteMinSize` applies to market orders | Harmless (stricter). No change needed. | M |
| 19 | `arbsim/live/kucoin_trade.py:234-299` | `priceLimitRate` is not read | a limit order beyond the threshold "will be directly cancelled" (POP: 0.05) | Read it and refuse a limit further than `priceLimitRate` from the touch. It cannot bite at the 25–100 bps margin, but it would show up as a zero fill with `cancelReason 13`. | M |
| 20 | `arbsim/live/cycle.py:863-872`, `arbsim/live/once.py` `expected_after` (about lines 585–596), runbook §4 | the fill's `fee`/`feeCurrency` is the cost | under KCS pay the order likely shows the original USDT fee, and KCS may come from the Funding account (§4) | For a $10–50 plumbing test, **turn "Pay Fees with KCS" off** and set `holds_kcs: false`. The fill's USDT fee is then the whole cost, and KCS balances do not move. Otherwise the reconciliation's KCS tolerance can trip if KCS sits in Funding. | M |
| 21 | `scripts/record_blocks.py:103-135` | the first message after subscribe is the book | endpoint and topic are current and documented; **no snapshot on subscribe** (observed) | No change for the recorder: it stores what arrives. After a reconnect, `self.latest` keeps the previous session's book until the next change; its `timestamp` shows the age. | M |
| 22 | `arbsim/exchanges/kucoin.py:54` | `GET /api/v1/symbols` | not in `docs-new`; `/api/v2/symbols` is the documented list | Simulator only; switch to `/api/v2/symbols` when convenient. | M |

What does **not** need to change: HMAC-SHA256 signing of
`timestamp + METHOD + endpoint(with query) + body`, the HMAC'd passphrase, and
the header set (https://www.kucoin.com/docs-new/authentication: "Use
API-Secret to encrypt the prehash string {timestamp+method+endpoint+body} with
sha256 HMAC"; "Encrypt passphrase with **HMAC-sha256** via API-Secret"). Also
unchanged: `/api/v1/accounts?type=trade|trade_hf`, `/api/v1/user/api-key`,
`/api/v1/timestamp`, `/api/v2/symbols/{symbol}`, `/api/v1/bullet-public` and
the `/spotMarket/level2Depth50` topic. So are `data.orderId` on placement,
`dealSize`/`dealFunds`/`fee`/`feeCurrency`/`id`/`active` on the order read, and
the rate-limit codes (HTTP 429 / `429000`).

## 8. Recommended order of work before the live test

1. Fix row 1 and its tests (row 2) first. It is a safety bug today, whatever
   else happens.
2. Port rows 3–9 to `/api/v1/hf/*`: placement via `/sync`, order read with
   symbol, clientOid lookup with symbol, done list, open orders. Then update
   the texts in rows 9, 13 and 14.
3. Extend the preflight: account mode (row 10), `siteType`/`region` (row 11),
   and the account's real fee from `GET /api/v1/trade-fees?symbols=POP-USDT`
   (§4). Refuse on `UNIFIED`, on a non-`global` site until confirmed, and on
   any permission beyond General/Spot.
4. The operator runs the preflight with a key that has General and Spot
   only, IP-restricted, version as shown on the API page. Send back:
   `account mode`, `siteType`, `hf opened`, `permissions`, `apiVersion`, and
   the actual taker fee for POP-USDT.
5. Optional, in the authorised session: one `POST /api/v1/hf/orders/test`,
   which proves signature and body without matching. Then the single $10–50
   IOC. Resolve anything unknown within 48 hours (row 14).
6. Because of the KuCoin 5.0 rollout "from October 2026", re-run the
   preflight immediately before the test. If the account has been moved to
   UTA, the Classic port is not enough: the UTA API needs its own port.

## Appendix: what was checked, and how

- Docs read as Markdown from `https://www.kucoin.com/docs-new/<page>.md`, with
  the index at `https://www.kucoin.com/docs-new/llms.txt`, on 2026-09-29.
  Announcements and help-centre pages fetched as HTML and read as text.
- Public calls, all unauthenticated:
  - `GET /api/v2/symbols/POP-USDT`, `GET /api/v1/symbols`, `GET /api/v2/symbols`
  - `GET /api/v1/timestamp`, `GET /api/v1/market/allTickers`
  - `POST /api/v1/bullet-public`
  - two websocket subscriptions to `/spotMarket/level2Depth50:` (30–60 s each)
- Not done, by instruction: any signed request, including a probe of whether
  `POST /api/v1/orders` still accepts orders. That question stays
  **UNCONFIRMED** until the operator's own preflight or test order.
