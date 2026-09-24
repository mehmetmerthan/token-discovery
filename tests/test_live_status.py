"""Reading what is open, and planning -- never sending -- what closes it.

The unwind planner's order is the point: a swap whose outcome is unknown is
resolved before anything is hedged, a hedge that may exist is looked up
before it is re-placed, and only then is a remainder flattened.  The wrong
order is how one open position becomes two, so each exposure the cycle can
write is fed through the planner here as the cycle writes it.
"""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from arbsim.live.cycle import CycleOutcome, Direction
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import KuCoinTrader, SymbolRules
from arbsim.live.status import (
    NothingToResolve,
    latest_exposure,
    open_exposures,
    resolve,
    nonce_gap,
    nonce_state,
    read_books,
    read_jsonl,
    unresolved_transactions,
    unwind_plan,
)

POP = "0xa3cfb853339b77f385b994799b015cb04b208fe6"
USDT = "0x55d398326f99059ff775485246999027b3197955"
RULES = SymbolRules.from_api(
    {
        "symbol": "POP-USDT", "baseCurrency": "POP", "quoteCurrency": "USDT",
        "baseMinSize": "100", "quoteMinSize": "0.1", "baseIncrement": "1",
        "quoteIncrement": "0.000001", "priceIncrement": "0.000001", "minFunds": "0.1",
        "enableTrading": True,
    }
)


def _exposed(direction=Direction.BUY_DEX_SELL_CEX, **fields) -> dict:
    """An exposure exactly as the cycle writes it: ``CycleOutcome.as_dict()``."""
    dex = fields.pop("dex", None) or SwapResult(
        tx_hash="0xswap", sent=True, mined=True, succeeded=True, nonce=41,
        delivered_out_raw=26_000 * 10**18,
        fees={"type": 2, "maxFeePerGas": 100_000_000, "maxPriorityFeePerGas": 50_000_000},
    )
    outcome = CycleOutcome(
        direction=direction, chain="bsc", cex_symbol="POP-USDT",
        base_token=POP, quote_token=USDT, dex=dex, exposed=True,
        delivered_raw=dex.delivered_out_raw, **fields,
    )
    return {"event": "exposed", **outcome.as_dict()}


class TestTheAuditLog:
    def test_a_transaction_written_down_and_then_mined_is_resolved(self):
        audit = [
            {"event": "swap", "stage": "intent", "tx": "0xa", "nonce": 1},
            {"event": "swap", "stage": "mined", "tx": "0xa", "nonce": 1, "succeeded": True},
        ]
        assert unresolved_transactions(audit) == []

    def test_an_intent_alone_or_an_unknown_is_unresolved(self):
        audit = [
            {"event": "approve", "stage": "intent", "tx": "0xa", "nonce": 1, "chain": "bsc"},
            {"event": "swap", "stage": "intent", "tx": "0xb", "nonce": 2},
            {"event": "swap", "stage": "unknown", "tx": "0xb", "nonce": 2, "detail": "no receipt"},
            {"event": "cancel", "stage": "intent", "tx": "0xc", "nonce": 3},
            {"event": "cancel", "stage": "not sent", "tx": "0xc", "nonce": 3},
        ]
        found = unresolved_transactions(audit)
        assert [(tx["tx"], tx["stage"]) for tx in found] == [("0xa", "intent"), ("0xb", "unknown")]
        assert found[0]["event"] == "approve" and found[0]["chain"] == "bsc"

    def test_the_latest_exposure_wins(self):
        audit = [{"event": "exposed", "n": 1}, {"event": "cycle"}, {"event": "exposed", "n": 2}, {"event": "halt"}]
        assert latest_exposure(audit)["n"] == 2
        assert latest_exposure([{"event": "cycle"}]) is None

    def test_an_unreadable_line_is_reported_not_dropped(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        path.write_text('{"event": "swap"}\nnot json\n\n{"event": "halt"}\n', encoding="utf-8")
        assert read_jsonl(path) == [{"event": "swap"}, {"event": "unreadable", "line": 2}, {"event": "halt"}]
        assert read_jsonl(tmp_path / "absent.jsonl") == []

    def test_the_books_are_read_without_the_rails(self, tmp_path):
        assert read_books(tmp_path).exposure is None
        (tmp_path / "exposure.json").write_text(json.dumps({"open_positions": 1}), encoding="utf-8")
        (tmp_path / "KILL").write_text("halted: exposed\n", encoding="utf-8")
        books = read_books(tmp_path)
        assert books.exposure == {"open_positions": 1}
        assert books.halted == "halted: exposed"
        (tmp_path / "exposure.json").write_text("{", encoding="utf-8")
        assert "unreadable" in read_books(tmp_path).exposure_problem

    def test_a_pending_nonce_is_the_gap_between_pending_and_mined(self):
        assert nonce_gap(41, 41) == 0
        assert nonce_gap(41, 43) == 2
        assert nonce_gap(43, 41) == 0

    @pytest.mark.parametrize("nonce, words", [
        (40, "can never be mined"), (41, "held in the mempool"), (42, "held in the mempool"),
        (43, "proves nothing"), (None, "not recorded"),
    ])
    def test_an_unmined_transactions_nonce_says_what_can_still_happen_to_it(self, nonce, words):
        """With no deadline recorded, a nonce the endpoint does not hold is
        no proof the transaction will never arrive (the review's finding)."""
        assert words in nonce_state(nonce, 41, 43)


class TestTheUnwindPlanActsInTheSafeOrder:
    def test_an_unknown_swap_is_resolved_first_and_nothing_is_hedged(self):
        record = _exposed(dex=SwapResult(
            tx_hash="0xstuck", sent=True, unknown=True, nonce=41,
            fees={"type": 2, "maxFeePerGas": 100, "maxPriorityFeePerGas": 40},
        ))
        steps = unwind_plan(record, rules=RULES, best_bid=0.0019, best_ask=0.0019,
                            current_fees={"type": 2, "maxFeePerGas": 90, "maxPriorityFeePerGas": 10})
        assert "resolve swap 0xstuck first" in steps[0].action
        assert steps[1].order["nonce"] == 41
        # Outbid by 12.5% on both prices, never below the chain's own.
        assert steps[1].order["maxFeePerGas"] == 113 and steps[1].order["maxPriorityFeePerGas"] == 45
        assert all(step.venue != "kucoin" for step in steps)

    def test_a_hedge_that_may_exist_is_looked_up_not_re_placed(self):
        record = _exposed(hedge_unknown=True, cex_client_oid="abc123", hedge_size=Decimal(26000))
        (step,) = unwind_plan(record, rules=RULES, best_bid=0.0019, best_ask=0.0019)
        assert step.venue == "kucoin"
        # The done orders, where a settled IOC hedge is; the clientOid lookup
        # answers "order not exist" for it, so it is named as active-only.
        assert step.order["endpoint"] == "/api/v1/orders?status=done&symbol=POP-USDT&currentPage=1&pageSize=50"
        assert step.order["match"] == "clientOid == abc123"
        assert step.order["active only"] == "/api/v1/order/client-order/abc123"
        assert "proves nothing" in step.action

    def test_a_partial_sale_leaves_tokens_held_which_are_sold_at_the_bid_less_the_margin(self):
        record = _exposed(
            hedge_size=Decimal(26000), cex_order_id="o1",
            fill={"id": "o1", "dealSize": "11088.5", "dealFunds": "21", "fee": "0.05"},
        )
        steps = unwind_plan(record, rules=RULES, best_bid=0.001887, best_ask=0.001891,
                            margin_bps=25.0, wallet_base=Decimal(26000), base_decimals=18)
        exchange, chain = steps
        # 26000 - 11088.5 = 14911.5 held; the exchange takes whole POP.
        assert exchange.order == {
            "symbol": "POP-USDT", "side": "sell", "type": "limit", "timeInForce": "IOC",
            "price": "0.001883", "size": "14911",
        }
        assert "0.5 stays below the size step" in exchange.action
        assert chain.order["token_in"] == POP and chain.order["token_out"] == USDT
        assert chain.order["amount_in_raw"] == 14911_5 * 10**17

    def test_an_unfilled_buy_leaves_tokens_owed_which_are_bought_at_the_ask_plus_the_margin(self):
        record = _exposed(
            direction=Direction.BUY_CEX_SELL_DEX,
            dex=SwapResult(tx_hash="0xs", sent=True, mined=True, succeeded=True, nonce=5,
                           delivered_out_raw=49 * 10**18),
            hedge_size=Decimal(26177),
        )
        exchange, chain = unwind_plan(record, rules=RULES, best_bid=0.001887, best_ask=0.00189, margin_bps=25.0)
        assert exchange.order["side"] == "buy"
        assert exchange.order["price"] == "0.001894"  # 0.00189 * 1.0025, down to the step
        assert exchange.order["size"] == "26177"
        assert chain.order["token_in"] == USDT and chain.order["amount_out"] == "26177"

    def test_a_remainder_below_the_exchange_minimum_is_flattened_on_chain_or_held(self):
        record = _exposed(hedge_size=Decimal(26000), cex_order_id="o1",
                          fill={"id": "o1", "dealSize": "25950", "dealFunds": "49", "fee": "0.1"})
        exchange, _ = unwind_plan(record, rules=RULES, best_bid=0.001887, best_ask=0.001891)
        assert "would refuse" in exchange.action and "below" in exchange.action

    def test_an_unmeasured_delivery_is_measured_before_anything_is_flattened(self):
        record = _exposed(dex=SwapResult(tx_hash="0xs", sent=True, mined=True, succeeded=True,
                                         delivered_out_raw=None), hedge_size=Decimal(26000))
        (step,) = unwind_plan(record, rules=RULES, best_bid=0.0019, best_ask=0.0019)
        assert "not measured" in step.action and step.order["read"] == "balanceOf"

    def test_nothing_delivered_is_nothing_to_flatten(self):
        record = _exposed(dex=SwapResult(tx_hash="0xs", sent=True, mined=True, succeeded=True,
                                         delivered_out_raw=0))
        (step,) = unwind_plan(record, rules=RULES, best_bid=0.0019, best_ask=0.0019)
        assert "nothing to flatten" in step.action and step.order == {}

    def test_a_hedge_filled_in_full_is_nothing_to_flatten(self):
        record = _exposed(hedge_size=Decimal(100), cex_order_id="o1",
                          fill={"id": "o1", "dealSize": "100", "dealFunds": "1", "fee": "0"})
        (step,) = unwind_plan(record, rules=RULES, best_bid=0.0019, best_ask=0.0019)
        assert "filled in full" in step.action


class Session:
    """KuCoin's open-order list as a signed GET sees it."""

    def __init__(self):
        self.requests: list[tuple[str, str, bool]] = []

    def request(self, method, url, data=None, headers=None):
        self.requests.append((method, url.split("api.kucoin.com", 1)[1], bool(headers)))
        body = {"code": "200000", "data": {"items": [{"id": "o9", "side": "buy", "symbol": "POP-USDT"}, "junk"]}}

        class _Response:
            status = 200

            async def json(self, content_type=None):
                return body

        class _Context:
            async def __aenter__(self_inner):
                return _Response()

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()


class TestOpenOrders:
    @pytest.mark.asyncio
    async def test_open_orders_are_a_signed_get_sent_unarmed(self):
        from arbsim.live.credentials import KuCoinCredentials

        session = Session()
        trader = KuCoinTrader(session, KuCoinCredentials(key="k", secret="s", passphrase="p"), armed=False)
        orders = await trader.open_orders("pop-usdt")
        assert orders == [{"id": "o9", "side": "buy", "symbol": "POP-USDT"}]
        assert session.requests == [("GET", "/api/v1/orders?status=active&symbol=POP-USDT", True)]

    @pytest.mark.asyncio
    async def test_a_malformed_symbol_never_reaches_the_url(self):
        from arbsim.live.credentials import KuCoinCredentials
        from arbsim.live.kucoin_trade import OrderRejected

        session = Session()
        trader = KuCoinTrader(session, KuCoinCredentials(key="k", secret="s", passphrase="p"), armed=False)
        with pytest.raises(OrderRejected):
            await trader.open_orders("POP-USDT&status=done")
        assert session.requests == []


class TestAResolvedExposureStaysResolved:
    """The review followed the runbook's "Clearing a halt" after a partial
    fill -- open_positions set to 0, KILL deleted -- and live_status still
    reported the exposure and printed its sell. The log is append-only, so
    only an appended record can say a human has handled it."""

    def _log(self, tmp_path, *records) -> Path:
        path = tmp_path / "audit.jsonl"
        path.write_text("".join(json.dumps(r, default=str) + "\n" for r in records), encoding="utf-8")
        return path

    def test_resolving_by_the_swaps_hash_clears_the_exposure_and_its_plan(self, tmp_path):
        exposure = _exposed(fill={"dealSize": "13000"}, hedge_size=Decimal(26378),
                            cex_client_oid="oid1", cex_order_id="ord-1")
        path = self._log(tmp_path, {"event": "swap", "stage": "intent", "tx": "0xswap", "nonce": 41},
                         {"event": "swap", "stage": "mined", "tx": "0xswap", "nonce": 41}, exposure)
        assert latest_exposure(read_jsonl(path))["dex_tx"] == "0xswap"
        written = resolve(path, "0xSWAP", "sold 13378 POP by hand at 0.00186; books set to 0 open", now=1.0)
        assert written["event"] == "resolved" and written["refs"] == ["0xswap", "oid1"]
        audit = read_jsonl(path)
        assert latest_exposure(audit) is None
        assert open_exposures(audit) == []

    def test_resolving_by_the_hedges_client_oid_works_too(self, tmp_path):
        path = self._log(tmp_path, _exposed(hedge_unknown=True, cex_client_oid="oid7"))
        resolve(path, "oid7", "found done in the order history: filled in full; booked")
        assert latest_exposure(read_jsonl(path)) is None

    def test_a_later_exposure_is_still_reported(self, tmp_path):
        first = _exposed(cex_client_oid="oid1")
        second = _exposed(cex_client_oid="oid2", dex=SwapResult(
            tx_hash="0xsecond", sent=True, mined=True, succeeded=True, delivered_out_raw=1))
        path = self._log(tmp_path, first)
        resolve(path, "oid1", "flattened")
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(second, default=str) + "\n")
        assert latest_exposure(read_jsonl(path))["dex_tx"] == "0xsecond"

    def test_an_unknown_transaction_is_resolved_by_its_hash(self, tmp_path):
        path = self._log(tmp_path, {"event": "approve", "stage": "intent", "tx": "0xa", "nonce": 1},
                         {"event": "approve", "stage": "unknown", "tx": "0xa", "nonce": 1})
        assert len(unresolved_transactions(read_jsonl(path))) == 1
        resolve(path, "0xa", "receipt found: mined, succeeded; gas booked")
        assert unresolved_transactions(read_jsonl(path)) == []

    def test_a_reference_to_nothing_open_writes_nothing(self, tmp_path):
        path = self._log(tmp_path, _exposed(cex_client_oid="oid1"))
        before = path.read_text(encoding="utf-8")
        with pytest.raises(NothingToResolve, match="names no open"):
            resolve(path, "0xtypo", "done")
        with pytest.raises(NothingToResolve, match="what was done"):
            resolve(path, "oid1", "  ")
        resolve(path, "oid1", "done")
        with pytest.raises(NothingToResolve):
            resolve(path, "oid1", "again")
        assert path.read_text(encoding="utf-8").startswith(before)

    def test_the_cli_refuses_a_reference_to_nothing_open(self, tmp_path, capsys):
        import asyncio

        from scripts.live_status import main

        self._log(tmp_path, _exposed(cex_client_oid="oid1"))
        assert asyncio.run(main(["--live-dir", str(tmp_path), "--resolve", "0xtypo", "--note", "x"])) == 1
        assert "not resolved" in capsys.readouterr().out
