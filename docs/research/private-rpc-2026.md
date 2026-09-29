# Private / MEV-protected transaction endpoints (research, 2026-09-29)

Scope: one DEX swap per cycle (PancakeSwap V3 SmartRouter / V2 router on BNB
Chain; possibly Uniswap on Ethereum, Base, Arbitrum), `amountOutMin` = quote x
(1 - 50 bps), for a supervised $10-50 live test. Research only: nothing was
sent, no key was read, and no file other than this one was changed.

Every claim carries a URL and a short verbatim quote. **UNCONFIRMED** marks
anything no official page states. Vendor benchmarks are labelled as vendor
claims.

Read-only probes made from this machine on 2026-09-29 (6 JSON-RPC reads, nothing else):

| call | endpoint | answer |
|---|---|---|
| `eth_getBlockByNumber("latest")` | bsc-dataseed.binance.org | block 124,676,235 at 07:24:52 UTC, `baseFeePerGas` 0x0 |
| `eth_getBlockByNumber(latest - 20,000)` | same | 20,000 blocks in 9,007 s = **0.450 s per block** |
| `eth_call` to `0x...48` with value 0x30 (48 Club's documented identity check) | rpc-bsc.48.club | `0x30`: it is a 48 Club RPC |
| same | bscrpc.pancakeswap.finance | **TCP connection reset.** Every `*.pancakeswap.finance` host (docs, blog, app) also reset from this network, and via WebFetch |
| `eth_chainId` | bsc.merkle.io | `0x38` (56) |
| `eth_chainId` | bsc.blockrazor.xyz | `0x38` (56) |

---

## 0. Answer first

1. **BSC needs a private send endpoint; Base, Arbitrum and Optimism do not.**
   BSC runs a public mempool; the three L2s have private sequencer mempools and
   sandwiching there is measured as "rare, unprofitable" (section 3).
2. **For the BSC test, send to BlockRazor `https://bsc.blockrazor.xyz/fullprivacy`.**
   Free, no account, standard `eth_sendRawTransaction`, discloses nothing to
   searchers, forwards to the main builders, revert protection, a documented
   status method, a documented 100-block expiry, and reachable from this
   machine. Second choice: 48 Club `https://rpc.48.club` (the largest builder,
   but its own docs say a transaction "may not be processed at all", and there is
   no status API for a single private transaction). PancakeSwap MEV Guard is
   unreachable from this network.
3. **Send only.** Keep every read on the public nodes: nonce, fees, estimate,
   `eth_call`, the state-override rehearsal, receipts and delivery reads.
4. **Two code facts decide whether the protection is real** (section 5). (a)
   Today the swap goes to `bsc-dataseed.binance.org` (the public mempool)
   through the same endpoint list as the reads. (b) The transport posts the same
   signed bytes to the next endpoint on any error body, any timeout, a 429, an
   HTTP error, or any error message containing "limit". So a private URL added to
   that list would leak the swap to the public mempool the first time the relay
   errors or is slow. The send needs its own list, with private endpoints only,
   and it must never fall back to a public node.
5. **Timing is set for 3-second blocks.** With 0.45 s blocks, the 120 s deadline
   plus the 30 s margin is about 330 blocks. BlockRazor drops an unincluded
   private transaction after 100 blocks (about 45 s). Shorten the swap deadline
   and poll the relay status and the public receipt about once per block.

---

## 1. BNB Smart Chain

### 1.1 Timing and market structure

- **Block time is 0.45 s.** Measured at 0.450 s (table above). The official
  source: "The Fermi hard fork is scheduled to activate on BSC mainnet on January 14,
  2026 at 02:30 UTC ... Fermi reduces block time from 0.75 seconds to 0.45 seconds"
  (https://www.bnbchain.org/en/blog/fermi-hard-fork-accelerates-bsc-to-0-45-second-block-times).
- **Base fee is 0.** Measured: `baseFeePerGas` 0x0.
- **BSC has a public mempool and a builder market.** "BNB Smart Chain produces
  sub-second blocks and, unlike Base or Arbitrum, has both a public mempool and a
  competitive builder market." and "Unlike Base and Arbitrum, BSC runs a public
  mempool, so sandwiching is a routine risk rather than a theoretical one."
  (Blink, https://docs.blinklabs.xyz/blink/bnb-smart-chain-bsc/how-it-works).
- **Two builders build nearly every block.** "Within months, the two leading
  builders, 48Club and Blockrazor, produced over 87% of blocks and captured
  about 90%+ of MEV profits." The study covers Apr 2025 to Feb 2026, and the same
  abstract says "private order flow bypasses the public mempool"
  (https://arxiv.org/abs/2602.15395, v2 2026-04-30).
- **The Good Will Alliance, 2025-03-18.** "The two key builders in BNB Chain's
  infrastructure, BlockRazor , and 48 Club , have now deployed their Sandwich
  Attack filters onto their block building mechanism." and "We call for all BSC
  validators to now only accept block bids from builders included in this
  folder." (https://www.bnbchain.org/en/blog/bnb-good-will-alliance).
  **What this means:** the two builders that make about 87% of blocks already
  filter sandwiches of public-mempool transactions. The simulation's "a sandwich
  takes the full 50 bps on every swap" is therefore a worst case, not the base
  case. How much sandwiching remains on BSC in 2026 is **UNCONFIRMED**.
- **Builders still see the transaction.** Those same two builders run their own
  arbitrage (arXiv above). A private RPC hides the transaction from third-party
  searchers, not from the builder that receives it.

### 1.2 Endpoints at a glance

| provider | URL (as documented) | account? | standard `eth_sendRawTransaction` | serves reads | if not included | gas-price rule | reachable from here |
|---|---|---|---|---|---|---|---|
| **BlockRazor** | `https://bsc.blockrazor.xyz` (default), `/fullprivacy`, `/maxbackrun`; regional `jp-`/`us-`/`ger-`/`ire-bscscutum.blockrazor.xyz` | no | yes | yes | "expired" after 100 blocks (about 45 s) | network floor, "currently at 0.05 gwei" (stated for bundles) | yes (0x38) |
| **48 Club** | `https://rpc.48.club` (docs); `https://rpc-bsc.48.club` (BNB Chain list); partner subdomains such as `pancake.rpc.48.club` | no (partnership RPC by email) | yes (`eth_sendRawTransaction` listed next to `eth_sendPrivateTransaction`) | at least `eth_call` | "may not be processed at all"; for how long is **UNCONFIRMED** | can refuse: "require GasPrice=%d, Provide=%d"; the rule below 1 gwei is **UNCONFIRMED** | yes (rpc-bsc: 0x30 identity) |
| **PancakeSwap MEV Guard** | `https://bscrpc.pancakeswap.finance` | no ("completely free") | **UNCONFIRMED** (wallet use implies yes) | yes ("daily usage, beyond Swapping") | **UNCONFIRMED** | **UNCONFIRMED** | **no: connection reset** |
| **bloXroute Protect RPC** | `https://bsc.rpc.blxrbdn.com` | no ("No setup required") | **UNCONFIRMED** (wallet use implies yes) | **UNCONFIRMED** | **UNCONFIRMED** | **UNCONFIRMED** | not probed |
| bloXroute Cloud API `bsc_private_tx` | `api.blxrbdn.com` | **yes** (Authorization header) | no (own method) | n/a | **UNCONFIRMED** | optional fee transaction | not probed |
| **Merkle, now Blink** | `https://bsc.merkle.io` (BNB Chain list, still answers); page now shows `https://bsc.blink.io`; docs: `https://bsc.blinklabs.xyz/v1/{API_KEY}` | free endpoint up to 25 RPS; the docs endpoint needs a key | yes | yes ("mirrors the APIs") | **UNCONFIRMED** on BSC | **UNCONFIRMED** | merkle.io: yes (0x38) |
| Binance Web3 Wallet | in-wallet feature, not an RPC | n/a | n/a | n/a | n/a | n/a | n/a |

### 1.3 Details and quotes

**BlockRazor BSC RPC ("Scutum")**
- Free, no account: "BlockRazor RPC is free to all users. No auth needed."
  (https://docs.blockrazor.io/transaction-submission/rpc/bsc/integration)
- Standard sends: "`eth_sendRawTransaction` of BlockRazor RPC is compatible with
  native JSON-RPC methods and requires no additional modifications." The example
  answer is a transaction hash
  (https://docs.blockrazor.io/transaction-submission/rpc/bsc/eth_sendrawtransaction).
- Reads: "It supports commonly used standard JSON-RPC methods, allowing users to
  query on-chain data and submit transactions." and "It uses standard JSON-RPC
  methods, requires no authentication"
  (https://docs.blockrazor.io/transaction-submission/rpc/bsc).
- Modes (https://docs.blockrazor.io/transaction-submission/rpc/bsc/bsc-rpc-endpoint):
  - default: "disclose only the necessary transaction data to Searchers (`hash`,
    `logs`, and state changes) ... To prioritize fast block inclusion, revert
    protection is not enabled in this mode."
  - fullprivacy: "do not disclose any transaction data. BSC RPC forwards the
    transactions directly to mainstream Builders. ... Revert protection is enabled
    in this mode."
  - maxbackrun: discloses "`hash`, `to`, `calldata`, `functionSelector`, `logs`,
    and state changes".
- Revert protection: "if a transaction is detected to revert, it will not be
  included in the block" (integration page above).
- Status method `scutum_queryTxProcessStatus`: its statuses are `included`,
  `pending` ("tx is pending" or "nonce too high"), `failed` ("simulation error:
  ..."), `expired` with the note "100 blocks has passed since submission of the
  tx", and the error "tx not found" ("the tx has not been sent to Scutum or has
  exceeded the Scutum processing time limit")
  (https://docs.blockrazor.io/transaction-submission/rpc/bsc/scutum_querytxprocessstatus).
  At 0.45 s blocks, 100 blocks is about 45 s. Whether `failed` is final or the
  relay re-simulates on later blocks is **UNCONFIRMED**.
- Gas floor, stated for the builder's bundle API: "The gas price for transactions
  within the bundle must be at least the minimum standard required by BSC
  Validators (Currently at 0.05 gwei)."
  (https://docs.blockrazor.io/transaction-submission/block-builder/send-bundle).
  The floor for single transactions sent to the RPC is **UNCONFIRMED**; presumably the same.
- Refund: "By default, 60% of the distributable backrun revenue is returned to
  users in real time." (bsc page above). In fullprivacy: "No rebate".
- Latency, a vendor claim: "transactions submitted to BlockRazor RPC have a
  probability of being included in the next block as high as 95%, and 100%
  probability being included in the next 2 blocks". The same page's worked example
  assumes "a block every 3 seconds", so the benchmark predates 0.45 s blocks.
  **UNCONFIRMED today**
  (https://docs.blockrazor.io/get-started/use-cases/quant-trading).
- Rate limit of the free RPC: **UNCONFIRMED**.

**48 Club Privacy RPC**
- URL and account: "Network URL: https://rpc.48.club Chain ID: 56" and "If you
  want your own partnership rpc, contact rpc(a)48.club"
  (https://docs.48.club/privacy-rpc).
- How it protects: "As the biggest MEV builder on BSC, 48Club is able to put your
  transaction into a produced block without broadcasting it publicly" (same page).
- Non-inclusion is possible and silent: "transactions sent to the mainnet RPC will
  be kept confidential within the confines of the 48 Club and its trusted
  partners, ensuring they are not broadcasted publicly. Consequently, these
  transactions will either be processed and packaged by the 48 Club and its
  trusted partners or may not be processed at all." Also: "Potential Delay: ...
  there might be a slight delay in the processing of transactions"
  (https://docs.48.club/privacy-rpc/front-run-protection). How long it keeps an
  unincluded transaction is **UNCONFIRMED**. There is no documented status
  lookup for a single private transaction; the bundle-status API "retains
  records for up to 7 days" and delays `confirmed` by "five blocks"
  (https://docs.48.club/puissant-builder/bundle-submission-and-on-chain-status-query).
- Methods and gas refusal: "`eth_sendPrivateTransaction` | `eth_sendRawTransaction`
  ... Parameters: `signedRawTransaction`". A documented error is
  "[private transaction service] require GasPrice=%d, Provide=%d"
  (https://docs.48.club/puissant-builder/send-privatetransaction).
- Below 1 gwei: the documented error 4802 is "koge-holder-policy | 0 gwei (below
  1gwei) gaslimit exceeded" (https://docs.48.club/trouble-shooting). The "0Gas"
  discount needs membership, and "not all the validators seal low-gas-price txs"
  (https://docs.48.club/privacy-rpc/0gas-membership-required). Whether a
  non-member's 0.05 gwei transaction is accepted is **UNCONFIRMED**.
- Rate limit: "429 | too many requests | general http ratelimit exceeded, check
  `X-Ratelimit-Remaining` in http response header" (trouble-shooting page).
- Transaction type: the FAQ still lists "error:rlp: expected input list for
  types.LegacyTx ... It's due to an unmerged type2 compatibility feature"
  (https://docs.48.club/f.a.q.). Whether this affects type-2 transactions sent to
  the privacy RPC today is **UNCONFIRMED** (see 4.7).
- Reorg: "Chain-reorg will make already broadcasted block not valid anymore,
  thus all txs included turned public." (FAQ).
- Identity check, which I ran: "All RPCs provided by 48Club will respond 0x30 ...
  to a virtual contract address, 0x48" (privacy-rpc page).
- Partner URLs, including one for Binance's wallet: "https://pancake.rpc.48.club # for
  pancake ... https://bn.rpc.48.club # for binance wallet"
  (https://docs.48.club/privacy-rpc/cash-back).

**PancakeSwap MEV Guard**
- "RPC URL: https://bscrpc.pancakeswap.finance" and "Easy to set up and completely
  free solution"; "Fast and reliable RPC endpoint for your daily usage, beyond
  Swapping and trading." These are from the docs source on GitHub, because
  docs.pancakeswap.finance was unreachable from here:
  https://github.com/pancakeswap/pancake-document/blob/en/trading-tools/pancakeswap-mev-guard.md
- How it protects: "The endpoint routes transactions through private relays,
  along with other protection mechanisms"
  (https://github.com/pancakeswap/pancake-document/blob/en/trading-tools/trading-tools-faq/mev-guard-faq.md).
- **Operator: UNCONFIRMED.** The docs page's front matter says "Protect your
  trades with bloXroute <> PancakeSwap Private RPC!", while 48 Club's docs run
  their 0x48 identity check against `bscrpc.pancakeswap.finance`. I could not run
  that check myself: the connection was reset.
- Not usable from this network without a VPN.

**bloXroute**
- Protect RPC: "Protect RPC routes transactions through bloXroute's private relay
  network, keeping them hidden from the public mempool until they are confirmed
  on-chain." Also "No setup required", "Direct to block proposers", and "BNB Smart
  Chain | 56 | `https://bsc.rpc.blxrbdn.com`"
  (https://docs.bloxroute.com/core-solutions/rpc-service/protect-rpc). Reads,
  expiry, gas rules and rate limits are **UNCONFIRMED**; the page documents none
  of them.
- Cloud API `bsc_private_tx` needs a key (`-H "Authorization:
  <YOUR-AUTHORIZATION-HEADER>"`). It accepts `mev_builders`: "`bloxroute` ... `all`
  ... `48club`, `blockrazor`, `jetbldr`, `nodereal`"
  (https://docs.bloxroute.com/bsc/submit-transactions/bsc-private-transactions).

**Merkle, now Blink**
- The BNB Chain list (2025-02-10) has "Merkle: https://bsc.merkle.io"
  (https://www.bnbchain.org/en/blog/protecting-users-from-sandwich-attacks-bnb-chain-introduces-mev-protection-with-several-wallets).
  It still answers `eth_chainId` today. merkle.io/bsc-rpc now carries Blink
  branding: "BSC RPC HTTPS https://bsc.blink.io ... Free up to 25 RPS"
  (https://www.merkle.io/bsc-rpc). docs.merkle.io serves Blink's docs.
- Blink BSC: "Blink routes your transactions privately to that builder market, so
  they never sit in the public mempool" and "Blink fans every transaction out to
  the major BSC builders in parallel ... and for some flow sends to one builder
  exclusively for a block before fanning out more widely." Transactions are also
  shared with Blink's searchers for backruns
  (https://docs.blinklabs.xyz/blink/bnb-smart-chain-bsc/how-it-works).
- "This endpoint mirrors the APIs found by other BSC node providers", with the
  endpoint "`https://bsc.blinklabs.xyz/v1/{$API_KEY}`"
  (https://docs.blinklabs.xyz/blink/bnb-smart-chain-bsc/api-reference).
- Expiry on BSC is **UNCONFIRMED**. Its Ethereum pages give 3 hours, or 96 s with
  revert protection (section 2).
- A competitor's Ethereum benchmark reports "Merkle's success rate was lower at
  74" [%] against more than 90% for the others. This is a vendor claim
  (https://docs.mevblocker.io/reference/performance).

**Binance Web3 Wallet**
- "Binance Web3 Wallet has MEV Protection enabled by default, requiring no
  additional setup." (BNB Chain blog above). It is a wallet feature, not an
  endpoint a bot can use. 48 Club runs a partner subdomain for it (above).

**Paid or account-only options.** A $10-50 test does not need these.
docs.bnbchain.org lists "5 Builders (Private privacy protecting RPC service
providers)": BloxRoute, JetBuilder, Nodereal, Blockrazor, Puissant
(https://docs.bnbchain.org/bnb-smart-chain/validator/mev/user-guide/).

### 1.4 Inclusion latency on BSC: nothing current is published

- BNB Chain: "the average transaction confirmation time is around 4-5 seconds, and
  it may fluctuate according to the network conditions." The page footer reads
  "May 29, 2026", but the figure dates from the 3-second-block era
  (https://docs.bnbchain.org/bnb-smart-chain/validator/mev/user-guide/).
- The same page on proxies: "the proxies take each submitted transaction and
  broadcasts it to all registered builders across the network". Its table maps
  "Blockrazor | 48Club, BloXroute, NodeReal" and "Merkle | 48Club, BlockRazor".
- The only other figures are BlockRazor's pre-Fermi vendor chart (1.3) and 48
  Club's "slight delay".
- **Current inclusion latency at 0.45 s blocks: UNCONFIRMED.** The live test
  should measure it: record the head block at send time and the inclusion block
  for every transaction.

---

## 2. Ethereum mainnet

**Flashbots Protect**
- URLs: "`https://rpc.flashbots.net/fast`" for mainnet
  (https://docs.flashbots.net/flashbots-protect/quick-start). The default
  `https://rpc.flashbots.net` means "Transactions are only forwarded to the
  Flashbots block builder". In fast mode "Transactions are shared with all
  registered builders"
  (https://docs.flashbots.net/flashbots-protect/settings-guide). Quick start adds:
  "multiplexed ... with all registered builders within one block after they are
  received".
- Standard sends: "sending `eth_sendRawTransaction` API requests to
  `rpc.flashbots.net/fast`" (https://docs.flashbots.net/flashbots-protect/overview).
- Not included: "Transactions are retried for 25 blocks and dropped if they do not
  land on chain within this time". There is a `blockRange` parameter: "By default
  we try to land transactions in the next 25 blocks." (settings guide). Also "may
  remain in a pending state for a duration of up to 6 minutes"
  (https://docs.flashbots.net/flashbots-protect/cancellations).
- Gas: "Flashbots Protect does not accept transactions with a priority fee of 0.
  They will be dropped and a standard error message will be returned." (quick
  start).
- Reverts: "Transactions are only included in the block if they do not revert."
  `canRevert=true` overrides this (overview; settings guide).
- Status API: "`https://protect.flashbots.net/tx/YOUR_TX_HASH_HERE`", with
  `PENDING` / `INCLUDED` / `FAILED` ("submitted for 25 blocks and failed to be
  included") / `CANCELLED` / `UNKNOWN`, plus `simError` values such as
  `SimErrorNonceTooLow`
  (https://docs.flashbots.net/flashbots-protect/additional-documentation/status-api).
- Nonce: "transactions sent to Flashbots Protect are only included in the
  `eth_getTransactionCount` results when querying the `"pending"` nonce, and only
  if the request is signed by the user's private key. ... Without such a
  signature, the returned nonce will only include transactions sent to the public
  mempool." (https://docs.flashbots.net/flashbots-protect/nonce-management).
- Cancel: "a cancellation transaction must be submitted to Flashbots Protect ...
  same address ... same nonce ... from and to addresses should both be set to the
  from address ... data field ... empty" and "Since this transaction is not
  included on-chain, it incurs no cost." (cancellations page).
- Reads and rate limits: "`eth_sendRawTransaction` | None", "`eth_call` | 200 / IP
  / 5 min", "`eth_getTransactionReceipt` | 200 / IP / 5 min", "Note that you are not
  required to read JSON RPC requests to send transactions", and "Flashbots Protect
  RPC is not supporting batch JSON-RPC requests."
  (https://docs.flashbots.net/flashbots-protect/ratelimiting). For split
  read/write: "Use a custom RPC endpoint for **read** requests by including the
  `url` query parameter ... **Write** requests (eg. `eth_sendRawTransaction`) will
  still be sent to the Protect RPC." (settings guide).
- Refunds: "90% of MEV refunds are sent to `tx.origin` (the remaining 10% is sent to
  the validator)" and "100% of gas fee refunds are sent to `tx.origin`" (settings
  guide; https://docs.flashbots.net/flashbots-protect/gas-fee-refunds).
- Trust: "When you send your transaction to a builder, you trust them not to
  frontrun your transaction or disclose it to third-party MEV searchers." (quick
  start).

**MEV Blocker (CoW DAO)**
- Endpoints: "MEV Blocker's base URL is https://rpc.mevblocker.io". Modes: "Fast:
  https://rpc.mevblocker.io/fast", "No revert: .../noreverts", "Full privacy:
  .../fullprivacy ... Maximum privacy, no rebates", ".../maxbackruns",
  ".../nochecks". Boost variants "with Flashbot fallback" live at
  `boost.rpc.mevblocker.io`
  (https://docs.mevblocker.io/reference/api/transaction-endpoints).
- Standard sends: "submit it to your selected endpoint using the
  eth_sendRawTransaction method"
  (https://docs.mevblocker.io/how-to/transactions/send-transactions).
- Nonce: "If using the pending parameter ... the private mempool will
  automatically compute the next nonce using both private transactions and public
  transactions." (https://docs.mevblocker.io/reference/api/json-rpc-methods).
- Status: "`https://rpc.mevblocker.io/tx/Your_Tx_Hash`" gives "status: Transaction
  status (INCLUDED / FAILED / UNKNOWN)". Also `eth_getTransactionByHash`, where
  "the fields gasPrice, v, r, and s are set to 0x0"
  (https://docs.mevblocker.io/how-to/transactions/trace-transaction).
- Cancel: "MEV Blocker provides a best-effort transaction cancellation feature".
  Options are `softCancellations=true` ("only on /noreverts or /fullprivacy") or
  `eth_cancelTransaction`
  (https://docs.mevblocker.io/how-to/transactions/cancel-transaction).
- Refund: "MEV Blocker shares transactions with searchers via backrun bundles,
  returning 90% to the user." (https://docs.mevblocker.io/concepts/how-it-works).
- Expiry of an unincluded transaction and rate limits: **UNCONFIRMED** (not in
  the docs read).
- Latency, a vendor study of 273 transactions: "MEV Blocker has the fastest
  execution, followed by Flashbots, then Blink and finally Merkle"; "Flashbot's
  execution shows a single large outlier with a time to inclusion of 7 blocks,
  where the second largest is 4 blocks"
  (https://docs.mevblocker.io/reference/performance).

**Others, no account needed**
- BlockRazor Ethereum: `https://eth.blockrazor.xyz`, `/fullprivacy`, `/maxbackrun`.
  "The public RPC requires no authentication"; backrun refund "90% of the
  distributable backrun revenue by default"
  (https://docs.blockrazor.io/transaction-submission/rpc/ethereum/endpoint,
  https://docs.blockrazor.io/transaction-submission/rpc/ethereum).
- bloXroute: "Ethereum | 1 | `https://eth-protect.rpc.blxrbdn.com`" (Protect RPC page
  above).
- Blink Ethereum needs an API key: "`https://eth.blinklabs.xyz/v1/{$API_KEY}`"
  (https://docs.blinklabs.xyz/blink/get-started/integration/general).

The project's gas ceiling for Ethereum is 20 gwei (`evm_trade.py:260-268`), and
its routes rarely clear their costs there. Ethereum matters here only if a
Uniswap test is ever run.

---

## 3. Base / Arbitrum / Optimism: no public mempool, so no private endpoint is needed

- **OP Stack (Optimism, and Base, which is built on it):** "The sequencer's mempool
  is private, unlike L1 Ethereum's public one, which limits the MEV opportunities a
  public pending-transaction pool creates."
  (https://docs.optimism.io/op-stack/protocol/overview).
- **Base:** "On a network like Base or Solana, native mempools are private. This
  means that searchers have no visibility into user transactions being executed
  and the opportunities they create until the block has been published."
  (Flashbots, 2025-06-16, https://writings.flashbots.net/mev-and-the-limits-of-scaling).
  Ordering: "Blocks are built using base-builder with priority fee auctions
  occurring every 200ms" and "transactions are ordered by fee at the time of
  selection" (https://docs.base.org/specifications/transactions/transaction-ordering).
- **Arbitrum:** "user transactions will remain private until after they are
  sequenced, meaning that the express lane controller cannot frontrun or sandwich
  other users." and "It does not allow you to view others' transactions until they
  are sequenced (because the mempool remains private)."
  (https://docs.arbitrum.io/how-arbitrum-works/timeboost/timeboost-faq).
- **What was measured:** "sandwiching, while endemic and profitable on Ethereum
  L1, is rare, unprofitable, and largely absent in rollups with private mempools."
  (Gogol et al., Jan 2026, https://arxiv.org/abs/2601.19570). The paper covers
  Arbitrum, Base, Optimism, Unichain and ZKsync from January to September 2025.
  Its Table 3 is a "Summary of estimated Profit-and-Loss (PnL) in USD per
  candidate sandwich across rollups". Median net PnL was -$2.23 on Base (50,952
  candidates), -$0.80 on Arbitrum (2,576) and -$0.46 on Optimism (177)
  (https://arxiv.org/html/2601.19570).
- **Conclusion:** send to the official sequencer RPCs. These are already the first
  entries in `PUBLIC_ENDPOINTS` (`mainnet.base.org`, `arb1.arbitrum.io/rpc`,
  `mainnet.optimism.io`; `arbsim/exchanges/evm_rpc.py:66-85`).
- **Residual risk, my inference (UNCONFIRMED):** the failover also posts the raw
  transaction to third-party RPCs (publicnode, drpc, 1rpc). They see it before the
  sequencer does. On Base, where priority fee decides order inside a
  200 ms Flashblock, such an RPC could in principle act on it. That is a matter of
  trust in the provider, not public-mempool exposure. The low-cost fix is a
  send list with the official sequencer RPC only.

---

## 4. Practical recommendations for a small bot

**4.1 Send privately; read publicly.** Use the private endpoint for
`eth_sendRawTransaction` only. Keep all reads on the public nodes:
- chain id, nonce, fees and estimate
- the simulation `eth_call` and the state-override rehearsal
- receipts and the balance reads that measure delivery

Why:
- Whether private RPCs accept state overrides (the third `eth_call` parameter the
  rehearsal uses) is **UNCONFIRMED**.
- Their read limits are tight. Flashbots allows 200 `eth_call` and 200 receipt
  reads per IP per 5 min; Blink's free tier is 25 RPS; 48 Club returns 429.
- Flashbots itself separates the two ("Write requests ... will still be sent to
  the Protect RPC").

The exceptions are reads only the relay can answer: its status call, and on
Ethereum the signed pending nonce.

**4.2 Never fall back to a public node for a send.** When the private endpoint
errors or times out, the transaction is either refused or of unknown fate.
Neither is a reason to hand the bytes to the public mempool. Two cases are safe:
- Posting the *identical* signed bytes to a second **private** relay. It is the
  same hash and the same nonce, so it can execute at most once. A new signature
  at the same nonce is a replacement and is also at most one execution. This
  differs from a KuCoin resend, which is a second order.
- Sending a cancel publicly (4.6): a zero-value self-transfer carries nothing to
  sandwich.

**4.3 For the first test, use one relay:** BlockRazor `/fullprivacy`. One relay
makes a failure easy to attribute. Add 48 Club in parallel, with the same bytes,
only if inclusion turns out slow.
- The trade-off: fullprivacy discloses nothing and has revert protection. Default
  mode discloses "hash, logs, and state changes" for backrun rebates and turns
  revert protection off "To prioritize fast block inclusion".
- Consequence of revert protection: a swap whose minimum would fail is never mined
  and spends no gas. The relay reports `failed` or `expired`, and there is never a
  receipt. The bot today reads "no receipt" as unknown and halts after the timeout.
  That is safe but slow; see 4.4.

**4.4 Deadline and non-inclusion detection at 0.45 s blocks.** The current
timing (`evm_trade.py:287-302`):
- `DEADLINE_SECONDS` 120 (266 blocks)
- `DEADLINE_MARGIN` 30 s
- `RECEIPT_TIMEOUT` 120 s
- `RECEIPT_INTERVAL` 2 s (4.4 blocks)

A private relay drops the transaction after 100 blocks (BlockRazor), after 25
blocks (Flashbots), or after an undocumented time (48 Club). Suggested design
(judgement, not measured):
- a swap deadline of about 10-20 s on BSC
- polling the public receipt about every 0.5 s
- polling the relay status every block or two

Declare "not included" only when all four hold:
1. The deadline has passed.
2. The relay says `expired`, `failed`, or "tx not found".
3. The public `latest` nonce is at or below our nonce.
4. There is no receipt.

The nonce is then free (with revert protection), or can be taken with a cancel.
On 48 Club there is no documented status call, so only the receipt, the nonce
and the deadline can be used.

**4.5 Nonces.** A public node's `pending` count does not include a privately
held transaction. Flashbots says so explicitly: "Without such a signature, the
returned nonce will only include transactions sent to the public mempool."
The bot is safe today only because it keeps one transaction in flight: the
approval is mined before the swap is signed, and an unknown outcome halts the
rails. Keep that invariant, and do not sign while any recorded intent at a nonce
at or above `latest` is unresolved. A nonce gap can then only come from a bug.
BlockRazor's `pending` status with "nonce too high" shows relays do queue future
nonces.

**4.6 Cancel and replace.**
- Flashbots: the cancel must go to Protect, and it is free (quoted above).
- MEV Blocker: best effort; soft cancellations only on `/noreverts` and
  `/fullprivacy`, or `eth_cancelTransaction`.
- BSC relays: no cancel method is documented. Whether BlockRazor or 48 Club accept
  a same-nonce replacement, and at what bump, is **UNCONFIRMED**.

A cancel is a zero-value self-transfer, so sending it to the relay *and* a public
node is harmless and gives it every builder; whichever lands first takes the
nonce. Keep the 12.5% bump (`REPLACEMENT_BUMP`, `evm_trade.py:304`). With a short
deadline and revert protection, a cancel should rarely be needed.

**4.7 Gas on BSC.**
- The floor is "(Currently at 0.05 gwei)" (BlockRazor).
- 48 Club can refuse a low price ("require GasPrice=%d, Provide=%d"), and its
  treatment of sub-1-gwei transactions from non-members is **UNCONFIRMED**.
- Paying above the floor is cheap. At 150,000 gas, 0.1 gwei is 0.000015 BNB
  (about 1 cent at an assumed $800/BNB) and 1 gwei is 0.00015 BNB (about 12
  cents). The project measured about half a cent a swap at 0.05 gwei.
- Transaction type: the bot signs **type-2** on BSC. `base_fee` reads 0, which is
  not `None`, so `current_fees` returns `{"type": 2, "maxFeePerGas": 0*2 + tip}`
  (`evm_trade.py:1597-1600`; `baseFeePerGas` 0x0 measured).
- If a relay refuses type-2 ("rlp: expected input list for types.LegacyTx"), the
  send was refused, not sent. Switch to legacy `gasPrice` for BSC; do not fall
  back to a public node.

**4.8 Rate limits.** One or two sends a cycle is far below every documented
limit: Flashbots sends are unlimited; 48 Club returns 429 with
`X-Ratelimit-Remaining`; Blink's free tier is 25 RPS; BlockRazor's is
**UNCONFIRMED**. The load is in the reads, which is one more reason to keep them
off the relay.

**4.9 What privacy does not buy.**
- The receiving builder sees the transaction, and BSC's two dominant builders
  trade on their own account (arXiv 2602.15395). Protection rests on their
  sandwich filters and reputation.
- A reorg makes the transaction public (48 Club FAQ).
- The price can still move between the quote and inclusion, so the 50 bps minimum
  still binds. Private submission removes the *adversarial* part of the slippage,
  not the market part.

**4.10 Operator checks before any authorised live test (all reads):**
- `eth_chainId` on the chosen send URL. The code checks only the read endpoint's
  chain id; see section 5.
- Confirm the URL answers from the machine that will run the bot. PancakeSwap's
  does not answer from this one.
- Plan to log the head block at send and the inclusion block, so the test
  measures the latency that section 1.4 could not find published.

---

## 5. Where a separate send endpoint plugs into `arbsim/live/evm_trade.py`

All line numbers in 5.1-5.3 refer to the **committed** code: commit `ddd3f0d`,
branch `live-ready`, in `C:\Projects\Finance\token-discovery-live`. While this
research ran, someone else was editing the working tree: +104 lines in
`evm_trade.py`, which add a `PrivateSendRpc`, plus changes to
`scripts/live_once.py` and `arbsim/live/once.py`. In the working tree the
numbers shift by about 95; for example `send_raw` moves from `1380` to `1475`.
Section 5.4 reviews that uncommitted code against these findings. This research
changed no code. `armed` stays `False` everywhere; this is a map, not a patch.

### 5.1 What the send path does today, if it were armed

- **The broadcast** is `answered = await self.rpc.send_raw(chain, raw)` at
  `evm_trade.py:1380`. That calls `evm_rpc.py:605-614`
  (`self._result(chain, "eth_sendRawTransaction", [raw_hex])`), which dispatches
  to `LiveRpc._result` at `evm_trade.py:132-152`, which calls `_post` at
  `evm_rpc.py:363-406`. `_post` uses the **same per-chain list as every read**.
- **Where it goes on BSC:** `https://bsc-dataseed.binance.org`, then
  `https://bsc-rpc.publicnode.com` (`evm_rpc.py:72-75`). Both are the public
  mempool.
- **Config does not reach the live path.** All three live scripts build
  `LiveRpc(timeout_seconds=...)` without `endpoints=`
  (`scripts/live_once.py:261`, `scripts/live_status.py:195`,
  `scripts/rehearse_live.py:507`). So `rpc.endpoints` in `config.yaml:156-160`
  does not reach them; only the simulator passes it (`arbsim/cli.py:302-306`).
- **Failover, first layer.** `LiveRpc._result` tries every endpoint and moves on
  after any error body that is not an execution answer. `_is_an_answer` returns
  `False` for every method except `eth_call` and `eth_estimateGas`
  (`evm_trade.py:103-104`). So *every* error on `eth_sendRawTransaction` re-posts
  the same bytes to the next endpoint: "nonce too low", "already known",
  "replacement transaction underpriced", or a relay's own refusal.
- **Failover, second layer.** Underneath, `_post` rotates on each of these:
  - HTTP 429 (`evm_rpc.py:376-378`)
  - HTTP 400 or above (`379-381`)
  - transport errors and **timeouts** (`383-385`; 10 s, `config.yaml:175`)
  - a body that is not JSON (`386-391`)
  - any error message containing "rate", "limit" or "too many" (`393-395`,
    `829-840`)

  48 Club's documented refusal "0 gwei (below 1gwei) gaslimit exceeded" contains
  "limit".
- **The timeout is the worst case:** the relay may already hold the transaction
  when the same bytes go to the next endpoint.
- **Therefore:** a private URL must never be added to the shared per-chain list.
  The send needs its own client whose list contains private endpoints only.

### 5.2 Plug points: reads stay on `self.rpc`, the broadcast moves to a `sender`

| # | file:line | what is there | what a separate sender needs |
|---|---|---|---|
| P1 | `evm_trade.py:1380` | `self.rpc.send_raw(chain, raw)`: the only broadcast. Swap, approval and cancel all reach it via `_broadcast` (`1272-1275`, `1336`, `1588`) and `_send_and_confirm` (`1368-1395`) | Call a sender whose URL list is private-only, with no failover to any public URL (5.1) |
| P2 | `evm_trade.py:798-811`, `813-831`, `833` | `EvmTrader` fields; the armed and fictional checks; `SEALED = ("armed", "rails", "rpc", "_sealed")` | Make `sender` a constructor field, seal it like `rpc`, and apply the same armed-needs-rails rule. Reads keep using `rpc` |
| P3 | `evm_trade.py:1450-1464` (`self.rpc.chain_id` at `1458`) | Chain id checked on the **read** endpoint only | Also check the send endpoint's `eth_chainId` (a read) before the first send |
| P4 | `evm_trade.py:1390-1392`, `1466-1510` (`self.rpc.receipt` at `1494`) | Receipt polling every `receipt_interval` (2 s, `294`) until the timeout | Keep receipts on `self.rpc`. Add the relay status poll (BlockRazor `scutum_queryTxProcessStatus`, Flashbots `/tx/`, MEV Blocker `/tx/`) and a per-chain interval of about one block |
| P5 | `evm_trade.py:1414-1418`, `1591-1601` | Fees read from the read node; on BSC this yields type-2 with `maxFeePerGas` = tip | Keep reading from `self.rpc`. Add a per-sender floor (Flashbots: tip > 0; BSC: at least 0.05 gwei, perhaps more) and optionally legacy `gasPrice` on BSC (4.7) |
| P6 | `evm_trade.py:1560-1588` | `cancel()` reads `latest` from `self.rpc` (`1573`, correct) and then broadcasts through P1 (`1588`) | Route per venue: Flashbots through Protect only; BSC through the relay and a public node (4.6) |
| P7 | `evm_trade.py:287`, `291`, `294`, `296`; `SwapPlan` default deadline at `658-659` | Chain-agnostic 120 s deadline, 120 s receipt timeout, 2 s poll, 30 s margin | Per-chain values for 0.45 s blocks (4.4) |
| P8 | `scripts/live_once.py:261`, `445`; `scripts/live_status.py:195`, `205`; `scripts/rehearse_live.py:507` | Where `LiveRpc` and the traders are built | Build the sender beside `LiveRpc`. The rehearsal needs none: the unarmed path returns at `evm_trade.py:1255-1270`, before any send |

### 5.3 Code that assumes the sending endpoint is the reading endpoint

- **A1: nonce.** `evm_trade.py:1224` reads the next nonce from the read node's
  `"pending"` (`evm_rpc.py:544-555`). The docstring (`547-550`) assumes pending
  counts "our own unmined transaction". For a privately sent transaction that is
  false. It is safe only while one transaction is in flight (4.5).
- **A2: status tool.** `scripts/live_status.py:215-220` and `nonce_gap`
  (`arbsim/live/status.py:271-273`) will show "0 waiting" while a private
  transaction is pending. `nonce_state` (`status.py:282-322`, with `absent` at
  `309`) already treats "not in this endpoint's mempool" as *wait until deadline +
  60 s* (`DEADLINE_GRACE_S`, `276`). That is safe, because the intent record
  carries the deadline (`evm_trade.py:1316-1319`). The status tool should also ask
  the relay's status call.
- **A3: halt note.** `_unknown` (`evm_trade.py:1397-1409`) tells the operator to
  "look it up by hash". A public node returns nothing for a privately pending
  transaction; only the relay's status call answers.
- **A4: multi-endpoint sends by design.** The docstring at `evm_trade.py:1373-1376`
  expects "a second endpoint answering 'already known'". That design is exactly
  the leak path once private and public URLs share a list.
- **A5: send errors.** Any exception from the send (`evm_trade.py:1381-1383`)
  becomes "doubt", then a full wait of at least 120 s, then unknown and a halt. A
  private relay's JSON-RPC error body is usually a definite refusal and could be
  classified as "not sent". Keeping "unknown" is the conservative choice for a
  supervised test.
- **A6: hash check.** The answered hash is compared with the locally computed one
  (`evm_trade.py:1303`, `1385-1387`). BlockRazor, 48 Club and Blink document a
  transaction-hash answer, so this is fine. A bundle endpoint would log a doubt,
  which is harmless.
- **A7: shared cursor.** The endpoint cursor is per chain and shared by reads and
  sends (`evm_rpc.py:327`, `evm_trade.py:127-130`). A send failure moves the read
  cursor, and a read failure moves the send cursor.
- **A8: config.** `endpoints=` replaces a chain's list for reads and sends together
  (`evm_rpc.py:317-321`). Putting a relay there would send every read to it: the
  state-override `eth_call`s and a receipt poll every 2 s.
- **A9: rehearsal view.** `OverrideRpc.__getattr__` (`arbsim/live/override.py:173-178`)
  forwards every public attribute of the wrapped client and blocks only `_`-names
  and `send_raw` (`202-205`). A sender hung off the read client as a public
  attribute (say `rpc.sender`) would give a state-overridden view a live broadcast
  path. Keep the sender a separate, sealed `EvmTrader` argument, or give it an
  underscore name, and extend `tests/test_live_override.py:114-121`.
- **A10: replacement pricing.** `build_cancel` (`evm_trade.py:1531-1558`) takes the
  chain id and fees from the read node (fine). The 12.5% bump (`304`,
  `replacement_fees` at `1641-1661`) assumes geth's 10% replacement rule at the
  node that holds the stuck transaction. A relay's rule is **UNCONFIRMED**.

Tests that fake `send_raw` on the reader object and would need a sender fake:
`tests/test_evm_trade.py:132` and `tests/test_live_post_broadcast.py:103`, `129`,
`146` (cancel at `373`).

### 5.4 The uncommitted `PrivateSendRpc` (working tree, 2026-09-29; not written by this research)

This reviews `git diff` as seen at the end of this research. Line numbers are
working-tree numbers.

**What it already gets right:**
- Sends go only to the chain's `send_endpoints`, and never to a public node
  unless the route is literally `("public",)` (`evm_trade.py:165-235`). That
  closes the leak in 5.1.
- Failover happens only among the private URLs, with the same bytes, which is
  safe (4.2).
- "already known" is treated as sent.
- The broadcast is reachable only through `send_raw`, which `OverrideRpc`
  replaces with a refusal, and `_post_to`, whose underscore name `OverrideRpc`
  refuses. So A9 holds.
- The route lives on the sealed `rpc`.
- Receipts are polled every 0.25 s on BSC (`RECEIPT_INTERVALS`), which covers
  half of P4.

**Open against the findings above:**
1. **A missing route becomes a phantom "unknown".** `send_route` raises
   `UnsafePlan` inside `send_raw` (`202`). `send_raw` is called at `1475`, inside
   `except Exception` (`1476`), *after* the intent (`1415`) and the order (`1421`)
   were written. So "no private endpoint named" does not refuse cleanly. It
   becomes a doubtful send, a full receipt wait (at least 120 s), "outcome
   unknown", and a halt, with an unresolved transaction in the audit log that was
   never sent. Check the route before signing (in `_send`, or when the trader is
   built).
2. The send endpoint's chain id is never checked (P3).
3. There is no relay-status polling, and the 120 s deadline is unchanged (P4,
   P7). Non-inclusion is still learned only at the deadline plus the margin,
   about 330 BSC blocks, although BlockRazor drops the transaction after 100.
4. `_post_to` ignores the HTTP status and has a fixed 10 s timeout. A timed-out
   first relay followed by a second relay is fine, because both are private.
5. Cancels take the same private route (P6). On Flashbots that is correct. On
   BSC, also sending the cancel publicly would be harmless and reach every
   builder.
6. The nonce still comes from the public node's `pending` (A1). That is fine
   while one transaction is in flight.
7. No per-relay gas floor or transaction type (P5, 4.7).
8. Nothing constructs it yet: `scripts/live_once.py:269` still builds `LiveRpc`.

---

## Sources

BSC
- https://www.bnbchain.org/en/blog/fermi-hard-fork-accelerates-bsc-to-0-45-second-block-times
- https://www.bnbchain.org/en/blog/bnb-good-will-alliance
- https://www.bnbchain.org/en/blog/protecting-users-from-sandwich-attacks-bnb-chain-introduces-mev-protection-with-several-wallets
- https://docs.bnbchain.org/bnb-smart-chain/validator/mev/user-guide/
- https://arxiv.org/abs/2602.15395
- https://docs.48.club/privacy-rpc, /privacy-rpc/front-run-protection, /privacy-rpc/cash-back, /privacy-rpc/0gas-membership-required, /puissant-builder/send-privatetransaction, /puissant-builder/bundle-submission-and-on-chain-status-query, /trouble-shooting, /f.a.q.
- https://docs.blockrazor.io/transaction-submission/rpc/bsc, /bsc/bsc-rpc-endpoint, /bsc/integration, /bsc/eth_sendrawtransaction, /bsc/scutum_querytxprocessstatus, /bsc/refund; https://docs.blockrazor.io/transaction-submission/block-builder/send-bundle; https://docs.blockrazor.io/get-started/use-cases/quant-trading
- https://github.com/pancakeswap/pancake-document/blob/en/trading-tools/pancakeswap-mev-guard.md and .../trading-tools-faq/mev-guard-faq.md
- https://docs.bloxroute.com/core-solutions/rpc-service/protect-rpc; https://docs.bloxroute.com/bsc/submit-transactions/bsc-private-transactions
- https://www.merkle.io/bsc-rpc; https://docs.blinklabs.xyz/blink/bnb-smart-chain-bsc/how-it-works; https://docs.blinklabs.xyz/blink/bnb-smart-chain-bsc/api-reference

Ethereum
- https://docs.flashbots.net/flashbots-protect/overview, /quick-start, /settings-guide, /cancellations, /nonce-management, /ratelimiting, /gas-fee-refunds, /additional-documentation/status-api
- https://docs.mevblocker.io/reference/api/transaction-endpoints, /how-to/transactions/send-transactions, /how-to/transactions/cancel-transaction, /how-to/transactions/trace-transaction, /reference/api/json-rpc-methods, /concepts/how-it-works, /reference/performance
- https://docs.blockrazor.io/transaction-submission/rpc/ethereum, /ethereum/endpoint; https://docs.blinklabs.xyz/blink/get-started/integration/general

L2s
- https://docs.optimism.io/op-stack/protocol/overview
- https://docs.base.org/specifications/transactions/transaction-ordering
- https://writings.flashbots.net/mev-and-the-limits-of-scaling
- https://docs.arbitrum.io/how-arbitrum-works/timeboost/timeboost-faq
- https://arxiv.org/abs/2601.19570
