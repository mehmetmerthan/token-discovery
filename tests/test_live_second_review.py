"""The second review's low findings: the router check, the signer's frames,
and a fee paid in KCS.

* The router was accepted unverified whenever the plan did not name its
  pool's factory -- which ``live_once`` produced whenever the pool's own
  ``factory()`` read failed -- and a verification was cached per venue, so
  a pool from another deployment reused it.
* A transaction ``eth_account`` rejects raised inside the signer, whose
  frames hold the key as a plain local; a traceback that captures locals
  printed it.
* The decision assumes the KCS fee discount, and KuCoin takes that fee in
  KCS; with no KCS price every completed cycle halted as unbookable.
"""

from __future__ import annotations

import traceback
from decimal import Decimal

import pytest

import arbsim.live.wallet as wallet_module
from arbsim.exchanges.evm_rpc import RpcError
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapResult, UnsafePlan
from arbsim.live.kucoin_trade import Fill
from arbsim.live.once import FEE_CURRENCIES, cycle_prices, expected_after, kucoin_currencies
from arbsim.live.wallet import SigningFailed, Wallet, check_transaction

from .live_fakes import serve_loose_rules
from .test_evm_trade import FACTORY, TEST_ADDRESS, TEST_KEY, TOKEN_IN, _plan, _trader

HEX_KEY = TEST_KEY.removeprefix("0x").lower()


class TestTheRouterIsAlwaysVerified:
    @pytest.mark.asyncio
    async def test_a_plan_without_its_pools_factory_is_refused_unasked(self):
        trader = _trader()
        with pytest.raises(UnsafePlan, match="cannot be verified"):
            await trader.verified_router(_plan(pool_factory=""))
        assert not [c for c in trader.rpc.calls if c[2].startswith("0xc45a0155")]

    @pytest.mark.asyncio
    async def test_a_verification_is_not_reused_for_another_factory(self):
        trader = _trader(factory=FACTORY)
        await trader.verified_router(_plan())
        with pytest.raises(UnsafePlan, match="different deployment"):
            await trader.verified_router(_plan(pool_factory="0x" + "6" * 40))
        asked = [c for c in trader.rpc.calls if c[2].startswith("0xc45a0155")]
        assert len(asked) == 2

    @pytest.mark.asyncio
    async def test_the_same_factory_is_verified_once(self):
        trader = _trader(factory=FACTORY)
        await trader.verified_router(_plan())
        await trader.verified_router(_plan(pool_factory=FACTORY.upper().replace("0X", "0x")))
        assert len([c for c in trader.rpc.calls if c[2].startswith("0xc45a0155")]) == 1

    @pytest.mark.asyncio
    async def test_an_unreadable_router_factory_is_a_refusal(self):
        trader = _trader()

        async def failing(chain, to, data, block_tag="latest"):
            raise RpcError("timeout")

        object.__setattr__(trader.rpc, "call", failing)
        with pytest.raises(UnsafePlan, match="could not verify"):
            await trader.verified_router(_plan())

    def test_live_once_stops_when_the_pools_factory_cannot_be_read(self):
        """The script no longer swallows the failed read and plans on an
        empty factory; it stops with 'plan refused'."""
        from pathlib import Path

        source = (Path(__file__).resolve().parents[1] / "scripts" / "live_once.py").read_text(encoding="utf-8")
        read = source.index('"0xc45a0155"')
        handler = source[read: read + 600]
        assert "except (RpcError, ValueError)" in handler
        assert "plan refused" in handler
        assert "pass" not in handler.split("try:")[0]


def _transaction(**overrides) -> dict:
    transaction = {
        "chainId": 56, "nonce": 0, "gas": 21_000, "gasPrice": 3_000_000_000,
        "to": TOKEN_IN, "value": 0, "data": "0x",
    }
    transaction.update(overrides)
    return transaction


def _locals_text(exc: BaseException) -> str:
    return "".join(traceback.TracebackException.from_exception(exc, capture_locals=True).format())


class TestTheSignersFramesNeverCarryTheKeyOut:
    @pytest.mark.parametrize("overrides, words", [
        ({"value": -1}, "non-negative"),
        ({"nonce": "7"}, "non-negative integer"),
        ({"gas": True}, "non-negative integer"),
        ({"to": "0xF39FD6E51AAD88F6F4CE6AB8827279CFFFB92266".lower()[:-1] + "X"}, "20-byte"),
        ({"to": "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92267"}, "checksum"),
        ({"surprise": 1}, "unknown field"),
        ({"data": "0x123"}, "whole bytes"),
        ({"chainId": 0}, "positive"),
        ({"type": 9}, "unsupported"),
    ])
    def test_what_the_signer_would_choke_on_is_refused_first(self, overrides, words, monkeypatch):
        monkeypatch.setattr(wallet_module, "_require_eth_account", lambda: pytest.fail("signer reached"))
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        with pytest.raises(ValueError, match=words) as caught:
            wallet.sign_transaction(_transaction(**overrides))
        assert HEX_KEY not in _locals_text(caught.value).lower()

    def test_a_checksummed_or_lowercase_address_passes(self):
        check_transaction(_transaction(to=TEST_ADDRESS))
        check_transaction(_transaction(to=TEST_ADDRESS.lower()))
        check_transaction(_transaction(type=2, maxFeePerGas=10, maxPriorityFeePerGas=1))

    def test_an_error_inside_the_real_signer_leaves_no_frame_behind(self):
        """A malformed access list passes the field checks and is refused by
        eth_account itself, inside the frames that hold the key."""
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        with pytest.raises(SigningFailed) as caught:
            wallet.sign_transaction(_transaction(
                type=2, maxFeePerGas=10, maxPriorityFeePerGas=1, accessList="garbage",
            ))
        error = caught.value
        assert error.__context__ is None and error.__cause__ is None
        assert HEX_KEY not in _locals_text(error).lower()

    def test_a_signer_error_quoting_the_key_is_withheld(self, monkeypatch):
        class Leaky:
            @staticmethod
            def from_key(key):
                class Signer:
                    def sign_transaction(self, transaction):
                        held = key  # noqa: F841 - a local, as eth_account's frames have
                        raise TypeError(f"bad field near {key}")
                return Signer()

        monkeypatch.setattr(wallet_module, "_require_eth_account", lambda: Leaky)
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        with pytest.raises(SigningFailed) as caught:
            wallet.sign_transaction(_transaction())
        assert "withheld" in str(caught.value)
        assert caught.value.__context__ is None
        assert HEX_KEY not in _locals_text(caught.value).lower()

    def test_a_valid_transaction_still_signs(self):
        wallet = Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY)
        assert wallet.sign_transaction(_transaction()).removeprefix("0x")


class _KcsFeeCex:
    """Fills in full and charges its fee in KCS, as the discount does."""

    symbol_rules = staticmethod(serve_loose_rules)

    def __init__(self):
        self.size = Decimal(0)

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
        self.size = Decimal(size_base)

        class Order:
            order_id = "ord-1"
            dry = False

        return Order()

    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        return Fill(order_id=order_id, size=self.size, funds=self.size * Decimal("0.5"),
                    fee=Decimal("0.01"), fee_currency="KCS", active=False,
                    raw={"id": order_id, "dealSize": str(self.size), "dealFunds": str(self.size * Decimal("0.5")),
                         "fee": "0.01", "feeCurrency": "KCS", "side": "sell"})


class _SettledTrader:
    async def execute(self, plan, notional_usd=None):
        return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True,
                          simulated_out_raw=100 * 10**18, delivered_out_raw=100 * 10**18)

    async def decimals(self, chain, token):
        return 18


class TestAFeeInKcsIsPricedAndReconciled:
    TICKERS = {
        "BNB-USDT": {"buy": "599", "sell": "601"},
        "KCS-USDT": {"buy": "9.9", "sell": "10.1"},
    }

    def test_the_cycle_prices_include_kcs_from_the_tickers(self):
        prices = cycle_prices(self.TICKERS, "BNB", "USDT")
        assert prices == {"USDT": 1.0, "BNB": 600.0, "KCS": 10.0}
        assert "KCS" in FEE_CURRENCIES

    def test_an_unreadable_kcs_ticker_is_left_out_not_priced_at_zero(self):
        prices = cycle_prices({"BNB-USDT": self.TICKERS["BNB-USDT"], "KCS-USDT": {"buy": None}}, "BNB", "USDT")
        assert "KCS" not in prices

    @pytest.mark.asyncio
    async def test_a_complete_cycle_with_a_kcs_fee_is_booked_not_halted(self):
        from .test_live_cycle import FakeRails, _plan as cycle_plan

        rails = FakeRails()
        runner = CycleRunner(trader=_SettledTrader(), cex=_KcsFeeCex(), rails=rails)
        outcome = await runner.run(
            cycle_plan(), "HANA-USDT", Direction.BUY_DEX_SELL_CEX, cex_price=0.5,
            prices_usd=cycle_prices(self.TICKERS, "BNB", "USDT"),
        )
        assert outcome.complete is True
        assert outcome.pnl_usd == pytest.approx(-50.0 + 50.0 - 0.01 * 10.0)
        assert rails.settled == [outcome.pnl_usd]
        assert rails.is_halted()[0] is False

    def test_the_kcs_balance_is_read_and_expected_to_pay_the_fee(self):
        assert kucoin_currencies("POP", "USDT") == ("POP", "USDT", "KCS")

        class Outcome:
            dex = None
            hedge_unknown = False
            cex_order_id = "ord-1"
            fill = {"dealSize": "100", "dealFunds": "50", "fee": "0.01", "feeCurrency": "KCS", "side": "sell"}

        before = {"kucoin POP": Decimal(1000), "kucoin USDT": Decimal(0), "kucoin KCS": Decimal(2)}
        expected, unknown = expected_after(
            before, Outcome(), amount_in_raw=0, buys_base=True, base_symbol="POP", quote_symbol="USDT",
            native_symbol="BNB", base_decimals=18, quote_decimals=18,
        )
        assert unknown == ""
        assert expected["kucoin KCS"] == Decimal("1.99")
        assert expected["kucoin POP"] == Decimal(900) and expected["kucoin USDT"] == Decimal(50)
