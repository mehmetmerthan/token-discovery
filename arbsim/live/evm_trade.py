"""Build, sign and send a DEX swap -- and refuse to, unless armed.

This is the only module in the project that can lose money through a bug
rather than through a bad trade, so it is written to be boring.  Every
value that could be defaulted is instead required, every address is
verified against the chain before it is trusted, and the send is gated
behind a flag that nothing here can set for itself.

Five invariants, each one a way real bots have been drained or lost track
of what they held:

``amountOutMinimum`` is required and must be positive
    A swap with a zero minimum is an open invitation: a sandwicher moves
    the pool, lets our trade execute at any price at all, and moves it
    back.  There is no legitimate reason to send one, so this refuses.

Every swap carries a deadline, and every send is written down first
    A swap that sits unmined past the gap it was built for must not execute
    later, so every family's calldata carries a deadline.  The transaction's
    hash is computed from its signed bytes and recorded before the send;
    after the send nothing raises, and an outcome that cannot be learned is
    "unknown", which halts.

The approval is bounded
    "Approve infinity once and forget" is the single most common way a
    wallet is emptied months later, through a router that turned out to
    be upgradeable or simply wrong.  Approvals here cover the trade at
    hand and nothing more.

The router is verified, not trusted
    Our address table has been wrong before -- the fee table was wrong
    for 49 of 128 pools, the V3 tiers were wrong, Aerodrome's fee was
    wrong.  A wrong *router* address does not misprice a trade, it sends
    the tokens somewhere else.  So each router is asked for its
    ``factory()`` and must name the same factory as the pool it is being
    used to trade.

The transaction is simulated before it is signed
    ``eth_estimateGas`` and ``eth_call`` both run the swap against
    current state.  A revert found there costs nothing; the same revert
    found on-chain costs the gas anyway.

Nothing here decides *whether* to trade.  It is handed a plan that the
safety rails have already approved, and its job is to carry it out
exactly or refuse loudly.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

import aiohttp
from decimal import Decimal
from fractions import Fraction

from ..core.keccak import keccak256, selector
from ..exchanges.evm_rpc import (
    EvmRpcClient,
    RpcError,
    RpcReverted,
    RpcUnavailable,
    decode_address,
    decode_uint,
)
from . import journal
from .dex_quote import ROUTERS, SOLIDLY_ROUTERS, decode_amounts_out
from .safety import APPROVAL, CANCEL, SWAP, TRANSFER, LimitBreached, TradingHalted
from .wallet import Wallet

logger = logging.getLogger(__name__)

# -- transport ----------------------------------------------------------------

_EXECUTION_ANSWERS = (
    "revert",
    "out of gas",
    "gas required exceeds",
    "insufficient funds",
    "invalid opcode",
    "invalid jump",
    "stack underflow",
    "stack overflow",
)
"""Error messages in which a node ran the transaction and reports the result.

Every honest node runs the same EVM against the same state, so asking the
next endpoint about one of these only repeats the answer.
"""

_SIMULATIONS = ("eth_call", "eth_estimateGas")


def _is_an_answer(method: str, error: object) -> bool:
    """Whether an error body is the chain's word on our transaction.

    For a simulation that is an execution result (a revert, out of gas).
    Anything else -- a parse error, a pruned block, a method the endpoint
    does not serve -- is one endpoint's limitation and says nothing about
    the transaction, so the next endpoint is asked.  Reads of chain state
    (nonce, fees, receipts) cannot be refused by the chain at all, so every
    error body on them is an endpoint's.
    """
    if method not in _SIMULATIONS:
        return False
    code = error.get("code") if isinstance(error, dict) else None
    message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
    return code == 3 or any(marker in message for marker in _EXECUTION_ANSWERS)


class LiveRpc(EvmRpcClient):
    """The shared client, with the failover the write path needs.

    ``EvmRpcClient`` rotates endpoints on transport errors and rate limits,
    and reads any other JSON-RPC error body as the chain's final word.  For
    the simulator's probes that is right: "no such function" is the answer
    the transfer-tax screen is looking for, and asking a second endpoint
    would double the load on routes that are already throttled.

    For the live path it was wrong.  bsc-dataseed, the first BSC endpoint,
    refused the trader's estimate with a JSON parse error, the client
    reported it as a revert, and bsc-rpc.publicnode.com -- which accepted
    the same payload -- was never asked.  So this subclass fails over on
    every error body that is not an execution result, and leaves the shared
    client, and therefore the simulator, exactly as it was.
    """

    def _advance(self, chain: str) -> None:
        urls = self._endpoints_for(chain)
        self._cursor[chain] = (self._cursor.get(chain, 0) + 1) % len(urls)
        self.rotation_count += 1

    async def _result(self, chain: str, method: str, params: list) -> object:
        urls = self._endpoints_for(chain)
        refusals: list[str] = []
        for _ in range(len(urls)):
            body = await self._post(
                chain, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
            )
            if isinstance(body, dict) and "error" in body:
                if _is_an_answer(method, body["error"]):
                    raise RpcReverted(f"{method} failed on {chain}: {body['error']}")
                refusals.append(str(body["error"]))
            elif isinstance(body, dict) and "result" in body:
                return body["result"]
            else:
                refusals.append(f"no result: {body!r}")
            self._advance(chain)
        self.failure_count += 1
        raise RpcUnavailable(
            f"{method}: no endpoint on {chain} gave a usable answer: "
            + "; ".join(refusals)
        )

    async def call(
        self, chain: str, to: str, data: str, block_tag: str = "latest"
    ) -> str:
        """``eth_call`` with the same failover as the write path's reads."""
        return str(
            await self._result(chain, "eth_call", [{"to": to, "data": data}, block_tag])
        )


class PrivateSendRpc(LiveRpc):
    """``LiveRpc`` whose broadcasts go to private, MEV-protected endpoints.

    A swap sent to the public mempool can be sandwiched: a bot sees it, buys
    ahead of it and sells after it, taking everything the swap's minimum
    allows.  The replay of this project's recordings showed that if that
    happened to every swap the strategy's result turned from positive to
    negative.  So a signed transaction is sent only to the endpoints named in
    ``send_endpoints`` for its chain, which pass it to block builders without
    showing it to the public mempool.

    Everything else -- nonces, gas prices, simulations, receipts -- is read from
    the public endpoints exactly as before: a private endpoint is trusted to
    carry the transaction, not to describe the chain.  A chain with no private
    endpoint named is refused rather than sent publicly by default; the caller
    names ``PUBLIC_SEND`` for it explicitly if that is what it wants.
    """

    PUBLIC_SEND = "public"

    def __init__(self, *args, send_endpoints: dict[str, tuple[str, ...]] | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.send_endpoints = {k.lower(): tuple(v) for k, v in (send_endpoints or {}).items()}
        self.sent_via: list[tuple[str, str]] = []
        self.send_checked: dict[str, str] = {}

    async def check_send_route(self, chain: str, expected_chain_id: int | None) -> None:
        """Refuse, before anything is signed or recorded, a chain with no
        private endpoint, and a private endpoint that serves another chain.

        Called by ``EvmTrader`` ahead of every send: a route found missing only
        inside the broadcast was recorded as a transaction of unknown fate and
        halted the bot over something never sent.  ``eth_chainId`` is a read,
        asked once per endpoint; a relay that does not answer reads is noted and
        allowed (the signature carries the chain id, so another chain refuses it).
        """
        urls = self.send_route(chain)
        if urls == (self.PUBLIC_SEND,) or expected_chain_id is None:
            return
        for url in urls:
            if url in self.send_checked:
                continue
            try:
                body = await self._post_to(url, {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
                answer = body.get("result") if isinstance(body, dict) else None
                reported = int(str(answer), 16) if answer is not None else None
            except Exception as exc:  # noqa: BLE001 - a relay may not serve reads
                self.send_checked[url] = f"chain id not asked ({type(exc).__name__})"
                continue
            if reported is None:
                self.send_checked[url] = "chain id not answered"
                continue
            if reported != expected_chain_id:
                raise UnsafePlan(
                    f"the private endpoint {url} serves chain {reported}, not {chain} ({expected_chain_id}): "
                    "refusing to send there"
                )
            self.send_checked[url] = "chain id matches"

    def send_route(self, chain: str) -> tuple[str, ...]:
        """The endpoints a transaction on ``chain`` is sent to."""
        urls = self.send_endpoints.get(chain.lower())
        if not urls:
            raise UnsafePlan(
                f"no private endpoint is named for {chain}: refusing to broadcast to the public "
                f"mempool, where a swap can be sandwiched (name one, or '{self.PUBLIC_SEND}' "
                "to send publicly on purpose)"
            )
        return urls

    async def send_raw(self, chain: str, raw_hex: str) -> str:
        urls = self.send_route(chain)
        if urls == (self.PUBLIC_SEND,):
            self.sent_via.append((chain, self.PUBLIC_SEND))
            return await super().send_raw(chain, raw_hex)
        if not raw_hex.startswith("0x"):
            raw_hex = "0x" + raw_hex
        payload = {"jsonrpc": "2.0", "id": 1, "method": "eth_sendRawTransaction", "params": [raw_hex]}
        refusals: list[str] = []
        for url in urls:
            started = time.time()
            try:
                body = await self._post_to(url, payload)
            except Exception as exc:  # noqa: BLE001 - try the next private endpoint
                refusals.append(f"{url}: {type(exc).__name__}: {exc}")
                journal.event("relay_send", chain=chain, url=url, ok=False, seconds=round(time.time() - started, 4),
                              error=f"{type(exc).__name__}: {exc}")
                continue
            journal.event("relay_send", chain=chain, url=url, ok=isinstance(body, dict) and "result" in body,
                          seconds=round(time.time() - started, 4), answer=body)
            if isinstance(body, dict) and "result" in body:
                self.sent_via.append((chain, url))
                return str(body["result"])
            error = body.get("error") if isinstance(body, dict) else body
            message = str(error.get("message", "") if isinstance(error, dict) else error).lower()
            if "already known" in message or "known transaction" in message:
                # the same signed bytes reached it before: it is on its way
                self.sent_via.append((chain, url))
                return transaction_hash(raw_hex)
            refusals.append(f"{url}: {error}")
        raise RpcUnavailable(
            f"eth_sendRawTransaction: no private endpoint on {chain} took it: " + "; ".join(refusals)
        )

    async def _post_to(self, url: str, payload: dict) -> object:
        session = getattr(self, "_session", None)
        if session is None:
            raise RpcUnavailable("the RPC client is not open")
        async with session.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=10)) as response:
            return await response.json(content_type=None)

# -- ERC20 ------------------------------------------------------------------

SELECTOR_APPROVE = selector("approve(address,uint256)")
SELECTOR_TRANSFER = selector("transfer(address,uint256)")
SELECTOR_ALLOWANCE = selector("allowance(address,address)")
SELECTOR_BALANCE_OF = selector("balanceOf(address)")
SELECTOR_DECIMALS = selector("decimals()")
SELECTOR_FACTORY = selector("factory()")

# -- swaps ------------------------------------------------------------------

SELECTOR_SWAP_V2 = selector(
    "swapExactTokensForTokens(uint256,uint256,address[],address,uint256)"
)
SELECTOR_SWAP_SOLIDLY = selector(
    "swapExactTokensForTokens(uint256,uint256,"
    "(address,address,bool,address)[],address,uint256)"
)
SELECTOR_EXACT_INPUT_SINGLE = selector(
    "exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))"
)
"""SwapRouter02's struct, which carries no deadline.

The original SwapRouter takes a deadline inside the struct, giving a
different selector.  Sending one to the other reverts rather than
mis-executing, which is the right way round, but it is worth knowing that
the failure will look like "the router hates us" rather than "wrong ABI".
"""

SELECTOR_MULTICALL_DEADLINE = selector("multicall(uint256,bytes[])")
"""SwapRouter02's ``multicall(uint256 deadline, bytes[] data)``: its calls
run only while ``block.timestamp <= deadline``, and revert with
"Transaction too old" after.  It is how a no-deadline swap gets one."""

SELECTOR_EXACT_INPUT_SINGLE_DEADLINE = selector(
    "exactInputSingle((address,address,uint24,address,uint256,uint256,uint256,uint160))"
)
"""The original v3-periphery SwapRouter's struct, deadline as its fifth member."""

ROUTER02 = "router02"
"""SwapRouter02 and PancakeSwap's SmartRouter: the struct has no deadline, so
the swap is wrapped in ``multicall(deadline, [swap])``."""

PERIPHERY = "periphery"
"""The original SwapRouter: the deadline is a member of the struct."""

V3_SWAP_ROUTERS: dict[tuple[str, str], str] = {
    ("ethereum", "uniswap"): "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
    ("arbitrum", "uniswap"): "0x68b3465833fb72A70ecDF485E0e4C7bD8665Fc45",
    ("base", "uniswap"): "0x2626664c2603336E57B271c5C0b26F421741e481",
    ("bsc", "pancakeswap"): "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4",
    ("bsc", "uniswap"): "0xB971eF87ede563556b2ED4b1C0b0019111Dd85d2",
    ("base", "pancakeswap"): "0x1b81D678ffb9C0263b24A97847620C99d213eB14",
}
"""Addresses are a starting point, never an authority.

Every one of these is checked against the pool's own factory before a
trade, because a table in this repository has been wrong three times and
this is the table where being wrong sends tokens to a stranger.
"""

V3_ROUTER_ABI: dict[str, str] = {
    "0x68b3465833fb72a70ecdf485e0e4c7bd8665fc45": ROUTER02,
    "0x2626664c2603336e57b271c5c0b26f421741e481": ROUTER02,
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": ROUTER02,
    "0xb971ef87ede563556b2ed4b1c0b0019111dd85d2": ROUTER02,
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14": PERIPHERY,
}
"""Which swap ABI each V3 router speaks, by address.

A matching ``factory()`` proves a router belongs to the pool's deployment,
not which struct it takes: the table sent the no-deadline struct to Base's
PancakeSwap router, which expects the deadline inside it.  Each entry was
asked on 2026-09-24, with ``eth_call`` only.  BSC's SmartRouter runs this
module's own POP calldata, ``multicall(deadline, [exactInputSingle])``,
under a state override: 25,000 POP for 46.898614 USDT, equal to the bare
call, 162,573 gas; with a deadline a minute past it reverts "Transaction
too old".  Uniswap's SwapRouter02 on Ethereum, Arbitrum and Base answers an
expired multicall the same way, and a live one by running the swap inside
it.  Base's PancakeSwap router 0x1b81D678 names PancakeSwap's V3 factory,
reverts the deadline struct "Transaction too old" when expired and runs it
when not, and has neither the no-deadline struct nor ``multicall(uint256,
bytes[])``: both revert without a reason.  A router missing here is refused
rather than guessed at.

Uniswap's SwapRouter02 on BSC, 0xB971eF87, asked on 2026-10-02 with
``eth_call`` only: ``factory()`` 0xdb1d1001...61f7, the factory of the SUP
pool and of every Uniswap V3 pool in the multi-route universe; ``WETH9()``
WBNB; ``multicall(uint256, bytes[])`` reverts "Transaction too old" with a
deadline a minute past and runs with one ahead -- the ROUTER02 format.
"""

CHAIN_IDS: dict[str, int] = {
    "ethereum": 1,
    "optimism": 10,
    "bsc": 56,
    "polygon": 137,
    "base": 8453,
    "arbitrum": 42161,
    "avalanche": 43114,
}
"""EIP-155 chain ids, which never change.  The node's answer must match: an
endpoint that serves another chain -- a testnet, a misconfigured list --
would have the transaction signed for that chain and valid there."""

GWEI = 10**9

DEFAULT_MAX_GAS_PRICE_WEI: dict[str, int] = {
    "bsc": 5 * GWEI,
    "base": 1 * GWEI,
    "arbitrum": 1 * GWEI,
    "optimism": 1 * GWEI,
    "ethereum": 20 * GWEI,
    "polygon": 500 * GWEI,
    "avalanche": 100 * GWEI,
}
"""The gas ceiling each chain gets unless the caller sets one.

A spike guard, not a profitability check: the decision prices the gas it
expects, and this bounds what a spike can add before anyone looks.  At
200,000 gas each is well under a dollar -- 5 gwei on BSC at $700 a BNB is
$0.70 -- except Ethereum, where 20 gwei is about $14 and routes rarely clear
their costs anyway.  BSC's own price in the review was 0.05 gwei.  A chain
with no ceiling here is refused until one is set: an unbounded price was
the default, and a spike could cost more than the whole trade."""

MAX_SLIPPAGE_BPS = 100.0
"""Ceiling on how far below the quote a fill may land before we refuse.

Not a target -- the caller passes the slippage it wants and this bounds
it.  A wide tolerance on a thin pool is indistinguishable from consenting
to be sandwiched.
"""

DEADLINE_SECONDS = 120
"""Short on purpose.  A long deadline lets a transaction sit in the
mempool until the gap it was built for has gone, then execute anyway."""

DEADLINE_SECONDS_BY_CHAIN: dict[str, int] = {
    "bsc": 20,
    "arbitrum": 30,
    "base": 30,
    "optimism": 30,
    "avalanche": 30,
    "ethereum": 120,
}
"""The swap deadline per chain.  120 s was set for 3-second blocks; BSC now
makes a block every 0.45 s, so 120 s is about 270 blocks in which a swap
could still land on a market that has long moved, and a private relay drops
an unincluded transaction after about 100 blocks anyway (BlockRazor).  20 s is
about 44 BSC blocks.  A chain not listed keeps ``DEADLINE_SECONDS``."""

DEADLINE_MARGINS: dict[str, float] = {"bsc": 10.0, "arbitrum": 10.0, "base": 15.0, "optimism": 15.0}


def deadline_seconds_for(chain: str) -> int:
    return DEADLINE_SECONDS_BY_CHAIN.get(chain.lower(), DEADLINE_SECONDS)


def deadline_margin_for(chain: str) -> float:
    return DEADLINE_MARGINS.get(chain.lower(), DEADLINE_MARGIN)


MIN_RECEIPT_WAIT = 10.0
"""The shortest wait for a sent transaction's receipt, whatever its deadline."""

BSC_MIN_GAS_PRICE_WEI = 50_000_000
"""0.05 gwei: the floor BSC's private relays accept (BlockRazor documents it)."""

RECEIPT_TIMEOUT = 120.0
"""Seconds a sent transaction is waited for before its outcome is unknown."""

RECEIPT_INTERVAL = 2.0

RECEIPT_INTERVALS: dict[str, float] = {
    "bsc": 0.25,
    "arbitrum": 0.25,
    "base": 0.5,
    "optimism": 0.5,
    "avalanche": 0.5,
    "ethereum": 1.0,
}
"""How often a sent transaction's receipt is asked for, by chain: about half a
block.  The hedge goes out only once the swap is known to be mined, so a 2 s
poll on a chain with 0.45 s blocks left the exchange order a second or more
behind the swap -- the part of the cycle the measurements showed costs the most.
A chain not listed keeps ``RECEIPT_INTERVAL``."""


def receipt_interval_for(chain: str) -> float:
    return RECEIPT_INTERVALS.get(chain.lower(), RECEIPT_INTERVAL)

DEADLINE_MARGIN = 30.0
"""How long past a swap's own deadline its receipt is still looked for.

A swap mined after its deadline reverts, so a receipt either arrives by
then or the swap can no longer have succeeded -- unless it did and every
receipt read failed, which is why the end of the wait is "unknown", not
"failed".  The margin covers blocks produced while the deadline passed."""

REPLACEMENT_BUMP = Fraction(9, 8)
"""What a replacement pays over the transaction it replaces.

A node keeps the transaction it holds unless the new one pays more on every
price it names -- geth refuses less than a 10% rise on the fee cap and on
the tip, and an equal price outright -- so each is raised by 12.5%, and by
at least one wei."""

CANCEL_GAS = 21_000
"""A plain transfer's gas: the whole of what a cancel does."""

FEE_FIELDS = ("type", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas")

TRANSFER_TOPIC = "0x" + keccak256(b"Transfer(address,address,uint256)").hex()

DELIVERY_READS = 3
"""Attempts at the balance across the swap's block.  An endpoint a block
behind answers "header not found" for a block it has not imported yet."""

DELIVERY_READ_DELAY = 1.0

NOTIONAL_TOLERANCE = 0.05
"""How far a caller's notional may sit from the one derived from the plan.

The two are computed differently -- the caller's from its decision, ours
from the plan's amounts and the pool's answer -- so a small difference is
price movement.  Five percent is far wider than any gap this project has
traded and far narrower than a decimals or price bug, which is off by
factors of ten or more."""


class NotArmed(RuntimeError):
    """A send was attempted without arming. The default, and the point."""


class UnsafePlan(ValueError):
    """The plan violates an invariant and will not be built or sent."""


class SwapFailed(RuntimeError):
    """The chain ran the swap and it did not succeed."""


def _clean(address: str) -> str:
    body = address.lower().removeprefix("0x")
    if len(body) != 40:
        raise UnsafePlan(f"not an address: {address!r}")
    return body


def _word(value: int) -> str:
    if value < 0:
        raise UnsafePlan(f"negative value in calldata: {value}")
    return f"{value:064x}"


def encode_approve(spender: str, amount: int) -> str:
    return SELECTOR_APPROVE + _clean(spender).rjust(64, "0") + _word(amount)


def encode_transfer(to: str, amount: int) -> str:
    """ERC-20 ``transfer(to, amount)``: a deposit of our own tokens."""
    return SELECTOR_TRANSFER + _clean(to).rjust(64, "0") + _word(amount)


def encode_allowance(owner: str, spender: str) -> str:
    return (
        SELECTOR_ALLOWANCE
        + _clean(owner).rjust(64, "0")
        + _clean(spender).rjust(64, "0")
    )


def encode_balance_of(owner: str) -> str:
    return SELECTOR_BALANCE_OF + _clean(owner).rjust(64, "0")


def encode_swap_v2(
    amount_in: int, min_out: int, path: list[str], recipient: str, deadline: int
) -> str:
    """``swapExactTokensForTokens`` for a constant-product router."""
    if len(path) < 2:
        raise UnsafePlan("a swap path needs at least two tokens")
    words = [
        _word(amount_in),
        _word(min_out),
        _word(0xA0),  # five head words before the array tail
        _clean(recipient).rjust(64, "0"),
        _word(deadline),
        _word(len(path)),
    ]
    words.extend(_clean(token).rjust(64, "0") for token in path)
    return SELECTOR_SWAP_V2 + "".join(words)


def encode_swap_solidly(
    amount_in: int,
    min_out: int,
    token_in: str,
    token_out: str,
    stable: bool,
    factory: str,
    recipient: str,
    deadline: int,
) -> str:
    """Solidly's variant, whose path is ``Route[]`` rather than ``address[]``.

    A Solidly route names the factory that deployed the pool, so the same
    pair can exist twice with different fees and the caller says which one
    it meant.  Passing a plain address array to this router does not pick
    a sensible default; it reverts.
    """
    words = [
        _word(amount_in),
        _word(min_out),
        _word(0xA0),
        _clean(recipient).rjust(64, "0"),
        _word(deadline),
        _word(1),  # one hop
        _clean(token_in).rjust(64, "0"),
        _clean(token_out).rjust(64, "0"),
        _word(1 if stable else 0),
        _clean(factory).rjust(64, "0"),
    ]
    return SELECTOR_SWAP_SOLIDLY + "".join(words)


def encode_exact_input_single(
    token_in: str,
    token_out: str,
    fee_pips: int,
    recipient: str,
    amount_in: int,
    min_out: int,
) -> str:
    """SwapRouter02's ``exactInputSingle``.

    The struct is entirely fixed-size, so it encodes inline with no offset
    word.  ``sqrtPriceLimitX96`` is zero, meaning no price limit: the
    protection comes from ``min_out``, which is checked against the actual
    output rather than against a price the pool could be walked past.
    """
    if not 0 < fee_pips <= 1_000_000:
        raise UnsafePlan(f"implausible fee tier: {fee_pips}")
    words = [
        _clean(token_in).rjust(64, "0"),
        _clean(token_out).rjust(64, "0"),
        _word(fee_pips),
        _clean(recipient).rjust(64, "0"),
        _word(amount_in),
        _word(min_out),
        _word(0),  # sqrtPriceLimitX96: unlimited, bounded by min_out instead
    ]
    return SELECTOR_EXACT_INPUT_SINGLE + "".join(words)


def encode_exact_input_single_deadline(
    token_in: str,
    token_out: str,
    fee_pips: int,
    recipient: str,
    deadline: int,
    amount_in: int,
    min_out: int,
) -> str:
    """The original SwapRouter's ``exactInputSingle``, deadline in the struct.

    Eight fixed-size members, inline like SwapRouter02's seven: tokenIn,
    tokenOut, fee, recipient, deadline, amountIn, amountOutMinimum,
    sqrtPriceLimitX96.
    """
    if not 0 < fee_pips <= 1_000_000:
        raise UnsafePlan(f"implausible fee tier: {fee_pips}")
    if deadline <= 0:
        raise UnsafePlan("a swap needs a deadline")
    words = [
        _clean(token_in).rjust(64, "0"),
        _clean(token_out).rjust(64, "0"),
        _word(fee_pips),
        _clean(recipient).rjust(64, "0"),
        _word(deadline),
        _word(amount_in),
        _word(min_out),
        _word(0),
    ]
    return SELECTOR_EXACT_INPUT_SINGLE_DEADLINE + "".join(words)


def encode_multicall(deadline: int, calls: list[str]) -> str:
    """``multicall(uint256 deadline, bytes[] data)``: the calls, only in time.

    ``bytes[]`` is dynamic twice over: a head word pointing at the array,
    its length, one offset per element counted from just after the length,
    then each element as its byte length and its bytes padded to a word.
    """
    if deadline <= 0:
        raise UnsafePlan("a multicall needs a deadline")
    if not calls:
        raise UnsafePlan("a multicall needs something to call")
    payloads = [bytes.fromhex(call.removeprefix("0x")) for call in calls]
    offsets: list[str] = []
    tails: list[str] = []
    position = 32 * len(payloads)
    for payload in payloads:
        padded = (len(payload) + 31) // 32 * 32
        offsets.append(_word(position))
        tails.append(_word(len(payload)) + payload.hex().ljust(padded * 2, "0"))
        position += 32 + padded
    return (
        SELECTOR_MULTICALL_DEADLINE
        + _word(deadline)
        + _word(0x40)
        + _word(len(payloads))
        + "".join(offsets)
        + "".join(tails)
    )


def decode_multicall_results(raw: str) -> list[str]:
    """Each call's return data, as hex, from a multicall's ``bytes[]``.

    Every offset and length is checked against the data actually returned:
    a short or malformed answer raises rather than being read past its end.
    """
    body = raw[2:] if raw.startswith("0x") else raw
    data = bytes.fromhex(body)

    def word(offset: int) -> int:
        if offset < 0 or offset + 32 > len(data):
            raise ValueError(f"multicall return too short at byte {offset}: {raw[:80]!r}")
        return int.from_bytes(data[offset : offset + 32], "big")

    head = word(0)
    count = word(head)
    start = head + 32
    if count > (len(data) - start) // 32:
        raise ValueError(f"multicall return claims {count} results in {len(data)} bytes")
    results = []
    for index in range(count):
        element = start + word(start + 32 * index)
        length = word(element)
        end = element + 32 + length
        if end > len(data):
            raise ValueError(f"multicall result {index} runs past the end of the return")
        results.append(data[element + 32 : end].hex())
    return results


def decode_multicall(data: str) -> tuple[int, list[str]]:
    """The deadline and the calls inside ``multicall(uint256, bytes[])`` calldata.

    For checking what was built, not for anything sent: the rehearsal reads
    its own calldata back through this to prove it says what was meant.
    """
    if not data.startswith(SELECTOR_MULTICALL_DEADLINE):
        raise ValueError(f"not multicall(uint256,bytes[]) calldata: {data[:10]}")
    args = bytes.fromhex(data[len(SELECTOR_MULTICALL_DEADLINE):])
    if len(args) < 64:
        raise ValueError("multicall calldata too short")
    deadline = int.from_bytes(args[:32], "big")
    offset = int.from_bytes(args[32:64], "big")
    if offset > len(args):
        raise ValueError("multicall calldata points past its end")
    # The array has the shape of a returned bytes[]; give it the one head
    # word a return value carries and read it the same way.
    calls = decode_multicall_results(_word(0x20) + args[offset:].hex())
    return deadline, ["0x" + call for call in calls]


def v3_router_abi(chain: str, dex: str) -> str:
    """Which struct this venue's V3 router takes, or a refusal to guess."""
    router = V3_SWAP_ROUTERS.get((chain.lower(), dex.lower()))
    if router is None:
        raise UnsafePlan(f"no swap router known for {dex} on {chain}; refusing to guess one")
    abi = V3_ROUTER_ABI.get(router.lower())
    if abi is None:
        raise UnsafePlan(
            f"router {router} on {chain} has no verified swap ABI; refusing to "
            "guess which struct it takes"
        )
    return abi


def transaction_hash(raw_hex: str) -> str:
    """The hash a signed transaction is known by: keccak-256 of its bytes.

    Those bytes are exactly what is broadcast -- for a typed transaction the
    type byte followed by its RLP payload -- so the hash is known before the
    send, and the send's own answer is a claim to check, not the source.
    """
    body = raw_hex[2:] if raw_hex.startswith("0x") else raw_hex
    return "0x" + keccak256(bytes.fromhex(body)).hex()


@dataclass
class SwapPlan:
    """A fully specified swap, validated on construction.

    Every field is required.  The temptation in a module like this is to
    default the awkward ones -- a zero minimum, an open-ended deadline, a
    recipient that defaults to the sender -- and each of those defaults is
    a way to lose the trade or the tokens.
    """

    chain: str
    dex: str
    kind: str
    token_in: str
    token_out: str
    amount_in_raw: int
    min_out_raw: int
    recipient: str
    quoted_out_raw: int
    fee_bps: float | None = None
    stable: bool | None = None
    pool_factory: str = ""
    deadline: int = 0
    quote_token: str = ""
    """The side of the swap priced in dollars: ``token_in`` when the swap
    buys the traded token, ``token_out`` when it sells it.  The trade's
    notional and its P&L are both measured on this side."""
    quote_usd: float = 0.0
    """Dollars per whole ``quote_token``: 1.0 for a USD stablecoin, a fresh
    price for anything else.  Required whenever ``quote_token`` is set."""

    def __post_init__(self) -> None:
        if self.amount_in_raw <= 0:
            raise UnsafePlan("amount_in must be positive")
        if self.min_out_raw <= 0:
            raise UnsafePlan(
                "min_out must be positive: a zero minimum accepts any price "
                "at all, which is what a sandwich attack needs"
            )
        if self.quoted_out_raw <= 0:
            raise UnsafePlan("a plan needs the quote it was built from")
        if self.min_out_raw > self.quoted_out_raw:
            raise UnsafePlan("min_out above the quote can never fill")
        slipped = (1.0 - self.min_out_raw / self.quoted_out_raw) * 10_000.0
        # A tolerance of exactly the ceiling is allowed. Without the epsilon
        # the division lands on 100.00000000000009 and a caller asking for
        # precisely the documented maximum is refused for a rounding error.
        if slipped > MAX_SLIPPAGE_BPS + 1e-6:
            raise UnsafePlan(
                f"slippage tolerance {slipped:.0f} bps exceeds the "
                f"{MAX_SLIPPAGE_BPS:.0f} bps ceiling"
            )
        if self.kind == "v3" and self.fee_bps is None:
            raise UnsafePlan("a concentrated swap needs its pool's fee tier")
        if self.kind == "solidly" and (self.stable is None or not self.pool_factory):
            raise UnsafePlan("a Solidly swap needs its pool's flavour and factory")
        if _clean(self.token_in) == _clean(self.token_out):
            raise UnsafePlan("a swap needs two different tokens")
        if self.quote_token:
            if _clean(self.quote_token) not in (_clean(self.token_in), _clean(self.token_out)):
                raise UnsafePlan(
                    f"quote token {self.quote_token} is neither side of the swap"
                )
            if not self.quote_usd > 0:
                raise UnsafePlan("a quote token needs its dollar price")
        if not self.deadline:
            self.deadline = int(time.time()) + deadline_seconds_for(self.chain)

    @property
    def slippage_bps(self) -> float:
        return (1.0 - self.min_out_raw / self.quoted_out_raw) * 10_000.0

    @property
    def buys_base(self) -> bool:
        """True when the swap spends the quote token to buy the traded one."""
        if not self.quote_token:
            raise UnsafePlan("the plan does not say which side is the quote")
        return _clean(self.quote_token) == _clean(self.token_in)

    @property
    def base_token(self) -> str:
        """The traded token: whichever side is not the quote."""
        return self.token_out if self.buys_base else self.token_in

    def calldata(self) -> str:
        """What the router is sent, deadline included on every family.

        A V3 swap used to go out as SwapRouter02's bare ``exactInputSingle``,
        which has no deadline: a transaction that sat unmined past the gap it
        was built for stayed valid until it was mined or replaced.  On a
        router whose struct has no deadline the swap is now the one call of
        ``multicall(deadline, [swap])``; on the original SwapRouter the
        deadline is a member of the struct itself.
        """
        if self.kind == "v3":
            fee_pips = int(round((self.fee_bps or 0.0) * 100.0))
            if v3_router_abi(self.chain, self.dex) == PERIPHERY:
                return encode_exact_input_single_deadline(
                    self.token_in,
                    self.token_out,
                    fee_pips,
                    self.recipient,
                    self.deadline,
                    self.amount_in_raw,
                    self.min_out_raw,
                )
            swap = encode_exact_input_single(
                self.token_in,
                self.token_out,
                fee_pips,
                self.recipient,
                self.amount_in_raw,
                self.min_out_raw,
            )
            return encode_multicall(self.deadline, [swap])
        if self.kind == "solidly":
            return encode_swap_solidly(
                self.amount_in_raw,
                self.min_out_raw,
                self.token_in,
                self.token_out,
                bool(self.stable),
                self.pool_factory,
                self.recipient,
                self.deadline,
            )
        return encode_swap_v2(
            self.amount_in_raw,
            self.min_out_raw,
            [self.token_in, self.token_out],
            self.recipient,
            self.deadline,
        )


def router_for_swap(chain: str, dex: str, kind: str) -> str | None:
    """The contract that executes this family's swaps on this venue."""
    if kind == "v3":
        return V3_SWAP_ROUTERS.get((chain.lower(), dex.lower()))
    if kind == "solidly":
        return SOLIDLY_ROUTERS.get(chain.lower())
    return ROUTERS.get((chain.lower(), dex.lower()))


@dataclass
class SwapResult:
    """What actually happened, as the chain reports it."""

    tx_hash: str = ""
    sent: bool = False
    """A broadcast was attempted.  Not proof it arrived: see ``unknown``."""
    mined: bool = False
    succeeded: bool = False
    unknown: bool = False
    """Sent, and what became of it is not known: the send gave no clear
    answer and no receipt came, or the receipt never came in time.  It may
    still be mined.  The rails are halted whenever this is set."""
    gas_used: int = 0
    effective_gas_price: int = 0
    block_number: int = 0
    nonce: int | None = None
    fees: dict = field(default_factory=dict)
    """The price fields it was signed with: what a replacement must outbid."""
    reason: str = ""
    simulated_out_raw: int = 0
    """What ``eth_call`` said the swap would return, just before signing."""
    delivered_out_raw: int | None = None
    """What the swap actually put in the wallet, measured after it was
    mined.  ``None`` when it could not be measured, which is not zero."""
    delivery_source: str = ""
    """How ``delivered_out_raw`` was measured, or why it could not be."""
    extra_gas_wei: int = 0
    """Gas spent on this plan's behalf by other transactions: an approval
    mined before the swap.  Part of the cycle's cost whatever happens next."""
    rehearsed: list[dict] = field(default_factory=list)
    """Every transaction built, estimated and signed but not sent because the
    trader is unarmed, in the order it would have gone out: the approval,
    then the swap.  Each is described by its fields and its hash, never by
    its signed bytes -- a signed transaction in a log is one anybody holding
    the log can broadcast."""
    receipt: dict = field(default_factory=dict, repr=False)

    @property
    def gas_cost_wei(self) -> int:
        return self.gas_used * self.effective_gas_price

    @property
    def total_gas_wei(self) -> int:
        return self.gas_cost_wei + self.extra_gas_wei


@dataclass(slots=True)
class EvmTrader:
    """Executes a validated plan, and refuses to unless armed.

    ``armed`` is passed in rather than read from anywhere so that arming
    is always a decision made outside this object and visible at the call
    site.  Unarmed, every step runs except the broadcast -- the same
    encoding, the same simulation, the same signing -- because a rehearsal
    that skips the hard parts proves nothing about them.

    Slots, like ``KuCoinTrader``: with a ``__dict__``, ``vars(trader)``
    wrote ``armed``, ``rails`` or ``rpc`` straight past the seal below.
    """

    rpc: object
    wallet: Wallet
    rails: object | None = None
    armed: bool = False
    max_gas_price_wei: int | None = None
    """Refuse above this; ``None`` takes the chain's own default from
    ``DEFAULT_MAX_GAS_PRICE_WEI``.  It cannot be switched off: zero used to
    disable it, and was the default."""
    receipt_timeout: float = RECEIPT_TIMEOUT
    receipt_interval: float | None = None
    """Seconds between receipt reads; ``None`` takes the chain's own
    (``RECEIPT_INTERVALS``)."""
    deadline_margin: float | None = None
    """Seconds past a swap's deadline its receipt is still looked for; ``None``
    takes the chain's own (``DEADLINE_MARGINS``)."""
    _verified_routers: dict[tuple[str, str, str, str], str] = field(default_factory=dict)
    _decimals: dict[tuple[str, str], int] = field(default_factory=dict)
    _sealed: bool = field(default=False, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.armed and self.rails is None:
            raise UnsafePlan(
                "an armed trader needs the safety rails: without them no cap, "
                "kill switch or record stands between a bug and a broadcast"
            )
        if self.armed and getattr(self.rpc, "fictional", False):
            # A state override shows the chain as it is not: balances and
            # allowances a rehearsal made up. A trader deciding on that view
            # must never be one that can send.
            raise UnsafePlan("an armed trader cannot run on a state-overridden view of the chain")
        # From here on ``armed`` is fixed. It was a plain attribute that any
        # holder of the object could flip, including between the awaits
        # inside ``_send``; a decision made at construction should not be
        # revisable by accident afterwards. The rails and the RPC are fixed
        # with it, because the two checks above are made on them: rails
        # swapped for None, or a state-overridden view put in after the
        # check, would undo both without touching ``armed``.
        object.__setattr__(self, "_sealed", True)

    SEALED = ("armed", "rails", "rpc", "_sealed")

    def __setattr__(self, name: str, value: object) -> None:
        if name in EvmTrader.SEALED and getattr(self, "_sealed", False):
            raise AttributeError(f"{name} is decided at construction and cannot be changed")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if name in EvmTrader.SEALED:
            raise AttributeError(f"{name} is decided at construction and cannot be removed")
        object.__delattr__(self, name)

    # -- verification -------------------------------------------------------

    async def verified_router(self, plan: SwapPlan) -> str:
        """The router for this plan, proven to match the pool's factory.

        A mispriced trade loses basis points.  A wrong router address
        loses the whole notional, because the tokens are approved to it
        and then sent through it.  So the address is not trusted on the
        strength of being in our table: it is asked which factory it
        belongs to, and that must be the factory that made the pool.

        A plan that does not name its pool's factory is refused: without it
        there is nothing to verify against, and the table's address used to
        be accepted unchecked whenever the pool's own ``factory()`` read had
        failed.  The verification is remembered per factory, not per venue,
        so a pool from another deployment is checked on its own.
        """
        if not plan.pool_factory:
            raise UnsafePlan(
                f"the plan does not name its pool's factory, so the {plan.dex} router on "
                f"{plan.chain} cannot be verified: refusing to send tokens through it"
            )
        key = (plan.chain.lower(), plan.dex.lower(), plan.kind, plan.pool_factory.lower())
        cached = self._verified_routers.get(key)
        if cached:
            return cached

        router = router_for_swap(plan.chain, plan.dex, plan.kind)
        if router is None:
            raise UnsafePlan(
                f"no swap router known for {plan.dex} on {plan.chain}; "
                "refusing to guess one"
            )
        try:
            raw = await self.rpc.call(plan.chain, router, SELECTOR_FACTORY)
            claimed = decode_address(raw)
        except (RpcError, ValueError) as exc:
            raise UnsafePlan(
                f"could not verify router {router} on {plan.chain}: {exc}"
            ) from exc
        if claimed.lower() != plan.pool_factory.lower():
            raise UnsafePlan(
                f"router {router} belongs to factory {claimed}, but the "
                f"pool was made by {plan.pool_factory}: refusing to send "
                "tokens through a router from a different deployment"
            )
        self._verified_routers[key] = router
        return router

    # -- ERC20 --------------------------------------------------------------

    async def allowance(self, chain: str, token: str, spender: str) -> int:
        raw = await self.rpc.call(
            chain, token, encode_allowance(self.wallet.address, spender)
        )
        return decode_uint(raw)

    async def balance(self, chain: str, token: str, block_tag: str = "latest") -> int:
        raw = await self.rpc.call(
            chain, token, encode_balance_of(self.wallet.address), block_tag
        )
        return decode_uint(raw)

    async def measure_delivery(self, plan: SwapPlan, result: SwapResult) -> None:
        """Set what the mined swap put in the wallet, as the chain holds it.

        The simulation is what the pool would have paid a moment before
        signing; the pool can move before the block, and a token can take a
        cut in transfer that no router's minimum sees.  So the wallet's
        ``token_out`` balance is read at the swap's block and the one
        before it: pinned to those two blocks, the difference is what that
        block delivered, whatever "latest" a lagging endpoint serves.
        Failing that, the receipt's own Transfer events to the wallet.
        Never raises -- the swap is already mined -- and an amount that
        cannot be measured is left ``None``, never guessed.
        """
        problem = "the receipt names no block"
        block = result.block_number
        if block > 0:
            for attempt in range(DELIVERY_READS):
                if attempt:
                    await asyncio.sleep(DELIVERY_READ_DELAY)
                try:
                    before = await self.balance(plan.chain, plan.token_out, hex(block - 1))
                    after = await self.balance(plan.chain, plan.token_out, hex(block))
                except (RpcError, ValueError) as exc:
                    problem = f"balance across block {block} unreadable: {exc}"
                    continue
                result.delivered_out_raw = after - before
                result.delivery_source = f"balance across block {block}"
                return
        try:
            logged = transfers_to(result.receipt, plan.token_out, self.wallet.address)
        except (TypeError, ValueError) as exc:
            logged = None
            problem += f"; Transfer events unreadable: {exc}"
        if logged is not None:
            result.delivered_out_raw = logged
            result.delivery_source = f"Transfer events in the receipt ({problem})"
            return
        result.delivered_out_raw = None
        result.delivery_source = f"not measured: {problem}; the receipt carries no logs"
        logger.error("swap %s delivery %s", result.tx_hash, result.delivery_source)

    async def decimals(self, chain: str, token: str) -> int:
        """A token's decimals, asked of the token and remembered.

        Never defaulted to 18: a 6- or 8-decimal token read as 18 is off by
        a factor of 10^10 or more, and nothing downstream would complain.
        """
        key = (chain.lower(), _clean(token))
        known = self._decimals.get(key)
        if known is not None:
            return known
        value = decode_uint(await self.rpc.call(chain, token, SELECTOR_DECIMALS))
        if not 0 <= value <= 36:
            raise UnsafePlan(f"implausible decimals {value} for {token}")
        self._decimals[key] = value
        return value

    async def ensure_approval(
        self, plan: SwapPlan, router: str, *, headroom: float = 1.0
    ) -> SwapResult | None:
        """Approve exactly this trade if the existing allowance is short.

        ``headroom`` of 1.0 approves the trade and nothing else.  Raising
        it trades safety for fewer approvals; it is capped because an
        unbounded approval outlives every other guard in this file -- it
        is still there months after the bot is switched off.
        """
        if headroom < 1.0 or headroom > 10.0:
            raise UnsafePlan("approval headroom must be between 1x and 10x")
        existing = await self.allowance(plan.chain, plan.token_in, router)
        if existing >= plan.amount_in_raw:
            return None
        # Exact: the raw amount times a float went through a double, which
        # holds 53 bits -- an 18-decimal amount of a cheap token has 75 --
        # and could round the approval below the very swap it was for.
        amount = max(plan.amount_in_raw, int(plan.amount_in_raw * Fraction(str(headroom))))
        logger.info(
            "approving %s of %s to %s on %s",
            amount,
            plan.token_in,
            router,
            plan.chain,
        )
        return await self._send(
            plan.chain,
            to=plan.token_in,
            data=encode_approve(router, amount),
            label="approve",
            notional_usd=0.0,
        )

    async def transfer_token(
        self, chain: str, token: str, to: str, amount_raw: int, notional_usd: float
    ) -> SwapResult:
        """Send ``amount_raw`` of our own ``token`` to ``to``: the deposit leg
        of a rotation, to an address KuCoin gave for this currency and chain.

        Built, estimated, signed and broadcast exactly as a swap is -- the
        hash on the audit log before anything leaves, the private relay,
        the receipt -- and booked by the rails as a transfer, capped on its
        own.  The estimate runs the transfer against the chain first, so a
        balance too small is refused before anything is signed."""
        if amount_raw <= 0:
            raise UnsafePlan(f"a transfer of {amount_raw} is not a transfer")
        _clean(to), _clean(token)  # each raises on anything but an address
        return await self._send(chain, to=token, data=encode_transfer(to, amount_raw), label="deposit",
                                notional_usd=notional_usd, kind=TRANSFER)

    # -- the swap -----------------------------------------------------------

    async def simulate(self, plan: SwapPlan, router: str) -> int:
        """Run the swap against current state and return its output.

        Called before signing.  A revert here is free; the same revert
        mined costs the gas and tells us the same thing.

        The two router families return different shapes.  A V3 router
        returns ``amountOut`` as a single word.  A constant-product or
        Solidly router returns ``uint256[] amounts``, whose first word is
        the ABI offset (32): reading that as the output refused every V2
        swap as "below the minimum".  The array is decoded with its length
        checked, and the output is its last element.  A V3 swap wrapped in
        ``multicall`` comes back as ``bytes[]``, one result per call, and
        the output is the first word of its only result.
        """
        transaction = {
            "from": self.wallet.address,
            "to": router,
            "data": plan.calldata(),
            "value": "0x0",
        }
        raw = await self.rpc.call_from(plan.chain, transaction)
        if plan.kind in ("v2", "solidly"):
            return decode_amounts_out(raw, expected=2)[-1]
        if v3_router_abi(plan.chain, plan.dex) == ROUTER02:
            results = decode_multicall_results(raw)
            if len(results) != 1:
                raise ValueError(f"a one-call multicall returned {len(results)} results")
            return decode_uint("0x" + results[0])
        return decode_uint(raw)

    async def plan_notional_usd(self, plan: SwapPlan, simulated_out_raw: int) -> float:
        """The swap's dollar size, from its own amounts and the pool's answer.

        The quote side is priced in dollars by the plan: when the swap spends
        the quote token its notional is the input, exactly; when it sells
        for the quote token it is what the pool just said it would pay.
        Neither is a figure the caller computed, which is the point -- the
        caps used to bind on whatever number the caller passed in.
        """
        if not plan.quote_token or not plan.quote_usd > 0:
            raise UnsafePlan(
                "the plan does not say which side is the quote and what it is "
                "worth, so the trade cannot be valued against the caps"
            )
        decimals = await self.decimals(plan.chain, plan.quote_token)
        quote_raw = plan.amount_in_raw if plan.buys_base else simulated_out_raw
        return float(Decimal(quote_raw).scaleb(-decimals)) * plan.quote_usd

    @staticmethod
    def _agrees_with_caller(derived: float, notional_usd: float | None) -> None:
        """Refuse when the caller's notional and the plan's own disagree."""
        if notional_usd is None:
            return
        scale = max(abs(derived), abs(notional_usd), 1e-9)
        if abs(derived - notional_usd) / scale > NOTIONAL_TOLERANCE:
            raise UnsafePlan(
                f"the plan is worth ${derived:,.2f} at the pool's own price but "
                f"the caller said ${notional_usd:,.2f}; one of them is wrong"
            )

    async def execute(
        self, plan: SwapPlan, notional_usd: float | None = None
    ) -> SwapResult:
        """Carry out a plan: verify, approve, simulate, sign, send, confirm.

        The caps bind on the notional derived from the plan itself.  A
        caller's ``notional_usd``, when given, is a cross-check: if it
        disagrees by more than ``NOTIONAL_TOLERANCE`` one of the two is
        wrong, and the swap is refused rather than sent on either.

        Once a transaction has been sent, nothing here raises: an outcome
        that cannot be learned comes back ``unknown``, with the rails
        already halted, because the caller must not read an exception as
        "nothing happened".

        A swap that succeeded comes back with ``delivered_out_raw`` unset:
        the caller measures it with ``measure_delivery``, inside whatever
        records an interruption as exposure (``CycleRunner`` does).
        """
        if not plan.quote_token or not plan.quote_usd > 0:
            raise UnsafePlan(
                "the plan does not say which side is the quote and what it is "
                "worth, so the trade cannot be valued against the caps"
            )
        router = await self.verified_router(plan)
        # Built once, now: a router whose ABI is not known is refused here,
        # before an approval is spent on it.
        data = plan.calldata()

        held = await self.balance(plan.chain, plan.token_in)
        if held < plan.amount_in_raw:
            raise UnsafePlan(
                f"holding {held} of {plan.token_in} but the plan spends "
                f"{plan.amount_in_raw}"
            )

        # The caps judge the swap before anything is spent on it. Its size
        # is known before any approval -- the quote it spends, or the quote
        # the plan was built on when it sells for it -- and an approval mined
        # for a swap the caps then refuse is gas spent and an allowance left.
        expected = await self.plan_notional_usd(plan, plan.quoted_out_raw)
        self._agrees_with_caller(expected, notional_usd)
        if self.rails is not None:
            self.rails.check(max(expected, notional_usd or 0.0), kind=SWAP, rehearsal=True)

        approval = await self.ensure_approval(plan, router)
        # Gas an approval spent is part of this plan's cost however the swap
        # goes, so it travels on every result from here on.
        approval_gas = approval.gas_cost_wei if approval is not None else 0
        if approval is not None and approval.unknown:
            # The swap is not sent behind a transaction whose fate is not
            # known: it would queue at the next nonce, or collide with it.
            return SwapResult(
                unknown=True,
                reason=(
                    f"approval {approval.tx_hash} has an unknown outcome, so the "
                    f"swap was not sent: {approval.reason}"
                ),
                extra_gas_wei=approval_gas,
            )
        if approval is not None and not approval.succeeded:
            return SwapResult(
                reason=f"approval did not succeed: {approval.reason}",
                extra_gas_wei=approval_gas,
                rehearsed=list(approval.rehearsed),
            )
        try:
            return await self._simulate_and_send(plan, router, data, notional_usd, approval_gas)
        except (UnsafePlan, LimitBreached, TradingHalted, RpcError) as exc:
            if approval is None:
                raise
            # The approval is mined and its gas is spent; the swap it was for
            # was refused before it was sent.  Reported rather than raised, so
            # the gas reaches the books instead of leaving with the exception.
            return SwapResult(
                reason=f"swap refused after its approval {approval.tx_hash} was mined: {exc}",
                extra_gas_wei=approval_gas,
            )

    async def _simulate_and_send(
        self,
        plan: SwapPlan,
        router: str,
        data: str,
        notional_usd: float | None,
        approval_gas: int,
    ) -> SwapResult:
        """The swap itself, from its simulation to what it delivered."""
        try:
            simulated = await self.simulate(plan, router)
        except RpcReverted as exc:
            return SwapResult(
                reason=f"swap reverts against current state: {exc}",
                extra_gas_wei=approval_gas,
            )
        except (RpcError, ValueError) as exc:
            return SwapResult(
                reason=f"swap could not be simulated: {exc}",
                extra_gas_wei=approval_gas,
            )
        journal.event("swap_simulated", chain=plan.chain, token_in=plan.token_in, token_out=plan.token_out,
                      amount_in_raw=plan.amount_in_raw, quoted_out_raw=plan.quoted_out_raw,
                      simulated_out_raw=simulated, min_out_raw=plan.min_out_raw, deadline=plan.deadline,
                      below_minimum=simulated < plan.min_out_raw)
        if simulated < plan.min_out_raw:
            return SwapResult(
                reason=(
                    f"simulated output {simulated} is below the {plan.min_out_raw} "
                    "minimum; the gap has moved and this would revert"
                ),
                simulated_out_raw=simulated,
                extra_gas_wei=approval_gas,
            )

        derived = await self.plan_notional_usd(plan, simulated)
        self._agrees_with_caller(derived, notional_usd)

        result = await self._send(
            plan.chain,
            to=router,
            data=data,
            label="swap",
            notional_usd=max(derived, notional_usd or 0.0),
            wait_until=plan.deadline + (self.deadline_margin if self.deadline_margin is not None
                                        else deadline_margin_for(plan.chain)),
            deadline=plan.deadline,
        )
        result.simulated_out_raw = simulated
        result.extra_gas_wei = approval_gas
        # What the swap delivered is measured by the caller, not here. The
        # measurement takes reads and sleeps -- up to minutes on a hung
        # endpoint -- after the swap has settled, and an interruption in
        # that window escaped with nothing recorded: no exposure, no halt,
        # and a status tool reporting nothing to flatten. The cycle runs it
        # inside the guard that records whatever stops it.
        return result

    # -- transport ----------------------------------------------------------

    async def _send(
        self,
        chain: str,
        to: str,
        data: str,
        label: str,
        notional_usd: float,
        *,
        wait_until: float | None = None,
        deadline: int | None = None,
        kind: str | None = None,
    ) -> SwapResult:
        """Build, estimate, sign and -- only if armed -- broadcast.

        The unarmed path stops at the last possible moment, after the
        transaction has been fully built, estimated and signed.  Stopping
        earlier would leave the expensive parts untested precisely in the
        rehearsal meant to test them.  ``kind`` is what the rails book it
        as; by default an approval or a swap, from the label.
        """
        # Read once, before any await, so the decision this send acts on is
        # the one that was true when it started.
        armed = self.armed
        kind = kind or (APPROVAL if label == "approve" else SWAP)
        await self._check_send_route(chain)
        if self.rails is not None:
            # Unarmed, every cap but arming is still checked, so a rehearsal
            # is refused exactly where the armed run would be.
            self.rails.check(notional_usd, kind=kind, rehearsal=not armed)

        chain_id = await self._chain_id(chain)
        nonce = await self.rpc.nonce(chain, self.wallet.address)
        # The signer refuses an all-lowercase "to" (the multi-route store keeps
        # token addresses in lowercase: every approval and deposit failed to
        # sign in the rehearsal of 2026-10-02).  Lowercase carries no checksum
        # to lose; a mixed-case address that fails its checksum is still
        # refused by ``check_transaction``.
        if isinstance(to, str) and to[2:] == to[2:].lower():
            from eth_utils import to_checksum_address

            to = to_checksum_address(to)
        transaction: dict = {
            "chainId": chain_id,
            "nonce": nonce,
            "to": to,
            "value": 0,
            "data": data,
        }

        # The estimate is built separately from the transaction to be signed.
        # JSON-RPC quantities are hex strings, and bsc-dataseed refuses a JSON
        # integer outright; chainId and nonce are not part of what is being
        # estimated, and each is one more field a strict node can refuse.
        estimate = {
            "from": self.wallet.address,
            "to": to,
            "data": data,
            "value": "0x0",
        }
        try:
            gas = await self.rpc.estimate_gas(chain, estimate)
        except RpcReverted as exc:
            return SwapResult(reason=f"{label} reverts on estimate: {exc}")
        except RpcError as exc:
            return SwapResult(reason=f"{label} could not be estimated: {exc}")
        transaction["gas"] = gas + gas // 4  # headroom for state drift

        await self._price_gas(chain, transaction)

        raw = self.wallet.sign_transaction(transaction)
        journal.event("tx_built", label=label, chain=chain, to=to, nonce=nonce, gas=transaction.get("gas"),
                      gas_estimate=gas, fees={k: transaction[k] for k in FEE_FIELDS if k in transaction},
                      tx_hash=transaction_hash(raw), notional_usd=round(notional_usd, 6), armed=armed,
                      data_bytes=max(0, len(str(data)) // 2 - 1))

        if not armed:
            logger.warning(
                "NOT ARMED: built and signed a %s on %s but will not send it",
                label,
                chain,
            )
            built = {
                "label": label,
                "chain": chain,
                "from": self.wallet.address,
                **transaction,
                "gas_estimate": gas,
                "notional_usd": round(notional_usd, 6),
                "tx_hash": transaction_hash(raw),
            }
            return SwapResult(reason="not armed", sent=False, nonce=nonce, rehearsed=[built])

        return await self._broadcast(
            chain, raw, transaction, label, notional_usd, kind,
            wait_until=wait_until, deadline=deadline,
        )

    async def _broadcast(
        self,
        chain: str,
        raw: str,
        transaction: dict,
        label: str,
        notional_usd: float,
        kind: str,
        *,
        wait_until: float | None = None,
        deadline: int | None = None,
    ) -> SwapResult:
        """Write down what is about to be sent, send it, learn what happened.

        The hash is the transaction's own, computed from the signed bytes
        before anything leaves, so the audit log names the transaction
        whatever happens next and its receipt can be asked for even when
        the send gave no answer.  The intent is on disk, and the order on
        the books, before the send: a crash in between leaves a record, not
        an untracked position.

        Once the send has been attempted no failure proves the transaction
        is not on its way into a block.  So from there every exception, and
        a receipt that does not come, ends in the same state -- sent,
        outcome unknown -- and that state halts the bot.
        """
        tx_hash = transaction_hash(raw)
        nonce = transaction["nonce"]
        fees = {name: transaction[name] for name in FEE_FIELDS if name in transaction}
        intent = {
            "stage": "intent",
            "chain": chain,
            "tx": tx_hash,
            "nonce": nonce,
            "to": transaction["to"],
            "gas": transaction["gas"],
            "notional_usd": round(notional_usd, 6),
            **fees,
        }
        if deadline is not None:
            # When a transaction that no node holds can still be mined, and
            # so when "the nonce is free" starts to mean "nothing happened".
            intent["deadline"] = int(deadline)
        if self.rails.record(label, intent) is False:
            return SwapResult(
                reason=f"{label} not sent: the audit log could not record it first"
            )
        # An approval is a transaction but not a position: booking it as one
        # took the only open slot and refused the swap it enabled.
        if self.rails.note_order(notional_usd, kind=kind) is False:
            self.rails.record(label, {"stage": "not sent", "tx": tx_hash, "nonce": nonce})
            return SwapResult(
                reason=f"{label} not sent: the books could not be written first"
            )

        if wait_until is not None:
            # A swap mined after its deadline reverts, so once the deadline and
            # its margin are past the wait can end: at 0.45 s blocks the old
            # floor of two minutes was some 270 blocks of waiting for nothing.
            timeout = max(wait_until - time.time(), min(self.receipt_timeout, MIN_RECEIPT_WAIT))
        else:
            timeout = self.receipt_timeout
        try:
            result = await self._send_and_confirm(chain, raw, tx_hash, label, timeout)
        except Exception as exc:  # noqa: BLE001 - after a send, every failure is one state
            result = SwapResult(
                tx_hash=tx_hash,
                sent=True,
                unknown=True,
                reason=f"{type(exc).__name__} after sending: {exc}",
            )
        except BaseException as exc:
            # Cancelled or interrupted with the transaction out: say so on
            # the way out, then let the interruption through.
            self._unknown(chain, label, tx_hash, nonce, f"interrupted ({type(exc).__name__})")
            raise
        result.nonce = nonce
        result.fees = fees
        if result.unknown:
            self._unknown(chain, label, tx_hash, nonce, result.reason)
        else:
            self.rails.record(
                label,
                {
                    "stage": "mined",
                    "chain": chain,
                    "tx": tx_hash,
                    "nonce": nonce,
                    "succeeded": result.succeeded,
                    "block": result.block_number,
                    "gas_used": result.gas_used,
                },
            )
        return result

    async def _send_and_confirm(
        self, chain: str, raw: str, tx_hash: str, label: str, timeout: float
    ) -> SwapResult:
        """Send, then wait for the receipt under the hash computed here.

        A send that raises may still have reached a node -- a read timeout
        after the node took it, or a second endpoint answering "already
        known" -- so its failure is not the end: the receipt is looked for
        all the same, and only its absence leaves the outcome unknown.
        """
        doubt = ""
        sent_at = time.time()
        try:
            answered = await self.rpc.send_raw(chain, raw)
        except Exception as exc:  # noqa: BLE001 - the chain, not the send, decides
            doubt = f"the send gave no clear answer ({type(exc).__name__}: {exc})"
            logger.error("%s %s on %s: %s; looking for it by hash", label, tx_hash, chain, doubt)
        else:
            if str(answered).lower() != tx_hash.lower():
                doubt = f"the node answered hash {answered} for {tx_hash}"
                logger.error("%s on %s: %s", label, chain, doubt)
            else:
                logger.info("sent %s on %s: %s", label, chain, tx_hash)
        interval = self.receipt_interval
        if interval is None:
            interval = receipt_interval_for(chain)
        journal.event("tx_sent", label=label, chain=chain, tx_hash=tx_hash, doubt=doubt,
                      seconds=round(time.time() - sent_at, 4))
        result = await self.wait_for(chain, tx_hash, timeout=timeout, interval=interval)
        if result.unknown and doubt:
            result.reason = f"{doubt}; {result.reason}"
        receipt = result.receipt if isinstance(result.receipt, dict) else {}
        try:
            tx_index = int(str(receipt.get("transactionIndex")), 16) if receipt.get("transactionIndex") else None
        except ValueError:
            tx_index = None
        journal.event("tx_outcome", label=label, chain=chain, tx_hash=tx_hash, mined=result.mined,
                      succeeded=result.succeeded, unknown=result.unknown, block=result.block_number,
                      tx_index=tx_index, gas_used=result.gas_used, effective_gas_price=result.effective_gas_price,
                      seconds_since_send=round(time.time() - sent_at, 4), reason=result.reason)
        return result

    def _unknown(self, chain: str, label: str, tx_hash: str, nonce: int, detail: str) -> None:
        """Record a transaction whose outcome is unknown, and stop."""
        note = (
            f"{label} {tx_hash} (nonce {nonce}) on {chain} was sent and its outcome "
            f"is unknown: {detail}. It may still be mined: look it up by hash before "
            f"anything else, and if it is stuck, replace it with a cancel at nonce {nonce}"
        )
        logger.error("OUTCOME UNKNOWN: %s", note)
        self.rails.record(
            label,
            {"stage": "unknown", "chain": chain, "tx": tx_hash, "nonce": nonce, "detail": detail},
        )
        self.rails.halt(note)

    async def _check_send_route(self, chain: str) -> None:
        """A client that sends privately (``PrivateSendRpc``) is asked, before
        anything is signed or recorded, whether it can send on ``chain``; one
        that cannot raises ``UnsafePlan`` here, where nothing has happened yet."""
        check = getattr(self.rpc, "check_send_route", None)
        if check is not None:
            await check(chain, CHAIN_IDS.get(chain.lower()))

    async def _current_fees(self, chain: str) -> dict:
        return await current_fees(self.rpc, chain)

    async def _price_gas(self, chain: str, transaction: dict) -> None:
        """Price the transaction, preferring EIP-1559 where it exists."""
        fees = await self._current_fees(chain)
        self._check_gas_ceiling(fees.get("maxFeePerGas", fees.get("gasPrice", 0)), chain)
        transaction.update(fees)

    def gas_ceiling(self, chain: str) -> int:
        """The most this trader pays per gas on ``chain``, in wei."""
        if self.max_gas_price_wei is not None:
            if self.max_gas_price_wei <= 0:
                raise UnsafePlan(
                    "the gas ceiling cannot be switched off; set a positive wei value"
                )
            return self.max_gas_price_wei
        ceiling = DEFAULT_MAX_GAS_PRICE_WEI.get(chain.lower())
        if ceiling is None:
            raise UnsafePlan(
                f"no gas ceiling is known for {chain}; set max_gas_price_wei rather "
                "than trade with no bound on what a spike costs"
            )
        return ceiling

    def _check_gas_ceiling(self, price_wei: int, chain: str, *, replacing: bool = False) -> None:
        """Refuse a price above the ceiling.  A replacement may outbid, by the
        replacement rule, a transaction that was itself priced at the
        ceiling: otherwise the one transaction a cancel exists for is the
        one it could never replace."""
        ceiling = self.gas_ceiling(chain)
        if replacing:
            ceiling = outbid(ceiling)
        if price_wei > ceiling:
            raise UnsafePlan(
                f"gas at {price_wei} wei exceeds the {ceiling} wei "
                "ceiling; a spike can cost more than the trade earns"
            )

    async def _chain_id(self, chain: str) -> int:
        """The id to sign with: the node's, and only if it is the chain's own."""
        expected = CHAIN_IDS.get(chain.lower())
        if expected is None:
            raise UnsafePlan(
                f"no chain id is known for {chain!r}; refusing to sign for a chain "
                "the table does not name"
            )
        reported = await self.rpc.chain_id(chain)
        if reported != expected:
            raise UnsafePlan(
                f"the {chain} endpoint reports chain id {reported}, not {expected}: it "
                "serves another chain, and a transaction signed for it is valid there"
            )
        return reported

    async def wait_for(
        self,
        chain: str,
        tx_hash: str,
        timeout: float = RECEIPT_TIMEOUT,
        interval: float = RECEIPT_INTERVAL,
    ) -> SwapResult:
        """Poll until mined, and report what the chain says happened.

        A receipt with ``status`` 0 is a *mined failure*: the gas is spent
        and nothing swapped. Reporting that as success would book a profit
        that never existed, which is the single worst thing this module
        could do.

        A read that fails is asked again until the timeout: one endpoint's
        error says nothing about the transaction.  That is any failure of
        the read, not only an ``RpcError``: an HTTP 200 carrying a proxy's
        HTML page raised a JSON decode error, which ended the wait on the
        first read and left a mined swap unknown and unhedged.  Only an
        interruption (a ``BaseException``) ends the wait early.  No receipt
        by the timeout is not a failure but an unknown -- the transaction
        may be mined a block later -- and is reported as one.
        """
        result = SwapResult(tx_hash=tx_hash, sent=True)
        deadline = time.time() + timeout
        last_error = ""
        while True:
            try:
                receipt = await self.rpc.receipt(chain, tx_hash)
                if receipt is not None and not isinstance(receipt, dict):
                    raise ValueError(f"a receipt that is not an object: {receipt!r}")
            except Exception as exc:  # noqa: BLE001 - one bad answer says nothing about the chain
                receipt = None
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning("receipt for %s unreadable, asking again: %s", tx_hash, exc)
            if receipt is not None:
                return self._read_receipt(result, receipt)
            if time.time() >= deadline:
                break
            await asyncio.sleep(interval)
        result.unknown = True
        result.reason = f"no receipt within {timeout:.0f}s" + (
            f" (last read failed: {last_error})" if last_error else ""
        )
        return result

    @staticmethod
    def _read_receipt(result: SwapResult, receipt: dict) -> SwapResult:
        result.mined = True
        result.receipt = receipt
        status = receipt.get("status")
        result.succeeded = str(status).lower() in ("0x1", "1", "true")
        result.gas_used = int(str(receipt.get("gasUsed", "0x0")), 16)
        price = receipt.get("effectiveGasPrice")
        if price is not None:
            result.effective_gas_price = int(str(price), 16)
        block = receipt.get("blockNumber")
        if block is not None:
            result.block_number = int(str(block), 16)
        if not result.succeeded:
            result.reason = "mined but reverted: gas spent, nothing swapped"
        return result

    # -- taking a transaction back -----------------------------------------------

    async def build_cancel(
        self, chain: str, nonce: int, stuck_fees: dict
    ) -> tuple[dict, str]:
        """A zero-value transfer to ourselves at ``nonce``, signed, not sent.

        It does nothing but use the nonce: once it is mined, whatever is
        stuck at that nonce can never be.  Priced to outbid the stuck
        transaction (``replacement_fees``) and never below what the chain
        asks now.  The gas ceiling binds it too, outbid by the same rule: it
        must replace a transaction that was itself priced under the ceiling.
        """
        if nonce < 0:
            raise UnsafePlan(f"negative nonce {nonce}")
        chain_id = await self._chain_id(chain)
        fees = replacement_fees(stuck_fees, await self._current_fees(chain))
        self._check_gas_ceiling(
            fees.get("maxFeePerGas", fees.get("gasPrice", 0)), chain, replacing=True
        )
        transaction = {
            "chainId": chain_id,
            "nonce": nonce,
            "to": self.wallet.address,
            "value": 0,
            "data": "0x",
            "gas": CANCEL_GAS,
            **fees,
        }
        return transaction, self.wallet.sign_transaction(transaction)

    async def cancel(self, chain: str, nonce: int, stuck_fees: dict) -> SwapResult:
        """Replace whatever is stuck at ``nonce`` -- and only if armed.

        The remedy for a swap whose outcome is unknown and which is still
        pending: ``stuck_fees`` are the price fields it was sent with, as
        its intent record and its ``SwapResult.fees`` carry them.  The halt
        does not stop a cancel, since a halt is when it is needed; arming
        does, exactly as for everything else.  A nonce the chain has
        already mined is refused: there is nothing left there to cancel.
        """
        armed = self.armed
        if self.rails is not None:
            self.rails.check(0.0, kind=CANCEL, rehearsal=not armed)
        await self._check_send_route(chain)
        mined = await self.rpc.nonce(chain, self.wallet.address, "latest")
        if nonce < mined:
            raise UnsafePlan(
                f"nonce {nonce} on {chain} is already mined (the next is {mined}): "
                "there is nothing left to cancel"
            )
        transaction, raw = await self.build_cancel(chain, nonce, stuck_fees)
        fees = {name: transaction[name] for name in FEE_FIELDS if name in transaction}
        if not armed:
            logger.warning(
                "NOT ARMED: built and signed a cancel at nonce %d on %s but will not send it",
                nonce,
                chain,
            )
            return SwapResult(reason="not armed", nonce=nonce, fees=fees)
        return await self._broadcast(chain, raw, transaction, "cancel", 0.0, CANCEL)


async def current_fees(rpc: object, chain: str) -> dict:
    """What the chain asks today, preferring EIP-1559 where it exists.

    A read: the trader prices its sends with it, and the status tool prices
    the cancel it prints with the same answer.
    """
    if chain.lower() == "bsc":
        # BSC reports a base fee of 0, which made a type-2 transaction whose fee
        # cap is its tip; whether the private relays take type-2 is unconfirmed,
        # a legacy price is taken everywhere, and they refuse under 0.05 gwei.
        return {"gasPrice": max(int(await rpc.gas_price(chain)), BSC_MIN_GAS_PRICE_WEI)}
    base = await rpc.base_fee(chain)
    tip = await rpc.max_priority_fee(chain) if base is not None else None
    if base is not None and tip is not None:
        return {"type": 2, "maxFeePerGas": base * 2 + tip, "maxPriorityFeePerGas": tip}
    return {"gasPrice": await rpc.gas_price(chain)}


def transfers_to(receipt: dict, token: str, owner: str) -> int | None:
    """Net ``token`` the receipt's Transfer events moved to ``owner``.

    In minus out, over the events ``token`` itself emitted: another
    contract's event naming the same addresses moves nothing.  ``None`` when
    the receipt carries no logs at all, which is not the same as zero.
    """
    logs = receipt.get("logs") if isinstance(receipt, dict) else None
    if not isinstance(logs, list):
        return None
    token = token.lower()
    owner_word = _clean(owner)
    net = 0
    for log in logs:
        if not isinstance(log, dict) or str(log.get("address", "")).lower() != token:
            continue
        topics = [str(topic).lower() for topic in log.get("topics") or []]
        if len(topics) != 3 or topics[0] != TRANSFER_TOPIC:
            continue
        amount = int(str(log.get("data") or "0x0"), 16)
        if topics[2][-40:] == owner_word:
            net += amount
        if topics[1][-40:] == owner_word:
            net -= amount
    return net


def outbid(price_wei: object) -> int:
    """The least price a node accepts in place of ``price_wei``: raised by
    ``REPLACEMENT_BUMP``, rounded up, and by at least one wei."""
    amount = int(str(price_wei), 0) if isinstance(price_wei, str) else int(price_wei)
    if amount < 0:
        raise UnsafePlan(f"negative fee {price_wei!r}")
    raised = -(-amount * REPLACEMENT_BUMP.numerator // REPLACEMENT_BUMP.denominator)
    return max(amount + 1, raised)


def replacement_fees(stuck: dict, current: dict) -> dict:
    """Prices for a transaction that replaces ``stuck`` at the same nonce.

    Each price the stuck transaction named is outbid, and none is set below
    what the chain asks now; the replacement keeps the stuck one's type,
    which is the pair of prices a node compares.  Fees that are not known
    cannot be outbid, so they are refused rather than guessed.
    """
    if "maxFeePerGas" in stuck and "maxPriorityFeePerGas" in stuck:
        now_tip = int(current.get("maxPriorityFeePerGas", 0))
        now_cap = int(current.get("maxFeePerGas", current.get("gasPrice", 0)))
        tip = max(outbid(stuck["maxPriorityFeePerGas"]), now_tip)
        cap = max(outbid(stuck["maxFeePerGas"]), now_cap, tip)
        return {"type": 2, "maxFeePerGas": cap, "maxPriorityFeePerGas": tip}
    if "gasPrice" in stuck:
        now = int(current.get("gasPrice", current.get("maxFeePerGas", 0)))
        return {"gasPrice": max(outbid(stuck["gasPrice"]), now)}
    raise UnsafePlan(
        "the stuck transaction's fees are not known, so a replacement cannot "
        "be priced to outbid it"
    )
