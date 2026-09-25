"""Inventory, transfer and checkpoint mechanics, asserted as they *should* be.

A failing test here is a finding; the docstring of each says what the code
does instead.  Run with
  ./venv/Scripts/python.exe -m pytest -q -o addopts="" -p no:cacheprovider audit2/review/inventory-report-fees/
"""
import asyncio
import sys
from dataclasses import replace

import pytest

sys.path.insert(0, "C:/Projects/Finance/token-discovery")
sys.path.insert(0, "C:/Projects/Finance/token-discovery/tests")

from arbsim.config import Config  # noqa: E402
from arbsim.core.costs import CostLedger  # noqa: E402
from arbsim.core.models import ChainToken, Strategy  # noqa: E402
from arbsim.exchanges.kucoin import KuCoinClient  # noqa: E402
from arbsim.sim.bot import RouteBot  # noqa: E402
from arbsim.sim.checkpoint import Checkpointer  # noqa: E402
from arbsim.sim.portfolio import Inventory, rotate  # noqa: E402
from factories import make_route  # noqa: E402


def _config():
    return Config()


def _route(gas_usd=2.5, quote_token=True):
    route = make_route(gas_usd=gas_usd)
    if quote_token:
        route.quote_chain_token = ChainToken(
            symbol="USDT", chain_id=route.pool.chain_id, address="0xusdt",
            withdrawal_fee=1.0, withdrawal_min=10.0,
        )
    return route


def test_deposit_gas_is_taken_from_a_bucket():
    """A deposit to the exchange pays one on-chain transfer's gas.

    ``rotate`` books the gas on the ledger (and ``_rebalance`` subtracts it
    from ``realised_profit_usd``), but no bucket pays it: ``arriving`` equals
    ``amount_usd`` and the source loses exactly ``amount_usd``. Inventory
    therefore stays ``capital + net profit + deposit gas``: runs/real1 paid
    $10.60 of deposit gas over 40 deposits that its buckets never lost.
    """
    route = _route(gas_usd=2.5)
    inv = Inventory(cex_settlement_usd=100.0, dex_quote_usd=400.0)
    ledger = CostLedger()
    before = inv.total_usd
    outcome = rotate(route, inv, "dex_quote_usd", "cex_settlement_usd", 250.0,
                     _config(), ledger, 1.0, now=None)
    assert outcome.ok and outcome.cost_usd == 2.5 and ledger.gas_usd == 2.5
    assert inv.total_usd == pytest.approx(before - 2.5), (
        f"inventory total {inv.total_usd} unchanged by the $2.50 gas the deposit paid"
    )


def test_withdrawal_charges_the_percentage_fee_rate_too():
    """KuCoin's per-chain withdrawal fee is ``withdrawalMinFee`` plus
    ``withdrawFeeRate`` x amount where the rate is non-zero (USDT on ERC20:
    5.5 USDT + 0.2%, read live on 2026-09-25). ``fetch_currencies`` never
    reads ``withdrawFeeRate``, so ``ChainToken`` has no field for it and a
    $250 USDT withdrawal on Ethereum is charged $5.50 where the venue takes
    $6.00.  No such withdrawal happened in runs/real1 or audit2/engine_run,
    so the effect on those runs is $0."""
    class StubHttp:
        async def get_json(self, url, use_cache=True, **kw):
            return {"data": [{
                "currency": "USDT", "fullName": "Tether",
                "chains": [{"chainId": "eth", "contractAddress": "0xdac1",
                            "withdrawalMinFee": "5.5", "withdrawFeeRate": "0.002",
                            "withdrawalMinSize": "1",
                            "isWithdrawEnabled": True, "isDepositEnabled": True}],
            }]}

    currencies = asyncio.run(KuCoinClient(StubHttp()).fetch_currencies())
    token = currencies["USDT"].tokens["eth"]
    route = make_route(gas_usd=0.05)
    route.quote_chain_token = token
    inv = Inventory(cex_settlement_usd=400.0)
    outcome = rotate(route, inv, "cex_settlement_usd", "dex_quote_usd", 250.0,
                     _config(), CostLedger(), 1.0, now=None, preview=True)
    assert outcome.ok
    assert outcome.cost_usd == pytest.approx(5.5 + 0.002 * 250.0), (
        f"charged ${outcome.cost_usd:.2f}; KuCoin publishes 5.5 + 0.2% = $6.00"
    )


def test_bid_profit_lands_where_the_sale_settles():
    """A bid buys at the exchange and sells on chain: the proceeds, profit
    included, arrive in the on-chain quote bucket.  ``_settle`` credits the
    profit to ``cex_settlement_usd`` instead, for every side and topology.
    Sizing-only effect (the total is right); listed for completeness."""
    bot = RouteBot(_route(), _config())
    inv = bot.inventory
    start = replace(inv)
    bot._spend_inventory(bid=True, notional=100.0)
    inv.cex_settlement_usd = max(0.0, inv.cex_settlement_usd + 0.40)  # what _settle does
    assert inv.dex_quote_usd == pytest.approx(start.dex_quote_usd + 100.0 + 0.40), (
        f"profit credited to cex_settlement ({inv.cex_settlement_usd}), not to dex_quote ({inv.dex_quote_usd})"
    )


def test_second_run_in_the_same_directory_does_not_append_to_trades(tmp_path):
    """``run.lock`` stops two *concurrent* runs.  A run started after the
    first finished (lock removed at close) reopens ``trades.jsonl`` and
    ``ticks.jsonl`` in append mode, so the files then hold both runs while
    report.json holds only the last.  Every replay in docs/evidence reads
    trades.jsonl.  A CLI guard for an existing trades.jsonl does not exist."""
    class Rec:
        def __init__(self, i):
            self.i = i

        def as_dict(self):
            return {"i": self.i}

    with Checkpointer(tmp_path) as cp:
        cp.record_trades([Rec(1)])
    with Checkpointer(tmp_path) as cp:
        cp.record_trades([Rec(2)])
    lines = (tmp_path / "trades.jsonl").read_text().splitlines()
    assert lines == ['{"i": 2}'], f"trades.jsonl holds both runs: {lines}"


def test_spend_inventory_cannot_create_money():
    """``_spend_inventory`` floors each debited bucket at zero, so a notional
    larger than the bucket adds the shortfall to the total.  Not reachable
    with ``taker_only: true`` (the taker sizes from the live buckets); it is
    reachable by a resting quote filled after a rotation drained its bucket."""
    bot = RouteBot(_route(), _config())
    inv = bot.inventory
    inv.dex_token_usd = 70.0
    before = inv.total_usd
    bot._spend_inventory(bid=True, notional=300.0)
    assert inv.total_usd == pytest.approx(before), (
        f"total grew from {before} to {inv.total_usd} on a $300 spend against a $70 bucket"
    )
