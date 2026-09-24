"""Pure functions of the multi-venue gap screen and its analyser.

Each test pins one of the rules the screen exists to enforce: identity by
contract, fees from the venue, no missing leg, depth capped at what is on
the screen, taxes priced, and a standing gap counted once per episode.
"""

from __future__ import annotations

import argparse
import math

import pytest

from arbsim.core.orderbook import OrderBook
from scripts import analyse_venues as av
from scripts import scan_venues as sv

POP = "0xa3cfb853339b77f385b994799b015cb04b208fe6"
USDT_BSC = "0x55d398326f99059ff775485246999027b3197955"
WBNB = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
BONK = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"


def book(bids, asks, symbol="X-USDT") -> OrderBook:
    return OrderBook.from_raw(symbol, [[str(p), str(s)] for p, s in bids], [[str(p), str(s)] for p, s in asks])


def args(**overrides) -> argparse.Namespace:
    base = dict(chains=sv.SUPPORTED_CHAINS, min_volume=20_000.0, infer_tolerance=0.05,
                max_mismatch=0.35, require_known_transfers=False, fee_discount=False)
    base.update(overrides)
    return argparse.Namespace(**base)


def pair_row(base_addr, base_sym, quote_addr, quote_sym, price_native, price_usd, liq, chain="bsc",
             dex="pancakeswap", labels=("v2",), pair="0x" + "11" * 20):
    return {"chainId": chain, "dexId": dex, "pairAddress": pair, "labels": list(labels),
            "baseToken": {"address": base_addr, "symbol": base_sym},
            "quoteToken": {"address": quote_addr, "symbol": quote_sym},
            "priceNative": str(price_native), "priceUsd": str(price_usd), "liquidity": {"usd": liq}}


# -- identity -----------------------------------------------------------------


def test_evm_addresses_are_lowercased_and_solana_mints_keep_case():
    assert sv.normalise_address(POP.upper().replace("0X", "0x"), "bsc") == POP
    assert sv.normalise_address(BONK, "solana") == BONK
    assert sv.normalise_address(BONK, "bsc") is None
    assert sv.normalise_address(POP, "solana") is None
    assert sv.normalise_address("0x" + "0" * 40, "ethereum") is None
    assert sv.normalise_address("xtokens", "ethereum") is None


def test_stables_wrapped_majors_and_leveraged_tokens_are_excluded():
    for base in ("USDT", "USDC", "WETH", "WBNB", "PAXG", "BTC3L", "ETH5S"):
        assert sv.is_excluded_base(base), base
    for base in ("POP", "SYRUP", "WAKEUP", "AKE", "C98", "1INCH"):
        assert not sv.is_excluded_base(base), base


def test_counter_tokens_must_be_bridgeable_to_dollars():
    assert sv.counter_kind("USDT") == "usdt"
    assert sv.counter_kind("USDC") == "stable"
    assert sv.counter_kind("WBNB") == "native"
    assert sv.counter_kind("VIRTUAL") is None


def test_only_protocol_fixed_dex_fees_are_known():
    assert sv.known_dex_fee_bps("pancakeswap", ("v2",)) == 25.0
    assert sv.known_dex_fee_bps("uniswap", ("v2",)) == 30.0
    assert sv.known_dex_fee_bps("pancakeswap", ("v3",)) is None
    assert sv.known_dex_fee_bps("uniswap", ()) is None  # unlabelled may be V3
    assert sv.known_dex_fee_bps("raydium", ()) == 25.0


# -- DEX pairs -----------------------------------------------------------------


def test_pair_oriented_when_token_is_base():
    row = pair_row(POP, "POP", USDT_BSC, "USDT", 0.002, 0.002, 90_000)
    pool, reason = sv.parse_dex_pair(row, "bsc", POP)
    assert reason == ""
    assert pool.token_is_base and pool.counter_kind == "usdt"
    assert pool.price_usd == pytest.approx(0.002)
    assert pool.fee_bps == 25.0 and pool.fee_source == "protocol_fixed"


def test_pair_oriented_when_token_is_quote():
    # WBNB/POP pool: priceNative is WBNB in POP units, priceUsd is WBNB in $.
    row = pair_row(WBNB, "WBNB", POP, "POP", 300_000.0, 600.0, 90_000, labels=("v3",))
    pool, _ = sv.parse_dex_pair(row, "bsc", POP)
    assert not pool.token_is_base
    assert pool.price_usd == pytest.approx(0.002)
    assert pool.counter_usd == pytest.approx(600.0)
    assert pool.counter_kind == "native"
    assert pool.fee_bps is None  # V3 tier must be read, not assumed


def test_native_counter_is_valued_from_the_cex_not_the_feed():
    row = pair_row(POP, "POP", WBNB, "WBNB", 0.000004, 0.0024, 90_000)  # feed says BNB = $600
    pool, _ = sv.parse_dex_pair(row, "bsc", POP)
    assert pool.price_in_counter == pytest.approx(0.000004)
    sv.reprice_counter(pool, {"BNB": 630.0})  # BNB moved 5%; the feed has not caught up
    assert pool.price_usd == pytest.approx(0.00252) and pool.counter_usd_source == "cex"
    stable = _pool()
    stable.counter_usd = 1.003
    sv.reprice_counter(stable, {})
    assert stable.counter_usd == 1.0 and stable.price_usd == pytest.approx(stable.price_in_counter)


def test_pair_with_unpriceable_counter_is_rejected():
    row = pair_row(POP, "POP", "0x" + "22" * 20, "VIRTUAL", 0.001, 0.002, 90_000)
    pool, reason = sv.parse_dex_pair(row, "bsc", POP)
    assert pool is None and reason == "counter_not_bridgeable"


def test_pick_best_pools_keeps_the_most_liquid_above_the_floor():
    rows = [
        pair_row(POP, "POP", USDT_BSC, "USDT", 0.002, 0.002, 60_000, pair="0x" + "aa" * 20),
        pair_row(POP, "POP", USDT_BSC, "USDT", 0.002, 0.002, 200_000, pair="0x" + "bb" * 20),
        pair_row(POP, "POP", USDT_BSC, "USDT", 0.002, 0.002, 10_000, pair="0x" + "cc" * 20),
    ]
    best, reasons = sv.pick_best_pools(rows, {("bsc", POP)}, 50_000)
    assert best[("bsc", POP)].pair_address == "0x" + "bb" * 20
    assert reasons["low_liquidity"] == 1


def test_unknown_fee_screens_at_floor_then_evaluates_at_assumed():
    row = pair_row(POP, "POP", USDT_BSC, "USDT", 0.002, 0.002, 90_000, labels=("v3",))
    pool, _ = sv.parse_dex_pair(row, "bsc", POP)
    assert pool.fee_for_screen() == sv.SCREEN_FLOOR_FEE_BPS["evm"]
    assert pool.fee_for_eval() == (sv.ASSUMED_OTHER_FEE_BPS, "assumed")
    pool.fee_resolution_tried = True
    assert pool.fee_for_screen() == sv.ASSUMED_OTHER_FEE_BPS


# -- gaps and legs ---------------------------------------------------------------


def test_raw_gap_both_directions():
    assert sv.raw_gap_bps("buy_cex_sell_dex", 0.99, 1.00, 1.02) == pytest.approx(200.0)
    assert sv.raw_gap_bps("buy_dex_sell_cex", 1.02, 1.03, 1.00) == pytest.approx(200.0)
    assert sv.raw_gap_bps("buy_cex_sell_dex", 0, 1.0, 1.0) == float("-inf")


def test_price_mismatch_is_relative():
    assert sv.price_mismatch(1.0, 1.4) == pytest.approx(0.4)
    assert sv.price_mismatch(0.0, 1.0) == math.inf


def test_dex_leg_inverse_and_charges():
    leg = sv.DexLeg.from_liquidity(100_000, 2.0, 0.003, 0.0005)
    tokens = leg.buy_tokens(300.0)
    assert leg.usd_for_tokens(tokens) == pytest.approx(300.0, rel=1e-9)
    # Selling back loses fee, bridge and impact twice: never a free round trip.
    assert leg.sell_tokens(tokens) < 300.0 * (1 - 2 * 0.003)


def test_transfer_taxes_are_charged_on_the_right_side():
    plain = sv.DexLeg.from_liquidity(100_000, 1.0, 0.0025, 0.0)
    taxed = sv.DexLeg(plain.reserve_token, plain.reserve_usd, plain.fee, 0.0, 1.0, 0.05, 0.05)
    assert taxed.buy_tokens(100) == pytest.approx(plain.buy_tokens(100) * 0.95)
    assert taxed.sell_tokens(100) == pytest.approx(plain.pool_usd_out(95.0))


def test_scale_calibrates_the_model_to_a_quote():
    leg = sv.DexLeg.from_liquidity(100_000, 1.0, 0.0025, 0.0)
    model = leg.pool_usd_out(100.0)
    scale = sv.calibrate_scale("buy_cex_sell_dex", leg, 100.0, model * 0.9)
    assert scale == pytest.approx(0.9)
    scaled = sv.DexLeg(leg.reserve_token, leg.reserve_usd, leg.fee, 0.0, scale)
    assert scaled.sell_tokens(100.0) == pytest.approx(model * 0.9)
    assert sv.calibrate_scale("buy_dex_sell_cex", leg, 100.0, 0.0) is None


def test_flat_market_loses_both_ways():
    """No gap, so every direction must lose its fees: a leg missing from the
    cycle would show up here as a free profit."""
    b = book([(0.9999, 10_000)], [(1.0001, 10_000)])
    leg = sv.DexLeg.from_liquidity(1_000_000, 1.0, 0.0025, 0.0)
    for direction in sv.DIRECTIONS:
        result = sv.evaluate_size(direction, b, 100.0, 0.001, leg, 0.05)
        assert result["net_usd"] < 0, direction
        assert result["net_bps"] < -(10 + 25) + 1


def test_buy_cex_sell_dex_net_matches_hand_calculation():
    b = book([(0.99, 1000)], [(1.00, 1000)])
    leg = sv.DexLeg(1e9, 1.05e9, 0.0, 0.0)  # effectively infinite depth at $1.05
    result = sv.evaluate_size("buy_cex_sell_dex", b, 100.0, 0.001, leg, 0.10)
    expected = 100 * (1 - 0.001) * 1.05 - 100 - 0.10
    assert result["net_usd"] == pytest.approx(expected, abs=1e-3)
    assert not result["capped"]


def test_cex_walk_is_capped_at_displayed_depth():
    b = book([(0.99, 1000)], [(1.00, 50)])  # only $50 on the ask
    leg = sv.DexLeg(1e9, 1.05e9, 0.0, 0.0)
    result = sv.evaluate_size("buy_cex_sell_dex", b, 300.0, 0.0, leg, 0.0)
    assert result["capped"] and result["filled_usd"] == pytest.approx(50.0)
    b2 = book([(1.05, 20)], [(1.06, 1000)])  # 20 tokens bid
    leg2 = sv.DexLeg(1e9, 1e9, 0.0, 0.0)
    result2 = sv.evaluate_size("buy_dex_sell_cex", b2, 300.0, 0.0, leg2, 0.0)
    assert result2["capped"] and result2["filled_usd"] == pytest.approx(20.0, rel=1e-6)


def test_sizes_above_the_quoted_size_are_never_best():
    results = {"100": {"size_usd": 100.0, "net_usd": 1.0}, "1000": {"size_usd": 1000.0, "net_usd": 9.0}}
    assert sv.best_of(results)[0] == "1000"
    sv.mark_extrapolated(results, 100.0)
    assert results["1000"]["extrapolated"] and sv.best_of(results)[0] == "100"


def test_depth_within_gap():
    b = book([(1.03, 100), (1.01, 100), (0.99, 100)], [(1.00, 100), (1.02, 100), (1.05, 100)])
    assert sv.depth_within_gap(b, "buy_cex_sell_dex", 1.03) == pytest.approx(100 * 1.00 + 100 * 1.02)
    assert sv.depth_within_gap(b, "buy_cex_sell_dex", 1.03, 0.02) == pytest.approx(100.0)
    assert sv.depth_within_gap(b, "buy_dex_sell_cex", 1.00) == pytest.approx(103 + 101)


def test_levels2_accepts_okx_four_field_levels():
    assert sv.levels2([["1.5", "2", "0", "3"], ["bad"], ["0", "1"]]) == [[1.5, 2.0]]


# -- venue parsers ---------------------------------------------------------------


def test_kucoin_fee_comes_from_the_ticker_class():
    tickers = sv.parse_kucoin_tickers({"data": {"ticker": [
        {"symbol": "POP-USDT", "buy": "0.0019", "sell": "0.0020", "volValue": "50000",
         "takerFeeRate": "0.001", "makerFeeRate": "0.001", "takerCoefficient": "3", "makerCoefficient": "3"}]}})
    assert tickers["POP-USDT"].taker_fee == pytest.approx(0.003)
    markets = sv.parse_kucoin_reference(
        {"data": [{"symbol": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
                   "enableTrading": True, "feeCategory": 3}]},
        {"data": [{"currency": "POP", "chains": [
            {"chainId": "bsc", "contractAddress": POP.upper().replace("0X", "0x"),
             "isDepositEnabled": True, "isWithdrawEnabled": False, "withdrawalMinFee": "700"}]}]})
    listing = markets[0].chains["bsc"]
    assert listing.address == POP and listing.transfers_ok is False
    assert markets[0].taker_fee == pytest.approx(0.003)


def test_gate_fee_is_a_percentage_and_flags_are_inverted():
    markets = sv.parse_gate_reference(
        [{"id": "POP_USDT", "base": "POP", "quote": "USDT", "trade_status": "tradable", "fee": "0.2"}],
        [{"currency": "POP", "chains": [{"name": "BSC", "addr": POP, "deposit_disabled": False,
                                          "withdraw_disabled": False, "withdraw_delayed": True}]}])
    assert markets[0].taker_fee == pytest.approx(0.002)
    assert markets[0].chains["bsc"].transfers_ok is False  # delayed counts as not usable


def test_bitget_skips_tokenized_stocks_and_reads_string_flags():
    markets = sv.parse_bitget_reference(
        {"data": [{"symbol": "RNKEUSDT", "baseCoin": "rNKE", "quoteCoin": "USDT", "status": "online",
                   "areaSymbol": "yes", "takerFeeRate": "0.001"},
                  {"symbol": "POPUSDT", "baseCoin": "POP", "quoteCoin": "USDT", "status": "online",
                   "areaSymbol": "no", "takerFeeRate": "0.002"}]},
        {"data": [{"coin": "POP", "chains": [{"chain": "BEP20", "contractAddress": POP, "rechargeable": "true",
                                               "withdrawable": "true", "withdrawFee": "700",
                                               "congestion": "normal"}]}]})
    assert [m.symbol for m in markets] == ["POPUSDT"]
    assert markets[0].taker_fee == pytest.approx(0.002)
    assert markets[0].chains["bsc"].transfers_ok is True
    assert markets[0].chains["bsc"].withdraw_fee_token == 700.0


def test_htx_uses_base_chain_not_the_currency_chain_code():
    markets = sv.parse_htx_reference(
        {"data": [{"bc": "pop", "qc": "usdt", "sc": "popusdt", "state": "online"}]},
        {"data": [{"currency": "pop", "chains": [{"chain": "popbsc", "baseChain": "BSC", "contractAddress": POP,
                                                   "depositStatus": "allowed", "withdrawStatus": "prohibited"}]}]})
    assert markets[0].chains["bsc"].transfers_ok is False
    assert markets[0].taker_fee == pytest.approx(0.002) and markets[0].fee_source == "schedule"


def test_mexc_address_is_chainless():
    markets = sv.parse_mexc_reference({"symbols": [
        {"symbol": "POPUSDT", "baseAsset": "POP", "quoteAsset": "USDT", "status": "1",
         "takerCommission": "0.0005", "contractAddress": POP.upper().replace("0X", "0x")},
        {"symbol": "XUSDT", "baseAsset": "X", "quoteAsset": "USDT", "status": "1", "contractAddress": "xtokens"}]})
    assert markets[0].chainless_address == POP and markets[0].chains == {}
    assert markets[0].taker_fee == pytest.approx(0.0005)
    assert markets[1].chainless_address is None


def test_book_parsers_for_each_shape():
    okx = sv.parse_okx_book("POP-USDT", {"data": [{"asks": [["1.01", "5", "0", "1"]],
                                                    "bids": [["0.99", "5", "0", "1"]], "ts": "1"}]})
    bybit = sv.parse_bybit_book("POPUSDT", {"result": {"a": [["1.01", "5"]], "b": [["0.99", "5"]]}})
    htx = sv.parse_htx_book("popusdt", {"tick": {"asks": [[1.01, 5]], "bids": [[0.99, 5]]}})
    crossed = sv.parse_mexc_book("POPUSDT", {"asks": [["0.98", "5"]], "bids": [["0.99", "5"]]})
    for parsed in (okx, bybit, htx):
        assert parsed.best_bid == 0.99 and parsed.best_ask == 1.01
    assert crossed is None


# -- universe ----------------------------------------------------------------------


def _pool(address=POP, price=0.002, liq=100_000.0, chain="bsc"):
    row = pair_row(address, "POP", USDT_BSC, "USDT", price, price, liq, chain=chain)
    pool, _ = sv.parse_dex_pair(row, chain, address)
    return pool


def test_build_routes_contract_inferred_and_chainless():
    pools = {("bsc", POP): _pool()}
    listing = sv.ChainListing("bsc", POP, True, True, 700.0)
    markets = {
        "kucoin": [sv.Market("kucoin", "POP-USDT", "POP", 0.003, "venue", {"bsc": listing})],
        "mexc": [sv.Market("mexc", "POPUSDT", "POP", 0.0005, "venue", {}, POP)],
        "bingx": [sv.Market("bingx", "POP-USDT", "POP", 0.001, "schedule")],
        "okx": [sv.Market("okx", "POP-USDT", "POP", 0.001, "schedule")],
    }
    tickers = {
        "kucoin": {"POP-USDT": sv.Ticker(0.00199, 0.00201, 50_000)},
        "mexc": {"POPUSDT": sv.Ticker(0.00199, 0.00201, 50_000)},
        "bingx": {"POP-USDT": sv.Ticker(0.00203, 0.00205, 50_000)},  # within 5%
        "okx": {"POP-USDT": sv.Ticker(0.00250, 0.00252, 50_000)},  # 25% off: another asset
    }
    identity = {"kucoin": "contract", "mexc": "chainless", "bingx": "inferred", "okx": "inferred"}
    routes, pool_map, rejections = sv.build_routes(markets, tickers, pools, identity, args())
    by_venue = {r.venue: r for r in routes}
    assert by_venue["kucoin"].identity == "contract" and by_venue["kucoin"].transfers == "on"
    assert by_venue["mexc"].identity == "contract_chain_by_dex" and by_venue["mexc"].transfers == "unknown"
    assert by_venue["bingx"].identity == "inferred"
    assert "okx" not in by_venue and rejections["okx:inferred_no_match"] == 1
    assert len(pool_map) == 1


def test_build_routes_rejects_closed_transfers_low_volume_and_mismatch():
    pools = {("bsc", POP): _pool()}
    closed = sv.ChainListing("bsc", POP, True, False)
    open_ = sv.ChainListing("bsc", POP, True, True)
    markets = {"gate": [
        sv.Market("gate", "A_USDT", "A", 0.002, "venue", {"bsc": closed}),
        sv.Market("gate", "B_USDT", "B", 0.002, "venue", {"bsc": open_}),
        sv.Market("gate", "C_USDT", "C", 0.002, "venue", {"bsc": open_}),
    ]}
    tickers = {"gate": {"A_USDT": sv.Ticker(0.00199, 0.00201, 50_000),
                        "B_USDT": sv.Ticker(0.00199, 0.00201, 5_000),
                        "C_USDT": sv.Ticker(0.00399, 0.00401, 50_000)}}
    routes, _, rejections = sv.build_routes(markets, tickers, pools, {"gate": "contract"}, args())
    assert routes == []
    assert rejections["gate:transfers_disabled"] == 1
    assert rejections["gate:low_volume"] == 1
    assert rejections["gate:price_mismatch"] == 1


def test_require_known_transfers_drops_unpublished_status():
    pools = {("bsc", POP): _pool()}
    markets = {"mexc": [sv.Market("mexc", "POPUSDT", "POP", 0.0005, "venue", {}, POP)]}
    tickers = {"mexc": {"POPUSDT": sv.Ticker(0.00199, 0.00201, 50_000)}}
    routes, _, rejections = sv.build_routes(markets, tickers, pools, {"mexc": "chainless"},
                                            args(require_known_transfers=True))
    assert routes == [] and rejections["mexc:transfers_unknown"] == 1


# -- taxes -------------------------------------------------------------------------


def test_goplus_evm_taxes_and_blocks():
    info = sv.parse_goplus_evm({"buy_tax": "0.0499", "sell_tax": "0.0499", "is_honeypot": "0"})
    assert info.known and info.buy == pytest.approx(0.0499) and not info.blocked
    honeypot = sv.parse_goplus_evm({"buy_tax": "0", "sell_tax": "1", "is_honeypot": "1"})
    assert "honeypot" in honeypot.blocked
    assert sv.parse_goplus_evm({}) is None


def test_goplus_rate_limit_is_a_failed_lookup_not_a_clean_token():
    record, ok = sv.goplus_record({"code": 4029, "message": "too many requests"}, POP)
    assert record is None and not ok
    record, ok = sv.goplus_record({"code": 1, "result": {POP: {"buy_tax": "0.045"}}}, POP)
    assert ok and record["buy_tax"] == "0.045"
    record, ok = sv.goplus_record({"code": 1, "result": {}}, POP)
    assert ok and record is None  # answered, token not indexed


def test_goplus_solana_transfer_fee():
    assert sv.parse_goplus_solana({"transfer_fee": {}}).sell == 0.0
    assert sv.parse_goplus_solana({"transfer_fee": {"fee_rate": "0.02"}}).buy == pytest.approx(0.02)
    assert "transfer_fee_unpriced" in sv.parse_goplus_solana({"transfer_fee": {"x": 1}}).blocked


def test_tax_getter_without_a_simulated_figure_fails_closed():
    info = sv.combine_tax(None, {"buyTotalFees()": 5}, "bsc")
    assert info.blocked.startswith("tax_getter_unpriced") and not info.known
    measured = sv.combine_tax(sv.TaxInfo(0.0, 0.0, "goplus"), {"buyTotalFees()": 5}, "bsc")
    assert measured.known and not measured.blocked
    assert sv.combine_tax(None, None, "bsc").source == "unchecked"
    weak = sv.combine_tax(None, {}, "bsc")
    assert weak.source == "getters_none" and weak.known and not weak.blocked


def test_open_while_tax_unknown_is_flagged_when_the_token_is_taxed_elsewhere():
    universes = [{"version": 1, "routes": [{"route_id": "gate:X_USDT:bsc"}], "args": {"interval": 60}}]
    samples = [{"sample": s, "universe": 1, "unobserved": [], "unchecked": []} for s in (1, 2)]
    unchecked = dict(_row(1, 2.0), tax_source="not_looked_up", tax_buy=None, tax_sell=None, token=POP)
    taxed = dict(_row(2, -1.0, route="kucoin:X-USDT:bsc", open_=False), tax_sell=0.05, token=POP)
    series = av.states_by_sample(universes, samples, [unchecked, taxed])
    result = av.analyse_route(("gate:X_USDT:bsc", "buy_cex_sell_dex"),
                              series[("gate:X_USDT:bsc", "buy_cex_sell_dex")], 60.0,
                              av.token_taxes([unchecked, taxed]))
    assert "taxed_seen_elsewhere" in result.flags


def test_screen_adds_the_known_tax_for_the_dex_side():
    tax = sv.TaxInfo(0.01, 0.05, "goplus")
    assert sv.tax_for_screen(tax, "buy_cex_sell_dex") == pytest.approx(500.0)
    assert sv.tax_for_screen(tax, "buy_dex_sell_cex") == pytest.approx(100.0)
    assert sv.tax_for_screen(None, "buy_dex_sell_cex") == 0.0


def test_consensus_mid_excludes_own_venue():
    mids = [("kucoin", 1.0), ("gate", 1.2), ("mexc", 1.1)]
    assert sv.consensus_mid(mids, "kucoin") == pytest.approx(1.15)
    assert sv.consensus_mid([("kucoin", 1.0)], "kucoin") is None


# -- analyser ------------------------------------------------------------------------


def _row(sample, net, route="gate:X_USDT:bsc", direction="buy_cex_sell_dex", open_=True):
    return {"type": "route", "sample": sample, "route_id": route, "direction": direction, "venue": "gate",
            "symbol": "X_USDT", "chain": "bsc", "identity": "contract", "transfers": "on",
            "vol24h_usd": 100_000.0, "open": open_, "best_net_usd": net, "best_net_bps": net * 100,
            "best_size": "100", "raw_gap_bps": 80.0, "dex_price_source": "chain_quote@100",
            "tax_source": "goplus", "tax_buy": 0.0, "tax_sell": 0.0,
            "sizes": {"100": {"net_bps": net * 100, "net_usd": net, "capped": False}}}


def test_episodes_split_only_on_a_closed_sample():
    series = [(1, "open", {"best_net_usd": 1.0}), (2, "unknown", None), (3, "open", {"best_net_usd": 2.0}),
              (4, "closed", None), (5, "open", {"best_net_usd": 3.0})]
    found = av.episodes(series)
    assert len(found) == 2
    assert found[0][0]["best_net_usd"] == 1.0 and found[1][0]["best_net_usd"] == 3.0


def test_states_and_ceiling():
    universes = [{"version": 1, "routes": [{"route_id": "gate:X_USDT:bsc"}], "args": {"interval": 60}}]
    samples = [{"sample": s, "universe": 1, "unobserved": [], "unchecked": []} for s in range(1, 6)]
    samples[2]["unobserved"] = ["gate:X_USDT:bsc"]
    routes = [_row(1, 0.5), _row(2, 0.6), _row(4, 0.4)]  # sample 3 unknown, 5 closed
    series = av.states_by_sample(universes, samples, routes)
    states = [s for _, s, _ in series[("gate:X_USDT:bsc", "buy_cex_sell_dex")]]
    assert states == ["open", "open", "unknown", "open", "closed"]
    result = av.analyse_route(("gate:X_USDT:bsc", "buy_cex_sell_dex"),
                              series[("gate:X_USDT:bsc", "buy_cex_sell_dex")], 60.0)
    assert result.observed == 4 and result.open == 3 and result.episodes == 1
    assert result.episode_usd == pytest.approx(0.5)  # first sample of the episode only
    assert result.ceiling_by_episodes == pytest.approx(0.5 * av.DAY / (4 * 60.0))
    assert result.ceiling_by_volume == pytest.approx(0.10 * 100_000.0 * 50.0 / 10_000.0)
    assert result.daily_ceiling is None  # four samples are not a day


def test_pending_confirmation_is_unknown_not_open():
    universes = [{"version": 1, "routes": [{"route_id": "gate:X_USDT:bsc"}], "args": {"interval": 60}}]
    samples = [{"sample": s, "universe": 1, "unobserved": [], "unchecked": []} for s in (1, 2, 3)]
    pending = dict(_row(2, 5.0, open_=False), pending_confirm=True)
    series = av.states_by_sample(universes, samples, [_row(1, 1.0), pending, _row(3, 1.0)])
    states = [s for _, s, _ in series[("gate:X_USDT:bsc", "buy_cex_sell_dex")]]
    assert states == ["open", "unknown", "open"]
    assert len(av.episodes(series[("gate:X_USDT:bsc", "buy_cex_sell_dex")])) == 1


def test_percentile():
    assert av.percentile([1, 2, 3, 4, 5], 0.9) == pytest.approx(4.6)
    assert av.percentile([], 0.5) is None


# -- analyser: the adversarial review's cases (2026-09-24) ---------------------------

RID = "gate:TAX_USDT:bsc"
DIR = "buy_cex_sell_dex"
POOL = "0x" + "44" * 20
V4_POOL = "0x" + "ab" * 32


def _srow(seq, net, tax_source="goplus", tax=0.0, book_ask=1.0, open_=True, route=RID, direction=DIR,
          venue="gate", symbol="TAX_USDT", filled=1000.0, **extra):
    """A route row shaped as the scanner writes it, with one $1,000 size."""
    r = {"type": "route", "sample": seq, "route_id": route, "direction": direction, "venue": venue,
         "symbol": symbol, "chain": "bsc", "token": "0xabc", "pool": POOL, "identity": "contract",
         "transfers": "on", "vol24h_usd": 1e6, "taker_fee_bps": 20.0, "dex_fee_bps": 25.0,
         "dex_fee_source": "protocol_fixed", "dex_price_source": "chain_quote@1000",
         "impact_model": "cpmm_chain_reserves_scaled_to_quote",
         "confirm": {"kind": "v2", "feed_vs_chain_bps": 0.0, "quote_scale": 1.0},
         "tax_buy": tax, "tax_sell": tax, "tax_source": tax_source, "blocked": "", "gas_usd": 0.0,
         "withdraw_fee_usd": None, "book_ask": book_ask, "book_bid": book_ask * 0.99,
         "cex_depth_usd_within_gap": 5000.0,
         "sizes": {"1000": {"size_usd": 1000.0, "filled_usd": filled, "net_usd": net, "net_bps": net * 10,
                            "capped": False, "cex_vwap": book_ask}},
         "best_size": "1000", "best_net_usd": net, "best_net_bps": net * 10, "pending_confirm": False,
         "open": open_, "raw_gap_bps": 200.0, "cex_vs_other_venues_bps": 0.0, "cex_vs_same_symbol_bps": 0.0}
    r.update(extra)
    return r


def _universe(*route_ids, pool_key=f"bsc:{POOL}"):
    return [{"version": 1, "routes": [{"route_id": rid, "pool_key": pool_key} for rid in route_ids or (RID,)]}]


def _samples(n, step=60.0):
    return [{"sample": i, "universe": 1, "ts": 1_000.0 + step * (i - 1), "unobserved": [], "unchecked": []}
            for i in range(1, n + 1)]


def _analyse(rows, n=None, route=RID, direction=DIR, universe=None, recost=True, **kwargs):
    n = n or max(r["sample"] for r in rows)
    taxes = av.token_taxes(rows)
    if recost:
        rows, _ = av.recost_rows(rows, taxes)
    samples = _samples(n)
    series = av.states_by_sample(universe or _universe(route), samples, rows)
    return av.analyse_route((route, direction), series[(route, direction)], 60.0, taxes,
                            av.sample_durations(samples, 60.0), **kwargs)


def test_case_a_untaxed_episode_of_a_taxed_token_is_recosted_away():
    """Open at $40 while GoPlus was rate-limited; later a 4.5% tax is priced.
    The first episode never paid it: 40 - 0.045 x $1,040 is a loss."""
    rows = [_srow(1, 40.0, "getters_none"), _srow(2, 40.0, "getters_none"),
            _srow(3, 0.0, "x", open_=False, book_ask=1.01),
            _srow(4, 1.5, "goplus", 0.045, book_ask=1.02), _srow(5, 1.5, "goplus", 0.045, book_ask=1.02)]
    result = _analyse(rows)
    assert result.episodes == 1 and result.episode_usd == pytest.approx(1.5)
    assert "taxed=4.50%" in result.flags and result.klass == "clean"


def test_untaxed_row_that_still_clears_after_the_tax_is_kept_and_flagged():
    rows = [_srow(1, 100.0, "getters_none"), _srow(2, 50.0, "goplus", 0.045, open_=False)]
    recosted, counts = av.recost_rows(rows, av.token_taxes(rows))
    assert counts["recosted"] == 1 and recosted[0]["open"]
    assert recosted[0]["best_net_usd"] == pytest.approx(100.0 - 0.045 * 1100.0)
    result = _analyse(rows)
    assert "tax_recosted" in result.flags and result.klass == "clean"


def test_a_row_measured_at_a_lower_dynamic_tax_is_recosted_at_the_largest():
    """0xe9bc...7777 sold at 2.99% on one row and 4.34% on another."""
    low = _srow(1, 20.0, "goplus", 0.0299)
    high = _srow(2, 1.0, "goplus", 0.0434, open_=False)
    recosted, counts = av.recost_rows([low, high], av.token_taxes([low, high]))
    assert counts["recosted"] == 1 and counts["recosted_dynamic"] == 1
    received = (1000.0 + 20.0) / (1.0 - 0.0299)  # before the row's own 2.99%
    assert recosted[0]["best_net_usd"] == pytest.approx(20.0 - (0.0434 - 0.0299) * received, abs=1e-3)
    rounded = [_srow(1, 20.0, "goplus", 0.0299), _srow(2, 1.0, "goplus", 0.03, open_=False)]
    _, counts = av.recost_rows(rounded, av.token_taxes(rounded))
    assert counts["recosted"] == 0  # GoPlus rounding, one tax


def test_unpriceable_tax_getter_drops_the_tokens_untaxed_rows():
    rows = [_srow(1, 5.0, "getters_none"),
            _srow(2, 0.0, "getter", None, open_=False, blocked="tax_getter_unpriced:buyTotalFees()")]
    recosted, counts = av.recost_rows(rows, av.token_taxes(rows))
    assert counts["dropped_unpriceable"] == 1 and not recosted[0]["open"]


def test_case_b_goplus_without_figures_is_unchecked_not_clean():
    result = _analyse([_srow(1, 5.0, "goplus", None), _srow(2, 5.0, "goplus", None)])
    assert "tax_unchecked" in result.flags and result.klass == "flagged"
    weak = _analyse([_srow(1, 5.0, "getters_none"), _srow(2, 5.0, "getters_none")])
    assert "tax_weak" in weak.flags and weak.klass == "flagged"


def test_case_c_feed_only_rows_are_unknown_never_open():
    feed = dict(dex_price_source="feed", confirm={}, dex_fee_source="assumed",
                impact_model="cpmm_on_half_tvl_approx")
    rows = [_srow(s, 5.0, **feed) for s in (1, 2)]
    assert av.row_state(rows[0]) == ("unknown", "feed_only")
    result = _analyse(rows)
    assert result.open == 0 and result.observed == 0


def test_every_sample_of_a_v4_pool_is_unknown_open_closed_or_absent():
    """Closed at the assumed 100 bps says nothing about a pool whose fee may be 30."""
    closed = _srow(1, -1.0, open_=False, pool=V4_POOL, dex_price_source="feed")
    assert av.row_state(closed) == ("unknown", "feed_only")
    series = av.states_by_sample(_universe(pool_key=f"bsc:{V4_POOL}"), _samples(3), [closed])
    assert [s for _, s, _ in series[(RID, DIR)]] == ["unknown"] * 3
    assert not av.unconfirmable_pool("bsc", POOL) and not av.unconfirmable_pool("solana", "Abc")


def test_cl_pool_without_an_executable_quote_is_unknown():
    spot = dict(dex_price_source="chain_spot", impact_model="cpmm_on_half_tvl_approx",
                confirm={"kind": "v3", "quote": "unavailable"})
    assert av.row_state(_srow(1, 5.0, **spot)) == ("unknown", "cl_no_exec_quote")
    no_scale = dict(spot, impact_model="cpmm_on_half_tvl_approx_scaled_to_quote")
    assert av.row_state(_srow(1, 5.0, **no_scale))[0] == "unknown"
    quoted = dict(dex_price_source="chain_quote@300", impact_model="cpmm_on_half_tvl_approx_scaled_to_quote",
                  confirm={"kind": "v3", "quote_scale": 0.99})
    assert av.row_state(_srow(1, 5.0, **quoted)) == ("open", "")
    v2_spot = dict(dex_price_source="chain_spot", impact_model="cpmm_chain_reserves", confirm={"kind": "v2"})
    assert av.row_state(_srow(1, 5.0, **v2_spot)) == ("open", "")  # exact reserves: flagged, not unknown
    assert "no_exec_quote" in _analyse([_srow(1, 5.0, **v2_spot)]).flags


def test_case_d_venue_outlier_and_wide_gap_need_a_manual_check():
    outlier = _analyse([_srow(s, 5.0, cex_vs_other_venues_bps=-300.0) for s in (1, 2)])
    assert any(f.startswith("venue_outlier") for f in outlier.flags) and outlier.klass == "manual"
    wide = _analyse([_srow(s, 5.0, raw_gap_bps=640.0, raw_gap_bps_book=620.0) for s in (1, 2)])
    assert "gap>500bps" in wide.flags and wide.klass == "manual"
    on_chain = _analyse([_srow(1, 5.0, raw_gap_bps=77.0, raw_gap_bps_book=782.0), _srow(2, 5.0)])
    assert on_chain.klass == "manual"  # the feed lagged; the gap against the chain is 782 bps
    assert _analyse([_srow(s, 5.0) for s in (1, 2)]).klass == "clean"
    old = _analyse([_srow(s, 5.0, raw_gap_bps=640.0) for s in (1, 2)])
    assert old.klass == "manual"  # a row without the book gap falls back to the ticker gap


def test_a_stale_feed_gap_alone_does_not_send_a_confirmed_route_to_manual():
    """Gate NEON: the feed passed 500 bps on two rows, Jupiter's quote never did."""
    rows = [_srow(1, 5.0, raw_gap_bps=640.0, raw_gap_bps_book=310.0), _srow(2, 5.0, raw_gap_bps_book=300.0)]
    result = _analyse(rows)
    assert "gap>500bps" not in result.flags and "feed_gap>500bps" in result.flags
    assert result.klass == "clean"


def test_a_wide_confirmed_gap_in_one_direction_sends_both_to_manual():
    """Gate ALEO: 782 bps against the chain one way, 407 the other."""
    other = "buy_dex_sell_cex"
    wide = _analyse([_srow(1, 7.3, raw_gap_bps=77.0, raw_gap_bps_book=782.0)])
    narrow = _analyse([_srow(1, 12.9, direction=other, raw_gap_bps_book=407.0)], direction=other)
    unrelated = _analyse([_srow(1, 1.0, route="kucoin:TAX-USDT:bsc")], route="kucoin:TAX-USDT:bsc")
    assert narrow.klass == "clean"
    av.share_route_wide_gap([wide, narrow, unrelated])
    assert "gap>500bps_other_direction" in narrow.flags and narrow.klass == "manual"
    assert wide.klass == "manual" and unrelated.klass == "clean"


def test_an_episode_opened_on_an_outlier_venue_is_listed_not_counted():
    """HTX 龙虾: route median 127 bps passes, the $8.72 episode at +211 does not."""
    rows = [_srow(1, 1.0, book_ask=1.00, cex_vs_other_venues_bps=50.0),
            _srow(2, -1.0, open_=False),
            _srow(3, 0.5, book_ask=1.01, cex_vs_other_venues_bps=127.0),
            _srow(4, -1.0, open_=False),
            _srow(5, 8.72, book_ask=1.02, cex_vs_other_venues_bps=211.4),
            _srow(6, -1.0, open_=False),
            _srow(7, 0.6, book_ask=1.03, cex_vs_other_venues_bps=140.0)]
    result = _analyse(rows)
    assert result.episodes == 3 and result.episode_usd == pytest.approx(2.1)
    assert result.outlier_episodes == [[5, 8.72, 211.4]]
    assert any(f.startswith("venue_outlier_top_episode") for f in result.flags) and result.klass == "manual"
    small = _analyse([dict(r, best_net_usd=0.2) if r["sample"] == 5 else r for r in rows])
    assert small.klass == "clean" and small.episode_usd == pytest.approx(2.1)
    assert any(f.startswith("outlier_episodes=1/") for f in small.flags)
    by_symbol = _analyse([_srow(1, 5.0, cex_vs_other_venues_bps=None, cex_vs_same_symbol_bps=-425.0)])
    assert by_symbol.episodes == 0 and by_symbol.klass == "manual"


def test_a_largest_episode_on_a_moving_cex_book_is_not_clean():
    """Gate AURORA: the books 600 bps under their tickers of 9 s earlier, the pool unmoved."""
    def at(seq, net, book, ticker=0.0707, open_=True):
        return _srow(seq, net, book_ask=book, open_=open_, cex_bid=ticker * 0.999, cex_ask=ticker,
                     book_bid=book * 0.999)
    crash = [at(1, 0.1, 0.0707), at(2, -1.0, 0.0708, open_=False), at(3, 7.61, 0.0665)]
    result = _analyse(crash)
    assert result.moving_episode_usd == pytest.approx(7.61)
    assert any(f.startswith("moving_market_top_episode=") for f in result.flags) and result.klass == "flagged"
    assert result.top_episode_share == pytest.approx(7.61 / 7.71)
    calm = _analyse([at(1, 7.61, 0.0707), at(2, -1.0, 0.0708, open_=False), at(3, 0.1, 0.0665)])
    assert calm.klass == "clean" and any(f.startswith("moving_market_episodes=") for f in calm.flags)


def test_case_e_one_resting_order_flickering_is_one_episode():
    rows = [_srow(s, 10.0 if s % 2 else -1.0, book_ask=0.02428, open_=bool(s % 2)) for s in range(1, 7)]
    result = _analyse(rows)
    assert result.episodes == 1 and result.episode_usd == pytest.approx(10.0)
    moved = [_srow(1, 10.0, book_ask=0.02428), _srow(2, -1.0, open_=False),
             _srow(3, 10.0, book_ask=0.02420)]
    assert _analyse(moved).episodes == 2  # a different order: a new episode


def test_a_reopening_at_the_same_top_price_is_the_same_order_whatever_the_vwap():
    """KuCoin CARDS re-opened on bid 0.1736 with VWAP 0.172999951, then 0.172999592."""
    direction, rid = "buy_dex_sell_cex", "kucoin:CARDS-USDT:solana"

    def at(seq, net, vwap, open_=True):
        row = _srow(seq, net, direction=direction, route=rid, open_=open_, book_bid=0.1736)
        row["sizes"]["1000"]["cex_vwap"] = vwap
        return row
    rows = [at(1, 0.3, 0.172999951), at(2, -1.0, 0.1729, open_=False), at(3, 0.25, 0.172999592)]
    result = _analyse(rows, route=rid, direction=direction)
    assert result.episodes == 1 and result.episode_usd == pytest.approx(0.3)
    assert result.episodes_exact_vwap == 2 and result.episode_usd_exact_vwap == pytest.approx(0.55)
    assert av.dedup_episode_total([result]) == pytest.approx(0.3)
    assert av.dedup_episode_total([result], exact_vwap=True) == pytest.approx(0.55)


def test_level_sizes_identify_the_order_when_recorded():
    def at(seq, price, sizes, open_=True):
        return _srow(seq, 10.0 if open_ else -1.0, book_ask=price, open_=open_,
                     taking_levels=[[price + 0.001 * i, s] for i, s in enumerate(sizes)])
    same = [at(1, 1.0, [50, 70, 90]), at(2, 1.0, [50, 70, 90], False), at(3, 1.0, [50, 70, 90])]
    assert _analyse(same).episodes == 1
    refilled = [at(1, 1.0, [50, 70, 90]), at(2, 1.0, [50, 70, 90], False), at(3, 1.0, [120, 70, 90])]
    assert _analyse(refilled).episodes == 2  # same price, another order
    walked = [at(1, 1.0, [50, 70, 90]), at(2, 1.0, [50, 70, 90], False), at(3, 0.99, [50, 70, 90])]
    assert _analyse(walked).episodes == 1  # moved, unchanged sizes: the same order


def test_case_f_no_day_figure_from_a_few_samples():
    result = _analyse([_srow(s, 4.42) for s in (1, 2, 3)])
    assert result.daily_ceiling is None and result.daily_net is None
    assert result.ceiling_by_episodes == pytest.approx(4.42 * av.DAY / 180.0)
    long = _analyse([_srow(1, 4.42)], n=av.MIN_SAMPLES_FOR_DAY)
    assert long.daily_ceiling == pytest.approx(min(4.42 * av.DAY / (60.0 * av.MIN_SAMPLES_FOR_DAY),
                                                   0.10 * 1e6 * 44.2 / 10_000.0))


def test_time_base_is_the_sample_timestamps_capped_at_two_intervals():
    samples = [{"sample": 1, "ts": 0.0}, {"sample": 2, "ts": 90.0}, {"sample": 3, "ts": 500.0}]
    assert av.sample_durations(samples, 60.0) == {1: 60.0, 2: 90.0, 3: 120.0}


def test_withdrawal_is_charged_once_per_bucket_refill():
    rows = [_srow(1, 10.0, withdraw_fee_usd=4.29, gas_usd=0.02), _srow(2, -1.0, open_=False, book_ask=1.1),
            _srow(3, 10.0, withdraw_fee_usd=4.29, gas_usd=0.02, book_ask=1.2),
            _srow(4, 10.0, withdraw_fee_usd=4.29, gas_usd=0.02, book_ask=1.2)]
    result = _analyse(rows)
    assert result.episodes == 2 and result.filled_usd == pytest.approx(2000.0)
    assert result.refills == 2 and result.transfer_usd == pytest.approx(2 * 4.31)
    assert result.episode_net_usd == pytest.approx(20.0 - 8.62)
    assert "transfer_cost_unknown" not in result.flags
    big_bucket = _analyse(rows, bucket_usd=5000.0)
    assert big_bucket.refills == pytest.approx(0.4) and big_bucket.transfer_usd == pytest.approx(0.4 * 4.31)
    per_dollar = 4.31 / 1000.0
    assert result.net_by_volume == pytest.approx(0.10 * 1e6 * (100.0 / 10_000.0 - per_dollar))


def test_unpublished_withdrawal_fee_and_usdt_leg_are_flagged():
    unknown = _analyse([_srow(1, 10.0, gas_usd=0.02)])
    assert "transfer_cost_unknown" in unknown.flags
    assert unknown.transfer_usd == pytest.approx(0.02)  # the chain leg is still charged
    rid = "gate:TAX_USDT:bsc"
    dex_first = _analyse([_srow(1, 10.0, direction="buy_dex_sell_cex", withdraw_fee_usd=4.29, gas_usd=0.02)],
                         direction="buy_dex_sell_cex", route=rid)
    assert "usdt_withdrawal_uncharged" in dex_first.flags
    assert dex_first.transfer_usd == pytest.approx(0.02)  # the token withdrawal is not this direction's


def test_a_venue_without_a_published_fee_pays_the_fee_others_publish_for_the_token():
    """Gate PRO paid gas only on a $1.47 net; KuCoin publishes $1.66 for the same token."""
    other = "kucoin:TAX-USDT:bsc"
    rows = [_srow(1, 1.47, gas_usd=0.02),
            _srow(1, -1.0, route=other, venue="kucoin", symbol="TAX-USDT", open_=False, withdraw_fee_usd=1.66)]
    universe = _universe(RID, other)
    taxes = av.token_taxes(rows)
    series = av.states_by_sample(universe, _samples(1), rows)
    result = av.analyse_route((RID, DIR), series[(RID, DIR)], 60.0, taxes, None, av.BUCKET_USD,
                              av.published_fees(rows))
    assert "transfer_cost_proxied" in result.flags and "transfer_cost_unknown" not in result.flags
    assert result.transfer_usd == pytest.approx(1.68) and result.episode_net_usd == pytest.approx(-0.21)
    nobody = _analyse([_srow(1, 1.47, gas_usd=0.02)])
    assert "transfer_cost_unknown" in nobody.flags and nobody.transfer_usd == pytest.approx(0.02)


def test_net_total_skips_episodes_that_lose_after_their_own_transfer_share():
    """A losing route's transfers are not subtracted from a winner's edge."""
    def route(pool, spans, per_refill):
        r = av.RouteResult("v:X:bsc", DIR, venue="v" + pool, symbol="X", pool=pool)
        r.episode_spans = spans
        r.transfer_per_dollar = per_refill / 1000.0
        return r
    winner = route("p1", [[1, 1, 5.0, 1000.0]], 1.0)          # 5.00 - 1.00
    loser = route("p2", [[1, 1, 0.1, 1000.0]], 2.0)           # 0.10 - 2.00: skipped
    mixed = route("p3", [[1, 1, 3.0, 100.0], [5, 5, 0.1, 1000.0]], 1.0)  # 3.00 - 0.10, then skipped
    assert av.dedup_episode_total([winner, loser, mixed], net=True) == pytest.approx(4.0 + 2.9)
    assert av.dedup_episode_total([winner, loser, mixed]) == pytest.approx(8.2)


def test_report_marks_a_repeated_pool_and_prints_one_total_across_classes(tmp_path, capsys):
    """CPOOL on Gate, Bitget and KuCoin is one Ethereum pool's lag."""
    other = "kucoin:TAX-USDT:bsc"
    universe = dict(_universe(RID, other)[0], args={"interval": 60})
    universe["routes"] = [dict(r, venue=r["route_id"].split(":")[0]) for r in universe["routes"]]
    rows = [_srow(1, 5.0), _srow(1, 4.0, route=other, venue="kucoin", symbol="TAX-USDT", identity="inferred")]
    path = tmp_path / "rec.jsonl"
    lines = [dict(universe, type="universe")] + [dict(s, type="sample") for s in _samples(2)] + rows
    path.write_text("\n".join(__import__("json").dumps(line) for line in lines), encoding="utf-8")
    av.main([str(path)])
    out = capsys.readouterr().out
    assert "same_pool_as_C1" in out
    line = next(ln for ln in out.splitlines() if ln.strip().startswith("all classes"))
    assert "gross     $5.00" in line


def test_totals_count_one_pool_once_across_venues():
    other = "kucoin:TAX-USDT:bsc"
    rows = [_srow(1, 5.0), _srow(2, 5.0),
            _srow(2, 8.0, route=other, venue="kucoin", symbol="TAX-USDT"),
            _srow(3, 8.0, route=other, venue="kucoin", symbol="TAX-USDT")]
    universe = _universe(RID, other)
    a = _analyse(rows, n=3, universe=universe)
    b = _analyse(rows, n=3, route=other, universe=universe)
    assert av.dedup_episode_total([a, b]) == pytest.approx(8.0)
    apart = [_srow(1, 5.0), _srow(3, 8.0, route=other, venue="kucoin", symbol="TAX-USDT")]
    a2 = _analyse(apart, n=3, universe=universe)
    b2 = _analyse(apart, n=3, route=other, universe=universe)
    assert av.dedup_episode_total([a2, b2]) == pytest.approx(13.0)
    # One CEX book listed against two chains' pools is one book.
    arb = "gate:TAX_USDT:arbitrum"
    rows3 = [_srow(1, 5.0), _srow(1, 6.0, route=arb, pool="0x" + "55" * 20)]
    c = _analyse(rows3, n=1, universe=_universe(RID, arb))
    d = _analyse(rows3, n=1, route=arb, universe=_universe(RID, arb))
    assert av.dedup_episode_total([c, d]) == pytest.approx(6.0)


def test_scanner_records_the_taking_side_levels():
    b = book([(0.99, 10), (0.98, 20), (0.97, 30), (0.96, 40)], [(1.00, 5), (1.01, 6), (1.02, 7), (1.03, 8)])
    assert sv.taking_levels(b, "buy_cex_sell_dex") == [[1.00, 5], [1.01, 6], [1.02, 7]]
    assert sv.taking_levels(b, "buy_dex_sell_cex") == [[0.99, 10], [0.98, 20], [0.97, 30]]
