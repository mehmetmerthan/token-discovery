"""A quote must come from the pool being modelled, or not at all.

A V2 router asked about a concentrated pool does not decline. It finds a
path through whatever constant-product pools exist and answers confidently
about *those*. That produced a -4,032 bps "disagreement" on TUT which was
not a pricing discovery at all -- it was the wrong contract answering.

So dispatch is on the pool's family, a concentrated pool needs its declared
tier before it can be addressed at all, and anything unquotable returns
None rather than a number from somewhere else.
"""

from __future__ import annotations

import asyncio

import pytest

from arbsim.core.keccak import selector
from arbsim.exchanges.evm_rpc import RpcUnavailable
from arbsim.live.dex_quote import (
    SELECTOR_QUOTE_EXACT_INPUT_SINGLE,
    decode_quote_exact_input_single,
    encode_quote_exact_input_single,
    quote_exact_in,
    quoter_for,
    router_for,
)

TOKEN_A = "0x20d6015660b3fe52e6690a889b5C51F69902cE0e"
TOKEN_B = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c"


class _Rpc:
    """Records which contract was asked, and answers a fixed amount."""

    def __init__(self, answer: int = 10**18, fail: bool = False):
        self.answer = answer
        self.fail = fail
        self.calls: list[tuple[str, str, str]] = []

    async def call(self, chain: str, to: str, data: str) -> str:
        self.calls.append((chain, to, data))
        if self.fail:
            # What the real client raises. A bare Exception would be a
            # programming error, and the quoter deliberately does not catch
            # those -- same discipline as the tax screen.
            raise RpcUnavailable("all endpoints failed")
        if data.startswith(SELECTOR_QUOTE_EXACT_INPUT_SINGLE):
            return "0x" + f"{self.answer:064x}"
        # getAmountsOut: offset, length, then the amounts.
        return "0x" + "".join(
            [f"{0x20:064x}", f"{2:064x}", f"{1:064x}", f"{self.answer:064x}"]
        )


def _quote(rpc, **kwargs):
    defaults = dict(
        chain="bsc",
        dex="pancakeswap",
        token_in=TOKEN_A,
        token_out=TOKEN_B,
        amount_in_raw=10**18,
        decimals_in=18,
        decimals_out=18,
        model_out=1.0,
    )
    defaults.update(kwargs)
    return asyncio.run(quote_exact_in(rpc, **defaults))


class TestSelectorDerivation:
    def test_the_struct_form_is_used_not_the_flat_one(self):
        """QuoterV1's flat signature takes fee and amount in the other order.

        Calling it would decode a fee tier as an amount -- a wrong number
        rather than a revert, which is the failure mode to avoid.
        """
        assert SELECTOR_QUOTE_EXACT_INPUT_SINGLE == selector(
            "quoteExactInputSingle((address,address,uint256,uint24,uint160))"
        )
        assert SELECTOR_QUOTE_EXACT_INPUT_SINGLE != selector(
            "quoteExactInputSingle(address,address,uint24,uint256,uint160)"
        )


class TestDispatch:
    def test_a_v2_pool_goes_to_the_v2_router(self):
        rpc = _Rpc()
        _quote(rpc, kind="v2")
        assert rpc.calls[0][1] == router_for("bsc", "pancakeswap")

    def test_a_v3_pool_goes_to_the_quoter(self):
        rpc = _Rpc()
        _quote(rpc, kind="v3", fee_bps=100.0)
        assert rpc.calls[0][1] == quoter_for("bsc", "pancakeswap")

    def test_a_v3_pool_is_never_sent_to_the_v2_router(self):
        """The bug: a different pool answering confidently."""
        rpc = _Rpc()
        _quote(rpc, kind="v3", fee_bps=100.0)
        assert router_for("bsc", "pancakeswap") not in {call[1] for call in rpc.calls}

    def test_a_v3_pool_without_a_tier_is_not_quoted_at_all(self):
        """The quoter addresses a pool by (in, out, fee); a guess picks another."""
        rpc = _Rpc()
        assert _quote(rpc, kind="v3", fee_bps=None) is None
        assert rpc.calls == []

    def test_an_unknown_v2_venue_returns_none(self):
        rpc = _Rpc()
        assert _quote(rpc, kind="v2", dex="someunknowndex") is None
        assert rpc.calls == []

    def test_a_failing_call_returns_none_rather_than_a_number(self):
        assert _quote(_Rpc(fail=True), kind="v3", fee_bps=100.0) is None
        assert _quote(_Rpc(fail=True), kind="v2") is None


class TestFeeTierReachesTheCall:
    def _fee_word(self, rpc) -> int:
        """The fourth 32-byte word of the struct is the tier."""
        data = rpc.calls[0][2][10:]
        return int(data[192:256], 16)

    @pytest.mark.parametrize("bps,pips", [(1.0, 100), (25.0, 2500), (100.0, 10000)])
    def test_the_declared_tier_is_encoded_in_pips(self, bps, pips):
        rpc = _Rpc()
        _quote(rpc, kind="v3", fee_bps=bps)
        assert self._fee_word(rpc) == pips

    def test_two_tiers_produce_different_calls(self):
        """Otherwise both would address the same pool."""
        cheap, dear = _Rpc(), _Rpc()
        _quote(cheap, kind="v3", fee_bps=1.0)
        _quote(dear, kind="v3", fee_bps=100.0)
        assert cheap.calls[0][2] != dear.calls[0][2]


class TestStructEncoding:
    def test_members_are_encoded_inline_in_order(self):
        data = encode_quote_exact_input_single(TOKEN_A, TOKEN_B, 777, 2500)
        body = data[10:]
        assert body[0:64].endswith(TOKEN_A[2:].lower())
        assert body[64:128].endswith(TOKEN_B[2:].lower())
        assert int(body[128:192], 16) == 777
        assert int(body[192:256], 16) == 2500
        assert int(body[256:320], 16) == 0  # no price limit

    def test_a_malformed_address_is_refused(self):
        with pytest.raises(ValueError, match="not an address"):
            encode_quote_exact_input_single("0x1234", TOKEN_B, 1, 2500)

    def test_the_amount_out_is_the_first_return_word(self):
        raw = "0x" + f"{12345:064x}" + f"{999:064x}"
        assert decode_quote_exact_input_single(raw) == 12345

    def test_a_short_return_is_refused(self):
        with pytest.raises(ValueError, match="short quoter return"):
            decode_quote_exact_input_single("0x1234")


class TestQuoterRegistry:
    def test_pancakeswap_has_its_own_deployment(self):
        """Uniswap's quoter does not know about PancakeSwap's pools."""
        assert quoter_for("bsc", "pancakeswap") != quoter_for("base", "uniswap")

    def test_a_chain_without_a_quoter_returns_none(self):
        assert quoter_for("solana", "raydium") is None

    def test_every_registered_quoter_is_an_address(self):
        from arbsim.live.dex_quote import PANCAKE_V3_QUOTERS, V3_QUOTERS

        for table in (V3_QUOTERS, PANCAKE_V3_QUOTERS):
            for chain, address in table.items():
                assert address.startswith("0x") and len(address) == 42, chain
