"""The review's low findings: small, and each one a way to be wrong quietly.

* Base's PancakeSwap router takes the deadline inside the swap struct; the
  table sent it SwapRouter02's struct, which it does not have.
* The chain id was read from the node and never compared with the chain's
  own: an endpoint serving another chain would have had the transaction
  signed for that chain.
* The gas ceiling defaulted to zero, which switched it off.
* Amounts went raw -> float -> raw: a double holds 53 bits, an 18-decimal
  amount of a cheap token needs 75, so an approval could round below the
  swap it was for and a rehearsal's minimum was computed from a float.
* Secrets were redacted in every repr but the wallet and the credentials
  were dataclasses (``asdict`` and ``vars`` handed the key back), and the
  key sat in plain locals that a traceback capturing locals prints.
"""

from __future__ import annotations

import copy
import dataclasses
import pickle
import time
import traceback

import pytest
from eth_abi import decode as decode_abi

import arbsim.live.kucoin_trade as kucoin_trade
import arbsim.live.wallet as wallet_module
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.dex_quote import quote_exact_in
from arbsim.live.evm_trade import (
    DEFAULT_MAX_GAS_PRICE_WEI,
    GWEI,
    SELECTOR_APPROVE,
    SELECTOR_EXACT_INPUT_SINGLE_DEADLINE,
    EvmTrader,
    SwapPlan,
    UnsafePlan,
)
from arbsim.live.kucoin_trade import sign_request
from arbsim.live.secret import Secret
from arbsim.live.wallet import PRIVATE_KEY, MissingKey, Wallet, load

from .live_fakes import OpenRails
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, TOKEN_OUT, FakeRpc

KEY_HEX = TEST_KEY.removeprefix("0x")
OK_RECEIPT = {"status": "0x1", "gasUsed": hex(21_000), "effectiveGasPrice": hex(10**9)}


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc", dex="pancakeswap", kind="v3", token_in=TOKEN_IN, token_out=TOKEN_OUT,
        amount_in_raw=10**18, min_out_raw=995 * 10**15, quoted_out_raw=10**18,
        recipient=TEST_ADDRESS, fee_bps=1.0, pool_factory=FACTORY,
        quote_token=TOKEN_IN, quote_usd=1.0, deadline=int(time.time()) + 60,
    )
    base.update(overrides)
    return SwapPlan(**base)


def _trader(rpc, *, armed=False, **fields) -> EvmTrader:
    return EvmTrader(
        rpc=rpc, wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY), armed=armed,
        rails=OpenRails() if armed else None, receipt_timeout=0.05, receipt_interval=0.01,
        **fields,
    )


def _rendered_with_locals(exc: BaseException) -> str:
    return "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


class TestBasePancakeSwapTakesTheDeadlineStruct:
    def test_the_swap_is_the_periphery_struct_with_its_deadline(self):
        plan = _plan(chain="base", deadline=1_900_000_000)
        data = plan.calldata()
        assert data.startswith(SELECTOR_EXACT_INPUT_SINGLE_DEADLINE)
        (fields,) = decode_abi(
            ["(address,address,uint24,address,uint256,uint256,uint256,uint160)"],
            bytes.fromhex(data[10:]),
        )
        token_in, token_out, fee, recipient, deadline, amount_in, min_out, limit = fields
        assert (token_in.lower(), token_out.lower()) == (TOKEN_IN, TOKEN_OUT)
        assert (fee, deadline, amount_in, min_out, limit) == (
            100, 1_900_000_000, 10**18, 995 * 10**15, 0,
        )
        assert recipient.lower() == TEST_ADDRESS.lower()

    @pytest.mark.asyncio
    async def test_its_output_is_the_single_word_it_returns(self):
        trader = _trader(FakeRpc(simulated=777 * 10**15, chain_id=8453, gas_price=10**8))
        assert await trader.simulate(_plan(chain="base"), "0x" + "1" * 40) == 777 * 10**15

    def test_the_rehearsal_reads_the_struct_back_with_its_deadline(self):
        from scripts.rehearse_live import _decode_exact_input_single

        unpacked = _decode_exact_input_single(_plan(chain="base", deadline=1_900_000_000).calldata())
        assert unpacked["deadline"] == 1_900_000_000
        assert unpacked["amount_in"] == 10**18 and unpacked["min_out"] == 995 * 10**15


class TestTheChainIdIsTheChainsOwn:
    @pytest.mark.asyncio
    async def test_an_endpoint_serving_another_chain_is_refused_before_signing(self):
        """BSC's testnet is chain 97; a transaction signed for it is valid there."""
        rpc = FakeRpc(chain_id=97, receipt=OK_RECEIPT)
        with pytest.raises(UnsafePlan, match="chain id 97, not 56"):
            await _trader(rpc, armed=True).execute(_plan())
        assert rpc.sent == []

    @pytest.mark.asyncio
    async def test_the_rehearsal_is_refused_the_same_way(self):
        with pytest.raises(UnsafePlan, match="chain id 97"):
            await _trader(FakeRpc(chain_id=97)).execute(_plan())

    @pytest.mark.asyncio
    async def test_a_chain_the_table_does_not_name_is_refused(self):
        trader = _trader(FakeRpc(chain_id=250), max_gas_price_wei=GWEI)
        with pytest.raises(UnsafePlan, match="no chain id is known"):
            await trader.build_cancel("fantom", 0, {"gasPrice": 1})


class TestTheGasCeilingIsOnByDefault:
    @pytest.mark.asyncio
    async def test_a_spike_is_refused_without_anyone_setting_a_ceiling(self):
        """10 gwei on BSC, where the review read 0.05: twice the 5 gwei default."""
        rpc = FakeRpc(gas_price=10 * GWEI, receipt=OK_RECEIPT)
        with pytest.raises(UnsafePlan, match="ceiling"):
            await _trader(rpc, armed=True).execute(_plan())
        assert rpc.sent == []

    def test_each_traded_chain_has_one(self):
        trader = _trader(FakeRpc())
        assert trader.gas_ceiling("bsc") == 5 * GWEI
        for chain in ("ethereum", "arbitrum", "base", "optimism", "avalanche"):
            assert trader.gas_ceiling(chain) == DEFAULT_MAX_GAS_PRICE_WEI[chain]

    def test_it_cannot_be_switched_off(self):
        with pytest.raises(UnsafePlan, match="cannot be switched off"):
            _trader(FakeRpc(), max_gas_price_wei=0).gas_ceiling("bsc")

    def test_a_chain_without_a_default_needs_one_set(self):
        with pytest.raises(UnsafePlan, match="no gas ceiling is known"):
            _trader(FakeRpc()).gas_ceiling("fantom")
        assert _trader(FakeRpc(), max_gas_price_wei=GWEI).gas_ceiling("fantom") == GWEI


class TestAmountsStayIntegers:
    @pytest.mark.asyncio
    async def test_an_approval_covers_the_swap_to_the_last_unit(self):
        """2**60 + 1 times 1.0 is 2**60 as a double: one unit short, and the
        swap it was sent for would revert on its allowance."""
        estimates: list[str] = []

        class RecordingRpc(FakeRpc):
            async def estimate_gas(self, chain, transaction):
                estimates.append(transaction["data"])
                return await super().estimate_gas(chain, transaction)

        amount = 2**60 + 1
        plan = _plan(amount_in_raw=amount, min_out_raw=995 * 10**15, quoted_out_raw=10**18)
        await _trader(RecordingRpc(allowance=0)).ensure_approval(plan, "0x" + "5" * 40)
        approvals = [data for data in estimates if data.startswith(SELECTOR_APPROVE)]
        assert int(approvals[0][-64:], 16) == amount

    @pytest.mark.asyncio
    async def test_a_router_quote_keeps_its_integer_answer(self):
        """10**30 + 7 is not a double; the plan must see the router's integer."""

        class Quoter:
            async def call(self, chain, to, data, block_tag="latest"):
                return "0x" + f"{10**30 + 7:064x}"

        quote = await quote_exact_in(
            Quoter(), "bsc", "pancakeswap", TOKEN_OUT, TOKEN_IN, 10**24, 18, 18, 0.0,
            kind="v3", fee_bps=1.0,
        )
        assert quote.amount_out_raw == 10**30 + 7
        assert quote.amount_in_raw == 10**24

    def test_the_rehearsal_sizes_and_bounds_in_exact_arithmetic(self):
        from scripts.rehearse_live import min_out_for, raw_amount

        assert raw_amount(50.0, 0.002, 18) == 25_000 * 10**18  # the float gave ...997902848
        assert min_out_for(10**30 + 7, 50) == (10**30 + 7) * 9_950 // 10_000


class TestSecretsStayOutOfSight:
    def test_a_wallet_dumped_as_a_dict_does_not_hold_the_key_in_clear(self):
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        dumped = str(dataclasses.asdict(wallet)) + str(copy.deepcopy(wallet))
        assert KEY_HEX not in dumped
        with pytest.raises(TypeError):
            vars(wallet)
        with pytest.raises(TypeError):
            pickle.dumps(wallet)

    def test_the_wallet_still_signs_with_the_key_it_hides(self):
        from eth_account import Account

        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        raw = wallet.sign_transaction({"chainId": 56, "nonce": 0, "gas": 21_000,
                                       "gasPrice": GWEI, "to": TOKEN_IN, "value": 0})
        assert Account.recover_transaction(raw).lower() == TEST_ADDRESS.lower()

    def test_credentials_dumped_as_a_dict_do_not_hold_the_secret(self):
        credentials = KuCoinCredentials(key="k", secret="S3cr3tValue", passphrase="Pa55Value")
        dumped = str(dataclasses.asdict(credentials)) + repr(credentials)
        assert "S3cr3tValue" not in dumped and "Pa55Value" not in dumped

    def test_a_traceback_with_locals_from_loading_the_key_does_not_show_it(self, monkeypatch):
        """Hardhat's public key #0, set for this test only."""
        monkeypatch.setenv(PRIVATE_KEY, TEST_KEY)

        def missing():
            raise MissingKey("signing needs the 'eth-account' package")

        monkeypatch.setattr(wallet_module, "_require_eth_account", missing)
        with pytest.raises(MissingKey) as caught:
            load()
        leaked = KEY_HEX in _rendered_with_locals(caught.value)
        assert not leaked, "the key is in a traceback's locals"

    def test_a_traceback_with_locals_from_signing_does_not_show_the_secret(self, monkeypatch):
        credentials = KuCoinCredentials(key="k", secret="S3cr3tValue", passphrase="Pa55Value")

        def broken(*args, **kwargs):
            raise RuntimeError("encoder failed")

        monkeypatch.setattr(kucoin_trade.base64, "b64encode", broken)
        with pytest.raises(RuntimeError) as caught:
            sign_request(credentials, "GET", "/api/v1/accounts", "", 1)
        text = _rendered_with_locals(caught.value)
        leaked = "S3cr3tValue" in text or "Pa55Value" in text
        assert not leaked, "a secret is in a traceback's locals"

    def test_a_secret_is_redacted_however_it_is_printed(self):
        secret = Secret("hunter2")
        assert "hunter2" not in f"{secret} {secret!r} {secret:>20} {[secret]} {copy.copy(secret)}"
        assert secret == Secret("hunter2") and secret != Secret("other")
        assert secret.reveal() == "hunter2"
        with pytest.raises(AttributeError):
            secret._value = "changed"
