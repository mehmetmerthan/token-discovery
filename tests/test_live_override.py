"""The rehearsal's view of the chain: made-up balances, and no way to send.

A state override lets ``execute()`` run against the real pool with a token
balance and an allowance nobody holds.  That is exactly as dangerous as it
sounds if the view could ever reach a broadcast, so the tests are mostly
about what it refuses: ``send_raw``, the transport underneath it, and an
armed trader built on top of it.  The rest pins the storage arithmetic to
an independent keccak, since a wrong slot fails quietly as "not found".
"""

from __future__ import annotations

import pytest
from eth_account import Account
from eth_utils import keccak

from arbsim.live.evm_trade import EvmTrader, encode_approve
from arbsim.live.override import (
    CANDIDATE_SLOTS,
    ERC7201_ERC20_BASE,
    PROBE_VALUE,
    SOLIDITY,
    VYPER,
    OverrideRpc,
    ReadOnlyRpc,
    StorageSlot,
    allowance_override,
    balance_override,
    find_allowance_slot,
    find_balance_slot,
    mapping_slot,
    merge,
    native_override,
    nested_slot,
)
from arbsim.live.wallet import Wallet

from .test_evm_trade import TEST_ADDRESS, TEST_KEY, FakeRpc, _plan

TOKEN = "0x55d398326f99059fF775485246999027B3197955"
ROUTER = "0x13f4EA83D0bd40E75C8222255bc855a974568Dd4"


def _word(value) -> bytes:
    if isinstance(value, int):
        return value.to_bytes(32, "big")
    return bytes.fromhex(value.lower().removeprefix("0x").rjust(64, "0"))


class TestStorageArithmetic:
    def test_a_solidity_mapping_is_keccak_of_key_then_slot(self):
        assert mapping_slot(TEST_ADDRESS, 1) == "0x" + keccak(_word(TEST_ADDRESS) + _word(1)).hex()

    def test_a_vyper_mapping_is_keccak_of_slot_then_key(self):
        assert mapping_slot(TEST_ADDRESS, 1, VYPER) == "0x" + keccak(_word(1) + _word(TEST_ADDRESS)).hex()

    def test_an_allowance_nests_the_spender_inside_the_owner(self):
        inner = keccak(_word(TEST_ADDRESS) + _word(2))
        assert nested_slot(TEST_ADDRESS, ROUTER, 2) == "0x" + keccak(_word(ROUTER) + inner).hex()
        vyper_inner = keccak(_word(2) + _word(TEST_ADDRESS))
        assert nested_slot(TEST_ADDRESS, ROUTER, 2, VYPER) == "0x" + keccak(vyper_inner + _word(ROUTER)).hex()

    def test_openzeppelin_5_namespace(self):
        """ERC-7201: keccak(keccak("openzeppelin.storage.ERC20") - 1) & ~0xff,
        which OpenZeppelin publishes as 0x52c6...ace00."""
        assert ERC7201_ERC20_BASE == 0x52C63247E1F47DB19D5CE0460030C497F067CA4CEBF71BA98EEADABE20BACE00
        assert ERC7201_ERC20_BASE in CANDIDATE_SLOTS

    def test_merge_combines_storage_words_per_address(self):
        slot = StorageSlot(1, SOLIDITY)
        merged = merge(
            balance_override(TOKEN, TEST_ADDRESS, 5, slot),
            allowance_override(TOKEN, TEST_ADDRESS, ROUTER, 7, StorageSlot(2, SOLIDITY)),
            native_override(TEST_ADDRESS, 10**18),
        )
        words = merged[TOKEN.lower()]["stateDiff"]
        assert len(words) == 2
        assert merged[TEST_ADDRESS.lower()] == {"balance": hex(10**18)}


class Inner:
    """The live client underneath: records every transport call."""

    def __init__(self, answer="0x" + "0" * 63 + "1"):
        self.answer = answer
        self.calls: list[tuple] = []

    async def _result(self, chain, method, params):
        self.calls.append((method, params))
        return self.answer

    async def chain_id(self, chain):
        return 56

    async def native_balance(self, chain, address, block_tag="latest"):
        return 123


class TestTheViewSendsNothing:
    @pytest.mark.asyncio
    async def test_calls_and_estimates_carry_the_override_as_their_third_parameter(self):
        inner = Inner(answer="0x2710")
        overrides = native_override(TEST_ADDRESS, 5)
        view = OverrideRpc(inner, overrides)
        await view.call("bsc", TOKEN, "0x70a08231")
        await view.call_from("bsc", {"from": TEST_ADDRESS, "to": ROUTER, "data": "0x"})
        gas = await view.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": ROUTER, "data": "0x"})
        assert gas == 10_000
        assert [method for method, _ in inner.calls] == ["eth_call", "eth_call", "eth_estimateGas"]
        assert all(params[-1] == merge(overrides) for _, params in inner.calls)
        assert all(params[1] == "latest" for _, params in inner.calls)

    @pytest.mark.asyncio
    async def test_send_raw_is_refused_and_nothing_reaches_the_transport(self):
        inner = Inner()
        with pytest.raises(ReadOnlyRpc):
            await OverrideRpc(inner, {}).send_raw("bsc", "0x02f8")
        assert inner.calls == []

    def test_the_transport_underneath_is_not_reachable_through_the_view(self):
        """``_result`` would reach eth_sendRawTransaction around ``send_raw``."""
        view = OverrideRpc(Inner(), {})
        with pytest.raises(AttributeError):
            view._result
        with pytest.raises(AttributeError):
            view._post

    @pytest.mark.asyncio
    async def test_public_reads_are_the_real_chains(self):
        view = OverrideRpc(Inner(), {})
        assert await view.chain_id("bsc") == 56
        assert await view.native_balance("bsc", ROUTER) == 123

    @pytest.mark.asyncio
    async def test_an_overridden_native_balance_reads_back_as_overridden(self):
        view = OverrideRpc(Inner(), native_override(TEST_ADDRESS, 10**18))
        assert await view.native_balance("bsc", TEST_ADDRESS) == 10**18

    def test_the_view_declares_itself_fictional(self):
        """What ``EvmTrader`` reads to refuse arming on top of it.  The refusal
        itself is not exercised here: that would mean constructing a trader
        with arming requested, which this work does not do anywhere."""
        assert OverrideRpc(Inner(), {}).fictional is True
        assert getattr(Inner(), "fictional", False) is False


class Storage:
    """A token whose balances or allowances live at one slot, as a node with
    state overrides would answer ``balanceOf`` / ``allowance``."""

    def __init__(self, key: str):
        self.key = key
        self.asked = 0

    async def _result(self, chain, method, params):
        self.asked += 1
        state = params[-1]
        words = next(iter(state.values()))["stateDiff"]
        value = int(words[self.key], 16) if self.key in words else 0
        return "0x" + f"{value:064x}"


class TestProbingForTheSlot:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("slot, layout", [(0, SOLIDITY), (1, SOLIDITY), (51, SOLIDITY),
                                              (3, VYPER), (ERC7201_ERC20_BASE, SOLIDITY)])
    async def test_the_balance_slot_is_found_where_it_is(self, slot, layout):
        rpc = Storage(mapping_slot(TEST_ADDRESS, slot, layout))
        assert await find_balance_slot(rpc, "bsc", TOKEN, TEST_ADDRESS) == StorageSlot(slot, layout)

    @pytest.mark.asyncio
    async def test_the_allowance_slot_is_found_where_it_is(self):
        rpc = Storage(nested_slot(TEST_ADDRESS, ROUTER, 2))
        assert await find_allowance_slot(rpc, "bsc", TOKEN, TEST_ADDRESS, ROUTER) == StorageSlot(2, SOLIDITY)

    @pytest.mark.asyncio
    async def test_a_computed_balance_is_not_found_and_says_so(self):
        """A rebasing token's balance is not a stored word; probing every
        candidate and finding nothing is the honest answer."""
        rpc = Storage("0xnowhere")
        assert await find_balance_slot(rpc, "bsc", TOKEN, TEST_ADDRESS) is None
        assert rpc.asked == 2 * len(CANDIDATE_SLOTS)

    def test_the_probe_value_is_not_a_plausible_balance(self):
        assert PROBE_VALUE > 10**40


class TestAnUnarmedSendIsDescribedNotBroadcast:
    @pytest.mark.asyncio
    async def test_the_approval_is_returned_with_its_fields_and_its_real_hash(self):
        """The hash is recomputed here with eth_account from the recorded
        fields, independently of the code under test."""
        rpc = FakeRpc(allowance=0)
        trader = EvmTrader(rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY))
        result = await trader.execute(_plan())
        assert result.reason == "approval did not succeed: not armed"
        assert rpc.sent == []
        (built,) = result.rehearsed
        assert built["label"] == "approve"
        assert built["data"] == encode_approve(ROUTER, 10**18)
        assert built["gas_estimate"] == 180_000 and built["gas"] == 225_000
        fields = {k: built[k] for k in ("chainId", "nonce", "to", "value", "data", "gas", "gasPrice")}
        signed = Account.from_key(TEST_KEY).sign_transaction(fields)
        raw = getattr(signed, "raw_transaction", None) or signed.rawTransaction
        assert built["tx_hash"] == "0x" + keccak(bytes(raw)).hex()
        assert not any(key in built for key in ("raw", "rawTransaction", "raw_transaction"))

    @pytest.mark.asyncio
    async def test_the_swap_is_returned_when_the_allowance_is_in_place(self):
        rpc = FakeRpc()
        trader = EvmTrader(rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY))
        plan = _plan()
        result = await trader.execute(plan)
        assert result.reason == "not armed" and not result.sent
        (built,) = result.rehearsed
        assert built["label"] == "swap"
        assert built["to"] == ROUTER
        assert built["data"] == plan.calldata()
        assert built["nonce"] == 7 and result.nonce == 7
        assert rpc.sent == []
