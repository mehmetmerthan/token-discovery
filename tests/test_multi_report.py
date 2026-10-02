"""Step 7, reporting: the multi-route report and live_report on a multi-route journal."""

from __future__ import annotations

import json

import pytest

from scripts import live_report, multi_report
from scripts.multi_report import Session, money_of, per_route

RID = "kucoin:WOD-USDT:bsc:0xcf39e58ed4decc9ef7bdb2f9335602dc22be99b4"
T0 = 1_790_000_000.0
MARKS0 = {"USDT": 1.0, "WOD": 0.00560, "BNB": 770.0, "KCS": 7.40}
MARKS1 = {"USDT": 1.0, "WOD": 0.00550, "BNB": 760.0, "KCS": 7.50}


def snap(t, holdings, marks):
    value = sum(holdings[a] * marks[a] for a in holdings)
    return {"event": "portfolio", "t": t, "holdings": {a: str(q) for a, q in holdings.items()}, "marks": marks,
            "value_usd": value, "transit": {}}


def session_rows(armed=True) -> list[dict]:
    start = {"USDT": 280.0, "WOD": 3600.0, "BNB": 0.004, "KCS": 0.6}
    # an hour later: the cycles made 5 cents and the fee was a cent cheaper in
    # KCS; a $1.00 withdrawal fee came off the USDT; a deposit and an approval
    # each burnt gas; WOD and BNB fell, KCS rose
    end = {"USDT": 280.0 + 0.05 + 0.01 - 1.00, "WOD": 3600.0, "BNB": 0.004 - 0.000005 - 0.0000046, "KCS": 0.6}
    return [
        {"event": "multi_run_start", "t": T0, "capital": 300.0, "code": "test"},
        {"event": "arming", "t": T0 + 1, "is_armed": armed, "problems": []},
        {"event": "multi_start", "t": T0 + 2, "armed": armed},
        {"event": "allocation", "t": T0 + 2, "capital": 300.0, "token_usd": 20.0, "idle_usd": 212.0,
         "funded": {RID: {"route_id": RID}}, "note": ""},
        snap(T0 + 3, start, MARKS0),
        {"event": "decision", "t": T0 + 100, "trade": True, "direction": "buy_dex_sell_cex", "route": RID},
        {"event": "cycle_begin", "t": T0 + 101, "direction": "buy_dex_sell_cex", "route": RID},
        {"event": "tx_outcome", "t": T0 + 102, "label": "swap", "mined": True, "gas_used": 120000,
         "effective_gas_price": 50_000_000, "route": RID},
        {"event": "cycle_outcome", "t": T0 + 103, "route": RID, "dex_tx": "0xabc", "complete": True,
         "exposed": False, "pnl_usd": 0.05},
        {"event": "fee_as_paid", "t": T0 + 104, "route": RID, "correction_usd": 0.01},
        {"event": "transfer", "t": T0 + 200, "id": "a" * 32, "kind": "withdraw", "currency": "USDT",
         "amount": "30", "usd": 30.0, "status": "sent", "fee": "1", "purpose": "float"},
        {"event": "transfer", "t": T0 + 900, "id": "a" * 32, "kind": "withdraw", "currency": "USDT",
         "amount": "30", "usd": 30.0, "status": "credited", "fee": "1", "purpose": "float"},
        {"event": "transfer", "t": T0 + 950, "id": "b" * 32, "kind": "deposit", "currency": "WOD",
         "amount": "1000", "usd": 5.6, "status": "rehearsed", "fee": ""},
        {"event": "transfer", "t": T0 + 960, "id": "c" * 32, "kind": "withdraw", "currency": "WOD",
         "amount": "1000", "usd": 5.6, "status": "failed", "fee": "50"},
        {"event": "tx_outcome", "t": T0 + 1000, "label": "deposit", "mined": True, "gas_used": 50000,
         "effective_gas_price": 100_000_000},
        {"event": "tx_outcome", "t": T0 + 1100, "label": "approve", "mined": True, "gas_used": 46000,
         "effective_gas_price": 100_000_000},
        snap(T0 + 3603, end, MARKS1),
        {"event": "multi_end", "t": T0 + 3604, "cycles": 1, "sent": 1, "complete": 1, "exposed": 0, "refused": 0,
         "unfunded": 0, "allocations": 1, "orders": 0, "transfers": 1, "pnl_usd": 0.05,
         "fee_correction_usd": 0.01, "stopped": "the session's time is up (--hours)",
         "by_route": {RID: {"cycles": 1, "pnl_usd": 0.05, "fee_correction_usd": 0.01}}},
    ]


def write(tmp_path, name, rows):
    path = tmp_path / name
    path.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return path


def test_the_parts_add_up_to_the_change_in_value(tmp_path):
    rows = session_rows()
    s = multi_report.session_of(tmp_path / "x.jsonl", rows)
    assert isinstance(s, Session) and s.armed and s.capital == 300.0
    m = money_of([s])
    assert m.change == pytest.approx(sum(m.price.values()) + m.trading, abs=1e-9)
    assert m.booked == pytest.approx(0.05) and m.correction == pytest.approx(0.01)
    assert m.transfer_fees == {"USDT": pytest.approx(1.0)}, "only the withdrawal that left: rehearsed and failed do not count"
    assert m.transfer_count == {"withdraw": 1}
    assert m.price["WOD"] == pytest.approx(3600 * (0.00550 - 0.00560))
    # gas at the last BNB mark: the deposit's with the transfers, the approval's apart, the swap's in the cycle
    assert m.gas["deposit"] == pytest.approx(50000 * 1e8 / 1e18 * 760.0)
    assert m.operations_gas == pytest.approx(46000 * 1e8 / 1e18 * 760.0)
    assert "swap" not in m.gas
    # the holdings changed by exactly the parts named, so nothing is left over
    assert m.other == pytest.approx(0.0, abs=1e-3)
    rows_out = per_route(m)
    assert sum(r[-1] for r in rows_out) == pytest.approx(m.change, abs=1e-9)
    wod = rows_out[0]
    assert wod[0].startswith("WOD-USDT 0xcf39e58e") and wod[1:4] == [1, 1, 0]
    assert wod[5] == pytest.approx(0.06) and wod[6] == pytest.approx(m.price["WOD"])


def test_capital_and_idle_are_weighted_by_time(tmp_path):
    rows = session_rows()
    rows.insert(-2, {"event": "allocation", "t": T0 + 1802, "capital": 300.0, "token_usd": 0.0, "idle_usd": 300.0,
                     "funded": {}, "note": "nothing clears its hurdle"})
    m = money_of([multi_report.session_of(tmp_path / "x.jsonl", rows)])
    hours = m.hours
    assert m.idle_hours / hours == pytest.approx((212.0 + 300.0) / 2, rel=0.01)
    assert m.deployed_hours / hours == pytest.approx((88.0 + 0.0) / 2, rel=0.01)


def test_dry_runs_are_reported_apart_and_never_added(tmp_path, capsys):
    armed = write(tmp_path, "20261003T080000Z_MULTI_run.jsonl", session_rows(armed=True))
    dry = write(tmp_path, "20261003T100000Z_MULTI_run.jsonl", session_rows(armed=False))
    assert multi_report.main([str(armed), str(dry)]) == 0
    out = capsys.readouterr().out
    assert "1 armed session(s)" in out and "1 DRY-RUN" in out
    assert out.count("arbitrage booked by the cycles") == 2, "each set has its own money"
    assert "T-bills: 4.1% a year" in out


def test_an_uncertain_transfer_is_shown(tmp_path):
    rows = session_rows()
    rows.insert(-2, {"event": "transfer", "t": T0 + 1500, "id": "d" * 32, "kind": "withdraw", "currency": "WOD",
                     "amount": "500", "usd": 2.8, "status": "uncertain", "fee": "", "reason": "no answer"})
    s = multi_report.session_of(tmp_path / "x.jsonl", rows)
    m = money_of([s])
    assert [t["id"] for t in m.unknown_transfers] == ["d" * 32]
    assert any("UNCERTAIN TRANSFER" in line for line in multi_report.lines(m, [s], True))


def test_live_report_reads_a_multi_route_journal(tmp_path, capsys):
    path = write(tmp_path, "20261003T080000Z_MULTI_run.jsonl", session_rows())
    assert live_report.main([str(path)]) == 0
    out = capsys.readouterr().out
    assert "multi-route  capital $300.00" in out
    assert "1 cycles, 1 sent, 1 complete, 0 exposed" in out
    assert "realised P&L $0.0500 as booked, $0.0600 with the fees as paid" in out
    assert f"CYCLE 1 of 1  --  {RID}" in out
    assert "transfer aaaaaaaa: withdraw 30 USDT ($30.00, float): credited, fee 1" in out
