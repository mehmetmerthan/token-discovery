"""Report reconciliation: gross = sum of trades, net = gross - transfers.

1. A short offline engine run (synthetic_run.py, stub venues, rotations on)
   written through the engine's own ``write_outputs``.
2. The existing run outputs, read-only: audit3/engine_full (current build)
   and runs/real1 (pre-fix build, whose report called gross "net").
3. Leg-level consistency of every booked trade in both runs' trades.jsonl:
   the cash legs sum to the profit, a token bought on one venue is the
   quantity sold on the other, a triangular cycle buys back exactly the
   bridge it spent (Eq. 40-43), and every exchange leg's fee rate is the
   route's published class fee x 0.8.
"""

from __future__ import annotations

import csv
import json
import math
import os
import re
from collections import defaultdict

import pytest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
OUT = os.path.join(os.path.dirname(__file__), "outputs")


# -- 1. synthetic run ------------------------------------------------------


@pytest.fixture(scope="module")
def synthetic():
    from . import synthetic_run

    engine, result, summary, cfg = synthetic_run.run(duration=4.0, write=True)
    return engine, result, summary, cfg


def test_synthetic_run_trades_and_rotates(synthetic):
    engine, result, summary, cfg = synthetic
    assert len(result.trades) >= 6
    assert sum(b.stats.rotations for b in engine.bots.values()) >= 4
    assert sum(b.ledger.withdrawal_count for b in engine.bots.values()) >= 1


def test_synthetic_gross_net_transfers(synthetic):
    engine, result, summary, cfg = synthetic
    gross = sum(t.profit_usd for t in result.trades)
    assert summary.total_gross_profit_usd == pytest.approx(gross, abs=1e-9)
    travel = 0.0
    for bot in engine.bots.values():
        n_trades = len(bot.trades)
        deposits = bot.stats.rotations - bot.ledger.withdrawal_count
        # Independent: gas is one swap per trade plus one transfer per deposit.
        assert bot.ledger.gas_usd == pytest.approx(bot.route.gas_usd * (n_trades + deposits))
        route_travel = bot.ledger.withdrawal_usd + deposits * bot.route.gas_usd
        assert bot.stats.travel_cost_usd == pytest.approx(route_travel)
        travel += route_travel
        route_gross = sum(t.profit_usd for t in bot.trades)
        assert bot.realised_profit_usd == pytest.approx(route_gross - route_travel)
    assert summary.total_travel_cost_usd == pytest.approx(travel)
    assert summary.total_profit_usd == pytest.approx(gross - travel)


def test_synthetic_inventory_is_capital_plus_gross_less_withdrawals(synthetic):
    """Buckets change only by trade profit and withdrawal fees; deposit gas is
    paid in the native coin, which the buckets do not hold."""
    engine, result, summary, cfg = synthetic
    for bot in engine.bots.values():
        gross = sum(t.profit_usd for t in bot.trades)
        expected = cfg.capital.total_usd + gross - bot.ledger.withdrawal_usd
        assert bot.inventory.total_usd == pytest.approx(expected, abs=1e-6)


def test_synthetic_written_files_agree(synthetic):
    engine, result, summary, cfg = synthetic
    d = os.path.join(OUT, "synthetic_run")
    report = json.load(open(os.path.join(d, "report.json"), encoding="utf-8"))
    rows = list(csv.DictReader(open(os.path.join(d, "trades.csv"), encoding="utf-8")))
    _check_files(report, rows, open(os.path.join(d, "report.txt"), encoding="utf-8").read())
    assert report["gross_profit_usd"] == pytest.approx(summary.total_gross_profit_usd, abs=1e-4)


def test_synthetic_trade_legs_sum_to_profit(synthetic):
    engine, result, summary, cfg = synthetic
    for t in result.trades:
        _check_legs(t.as_dict())


# -- 2. existing outputs (read-only) -----------------------------------------


def _check_files(report: dict, trade_rows: list[dict], text: str) -> None:
    gross_csv = sum(float(r["profit_usd"]) for r in trade_rows)
    assert report["gross_profit_usd"] == pytest.approx(gross_csv, abs=1e-3)
    assert report["net_profit_usd"] == pytest.approx(
        report["gross_profit_usd"] - report["travel_cost_usd"], abs=1e-3)
    assert report["total_profit_usd"] == report["net_profit_usd"]
    assert report["total_trades"] == len(trade_rows)
    routes = [rt for t in report["tokens"] for rt in t["all_routes"]]
    by_route = defaultdict(float)
    for r in trade_rows:
        by_route[r["route_id"]] += float(r["profit_usd"])
    travel = 0.0
    for rt in routes:
        assert rt["gross_profit_usd"] == pytest.approx(by_route.get(rt["route_id"], 0.0), abs=1e-3)
        assert rt["net_profit_usd"] == pytest.approx(
            rt["gross_profit_usd"] - rt["travel_cost_usd"], abs=1e-3)
        travel += rt["travel_cost_usd"]
    assert report["travel_cost_usd"] == pytest.approx(travel, abs=1e-3)
    for t in report["tokens"]:
        assert t["gross_profit_usd"] == pytest.approx(
            sum(r["gross_profit_usd"] for r in t["all_routes"]), abs=1e-3)
        assert t["net_profit_usd"] == pytest.approx(
            t["gross_profit_usd"] - t["travel_cost_usd"], abs=1e-3)
    # The printed headline says the same thing, to the cent.
    def printed(label):
        m = re.search(label + r"\s+(-?)\$(-?[\d,]+\.\d\d)", text)
        assert m, label
        return float(m.group(2).replace(",", "")) * (-1 if m.group(1) else 1)
    assert printed(r"trade profit \(gross\)") == pytest.approx(report["gross_profit_usd"], abs=0.006)
    assert printed(r"inventory transfers") == pytest.approx(-report["travel_cost_usd"], abs=0.006) \
        or printed(r"inventory transfers") == pytest.approx(report["travel_cost_usd"], abs=0.006)
    assert printed(r"simulated net profit") == pytest.approx(report["net_profit_usd"], abs=0.006)


def _run_dir(*parts):
    path = os.path.join(ROOT, *parts)
    if not os.path.exists(os.path.join(path, "report.json")):
        pytest.skip(f"{path} not present")
    return path


def test_engine_full_reconciles():
    d = _run_dir("audit3", "engine_full")
    report = json.load(open(os.path.join(d, "report.json"), encoding="utf-8"))
    rows = list(csv.DictReader(open(os.path.join(d, "trades.csv"), encoding="utf-8")))
    _check_files(report, rows, open(os.path.join(d, "report.txt"), encoding="utf-8").read())
    assert report["gross_profit_usd"] == pytest.approx(-161.92, abs=0.005)
    assert report["travel_cost_usd"] == pytest.approx(35.26, abs=0.005)
    assert report["net_profit_usd"] == pytest.approx(-197.18, abs=0.005)


def test_real1_prefix_report_booked_gross_as_net():
    """runs/real1 was written by the pre-fix build: its only total is gross."""
    d = _run_dir("runs", "real1")
    report = json.load(open(os.path.join(d, "report.json"), encoding="utf-8"))
    rows = list(csv.DictReader(open(os.path.join(d, "trades.csv"), encoding="utf-8")))
    gross = sum(float(r["profit_usd"]) for r in rows)
    assert "gross_profit_usd" not in report
    assert report["total_profit_usd"] == pytest.approx(gross, abs=1e-3)
    routes = [rt for t in report["tokens"] for rt in t["all_routes"]]
    travel = sum(rt["travel_cost_usd"] for rt in routes)
    assert gross == pytest.approx(69.68, abs=0.005)
    assert travel == pytest.approx(39.76, abs=0.005)
    assert gross - travel == pytest.approx(29.92, abs=0.01)


# -- 3. leg-level consistency of real booked trades --------------------------


def _check_legs(trade: dict, route_fee: dict | None = None, problems: list | None = None):
    legs = trade["legs"]
    usd_in = sum(l.get("usd_in", 0.0) for l in legs)
    usd_out = sum(l.get("usd_out", 0.0) for l in legs)
    drift = sum(l.get("usd", 0.0) for l in legs if l.get("leg") == "execution drift")
    got = usd_in - usd_out + drift
    msgs = []
    if not math.isclose(got, trade["profit_usd"], abs_tol=2e-6):
        msgs.append(f"legs sum {got} != profit {trade['profit_usd']}")
    names = [l.get("leg") for l in legs]
    tri = trade["strategy"] == "triangular"
    side = trade["side"]
    cex = {l["leg"]: l for l in legs if l.get("leg", "").startswith("cex_")}
    dex = [l for l in legs if l.get("leg", "").startswith("dex_")]
    if side == "buy_dex_sell_cex":
        need = ["cex_market_sell_token"] + (["cex_market_buy_bridge"] if tri else [])
        tok_dex = next(l["token_out"] for l in dex if "token_out" in l)
        tok_cex = cex["cex_market_sell_token"]["token_in"]
    else:
        need = ["cex_market_buy_token"] + (["cex_market_sell_bridge"] if tri else [])
        tok_cex = cex["cex_market_buy_token"]["token_out"]
        tok_dex = next(l["token_in"] for l in dex if "token_in" in l)
    for n in need:
        if n not in cex:
            msgs.append(f"missing leg {n} in {names}")
    if not math.isclose(tok_dex, tok_cex, rel_tol=1e-12):
        msgs.append(f"token qty dex {tok_dex} != cex {tok_cex}")
    if tri and side == "buy_dex_sell_cex" and "cex_market_buy_bridge" in cex:
        spent = next(l["bridge_in"] for l in dex if "bridge_in" in l)
        bought = cex["cex_market_buy_bridge"]["bridge_out"]
        if not math.isclose(spent, bought, rel_tol=1e-12):
            msgs.append(f"bridge spent {spent} != bought back {bought}")
    if tri and side == "buy_cex_sell_dex" and "cex_market_sell_bridge" in cex:
        got_b = next(l["bridge_out"] for l in dex if "bridge_out" in l)
        sold = cex["cex_market_sell_bridge"]["bridge_in"]
        if not math.isclose(got_b, sold, rel_tol=1e-12):
            msgs.append(f"bridge received {got_b} != sold {sold}")
    if route_fee is not None:
        for name, l in cex.items():
            fee = l.get("fee_usd")
            if fee is None:
                continue
            gross = l["usd_in"] + fee if "usd_in" in l else l["usd_out"] - fee
            rate_bps = fee / gross * 1e4
            key = "bridge" if "bridge" in name else "token"
            want = route_fee[key] * 0.8
            if not math.isclose(rate_bps, want, rel_tol=1e-6, abs_tol=1e-6):
                msgs.append(f"{name} fee {rate_bps:.4f} bps != class fee x0.8 {want:.4f}")
    if problems is None:
        assert not msgs, msgs
    else:
        problems.extend((trade["route_id"], m) for m in msgs)
    return msgs


def _route_fees(run_dir: str) -> dict:
    report = json.load(open(os.path.join(run_dir, "report.json"), encoding="utf-8"))
    fees = {}
    for t in report["tokens"]:
        for rt in t["all_routes"]:
            fees[rt["route_id"]] = {"token": rt["cex_taker_fee_bps"],
                                    "bridge": rt.get("bridge_taker_fee_bps") or 0.0}
    return fees


@pytest.mark.parametrize("parts", [("runs", "real1"), ("audit3", "engine_full")])
def test_booked_trades_are_internally_consistent(parts):
    d = _run_dir(*parts)
    path = os.path.join(d, "trades.jsonl")
    if not os.path.exists(path):
        pytest.skip("no trades.jsonl")
    fees = _route_fees(d)
    problems: list = []
    fee_problems: list = []
    n = 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            trade = json.loads(line)
            if trade.get("style") != "taker":
                continue
            n += 1
            _check_legs(trade, None, problems)
            _check_legs(trade, fees.get(trade["route_id"]), fee_problems)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, f"legs_{parts[-1]}.json"), "w", encoding="utf-8") as f:
        json.dump({"trades": n, "structural_problems": problems,
                   "fee_rate_mismatches_vs_end_of_run_route_fee": fee_problems}, f, indent=1)
    assert n > 0
    assert not problems, problems[:5]
