"""After the broadcast: the state where a bug stops being a refusal.

The review found three ways a sent swap escaped the books.  The receipt poll
raised ``RpcUnavailable`` and the exception left the cycle with the swap on
chain, no exposure flag and no halt.  ``send_raw`` was accepted by one
endpoint, timed out, and the rotation hit "already known": the cycle raised,
the audit log had no line, no order was counted.  And a swap not mined in
120 s came back as a plain failure -- not exposed, not halted, its position
slot freed -- while SwapRouter02's ``exactInputSingle`` carries no deadline,
so it could still execute whenever it was mined.

Now the hash is computed from the signed bytes and written down, with the
order booked, before the send; a send that raises is looked for by that
hash; any failure after the send, and a receipt that never comes, is
"unknown" and halts; the V3 swap carries a deadline; and a stuck
transaction can be replaced at its nonce by a cancel, unarmed like
everything else.
"""

from __future__ import annotations

import json
import time

import pytest
from eth_abi import decode as decode_abi
from eth_abi import encode as encode_abi
from eth_account import Account
from eth_utils import keccak

import arbsim.live.evm_trade as evm_trade
from arbsim.exchanges.evm_rpc import RpcUnavailable
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import (
    REPLACEMENT_BUMP,
    SELECTOR_EXACT_INPUT_SINGLE,
    SELECTOR_MULTICALL_DEADLINE,
    EvmTrader,
    SwapPlan,
    UnsafePlan,
    decode_multicall,
    decode_multicall_results,
    encode_exact_input_single,
    encode_multicall,
    replacement_fees,
    transaction_hash,
)
from arbsim.live.safety import CANCEL, KILL_FILE, LimitBreached, SafetyRails
from arbsim.live.wallet import Wallet

from .live_fakes import serve_loose_rules
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT, FakeRpc

OK_RECEIPT = {
    "status": "0x1", "gasUsed": hex(100_000), "effectiveGasPrice": hex(10**9),
    "blockNumber": hex(1_000),
}


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=TOKEN_IN, token_out=TOKEN_OUT,
        amount_in_raw=50 * 10**18, min_out_raw=995 * 10**18, quoted_out_raw=1000 * 10**18,
        recipient=TEST_ADDRESS, fee_bps=1.0, pool_factory=FACTORY,
        quote_token=TOKEN_IN, quote_usd=1.0, deadline=int(time.time()) - 1,
    )
    base.update(overrides)
    return SwapPlan(**base)


def _rails(tmp_path, **kwargs) -> SafetyRails:
    defaults = dict(directory=tmp_path, armed=True, max_trade_usd=100.0, max_open_positions=5)
    defaults.update(kwargs)
    return SafetyRails(**defaults)


def _trader(rpc, rails, *, armed=True) -> EvmTrader:
    return EvmTrader(
        rpc=rpc,
        wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
        armed=armed,
        rails=rails,
        receipt_timeout=0.05,
        receipt_interval=0.01,
        deadline_margin=0.0,
    )


def _audit(rails) -> list[dict]:
    if not rails.audit_path.exists():
        return []
    return [json.loads(line) for line in rails.audit_path.read_text(encoding="utf-8").splitlines()]


def _hash(raw: str) -> str:
    """Independently of the code under test: keccak-256 of the signed bytes."""
    return "0x" + keccak(bytes.fromhex(raw.removeprefix("0x"))).hex()


class NoAnswerRpc(FakeRpc):
    """The node takes the transaction, and the answer to the send is lost."""

    async def send_raw(self, chain, raw):
        self.sent.append(raw)
        raise RpcUnavailable("all endpoints failed for bsc: TimeoutError")


class FlakyReceiptRpc(FakeRpc):
    """The first receipt reads fail, as a throttled endpoint's do."""

    def __init__(self, failures, **answers):
        super().__init__(**answers)
        self.failures = failures

    async def receipt(self, chain, tx_hash):
        if self.failures:
            self.failures -= 1
            raise RpcUnavailable("all endpoints failed for bsc: 429")
        return self.answers.get("receipt")


class TestTheIntentIsWrittenFirst:
    @pytest.mark.asyncio
    async def test_the_audit_log_names_the_transaction_before_it_is_sent(self, tmp_path):
        rails = _rails(tmp_path)
        seen = {}

        class WatchingRpc(FakeRpc):
            async def send_raw(self, chain, raw):
                seen["audit"] = _audit(rails)
                seen["open"] = rails.exposure.open_positions
                seen["hash"] = _hash(raw)
                return await super().send_raw(chain, raw)

        trader = _trader(WatchingRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT), rails)
        result = await trader.execute(_plan())
        assert result.succeeded
        intents = [line for line in seen["audit"] if line.get("stage") == "intent"]
        assert [line["tx"] for line in intents] == [seen["hash"]]
        assert intents[0]["nonce"] == 7
        assert seen["open"] == 1  # on the books before it left

    @pytest.mark.asyncio
    async def test_the_hash_is_the_signed_transactions_own_not_the_nodes_word(self, tmp_path):
        class LyingRpc(FakeRpc):
            async def send_raw(self, chain, raw):
                self.sent.append(raw)
                return "0x" + "ab" * 32

        rpc = LyingRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT)
        result = await _trader(rpc, _rails(tmp_path)).execute(_plan())
        assert result.tx_hash == _hash(rpc.sent[0])
        assert transaction_hash(rpc.sent[0]) == _hash(rpc.sent[0])

    @pytest.mark.asyncio
    async def test_an_audit_log_that_cannot_be_written_sends_nothing(self, tmp_path):
        rails = _rails(tmp_path)
        rails.audit_path.mkdir()  # a directory where the log should be: every append fails
        rpc = FakeRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT)
        result = await _trader(rpc, rails).execute(_plan())
        assert rpc.sent == []
        assert result.sent is False
        assert "audit log" in result.reason
        assert rails.exposure.open_positions == 0
        assert rails.is_halted()[0] is True


class TestASendWithNoClearAnswer:
    @pytest.mark.asyncio
    async def test_a_send_that_raised_but_reached_the_chain_is_found_by_its_hash(self, tmp_path):
        """The review's repro I: accepted, then no answer."""
        rails = _rails(tmp_path)
        rpc = NoAnswerRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT)
        result = await _trader(rpc, rails).execute(_plan())
        assert result.succeeded is True
        assert result.unknown is False
        assert result.tx_hash == _hash(rpc.sent[0])
        assert rails.is_halted()[0] is False

    @pytest.mark.asyncio
    async def test_a_send_that_raised_and_is_never_seen_is_unknown_and_halts(self, tmp_path):
        rails = _rails(tmp_path)
        rpc = NoAnswerRpc(simulated=1000 * 10**18, receipt=None)
        result = await _trader(rpc, rails).execute(_plan())
        assert result.sent is True
        assert result.unknown is True
        assert result.nonce == 7
        assert "no clear answer" in result.reason
        halted, reason = rails.is_halted()
        assert halted and result.tx_hash in reason and "nonce 7" in reason
        assert (tmp_path / KILL_FILE).exists()
        assert rails.exposure.open_positions == 1  # the position stays on the books
        unknown = [line for line in _audit(rails) if line.get("stage") == "unknown"]
        assert unknown and unknown[0]["tx"] == result.tx_hash


class TestTheReceipt:
    @pytest.mark.asyncio
    async def test_a_receipt_read_that_fails_is_asked_again(self, tmp_path):
        """The review's repro F: one RpcUnavailable used to escape the cycle."""
        rails = _rails(tmp_path)
        rpc = FlakyReceiptRpc(2, simulated=1000 * 10**18, receipt=OK_RECEIPT)
        trader = _trader(rpc, rails)
        trader.receipt_timeout = 5.0
        result = await trader.execute(_plan())
        assert result.succeeded is True
        assert result.block_number == 1_000
        assert rails.is_halted()[0] is False

    @pytest.mark.asyncio
    async def test_no_receipt_in_time_is_unknown_not_failed(self, tmp_path):
        """The review's repro H: 'not mined' was reported as a failure."""
        rails = _rails(tmp_path)
        result = await _trader(FakeRpc(simulated=1000 * 10**18, receipt=None), rails).execute(_plan())
        assert result.unknown is True
        assert result.succeeded is False
        assert "no receipt" in result.reason
        assert rails.is_halted()[0] is True
        assert rails.exposure.open_positions == 1

    @pytest.mark.asyncio
    async def test_a_swap_is_waited_for_until_its_own_deadline_has_passed(self, tmp_path):
        """Past the deadline a late swap can only revert; before it, it can
        still land, so the wait covers the deadline and a margin."""
        rails = _rails(tmp_path)
        trader = _trader(FakeRpc(simulated=1000 * 10**18, receipt=OK_RECEIPT), rails)
        trader.deadline_margin = 30.0
        asked = {}
        original = EvmTrader.wait_for

        async def recording(self, chain, tx_hash, timeout=0.0, interval=0.0):
            asked["timeout"] = timeout
            return await original(self, chain, tx_hash, timeout=0.05, interval=0.01)

        # The trader has slots now (no instance __dict__ to write around its
        # seals), so the wait is recorded on the class, for this test only.
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(EvmTrader, "wait_for", recording)
            await trader.execute(_plan(deadline=int(time.time()) + 600))
        assert asked["timeout"] >= 600 + 30 - 5


class SilentCex:
    def __init__(self):
        self.calls = []

    symbol_rules = staticmethod(serve_loose_rules)

    async def place_limit_ioc(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        raise AssertionError("a swap of unknown outcome must not be hedged")


class TestTheCycleOnAnUnknownOutcome:
    @pytest.mark.asyncio
    async def test_an_unknown_swap_is_exposed_halted_and_not_hedged(self, tmp_path):
        rails = _rails(tmp_path)
        trader = _trader(FakeRpc(simulated=1000 * 10**18, receipt=None), rails)
        cex = SilentCex()
        runner = CycleRunner(trader=trader, cex=cex, rails=rails)
        outcome = await runner.run(
            _plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
            cex_price=0.051, prices_usd={"BNB": 600.0, "USDT": 1.0},
        )
        assert outcome.exposed is True
        assert outcome.complete is False
        assert cex.calls == []
        assert outcome.dex.tx_hash in outcome.exposure_note
        assert "nonce 7" in outcome.exposure_note
        assert rails.is_halted()[0] is True
        assert rails.exposure.open_positions == 1
        assert rails.exposure.realised_pnl_usd == 0.0

    @pytest.mark.asyncio
    async def test_an_approval_of_unknown_outcome_stops_the_swap_behind_it(self, tmp_path):
        rails = _rails(tmp_path)
        rpc = FakeRpc(allowance=0, simulated=1000 * 10**18, receipt=None)
        result = await _trader(rpc, rails).execute(_plan())
        assert len(rpc.sent) == 1  # the approval; the swap never went
        assert result.sent is False
        assert result.unknown is True
        assert rails.is_halted()[0] is True
        assert rails.exposure.open_positions == 0


class TestTheDeadline:
    def test_a_v3_swap_on_a_router02_goes_out_inside_multicall_with_its_deadline(self):
        plan = _plan(deadline=1_900_000_000)
        data = plan.calldata()
        assert data.startswith(SELECTOR_MULTICALL_DEADLINE)
        deadline, calls = decode_abi(["uint256", "bytes[]"], bytes.fromhex(data[10:]))
        assert deadline == 1_900_000_000
        assert len(calls) == 1
        assert "0x" + calls[0].hex() == encode_exact_input_single(
            TOKEN_IN, TOKEN_OUT, 100, TEST_ADDRESS, 50 * 10**18, 995 * 10**18
        )

    @pytest.mark.parametrize("sizes", [[4], [4, 36], [0, 33, 64, 100]])
    def test_the_multicall_encoding_is_the_abis(self, sizes):
        calls = ["0x" + bytes(range(1, 1 + n)).hex() if n else "0x" for n in sizes]
        expected = encode_abi(
            ["uint256", "bytes[]"], [123, [bytes.fromhex(c[2:]) for c in calls]]
        ).hex()
        assert encode_multicall(123, calls) == SELECTOR_MULTICALL_DEADLINE + expected
        assert decode_multicall(encode_multicall(123, calls)) == (123, calls)

    def test_multicall_results_decode_what_the_abi_encodes(self):
        results = [encode_abi(["uint256"], [7]), b"\x01\x02\x03"]
        raw = "0x" + encode_abi(["bytes[]"], [results]).hex()
        assert decode_multicall_results(raw) == [r.hex() for r in results]

    def test_a_truncated_multicall_return_is_refused_not_read_past(self):
        raw = "0x" + encode_abi(["bytes[]"], [[encode_abi(["uint256"], [7])]]).hex()
        with pytest.raises(ValueError):
            decode_multicall_results(raw[:-64])

    @pytest.mark.asyncio
    async def test_the_simulated_output_is_read_from_inside_the_multicall(self, tmp_path):
        trader = _trader(FakeRpc(simulated=1234 * 10**18), _rails(tmp_path))
        assert await trader.simulate(_plan(), "0x" + "1" * 40) == 1234 * 10**18

    @pytest.mark.asyncio
    async def test_a_router_whose_abi_is_unverified_is_refused_before_anything_is_spent(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setattr(evm_trade, "V3_ROUTER_ABI", {})
        rpc = FakeRpc(allowance=0, simulated=1000 * 10**18, receipt=OK_RECEIPT)
        with pytest.raises(UnsafePlan, match="verified swap ABI"):
            await _trader(rpc, _rails(tmp_path)).execute(_plan())
        assert rpc.sent == []

    def test_the_bare_struct_is_still_what_goes_inside(self):
        _, calls = decode_multicall(_plan(deadline=5).calldata())
        assert calls[0].startswith(SELECTOR_EXACT_INPUT_SINGLE)

    def test_the_rehearsal_reads_the_wrapped_swap_back_with_its_deadline(self):
        """The no-broadcast rehearsal proves its calldata by decoding it;
        a decoder that expected the bare struct would fail every V3 route."""
        from scripts.rehearse_live import _decode_exact_input_single

        unpacked = _decode_exact_input_single(_plan(deadline=1_900_000_000).calldata())
        assert unpacked["deadline"] == 1_900_000_000
        assert unpacked["amount_in"] == 50 * 10**18
        assert unpacked["min_out"] == 995 * 10**18
        assert unpacked["recipient"].lower() == TEST_ADDRESS.lower()


STUCK_1559 = {"type": 2, "maxFeePerGas": 100, "maxPriorityFeePerGas": 10}


class TestTheCancel:
    def test_every_price_is_raised_past_the_stuck_one(self):
        fees = replacement_fees(STUCK_1559, {"maxFeePerGas": 50, "maxPriorityFeePerGas": 5})
        assert fees == {"type": 2, "maxFeePerGas": 113, "maxPriorityFeePerGas": 12}
        assert fees["maxFeePerGas"] >= STUCK_1559["maxFeePerGas"] * REPLACEMENT_BUMP

    def test_a_zero_price_is_still_raised(self):
        fees = replacement_fees({"maxFeePerGas": 0, "maxPriorityFeePerGas": 0}, {})
        assert fees["maxFeePerGas"] >= 1 and fees["maxPriorityFeePerGas"] >= 1

    def test_never_below_what_the_chain_asks_now(self):
        fees = replacement_fees({"gasPrice": 1_000}, {"gasPrice": 5_000})
        assert fees == {"gasPrice": 5_000}

    def test_unknown_fees_cannot_be_outbid(self):
        with pytest.raises(UnsafePlan, match="fees are not known"):
            replacement_fees({}, {"gasPrice": 1})

    @pytest.mark.asyncio
    async def test_unarmed_the_cancel_is_built_and_signed_but_not_sent(self):
        rpc = FakeRpc(base_fee=40, tip=5, chain_id=1)
        trader = EvmTrader(rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY))
        # an EIP-1559 chain: BSC is priced the legacy way (test_live_reprice.py)
        result = await trader.cancel("ethereum", 7, STUCK_1559)
        assert result.sent is False and result.reason == "not armed"
        assert rpc.sent == []
        transaction, raw = await trader.build_cancel("ethereum", 7, STUCK_1559)
        assert transaction["to"] == TEST_ADDRESS
        assert transaction["value"] == 0 and transaction["data"] == "0x"
        assert transaction["nonce"] == 7 and transaction["gas"] == 21_000
        assert transaction["maxFeePerGas"] == 113 and transaction["maxPriorityFeePerGas"] == 12
        assert Account.recover_transaction(raw).lower() == TEST_ADDRESS.lower()

    @pytest.mark.asyncio
    async def test_armed_it_goes_out_even_while_halted(self, tmp_path):
        """A halt is when a cancel is needed; the kill switch stops new risk."""
        rails = _rails(tmp_path)
        (tmp_path / KILL_FILE).write_text("stop", encoding="utf-8")
        rpc = FakeRpc(base_fee=40, tip=5, receipt=OK_RECEIPT)
        result = await _trader(rpc, rails).cancel("bsc", 7, STUCK_1559)
        assert len(rpc.sent) == 1
        assert result.succeeded is True
        assert result.tx_hash == _hash(rpc.sent[0])
        assert [line["stage"] for line in _audit(rails) if line["event"] == "cancel"] == [
            "intent", "mined",
        ]
        assert rails.exposure.orders_placed == 1
        assert rails.exposure.open_positions == 0

    @pytest.mark.asyncio
    async def test_unarmed_rails_refuse_it(self, tmp_path):
        rpc = FakeRpc(base_fee=40, tip=5)
        trader = _trader(rpc, _rails(tmp_path, armed=False))
        with pytest.raises(LimitBreached, match="not armed"):
            await trader.cancel("bsc", 7, STUCK_1559)
        assert rpc.sent == []

    @pytest.mark.asyncio
    async def test_a_nonce_already_mined_has_nothing_to_cancel(self, tmp_path):
        rpc = FakeRpc(base_fee=40, tip=5, nonce=9, mined_nonce=8)
        with pytest.raises(UnsafePlan, match="already mined"):
            await _trader(rpc, _rails(tmp_path)).cancel("bsc", 7, STUCK_1559)
        assert rpc.sent == []

    @pytest.mark.asyncio
    async def test_the_gas_ceiling_binds_it_raised_by_the_bump(self, tmp_path):
        trader = _trader(FakeRpc(base_fee=40, tip=5, chain_id=1), _rails(tmp_path))
        trader.max_gas_price_wei = 100
        await trader.build_cancel("ethereum", 7, STUCK_1559)  # 113 outbids a price at the ceiling
        with pytest.raises(UnsafePlan, match="ceiling"):
            await trader.build_cancel("ethereum", 7, {"maxFeePerGas": 200, "maxPriorityFeePerGas": 1})

    def test_the_rails_let_a_cancel_through_a_halt_but_not_past_arming(self, tmp_path):
        armed = _rails(tmp_path / "armed")
        armed.halt("stuck swap")
        armed.check(0.0, kind=CANCEL)
        unarmed = _rails(tmp_path / "unarmed", armed=False)
        with pytest.raises(LimitBreached, match="not armed"):
            unarmed.check(0.0, kind=CANCEL)
        unarmed.check(0.0, kind=CANCEL, rehearsal=True)
