"""Step 3, the score: P, T, R, S and C as the plan defines them."""

from __future__ import annotations

import math

import pytest

from arbsim.live.cycle import Direction
from arbsim.multi.score import (
    DAY_S,
    ScoreParams,
    costs,
    daily_volatility,
    decay,
    evidence,
    list_lines,
    rank,
    score_all,
    score_route,
    standing,
)
from arbsim.multi.store import Store

NOW = 1_800_000_000.0
BUY_DEX, BUY_CEX = Direction.BUY_DEX_SELL_CEX, Direction.BUY_CEX_SELL_DEX


def tr(t, delivered, notional=30.0, direction=BUY_DEX, robust=None, source="scanner", exposed=False):
    return {"t": t, "delivered": delivered, "notional": notional, "direction": direction, "robust": robust,
            "source": source, "exposed": exposed, "route_id": "r", "decided": delivered}


def obs(start, seconds, source="scanner", **detail):
    return {"route_id": "r", "source": source, "start": start, "end": start + seconds, "seconds": seconds,
            "detail": detail}


def test_decay_halves_every_three_days():
    assert decay(NOW, NOW, 3.0) == 1.0
    assert decay(NOW - 3 * DAY_S, NOW, 3.0) == pytest.approx(0.5)
    assert decay(NOW + 10, NOW, 3.0) == 1.0


def test_p_is_delivered_per_watched_day_without_the_best_hour():
    day = [obs(NOW - DAY_S, DAY_S)]
    trades = [tr(NOW - 20 * 3600 + i * 60, 0.10) for i in range(20)]     # one hour: $2.00
    trades += [tr(NOW - 2 * 3600 + i * 600, 0.05) for i in range(10)]   # two other hours: $0.50
    ev = evidence(trades, day, NOW, ScoreParams(half_life_days=1e9))
    assert ev.days == pytest.approx(1.0)
    assert ev.best_hour == pytest.approx(2.0)
    assert ev.p_raw == pytest.approx(0.5)
    assert ev.windows == 2 and ev.surviving == 30
    assert ev.p == pytest.approx(0.5 * 30 / 40)
    assert ev.opportunities_per_day == pytest.approx(30)


def test_one_window_of_evidence_earns_nothing_and_a_loss_is_not_shrunk():
    day = [obs(NOW - DAY_S, DAY_S)]
    one_window = [tr(NOW - 600 * i, 0.10) for i in range(1, 5)]
    assert evidence(one_window, day, NOW, ScoreParams()).p == 0.0
    losses = [tr(NOW - 7 * 3600 * i, -0.05) for i in range(1, 4)]
    ev = evidence(losses, day, NOW, ScoreParams(half_life_days=1e9))
    assert ev.p == ev.p_raw == pytest.approx(-0.15)


def test_a_trade_that_survives_twice_the_latency_counts_a_little_more():
    day = [obs(NOW - DAY_S, DAY_S)]
    plain = evidence([tr(NOW - 100, 0.10), tr(NOW - 30_000, 0.10)], day, NOW, ScoreParams(half_life_days=1e9))
    robust = evidence([tr(NOW - 100, 0.10, robust=0.05), tr(NOW - 30_000, 0.10)], day, NOW,
                      ScoreParams(half_life_days=1e9))
    assert robust.weighted_delivered == pytest.approx(plain.weighted_delivered + 0.01)


def test_net_flow_is_signed_by_where_the_tokens_go():
    day = [obs(NOW - DAY_S, DAY_S)]
    ev = evidence([tr(NOW - 10, 0.1, 50, BUY_DEX), tr(NOW - 20, 0.1, 20, BUY_CEX)], day, NOW,
                  ScoreParams(half_life_days=1e9))
    assert ev.net_flow_per_day == pytest.approx(30.0)
    assert ev.refill_flow_per_day == 0.0, "a swing the sides hold is moved back by no transfer"


def test_runs_opposite_ways_on_different_days_are_each_moved_back():
    # SUP, 2026-10-02/03: one way one day, the other way the next
    day = [obs(NOW - 2 * DAY_S, 2 * DAY_S)]
    params = ScoreParams(half_life_days=1e9)
    yesterday = [tr(NOW - 30 * 3600 + 60 * i, 0.1, 10.0, BUY_DEX) for i in range(5)]
    today = [tr(NOW - 3600 + 60 * i, 0.1, 10.0, BUY_CEX) for i in range(5)]
    ev = evidence(yesterday + today, day, NOW, params)
    assert ev.net_flow_per_day == pytest.approx(0.0, abs=1e-6)
    # the sides hold one trade's swing: four of yesterday's five go back, and
    # today three (the first two only undo yesterday's last)
    assert ev.refill_to_wallet_per_day == pytest.approx(40.0 / 2)
    assert ev.refill_to_kucoin_per_day == pytest.approx(30.0 / 2)
    assert ev.refill_flow_per_day == pytest.approx(70.0 / 2)
    parts = costs(spec(), ev, 10.0, 0.10, funded=True, params=params)
    assert parts["T"] > 0 and parts["refills_per_day"] > 0
    assert costs(spec(), evidence(yesterday[:1] + today[:1], day, NOW, params), 10.0, 0.10, True, params)["T"] < \
        parts["T"]


def test_each_way_pays_its_own_fees_whatever_the_net_says():
    # the review of 7d821ac: runs that cancel leave the net's sign to chance,
    # and the sign chose one way's fees for every run
    from arbsim.multi.score import Evidence
    params = ScoreParams()
    def runs(net, to_wallet, to_kucoin):
        return Evidence(net_flow_per_day=net, refill_to_wallet_per_day=to_wallet, refill_to_kucoin_per_day=to_kucoin)

    up = costs(spec(), runs(0.5, 100.5, 100.0), 30.0, 0.10, True, params)
    down = costs(spec(), runs(-0.5, 100.0, 100.5), 30.0, 0.10, True, params)
    assert up["T"] == pytest.approx(down["T"], rel=0.02) and up["C"] == pytest.approx(down["C"], rel=0.02)
    # the runs toward KuCoin bring their tokens back by withdrawal (90 WOD a batch)
    one_way = costs(spec(), runs(100.0, 0.0, 0.0), 30.0, 0.10, True, params)     # never less than the net
    both = costs(spec(), runs(0.0, 100.0, 100.0), 30.0, 0.10, True, params)
    assert both["T"] - one_way["T"] == pytest.approx(100.0 * 90 * 0.0055 / both["token_batch"], rel=0.05)


def spec(**over):
    base = {"route_id": "r", "venue": "kucoin", "symbol": "WOD-USDT", "chain": "bsc", "pool": "0xp", "base": "WOD",
            "cex_mid": 0.0055, "withdraw_fee": 90.0, "withdraw_min": 180.0, "cex_spread_bps": 20.0,
            "cex_taker_fee": 0.003, "cex_volume_24h_usd": 90_000.0, "deposit_enabled": True,
            "withdraw_enabled": True, "tradable": True, "offlist": [], "strategy": "two_point"}
    base.update(over)
    return base


def test_transfers_are_batched_against_what_holding_the_batch_costs():
    params = ScoreParams()
    ev = evidence([tr(NOW - 100, 0.1, 30, BUY_DEX), tr(NOW - 30_000, 0.1, 30, BUY_DEX)],
                  [obs(NOW - DAY_S, DAY_S)], NOW, ScoreParams(half_life_days=1e9))
    flow = ev.net_flow_per_day  # tokens to the wallet: deposit them, withdraw USDT
    parts = costs(spec(), ev, 30.0, 0.10, funded=False, params=params)
    token_batch = max(60.0, math.sqrt(flow * params.deposit_gas_usd / (0.1 * 0.10)))
    usdt_batch = max(60.0, min(1000.0, math.sqrt(flow * params.usdt_withdraw_fee / params.tbill_daily)))
    assert parts["token_batch"] == pytest.approx(token_batch)
    assert parts["T"] == pytest.approx(flow / token_batch * 0.01 + flow / usdt_batch * 1.0)
    assert parts["R"] == pytest.approx(0.1 * 0.10 * 2 * token_batch)
    assert parts["C"] == pytest.approx(2 * token_batch + usdt_batch), "the USDT batch T assumes is capital"
    assert parts["usdt_cost_usd"] == 1.0 and parts["token_cost_usd"] == 0.01 and parts["risk_rate"] == pytest.approx(0.01)
    assert parts["S"] > 0 and costs(spec(), ev, 30.0, 0.10, funded=True, params=params)["S"] == 0.0


def test_tokens_piling_up_on_kucoin_pay_its_withdrawal_fee():
    params = ScoreParams()
    ev = evidence([tr(NOW - 100, 0.1, 30, BUY_CEX), tr(NOW - 30_000, 0.1, 30, BUY_CEX)],
                  [obs(NOW - DAY_S, DAY_S)], NOW, ScoreParams(half_life_days=1e9))
    parts = costs(spec(), ev, 30.0, 0.10, funded=False, params=params)
    fee_usd = 90.0 * 0.0055
    flow = abs(ev.net_flow_per_day)
    token_batch = max(60.0, 180 * 0.0055, math.sqrt(flow * fee_usd / 0.01))
    assert parts["withdraw_fee_usd"] == pytest.approx(fee_usd)
    assert parts["token_batch"] == pytest.approx(token_batch)


def test_a_route_is_scored_with_its_reasons():
    trades = [tr(NOW - 3600 * h, 0.08, 30.0, BUY_DEX if h % 2 else BUY_CEX) for h in range(1, 30)]
    row = score_route(spec(), trades, [obs(NOW - 2 * DAY_S, 2 * DAY_S, depth_bid_usd=80.0, depth_ask_usd=60.0)],
                      [], 0.05, NOW, ScoreParams())
    assert row["size"] == 30.0 and row["offlist"] == [] and row["score"] is not None
    assert row["net_per_day"] == pytest.approx(row["P"] - row["T"] - row["R"] - row["S"])
    assert row["score"] == pytest.approx(row["net_per_day"] / row["C"])
    assert row["per_1000_per_day"] == pytest.approx(row["score"] * 1000)


def test_off_the_list_when_it_cannot_be_closed():
    thin = score_route(spec(), [tr(NOW - 100, 0.1)], [obs(NOW - DAY_S, DAY_S, depth_bid_usd=4.0,
                                                          depth_ask_usd=6.0)], [], 0.05, NOW, ScoreParams())
    assert any("no size inside 25 bps" in r for r in thin["offlist"])
    heavy = score_route(spec(cex_volume_24h_usd=100.0), [tr(NOW - 100, 0.1, 30.0)], [obs(NOW - DAY_S, DAY_S)], [],
                        0.05, NOW, ScoreParams())
    assert any("turnover" in r for r in heavy["offlist"])
    shut = score_route(spec(offlist=["KuCoin deposits closed on BEP20"]), [], [], [], 0.05, NOW, ScoreParams())
    assert shut["offlist"] == ["KuCoin deposits closed on BEP20"] and shut["score"] is None
    trades = [tr(NOW - 3600 * h, 0.01, 30.0, BUY_CEX) for h in range(1, 30)]
    pricey = score_route(spec(withdraw_fee=50_000.0), trades, [obs(NOW - 2 * DAY_S, 2 * DAY_S)], [], 0.05, NOW,
                         ScoreParams())
    assert any("withdrawal fee" in r for r in pricey["offlist"])


def test_a_standing_gap_is_found_by_the_scanner_or_by_the_audit():
    params = ScoreParams()
    held = [obs(NOW - 7200, 7200, trade={BUY_DEX: 5000, BUY_CEX: 0})]
    long_run = [{"seconds": 4000.0}]
    assert "standing gap" in standing(held, long_run, params)
    assert standing(held, [{"seconds": 600.0}], params) == ""
    audited = [obs(NOW - 10 * 3600, 6 * 3600, source="audit4:2026-09-29", classes=["standing"])]
    assert "standing" in standing(audited, [], params)
    # the scanner's own watching overrules an older audit class
    assert standing(audited + [obs(NOW - 600, 600, trade={BUY_DEX: 0, BUY_CEX: 0})], [], params) == ""


def test_the_list_puts_scored_routes_on_the_list_first():
    rows = rank([{"route_id": "a", "score": None, "offlist": []}, {"route_id": "b", "score": 0.002, "offlist": []},
                 {"route_id": "c", "score": 0.009, "offlist": ["tax"]}, {"route_id": "d", "score": -0.001,
                                                                          "offlist": []}])
    assert [r["route_id"] for r in rows] == ["b", "d", "a", "c"] and [r["rank"] for r in rows] == [1, 2, 3, 4]
    lines = list_lines([dict(r, venue="kucoin", symbol=r["route_id"], tradable=True) for r in rows])
    assert "THE LIST" in lines[0] and len(lines) == 3 + 4


def test_volatility_from_daily_candles():
    closes = [1.0 * math.exp(0.05 * (i % 2)) for i in range(20)]
    candles = [[str(1_000 + i), "0", str(c), "0", "0", "0", "0"] for i, c in enumerate(closes)][::-1]
    assert daily_volatility(candles) == pytest.approx(0.05, abs=1e-3)  # 19 returns: the mean is not 0
    assert daily_volatility(candles[:3]) is None


def test_score_all_reads_the_store(tmp_path):
    store = Store(tmp_path / "s.db")
    store.upsert_routes([spec(route_id="r")])
    store.add_paper_trades([dict(tr(NOW - 3600 * h, 0.05), route_id="r") for h in range(1, 20)])
    store.add_observation("r", "scanner", NOW - DAY_S, NOW, DAY_S, {})
    rows = score_all(store, NOW, ScoreParams(), {"WOD": 0.04})
    assert len(rows) == 1 and rows[0]["trades"] == 19 and rows[0]["volatility"] == 0.04
    assert rows[0]["volatility_source"] == "KuCoin daily candles"
    store.close()


def test_a_fee_the_venue_does_not_publish_is_not_zero():
    params = ScoreParams()
    ev = evidence([tr(NOW - 100, 0.1, 30, BUY_CEX), tr(NOW - 30_000, 0.1, 30, BUY_CEX)],
                  [obs(NOW - DAY_S, DAY_S)], NOW, ScoreParams(half_life_days=1e9))
    known = costs(spec(), ev, 30.0, 0.10, funded=False, params=params)
    unknown = costs(spec(withdraw_fee=None), ev, 30.0, 0.10, funded=False, params=params)
    assert unknown["withdraw_fee_usd"] is None
    assert unknown["token_cost_usd"] == params.unknown_withdraw_fee_usd and unknown["T"] > 0
    assert known["token_cost_usd"] == pytest.approx(90.0 * 0.0055)
