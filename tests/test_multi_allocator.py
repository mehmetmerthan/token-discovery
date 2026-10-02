"""Step 4, the allocator: the plan's worked examples and its switching rule."""

from __future__ import annotations

import pytest

from arbsim.multi.allocator import AllocParams, allocate, eligibility, hurdle, move_cost, plan_lines


def row(name: str, score: float, inventory: float, net: float, size: float = 30.0, **over) -> dict:
    base = {"route_id": f"kucoin:{name}-USDT:bsc:0x{name.lower()}", "symbol": f"{name}-USDT", "base": name,
            "group": f"book:kucoin:{name}-USDT", "tradable": True, "offlist": [], "score": score,
            "inventory": inventory, "net_per_day": net, "size": size, "surviving": 40, "windows": 6,
            "tax_verified": True, "opportunities_per_day": 50.0, "taker_bps": 24.0, "cex_spread_bps": 20.0,
            "withdraw_fee_usd": 0.5}
    base.update(over)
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
    assert wod.expected_daily_usd == pytest.approx(4.00 * 20.0 / 200.0)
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
    plan = allocate([row("LOW", 0.001, 100.0, 0.05)], 1_000.0)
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
