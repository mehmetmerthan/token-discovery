"""Reject tokens that charge a fee on transfer.

The day-one run's single largest apparent winner was GIGGLE: $168.26 booked
across 190 trades, 76% of all taker profit, from a gap that cleared cost in
100% of 4,318 cycles and never once closed.  It was not an opportunity.
GIGGLE's contract returns ``buyTotalFees() == sellTotalFees() == 5`` on the
standard anti-whale template, which computes ``fees = amount * 5 / 100`` --
a 5% tax each way.  Five hundred basis points on the pool leg exceeds the
widest gap the token ever showed (488 bps), so every one of those trades
would have lost money.  The gap was still 220 bps open two days later, while
uncontested controls sat at 0.0 and 15.8 bps.

A taxed token manufactures a permanent phantom edge exactly the size of its
tax, because the quoted price and the executable price differ by that much
forever.  Worse, the phantom edge looks *ideal* to a screener: always
present, never closing, far above cost.  Without this screen the ranking
puts such a token first -- GIGGLE scored 1326, thirteen times the runner-up.

Tokens are dropped rather than cost-adjusted.  A 5% tax is an order of
magnitude past any edge we observe, so there is no trade size at which the
route works, and modelling asymmetric buy/sell taxes through an AMM to
arrive at "still hopeless" would be effort spent to reach the same answer.

Absence of a public getter is weaker evidence than its presence: a tax can
be implemented without exposing one.  This is a cheap screen that removes a
known, common failure mode, not a proof of safety -- which is why the
demonstrated-edge gate and the persistence check both still matter.
"""

from __future__ import annotations

import asyncio
import logging

from ..core.models import Route

logger = logging.getLogger(__name__)

# View functions that taxed tokens commonly expose.  Drawn from the templates
# in circulation on BSC and Base, where this pattern is most common.
TAX_SIGNATURES: tuple[str, ...] = (
    "_taxFee()",
    "taxFee()",
    "_liquidityFee()",
    "liquidityFee()",
    "buyTax()",
    "sellTax()",
    "buyTotalFees()",
    "sellTotalFees()",
    "totalFees()",
    "_totalFees()",
    "marketingFee()",
    "swapFee()",
    "_feeRate()",
    "transferFee()",
)

# A tax is a small integer (percent) or a basis-point figure.  A larger
# return is some unrelated function that happens to collide on four bytes,
# and treating it as a fee would drop a good route.
MAX_PLAUSIBLE_TAX = 10_000


def keccak256(data: bytes) -> bytes:
    """Keccak-256 as Ethereum uses it, which is not NIST SHA3-256."""
    try:
        from eth_hash.auto import keccak

        return keccak(data)
    except ImportError:  # pragma: no cover - exercised by whichever is installed
        from Crypto.Hash import keccak as _keccak

        digest = _keccak.new(digest_bits=256)
        digest.update(data)
        return digest.digest()


def selector(signature: str) -> str:
    """The 4-byte function selector for a Solidity signature."""
    return "0x" + keccak256(signature.encode()).hex()[:8]


class TransferTaxScreen:
    """Probes route tokens for transfer fees and reports which are taxed."""

    def __init__(self, rpc) -> None:
        self.rpc = rpc
        self.cache: dict[tuple[str, str], dict[str, int]] = {}
        self.probes = 0

    async def taxes_for(self, chain: str, address: str) -> dict[str, int]:
        """Fee getters this token answers, by signature. Empty means clean."""
        key = (chain, address.lower())
        if key in self.cache:
            return self.cache[key]

        found: dict[str, int] = {}
        for signature in TAX_SIGNATURES:
            try:
                raw = await self.rpc.call(chain, address, selector(signature))
            except Exception:  # noqa: BLE001 - an absent function reverts, which is a pass
                continue
            self.probes += 1
            if not raw or raw == "0x":
                continue
            try:
                value = int(raw[2:66], 16)
            except ValueError:
                continue
            if 0 < value <= MAX_PLAUSIBLE_TAX:
                found[signature] = value
        self.cache[key] = found
        return found

    async def screen(self, routes: list[Route]) -> tuple[list[Route], dict]:
        """Split routes into those whose token is clean and those that are not.

        Only the traded token is probed, not the pool's counterparty: a tax
        on WBNB or USDT would be news, and the counterparty is shared across
        many routes where a false positive would be expensive.
        """
        if self.rpc is None:
            return routes, {}

        wanted: dict[tuple[str, str], None] = {}
        for route in routes:
            address = route.pool.base_address
            chain = route.pool.chain_id
            if address and self.rpc.supports(chain):
                wanted[(chain, address.lower())] = None

        if not wanted:
            return routes, {}

        logger.info("probing %d tokens for transfer taxes", len(wanted))
        await asyncio.gather(
            *(self.taxes_for(chain, address) for chain, address in wanted)
        )

        kept: list[Route] = []
        rejected: dict[str, dict[str, int]] = {}
        for route in routes:
            address = route.pool.base_address
            chain = route.pool.chain_id
            taxes = self.cache.get((chain, (address or "").lower()), {})
            if taxes:
                rejected[route.token_symbol] = taxes
                logger.info(
                    "dropping %s on %s: transfer tax %s",
                    route.token_symbol,
                    chain,
                    taxes,
                )
                continue
            kept.append(route)
        return kept, rejected
