"""The loss analysis (scripts/live_report.py) reads what the cycle journals.

A report that reads field names the code no longer writes would show "n/a"
on the one day it is needed.  So the cycle here is the real ``CycleRunner``
with a journal open, and the report is run on the file it wrote: the parts
it splits the P&L into must add up to what the cycle booked, less what the
cycle was priced at when sent.
"""

from __future__ import annotations

import ast
from decimal import Decimal
from pathlib import Path

import pytest

from arbsim.live import journal
from arbsim.live.cycle import CycleRunner, Direction
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import Fill
from arbsim.live.once import Executable
from scripts import live_report

from .live_fakes import OpenRails, serve_loose_rules
from .test_live_accounting import PRICES, _plan

REPORT = Path(__file__).resolve().parents[1] / "scripts" / "live_report.py"


class _Swap:
    """Spent 50 USDT; the quote said 1,000 tokens and 996 arrived."""

    async def execute(self, plan, notional_usd=None):
        return SwapResult(
            tx_hash="0xabc", sent=True, mined=True, succeeded=True,
            gas_used=100_000, effective_gas_price=10**9,
            simulated_out_raw=1000 * 10**18, delivered_out_raw=996 * 10**18,
        )

    async def decimals(self, chain, token):
        return 18


class _Hedge:
    """Sells what arrived, 996 tokens, for 50.60 USDT and a 0.0506 USDT fee."""

    symbol_rules = staticmethod(serve_loose_rules)

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
        class _Order:
            order_id = "ord-1"
            dry = False

        return _Order()

    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        return Fill.from_status({
            "id": order_id, "isActive": False, "dealSize": "996", "dealFunds": "50.60",
            "fee": "0.0506", "feeCurrency": "USDT",
        })


def _priced(pnl: float) -> dict:
    """The cycle as priced when sent: 1,000 tokens for 50 USDT, sold at 0.051."""
    return Executable(
        direction=Direction.BUY_DEX_SELL_CEX, dex_quote=Decimal("50"), dex_base=Decimal("1000"),
        size=Decimal("1000"), limit=Decimal("0.0508"), cex_filled=Decimal("1000"), cex_quote=Decimal("51.00"),
        cex_fee=Decimal("0.051"), gas_usd=0.06, pnl_usd=pnl,
    ).as_dict()


@pytest.mark.asyncio
async def test_the_report_splits_a_booked_cycle_into_parts_that_add_up(tmp_path):
    path = journal.open_journal(tmp_path, "POP")
    try:
        journal.event("decision", trade=True, direction=Direction.BUY_DEX_SELL_CEX, reason="",
                      executables={Direction.BUY_DEX_SELL_CEX: _priced(0.95)})
        journal.event("market", phase="send", executable=_priced(0.889))
        runner = CycleRunner(trader=_Swap(), cex=_Hedge(), rails=OpenRails())
        outcome = await runner.run(_plan(), "POP-USDT", Direction.BUY_DEX_SELL_CEX,
                                   cex_price=0.051, prices_usd=PRICES)
        journal.event("cycle_outcome", **outcome.as_dict())
    finally:
        journal.close_journal()

    assert outcome.complete
    # -50 spent, +50.60 sold, -0.0506 fee, -0.0001 BNB at $600 of gas
    assert outcome.pnl_usd == pytest.approx(-50 + 50.60 - 0.0506 - 0.06)
    why = live_report.explain(live_report.load(path))
    assert why["realised"] == pytest.approx(outcome.pnl_usd)
    assert why["decision_to_send"] == pytest.approx(0.889 - 0.95)
    parts = why["parts"]
    assert parts["swap"] == pytest.approx(0.0)  # it spent what it was priced to spend
    assert parts["hedge_size"] == pytest.approx((996 - 1000) * 0.051)  # 4 tokens short
    assert parts["hedge_price"] == pytest.approx(50.60 - 996 * 0.051)  # sold below the book at send
    assert parts["fee"] == pytest.approx(0.051 - 0.0506)
    assert parts["gas"] == pytest.approx(0.0)
    assert parts["residual"] == pytest.approx(0.0)
    assert why["unexplained"] == pytest.approx(0.0, abs=1e-9)
    assert sum(parts.values()) == pytest.approx(outcome.pnl_usd - 0.889)


def test_a_buy_hedge_is_split_with_the_signs_of_a_buy():
    rows = [
        {"event": "decision", "direction": Direction.BUY_CEX_SELL_DEX, "executables": {}},
        {"event": "market", "phase": "send", "executable": {
            "dex_quote": "25.5", "cex_quote": "25.0", "cex_fee": "0.025", "cex_filled": "1000",
            "gas_usd": 0.006, "pnl_usd": 0.469}},
        {"event": "cycle_begin", "direction": Direction.BUY_CEX_SELL_DEX},
        {"event": "cycle_fill", "size": "1000", "funds": "25.05"},
        {"event": "cycle_pnl", "booked": True, "pnl_usd": 25.3 - 25.05 - 0.02505 - 0.006, "cex_side": "buy",
         "cex_quote": "USDT", "prices_usd": {"USDT": 1.0}, "dex_usd": 25.3, "cex_usd": -25.05,
         "fee_usd": 0.02505, "gas_usd": 0.006, "residual_usd": 0.0},
    ]
    why = live_report.explain(rows)
    assert why["parts"]["swap"] == pytest.approx(-0.2)  # the pool returned 25.30, not 25.50
    assert why["parts"]["hedge_price"] == pytest.approx(-0.05)  # paid 0.02505, not 0.025
    assert why["parts"]["hedge_size"] == pytest.approx(0.0)
    assert why["unexplained"] == pytest.approx(0.0, abs=1e-9)


def test_the_report_prints_a_journal_without_a_cycle(tmp_path, capsys):
    path = journal.open_journal(tmp_path, "WOD")
    try:
        journal.event("run_start", token="WOD", notional_usd=25.0, code="abc")
        journal.event("decision", trade=False, direction="", reason="no direction clears its costs")
        journal.event("run_end", status=0, stopped="no trade")
    finally:
        journal.close_journal()
    assert live_report.main([str(path)]) == 0
    printed = capsys.readouterr().out
    assert "NO TRADE" in printed and "nothing to attribute" in printed


USDT = "0x55d398326f99059ff775485246999027b3197955"
WOD = "0xb994882a1b9bd98a71dd6ea5f61577c42848b0e8"
V3_SWAP = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"


def _word(value: int) -> str:
    return f"{value % (1 << 256):064x}"


class _ChainLogs:
    """A pool with two swaps in our block: a bot's at index 1, ours at index 5."""

    async def block_number(self, chain):
        return 1_000_010

    async def logs(self, chain, address, from_block, to_block):
        self.asked = (from_block, to_block)

        def swap(index, tx, usdt, wod):
            return {"blockNumber": hex(1_000_000), "transactionIndex": hex(index), "logIndex": hex(index * 3),
                    "transactionHash": tx, "topics": [V3_SWAP], "data": "0x" + _word(usdt) + _word(wod)
                    + _word(0) * 5}

        return [swap(1, "0xbot", 500 * 10**18, -92_000 * 10**18), swap(5, "0xours", 25 * 10**18, -4_600 * 10**18)]

    async def transaction(self, chain, tx_hash):
        return {"from": "0xsearcher" if tx_hash == "0xbot" else "0xwallet", "gasPrice": hex(10**9)}


@pytest.mark.asyncio
async def test_the_swaps_around_ours_are_journalled_and_decoded(tmp_path):
    chain = _ChainLogs()
    path = journal.open_journal(tmp_path, "WOD")
    try:
        journal.event("decision", trade=True, direction=Direction.BUY_DEX_SELL_CEX, reason="",
                      tokens={USDT: {"symbol": "USDT", "decimals": 18}, WOD: {"symbol": "WOD", "decimals": 18}})
        written = await journal.record_neighbours(chain, "bsc", "0xpool", 1_000_000, "0xOURS")
    finally:
        journal.close_journal()
    assert written == 2 and chain.asked == (999_998, 1_000_002)
    printed = "\n".join(live_report.neighbours(live_report.load(path)))
    bot, ours = [line for line in printed.splitlines() if "swap v3" in line]
    assert "tx   1" in bot and "OURS" not in bot and "+500.0000 USDT, -92,000.0000 WOD" in bot and "0xsearcher" in bot
    assert "tx   5" in ours and "OURS" in ours and "+25.0000 USDT, -4,600.0000 WOD" in ours


@pytest.mark.asyncio
async def test_a_failed_log_read_is_journalled_not_raised(tmp_path):
    class _Down:
        async def block_number(self, chain):
            raise ConnectionError("no route")

    path = journal.open_journal(tmp_path, "WOD")
    try:
        assert await journal.record_neighbours(_Down(), "bsc", "0xpool", 5, "0xours") == 0
    finally:
        journal.close_journal()
    assert "no route" in "\n".join(live_report.neighbours(live_report.load(path)))


def test_a_v2_swap_is_read_as_in_minus_out():
    data = "0x" + _word(0) + _word(25 * 10**18) + _word(4_600 * 10**18) + _word(0)
    assert live_report.pool_flow("swap v2", data) == (-4_600 * 10**18, 25 * 10**18)


class _Swap3700:
    """Spent 20 USDT; the quote said 3,700 WOD and 3,695 arrived."""

    async def execute(self, plan, notional_usd=None):
        return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True, gas_used=100_000,
                          effective_gas_price=10**9, block_number=9, simulated_out_raw=3_700 * 10**18,
                          delivered_out_raw=3_695 * 10**18)

    async def decimals(self, chain, token):
        return 18


class _Hedge3695(_Hedge):
    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        return Fill.from_status({"id": order_id, "isActive": False, "dealSize": "3695", "dealFunds": "20.13",
                                 "fee": "0.06039", "feeCurrency": "USDT"})


@pytest.mark.asyncio
async def test_a_session_journal_is_cut_into_its_cycles(tmp_path, monkeypatch, capsys):
    from arbsim.live import runner
    from arbsim.live.runner import LiveLoop, Settings

    from .test_evm_trade import TEST_ADDRESS
    from .test_live_runner import _Clock, _condition, _opportunity, _setup, _Venues

    async def always_trade(*args, **kwargs):
        return _condition(), _opportunity()

    monkeypatch.setattr(runner, "price_opportunity", always_trade)
    monkeypatch.setattr(runner, "reconcile", lambda *a, **k: ([], "as reported"))
    rails, clock = OpenRails(), _Clock()
    path = journal.open_journal(tmp_path / "journal", "WOD_run")
    try:
        journal.event("run_start", token="WOD", notional_usd=20.0)
        loop = LiveLoop(
            setup=_setup(), settings=Settings(notional=20.0, max_cycles=2, interval_s=1.0, cooldown_s=1.0,
                                              observe_s=0.0, heartbeat_s=1e9, refresh_s=1e9),
            config=None, venues=_Venues(), cycle_runner=CycleRunner(trader=_Swap3700(), cex=_Hedge3695(), rails=rails),
            rails=rails, armed=True, wallet_address=TEST_ADDRESS, live_dir=tmp_path, clock=clock, sleep=clock.sleep,
            out=lambda line: None,
        )
        summary = await loop.run()
    finally:
        journal.close_journal()
    booked = -20 + 20.13 - 0.06039 - 0.06
    assert summary.complete == 2 and summary.pnl_usd == pytest.approx(2 * booked)
    rows = live_report.load(path)
    slices = live_report.cycles(rows)
    assert len(slices) == 2
    for piece in slices:
        why = live_report.explain(piece)
        assert why["realised"] == pytest.approx(booked)
        assert why["unexplained"] == pytest.approx(0.0, abs=1e-9)
        assert why["parts"]["hedge_size"] == pytest.approx((3695 - 3700) * (20.165 / 3700))
    lines = "\n".join(live_report.session(rows, slices))
    assert "2 cycles, 2 sent, 2 complete" in lines
    assert live_report.main([str(path)]) == 0
    assert "CYCLE 2 of 2" in capsys.readouterr().out


def test_the_report_only_reads():
    """It imports the standard library alone: no trader, no network, no key."""
    tree = ast.parse(REPORT.read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported <= {"__future__", "argparse", "json", "sys", "pathlib"}, imported
