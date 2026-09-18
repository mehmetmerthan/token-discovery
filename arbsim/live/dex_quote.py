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

# The canonical V2-style router per chain and DEX. Only these are quoted;
# anything else falls back to the pool model and is labelled as such, which
# is better than quoting the wrong contract and believing the answer.
ROUTERS: dict[tuple[str, str], str] = {
    ("bsc", "pancakeswap"): "0x10ED43C718714eb63d5aA57B78B54704E256024E",
    ("base", "pancakeswap"): "0x8cFe327CEc66d1C090Dd72bd0FF11d690C33a2Eb",
    ("base", "aerodrome"): "0xcF77a3Ba9A5CA399B7c97c74d54e5b1Beb874E43",
    ("ethereum", "uniswap"): "0x7a250d5630B4cF539739dF2C5dAcb4c659F2488D",
    ("arbitrum", "uniswap"): "0x4752ba5DBc23f44D87826276BF6Fd6b1C372aD24",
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
) -> RouterQuote | None:
    """Ask the router what a swap of this size would actually return.

    ``None`` where no router is known for the venue or the call fails: an
    unanswered quote must not be reported as agreement, for the same reason
    an unprobed token must not be reported as clean.
    """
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
    )
