"""The arithmetic of one live cycle: decide, size, preflight, reconcile.

``scripts/live_once.py`` does the I/O; ``arbsim.live.once`` holds every
number it acts on.  The decision must be the engine's own -- a runner that
decided on a different condition from the one the simulator was judged on
would be testing a different strategy -- and every amount must reach the
venues in their own integers, rounded toward the side that never spends
more than was decided.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from arbsim.config import Config
from arbsim.core.amm import Side, slippage_exact
from arbsim.core.models import Strategy
from arbsim.core.orderbook import Level, OrderBook
from arbsim.live.cycle import CycleOutcome, Direction
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import SymbolRules
from arbsim.live.once import (
    APPROVAL_GAS_BUDGET,
    GAS_PRICE_HEADROOM,
    SWAP_GAS_BUDGET,
    cex_needs,
    confirmation_phrase,
    confirmed,
    decide,
    evm_problems,
    executable,
    expected_after,
    gas_budget_wei,
    min_out_raw,
    quote_raw_for_usd,
    raw_from_units,
    sale_size,
    staleness,
    taker_condition,
    units_from_raw,
    walk_asks,
    walk_bids,
)
from arbsim.sim.quoting import breakeven_spread_bps, reference_price_usd

from .factories import make_book, make_pool, make_route

POP_RULES = SymbolRules.from_api(
    {
        "symbol": "TKN-USDT", "baseCurrency": "TKN", "quoteCurrency": "USDT",
        "baseMinSize": "1", "quoteMinSize": "0.1", "baseIncrement": "1",
        "quoteIncrement": "0.000001", "priceIncrement": "0.0001", "minFunds": "0.1",
        "enableTrading": True,
    }
)


def _route(fee_class: float = 3.0):
    route = make_route(pool=make_pool(quote_symbol="USDT"))
    route.adopt_cex_fees((0.001 * fee_class, 0.001 * fee_class), None)
    return route


def _book(bids, asks) -> OrderBook:
    return OrderBook(
        symbol="TKN-USDT",
        bids=tuple(Level(p, s) for p, s in bids),
        asks=tuple(Level(p, s) for p, s in asks),
    )


class TestTheDecisionIsTheEngines:
    def test_no_gap_is_no_direction_and_says_why(self):
        route = _route()
        condition = taker_condition(route, route.pool.to_pool(), make_book(mid=2.0), Config(), 50.0)
        assert condition.direction == ""
        assert "no gap" in condition.reason

    def test_cheap_on_the_exchange_is_buy_there_sell_on_chain(self):
        """Our bid at the pool less the spread crosses the best ask."""
        route = _route()
        condition = taker_condition(route, route.pool.to_pool(), make_book(mid=1.90), Config(), 50.0)
        assert condition.direction == Direction.BUY_CEX_SELL_DEX
        assert condition.our_bid >= condition.best_ask

    def test_dear_on_the_exchange_is_buy_on_chain_sell_there(self):
        route = _route()
        condition = taker_condition(route, route.pool.to_pool(), make_book(mid=2.10), Config(), 50.0)
        assert condition.direction == Direction.BUY_DEX_SELL_CEX
        assert condition.our_ask <= condition.best_bid

    def test_spread_is_break_even_plus_margin_clamped_as_the_engine_computes_it(self):
        """The formula measure_taker_reality and TokenBot use, recomputed here
        from the simulator's own functions rather than from the code under test."""
        config = Config()
        route = _route()
        pool = route.pool.to_pool()
        condition = taker_condition(route, pool, make_book(mid=2.0), config, 50.0)
        reference = reference_price_usd(route, pool, 1.0)
        slip = slippage_exact(pool, 50.0 / reference, Side.SELL_BASE)
        breakeven = breakeven_spread_bps(route, config, 50.0, slip, 0.0, style="taker")
        spread = max(
            config.strategy.min_spread_bps,
            min(config.strategy.max_spread_bps, breakeven + config.strategy.target_margin_bps),
        )
        assert condition.breakeven_bps == pytest.approx(breakeven)
        assert condition.spread_bps == pytest.approx(spread)

    def test_the_markets_own_fee_class_raises_the_bar(self):
        """Class 3 at 0.3% a side, 24 bps after the KCS discount, against 8."""
        config = Config()
        low = taker_condition(_route(1.0), _route(1.0).pool.to_pool(), make_book(), config, 50.0)
        high = taker_condition(_route(3.0), _route(3.0).pool.to_pool(), make_book(), config, 50.0)
        assert low.taker_fee == pytest.approx(0.0008)
        assert high.taker_fee == pytest.approx(0.0024)
        # One exchange leg on a two-point route: 24 - 8 = 16 bps more to clear.
        assert high.breakeven_bps - low.breakeven_bps == pytest.approx(16.0, abs=0.01)

    def test_a_triangular_route_is_refused(self):
        route = make_route(strategy=Strategy.TRIANGULAR, bridge_symbol="BNB-USDT")
        condition = taker_condition(route, route.pool.to_pool(), make_book(mid=1.5), Config(), 50.0)
        assert condition.direction == ""
        assert "bridge" in condition.reason


class TestTheExecutablePrice:
    BOOK = _book(bids=[(2.00, 10), (1.99, 10), (1.90, 100)], asks=[(2.01, 10), (2.02, 10), (2.20, 100)])

    def test_walks_stop_at_the_limit(self):
        assert walk_bids(self.BOOK, Decimal(25), Decimal("1.99")) == (Decimal(20), Decimal("39.90"))
        assert walk_asks(self.BOOK, Decimal(25), Decimal("2.02")) == (Decimal(20), Decimal("40.30"))

    def test_a_buy_on_chain_is_priced_at_the_bids_less_the_fee_and_gas(self):
        priced = executable(
            Direction.BUY_DEX_SELL_CEX, dex_quote=Decimal(30), dex_base=Decimal("15.7"),
            rules=POP_RULES, book=self.BOOK, limit=Decimal("1.99"), taker_fee=0.0024, gas_usd=0.15,
        )
        # 15 on the increment: 10 at 2.00 and 5 at 1.99.
        assert priced.size == Decimal(15)
        assert priced.cex_quote == Decimal("29.95")
        assert priced.pnl_usd == pytest.approx(29.95 * (1 - 0.0024) - 30 - 0.15)
        assert priced.problem == ""

    def test_a_sale_on_chain_is_priced_at_the_asks_plus_the_fee(self):
        priced = executable(
            Direction.BUY_CEX_SELL_DEX, dex_quote=Decimal(45), dex_base=Decimal(20),
            rules=POP_RULES, book=self.BOOK, limit=Decimal("2.02"), taker_fee=0.0024, gas_usd=0.15,
        )
        assert priced.cex_quote == Decimal("40.30")
        assert priced.pnl_usd == pytest.approx(45 - 40.30 * 1.0024 - 0.15)

    def test_a_hedge_the_book_cannot_fill_inside_its_limit_is_a_problem_with_no_pnl(self):
        """A P&L on the part the book can take would book an open position as profit."""
        priced = executable(
            Direction.BUY_CEX_SELL_DEX, dex_quote=Decimal(60), dex_base=Decimal(25),
            rules=POP_RULES, book=self.BOOK, limit=Decimal("2.02"), taker_fee=0.0024, gas_usd=0.15,
        )
        assert priced.pnl_usd is None
        assert "only 20 of 25" in priced.problem

    def test_a_hedge_below_the_exchange_minimum_is_a_problem(self):
        priced = executable(
            Direction.BUY_DEX_SELL_CEX, dex_quote=Decimal(1), dex_base=Decimal("0.5"),
            rules=POP_RULES, book=self.BOOK, limit=Decimal("1.99"), taker_fee=0.0024, gas_usd=0.0,
        )
        assert "cannot be placed" in priced.problem
        assert priced.pnl_usd is None


class TestDecide:
    def _condition(self, direction):
        route = _route()
        mid = {Direction.BUY_CEX_SELL_DEX: 1.9, Direction.BUY_DEX_SELL_CEX: 2.1, "": 2.0}[direction]
        return taker_condition(route, route.pool.to_pool(), make_book(mid=mid), Config(), 50.0)

    def _priced(self, pnl, problem=""):
        priced = executable(
            Direction.BUY_DEX_SELL_CEX, dex_quote=Decimal(30), dex_base=Decimal(15),
            rules=POP_RULES, book=TestTheExecutablePrice.BOOK, limit=Decimal("1.99"),
            taker_fee=0.0, gas_usd=0.0,
        )
        priced.pnl_usd = pnl
        priced.problem = problem
        return priced

    def test_no_condition_no_trade(self):
        decision = decide(self._condition(""), {}, 0.10)
        assert not decision.trade and "no gap" in decision.reason

    def test_condition_met_but_no_quote_in_that_direction(self):
        decision = decide(self._condition(Direction.BUY_DEX_SELL_CEX), {}, 0.10)
        assert not decision.trade and "no executable quote" in decision.reason

    def test_condition_met_but_the_hedge_cannot_fill(self):
        executables = {Direction.BUY_DEX_SELL_CEX: self._priced(None, "the book holds only 1 of 2")}
        decision = decide(self._condition(Direction.BUY_DEX_SELL_CEX), executables, 0.10)
        assert not decision.trade and "holds only" in decision.reason

    def test_condition_met_but_the_executable_pnl_is_below_the_minimum(self):
        executables = {Direction.BUY_DEX_SELL_CEX: self._priced(0.05)}
        decision = decide(self._condition(Direction.BUY_DEX_SELL_CEX), executables, 0.10)
        assert not decision.trade and "$0.05" in decision.reason

    def test_both_agree_is_a_trade(self):
        executables = {Direction.BUY_DEX_SELL_CEX: self._priced(0.40)}
        decision = decide(self._condition(Direction.BUY_DEX_SELL_CEX), executables, 0.10)
        assert decision.trade and decision.direction == Direction.BUY_DEX_SELL_CEX


class TestSizing:
    def test_raw_units_are_exact_at_eighteen_decimals(self):
        """What a double cannot hold: 26,219.192448872574724698 POP."""
        units = Decimal("26219.192448872574724698")
        assert raw_from_units(units, 18) == 26219192448872574724698
        assert units_from_raw(26219192448872574724698, 18) == units

    def test_raw_units_round_down(self):
        assert raw_from_units(Decimal("1.0000009"), 6) == 1_000_000

    def test_the_quote_side_in_its_own_decimals(self):
        assert quote_raw_for_usd(50.0, 1.0, 18) == 50 * 10**18
        assert quote_raw_for_usd(50.0, 1.0, 6) == 50_000_000
        assert quote_raw_for_usd(0.3, 1.0, 6) == 300_000

    def test_a_sale_on_chain_is_sized_on_the_exchanges_increment(self):
        """So the hedge that buys it back is the same quantity."""
        size = sale_size(50.0, 0.0019073734, POP_RULES)
        assert size == Decimal(26214)
        assert size == POP_RULES.round_size(size)

    def test_min_out_is_integer_and_bounded(self):
        assert min_out_raw(10_000, 50) == 9_950
        with pytest.raises(ValueError):
            min_out_raw(10_000, 0)
        with pytest.raises(ValueError):
            min_out_raw(10_000, 101)


class TestPreflight:
    def test_the_gas_budget_covers_an_approval_only_when_one_is_needed(self):
        price = 50_000_000  # 0.05 gwei
        assert gas_budget_wei(price, False) == SWAP_GAS_BUDGET * price * GAS_PRICE_HEADROOM
        assert gas_budget_wei(price, True) == (SWAP_GAS_BUDGET + APPROVAL_GAS_BUDGET) * price * GAS_PRICE_HEADROOM

    def test_every_shortfall_is_named(self):
        problems = evm_problems(
            token_symbol="USDT", held_raw=10 * 10**18, needed_raw=50 * 10**18, token_decimals=18,
            native_symbol="BNB", held_native_wei=0, needed_native_wei=10**14,
        )
        assert len(problems) == 2
        assert "holds 10 USDT" in problems[0] and "spends 50" in problems[0]
        assert "BNB" in problems[1]

    def test_a_funded_wallet_has_no_problems(self):
        assert evm_problems(
            token_symbol="USDT", held_raw=50 * 10**18, needed_raw=50 * 10**18, token_decimals=18,
            native_symbol="BNB", held_native_wei=10**15, needed_native_wei=10**14,
        ) == []

    def test_a_sale_hedge_needs_the_base_with_headroom(self):
        needs = cex_needs(Direction.BUY_DEX_SELL_CEX, POP_RULES, Decimal(26206), Decimal("0.0019"), 0.0024)
        assert needs == {"TKN": Decimal(26469)}  # 26206 * 1.01 = 26468.06, up to the step

    def test_a_buy_hedge_needs_the_quote_at_its_limit_and_fee(self):
        needs = cex_needs(Direction.BUY_CEX_SELL_DEX, POP_RULES, Decimal(26177), Decimal("0.001894"), 0.0024)
        assert needs == {"USDT": Decimal("49.698229")}


class TestConfirmation:
    def test_the_phrase_names_the_token_and_the_size(self):
        assert confirmation_phrase("pop", 50) == "POP 50.00"

    @pytest.mark.parametrize("answer, ok", [
        ("POP 50.00", True), ("  POP 50.00\n", True), ("pop 50.00", False),
        ("POP 50", False), ("y", False), ("", False), (None, False),
    ])
    def test_only_the_exact_phrase_confirms(self, answer, ok):
        assert confirmed("POP 50.00", answer) is ok

    def test_a_decision_confirmed_too_late_is_decided_again(self):
        assert staleness(1000.0, 1029.0) == ""
        assert "31 s old" in staleness(1000.0, 1031.0)


class TestReconciliation:
    BEFORE = {
        "wallet USDT": Decimal(100), "wallet TKN": Decimal(0), "wallet BNB": Decimal("0.01"),
        "kucoin TKN": Decimal(1000), "kucoin USDT": Decimal(0),
    }

    def _expected(self, outcome, buys=True):
        return expected_after(
            self.BEFORE, outcome, amount_in_raw=50 * 10**18, buys_base=buys, base_symbol="TKN",
            quote_symbol="USDT", native_symbol="BNB", base_decimals=18, quote_decimals=18,
        )

    def test_a_dry_run_expects_nothing_to_have_moved(self):
        outcome = CycleOutcome(dex=SwapResult(reason="not armed"))
        expected, why = self._expected(outcome)
        assert why == "" and expected == self.BEFORE

    def test_a_completed_cycle_moves_both_venues_by_what_they_reported(self):
        dex = SwapResult(tx_hash="0xab", sent=True, mined=True, succeeded=True,
                         gas_used=150_000, effective_gas_price=10**9, delivered_out_raw=25 * 10**18,
                         extra_gas_wei=50_000 * 10**9)
        outcome = CycleOutcome(
            dex=dex, cex_order_id="o1",
            fill={"dealSize": "25", "dealFunds": "51.5", "fee": "0.12", "feeCurrency": "USDT", "side": "sell"},
        )
        expected, why = self._expected(outcome)
        assert why == ""
        assert expected["wallet USDT"] == Decimal(50)
        assert expected["wallet TKN"] == Decimal(25)
        assert expected["wallet BNB"] == Decimal("0.01") - Decimal("0.0002")
        assert expected["kucoin TKN"] == Decimal(975)
        assert expected["kucoin USDT"] == Decimal("51.38")

    @pytest.mark.parametrize("outcome, fragment", [
        (CycleOutcome(dex=SwapResult(sent=True, unknown=True)), "swap's outcome is unknown"),
        (CycleOutcome(dex=SwapResult(sent=True, mined=True, succeeded=True)), "not measured"),
        (CycleOutcome(hedge_unknown=True), "may or may not exist"),
        (CycleOutcome(cex_order_id="o1"), "fill is unknown"),
    ])
    def test_an_outcome_not_known_has_no_expected_balance(self, outcome, fragment):
        expected, why = self._expected(outcome)
        assert expected == {} and fragment in why
