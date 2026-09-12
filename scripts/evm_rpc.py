"""Minimal EVM JSON-RPC pool reader.

Reads AMM pool state straight from the chain, so that a data feed's prices
can be checked against ground truth.

This lives in ``scripts/`` and not in ``arbsim/`` on purpose.  It exists to
answer one question -- how far behind the chain is the DexScreener feed, and
does the arbitrage edge survive being priced from the chain instead?  Only
if the answer says so does an RPC reader belong in the simulator proper, at
which point it gets promoted here into ``arbsim/exchanges/`` with the rest
of the tested code.  Nothing in ``arbsim/`` imports this.

Two pool shapes cover every EVM venue in the current candidate set:

``getReserves()``
    Uniswap V2 and its forks (PancakeSwap V2), plus Solidly forks such as
    Aerodrome.  Returns the two token balances; the price is their ratio,
    which is exactly the conservation function of Eq. (1).  Solidly returns
    ``uint256`` where Uniswap returns ``uint112``, but both ABI-encode to
    three 32-byte words, so one decoder handles both.

``slot0()``
    Uniswap V3 and its forks (PancakeSwap V3).  Returns ``sqrtPriceX96``,
    from which the price is recovered directly.  This is the number the
    simulator cannot currently see: for concentrated pools it approximates
    depth from TVL and takes the *feed's* price on trust, so reading
    ``slot0`` tests both the staleness and that approximation.

Public endpoints are used with rotation.  A single endpoint rate-limits
after a handful of batched calls, which would otherwise silently turn into
gaps in the measurement.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field

import aiohttp

logger = logging.getLogger(__name__)

# Function selectors, first four bytes of the keccak hash of the signature.
SELECTOR_GET_RESERVES = "0x0902f1ac"
SELECTOR_SLOT0 = "0x3850c7bd"
SELECTOR_TOKEN0 = "0x0dfe1681"
SELECTOR_TOKEN1 = "0xd21220a7"
SELECTOR_DECIMALS = "0x313ce567"

TWO_POW_96 = 1 << 96
TWO_POW_192 = 1 << 192

# Verified reachable; the first entry of each list is tried first and the
# rest are rotated through on rate limits or transport errors.
PUBLIC_ENDPOINTS: dict[str, tuple[str, ...]] = {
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
}


class RpcError(RuntimeError):
    """A JSON-RPC call failed on every available endpoint."""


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
    later fields -- PancakeSwap V3 widens ``feeProtocol`` from ``uint8`` to
    ``uint32`` -- but each field still occupies its own padded word, so the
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

    This is Eq. (2) with the decimal scaling that raw on-chain integers
    require.
    """
    if reserve0 <= 0 or reserve1 <= 0:
        raise ValueError(f"non-positive reserves: {reserve0}, {reserve1}")
    human0 = reserve0 / 10**decimals0
    human1 = reserve1 / 10**decimals1
    return human1 / human0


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
# Transport
# ---------------------------------------------------------------------------


@dataclass
class PoolIdentity:
    """The static facts about a pool, read once and cached."""

    chain: str
    address: str
    token0: str
    token1: str
    decimals0: int
    decimals1: int
    kind: str
    """``v2`` if the pool answers getReserves, ``v3`` if it answers slot0."""


@dataclass
class PoolReading:
    """One on-chain observation of a pool."""

    chain: str
    address: str
    kind: str
    block_number: int
    price_token1_per_token0: float
    reserve0: int = 0
    reserve1: int = 0
    sqrt_price_x96: int = 0
    tick: int = 0
    observed_at: float = 0.0

    def as_dict(self) -> dict:
        return {
            "chain": self.chain,
            "address": self.address,
            "kind": self.kind,
            "block_number": self.block_number,
            "price_token1_per_token0": self.price_token1_per_token0,
            "reserve0": self.reserve0,
            "reserve1": self.reserve1,
            "sqrt_price_x96": self.sqrt_price_x96,
            "tick": self.tick,
            "observed_at": self.observed_at,
        }


class EvmRpcClient:
    """JSON-RPC client with per-chain endpoint rotation."""

    def __init__(
        self,
        endpoints: dict[str, tuple[str, ...]] | None = None,
        timeout_seconds: float = 15.0,
        user_agent: str = "arbsim-research/1.0",
    ) -> None:
        self.endpoints = dict(endpoints or PUBLIC_ENDPOINTS)
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.headers = {
            "Content-Type": "application/json",
            "User-Agent": user_agent,
        }
        self._cursor: dict[str, int] = {chain: 0 for chain in self.endpoints}
        self._session: aiohttp.ClientSession | None = None
        self.request_count = 0
        self.rotation_count = 0

    async def __aenter__(self) -> EvmRpcClient:
        self._session = aiohttp.ClientSession(
            timeout=self.timeout, headers=self.headers
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _endpoints_for(self, chain: str) -> tuple[str, ...]:
        urls = self.endpoints.get(chain)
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

            if _is_rate_limited(body):
                errors.append(f"{url}: rate limited")
                continue

            if attempt:
                # Stick with whatever answered, so the next call starts there.
                self._cursor[chain] = index
                self.rotation_count += 1
            return body

        raise RpcError(f"all endpoints failed for {chain}: {'; '.join(errors)}")

    async def call(self, chain: str, to: str, data: str) -> str:
        """Single ``eth_call``, returning the raw hex result."""
        body = await self._post(
            chain,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_call",
                "params": [{"to": to, "data": data}, "latest"],
            },
        )
        if not isinstance(body, dict) or "result" not in body:
            raise RpcError(f"eth_call failed for {to}: {body}")
        return body["result"]

    async def block_number(self, chain: str) -> int:
        body = await self._post(
            chain, {"jsonrpc": "2.0", "id": 1, "method": "eth_blockNumber", "params": []}
        )
        if not isinstance(body, dict) or "result" not in body:
            raise RpcError(f"eth_blockNumber failed: {body}")
        return int(body["result"], 16)

    async def batch_call(
        self, chain: str, calls: list[tuple[str, str]], batch_size: int = 4
    ) -> list[str | None]:
        """Several ``eth_call``s, chunked to stay under endpoint limits.

        Public endpoints reject large batches -- a six-call batch already
        drew "over rate limit" during testing -- so requests are chunked
        small and failures return ``None`` for that entry rather than
        aborting the sweep.
        """
        results: list[str | None] = [None] * len(calls)
        for start in range(0, len(calls), batch_size):
            chunk = calls[start : start + batch_size]
            payload = [
                {
                    "jsonrpc": "2.0",
                    "id": start + offset,
                    "method": "eth_call",
                    "params": [{"to": to, "data": data}, "latest"],
                }
                for offset, (to, data) in enumerate(chunk)
            ]
            try:
                body = await self._post(chain, payload)
            except RpcError as exc:
                logger.debug("batch failed on %s: %s", chain, exc)
                continue
            if not isinstance(body, list):
                continue
            for entry in body:
                if not isinstance(entry, dict):
                    continue
                identifier = entry.get("id")
                if isinstance(identifier, int) and "result" in entry:
                    results[identifier] = entry["result"]
        return results

    # -- pool reads ---------------------------------------------------------

    async def identify_pool(self, chain: str, address: str) -> PoolIdentity:
        """Discover a pool's shape, tokens and decimals.

        The shape is probed rather than assumed: whichever of
        ``getReserves`` and ``slot0`` answers tells us which family the pool
        belongs to. That matters because the feed's own version labels are
        unreliable -- it reports none at all for many concentrated pools.
        """
        token0_raw, token1_raw = await asyncio.gather(
            self.call(chain, address, SELECTOR_TOKEN0),
            self.call(chain, address, SELECTOR_TOKEN1),
        )
        token0 = decode_address(token0_raw)
        token1 = decode_address(token1_raw)

        kind = "unknown"
        try:
            reserves_raw = await self.call(chain, address, SELECTOR_GET_RESERVES)
            decode_reserves(reserves_raw)
            kind = "v2"
        except (RpcError, ValueError):
            try:
                slot0_raw = await self.call(chain, address, SELECTOR_SLOT0)
                decode_slot0(slot0_raw)
                kind = "v3"
            except (RpcError, ValueError) as exc:
                raise RpcError(
                    f"{chain}:{address} answers neither getReserves nor slot0"
                ) from exc

        decimals0_raw, decimals1_raw = await asyncio.gather(
            self.call(chain, token0, SELECTOR_DECIMALS),
            self.call(chain, token1, SELECTOR_DECIMALS),
        )
        return PoolIdentity(
            chain=chain,
            address=address,
            token0=token0,
            token1=token1,
            decimals0=decode_uint(decimals0_raw),
            decimals1=decode_uint(decimals1_raw),
            kind=kind,
        )

    async def read_pool(
        self, identity: PoolIdentity, block_number: int = 0
    ) -> PoolReading | None:
        """Take one live reading of a pool's price."""
        import time

        selector = (
            SELECTOR_GET_RESERVES if identity.kind == "v2" else SELECTOR_SLOT0
        )
        try:
            raw = await self.call(identity.chain, identity.address, selector)
        except RpcError as exc:
            logger.debug("read failed for %s: %s", identity.address, exc)
            return None

        try:
            if identity.kind == "v2":
                reserve0, reserve1, _ = decode_reserves(raw)
                price = price_from_reserves(
                    reserve0, reserve1, identity.decimals0, identity.decimals1
                )
                return PoolReading(
                    chain=identity.chain,
                    address=identity.address,
                    kind="v2",
                    block_number=block_number,
                    price_token1_per_token0=price,
                    reserve0=reserve0,
                    reserve1=reserve1,
                    observed_at=time.time(),
                )
            sqrt_price_x96, tick = decode_slot0(raw)
            price = price_from_sqrt_price_x96(
                sqrt_price_x96, identity.decimals0, identity.decimals1
            )
            return PoolReading(
                chain=identity.chain,
                address=identity.address,
                kind="v3",
                block_number=block_number,
                price_token1_per_token0=price,
                sqrt_price_x96=sqrt_price_x96,
                tick=tick,
                observed_at=time.time(),
            )
        except ValueError as exc:
            logger.debug("decode failed for %s: %s", identity.address, exc)
            return None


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
