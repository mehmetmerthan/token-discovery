"""'Pay Fees with KCS' on: the decision, the preflight and the reconciliation.

KuCoin's help page (support 30380295503769) describes the discounted fee two
ways -- the fee rebated in USDT and 80% of it taken in KCS, or the whole fee
paid in USDT and 20% paid back in KCS -- and says the KCS may come from the
Trading or the Funding account.  None of it has been seen on a real fill, so
the reconciliation after a cycle accepts each description, and still refuses a
balance none of them explains (2026-10-01).
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbsim.config import Config
from arbsim.live.cycle import CycleOutcome, Direction
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import FeeCheck, Preflight
from arbsim.live.runner import reconcile
from scripts import kucoin_preflight

from .test_live_runner import _opportunity, _setup

KCS_USD = 10.0
PRICES = {"USDT": 1.0, "BNB": 600.0, "KCS": KCS_USD}
FEE = Decimal("0.03")  # 0.3% of a $10 hedge, as the fill reports it (in USDT)


def _cycle():
    """A sale of 1,700 WOD on KuCoin for 10.00 USDT, after a buy on chain for 10 USDT."""
    before = {"wallet WOD": Decimal(0), "wallet USDT": Decimal(10), "wallet BNB": Decimal("0.002"),
              "kucoin WOD": Decimal(1700), "kucoin USDT": Decimal(20), "kucoin KCS": Decimal("0.3")}
    outcome = CycleOutcome(
        direction=Direction.BUY_DEX_SELL_CEX, complete=True, pnl_usd=0.0,
        dex=SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True, gas_used=0, effective_gas_price=0,
                       delivered_out_raw=1_700 * 10**18),
        fill={"dealSize": "1700", "dealFunds": "10.00", "fee": str(FEE), "feeCurrency": "USDT", "side": "sell"},
    )
    opp = _opportunity()
    opp.amount_in_raw = 10 * 10**18
    # what every reading agrees on: the swap and the hedge themselves
    after = {"wallet WOD": Decimal(1700), "wallet USDT": Decimal(0), "wallet BNB": Decimal("0.002"),
             "kucoin WOD": Decimal(0), "kucoin USDT": Decimal(30), "kucoin KCS": Decimal("0.3")}
    return before, after, outcome, opp


def _reconcile(after_changes: dict):
    before, after, outcome, opp = _cycle()
    after = {**after, **after_changes}
    return reconcile(_setup(), before, after, outcome, opp, prices=PRICES, gas_price_wei=50_000_000,
                     kcs_discount=0.2)


def test_the_fee_paid_in_usdt_as_reported():
    assert _reconcile({"kucoin USDT": Decimal(30) - FEE}) == ([], "as reported")


def test_the_fee_rebated_in_usdt_and_taken_in_kcs_at_the_discount():
    paid_kcs = FEE * Decimal("0.8") / Decimal(str(KCS_USD))
    differences, reading = _reconcile({"kucoin KCS": Decimal("0.3") - paid_kcs})
    assert differences == [] and reading == "the fee paid in KCS"


def test_the_fee_paid_in_full_and_the_discount_rebated_in_kcs():
    rebate_kcs = FEE * Decimal("0.2") / Decimal(str(KCS_USD))
    differences, reading = _reconcile({"kucoin USDT": Decimal(30) - FEE, "kucoin KCS": Decimal("0.3") + rebate_kcs})
    assert differences == [] and reading == "the fee paid in full, the discount rebated in KCS"


def test_a_balance_no_reading_explains_still_halts():
    differences, reading = _reconcile({"kucoin USDT": Decimal(30) - FEE - Decimal("0.05")})
    assert differences and reading == ""


def _report(kcs: str) -> Preflight:
    report = Preflight(balance_account="trade", balances={"USDT": Decimal(20), "KCS": Decimal(kcs)})
    report.fees["WOD-USDT"] = FeeCheck(symbol="WOD-USDT", taker=Decimal("0.003"), class_taker=Decimal("0.003"))
    return report


def test_the_preflight_shows_kcs_in_both_accounts_and_the_discounted_decision():
    fees = Config().fees
    fees.holds_kcs = True
    lines = "\n".join(kucoin_preflight.report_lines(_report("0.1"), ["WOD-USDT"], {}, fees,
                                                    funding={"KCS": Decimal("0.2")}))
    assert "KCS (fee)         trading 0.1, funding 0.2" in lines
    assert "decision 0.24%" in lines and "before the KCS discount" in lines
    assert "WARNINGS" not in lines


def test_the_preflight_warns_when_the_discount_is_asked_for_and_no_kcs_is_held():
    fees = Config().fees
    fees.holds_kcs = True
    lines = "\n".join(kucoin_preflight.report_lines(_report("0"), ["WOD-USDT"], {}, fees, funding={}))
    assert "holds no KCS" in lines


def test_the_first_live_fill_reconciles_and_its_fee_is_valued_as_paid(tmp_path, monkeypatch):
    """2026-10-01: a 0.026827524 USDT fee reported, USDT not charged, 0.00203928 KCS taken
    at a KCS price of 7.3775 -- 56% of the fee, not the 80% the help page states."""
    from .test_live_runner import _loop

    before, after, outcome, opp = _cycle()
    fee = Decimal("0.026827524")
    outcome.fill = {**outcome.fill, "fee": str(fee)}
    prices = {"USDT": 1.0, "BNB": 600.0, "KCS": 7.3775}
    after = {**after, "kucoin KCS": Decimal("0.3") - Decimal("0.00203928")}
    differences, reading = reconcile(_setup(), before, after, outcome, opp, prices=prices,
                                     gas_price_wei=50_000_000, kcs_discount=0.2)
    assert differences == [] and reading == "the fee paid in KCS"
    loop = _loop(tmp_path, monkeypatch)
    monkeypatch.setattr(loop.venues, "prices", lambda: prices)
    loop._fee_as_paid(before, after, outcome)
    assert loop.summary.fee_correction_usd == pytest.approx(float(fee) - 0.00203928 * 7.3775)
