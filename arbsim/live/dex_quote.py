"""What the DEX would actually give us, asked of the DEX.

The simulator prices a swap from ``getReserves()`` and the constant-product
formula.  That is the right model for a Uniswap V2 pool and it has been
checked to floating-point exactness against the paper.  It is still a
*model*, and three things it cannot see are exactly the things that decide
whether a 40 bps edge is real:

* the router's own path -- it may split across pools or hop through an
  intermediate, giving a better price than the single pool we watched;
* fee tiers and hooks the pool advertises but the feed does not expose;
* transfer taxes and rebasing, which change the amount that *arrives*
  rather than the amount the formula says leaves.

``getAmountsOut`` asks the router the same question we will ask it when we
trade, and it is a view call: no signing, no key, no transaction, no risk.
Comparing its answer to our own is the cheapest honest check available, and
it is worth doing before any money moves, because a systematic disagreement
would mean the edge was never there.

V3-style routers use ``QuoterV2.quoteExactInputSingle``, which is not a view
function in the usual sense -- it reverts to return its answer -- but it is
still only ever called, never sent, so the risk is identical.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..exchanges.evm_rpc import RpcError

logger = logging.getLogger(__name__)

# getAmountsOut(uint256,address[]) on the UniswapV2-style router.
SELECTOR_GET_AMOUNTS_OUT = "0xd06ca61f"

# quoteExactInputSingle((address,address,uint256,uint24,uint160)) on QuoterV2.
# The struct form, which Uniswap V3 and PancakeSwap V3 both use. The older
# flat signature exists on QuoterV1 and takes its arguments in a different
# order, so calling the wrong one would decode a fee tier as an amount.
SELECTOR_QUOTE_EXACT_INPUT_SINGLE = "0xc6a5026a"

# getAmountsOut(uint256,(address,address,bool,address)[]) on a Solidly router.
# Aerodrome and Velodrome take an array of Route structs rather than a flat
# address path, because a Solidly factory deploys a stable and a volatile
# pool for the same pair and the hop has to say which. Calling the UniV2
# signature here does not fail cleanly -- it reverts, which at least is
# honest, but quoting the wrong curve would not be.
SELECTOR_SOLIDLY_AMOUNTS_OUT = "0x5509a1ac"

SOLIDLY_ROUTERS: dict[str, str] = {
    "base": "0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43",      # Aerodrome
    "optimism": "0xa062aE8A9c5e11aaA026fc2670B0D65cCc8B2858",  # Velodrome
}

# QuoterV2 per chain. A concentrated pool cannot be priced by a V2 router:
# that router finds a path through *constant product* pools, which are
# different pools with different liquidity. Quoting one and comparing it to
# a model of the other produced a -4,032 bps "disagreement" that was
# entirely an artefact of asking the wrong contract.
V3_QUOTERS: dict[str, str] = {
    # Uniswap's QuoterV2 on BNB Chain: factory() 0xdb1d1001...61f7, the
    # Uniswap V3 factory, asked on 2026-10-02 (PancakeSwap's pools on BSC
    # use PANCAKE_V3_QUOTERS below).
    "bsc": "0x78D78E420Da98ad378D7799bE8f4AF69033EB077",
    "ethereum": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    "base": "0x3d4e44Eb1374240CE5F1B871ab261CD16335B76a",
    "arbitrum": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    "optimism": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
    "polygon": "0x61fFE014bA17989E743c5F6cB21bF9697530B21e",
}

# PancakeSwap runs its own V3 deployment with its own quoter.
PANCAKE_V3_QUOTERS: dict[str, str] = {
    "bsc": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    "base": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    "ethereum": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
    "arbitrum": "0xB048Bbc1Ee6b733FFfCFb9e9CeF7375518e25997",
}

# The canonical V2-style router per chain and DEX. Only these are quoted;
# anything else falls back to the pool model and is labelled as such, which
# is better than quoting the wrong contract and believing the answer.
ROUTERS: dict[tuple[str, str], str] = {
    ("bsc", "pancakeswap"): "0x10ED43C718714eb63d5aA57B78B54704E256024E",
    ("base", "pancakeswap"): "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb",
    ("base", "aerodrome"): "0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43",
    ("ethereum", "uniswap"): "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
    ("arbitrum", "uniswap"): "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
    # JoeRouter02. Verified on chain on 2026-09-21: its factory() and the
    # COQ/WAVAX pool's factory() both answer 0x9ad6c38b...2f0cfa10, and the
    # pool answers getReserves(). COQ was the second-largest profit source
    # of the 16.8-hour run and had never had its depth measured.
    ("avalanche", "traderjoe"): "0x60aE616a2155Ee3d9A68541Ba4544862310933d4",
}


def encode_get_amounts_out(amount_in: int, path: list[str]) -> str:
    """ABI-encode ``getAmountsOut(uint256, address[])``.

    The array is dynamic, so the second argument is an offset (0x40: two
    head words) to a length-prefixed tail. Getting this wrong produces a
    revert rather than a wrong number, which is the failure mode to prefer.
    """
    words = [f"{amount_in:064x}", f"{0x40:064x}", f"{len(path):064x}"]
    for address in path:
        clean = address.lower().removeprefix("0x")
        if len(clean) != 40:
            raise ValueError(f"not an address: {address!r}")
        words.append(clean.rjust(64, "0"))
    return SELECTOR_GET_AMOUNTS_OUT + "".join(words)


def decode_amounts_out(raw: str, expected: int) -> list[int]:
    """Decode the returned ``uint256[]``, checking the length we were given."""
    body = raw[2:] if raw.startswith("0x") else raw
    words = [body[i : i + 64] for i in range(0, len(body) // 64 * 64, 64)]
    if len(words) < 2:
        raise ValueError(f"short getAmountsOut return: {raw!r}")
    length = int(words[1], 16)
    if length != expected or len(words) < 2 + length:
        raise ValueError(
            f"getAmountsOut returned {length} amounts, expected {expected}"
        )
    return [int(word, 16) for word in words[2 : 2 + length]]


@dataclass
class RouterQuote:
    """An executable quote, and how it compares to our own model."""

    amount_in: float
    amount_out: float
    model_out: float
    router: str
    amount_in_raw: int = 0
    amount_out_raw: int = 0
    """The router's own integer answer.  ``amount_out`` is it divided into a
    float for comparison; a plan built from the float and multiplied back
    has lost the digits a double cannot hold, so plans use this."""

    @property
    def disagreement_bps(self) -> float:
        """Router versus model, positive when the router pays more.

        This is the number the exercise exists to produce. A systematic
        negative means our model overstates what we receive, and the edge
        is smaller than every run has claimed.
        """
        if self.model_out <= 0:
            return 0.0
        return (self.amount_out / self.model_out - 1.0) * 10_000.0

    @property
    def price(self) -> float:
        return self.amount_out / self.amount_in if self.amount_in > 0 else 0.0


def router_for(chain: str, dex: str) -> str | None:
    return ROUTERS.get((chain.lower(), dex.lower()))


def solidly_router_for(chain: str) -> str | None:
    return SOLIDLY_ROUTERS.get(chain.lower())


def encode_solidly_amounts_out(
    amount_in: int, token_in: str, token_out: str, stable: bool, factory: str
) -> str:
    """ABI-encode ``getAmountsOut(uint256, Route[])`` for one hop.

    The array is dynamic so the second argument is an offset; the Route
    struct has only static members, so its elements sit inline after the
    length word. ``stable`` and ``factory`` come from the pool itself --
    guessing either would address a different pool with the same pair.
    """
    members = []
    for address in (token_in, token_out):
        clean = address.lower().removeprefix("0x")
        if len(clean) != 40:
            raise ValueError(f"not an address: {address!r}")
        members.append(clean.rjust(64, "0"))
    members.append(f"{1 if stable else 0:064x}")
    clean_factory = factory.lower().removeprefix("0x")
    if len(clean_factory) != 40:
        raise ValueError(f"not a factory address: {factory!r}")
    members.append(clean_factory.rjust(64, "0"))

    words = [f"{amount_in:064x}", f"{0x40:064x}", f"{1:064x}"] + members
    return SELECTOR_SOLIDLY_AMOUNTS_OUT + "".join(words)


def quoter_for(chain: str, dex: str) -> str | None:
    """The concentrated-liquidity quoter for a venue, if we know one."""
    chain = chain.lower()
    if "pancake" in dex.lower():
        return PANCAKE_V3_QUOTERS.get(chain)
    return V3_QUOTERS.get(chain)


def encode_quote_exact_input_single(
    token_in: str, token_out: str, amount_in: int, fee_pips: int
) -> str:
    """ABI-encode QuoterV2's struct argument.

    A struct of static members is encoded inline, in declaration order:
    tokenIn, tokenOut, amountIn, fee, sqrtPriceLimitX96. The limit is zero,
    meaning "no limit", which is what we want for a quote.
    """
    words = []
    for address in (token_in, token_out):
        clean = address.lower().removeprefix("0x")
        if len(clean) != 40:
            raise ValueError(f"not an address: {address!r}")
        words.append(clean.rjust(64, "0"))
    words.append(f"{amount_in:064x}")
    words.append(f"{fee_pips:064x}")
    words.append(f"{0:064x}")
    return SELECTOR_QUOTE_EXACT_INPUT_SINGLE + "".join(words)


def decode_quote_exact_input_single(raw: str) -> int:
    """First return word of QuoterV2 is ``amountOut``."""
    body = raw[2:] if raw.startswith("0x") else raw
    if len(body) < 64:
        raise ValueError(f"short quoter return: {raw!r}")
    return int(body[:64], 16)


async def quote_exact_in(
    rpc,
    chain: str,
    dex: str,
    token_in: str,
    token_out: str,
    amount_in_raw: int,
    decimals_in: int,
    decimals_out: int,
    model_out: float,
    kind: str = "v2",
    fee_bps: float | None = None,
    stable: bool | None = None,
    factory: str = "",
) -> RouterQuote | None:
    """Ask the venue what this swap would actually return.

    Dispatches on the pool's family, because the two cannot be substituted.
    A V2 router asked about a concentrated pool does not decline -- it finds
    a path through whatever constant-product pools exist and answers about
    *those*. That produced a -4,032 bps "disagreement" on TUT, which was not
    a pricing discovery but the wrong contract answering confidently. A quote
    from a different pool is worse than no quote.

    ``None`` means the swap could not be priced, which is a distinct answer
    from "priced and agrees" and must not be collapsed into it.
    """
    if kind == "v3":
        return await _quote_v3(
            rpc, chain, dex, token_in, token_out, amount_in_raw,
            decimals_in, decimals_out, model_out, fee_bps,
        )
    if kind == "solidly":
        return await _quote_solidly(
            rpc, chain, token_in, token_out, amount_in_raw,
            decimals_in, decimals_out, model_out, stable, factory,
        )
    return await _quote_v2(
        rpc, chain, dex, token_in, token_out, amount_in_raw,
        decimals_in, decimals_out, model_out,
    )


async def _quote_v2(
    rpc, chain, dex, token_in, token_out, amount_in_raw,
    decimals_in, decimals_out, model_out,
) -> RouterQuote | None:
    router = router_for(chain, dex)
    if router is None:
        return None
    try:
        data = encode_get_amounts_out(amount_in_raw, [token_in, token_out])
    except ValueError as exc:
        logger.debug("cannot encode quote for %s/%s: %s", chain, dex, exc)
        return None
    try:
        raw = await rpc.call(chain, router, data)
        amounts = decode_amounts_out(raw, expected=2)
    except (RpcError, ValueError) as exc:
        logger.debug("router quote failed on %s/%s: %s", chain, dex, exc)
        return None
    return RouterQuote(
        amount_in=amount_in_raw / 10**decimals_in,
        amount_out=amounts[-1] / 10**decimals_out,
        model_out=model_out,
        router=router,
        amount_in_raw=amount_in_raw,
        amount_out_raw=amounts[-1],
    )


async def _quote_v3(
    rpc, chain, dex, token_in, token_out, amount_in_raw,
    decimals_in, decimals_out, model_out, fee_bps,
) -> RouterQuote | None:
    """Price a concentrated pool through its quoter, at its own fee tier.

    The tier is required rather than defaulted: QuoterV2 addresses a *pool*
    by (tokenIn, tokenOut, fee), so a guessed tier silently quotes a
    different pool -- the same mistake as using the V2 router, one level
    down. Without the declared tier there is nothing safe to ask.
    """
    quoter = quoter_for(chain, dex)
    if quoter is None or fee_bps is None:
        return None
    fee_pips = int(round(fee_bps * 100.0))
    try:
        data = encode_quote_exact_input_single(
            token_in, token_out, amount_in_raw, fee_pips
        )
    except ValueError as exc:
        logger.debug("cannot encode v3 quote for %s/%s: %s", chain, dex, exc)
        return None
    try:
        raw = await rpc.call(chain, quoter, data)
        amount_out = decode_quote_exact_input_single(raw)
    except (RpcError, ValueError) as exc:
        logger.debug("v3 quote failed on %s/%s: %s", chain, dex, exc)
        return None
    return RouterQuote(
        amount_in=amount_in_raw / 10**decimals_in,
        amount_out=amount_out / 10**decimals_out,
        model_out=model_out,
        router=quoter,
        amount_in_raw=amount_in_raw,
        amount_out_raw=amount_out,
    )


async def _quote_solidly(
    rpc, chain, token_in, token_out, amount_in_raw,
    decimals_in, decimals_out, model_out, stable, factory,
) -> RouterQuote | None:
    """Price a Solidly pool through its router, on the curve it actually uses.

    ``stable`` and ``factory`` are required rather than defaulted, for the
    same reason a V3 quote requires its fee tier: a Solidly factory deploys
    both a stable and a volatile pool for the same pair, so a guessed flag
    quotes the other one. Without them there is nothing safe to ask.
    """
    router = solidly_router_for(chain)
    if router is None or stable is None or not factory:
        return None
    try:
        data = encode_solidly_amounts_out(
            amount_in_raw, token_in, token_out, stable, factory
        )
    except ValueError as exc:
        logger.debug("cannot encode solidly quote on %s: %s", chain, exc)
        return None
    try:
        raw = await rpc.call(chain, router, data)
        amounts = decode_amounts_out(raw, expected=2)
    except (RpcError, ValueError) as exc:
        logger.debug("solidly quote failed on %s: %s", chain, exc)
        return None
    return RouterQuote(
        amount_in=amount_in_raw / 10**decimals_in,
        amount_out=amounts[-1] / 10**decimals_out,
        model_out=model_out,
        router=router,
        amount_in_raw=amount_in_raw,
        amount_out_raw=amounts[-1],
    )
