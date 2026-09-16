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
from ..exchanges.evm_rpc import RpcReverted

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

# Every ERC-20 answers decimals().  Asking it first separates "this token has
# no fee getters" from "we could not reach this token at all", which the fee
# probes alone cannot distinguish: an absent function and a dead endpoint
# both just raise.  Without the control call a failing RPC would silently
# certify every token as clean.
SELECTOR_DECIMALS = "0x313ce567"

# Tokens probed at once. Each costs up to 15 sequential eth_calls, so this is
# the knob that decides whether the burst is ~120 calls in flight or ~1,200.
MAX_CONCURRENT_PROBES = 8

# Unreachable tokens are retried before being refused, because a public
# endpoint blinking must not cost a day of observation.
PROBE_RETRIES = 2
PROBE_RETRY_DELAY_SECONDS = 3.0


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
        self.cache: dict[tuple[str, str], dict[str, int] | None] = {}
        self.probes = 0
        self.unreachable = 0
        """Tokens whose control call failed, so no probe was possible."""
        self.unverifiable = 0
        """Routes dropped because their token could not be checked at all."""
        self.last_error: str = ""
        """Why the most recent probe failed, so an outage can be named."""

    async def taxes_for(self, chain: str, address: str) -> dict[str, int] | None:
        """Fee getters this token answers, by signature.

        ``{}`` means probed and clean.  ``None`` means the token could not be
        probed at all, which is a different answer and must not be collapsed
        into the first: an absent function and an unreachable endpoint both
        raise, so treating them alike certifies what was never seen.

        One batched request per token rather than fifteen separate ones.  At
        fifteen apiece a route set is well over a thousand calls, and public
        endpoints answered that burst inconsistently -- two runs lost their
        first minute to every token coming back unverifiable while the same
        endpoints tested healthy at 200 ms.  ``decimals()`` rides along in
        the same batch as the control: if it answers, the node reached the
        contract, so a missing fee getter is a real absence.
        """
        key = (chain, address.lower())
        if key in self.cache:
            return self.cache[key]

        selectors = [SELECTOR_DECIMALS] + [selector(sig) for sig in TAX_SIGNATURES]
        try:
            answers = await self.rpc.call_batch(chain, address, selectors)
        except Exception as exc:  # noqa: BLE001 - nothing was learned
            self.unreachable += 1
            self.last_error = f"{type(exc).__name__}: {exc}"
            logger.debug("probe failed for %s on %s: %s", address, chain, exc)
            self.cache[key] = None
            return None

        control, fees = answers[0], answers[1:]
        if control is None or not control or control == "0x":
            # The contract did not answer the one call every ERC-20 answers,
            # so its silence on the fee getters says nothing either.
            self.unreachable += 1
            self.last_error = "decimals() did not answer"
            self.cache[key] = None
            return None

        found: dict[str, int] = {}
        for signature, raw in zip(TAX_SIGNATURES, fees):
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

        A route that *cannot* be probed is refused rather than trusted.  The
        earlier version tested ``if taxes:`` against a default of ``{}``, so
        a route with no recorded base address was never probed and then read
        as clean.  GIGGLE had two routes; the one carrying an address was
        correctly dropped, the one without slipped through and traded twenty
        times on a 5% tax.  A safety screen has to fail closed, and "checked
        and clean" has to be a different answer from "not checked".
        """
        if self.rpc is None:
            return routes, {}

        wanted: dict[tuple[str, str], None] = {}
        for route in routes:
            address = route.pool.base_address
            chain = route.pool.chain_id
            if address and self.rpc.supports(chain):
                wanted[(chain, address.lower())] = None

        # No early return when ``wanted`` is empty. Nothing to probe does not
        # mean nothing to reject -- it usually means the opposite, that every
        # route lacks the address the probe needs. Returning here would have
        # been a third way to pass a token the screen never looked at.
        if wanted:
            logger.info("probing %d tokens for transfer taxes", len(wanted))
            # Bounded, because failing closed only helps if we do not cause
            # the failure ourselves. Unbounded, this fires 14 eth_calls per
            # token -- roughly 1,200 at once -- and public endpoints throttle
            # partway through. Every throttled probe is now a dropped route,
            # so an unbounded burst would reject most of the universe for no
            # reason. Fixing the screen and fixing the load it creates are
            # the same fix.
            limiter = asyncio.Semaphore(MAX_CONCURRENT_PROBES)

            async def probe(chain: str, address: str) -> None:
                async with limiter:
                    await self.taxes_for(chain, address)

            await asyncio.gather(
                *(probe(chain, address) for chain, address in wanted)
            )

            # Retry what could not be reached. Refusing an unverifiable
            # token is right; refusing it because a public endpoint blinked
            # is not. One run hit an outage during this pass and every one
            # of 119 routes came back unverifiable within a single second
            # -- the screen was correct and the whole run was still lost.
            # A transient failure deserves another look before it costs a
            # day of observation.
            for attempt in range(PROBE_RETRIES):
                stale = [key for key, value in self.cache.items() if value is None]
                if not stale:
                    break
                logger.info(
                    "retrying %d unreachable token(s), attempt %d of %d",
                    len(stale),
                    attempt + 1,
                    PROBE_RETRIES,
                )
                await asyncio.sleep(PROBE_RETRY_DELAY_SECONDS * (attempt + 1))
                for key in stale:
                    del self.cache[key]
                await asyncio.gather(
                    *(probe(chain, address) for chain, address in stale)
                )

        kept: list[Route] = []
        rejected: dict[str, dict[str, int]] = {}
        for route in routes:
            address = route.pool.base_address
            chain = route.pool.chain_id

            if not address:
                self.unverifiable += 1
                logger.info(
                    "dropping %s on %s: no token address to probe",
                    route.token_symbol,
                    chain,
                )
                rejected[route.token_symbol] = {"unverifiable": 0}
                continue
            if not self.rpc.supports(chain):
                # Non-EVM venues have no reader. Their routes are already
                # unconfirmable and so untradeable by default; dropping them
                # here would double-count that, and keeping them changes
                # nothing about whether they can trade.
                kept.append(route)
                continue

            taxes = self.cache.get((chain, address.lower()))
            if taxes is None:
                self.unverifiable += 1
                logger.info(
                    "dropping %s on %s: could not probe %s for a transfer tax",
                    route.token_symbol,
                    chain,
                    address,
                )
                rejected[route.token_symbol] = {"unverifiable": 0}
                continue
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
