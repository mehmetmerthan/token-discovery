"""EVM JSON-RPC client: reads AMM pool prices straight from the chain.

The data feed that discovers pools also prices them, and a measurement
against chain truth showed that price runs roughly 30 seconds behind, with
disagreement reaching 90 bps during moves.  Screening on a lagged feed is
fine -- it only decides where to look -- but *executing* on one means acting
on a price that no longer exists.  Under half of the gaps the feed reported
survived being re-priced from the chain.

So the simulator screens on the feed and confirms on the chain: this client
serves the confirmation step, for the handful of routes per cycle that look
tradeable rather than for the whole universe.

Two pool shapes cover every EVM venue encountered:

``getReserves()``
    Uniswap V2 and its forks (PancakeSwap V2), plus Solidly forks such as
    Aerodrome.  Returns both token balances, so it yields the price *and*
    exact depth -- strictly better than anything the feed provides.

``slot0()``
    Uniswap V3 and its forks.  Returns ``sqrtPriceX96``, giving the true
    price but no directly usable depth, so depth stays synthesised from TVL.

The pool's family is probed, never assumed: the feed reports no version
label at all for many concentrated pools, so trusting labels would apply
constant-product maths to pools that do not obey it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass

import aiohttp

logger = logging.getLogger(__name__)

# Function selectors: the first four bytes of the keccak hash of each
# signature.
SELECTOR_GET_RESERVES = "0x0902f1ac"
SELECTOR_SLOT0 = "0x3850c7bd"
SELECTOR_TOKEN0 = "0x0dfe1681"
SELECTOR_TOKEN1 = "0xd21220a7"
SELECTOR_DECIMALS = "0x313ce567"
SELECTOR_FEE = "0xddca3f43"
SELECTOR_STABLE = "0x22be3de1"
SELECTOR_FACTORY = "0xc45a0155"
# getFee(address pool, bool stable) on a Solidly factory, in basis points.
SELECTOR_GET_FEE = "0xcc56b2c5"

TWO_POW_96 = 1 << 96
TWO_POW_192 = 1 << 192

# Public endpoints, all verified reachable. The first entry of each list is
# tried first and the rest are rotated through on rate limits or transport
# errors -- a single endpoint starts refusing after a handful of batched
# calls, which would otherwise appear as silent gaps rather than as errors.
PUBLIC_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "ethereum": (
        "https://ethereum-rpc.publicnode.com",
        "https://eth.drpc.org",
    ),
    "base": (
        "https://mainnet.base.org",
        "https://base-rpc.publicnode.com",
        "https://base.drpc.org",
        "https://1rpc.io/base",
    ),
    "bsc": (
        "https://bsc-dataseed.binance.org",
        "https://bsc-rpc.publicnode.com",
    ),
    "arbitrum": (
        "https://arb1.arbitrum.io/rpc",
        "https://arbitrum-one-rpc.publicnode.com",
        "https://arbitrum.drpc.org",
    ),
    "polygon": ("https://polygon-bor-rpc.publicnode.com",),
    "optimism": (
        "https://mainnet.optimism.io",
        "https://optimism-rpc.publicnode.com",
    ),
    "avalanche": (
        "https://api.avax.network/ext/bc/C/rpc",
        "https://avalanche-c-chain-rpc.publicnode.com",
    ),
}


class RpcError(RuntimeError):
    """A JSON-RPC call did not return a result."""


class RpcReverted(RpcError):
    """The node answered and the call itself failed.

    Usually because the contract has no such function.  This is an *answer*:
    the chain was reached and told us something definite.
    """


class RpcUnavailable(RpcError):
    """No endpoint answered, so nothing was learned.

    Kept distinct from :class:`RpcReverted` because collapsing the two is how
    a screen certifies what it never saw.  The transfer-tax probe fires
    roughly 1,200 rapid ``eth_call``s across the route set; when public
    endpoints throttle that burst, every ``RpcError`` looked like "this
    contract has no fee getter" and the tokens were passed as clean.  A
    taxed token traded 31 times on the back of it.
    """


# ---------------------------------------------------------------------------
# Pure decoding
# ---------------------------------------------------------------------------


def _words(hex_data: str) -> list[str]:
    """Split ABI-encoded return data into 32-byte words."""
    body = hex_data[2:] if hex_data.startswith("0x") else hex_data
    return [body[index : index + 64] for index in range(0, len(body) // 64 * 64, 64)]


def decode_uint(hex_data: str, index: int = 0) -> int:
    """Read an unsigned integer from word ``index``."""
    parts = _words(hex_data)
    if index >= len(parts):
        raise ValueError(f"no word {index} in {hex_data!r}")
    return int(parts[index], 16)


def decode_int(hex_data: str, index: int = 0, bits: int = 24) -> int:
    """Read a signed integer from word ``index`` (two's complement)."""
    value = decode_uint(hex_data, index)
    if value >= 1 << (bits - 1):
        value -= 1 << bits
    return value


def decode_address(hex_data: str, index: int = 0) -> str:
    """Read an address from word ``index``, lowercased and 0x-prefixed."""
    parts = _words(hex_data)
    if index >= len(parts):
        raise ValueError(f"no word {index} in {hex_data!r}")
    return "0x" + parts[index][-40:].lower()


def decode_reserves(hex_data: str) -> tuple[int, int, int]:
    """Decode ``getReserves()`` into ``(reserve0, reserve1, timestamp)``."""
    parts = _words(hex_data)
    if len(parts) < 3:
        raise ValueError(f"getReserves returned {len(parts)} words: {hex_data!r}")
    return int(parts[0], 16), int(parts[1], 16), int(parts[2], 16)


def decode_slot0(hex_data: str) -> tuple[int, int]:
    """Decode ``slot0()`` into ``(sqrt_price_x96, tick)``.

    Only the first two fields are read.  Forks disagree on the width of the
    later ones -- PancakeSwap V3 widens ``feeProtocol`` from ``uint8`` to
    ``uint32`` -- but every field occupies its own padded word, so the
    leading two are identical everywhere.
    """
    parts = _words(hex_data)
    if len(parts) < 2:
        raise ValueError(f"slot0 returned {len(parts)} words: {hex_data!r}")
    return int(parts[0], 16), decode_int(hex_data, 1, bits=24)


def price_from_reserves(
    reserve0: int, reserve1: int, decimals0: int, decimals1: int
) -> float:
    """Price of token0 denominated in token1, from raw reserves.

    Eq. (2), with the decimal scaling that raw on-chain integers require.
    """
    if reserve0 <= 0 or reserve1 <= 0:
        raise ValueError(f"non-positive reserves: {reserve0}, {reserve1}")
    return (reserve1 / 10**decimals1) / (reserve0 / 10**decimals0)


def price_from_sqrt_price_x96(
    sqrt_price_x96: int, decimals0: int, decimals1: int
) -> float:
    """Price of token0 denominated in token1, from a V3 ``sqrtPriceX96``.

    Uniswap V3 stores ``sqrt(price) * 2**96`` where ``price`` is token1 per
    token0 in *raw* units, so the decimal difference has to be undone::

        price = (sqrtPriceX96 / 2**96) ** 2 * 10**dec0 / 10**dec1

    Evaluated in integer arithmetic first to avoid losing precision on the
    very large and very small prices that low-decimal tokens produce.
    """
    if sqrt_price_x96 <= 0:
        raise ValueError(f"non-positive sqrtPriceX96: {sqrt_price_x96}")
    try:
        numerator = sqrt_price_x96 * sqrt_price_x96 * 10**decimals0
        denominator = TWO_POW_192 * 10**decimals1
        return numerator / denominator
    except OverflowError:
        ratio = sqrt_price_x96 / TWO_POW_96
        return ratio * ratio * 10 ** (decimals0 - decimals1)


# ---------------------------------------------------------------------------
# Model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PoolIdentity:
    """Static facts about a pool: token layout, decimals and family.

    Read once and cached, because none of it changes and each lookup costs
    five round trips that would otherwise repeat on every confirmation.
    """

    chain: str
    address: str
    token0: str
    token1: str
    decimals0: int
    decimals1: int
    kind: str
    """``v2`` if the pool answers getReserves, ``v3`` if it answers slot0."""

    stable: bool | None = None
    """Whether a Solidly pool uses the stable curve, as the pool reports it.

    Only Solidly forks answer ``stable()``. A plain constant-product pool
    does not, so the presence of an answer is how the family is told apart
    -- and the router needs the flag to address the right pool, since a
    Solidly factory deploys a stable and a volatile pool for the same pair.
    Guessing it would quote the wrong one.
    """

    factory: str = ""
    """The Solidly factory that deployed the pool, read rather than assumed.

    Aerodrome's router takes the factory as part of each hop, and forks
    share router code across different factories.
    """

    fee_bps: float | None = None
    """The pool's own declared fee, for families that have one.

    A concentrated pool chooses a tier when it is created and reports it
    through ``fee()`` in hundredths of a basis point.  The fee table in
    ``costs.py`` guesses one value per venue instead, and the guess was
    wrong in both directions: TUT and BR sat on 1% tiers modelled as 0.25%,
    which put their true break-even 75 bps above what every run reported and
    turned $126.95 of simulated profit into $18.22.  PLAY, AKE and DGAI sat
    on 0.01% tiers, so their cost was overstated by 24 bps and they looked
    worse than they are.

    ``None`` means the pool has no such function, which is the normal answer
    for a constant-product pool where the venue's fixed fee is correct.
    """


@dataclass(frozen=True)
class ChainPrice:
    """A pool's price as the chain reports it, oriented to a route.

    ``reserve_base``/``reserve_quote`` are populated only for constant
    product pools, where the chain gives exact depth as well as price.  For
    concentrated pools they are ``None`` and depth stays synthesised from
    TVL, since ``slot0`` reveals the price but not the tradeable liquidity.
    """

    chain: str
    address: str
    kind: str
    price_native: float
    """Quote tokens per base token, in the route's own orientation."""
    reserve_base: float | None = None
    reserve_quote: float | None = None
    stable: bool | None = None
    """Solidly curve flag, carried from the pool's identity."""
    factory: str = ""
    """Solidly factory, carried from the pool's identity."""
    fee_bps: float | None = None
    """The pool's declared fee where it has one, carried from its identity.

    Concentrated pools choose a tier at creation and only they know it. The
    venue fee table guessed instead, and guessed wrong in both directions --
    1% tiers modelled as 0.25%, 0.01% tiers modelled the same way -- which
    is what turned $126.95 of simulated profit into $18.22.
    """
    block_number: int = 0
    observed_at: float = 0.0

    @property
    def has_exact_depth(self) -> bool:
        return self.reserve_base is not None and self.reserve_quote is not None


# ---------------------------------------------------------------------------
# Transport
# ---------------------------------------------------------------------------


class EvmRpcClient:
    """JSON-RPC client with per-chain endpoint rotation and identity caching."""

    def __init__(
        self,
        endpoints: dict[str, tuple[str, ...]] | None = None,
        timeout_seconds: float = 10.0,
        user_agent: str = "arbsim/1.0",
    ) -> None:
        merged = dict(PUBLIC_ENDPOINTS)
        for chain, urls in (endpoints or {}).items():
            if urls:
                merged[chain.lower()] = tuple(urls)
        self.endpoints = merged
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.headers = {
            "Content-Type": "application/json",
            "User-Agent": user_agent,
        }
        self._cursor: dict[str, int] = {chain: 0 for chain in self.endpoints}
        self._identities: dict[str, PoolIdentity] = {}
        self._unidentifiable: set[str] = set()
        self._session: aiohttp.ClientSession | None = None
        self.request_count = 0
        self.rotation_count = 0
        self.failure_count = 0
        self._no_batch: set[str] = set()
        """Chains whose endpoint answered a batch with a single object."""

    async def __aenter__(self) -> EvmRpcClient:
        self._session = aiohttp.ClientSession(
            timeout=self.timeout, headers=self.headers
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def supports(self, chain: str) -> bool:
        """Whether this client can read pools on ``chain``.

        Non-EVM chains have no entry.  Their routes keep feed pricing and
        are reported separately rather than being silently treated as though
        they had been confirmed.
        """
        return (chain or "").lower() in self.endpoints

    def _endpoints_for(self, chain: str) -> tuple[str, ...]:
        urls = self.endpoints.get((chain or "").lower())
        if not urls:
            raise RpcError(f"no endpoints configured for chain {chain!r}")
        return urls

    async def _post(self, chain: str, payload: object) -> object:
        """POST a JSON-RPC payload, rotating endpoints until one answers."""
        if self._session is None:
            raise RuntimeError("EvmRpcClient must be used as an async context manager")
        urls = self._endpoints_for(chain)
        errors: list[str] = []

        for attempt in range(len(urls)):
            index = (self._cursor[chain] + attempt) % len(urls)
            url = urls[index]
            try:
                self.request_count += 1
                async with self._session.post(url, json=payload) as response:
                    if response.status == 429:
                        errors.append(f"{url}: 429")
                        continue
                    if response.status >= 400:
                        errors.append(f"{url}: HTTP {response.status}")
                        continue
                    body = await response.json(content_type=None)
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                errors.append(f"{url}: {type(exc).__name__}")
                continue
            except ValueError as exc:
                # A 2xx whose body is not JSON -- a proxy's or a gateway's
                # HTML page -- is that endpoint failing, not an answer. It
                # used to raise out of every caller as a JSON decode error.
                errors.append(f"{url}: body is not JSON ({type(exc).__name__})")
                continue

            if _is_rate_limited(body):
                errors.append(f"{url}: rate limited")
                continue

            if attempt:
                # Stick with whatever answered, so the next call starts there.
                self._cursor[chain] = index
                self.rotation_count += 1
            return body

        self.failure_count += 1
        raise RpcUnavailable(
            f"all endpoints failed for {chain}: {'; '.join(errors)}"
        )

    async def call(
        self, chain: str, to: str, data: str, block_tag: str = "latest"
    ) -> str:
        """Single ``eth_call``, returning the raw hex result.

        ``block_tag`` pins the read to a block (``hex(number)``) so a series
        of reads describes the chain block by block rather than whatever
        was latest when each answer came back.
        """
        body = await self._post(
            chain,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": to, "data": data}, block_tag],
            },
        )
        if isinstance(body, dict) and "error" in body:
            # The node answered; the call itself failed. Almost always a
            # missing function, which for a probe is a real answer.
            raise RpcReverted(f"eth_call reverted for {to}: {body['error']}")
        if not isinstance(body, dict) or "result" not in body:
            # Answered with neither a result nor an error: malformed, so we
            # learned nothing and must not pretend otherwise.
            raise RpcUnavailable(f"eth_call gave no result for {to}: {body}")
        return body["result"]

    async def call_batch(
        self, chain: str, to: str, selectors: list[str]
    ) -> list[str | None]:
        """Many ``eth_call``s to one contract in a single HTTP request.

        Probing a token one signature at a time costs 15 round trips; a
        route set costs well over a thousand, and public endpoints answer
        that burst unevenly -- sometimes wholly, sometimes not at all. A
        batch is one request per token, which is both fifteen times less
        load and one failure mode instead of fifteen.

        Returns a result per selector, ``None`` where that particular call
        failed while the request as a whole succeeded (an absent function).
        Raises :class:`RpcUnavailable` when nothing came back, so "the node
        said no" stays distinct from "the node said nothing".
        """
        payload = [
            {
                "jsonrpc": "2.0",
                "id": index,
                "method": "eth_call",
                "params": [{"to": to, "data": selector}, "latest"],
            }
            for index, selector in enumerate(selectors)
        ]
        if chain in self._no_batch:
            return await self._call_each(chain, to, selectors)

        body = await self._post(chain, payload)
        if not isinstance(body, list):
            # Not every node implements JSON-RPC batching; Base's public
            # endpoint answers a batch with a single object. That is a
            # property of the endpoint, not of the contract, so it must not
            # read as "this token could not be checked" -- fall back to one
            # call at a time and remember not to batch this chain again.
            logger.info(
                "%s does not support batched eth_call; falling back", chain
            )
            self._no_batch.add(chain)
            return await self._call_each(chain, to, selectors)

        answers: dict[int, str | None] = {}
        for entry in body:
            if not isinstance(entry, dict):
                continue
            index = entry.get("id")
            if not isinstance(index, int):
                continue
            answers[index] = entry.get("result") if "error" not in entry else None
        if not answers:
            raise RpcUnavailable(f"batch eth_call returned nothing for {to}")
        return [answers.get(index) for index in range(len(selectors))]

    async def _call_each(
        self, chain: str, to: str, selectors: list[str]
    ) -> list[str | None]:
        """Sequential fallback with the same contract as a batch.

        A revert becomes ``None``; anything that means we did not reach the
        node propagates, so the caller still distinguishes "no such
        function" from "no answer".
        """
        results: list[str | None] = []
        for data in selectors:
            try:
                results.append(await self.call(chain, to, data))
            except RpcReverted:
                results.append(None)
        return results

    async def block_number(self, chain: str) -> int:
        body = await self._post(
            chain,
            {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []},
        )
        if not isinstance(body, dict) or "result" not in body:
            raise RpcError(f"eth_blockNumber failed: {body}")
        return int(body["result"], 16)

    async def logs(self, chain: str, address: str, from_block: int, to_block: int) -> list[dict]:
        """Every event one contract emitted in a block range, oldest first."""
        got = await self._result(
            chain, "eth_getLogs",
            [{"address": address, "fromBlock": hex(from_block), "toBlock": hex(to_block)}],
        )
        return got if isinstance(got, list) else []

    async def transaction(self, chain: str, tx_hash: str) -> dict | None:
        """A transaction as the chain holds it (sender, gas price), or None."""
        got = await self._result(chain, "eth_getTransactionByHash", [tx_hash])
        return got if isinstance(got, dict) else None

    # -- the write path -----------------------------------------------------
    #
    # Everything above this line reads. Everything below can spend money, so
    # each method answers exactly one question and none of them decide
    # anything: the decisions live in live/evm_trade.py behind the safety
    # rails, and keeping the transport dumb is what makes those rails the
    # only way through.

    async def _result(self, chain: str, method: str, params: list) -> object:
        """One JSON-RPC call, distinguishing a refusal from a silence."""
        body = await self._post(
            chain, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        )
        if isinstance(body, dict) and "error" in body:
            raise RpcReverted(f"{method} failed on {chain}: {body['error']}")
        if not isinstance(body, dict) or "result" not in body:
            raise RpcUnavailable(f"{method} gave no result on {chain}: {body}")
        return body["result"]

    async def chain_id(self, chain: str) -> int:
        """The chain's own id, read rather than taken from our table.

        Signing with the wrong id makes the transaction replayable on
        whichever chain does use it, so the number is asked for rather
        than assumed -- our table is exactly the kind of value that has
        been wrong three times in this project.
        """
        return int(str(await self._result(chain, "eth_chainId", [])), 16)

    async def nonce(self, chain: str, address: str, block_tag: str = "pending") -> int:
        """Next usable nonce, counting transactions still in the mempool.

        ``pending`` rather than ``latest``: a nonce that ignores our own
        unmined transaction collides with it, and the collision replaces
        one trade with another rather than failing safely.  ``latest``
        counts only what is mined, which is what a cancel needs to know.
        """
        return int(
            str(await self._result(chain, "eth_getTransactionCount", [address, block_tag])),
            16,
        )

    async def native_balance(self, chain: str, address: str, block_tag: str = "latest") -> int:
        """The chain's own currency held by ``address``, in wei.

        What pays for gas.  A wallet holding the token but none of this
        cannot send the approval, let alone the swap, and finding that out
        from a refused broadcast is finding it out after the decision.
        """
        return int(str(await self._result(chain, "eth_getBalance", [address, block_tag])), 16)

    async def gas_price(self, chain: str) -> int:
        """Legacy gas price in wei."""
        return int(str(await self._result(chain, "eth_gasPrice", [])), 16)

    async def max_priority_fee(self, chain: str) -> int | None:
        """EIP-1559 tip, or None on a chain that does not offer one."""
        try:
            return int(str(await self._result(chain, "eth_maxPriorityFeePerGas", [])), 16)
        except RpcError:
            return None

    async def base_fee(self, chain: str) -> int | None:
        """Base fee of the latest block, or None before EIP-1559."""
        try:
            block = await self._result(chain, "eth_getBlockByNumber", ["latest", False])
        except RpcError:
            return None
        if not isinstance(block, dict):
            return None
        raw = block.get("baseFeePerGas")
        return int(str(raw), 16) if raw is not None else None

    async def estimate_gas(self, chain: str, transaction: dict) -> int:
        """Gas the node thinks this costs, which also proves it would run.

        A revert surfaces here as ``RpcReverted`` rather than as a mined
        failure, which is the cheapest place to find out: an estimate
        costs nothing and a reverted transaction still pays for its gas.
        """
        return int(str(await self._result(chain, "eth_estimateGas", [transaction])), 16)

    async def call_from(self, chain: str, transaction: dict) -> str:
        """``eth_call`` with a sender, to simulate a transaction exactly.

        ``estimate_gas`` says whether it runs; this says what it returns,
        which is how a swap's real output is checked before sending.
        """
        return str(await self._result(chain, "eth_call", [transaction, "latest"]))

    async def send_raw(self, chain: str, raw_hex: str) -> str:
        """Broadcast a signed transaction and return its hash.

        The only method in this class that changes the world.  It is
        deliberately incapable of building or signing anything: a caller
        must have already gone through the rails to have a raw string.
        """
        if not raw_hex.startswith("0x"):
            raw_hex = "0x" + raw_hex
        return str(await self._result(chain, "eth_sendRawTransaction", [raw_hex]))

    async def receipt(self, chain: str, tx_hash: str) -> dict | None:
        """Receipt once mined, or None while still pending."""
        try:
            got = await self._result(chain, "eth_getTransactionReceipt", [tx_hash])
        except RpcReverted:
            return None
        return got if isinstance(got, dict) else None

    # -- pool reads ---------------------------------------------------------

    async def identity(self, chain: str, address: str) -> PoolIdentity | None:
        """Resolve and cache a pool's token layout and family.

        Pools that answer neither ``getReserves`` nor ``slot0`` are recorded
        as unidentifiable so the same five failing round trips are not
        repeated on every cycle.
        """
        key = f"{chain}:{address.lower()}"
        cached = self._identities.get(key)
        if cached is not None:
            return cached
        if key in self._unidentifiable:
            return None

        try:
            token0_raw, token1_raw = await asyncio.gather(
                self.call(chain, address, SELECTOR_TOKEN0),
                self.call(chain, address, SELECTOR_TOKEN1),
            )
            token0 = decode_address(token0_raw)
            token1 = decode_address(token1_raw)

            kind = ""
            try:
                decode_reserves(await self.call(chain, address, SELECTOR_GET_RESERVES))
                kind = "v2"
            except (RpcError, ValueError):
                decode_slot0(await self.call(chain, address, SELECTOR_SLOT0))
                kind = "v3"

            decimals0_raw, decimals1_raw = await asyncio.gather(
                self.call(chain, token0, SELECTOR_DECIMALS),
                self.call(chain, token1, SELECTOR_DECIMALS),
            )

            # Read the declared tier where the family has one. A constant
            # product pool has no fee() and the venue's fixed fee is right;
            # a concentrated pool chooses its tier and only it knows.
            fee_bps: float | None = None
            if kind == "v3":
                try:
                    raw = await self.call(chain, address, SELECTOR_FEE)
                    # Reported in hundredths of a basis point: 10000 is 1%.
                    fee_bps = decode_uint(raw) / 100.0
                except (RpcError, ValueError) as exc:
                    logger.debug("no fee() on %s: %s", key, exc)

            # A Solidly fork answers stable() and factory(); a plain constant
            # product pool answers neither. The answer decides the family and
            # supplies what its router needs to address this exact pool -- a
            # Solidly factory deploys both a stable and a volatile pool for
            # the same pair, so the flag is not cosmetic.
            stable: bool | None = None
            factory = ""
            if kind == "v2":
                try:
                    stable = bool(decode_uint(await self.call(
                        chain, address, SELECTOR_STABLE)))
                    factory = decode_address(await self.call(
                        chain, address, SELECTOR_FACTORY))
                    kind = "solidly"
                except (RpcError, ValueError):
                    stable = None

            # A Solidly factory sets a fee per pool, so the venue default is
            # a guess here exactly as it was for concentrated pools. Both
            # Aerodrome pools we trade charge 100 bps against the table's 30
            # -- measured against their own reserves, not inferred -- which
            # is 70 bps of cost on routes whose median realised spread was
            # 38. Asking the factory is the only way to know.
            if kind == "solidly" and factory:
                try:
                    data = (
                        SELECTOR_GET_FEE
                        + address.lower().removeprefix("0x").rjust(64, "0")
                        + f"{1 if stable else 0:064x}"
                    )
                    fee_bps = float(decode_uint(await self.call(chain, factory, data)))
                except (RpcError, ValueError) as exc:
                    logger.debug("no getFee for %s: %s", key, exc)

            resolved = PoolIdentity(
                chain=chain,
                address=address,
                token0=token0,
                token1=token1,
                decimals0=decode_uint(decimals0_raw),
                decimals1=decode_uint(decimals1_raw),
                kind=kind,
                stable=stable,
                factory=factory,
                fee_bps=fee_bps,
            )
        except (RpcError, ValueError) as exc:
            logger.debug("cannot identify %s: %s", key, exc)
            self._unidentifiable.add(key)
            return None

        self._identities[key] = resolved
        return resolved

    async def read_price(
        self,
        chain: str,
        address: str,
        base_address: str,
        quote_address: str,
        block_tag: str = "latest",
    ) -> ChainPrice | None:
        """Read a pool's live price, oriented so ``base_address`` is the base.

        The chain reports token1-per-token0 in its own ordering, which has
        nothing to do with which side a route treats as its base, so the
        result is inverted when they disagree.  ``block_tag`` pins the read
        to one block; identity is read at latest, since it never changes.
        """
        identified = await self.identity(chain, address)
        if identified is None:
            return None

        base = base_address.lower()
        quote = quote_address.lower()
        if identified.token0 == base and identified.token1 == quote:
            inverted = False
        elif identified.token0 == quote and identified.token1 == base:
            inverted = True
        else:
            logger.debug(
                "%s: chain tokens %s/%s do not match route %s/%s",
                address,
                identified.token0,
                identified.token1,
                base,
                quote,
            )
            return None

        selector = (
            SELECTOR_GET_RESERVES
            if identified.kind in ("v2", "solidly")
            else SELECTOR_SLOT0
        )
        try:
            raw = await self.call(chain, address, selector, block_tag=block_tag)
            if identified.kind in ("v2", "solidly"):
                reserve0, reserve1, _ = decode_reserves(raw)
                price = price_from_reserves(
                    reserve0, reserve1, identified.decimals0, identified.decimals1
                )
                human0 = reserve0 / 10**identified.decimals0
                human1 = reserve1 / 10**identified.decimals1
                reserve_base, reserve_quote = (
                    (human1, human0) if inverted else (human0, human1)
                )
            else:
                sqrt_price_x96, _ = decode_slot0(raw)
                price = price_from_sqrt_price_x96(
                    sqrt_price_x96, identified.decimals0, identified.decimals1
                )
                reserve_base = reserve_quote = None
        except (RpcError, ValueError) as exc:
            logger.debug("price read failed for %s: %s", address, exc)
            return None

        return ChainPrice(
            chain=chain,
            address=address,
            kind=identified.kind,
            price_native=(1.0 / price) if inverted else price,
            reserve_base=reserve_base,
            reserve_quote=reserve_quote,
            stable=identified.stable,
            factory=identified.factory,
            fee_bps=identified.fee_bps,
            observed_at=time.time(),
        )

    async def read_prices(
        self, requests: list[tuple[str, str, str, str]], block_tag: str = "latest"
    ) -> dict[str, ChainPrice]:
        """Read many pools concurrently, keyed by ``chain:address``.

        Failures are dropped rather than raised: one unreadable pool must
        not stop the rest of a cycle from being confirmed.
        """
        if not requests:
            return {}
        results = await asyncio.gather(
            *(
                self.read_price(chain, address, base, quote, block_tag=block_tag)
                for chain, address, base, quote in requests
            ),
            return_exceptions=True,
        )
        prices: dict[str, ChainPrice] = {}
        for (chain, address, _, _), result in zip(requests, results):
            if isinstance(result, ChainPrice):
                prices[f"{chain}:{address.lower()}"] = result
            elif isinstance(result, BaseException):
                logger.debug("read_price raised for %s: %s", address, result)
        return prices


def _is_rate_limited(body: object) -> bool:
    """Detect a rate-limit response, which arrives as a JSON-RPC error."""
    entries = body if isinstance(body, list) else [body]
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        error = entry.get("error")
        if isinstance(error, dict):
            message = str(error.get("message", "")).lower()
            if "rate" in message or "limit" in message or "too many" in message:
                return True
    return False
