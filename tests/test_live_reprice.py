"""The cycle is priced again at send time, and receipts are read at the chain's pace."""

from decimal import Decimal

from arbsim.live.cycle import Direction
from arbsim.live.evm_trade import RECEIPT_INTERVAL, receipt_interval_for
from arbsim.live.once import Decision, repriced_problem, short_of


def test_a_cycle_still_trading_the_same_way_goes_ahead():
    now = Decision(True, Direction.BUY_DEX_SELL_CEX, "condition met")
    assert repriced_problem(Direction.BUY_DEX_SELL_CEX, now, forced=False) == ""


def test_a_gap_that_closed_while_the_person_read_the_plan_stops_the_cycle():
    now = Decision(False, Direction.BUY_DEX_SELL_CEX, "the cycle makes $0.02, under the $0.10 minimum")
    problem = repriced_problem(Direction.BUY_DEX_SELL_CEX, now, forced=False)
    assert "no longer trades" in problem and "$0.02" in problem


def test_a_market_that_turned_the_other_way_stops_the_cycle():
    now = Decision(True, Direction.BUY_CEX_SELL_DEX, "condition met")
    assert "other way" in repriced_problem(Direction.BUY_DEX_SELL_CEX, now, forced=False)


def test_a_rehearsal_of_a_refused_cycle_is_shown_regardless():
    now = Decision(False, "", "the taker condition is not met")
    assert repriced_problem(Direction.BUY_DEX_SELL_CEX, now, forced=True) == ""


def test_a_hedge_that_needs_more_than_the_account_held_is_named():
    assert short_of({"USDT": Decimal("51.2")}, {"USDT": Decimal("50")}) == "USDT 51.2 needed, 50 held"
    assert short_of({"POP": Decimal("27000")}, {"POP": Decimal("27000")}) == ""
    assert "0 held" in short_of({"POP": Decimal("1")}, {})


def test_receipts_are_read_at_about_half_a_block():
    assert receipt_interval_for("bsc") == 0.25
    assert receipt_interval_for("BSC") == 0.25
    assert receipt_interval_for("ethereum") == 1.0
    assert receipt_interval_for("polygon") == RECEIPT_INTERVAL


def test_bsc_is_priced_the_legacy_way_at_the_relays_floor_or_above():
    import asyncio

    from arbsim.live.evm_trade import BSC_MIN_GAS_PRICE_WEI, current_fees

    class Chain:
        def __init__(self, price):
            self.price = price

        async def gas_price(self, chain):
            return self.price

        async def base_fee(self, chain):
            return 0

        async def max_priority_fee(self, chain):
            return 50_000_000

    assert asyncio.run(current_fees(Chain(10_000_000), "bsc")) == {"gasPrice": BSC_MIN_GAS_PRICE_WEI}
    assert asyncio.run(current_fees(Chain(120_000_000), "bsc")) == {"gasPrice": 120_000_000}
    assert asyncio.run(current_fees(Chain(1), "ethereum"))["type"] == 2


def test_the_swap_deadline_follows_the_chains_block_time():
    from arbsim.live.evm_trade import DEADLINE_SECONDS, deadline_margin_for, deadline_seconds_for

    assert deadline_seconds_for("bsc") == 20 and deadline_margin_for("bsc") == 10.0
    assert deadline_seconds_for("ethereum") == 120
    assert deadline_seconds_for("polygon") == DEADLINE_SECONDS
