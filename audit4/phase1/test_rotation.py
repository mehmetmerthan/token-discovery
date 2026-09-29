"""Scripted inventory-rotation scenarios with hand-computed expectations.

Each expected number below is worked out by hand from the rule as documented
in arbsim/sim/bot.py ``_rebalance`` and arbsim/sim/portfolio.py ``rotate``
(docstrings) and config.yaml's ``rotation:`` section:

* capital $1,000, cex_share 0.5 -> two-point buckets $250 x 4; triangular
  CEX buckets $166.67 x 3, chain buckets $250 x 2.
* low mark = capital / 4 x inventory_low_fraction (0.25) = $62.50.
* a move is $1,000 x rotation_fraction (0.25) = $250 and needs the source to
  hold at least $250 + $62.50 = $312.50.
* the destination must have been low for patience (600 s), nothing may be in
  transit to it, and the route's realised net must be >= 2 x the move's cost.
* withdrawal (exchange -> chain): fee = withdrawal_fee x asset price, the
  bucket receives amount - fee after the chain's withdrawal delay (bsc 600 s);
  deposit (chain -> exchange): costs one swap's gas, arrives whole after the
  deposit delay (bsc 120 s).
"""

from __future__ import annotations

import pytest

from arbsim.config import Config
from arbsim.core.models import ChainToken, DexPool, Route, Strategy
from arbsim.sim.bot import RouteBot

GAS = 0.02


def _route(triangular=False, token_fee=0.5, token_min=0.0, quote_fee=1.0, quote_min=0.0,
           token_wd=True, token_dep=True, quote_asset=True):
    pool = DexPool(
        pair_address="0xpool", chain_id="bsc", dex_id="pancakeswap", labels=("v2",),
        base_symbol="TKN", base_address="0xbase",
        quote_symbol="WBNB" if triangular else "USDT", quote_address="0xquote",
        price_native=2.0 / 600.0 if triangular else 2.0, price_usd=2.0,
        reserve_base=1e6, reserve_quote=1e6 * (2.0 / 600.0 if triangular else 2.0),
        liquidity_usd=4e6, volume_24h_usd=1e6, txns_24h=1000, created_at_ms=0, fee=0.0025,
    )
    quote = None
    if quote_asset:
        quote = ChainToken("WBNB" if triangular else "USDT", "bsc", "0xquote",
                           withdrawal_fee=quote_fee, withdrawal_min=quote_min)
    return Route(
        token_symbol="TKN",
        strategy=Strategy.TRIANGULAR if triangular else Strategy.TWO_POINT,
        pool=pool, cex_symbol="TKN-USDT", bridge_symbol="BNB-USDT" if triangular else "",
        chain_token=ChainToken("TKN", "bsc", "0xbase", withdrawal_fee=token_fee,
                               withdrawal_min=token_min, withdrawal_enabled=token_wd,
                               deposit_enabled=token_dep),
        quote_chain_token=quote, gas_usd=GAS,
    )


def _bot(route) -> RouteBot:
    config = Config()  # defaults == config.yaml's rotation section
    assert config.rotation.patience_seconds == 600.0
    assert config.rotation.rotation_fraction == 0.25
    assert config.rotation.min_net_earnings_multiple == 2.0
    assert config.strategy.inventory_low_fraction == 0.25
    assert config.capital.total_usd == 1000.0
    return RouteBot(route, config)


def _set(bot, **buckets):
    for k, v in buckets.items():
        setattr(bot.inventory, k, v)


def test_initial_buckets():
    b = _bot(_route())
    inv = b.inventory
    assert (inv.cex_settlement_usd, inv.cex_token_usd, inv.dex_token_usd, inv.dex_quote_usd) == (
        250.0, 250.0, 250.0, 250.0)
    t = _bot(_route(triangular=True)).inventory
    assert t.cex_settlement_usd == pytest.approx(500 / 3)
    assert t.cex_bridge_usd == pytest.approx(500 / 3)
    assert t.dex_token_usd == 250.0 and t.dex_quote_usd == 250.0


def test_deposit_token_after_patience_and_lands_after_delay():
    b = _bot(_route())
    _set(b, cex_token_usd=50.0, dex_token_usd=450.0)
    b.realised_profit_usd = 10.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(599.0, 2.0, 0.0)
    assert b.stats.rotations == 0 and b.inventory.dex_token_usd == 450.0
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 1
    assert b.inventory.dex_token_usd == pytest.approx(200.0)
    assert b.inventory.cex_token_usd == pytest.approx(50.0)
    assert b.inventory.pending_usd("cex_token_usd") == pytest.approx(250.0)
    assert b.realised_profit_usd == pytest.approx(10.0 - GAS)
    assert b.stats.travel_cost_usd == pytest.approx(GAS)
    assert b.ledger.gas_usd == pytest.approx(GAS)
    b._rebalance(719.0, 2.0, 0.0)  # bsc deposit delay 120 s: not yet
    assert b.inventory.cex_token_usd == pytest.approx(50.0)
    assert b.stats.rotations == 1
    b._rebalance(720.0, 2.0, 0.0)
    assert b.inventory.cex_token_usd == pytest.approx(300.0)
    assert b.inventory.in_transit_usd == 0.0


def test_withdraw_token_pays_fee_in_token_at_pool_price():
    b = _bot(_route(token_fee=0.5))
    _set(b, cex_token_usd=450.0, dex_token_usd=40.0)
    b.realised_profit_usd = 5.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 1
    assert b.inventory.cex_token_usd == pytest.approx(200.0)
    assert b.inventory.pending_usd("dex_token_usd") == pytest.approx(249.0)  # 250 - 0.5 x $2
    assert b.ledger.withdrawal_usd == pytest.approx(1.0)
    assert b.ledger.withdrawal_count == 1
    assert b.realised_profit_usd == pytest.approx(4.0)
    b._rebalance(1199.0, 2.0, 0.0)
    assert b.inventory.dex_token_usd == pytest.approx(40.0)
    b._rebalance(1200.0, 2.0, 0.0)  # bsc withdrawal delay 600 s
    assert b.inventory.dex_token_usd == pytest.approx(289.0)


def test_unearned_transfer_is_skipped_until_profit_covers_twice_the_cost():
    b = _bot(_route(token_fee=0.5))
    _set(b, cex_token_usd=450.0, dex_token_usd=40.0)
    b.realised_profit_usd = 1.99  # needs >= 2 x $1.00
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 0 and b.stats.rotations_unearned == 1
    assert b.inventory.cex_token_usd == 450.0 and b.ledger.withdrawal_usd == 0.0
    b.realised_profit_usd = 2.0
    b._rebalance(606.0, 2.0, 0.0)
    assert b.stats.rotations == 1
    assert b.realised_profit_usd == pytest.approx(1.0)


def test_below_withdrawal_minimum_is_refused():
    b = _bot(_route(token_min=200.0))  # 200 TKN x $2 = $400 > $250
    _set(b, cex_token_usd=450.0, dex_token_usd=40.0)
    b.realised_profit_usd = 100.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 0 and b.stats.rotations_refused == 1
    assert b.inventory.cex_token_usd == 450.0


def test_source_must_keep_its_own_low_mark():
    b = _bot(_route())
    _set(b, cex_token_usd=40.0, dex_token_usd=312.49)  # needs 312.50
    b.realised_profit_usd = 100.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 0 and b.stats.rotations_refused == 0
    _set(b, dex_token_usd=312.50)
    b._rebalance(601.0, 2.0, 0.0)
    assert b.stats.rotations == 1


def test_pending_transfer_blocks_a_second_one():
    b = _bot(_route())
    _set(b, cex_token_usd=10.0, dex_token_usd=700.0)
    b.realised_profit_usd = 100.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    b._rebalance(650.0, 2.0, 0.0)
    assert b.stats.rotations == 1
    assert b.inventory.dex_token_usd == pytest.approx(450.0)


def test_triangular_quote_side_uses_bridge_bucket_and_bridge_price():
    # chain -> exchange (deposit of WBNB to the bridge bucket)
    b = _bot(_route(triangular=True))
    _set(b, cex_bridge_usd=30.0, dex_quote_usd=400.0)
    b.realised_profit_usd = 10.0
    b._rebalance(0.0, 2.0, 600.0)
    b._rebalance(600.0, 2.0, 600.0)
    assert b.stats.rotations == 1
    assert b.inventory.dex_quote_usd == pytest.approx(150.0)
    assert b.inventory.pending_usd("cex_bridge_usd") == pytest.approx(250.0)
    # exchange -> chain (withdrawal of WBNB, 0.001 BNB fee at $600 = $0.60)
    b2 = _bot(_route(triangular=True, quote_fee=0.001))
    _set(b2, cex_bridge_usd=400.0, dex_quote_usd=20.0)
    b2.realised_profit_usd = 10.0
    b2._rebalance(0.0, 2.0, 600.0)
    b2._rebalance(600.0, 2.0, 600.0)
    assert b2.stats.rotations == 1
    assert b2.inventory.cex_bridge_usd == pytest.approx(150.0)
    assert b2.inventory.pending_usd("dex_quote_usd") == pytest.approx(249.40)
    assert b2.ledger.withdrawal_usd == pytest.approx(0.60)


def test_two_point_quote_withdrawal_values_usdt_at_par():
    b = _bot(_route(quote_fee=1.0))
    _set(b, cex_settlement_usd=400.0, dex_quote_usd=20.0)
    b.realised_profit_usd = 10.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.inventory.pending_usd("dex_quote_usd") == pytest.approx(249.0)
    assert b.ledger.withdrawal_usd == pytest.approx(1.0)


def test_suspended_or_unknown_assets_are_refused():
    b = _bot(_route(token_wd=False))
    _set(b, cex_token_usd=450.0, dex_token_usd=40.0)
    b.realised_profit_usd = 100.0
    b._rebalance(0.0, 2.0, 0.0)
    b._rebalance(600.0, 2.0, 0.0)
    assert b.stats.rotations == 0 and b.stats.rotations_refused == 1
    assert b._transfers_suspended()
    b2 = _bot(_route(quote_asset=False))
    _set(b2, cex_settlement_usd=400.0, dex_quote_usd=20.0)
    b2.realised_profit_usd = 100.0
    b2._rebalance(0.0, 2.0, 0.0)
    b2._rebalance(600.0, 2.0, 0.0)
    assert b2.stats.rotations == 0 and b2.stats.rotations_refused == 1


def test_low_clock_resets_when_bucket_recovers():
    b = _bot(_route())
    _set(b, cex_token_usd=50.0, dex_token_usd=450.0)
    b.realised_profit_usd = 10.0
    b._rebalance(0.0, 2.0, 0.0)
    _set(b, cex_token_usd=70.0)          # recovered above $62.50 (opposite trade)
    b._rebalance(300.0, 2.0, 0.0)
    _set(b, cex_token_usd=50.0)          # low again at t=400
    b._rebalance(400.0, 2.0, 0.0)
    b._rebalance(999.0, 2.0, 0.0)
    assert b.stats.rotations == 0
    b._rebalance(1000.0, 2.0, 0.0)
    assert b.stats.rotations == 1


def test_inventory_flows_of_a_settled_trade_conserve_value():
    """_spend_inventory + profit: total changes by exactly the profit."""
    for tri in (False, True):
        b = _bot(_route(triangular=tri))
        before = b.inventory.total_usd
        b._spend_inventory(bid=True, notional=120.0)
        b.inventory.cex_settlement_usd += 1.25
        assert b.inventory.total_usd == pytest.approx(before + 1.25)
        b._spend_inventory(bid=False, notional=80.0)
        assert b.inventory.total_usd == pytest.approx(before + 1.25)
