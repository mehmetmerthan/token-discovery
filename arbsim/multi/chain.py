"""BSC for the scanner: every pool's state each second, and quotes in batches.

Both go through Multicall3 (``arbsim.multi.multicall``): the pools' ``slot0``
or ``getReserves`` in one call at one block, and the quoter's answer for
every size and route that needs one in another.  The encodings and the
pricing are the live path's own (``arbsim.exchanges.evm_rpc``,
``arbsim.live.dex_quote``); only the transport is batched.

A pool is quoted only by a contract that belongs to the pool's own factory:
the quoter (V3) or router (V2) is asked ``factory()`` once and compared with
the factory the pool reports, as ``EvmTrader.verified_router`` does before a
send.  A quoter of another deployment answers confidently about a different
pool (the -4,032 bps "disagreement" on TUT), so a pool no verified contract
covers is priced from its state alone and never paper-traded.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass

from ..exchanges.evm_rpc import (
    SELECTOR_FACTORY,
    SELECTOR_GET_RESERVES,
    SELECTOR_SLOT0,
    RpcError,
    decode_address,
    decode_reserves,
    decode_slot0,
    price_from_reserves,
    price_from_sqrt_price_x96,
)
from ..live.dex_quote import (
    PANCAKE_V3_QUOTERS,
    ROUTERS,
    decode_amounts_out,
    encode_get_amounts_out,
    encode_quote_exact_input_single,
)
from .multicall import Call, multicall

logger = logging.getLogger(__name__)

UNISWAP_V3_QUOTER_BSC = "0x78D78E420Da98ad378D7799bE8f4AF69033EB077"
"""Uniswap's QuoterV2 on BNB Chain.  Its ``factory()`` answered
0xdb1d10011ad0ff90774d0c6bb92e5c5c8b4461f7 on 2026-10-02, the factory of every
Uniswap pool in the universe; the trader swaps through Uniswap's
SwapRouter02 on BSC, which names the same factory."""

QUOTERS: dict[tuple[str, str], str] = {
    ("bsc", "v3", "pancakeswap"): PANCAKE_V3_QUOTERS["bsc"],
    ("bsc", "v3", "uniswap"): UNISWAP_V3_QUOTER_BSC,
    ("bsc", "v2", "pancakeswap"): ROUTERS[("bsc", "pancakeswap")],
}
"""(chain, family, dex) -> the contract that prices that family's pools."""

CHUNK = 250
"""Pool reads per multicall: a ``slot0`` costs a few thousand gas, far under
any node's gas cap for an eth_call."""
QUOTE_CHUNK = 60
"""Quotes per multicall: a quoter call simulates a swap, 100-200k gas each,
so a batch stays near 10M gas."""


@dataclass(frozen=True)
class PoolKey:
    """What reading and quoting a pool needs, fixed for the session."""

    address: str
    kind: str
    dex: str
    token0: str
    token1: str
    decimals0: int
    decimals1: int
    fee_bps: float | None
    factory: str


def pool_key(spec: dict) -> PoolKey | None:
    """The pool of a route, ordered as the pool orders its tokens: ``token0``
    is the lower address on every Uniswap-style deployment."""
    if spec.get("kind") not in ("v2", "v3") or spec.get("base_decimals") is None:
        return None
    base, quote = spec["base_address"].lower(), spec["quote_address"].lower()
    if int(base, 16) < int(quote, 16):
        token0, token1, d0, d1 = base, quote, spec["base_decimals"], spec["quote_decimals"]
    else:
        token0, token1, d0, d1 = quote, base, spec["quote_decimals"], spec["base_decimals"]
    return PoolKey(address=spec["pool"].lower(), kind=spec["kind"], dex=str(spec.get("dex") or "").lower(),
                   token0=token0, token1=token1, decimals0=int(d0), decimals1=int(d1),
                   fee_bps=spec.get("fee_bps"), factory=str(spec.get("pool_factory") or "").lower())


@dataclass
class PoolState:
    """One pool at one block."""

    key: PoolKey
    block: int
    observed_at: float
    price01: float
    """token1 per token0, in whole tokens."""
    sqrt_price_x96: int | None = None
    reserve0: int | None = None
    reserve1: int | None = None

    def price_native(self, base_address: str) -> float:
        """Quote tokens per base token, for a route with this base."""
        if base_address.lower() == self.key.token0:
            return self.price01
        return 1.0 / self.price01 if self.price01 > 0 else 0.0

    def reserves(self, base_address: str) -> tuple[float | None, float | None]:
        """(base, quote) in whole tokens for a V2 pair; (None, None) for V3."""
        if self.reserve0 is None or self.reserve1 is None:
            return None, None
        r0 = self.reserve0 / 10 ** self.key.decimals0
        r1 = self.reserve1 / 10 ** self.key.decimals1
        return (r0, r1) if base_address.lower() == self.key.token0 else (r1, r0)


def decode_state(key: PoolKey, block: int, data: str, now: float) -> PoolState | None:
    """A pool's ``slot0`` or ``getReserves`` answer as a price."""
    try:
        if key.kind == "v3":
            sqrt_price, _ = decode_slot0(data)
            if sqrt_price <= 0:
                return None
            price = price_from_sqrt_price_x96(sqrt_price, key.decimals0, key.decimals1)
            return PoolState(key, block, now, price, sqrt_price_x96=sqrt_price)
        r0, r1, _ = decode_reserves(data)
        if r0 <= 0 or r1 <= 0:
            return None
        return PoolState(key, block, now, price_from_reserves(r0, r1, key.decimals0, key.decimals1),
                         reserve0=r0, reserve1=r1)
    except (ValueError, ZeroDivisionError):
        return None


@dataclass(frozen=True)
class QuoteRequest:
    key: PoolKey
    token_in: str
    amount_in_raw: int

    @property
    def token_out(self) -> str:
        return self.key.token1 if self.token_in.lower() == self.key.token0 else self.key.token0


@dataclass
class QuoteAnswer:
    amount_out_raw: int
    price01_after: float | None
    """The pool's price after this swap alone (token1 per token0): from the
    quoter's ``sqrtPriceX96After`` on a V3 pool, from the reserves on a V2 one."""
    block: int


def quoter_for(key: PoolKey) -> str | None:
    return QUOTERS.get(("bsc", key.kind, key.dex))


def quote_call(request: QuoteRequest) -> Call | None:
    key = request.key
    quoter = quoter_for(key)
    if quoter is None or request.amount_in_raw <= 0:
        return None
    if key.kind == "v3":
        if key.fee_bps is None:
            return None
        data = encode_quote_exact_input_single(request.token_in, request.token_out, request.amount_in_raw,
                                               int(round(key.fee_bps * 100.0)))
        return Call(quoter, data)
    return Call(quoter, encode_get_amounts_out(request.amount_in_raw, [request.token_in, request.token_out]))


def v2_price_after(state: PoolState, request: QuoteRequest, amount_out_raw: int) -> float | None:
    """A V2 pair's price after a swap: its reserves moved by exactly the swap."""
    if state.reserve0 is None or state.reserve1 is None:
        return None
    r0, r1 = state.reserve0, state.reserve1
    if request.token_in.lower() == state.key.token0:
        r0, r1 = r0 + request.amount_in_raw, r1 - amount_out_raw
    else:
        r0, r1 = r0 - amount_out_raw, r1 + request.amount_in_raw
    if r0 <= 0 or r1 <= 0:
        return None
    return price_from_reserves(r0, r1, state.key.decimals0, state.key.decimals1)


def decode_quote(request: QuoteRequest, data: str, state: PoolState | None) -> tuple[int, float | None] | None:
    try:
        if request.key.kind == "v3":
            body = data[2:]
            amount_out = int(body[:64], 16)
            sqrt_after = int(body[64:128], 16) if len(body) >= 128 else 0
            after = (price_from_sqrt_price_x96(sqrt_after, request.key.decimals0, request.key.decimals1)
                     if sqrt_after > 0 else None)
            return amount_out, after
        amount_out = decode_amounts_out(data, expected=2)[-1]
        return amount_out, (v2_price_after(state, request, amount_out) if state is not None else None)
    except (ValueError, ZeroDivisionError):
        return None


class PoolReader:
    """``await reader.read(keys)`` and ``await reader.quote(requests)`` on one chain."""

    def __init__(self, rpc, chain: str = "bsc") -> None:
        self.rpc = rpc
        self.chain = chain
        self.verified: dict[str, str] = {}
        """quoter/router address -> the factory it answered with."""
        self.latest: dict[str, PoolState] = {}
        self.reads = 0
        self.failures = 0

    async def verify_quoters(self) -> dict[str, str]:
        """Ask each quoter and router which factory it belongs to."""
        for address in set(QUOTERS.values()):
            try:
                self.verified[address.lower()] = decode_address(
                    await self.rpc.call(self.chain, address, SELECTOR_FACTORY)).lower()
            except (RpcError, ValueError) as exc:
                logger.warning("quoter %s factory unread: %s", address, exc)
        return self.verified

    def quotable(self, key: PoolKey) -> bool:
        """A verified contract of the pool's own factory can price it."""
        quoter = quoter_for(key)
        return bool(quoter and key.factory and self.verified.get(quoter.lower()) == key.factory
                    and (key.kind != "v3" or key.fee_bps is not None))

    async def read(self, keys: list[PoolKey]) -> int:
        """Every pool's state, each chunk at one block, the chunks sent at
        once; returns the newest block.  ``latest`` holds each pool's newest
        state; a failed chunk leaves its pools as they were and raises
        nothing -- their age shows it."""
        chunks = [keys[start:start + CHUNK] for start in range(0, len(keys), CHUNK)]
        blocks = await asyncio.gather(*(self._read_chunk(chunk) for chunk in chunks))
        return max(blocks, default=0)

    async def _read_chunk(self, chunk: list[PoolKey]) -> int:
        calls = [Call(k.address, SELECTOR_SLOT0 if k.kind == "v3" else SELECTOR_GET_RESERVES) for k in chunk]
        try:
            block, answers = await multicall(self.rpc, self.chain, calls)
        except (RpcError, ValueError, OSError, asyncio.TimeoutError) as exc:
            self.failures += 1
            logger.debug("pool read failed: %s", exc)
            return 0
        now = time.time()
        self.reads += 1
        for key, (ok, data) in zip(chunk, answers):
            if not ok:
                continue
            state = decode_state(key, block, data, now)
            if state is not None:
                previous = self.latest.get(key.address)
                if previous is None or previous.block <= block:
                    self.latest[key.address] = state
        return block

    async def quote(self, requests: list[QuoteRequest]) -> list[QuoteAnswer | None]:
        """The pools' own answers to these swaps, all at one block per chunk."""
        out: list[QuoteAnswer | None] = [None] * len(requests)
        indexed = [(i, quote_call(r)) for i, r in enumerate(requests)
                   if self.quotable(r.key)]
        indexed = [(i, call) for i, call in indexed if call is not None]
        chunks = [indexed[start:start + QUOTE_CHUNK] for start in range(0, len(indexed), QUOTE_CHUNK)]

        async def one(chunk: list) -> None:
            try:
                block, answers = await multicall(self.rpc, self.chain, [call for _, call in chunk])
            except (RpcError, ValueError, OSError, asyncio.TimeoutError) as exc:
                self.failures += 1
                logger.debug("quote batch failed: %s", exc)
                return
            for (i, _), (ok, data) in zip(chunk, answers):
                if not ok:
                    continue
                decoded = decode_quote(requests[i], data, self.latest.get(requests[i].key.address))
                if decoded is not None and decoded[0] > 0:
                    out[i] = QuoteAnswer(amount_out_raw=decoded[0], price01_after=decoded[1], block=block)

        await asyncio.gather(*(one(chunk) for chunk in chunks))
        return out


def log_move(before: float, after: float) -> float:
    """``log(after / before)``, zero when either is not a price."""
    if before > 0 and after > 0:
        return math.log(after / before)
    return 0.0
