"""The ranking checked out of sample: decided on earlier days, judged on the next."""

from __future__ import annotations

import pytest

from arbsim.multi.allocator import AllocParams
from arbsim.multi.score import DAY_S, ScoreParams
from arbsim.multi.store import Store
from arbsim.multi.validate import as_of, at_cap, check_all, day_start, days_with_evidence, judged, spearman
from scripts import multi_validate
from tests.test_multi_score import BUY_CEX, BUY_DEX, spec

DAY1 = day_start("2026-10-05")
DAY2 = DAY1 + DAY_S


def trade(rid, t, delivered, notional=30.0, direction=BUY_DEX):
    return {"route_id": rid, "source": "scanner", "t": t, "direction": direction, "notional": notional,
            "decided": delivered, "delivered": delivered, "robust": None, "reverted": False, "exposed": False,
            "residual_usd": 0.0, "detail": {}}


def watched(rid, start, seconds=DAY_S):
    return (rid, "scanner", start, start + seconds, seconds, {"depth_bid_usd": 80.0, "depth_ask_usd": 80.0})


def store_with_two_days(tmp_path):
    """GOOD pays both days; FADE pays on day 1 only and loses on day 2."""
    store = Store(tmp_path / "s.db")
    store.upsert_routes([spec(route_id="good", symbol="GOOD-USDT", base="GOOD"),
                         spec(route_id="fade", symbol="FADE-USDT", base="FADE")])
    rows = []
    for rid, day1, day2 in (("good", 0.30, 0.30), ("fade", 0.20, -0.25)):
        for h in range(0, 24, 2):     # every other hour, both directions: two-way flow
            direction = BUY_DEX if h % 4 else BUY_CEX
            rows.append(trade(rid, DAY1 + h * 3600 + 60, day1, direction=direction))
            rows.append(trade(rid, DAY2 + h * 3600 + 60, day2, direction=direction))
    store.add_paper_trades(rows)
    store.add_observations([watched("good", DAY1), watched("fade", DAY1), watched("good", DAY2),
                            watched("fade", DAY2)])
    return store


def test_the_list_is_scored_from_the_evidence_before_the_morning_only(tmp_path):
    store = store_with_two_days(tmp_path)
    assert days_with_evidence(store) == ["2026-10-05", "2026-10-06"]
    rows = {r["route_id"]: r for r in as_of(store, DAY2, ScoreParams(), {})}
    assert rows["good"]["P"] > 0 and rows["fade"]["P"] > 0, "day 2's losses are not known that morning"
    day2 = judged(store, DAY2, DAY2 + DAY_S)
    assert day2["fade"]["delivered"] == pytest.approx(12 * -0.25) and day2["good"]["hours"] == pytest.approx(24.0)
    store.close()


def test_each_day_is_judged_on_what_the_morning_decided(tmp_path):
    store = store_with_two_days(tmp_path)
    (check,) = check_all(store, 100_000.0, ScoreParams(), AllocParams(max_trade_usd=50.0), volatility={})
    assert check.day == "2026-10-06" and check.decided_on == ["2026-10-05"]
    # that morning FADE's day-1 profit does not cover its risk charge: only GOOD is funded
    assert [f["symbol"] for f in check.funded] == ["GOOD-USDT"]
    assert check.funded_delivered == pytest.approx(12 * 0.30)
    assert check.tradable_delivered == pytest.approx(12 * 0.30 + 12 * -0.25) and check.tradable_traded == 2
    assert check.top[0]["symbol"] == "GOOD-USDT", "the better morning score first"
    store.close()


def test_a_paper_trade_above_the_funded_size_counts_in_proportion():
    assert at_cap([trade("r", 0, 0.60, notional=60.0), trade("r", 0, 0.10, notional=10.0)], 30.0) == \
        pytest.approx(0.30 + 0.10)


def test_spearman():
    assert spearman([1, 2, 3, 4], [10, 20, 30, 40]) == pytest.approx(1.0)
    assert spearman([1, 2, 3, 4], [40, 30, 20, 10]) == pytest.approx(-1.0)
    assert spearman([1, 2], [1, 2]) is None
    assert spearman([1, 1, 1], [1, 2, 3]) is None


def test_the_report(tmp_path, capsys):
    store = store_with_two_days(tmp_path)
    store.close()
    assert multi_validate.main(["--db", str(tmp_path / "s.db"), "--capital", "100000"]) == 0
    out = capsys.readouterr().out
    assert "2026-10-06  (decided on 2026-10-05)" in out and "SUMMARY over 1 judged period(s)" in out


def test_six_hour_windows_judge_four_times_a_day(tmp_path):
    store = store_with_two_days(tmp_path)
    checks = check_all(store, 100_000.0, ScoreParams(), AllocParams(max_trade_usd=50.0), volatility={}, hours=6.0)
    # the two watched days are eight windows, each judged on the ones before it
    assert len(checks) == 7
    assert checks[0].day == "2026-10-05 06:00-12:00 UTC"
    assert checks[0].decided_on == ["2026-10-05 00:00-06:00 UTC"]
    assert checks[-1].day.startswith("2026-10-06 18:00") and len(checks[-1].decided_on) == 7
