"""Tests for the only code here that can lose money through a bug.

Everything else in this project mismeasures at worst. This module signs
transactions and sends tokens, so its failures are not "the report was
optimistic" but "the wallet is empty". The tests are therefore weighted
almost entirely toward refusal: what must never be built, never be signed,
and never be sent.

The signing key used below is Hardhat's published account #0. It is in
every tutorial on earth, holds nothing, and is used precisely because a
test key that might be real is a liability.
"""

from __future__ import annotations

import pytest
from eth_abi import encode as encode_abi
from eth_utils import keccak

from arbsim.live.evm_trade import (
    SELECTOR_EXACT_INPUT_SINGLE,
    SELECTOR_MULTICALL_DEADLINE,
    SELECTOR_SWAP_SOLIDLY,
    SELECTOR_SWAP_V2,
    EvmTrader,
    SwapPlan,
    UnsafePlan,
    encode_approve,
    encode_exact_input_single,
    encode_swap_solidly,
    encode_swap_v2,
    router_for_swap,
)
from arbsim.live.wallet import MalformedKey, MissingKey, Wallet, load
from arbsim.exchanges.evm_rpc import RpcReverted

from .live_fakes import OpenRails

TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
TOKEN_IN = "0x1111111111111111111111111111111111111111"
TOKEN_OUT = "0x2222222222222222222222222222222222222222"
FACTORY = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc",
        dex="pancakeswap",
        kind="v3",
        token_in=TOKEN_IN,
        token_out=TOKEN_OUT,
        amount_in_raw=10**18,
        min_out_raw=995 * 10**15,  # 50 bps, comfortably inside the ceiling
        quoted_out_raw=10**18,
        recipient=TEST_ADDRESS,
        fee_bps=1.0,
        pool_factory=FACTORY,
        quote_token=TOKEN_IN,
        quote_usd=1.0,
    )
    base.update(overrides)
    return SwapPlan(**base)


class FakeRpc:
    """Answers exactly what a test needs and records what it was asked."""

    def __init__(self, **answers):
        self.answers = answers
        self.sent: list[str] = []
        self.calls: list[tuple] = []

    async def call(self, chain, to, data, block_tag="latest"):
        self.calls.append((chain, to, data))
        if data.startswith("0xc45a0155"):  # factory()
            return "0x" + self.answers.get("factory", FACTORY).removeprefix("0x").rjust(64, "0")
        if data.startswith("0xdd62ed3e"):  # allowance
            return "0x" + f"{self.answers.get('allowance', 2**255):064x}"
        if data.startswith("0x70a08231"):  # balanceOf
            # ``balance_at`` answers reads pinned to a block, keyed by the
            # token and the block tag, as a measurement after a swap asks.
            pinned = self.answers.get("balance_at", {}).get((to.lower(), block_tag))
            if pinned is not None:
                return "0x" + f"{pinned:064x}"
            return "0x" + f"{self.answers.get('balance', 10**24):064x}"
        if data.startswith("0x313ce567"):  # decimals()
            return "0x" + f"{self.answers.get('decimals', 18):064x}"
        raise AssertionError(f"unexpected call {data[:10]}")

    async def call_from(self, chain, transaction):
        if self.answers.get("simulate_reverts"):
            raise RpcReverted("simulated revert")
        simulated = self.answers.get("simulated", 10**18)
        data = transaction["data"]
        if data.startswith((SELECTOR_SWAP_V2, SELECTOR_SWAP_SOLIDLY)):
            # What the constant-product routers really return: uint256[]
            # amounts, [amountIn, amountOut], ABI-encoded as offset, length,
            # then the elements. Encoded by eth_abi, not by the code under
            # test, so a shared misunderstanding cannot pass.
            amount_in = int(data[10 : 10 + 64], 16)
            return "0x" + encode_abi(["uint256[]"], [[amount_in, simulated]]).hex()
        if data.startswith(SELECTOR_MULTICALL_DEADLINE):
            # SwapRouter02's multicall returns bytes[]: one result per call,
            # here exactInputSingle's amountOut.
            inner = encode_abi(["uint256"], [simulated])
            return "0x" + encode_abi(["bytes[]"], [[inner]]).hex()
        return "0x" + f"{simulated:064x}"

    async def chain_id(self, chain):
        return self.answers.get("chain_id", 56)

    async def nonce(self, chain, address, block_tag="pending"):
        if block_tag == "latest":
            return self.answers.get("mined_nonce", self.answers.get("nonce", 7))
        return self.answers.get("nonce", 7)

    async def estimate_gas(self, chain, transaction):
        if self.answers.get("estimate_reverts"):
            raise RpcReverted("estimate revert")
        return self.answers.get("gas", 180_000)

    async def base_fee(self, chain):
        return self.answers.get("base_fee")

    async def max_priority_fee(self, chain):
        return self.answers.get("tip")

    async def gas_price(self, chain):
        return self.answers.get("gas_price", 3_000_000_000)

    async def send_raw(self, chain, raw):
        self.sent.append(raw)
        # A node answers with the transaction's hash, keccak of its bytes;
        # computed with eth_utils, not by the code under test.
        return "0x" + keccak(bytes.fromhex(raw.removeprefix("0x"))).hex()

    async def receipt(self, chain, tx_hash):
        return self.answers.get("receipt")


def _trader(armed=False, **answers) -> EvmTrader:
    """An armed trader must have rails; these allow everything, because the
    tests using this helper are about something other than the caps."""
    return EvmTrader(
        rpc=FakeRpc(**answers),
        wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
        armed=armed,
        rails=OpenRails() if armed else None,
    )


class TestThePlanRefusesWhatCannotBeMadeSafe:
    def test_a_zero_minimum_is_refused(self):
        """The sandwich invitation: any price at all is acceptable."""
        with pytest.raises(UnsafePlan, match="sandwich"):
            _plan(min_out_raw=0)

    def test_a_minimum_above_the_quote_can_never_fill(self):
        with pytest.raises(UnsafePlan, match="never fill"):
            _plan(min_out_raw=2 * 10**18)

    def test_slippage_beyond_the_ceiling_is_refused(self):
        """5% tolerance on a thin pool is consent to be sandwiched."""
        with pytest.raises(UnsafePlan, match="exceeds"):
            _plan(min_out_raw=95 * 10**16)

    def test_a_concentrated_swap_without_its_tier_is_refused(self):
        """QuoterV2 and the router both address a pool by (in, out, fee)."""
        with pytest.raises(UnsafePlan, match="fee tier"):
            _plan(fee_bps=None)

    def test_a_solidly_swap_without_its_factory_is_refused(self):
        with pytest.raises(UnsafePlan, match="flavour and factory"):
            _plan(kind="solidly", stable=False, pool_factory="", fee_bps=None)

    def test_a_zero_amount_is_refused(self):
        with pytest.raises(UnsafePlan):
            _plan(amount_in_raw=0)

    def test_a_deadline_is_always_set(self):
        """An open-ended deadline lets a stale trade execute much later."""
        assert _plan().deadline > 0


class TestCalldata:
    def test_v3_encodes_the_router02_struct_inline(self):
        data = encode_exact_input_single(
            TOKEN_IN, TOKEN_OUT, 100, TEST_ADDRESS, 10**18, 99 * 10**16
        )
        assert data.startswith(SELECTOR_EXACT_INPUT_SINGLE)
        # Seven fixed-size words, no offset: 7 * 64 hex chars after selector.
        assert len(data) == len(SELECTOR_EXACT_INPUT_SINGLE) + 7 * 64

    def test_v3_carries_the_minimum_into_the_calldata(self):
        data = encode_exact_input_single(
            TOKEN_IN, TOKEN_OUT, 100, TEST_ADDRESS, 10**18, 12345
        )
        assert f"{12345:064x}" in data

    def test_v3_refuses_an_implausible_tier(self):
        with pytest.raises(UnsafePlan):
            encode_exact_input_single(
                TOKEN_IN, TOKEN_OUT, 0, TEST_ADDRESS, 10**18, 1
            )

    def test_v2_encodes_a_dynamic_path(self):
        data = encode_swap_v2(10**18, 1, [TOKEN_IN, TOKEN_OUT], TEST_ADDRESS, 99)
        assert data.startswith(SELECTOR_SWAP_V2)
        assert f"{0xA0:064x}" in data  # offset to the array tail
        assert f"{2:064x}" in data  # path length

    def test_v2_refuses_a_one_token_path(self):
        with pytest.raises(UnsafePlan):
            encode_swap_v2(10**18, 1, [TOKEN_IN], TEST_ADDRESS, 99)

    def test_solidly_carries_the_stable_flag_and_factory(self):
        volatile = encode_swap_solidly(
            10**18, 1, TOKEN_IN, TOKEN_OUT, False, FACTORY, TEST_ADDRESS, 99
        )
        stable = encode_swap_solidly(
            10**18, 1, TOKEN_IN, TOKEN_OUT, True, FACTORY, TEST_ADDRESS, 99
        )
        assert volatile != stable
        assert FACTORY.removeprefix("0x") in volatile

    def test_an_address_of_the_wrong_length_is_refused(self):
        with pytest.raises(UnsafePlan, match="not an address"):
            encode_approve("0x1234", 1)


class TestTheRouterIsVerifiedNotTrusted:
    @pytest.mark.asyncio
    async def test_a_matching_factory_is_accepted(self):
        trader = _trader(factory=FACTORY)
        assert await trader.verified_router(_plan()) == router_for_swap(
            "bsc", "pancakeswap", "v3"
        )

    @pytest.mark.asyncio
    async def test_a_mismatched_factory_is_refused(self):
        """A wrong router does not misprice; it sends tokens to a stranger."""
        trader = _trader(factory="0x" + "9" * 40)
        with pytest.raises(UnsafePlan, match="different deployment"):
            await trader.verified_router(_plan())

    @pytest.mark.asyncio
    async def test_an_unknown_venue_is_refused_rather_than_guessed(self):
        trader = _trader()
        with pytest.raises(UnsafePlan, match="refusing to guess"):
            await trader.verified_router(_plan(chain="fantom", dex="spooky"))


class TestArming:
    @pytest.mark.asyncio
    async def test_unarmed_builds_and_signs_but_does_not_send(self):
        """The rehearsal must exercise the parts it is rehearsing."""
        trader = _trader(armed=False)
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.sent is False
        assert result.reason == "not armed"
        assert trader.rpc.sent == []

    @pytest.mark.asyncio
    async def test_armed_sends(self):
        trader = _trader(armed=True, receipt={"status": "0x1", "gasUsed": "0x5208"})
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.sent is True
        assert result.succeeded is True
        assert len(trader.rpc.sent) == 1


class TestAddressesTheSignerAccepts:
    @pytest.mark.asyncio
    async def test_a_lowercase_token_address_is_signed_in_its_checksummed_form(self):
        """The multi-route store keeps token addresses in lowercase; the signer
        refused them, and every approval and deposit failed in the rehearsal
        of 2026-10-02."""
        trader = _trader(armed=False, nonce=7)
        usdt = "0x55d398326f99059ff775485246999027b3197955"
        result = await trader.transfer_token("bsc", usdt, "0x" + "cd" * 20, 50 * 10**18, 50.0)
        assert result.reason == "not armed" and result.sent is False
        assert result.rehearsed[0]["to"] == "0x55d398326f99059fF775485246999027B3197955"

    @pytest.mark.asyncio
    async def test_a_mistyped_checksum_is_still_refused(self):
        trader = _trader(armed=False)
        with pytest.raises(Exception, match="checksum"):
            await trader.transfer_token("bsc", "0x55d398326f99059FF775485246999027B3197955", "0x" + "cd" * 20,
                                        10**18, 1.0)


class TestRefusalBeforeSending:
    @pytest.mark.asyncio
    async def test_a_reverting_simulation_is_not_sent(self):
        trader = _trader(armed=True, simulate_reverts=True)
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.sent is False
        assert "reverts" in result.reason
        assert trader.rpc.sent == []

    @pytest.mark.asyncio
    async def test_output_below_the_minimum_is_not_sent(self):
        """The gap moved between quoting and sending: refuse, don't hope."""
        trader = _trader(armed=True, simulated=10**15)
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.sent is False
        assert "below the" in result.reason

    @pytest.mark.asyncio
    async def test_an_insufficient_balance_is_refused(self):
        trader = _trader(armed=True, balance=1)
        with pytest.raises(UnsafePlan, match="holding"):
            await trader.execute(_plan(), notional_usd=1.0)

    @pytest.mark.asyncio
    async def test_gas_above_the_ceiling_is_refused(self):
        trader = _trader(armed=True, gas_price=10**12)
        trader.max_gas_price_wei = 10**10
        with pytest.raises(UnsafePlan, match="ceiling"):
            await trader.execute(_plan(), notional_usd=1.0)


class TestConstantProductSimulationReadsTheOutput:
    """``swapExactTokensForTokens`` returns ``uint256[]``, not a uint.

    The first word of that return is the ABI offset, 32, and the old
    simulation read it as the output: every V2 and Solidly swap was
    "simulated" at 32 raw units and refused as below its minimum. The
    review confirmed the shape on the real Pancake V2 router.
    """

    @pytest.mark.asyncio
    async def test_a_v2_swap_is_simulated_at_its_real_output(self):
        trader = _trader(
            armed=True,
            simulated=999 * 10**15,
            receipt={"status": "0x1", "gasUsed": "0x5208"},
        )
        plan = _plan(kind="v2", fee_bps=None)
        assert await trader.simulate(plan, router_for_swap("bsc", "pancakeswap", "v2")) == 999 * 10**15
        result = await trader.execute(plan, notional_usd=1.0)
        assert result.sent is True
        assert result.succeeded is True

    @pytest.mark.asyncio
    async def test_a_solidly_swap_is_simulated_at_its_real_output(self):
        trader = _trader(
            armed=True,
            simulated=998 * 10**15,
            receipt={"status": "0x1", "gasUsed": "0x5208"},
            chain_id=8453,
            gas_price=10**8,  # 0.1 gwei: Base's gas, under its 1 gwei ceiling
        )
        plan = _plan(chain="base", dex="aerodrome", kind="solidly", stable=False, fee_bps=None)
        assert await trader.simulate(plan, router_for_swap("base", "aerodrome", "solidly")) == 998 * 10**15
        result = await trader.execute(plan, notional_usd=1.0)
        assert result.sent is True

    @pytest.mark.asyncio
    async def test_a_v2_output_below_the_minimum_is_still_refused(self):
        """Reading the right word must not loosen the minimum check."""
        trader = _trader(armed=True, simulated=10**15)
        result = await trader.execute(_plan(kind="v2", fee_bps=None), notional_usd=1.0)
        assert result.sent is False
        assert "below the" in result.reason

    @pytest.mark.asyncio
    async def test_an_array_of_the_wrong_length_is_refused_not_guessed(self):
        trader = _trader(armed=True)

        async def three_amounts(chain, transaction):
            return "0x" + encode_abi(["uint256[]"], [[1, 2, 3]]).hex()

        trader.rpc.call_from = three_amounts
        result = await trader.execute(_plan(kind="v2", fee_bps=None), notional_usd=1.0)
        assert result.sent is False
        assert trader.rpc.sent == []


class TestApprovalsAreBounded:
    @pytest.mark.asyncio
    async def test_an_existing_allowance_is_not_topped_up(self):
        trader = _trader(allowance=10**24)
        assert await trader.ensure_approval(_plan(), "0x" + "1" * 40) is None

    @pytest.mark.asyncio
    async def test_unbounded_headroom_is_refused(self):
        """Infinite approval outlives every other guard in the file."""
        trader = _trader(allowance=0)
        with pytest.raises(UnsafePlan, match="headroom"):
            await trader.ensure_approval(_plan(), "0x" + "1" * 40, headroom=1000.0)


class TestTheReceiptIsBelieved:
    @pytest.mark.asyncio
    async def test_a_mined_revert_is_not_a_success(self):
        """status 0 means the gas was spent and nothing swapped."""
        trader = _trader(armed=True, receipt={"status": "0x0", "gasUsed": "0x5208"})
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.mined is True
        assert result.succeeded is False
        assert "reverted" in result.reason

    @pytest.mark.asyncio
    async def test_gas_cost_is_reported_from_the_receipt(self):
        trader = _trader(
            armed=True,
            receipt={
                "status": "0x1",
                "gasUsed": hex(150_000),
                "effectiveGasPrice": hex(2_000_000_000),
            },
        )
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert result.gas_cost_wei == 150_000 * 2_000_000_000


class TestTheWallet:
    def test_the_key_is_never_rendered(self):
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        assert TEST_KEY not in repr(wallet)
        assert TEST_KEY not in str(wallet)
        assert TEST_KEY not in f"{wallet}"

    def test_signing_without_a_chain_id_is_refused(self):
        """Without it the transaction is replayable on every other chain."""
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        with pytest.raises(ValueError, match="chainId"):
            wallet.sign_transaction({"nonce": 0, "gas": 21000, "to": TOKEN_IN, "value": 0})

    def test_a_watch_only_wallet_cannot_sign(self):
        with pytest.raises(MissingKey):
            Wallet(address=TEST_ADDRESS).sign_transaction(
                {"chainId": 1, "nonce": 0, "gas": 21000, "to": TOKEN_IN, "value": 0}
            )

    def test_a_malformed_key_is_not_echoed(self):
        """A bad key is often a good key with a typo; do not print it."""
        bad = "0xnot-a-key-but-still-a-secret"
        with pytest.raises(MalformedKey) as caught:
            load({"ARBSIM_EVM_PRIVATE_KEY": bad})
        assert bad not in str(caught.value)

    def test_absence_is_not_an_error(self):
        assert load({}) is None

    def test_a_real_key_derives_its_published_address(self):
        wallet = load({"ARBSIM_EVM_PRIVATE_KEY": TEST_KEY})
        assert wallet.address.lower() == TEST_ADDRESS.lower()
        assert wallet.can_sign

    def test_a_signed_transaction_is_raw_hex(self):
        wallet = load({"ARBSIM_EVM_PRIVATE_KEY": TEST_KEY})
        raw = wallet.sign_transaction(
            {
                "chainId": 56,
                "nonce": 0,
                "gas": 21_000,
                "gasPrice": 3_000_000_000,
                "to": TOKEN_IN,
                "value": 0,
                "data": "0x",
            }
        )
        assert raw.removeprefix("0x")
        assert all(c in "0123456789abcdefABCDEF" for c in raw.removeprefix("0x"))
