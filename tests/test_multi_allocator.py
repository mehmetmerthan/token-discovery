"""Step 4, the allocator: the plan's worked examples and its switching rule."""

from __future__ import annotations

import math

import pytest

from arbsim.multi.allocator import (
    AllocParams,
    allocate,
    economics,
    eligibility,
    hurdle,
    move_cost,
    plan_lines,
    tbill_daily,
)

RISK_RATE = 0.01   # lambda 0.1 x 10% a day


def setup_per_day(inventory: float, spread_bps: float = 20.0, taker_bps: float = 24.0, fee: float = 0.5) -> float:
    return (inventory * (spread_bps / 2e4 + taker_bps / 1e4) + fee + 0.02) / 7.0


def row(name: str, score: float, inventory: float, net: float, size: float = 30.0, **over) -> dict:
    """A scored route whose P gives ``net`` at its full capacity, its flow
    balanced (no transfers) unless ``net_flow_per_day`` says otherwise."""
    base = {"route_id": f"kucoin:{name}-USDT:bsc:0x{name.lower()}", "symbol": f"{name}-USDT", "base": name,
            "group": f"book:kucoin:{name}-USDT", "tradable": True, "offlist": [], "score": score,
            "inventory": inventory, "net_per_day": net, "size": size, "surviving": 40, "windows": 6,
            "tax_verified": True, "opportunities_per_day": 50.0, "taker_bps": 24.0, "cex_spread_bps": 20.0,
            "withdraw_fee_usd": 0.5, "risk_rate": RISK_RATE, "net_flow_per_day": 0.0, "token_cost_usd": 0.01,
            "usdt_cost_usd": 1.0}
    base.update(over)
    if "P" not in over:
        base["P"] = net + RISK_RATE * inventory + setup_per_day(inventory, base["cex_spread_bps"])
    return base


ROWS = [
    row("WOD", 0.020, 200.0, 4.00),
    row("POP", 0.015, 300.0, 4.50),
    row("ESIM", 0.010, 150.0, 1.50),
    row("DEFI", 0.008, 120.0, 0.96),
    row("GTAI", 0.006, 100.0, 0.60),
    row("XTER", 0.004, 400.0, 1.60),
    row("THIN", 0.030, 100.0, 3.00, surviving=4),
    row("ONEWIN", 0.030, 100.0, 3.00, windows=1),
    row("TAX", 0.030, 100.0, 3.00, tax_verified=False),
    row("OFF", 0.030, 100.0, 3.00, offlist=["KuCoin deposits closed on BEP20"]),
    row("WATCH", 0.050, 100.0, 5.00, tradable=False, tradable_reason="MEXC is watched"),
    row("LOSS", -0.002, 100.0, -0.20),
]


def test_who_can_be_funded():
    params = AllocParams()
    reasons = {r["symbol"]: eligibility(r, params) for r in ROWS}
    assert reasons["WOD-USDT"] == ""
    assert "surviving" in reasons["THIN-USDT"] and "window" in reasons["ONEWIN-USDT"]
    assert "GoPlus" in reasons["TAX-USDT"] and "off the list" in reasons["OFF-USDT"]
    assert reasons["WATCH-USDT"] == "MEXC is watched"


def test_100_dollars_funds_one_route_at_its_smallest():
    plan = allocate(ROWS, 100.0)
    funded = plan.funded
    assert [e.symbol for e in funded] == ["WOD-USDT"]
    wod = funded[0]
    # per token: the larger of 5% ($5) and one $10 trade each way ($20); all tokens at most $30
    assert wod.token_usd == pytest.approx(20.0) and wod.max_trade_usd == pytest.approx(10.0)
    # judged at that size: a third of the profit ($10 trades, not $30), the risk
    # and setup of $20 of tokens; balanced flow pays no transfers
    p = ROWS[0]["P"] / 3
    assert wod.expected_daily_usd == pytest.approx(p - RISK_RATE * 20.0 - setup_per_day(20.0))
    assert plan.token_usd + plan.usdt_wallet_usd + plan.usdt_kucoin_usd + plan.gas_usd + plan.kcs_usd \
        + plan.idle_usd == pytest.approx(100.0)
    pop = next(e for e in plan.routes if e.symbol == "POP-USDT")
    assert not pop.funded and "caps leave" in pop.why


def test_1000_dollars_funds_a_handful():
    plan = allocate(ROWS, 1_000.0)
    names = [e.symbol for e in plan.funded]
    assert names[:2] == ["WOD-USDT", "POP-USDT"] and 3 <= len(names) <= 6
    assert all(e.token_usd <= 50.0 + 1e-9 for e in plan.funded)      # 5% a token
    assert plan.token_usd <= 300.0 + 1e-9                             # 30% in tokens


def test_100000_dollars_is_mostly_left_in_usdt_and_says_why():
    plan = allocate(ROWS, 100_000.0)
    assert {e.symbol for e in plan.funded} == {"WOD-USDT", "POP-USDT", "ESIM-USDT", "DEFI-USDT", "GTAI-USDT",
                                               "XTER-USDT"}
    assert plan.token_usd == pytest.approx(200 + 300 + 150 + 120 + 100 + 400)   # every route at its capacity
    assert plan.idle_usd > 95_000 and "stays in USDT" in plan.note
    assert any("ALLOCATION of $100,000.00" in line for line in plan_lines(plan))


def test_nothing_clears_the_hurdle():
    plan = allocate([row("LOW", 0.001, 100.0, 0.05, P=0.30)], 1_000.0)
    assert plan.funded == [] and plan.idle_usd == 1_000.0 and "nothing is funded" in plan.note
    assert "under the hurdle" in plan.routes[0].why
    assert hurdle(1_000.0, AllocParams()) == pytest.approx(0.1123, abs=1e-4)   # 4.1% APR on $1,000


def test_one_route_per_shared_book_or_pool():
    rows = [row("WOD", 0.02, 200.0, 4.0), row("WOD2", 0.019, 200.0, 3.8, group="book:kucoin:WOD-USDT")]
    plan = allocate(rows, 10_000.0)
    assert [e.symbol for e in plan.funded] == ["WOD-USDT"]
    assert "shares its book or pool" in plan.routes[1].why


def test_a_small_gain_does_not_pay_for_a_move():
    # A is funded; B scores a little better but the caps leave room for one only
    a = row("AAA", 0.0100, 50.0, 0.60, cex_spread_bps=200.0)
    b = row("BBB", 0.0101, 50.0, 0.61, cex_spread_bps=200.0)
    plan = allocate([a, b], 120.0, current={a["route_id"]: 20.0})  # tokens at most $36: one route
    assert [e.symbol for e in plan.funded] == ["AAA-USDT"]
    assert plan.kept and plan.kept[0]["from"] == a["route_id"]
    assert "do not cover twice the cost of moving" in next(e for e in plan.routes if e.symbol == "BBB-USDT").why


def test_a_large_gain_does():
    a = row("AAA", 0.0100, 50.0, 0.20)
    b = row("BBB", 0.0900, 50.0, 4.00)
    plan = allocate([a, b], 120.0, current={a["route_id"]: 20.0})  # tokens at most $36: one route
    assert [e.symbol for e in plan.funded] == ["BBB-USDT"]
    assert plan.switches and plan.switches[0]["to"] == b["route_id"]
    assert plan.switches[0]["gain_3d"] > 2 * plan.switches[0]["cost"]


def test_the_cost_of_moving_counts_both_inventories_and_the_transit():
    a = row("AAA", 0.01, 100.0, 2.4, cex_spread_bps=40.0)
    b = row("BBB", 0.02, 200.0, 4.0, cex_spread_bps=20.0, withdraw_fee_usd=0.7)
    cost = move_cost(a, b, AllocParams())
    expected = 100 * (0.0020 + 0.0024) + 200 * (0.0010 + 0.0024) + 0.7 + 0.02 + 2.4 * 0.5 / 24
    assert cost == pytest.approx(expected)


def test_one_way_flow_needs_a_usdt_batch_the_capital_can_hold():
    """KuCoin takes 1 USDT a withdrawal.  A route buying on chain drains the
    wallet's USDT, which comes back by withdrawal: a few trades' worth would
    pay a dollar every few trades.  The batch is sized as the score sizes it,
    within the capital left and one transfer's cap, and judged at that."""
    one_way = row("WOD", 0.02, 136.0, 0.88, size=34.0, P=3.21, net_flow_per_day=1593.0, risk_rate=0.0025)
    params = AllocParams()
    small = economics(one_way, 20.0, 300.0 - 8.0 - 20.0, params)
    flow = 1593.0 * 10.0 / 34.0
    assert small["flow"] == pytest.approx(flow) and small["usdt_venue"] == "wallet"
    assert small["usdt_batch"] == pytest.approx(272.0)                     # all the capital left
    assert small["T"] == pytest.approx(flow / 10.0 * 0.01 + flow / 272.0 * 1.0)
    assert small["net"] < 0, "at $300 the withdrawal fees eat the trades"
    capped = economics(one_way, 20.0, 5_000.0, AllocParams(max_transfer_usd=100.0))
    assert capped["usdt_batch"] == pytest.approx(100.0), "never more than one transfer"
    big = economics(one_way, 136.0, 5_000.0, params)
    best = math.sqrt(1593.0 * 1.0 / tbill_daily(params))
    assert big["usdt_batch"] == pytest.approx(min(1000.0, best)) and big["net"] > 0
    assert allocate([one_way], 300.0).funded == []
    funded = allocate([one_way], 5_000.0).funded
    assert [e.symbol for e in funded] == ["WOD-USDT"] and funded[0].usdt_venue == "wallet"
    plan = allocate([one_way], 5_000.0)
    assert plan.usdt_wallet_usd == pytest.approx(funded[0].usdt_usd), "the wallet's float is the route's batch"


def test_runs_that_net_out_over_days_still_pay_their_transfers():
    # SUP on 2026-10-03: a net near zero over two days, a run each way
    netted = row("SUP", 0.02, 60.0, 1.0, size=15.0, P=6.31, net_flow_per_day=290.0)
    runs = dict(netted, refill_to_wallet_per_day=1145.0, refill_to_kucoin_per_day=855.0)
    params = AllocParams(max_transfer_usd=100.0)
    assert economics(runs, 20.0, 100.0, params)["flow"] == pytest.approx(2000.0 * 10.0 / 15.0)
    assert economics(runs, 20.0, 100.0, params)["T"] > economics(netted, 20.0, 100.0, params)["T"]
    assert economics(runs, 20.0, 100.0, params)["net"] < 0 < economics(netted, 20.0, 100.0, params)["net"]
    older = dict(netted, net_flow_per_day=-900.0)                       # a row from before the field
    assert economics(older, 20.0, 100.0, params)["flow"] == pytest.approx(900.0 * 10.0 / 15.0)


def test_each_way_pays_its_own_fees_whatever_the_net_says():
    # the review of 7d821ac: runs that cancel leave the net's sign to chance;
    # the row's two costs are its net direction's, as the score writes them
    params = AllocParams(max_transfer_usd=100.0)
    base = row("SUP", 0.02, 60.0, 1.0, size=15.0, P=6.31, withdraw_fee_usd=0.31)
    up = economics(dict(base, net_flow_per_day=0.5, refill_to_wallet_per_day=898.75, refill_to_kucoin_per_day=898.25,
                        token_cost_usd=0.01, usdt_cost_usd=1.0), 20.0, 100.0, params)
    down = economics(dict(base, net_flow_per_day=-0.5, refill_to_wallet_per_day=898.25,
                          refill_to_kucoin_per_day=898.75, token_cost_usd=0.31, usdt_cost_usd=0.01), 20.0, 100.0,
                     params)
    assert up["T"] == pytest.approx(down["T"], rel=0.01) and up["usdt_venue"] == down["usdt_venue"] == "wallet"
    # the runs toward KuCoin bring their tokens back by withdrawal: $0.31 a $10 batch
    toward_kucoin = 1797.0 / 2 * 10.0 / 15.0
    assert up["T"] > toward_kucoin / 10.0 * 0.31
    assert up["net"] < 0, "at $10 trades SUP's runs cost more than it earns"


def test_the_kcs_for_fees_is_a_small_share_of_a_small_account():
    # the owner's $205 on 2026-10-05: a day's fees counted every one of LYN's
    # 400 gaps ($28.26 of KCS); the trader takes only the few that pay
    busy = row("LYN", 0.02, 136.0, 0.88, size=45.0, P=3.21, opportunities_per_day=400.0, taker_bps=20.0)
    rid = busy["route_id"]
    small = allocate([busy], 205.0, AllocParams(max_trade_usd=50.0, min_trade_usd=35.0, max_transfer_usd=100.0),
                     forced=frozenset({rid}))
    assert small.kcs_usd == pytest.approx(0.05 * 205.0)
    large = allocate([busy], 5_000.0, AllocParams(max_trade_usd=50.0, min_trade_usd=35.0), forced=frozenset({rid}))
    assert large.kcs_usd == pytest.approx(400.0 * 35.0 * 20.0 / 1e4), "a day's fees, under the cap"
    assert allocate([busy], 50.0, AllocParams(min_trade_usd=10.0), forced=frozenset({rid})).kcs_usd in (0.0, 5.0)


def test_a_room_too_small_for_two_trades_of_usdt_is_not_funded():
    # tokens may take all the capital here; the first route's tokens and USDT
    # batch leave the second $2.00 of USDT, not two $10 trades
    first, second = row("WOD", 0.02, 200.0, 4.0), row("POP", 0.01, 200.0, 4.0)
    plan = allocate([first, second], 70.0, AllocParams(total_token_share=1.0))
    assert [e.symbol for e in plan.funded] == ["WOD-USDT"]
    assert "cannot hold two $10.00 trades of USDT" in plan.routes[1].why


def test_a_test_route_is_funded_at_its_smallest_whatever_it_expects():
    one_way = row("WOD", 0.02, 136.0, 0.88, size=34.0, P=3.21, net_flow_per_day=1593.0, risk_rate=0.0025,
                  surviving=3, windows=1)
    rid = one_way["route_id"]
    assert allocate([one_way], 300.0).funded == [], "by its score, nothing"
    plan = allocate([one_way], 300.0, AllocParams(max_transfer_usd=100.0), forced=frozenset({rid}))
    (wod,) = plan.funded
    # one $10 trade each way, 5% for the price, and the $0.50 withdrawal fee that places the wallet's half
    assert wod.forced and wod.token_usd == pytest.approx(2 * 10.0 * 1.05 + 0.5) and wod.max_trade_usd == 10.0
    assert wod.expected_daily_usd < 0 and wod.usdt_usd == pytest.approx(100.0)
    assert any("TEST ROUTE" in line for line in plan_lines(plan))
    off = dict(one_way, offlist=["KuCoin withdrawals closed on BEP20"])
    refused = allocate([off], 300.0, forced=frozenset({rid}))
    assert refused.funded == [] and "test route refused: off the list" in refused.routes[0].why
    # a funded route is not switched back in over a test route
    held = row("POP", 0.01, 100.0, 1.0)
    plan = allocate([one_way, held], 120.0, forced=frozenset({rid}), current={held["route_id"]: 20.0})
    assert [e.symbol for e in plan.funded] == ["WOD-USDT"] and plan.switches == [] and plan.kept == []


def test_test_top_follows_the_ranking_with_a_keep_band():
    from arbsim.multi.allocator import test_selection

    rows = [row(f"R{i}", score=0.01 * (10 - i), inventory=100.0, net=-0.5, P=1.0) for i in range(6)]
    rows.append(row("LOSER", 0.5, 100.0, -0.5, P=-0.2))                      # ranked first, lost on paper
    rows.append(row("THIN", 0.4, 100.0, -0.5, P=1.0, surviving=3))           # too little evidence
    ids = {r["symbol"].split("-")[0]: r["route_id"] for r in rows}
    assert test_selection(rows, 3) == [ids["R0"], ids["R1"], ids["R2"]]
    # R3 already held and still within 3 + 2: kept, ahead of the better-scored R0 and R1 would push out
    assert test_selection(rows, 3, {ids["R3"]}) == [ids["R3"], ids["R0"], ids["R1"]]
    # R5 held but ranked sixth, beyond the band: replaced
    assert ids["R5"] not in test_selection(rows, 3, {ids["R5"]})
    # one route per shared book or pool
    twin = row("R0B", 0.095, 100.0, -0.5, P=1.0, group=rows[0]["group"])
    assert test_selection(rows + [twin], 2) == [ids["R0"], ids["R1"]]


def test_three_test_routes_fit_into_200_dollars():
    rows = [row(f"T{i}", score=-0.001 * i, inventory=136.0, net=-1.0, size=34.0, P=3.0,
                net_flow_per_day=900.0, risk_rate=0.01) for i in range(3)]
    plan = allocate(rows, 200.0, AllocParams(max_trade_usd=50.0, max_transfer_usd=100.0),
                    forced=frozenset(r["route_id"] for r in rows))
    assert len(plan.funded) == 3 and all(e.forced and e.token_usd == pytest.approx(21.5) for e in plan.funded)
    assert sum(e.usdt_usd for e in plan.funded) <= 200.0 - 8.0 - 3 * 21.5 + 1e-9, "the USDT shared, not hogged"
    assert plan.token_usd + plan.usdt_wallet_usd + plan.usdt_kucoin_usd + plan.gas_usd + plan.kcs_usd \
        + plan.idle_usd == pytest.approx(200.0)


def test_a_short_account_keeps_a_few_trades_of_usdt_on_both_venues():
    rows = [row(f"T{i}", score=-0.001 * i, inventory=136.0, net=-1.0, size=34.0, P=3.0,
                net_flow_per_day=900.0, risk_rate=0.01) for i in range(3)]
    plan = allocate(rows, 200.0, AllocParams(max_trade_usd=50.0, max_transfer_usd=100.0),
                    forced=frozenset(r["route_id"] for r in rows))
    assert plan.usdt_kucoin_usd == pytest.approx(30.0), "three $10 trades stay on KuCoin"
    assert plan.usdt_wallet_usd > plan.usdt_kucoin_usd
    assert plan.token_usd + plan.usdt_wallet_usd + plan.usdt_kucoin_usd + plan.gas_usd + plan.kcs_usd \
        + plan.idle_usd == pytest.approx(200.0)
