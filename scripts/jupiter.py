"""Jupiter quote client: executable Solana prices.

The EVM confirmation path reads a pool's reserves and computes the price
itself.  That approach does not transfer to Solana cheaply -- Raydium AMM v4,
Raydium CLMM, Orca Whirlpool and Meteora DLMM each store state in their own
account layout, so four decoders would be needed, each carrying
program-version risk.

Jupiter offers a shortcut that is arguably better than reserves rather than
merely cheaper.  Almost all Solana taker flow routes through it, so its quote
is not another cached price feed -- it is the venue.  And it answers the
question the simulator actually asks: ``quote(input, output, amount)``
returns the *executable* output for a specific size, which is precisely what
:func:`arbsim.core.amm.amount_out` computes from reserves.

Two consequences shape how the result must be read:

* A quote is **routed**, so it is a venue-level price, not a pool-level one.
  Jupiter may route around the pool the feed named.  For deciding whether an
  arbitrage is executable that is the right number; for attributing a
  disagreement to *staleness specifically* it conflates lag with routing.
* A quote is **size-specific**, so it already contains price impact.
  ``priceImpactPct`` is reported alongside, which lets the near-spot price be
  recovered without spending a second request on a tiny quote.

Lives in ``scripts/`` on purpose: measure first, and promote into
``arbsim/exchanges/`` only if the measurement says Jupiter should become the
Solana confirmer.  That is the same discipline the EVM reader went through.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass

import aiohttp

logger = logging.getLogger(__name__)

QUOTE_URL = "https://lite-api.jup.ag/swap/v1/quote"
TOKEN_SEARCH_URL = "https://lite-api.jup.ag/tokens/v2/search"
SOLANA_RPC_URL = "https://api.mainnet-beta.solana.com"

USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_DECIMALS = 6
SOL_MINT = "So11111111111111111111111111111111111111112"

# The free tier will serve a short burst at several requests a second and
# then start returning 429 for a sustained load. Measured the hard way: a
# 10-pool sweep every 12 seconds ran for nine cycles before the allowance
# was exhausted and every subsequent quote failed. The sustained rate is
# therefore set low, and a 429 triggers a cooldown rather than a retry into
# the same wall.
DEFAULT_RATE_PER_SECOND = 0.5
RATE_LIMIT_COOLDOWN_SECONDS = 20.0


class JupiterError(RuntimeError):
    """A quote or metadata lookup failed."""


@dataclass(frozen=True)
class Quote:
    """One executable quote, with everything needed to interpret it."""

    input_mint: str
    output_mint: str
    in_amount_raw: int
    out_amount_raw: int
    in_decimals: int
    out_decimals: int
    price_impact: float
    """Fraction by which the execution price differs from the fair price."""
    context_slot: int
    """Slot the quote was computed against -- a direct freshness signal."""
    route_labels: tuple[str, ...]

    @property
    def in_amount(self) -> float:
        return self.in_amount_raw / 10**self.in_decimals

    @property
    def out_amount(self) -> float:
        return self.out_amount_raw / 10**self.out_decimals

    @property
    def executable_price(self) -> float:
        """Output units per input unit, as actually executable at this size.

        This is the number a taker would really receive, price impact and
        routing included.
        """
        if self.in_amount <= 0:
            return 0.0
        return self.out_amount / self.in_amount

    @property
    def spot_price(self) -> float:
        """Executable price with this trade's own impact removed.

        Recovering the near-spot price this way avoids spending a second
        request on a deliberately tiny quote.  Guarded against a reported
        impact of 100% or more, which would make the division meaningless.
        """
        if self.price_impact >= 1.0 or self.price_impact <= -1.0:
            return self.executable_price
        return self.executable_price / (1.0 - self.price_impact)


class JupiterClient:
    """Rate-limited async client over Jupiter's public quote API."""

    def __init__(
        self,
        rate_per_second: float = DEFAULT_RATE_PER_SECOND,
        timeout_seconds: float = 15.0,
        max_retries: int = 2,
        user_agent: str = "arbsim-research/1.0",
    ) -> None:
        self.rate = rate_per_second
        self.timeout = aiohttp.ClientTimeout(total=timeout_seconds)
        self.max_retries = max_retries
        self.headers = {"User-Agent": user_agent, "Accept": "application/json"}
        self._lock = asyncio.Lock()
        self._next_allowed = 0.0
        self.rate_limited_count = 0
        self._decimals: dict[str, int] = {
            USDC_MINT: USDC_DECIMALS,
            SOL_MINT: 9,
        }
        self._session: aiohttp.ClientSession | None = None
        self.request_count = 0
        self.failure_count = 0

    async def __aenter__(self) -> JupiterClient:
        self._session = aiohttp.ClientSession(
            timeout=self.timeout, headers=self.headers
        )
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    async def _throttle(self) -> None:
        """Space requests out, serialising so bursts cannot slip through."""
        async with self._lock:
            loop = asyncio.get_running_loop()
            now = loop.time()
            wait = self._next_allowed - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = loop.time()
            self._next_allowed = now + 1.0 / self.rate

    async def _cool_down(self) -> None:
        """Push the next allowed request well into the future after a 429.

        Retrying straight into an exhausted allowance just burns more of it;
        the whole client pauses instead.
        """
        async with self._lock:
            loop = asyncio.get_running_loop()
            self.rate_limited_count += 1
            self._next_allowed = max(
                self._next_allowed, loop.time() + RATE_LIMIT_COOLDOWN_SECONDS
            )

    async def _get(self, url: str, params: dict | None = None) -> object:
        if self._session is None:
            raise RuntimeError("JupiterClient must be used as an async context manager")
        last: str = ""
        for attempt in range(self.max_retries + 1):
            await self._throttle()
            try:
                self.request_count += 1
                async with self._session.get(url, params=params) as response:
                    if response.status == 429:
                        last = "429"
                        await self._cool_down()
                        continue
                    if response.status >= 400:
                        body = (await response.text())[:120]
                        raise JupiterError(f"HTTP {response.status}: {body}")
                    return await response.json(content_type=None)
            except JupiterError:
                raise
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                last = f"{type(exc).__name__}"
                await asyncio.sleep(0.5 * (attempt + 1))
        self.failure_count += 1
        raise JupiterError(f"exhausted retries for {url}: {last}")

    async def decimals(self, mint: str) -> int | None:
        """Token decimals, cached. Needed to read raw quote amounts.

        Tries Jupiter's token search first and falls back to the chain's own
        ``getTokenSupply``, so a token Jupiter has not indexed is still
        usable.
        """
        if mint in self._decimals:
            return self._decimals[mint]
        try:
            payload = await self._get(TOKEN_SEARCH_URL, {"query": mint})
            entries = payload if isinstance(payload, list) else [payload]
            for entry in entries:
                if not isinstance(entry, dict):
                    continue
                if entry.get("id") == mint or entry.get("address") == mint:
                    value = entry.get("decimals")
                    if isinstance(value, int):
                        self._decimals[mint] = value
                        return value
            if entries and isinstance(entries[0], dict):
                value = entries[0].get("decimals")
                if isinstance(value, int):
                    self._decimals[mint] = value
                    return value
        except JupiterError as exc:
            logger.debug("token search failed for %s: %s", mint, exc)

        value = await self._decimals_from_chain(mint)
        if value is not None:
            self._decimals[mint] = value
        return value

    async def _decimals_from_chain(self, mint: str) -> int | None:
        """Read decimals from the mint account itself."""
        if self._session is None:
            return None
        try:
            async with self._session.post(
                SOLANA_RPC_URL,
                json={
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "getTokenSupply",
                    "params": [mint],
                },
            ) as response:
                if response.status >= 400:
                    return None
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None
        # Each level is checked rather than defaulted: a present-but-null
        # ``result`` is a real response shape, and `.get(k, {})` returns the
        # null rather than the default, so chaining would raise.
        node: object = body
        for key in ("result", "value", "decimals"):
            if not isinstance(node, dict):
                return None
            node = node.get(key)
        return node if isinstance(node, int) else None

    async def current_slot(self) -> int:
        """Latest confirmed slot, for comparison against a quote's own slot."""
        if self._session is None:
            return 0
        try:
            async with self._session.post(
                SOLANA_RPC_URL,
                json={"jsonrpc": "2.0", "id": 1, "method": "getSlot", "params": []},
            ) as response:
                body = await response.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return 0
        value = (body or {}).get("result") if isinstance(body, dict) else None
        return value if isinstance(value, int) else 0

    async def quote(
        self,
        input_mint: str,
        output_mint: str,
        amount_raw: int,
        slippage_bps: int = 50,
    ) -> Quote | None:
        """Fetch one executable quote. Returns None if it cannot be priced."""
        if amount_raw <= 0:
            return None
        in_decimals, out_decimals = await asyncio.gather(
            self.decimals(input_mint), self.decimals(output_mint)
        )
        if in_decimals is None or out_decimals is None:
            logger.debug("unknown decimals for %s/%s", input_mint, output_mint)
            return None

        try:
            payload = await self._get(
                QUOTE_URL,
                {
                    "inputMint": input_mint,
                    "outputMint": output_mint,
                    "amount": str(amount_raw),
                    "slippageBps": str(slippage_bps),
                },
            )
        except JupiterError as exc:
            logger.debug("quote failed %s->%s: %s", input_mint, output_mint, exc)
            return None
        if not isinstance(payload, dict):
            return None

        try:
            out_amount = int(payload["outAmount"])
            in_amount = int(payload["inAmount"])
        except (KeyError, TypeError, ValueError):
            return None
        if out_amount <= 0 or in_amount <= 0:
            return None

        return Quote(
            input_mint=input_mint,
            output_mint=output_mint,
            in_amount_raw=in_amount,
            out_amount_raw=out_amount,
            in_decimals=in_decimals,
            out_decimals=out_decimals,
            price_impact=_to_float(payload.get("priceImpactPct")),
            context_slot=int(_to_float(payload.get("contextSlot"))),
            route_labels=_route_labels(payload),
        )

    async def price_in_usdc(
        self, mint: str, notional_usd: float, price_hint_usd: float
    ) -> Quote | None:
        """Quote roughly ``notional_usd`` of ``mint`` into USDC.

        ``price_hint_usd`` only sizes the request, so a rough value from the
        data feed is sufficient -- the returned quote is what matters.
        """
        if price_hint_usd <= 0 or notional_usd <= 0:
            return None
        decimals = await self.decimals(mint)
        if decimals is None:
            return None
        amount_raw = int((notional_usd / price_hint_usd) * 10**decimals)
        return await self.quote(mint, USDC_MINT, amount_raw)


def _route_labels(payload: dict) -> tuple[str, ...]:
    labels: list[str] = []
    for leg in payload.get("routePlan") or []:
        if isinstance(leg, dict):
            info = leg.get("swapInfo") or {}
            label = info.get("label") or info.get("ammKey")
            if label:
                labels.append(str(label))
    return tuple(labels)


def _to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
