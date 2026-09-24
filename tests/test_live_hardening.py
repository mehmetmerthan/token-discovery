"""The arming decision is made once, and a rehearsal prints no credential.

The audit found the live code cannot transmit unarmed, and three things
worth tightening: ``armed`` was a plain attribute any holder could flip,
even between the awaits inside a send; the signed request's default repr
printed the API key; and an armed system could never approve its first
trade because the rails refused the approval's zero notional.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.kucoin_trade import KuCoinTrader, OrderResult, sign_request
from arbsim.live.safety import LimitBreached, SafetyRails

from .test_evm_trade import _trader

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")


class TestArmingIsFixedAtConstruction:
    def test_the_evm_trader_cannot_be_armed_afterwards(self):
        trader = _trader(armed=False)
        with pytest.raises(AttributeError, match="cannot be changed"):
            trader.armed = True
        assert trader.armed is False

    def test_the_evm_trader_cannot_be_disarmed_afterwards_either(self):
        trader = _trader(armed=True)
        with pytest.raises(AttributeError):
            trader.armed = False

    def test_other_attributes_still_move(self):
        trader = _trader(armed=False)
        trader.max_gas_price_wei = 10**10
        assert trader.max_gas_price_wei == 10**10

    def test_the_kucoin_trader_has_no_setter(self):
        trader = KuCoinTrader(session=None, credentials=CREDS, armed=False)
        with pytest.raises(AttributeError):
            trader.armed = True
        assert trader.armed is False


class TestNothingPrintsTheKey:
    def test_a_signed_request_redacts_its_headers(self):
        request = sign_request(CREDS, "POST", "/api/v1/orders", "{}", 1)
        assert "KC-API-KEY" in request.headers
        assert "apikey" not in repr(request)
        assert "apisecret" not in repr(request)
        assert "redacted" in repr(request)

    def test_an_order_result_carrying_the_request_is_safe_to_print(self):
        request = sign_request(CREDS, "POST", "/api/v1/orders", "{}", 1)
        result = OrderResult(
            order_id="", symbol="TUT-USDT", side="buy", size=Decimal("1"),
            price=Decimal("0.5"), dry=True, request=request,
        )
        assert "apikey" not in repr(result)


class TestApprovalsPassTheRailsWhenArmed:
    def test_an_armed_system_may_approve(self, tmp_path):
        rails = SafetyRails(directory=tmp_path, armed=True)
        rails.check(0.0, approval=True)  # does not raise

    def test_an_unarmed_system_still_may_not(self, tmp_path):
        rails = SafetyRails(directory=tmp_path, armed=False)
        with pytest.raises(LimitBreached, match="not armed"):
            rails.check(0.0, approval=True)

    def test_a_zero_notional_order_is_still_refused(self, tmp_path):
        rails = SafetyRails(directory=tmp_path, armed=True)
        with pytest.raises(LimitBreached, match="non-positive"):
            rails.check(0.0)
