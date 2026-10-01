"""The second-round review of the live path (2026-09-24), finding by finding.

1. An interruption while the settled swap's delivery was being measured
   escaped from inside ``EvmTrader.execute`` with nothing written: no
   exposure, no halt, and ``live_status`` said "nothing to flatten".
2. The reconciliation's tolerance was 2% of each balance: a doubled fee,
   $1.50 missing, and on a $4,000 account a whole missing hedge all passed.
   KuCoin's own account of a KCS-paid fee (the fee in USDT, rebated, and
   80% of it deducted in KCS) was not a reading it could match.
3. One receipt answer that was not JSON ended the receipt wait at once and
   left a mined swap unknown and unhedged.
4. Every KuCoin code on an order other than 200000 and a rate limit was
   read as "no order exists", so the status tool printed a second full sale.
5. Two processes on one live directory each passed the one-position cap.
6. The rails cleared the hedge at the swap's quote, then refused it at the
   larger delivery after the swap had settled.
7. ``vars()`` wrote past the runtime seals and the source tripwire (tested in
   ``test_live_scripts``).
8. The runbook's recovery steps did not match the tools: "nonce free,
   nothing happened" before the swap's deadline, no hedge order for a mined
   unknown swap, no way to settle an unfound hedge, and ``live_once`` did not
   read the audit log before trading.

Nothing here is armed and nothing reaches a network.  Where a test needs the
path after a broadcast, ``SentByHand`` runs the steps an armed send runs and
then the real ``_broadcast``, into a fake chain that only records the bytes.
"""

from __future__ import annotations

import asyncio
import json
import time
from decimal import Decimal

import pytest
from eth_abi import encode as encode_abi
from eth_utils import keccak

import arbsim.live.cycle as cycle_module
import arbsim.live.evm_trade as evm_trade
from arbsim.exchanges.evm_rpc import EvmRpcClient
from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.cycle import CycleOutcome, CycleRunner, Direction
from arbsim.live.evm_trade import TRANSFER_TOPIC, EvmTrader, SwapPlan, SwapResult
from arbsim.live.kucoin_trade import (
    UNKNOWN,
    Fill,
    KuCoinTrader,
    OrderLookup,
    OrderRejected,
    OrderUncertain,
    read_answer,
)
from arbsim.live.once import cycle_tolerances, expected_after, kcs_fee_reading, reconcile_cycle
from arbsim.live.safety import (
    APPROVAL,
    SWAP,
    LimitBreached,
    LiveDirectoryBusy,
    LiveLock,
    SafetyRails,
)
from arbsim.live.status import (
    audit_blockers,
    latest_exposure,
    nonce_state,
    read_jsonl,
    resolve,
    settled_from_receipt,
    unsettled_swaps,
    unwind_plan,
)
from arbsim.live.wallet import Wallet

from .live_fakes import OpenRails, loose_rules, serve_loose_rules

HARDHAT_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
HARDHAT_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
USDT = "0x55d398326f99059ff775485246999027b3197955"
POP = "0xa3cfb853339b77f385b994799b015cb04b208fe6"
FACTORY = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"
POOL = "0x" + "77" * 20
BUY = Direction.BUY_DEX_SELL_CEX
SELL = Direction.BUY_CEX_SELL_DEX
PRICES = {"BNB": 600.0, "USDT": 1.0}
BLOCK = 0x7B


@pytest.fixture(autouse=True)
def _no_waiting(monkeypatch):
    monkeypatch.setattr(evm_trade, "DELIVERY_READ_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_RETRY_DELAY", 0.0)
    monkeypatch.setattr(cycle_module, "CEX_LOOKUP_DELAY", 0.0)


def _plan(direction: str = BUY, **overrides) -> SwapPlan:
    if direction == BUY:
        spec = dict(token_in=USDT, token_out=POP, amount_in_raw=50 * 10**18,
                    quoted_out_raw=26_000 * 10**18, min_out_raw=26_000 * 10**18 * 9950 // 10_000)
    else:
        spec = dict(token_in=POP, token_out=USDT, amount_in_raw=26_000 * 10**18,
                    quoted_out_raw=50 * 10**18, min_out_raw=50 * 10**18 * 9950 // 10_000)
    spec.update(chain="bsc", dex="pancakeswap", kind="v3", recipient=HARDHAT_ADDRESS, fee_bps=1.0,
                pool_factory=FACTORY, quote_token=USDT, quote_usd=1.0)
    spec.update(overrides)
    return SwapPlan(**spec)


def _topic(address: str) -> str:
    return "0x" + address.lower().removeprefix("0x").rjust(64, "0")


def _transfer(token: str, source: str, destination: str, amount: int) -> dict:
    return {"address": token, "topics": [TRANSFER_TOPIC, _topic(source), _topic(destination)],
            "data": "0x" + f"{amount:064x}"}


class Chain:
    """A fake BSC: the pool pays ``delivered`` into the wallet at block 0x7b.

    ``interrupt`` is raised on the first balance read pinned to a block --
    inside the delivery's measurement, after the swap is recorded as mined.
    ``glitches`` receipt reads answer with a body that is not JSON first.
    """

    def __init__(self, *, simulated: int, delivered: int, token_out: str, interrupt=None, glitches=0):
        self.simulated = simulated
        self.delivered = delivered
        self.token_out = token_out.lower()
        self.interrupt = interrupt
        self.glitches = glitches
        self.receipt_reads = 0
        self.sent: list[str] = []

    async def call(self, chain, to, data, block_tag="latest"):
        if data.startswith("0xc45a0155"):
            return "0x" + FACTORY[2:].rjust(64, "0")
        if data.startswith("0xdd62ed3e"):
            return "0x" + f"{2**255:064x}"
        if data.startswith("0x70a08231"):
            if block_tag != "latest" and self.interrupt is not None:
                raise self.interrupt()
            held = 10**24
            if to.lower() == self.token_out and block_tag == hex(BLOCK):
                held += self.delivered
            return "0x" + f"{held:064x}"
        if data.startswith("0x313ce567"):
            return "0x" + f"{18:064x}"
        raise AssertionError(data[:10])

    async def call_from(self, chain, transaction):
        inner = encode_abi(["uint256"], [self.simulated])
        return "0x" + encode_abi(["bytes[]"], [[inner]]).hex()

    async def chain_id(self, chain):
        return 56

    async def nonce(self, chain, address, block_tag="pending"):
        return 7

    async def estimate_gas(self, chain, transaction):
        return 165_000

    async def base_fee(self, chain):
        return 0

    async def max_priority_fee(self, chain):
        return 50_000_000

    async def gas_price(self, chain):
        return 50_000_000

    async def send_raw(self, chain, raw):
        self.sent.append(raw)
        return "0x" + keccak(bytes.fromhex(raw.removeprefix("0x"))).hex()

    async def receipt(self, chain, tx_hash):
        self.receipt_reads += 1
        if self.receipt_reads <= self.glitches:
            raise json.JSONDecodeError("Expecting value", "<html>502 Bad Gateway</html>", 0)
        return {"status": "0x1", "gasUsed": hex(160_000), "effectiveGasPrice": hex(50_000_000),
                "blockNumber": hex(BLOCK), "logs": []}


class SentByHand(EvmTrader):
    """Unarmed, but carried past its send.

    Runs what an armed ``_send`` runs -- the rails, the chain id, the nonce,
    the estimate, the price, the signature with Hardhat's public key -- then
    the real ``_broadcast``, into ``Chain``, which records the bytes and
    sends them nowhere.  ``armed`` stays False throughout.
    """

    __slots__ = ()

    async def _send(self, chain, to, data, label, notional_usd, *, wait_until=None, deadline=None):
        kind = APPROVAL if label == "approve" else SWAP
        self.rails.check(notional_usd, kind=kind, rehearsal=True)
        transaction = {"chainId": await self._chain_id(chain),
                       "nonce": await self.rpc.nonce(chain, self.wallet.address),
                       "to": to, "value": 0, "data": data}
        gas = await self.rpc.estimate_gas(chain, {})
        transaction["gas"] = gas + gas // 4
        await self._price_gas(chain, transaction)
        raw = self.wallet.sign_transaction(transaction)
        return await self._broadcast(chain, raw, transaction, label, notional_usd, kind,
                                     wait_until=wait_until, deadline=deadline)


def _sent_by_hand(chain: Chain, rails) -> SentByHand:
    trader = SentByHand(rpc=chain, wallet=Wallet(address=HARDHAT_ADDRESS, _private_key=HARDHAT_KEY),
                        rails=rails, receipt_timeout=0.5, receipt_interval=0.0)
    assert trader.armed is False
    return trader


class NoHedgeCex:
    """The exchange as far as the pre-check: rules, and no order may be sent."""

    key_refusal = ""
    symbol_rules = staticmethod(serve_loose_rules)

    async def place_limit_ioc(self, *args, **kwargs):
        raise AssertionError("the interruption comes before any hedge")


# -- 1. the delivery's measurement is inside the guard ------------------------


class TestAnInterruptionWhileTheDeliveryIsMeasured:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("interrupt", [asyncio.CancelledError, KeyboardInterrupt])
    async def test_it_is_recorded_as_exposure_and_halts(self, tmp_path, interrupt):
        rails = SafetyRails(tmp_path, armed=False)
        chain = Chain(simulated=26_000 * 10**18, delivered=26_000 * 10**18, token_out=POP,
                      interrupt=interrupt)
        runner = CycleRunner(trader=_sent_by_hand(chain, rails), cex=NoHedgeCex(), rails=rails)
        with pytest.raises(interrupt):
            await runner.run(_plan(BUY), "POP-USDT", BUY, cex_price=0.0019, prices_usd=PRICES,
                             notional_usd=50.0)
        assert len(chain.sent) == 1
        assert rails.is_halted()[0] is True
        assert (tmp_path / "KILL").exists()
        audit = read_jsonl(tmp_path / "audit.jsonl")
        exposure = latest_exposure(audit)
        assert exposure is not None, "live_status would say: nothing to flatten"
        assert exposure["dex_succeeded"] is True and exposure["dex_tx"]
        assert "nothing hedged it" in exposure["exposure_note"]
        assert exposure["dex_delivered_out"] is None
        steps = unwind_plan(exposure)
        assert steps[0].order.get("read") == "balanceOf"
        assert audit_blockers(audit)

    @pytest.mark.asyncio
    async def test_after_a_sale_on_chain_the_plan_buys_back_what_was_sold(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False)
        chain = Chain(simulated=50 * 10**18, delivered=50 * 10**18, token_out=USDT,
                      interrupt=asyncio.CancelledError)
        runner = CycleRunner(trader=_sent_by_hand(chain, rails), cex=NoHedgeCex(), rails=rails)
        with pytest.raises(asyncio.CancelledError):
            await runner.run(_plan(SELL), "POP-USDT", SELL, cex_price=0.0019, prices_usd=PRICES,
                             notional_usd=50.0)
        exposure = latest_exposure(read_jsonl(tmp_path / "audit.jsonl"))
        assert Decimal(exposure["hedge_size"]) == 26_000
        steps = unwind_plan(exposure, rules=loose_rules(), best_ask=0.0019)
        assert steps[0].order["side"] == "buy" and Decimal(steps[0].order["size"]) == 26_000

    @pytest.mark.asyncio
    async def test_execute_leaves_the_delivery_to_the_caller(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False)
        chain = Chain(simulated=26_000 * 10**18, delivered=26_000 * 10**18, token_out=POP)
        result = await _sent_by_hand(chain, rails).execute(_plan(BUY))
        assert result.succeeded is True
        assert result.delivered_out_raw is None and result.delivery_source == ""

    @pytest.mark.asyncio
    async def test_without_an_interruption_the_cycle_still_measures_and_hedges(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False, max_trade_usd=100.0)
        chain = Chain(simulated=26_000 * 10**18, delivered=25_990 * 10**18, token_out=POP)
        cex = FillingCex()
        runner = CycleRunner(trader=_sent_by_hand(chain, rails), cex=cex, rails=rails)
        outcome = await runner.run(_plan(BUY), "POP-USDT", BUY, cex_price=0.0019, prices_usd=PRICES)
        assert outcome.delivered_raw == 25_990 * 10**18
        assert cex.orders[0]["size"] == Decimal("25990")
        assert outcome.complete is True


class TestTheAuditLogKnowsASettledSwapNobodyBooked:
    """A process killed outright between ``mined`` and the cycle's record."""

    AUDIT = [
        {"event": "swap", "stage": "intent", "tx": "0xAA", "nonce": 7, "chain": "bsc", "deadline": 100},
        {"event": "swap", "stage": "mined", "tx": "0xAA", "nonce": 7, "succeeded": True, "block": 123},
        {"event": "swap", "stage": "intent", "tx": "0xBB", "nonce": 8, "chain": "bsc"},
        {"event": "swap", "stage": "mined", "tx": "0xBB", "nonce": 8, "succeeded": False, "block": 124},
    ]

    def test_it_is_open(self):
        swaps = unsettled_swaps(self.AUDIT)
        assert [swap["tx"] for swap in swaps] == ["0xAA"]  # the reverted one is not a position
        assert swaps[0]["deadline"] == 100 and swaps[0]["block"] == 123
        assert any("0xAA" in blocker for blocker in audit_blockers(self.AUDIT))

    def test_a_cycle_record_accounts_for_it(self):
        audit = self.AUDIT + [{"event": "cycle", "dex_tx": "0xaa", "complete": True}]
        assert unsettled_swaps(audit) == []
        assert audit_blockers(audit) == []

    def test_it_can_be_resolved_by_its_hash(self, tmp_path):
        path = tmp_path / "audit.jsonl"
        path.write_text("".join(json.dumps(r) + "\n" for r in self.AUDIT), encoding="utf-8")
        resolve(path, "0xAA", "sold 26000 POP by hand")
        assert unsettled_swaps(read_jsonl(path)) == []


# -- 2. reconciliation sized to the cycle --------------------------------------


def _hedged_outcome(fee: str = "0.12", fee_currency: str = "USDT") -> CycleOutcome:
    outcome = CycleOutcome(direction=BUY, cex_symbol="POP-USDT")
    outcome.dex = SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True,
                             gas_used=160_000, effective_gas_price=50_000_000,
                             delivered_out_raw=26_000 * 10**18)
    outcome.cex_order_id = "o-1"
    outcome.fill = {"dealSize": "26000", "dealFunds": "50.2391", "fee": fee,
                    "feeCurrency": fee_currency, "side": "sell"}
    return outcome


def _books(kucoin_usdt: str = "55", outcome: CycleOutcome | None = None):
    before = {"wallet POP": Decimal(0), "wallet USDT": Decimal(50), "wallet BNB": Decimal("0.01"),
              "kucoin POP": Decimal(27_000), "kucoin USDT": Decimal(kucoin_usdt), "kucoin KCS": Decimal(1)}
    outcome = outcome or _hedged_outcome()
    expected, unknown = expected_after(
        before, outcome, amount_in_raw=50 * 10**18, buys_base=True, base_symbol="POP",
        quote_symbol="USDT", native_symbol="BNB", base_decimals=18, quote_decimals=18,
    )
    assert not unknown
    return before, expected, outcome


def _tolerances():
    return cycle_tolerances(
        base_symbol="POP", quote_symbol="USDT", native_symbol="BNB", base_decimals=18,
        quote_decimals=18, base_increment=Decimal(1), gas_allowance_wei=430_000 * 50_000_000 * 2,
    )


def _kcs(expected, outcome, kcs_usd=10.0):
    reading = kcs_fee_reading(expected, outcome, base_symbol="POP", quote_symbol="USDT",
                              cex_price=0.0019, prices_usd={"USDT": 1.0, "KCS": kcs_usd},
                              kcs_discount=0.20)
    return [("fee in KCS", *reading)] if reading else []


class TestTheReconciliationIsSizedToTheCycle:
    def test_the_books_as_reported_agree(self):
        _, expected, _ = _books()
        assert reconcile_cycle(expected, dict(expected), _tolerances()) == ([], "as reported")

    @pytest.mark.parametrize("missing, kucoin_usdt", [
        (Decimal("0.12"), "55"),      # the exchange took twice the booked fee
        (Decimal("1.50"), "55"),      # $1.50 of the hedge's proceeds never arrived
        (Decimal("50.2391"), "4000"),  # the whole hedge's proceeds, on a $4,000 account
    ])
    def test_what_two_percent_of_a_balance_let_through_is_now_a_difference(self, missing, kucoin_usdt):
        _, expected, outcome = _books(kucoin_usdt)
        actual = dict(expected)
        actual["kucoin USDT"] -= missing
        differences, reading = reconcile_cycle(expected, actual, _tolerances(), _kcs(expected, outcome))
        assert differences and reading == ""
        assert "kucoin USDT" in differences[0]

    def test_a_cent_of_rounding_is_not_a_difference(self):
        _, expected, _ = _books()
        actual = dict(expected)
        actual["kucoin USDT"] -= Decimal("0.004")
        assert reconcile_cycle(expected, actual, _tolerances())[0] == []

    def test_a_fee_paid_in_kcs_as_kucoin_records_it_is_its_own_reading(self):
        """USDT charged and rebated, 80% of the fee deducted in KCS."""
        _, expected, outcome = _books()
        actual = dict(expected)
        actual["kucoin USDT"] += Decimal("0.12")
        actual["kucoin KCS"] -= Decimal("0.12") * Decimal("0.8") / Decimal(10)
        differences, reading = reconcile_cycle(expected, actual, _tolerances(), _kcs(expected, outcome))
        assert differences == [] and reading == "fee in KCS"

    def test_a_kcs_deduction_beyond_the_fee_is_not_that_reading(self):
        """The share of the fee KuCoin takes in KCS is a range since the first
        live fill paid 56%, not the 80% its help page states (2026-10-01); a
        deduction worth more than the fee is still not a fee."""
        _, expected, outcome = _books()
        actual = dict(expected)
        actual["kucoin USDT"] += Decimal("0.12")
        actual["kucoin KCS"] -= Decimal("0.12") * Decimal("1.5") / Decimal(10)
        assert reconcile_cycle(expected, actual, _tolerances(), _kcs(expected, outcome))[0]

    def test_the_share_the_first_live_fill_paid_is_that_reading(self):
        _, expected, outcome = _books()
        actual = dict(expected)
        actual["kucoin USDT"] += Decimal("0.12")
        actual["kucoin KCS"] -= Decimal("0.12") * Decimal("0.56") / Decimal(10)
        assert reconcile_cycle(expected, actual, _tolerances(), _kcs(expected, outcome))[0] == []

    def test_a_balance_not_read_after_the_cycle_is_a_difference(self):
        _, expected, _ = _books()
        actual = {k: v for k, v in expected.items() if not k.startswith("kucoin")}
        differences, _ = reconcile_cycle(expected, actual, _tolerances())
        assert any("not read" in difference for difference in differences)

    def test_live_once_reconciles_with_it(self):
        from scripts import live_once

        assert live_once.reconcile_cycle is reconcile_cycle
        assert not hasattr(live_once, "reconcile")


# -- 3. a receipt answer that is not JSON --------------------------------------


class TestAMalformedReceiptAnswer:
    @pytest.mark.asyncio
    async def test_the_wait_asks_again(self):
        chain = Chain(simulated=1, delivered=1, token_out=POP, glitches=2)
        trader = EvmTrader(rpc=chain, wallet=Wallet(address=HARDHAT_ADDRESS), armed=False)
        result = await trader.wait_for("bsc", "0xabc", timeout=1.0, interval=0.0)
        assert result.succeeded is True and result.unknown is False
        assert chain.receipt_reads == 3

    @pytest.mark.asyncio
    async def test_a_mined_swap_is_not_left_unknown(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False)
        chain = Chain(simulated=26_000 * 10**18, delivered=26_000 * 10**18, token_out=POP, glitches=1)
        result = await _sent_by_hand(chain, rails).execute(_plan(BUY))
        assert result.unknown is False and result.succeeded is True
        assert rails.is_halted()[0] is False

    @pytest.mark.asyncio
    async def test_the_transport_moves_to_the_next_endpoint(self):
        client = EvmRpcClient(endpoints={"bsc": ("https://first.test", "https://second.test")})
        asked: list[str] = []

        class _Response:
            status = 200

            def __init__(self, url):
                self.url = url

            async def json(self, content_type=None):
                if self.url == "https://first.test":
                    raise json.JSONDecodeError("Expecting value", "<html>", 0)
                return {"jsonrpc": "2.0", "id": 1, "result": "0x1"}

        class _Context:
            def __init__(self, url):
                self.url = url

            async def __aenter__(self):
                asked.append(self.url)
                return _Response(self.url)

            async def __aexit__(self, *exc):
                return False

        class _Session:
            def post(self, url, json=None):
                return _Context(url)

        client._session = _Session()
        body = await client._post("bsc", {"jsonrpc": "2.0", "id": 1, "method": "eth_chainId", "params": []})
        assert body["result"] == "0x1"
        assert asked == ["https://first.test", "https://second.test"]


# -- 4. only codes that prove refusal are refusals --------------------------------


class TestKuCoinCodesOnAnOrder:
    WHERE = "POST /api/v1/hf/orders/sync"

    @pytest.mark.parametrize("code", ["500000", "230005", "102426", "123456", "400413"])
    def test_an_ambiguous_code_on_a_write_is_uncertain(self, code):
        with pytest.raises(OrderUncertain):
            read_answer("POST", self.WHERE, 200, {"code": code, "msg": "?"})

    @pytest.mark.parametrize("code", [
        "200004", "230003", "400100", "900001", "200001", "400005",
        "102421",  # insufficient account balance, the HF order endpoints' code
        "600203",  # the symbol is not enabled for trading
    ])
    def test_a_code_that_proves_refusal_is_a_refusal(self, code):
        with pytest.raises(OrderRejected) as caught:
            read_answer("POST", self.WHERE, 200, {"code": code, "msg": "no"})
        assert caught.value.rate_limited is False

    def test_a_rate_limit_is_still_the_one_refusal_worth_resending(self):
        with pytest.raises(OrderRejected) as caught:
            read_answer("POST", self.WHERE, 200, {"code": "429000", "msg": "too many"})
        assert caught.value.rate_limited is True

    def test_a_read_creates_nothing_so_its_codes_are_refusals(self):
        with pytest.raises(OrderRejected):
            read_answer("GET", "GET /api/v1/accounts", 200, {"code": "500000", "msg": "?"})

    @pytest.mark.asyncio
    async def test_an_accepted_order_without_an_id_is_uncertain(self):
        class AnswersWithoutId(KuCoinTrader):
            __slots__ = ()

            async def _send(self, request, dry_result):
                return {"code": "200000", "data": {}}

            async def symbol_rules(self, symbol, max_age=None):
                return loose_rules(symbol)

        trader = AnswersWithoutId(None, KuCoinCredentials(key="k", secret="s", passphrase="p"), armed=False)
        with pytest.raises(OrderUncertain):
            await trader.place_limit_ioc("POP-USDT", "sell", Decimal(26_000), Decimal("0.0019"),
                                         client_id="abc")

    @pytest.mark.asyncio
    async def test_the_status_tool_then_looks_the_hedge_up_instead_of_selling_again(self):
        class BusyExchange:
            key_refusal = ""
            symbol_rules = staticmethod(serve_loose_rules)

            async def place_limit_ioc(self, *args, **kwargs):
                read_answer("POST", "POST /api/v1/hf/orders/sync", 200, {"code": "500000", "msg": "Internal"})

            async def find_order(self, client_oid, symbol=None):
                return OrderLookup(UNKNOWN, detail="not among the latest 0")

        runner = CycleRunner(trader=Settled(26_000 * 10**18), cex=BusyExchange(), rails=OpenRails())
        outcome = await runner.run(_plan(BUY), "POP-USDT", BUY, cex_price=0.0019, prices_usd=PRICES)
        assert outcome.exposed is True and outcome.hedge_unknown is True
        steps = unwind_plan(outcome.as_dict(), rules=loose_rules(), best_bid=0.0019)
        assert len(steps) == 1 and steps[0].action.startswith("find the hedge")
        assert "side" not in steps[0].order


# -- 5. one process per live directory ------------------------------------------


class TestOneProcessPerLiveDirectory:
    def test_a_second_holder_is_refused_and_a_released_lock_is_free(self, tmp_path):
        first = LiveLock(tmp_path).acquire()
        with pytest.raises(LiveDirectoryBusy):
            LiveLock(tmp_path).acquire()
        first.release()
        with LiveLock(tmp_path) as again:
            assert again.held
        assert not (tmp_path / "live.lock").exists()

    def test_a_lock_left_behind_is_reported_not_broken(self, tmp_path):
        (tmp_path / "live.lock").write_text('{"pid": 1}', encoding="utf-8")
        with pytest.raises(LiveDirectoryBusy, match="delete the file by hand"):
            LiveLock(tmp_path).acquire()
        assert (tmp_path / "live.lock").exists()

    def test_the_rails_check_the_books_on_disk_not_their_copy(self, tmp_path):
        first = SafetyRails(tmp_path, armed=False)
        second = SafetyRails(tmp_path, armed=False)
        first.note_order(50.0, kind=SWAP)
        with pytest.raises(LimitBreached, match="already open"):
            second.check(50.0, kind=SWAP, rehearsal=True)
        second.note_order(50.0, kind=SWAP)
        books = json.loads((tmp_path / "exposure.json").read_text(encoding="utf-8"))
        assert books["open_positions"] == 2 and books["orders_placed"] == 2

    @pytest.mark.asyncio
    async def test_live_once_refuses_a_directory_another_process_holds(self, tmp_path, capsys):
        from scripts import live_once

        (tmp_path / "live.lock").write_text('{"pid": 1}', encoding="utf-8")
        status = await live_once.main(["--token", "POP", "--live-dir", str(tmp_path)])
        assert status == 1
        assert "refused" in capsys.readouterr().out
        assert (tmp_path / "live.lock").exists()
        assert not (tmp_path / "live_once.jsonl").exists()
        assert not (tmp_path / "exposure.json").exists()


# -- 6. the hedge is cleared at what it can become -----------------------------------


class Settled:
    """A swap that settled and delivered ``delivered`` raw of the token."""

    def __init__(self, delivered: int):
        self.delivered = delivered
        self.executed = 0

    async def execute(self, plan, notional_usd=None):
        self.executed += 1
        return SwapResult(tx_hash="0xabc", sent=True, mined=True, succeeded=True,
                          simulated_out_raw=plan.quoted_out_raw, delivered_out_raw=self.delivered,
                          delivery_source="balance across block 123")

    async def decimals(self, chain, token):
        return 18


class FillingCex:
    """Fills every hedge in full at its limit, with no fee."""

    key_refusal = ""
    symbol_rules = staticmethod(serve_loose_rules)

    def __init__(self):
        self.orders: list[dict] = []

    async def place_limit_ioc(self, symbol, side, size_base, limit_price, client_id=None, closing=False):
        self.orders.append({"side": side, "size": Decimal(size_base), "price": Decimal(limit_price)})

        class _Order:
            order_id = f"ord-{len(self.orders)}"
            dry = False

        return _Order()

    async def confirm_fill(self, order_id, symbol, checks=1, delay=0.0, matched_size=None):
        order = self.orders[-1]
        size = order["size"].quantize(Decimal("0.0001"), rounding="ROUND_FLOOR")
        return Fill(order_id=order_id, size=size, funds=size * order["price"], fee=Decimal(0),
                    fee_currency="USDT", active=False, raw={"id": order_id, "dealSize": str(size)})


class TestTheHedgeIsClearedAtWhatItCanBecome:
    @pytest.mark.asyncio
    async def test_a_hedge_the_cap_would_refuse_at_a_better_delivery_refuses_the_cycle(self, tmp_path):
        """The review's numbers: quoted 26,300 POP at a 0.001995 limit is
        $52.47 against a $52.50 hedge cap, and 0.6% more delivered is $52.79.
        Checked at the quote plus 1%, the cycle is refused before the swap."""
        rails = SafetyRails(tmp_path, armed=False)
        swap = Settled(26_460 * 10**18)
        runner = CycleRunner(trader=swap, cex=FillingCex(), rails=rails)
        plan = _plan(BUY, quoted_out_raw=26_300 * 10**18, min_out_raw=26_300 * 10**18 * 9950 // 10_000)
        outcome = await runner.run(plan, "POP-USDT", BUY, cex_price=0.002, prices_usd=PRICES)
        assert outcome.reason.startswith("hedge cannot be placed")
        assert "per-trade cap" in outcome.reason
        assert swap.executed == 0

    @pytest.mark.asyncio
    async def test_a_delivery_above_what_was_cleared_is_hedged_up_to_it(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False, max_trade_usd=100.0)
        cex = FillingCex()
        runner = CycleRunner(trader=Settled(1_020 * 10**18), cex=cex, rails=rails, cex_margin_bps=0.0)
        plan = _plan(BUY, quoted_out_raw=1_000 * 10**18, min_out_raw=995 * 10**18)
        outcome = await runner.run(plan, "POP-USDT", BUY, cex_price=0.05, prices_usd=PRICES)
        assert cex.orders[0]["size"] == Decimal("1010")
        assert outcome.hedge_size == Decimal(1_020)
        assert outcome.residual_base == Decimal(10)  # $0.50: dust, held and booked


# -- 8. the recovery steps match the tools -------------------------------------------


class TestTheRecoveryStepsMatchTheTools:
    @pytest.mark.asyncio
    async def test_the_swaps_intent_carries_its_deadline(self, tmp_path):
        rails = SafetyRails(tmp_path, armed=False)
        chain = Chain(simulated=26_000 * 10**18, delivered=26_000 * 10**18, token_out=POP)
        plan = _plan(BUY)
        await _sent_by_hand(chain, rails).execute(plan)
        intents = [r for r in read_jsonl(tmp_path / "audit.jsonl") if r.get("stage") == "intent"]
        assert intents[-1]["deadline"] == plan.deadline

    def test_a_nonce_nobody_holds_before_the_deadline_means_wait(self):
        now = 1_000_000.0
        before = nonce_state(7, 7, 7, deadline=int(now) + 119, now=now)
        assert "WAIT" in before and "free" not in before
        after = nonce_state(7, 7, 7, deadline=int(now) - 300, now=now)
        assert "the nonce is free" in after.lower()

    def test_a_mined_unknown_swap_is_restated_as_the_hedge_to_place(self):
        record = {"dex_unknown": True, "direction": BUY, "chain": "bsc", "cex_symbol": "POP-USDT",
                  "base_token": POP, "quote_token": USDT, "dex_tx": "0xabc", "dex_nonce": 7}
        assert unwind_plan(record, rules=loose_rules(), best_bid=0.0019)[0].order.get("read")
        receipt = {"status": "0x1", "logs": [
            _transfer(USDT, HARDHAT_ADDRESS, POOL, 50 * 10**18),
            _transfer(POP, POOL, HARDHAT_ADDRESS, 26_123 * 10**18),
        ]}
        restated = settled_from_receipt(record, receipt, HARDHAT_ADDRESS, 18)
        steps = unwind_plan(restated, rules=loose_rules(), best_bid=0.0019)
        assert steps[0].order["side"] == "sell"
        assert Decimal(steps[0].order["size"]) == 26_123
        assert settled_from_receipt(record, {**receipt, "status": "0x0"}, HARDHAT_ADDRESS, 18) is None

    def test_an_unfound_hedge_is_settled_from_the_balances(self):
        record = {"hedge_unknown": True, "cex_client_oid": "c1", "cex_symbol": "POP-USDT",
                  "hedge_size": "26000", "hedge_limit": "0.0019"}
        action = unwind_plan(record)[0].action
        assert "balances with those recorded before the cycle" in action

    @pytest.mark.asyncio
    async def test_live_once_will_not_start_on_an_open_audit_log(self, tmp_path, capsys):
        from scripts import live_once

        (tmp_path / "audit.jsonl").write_text(json.dumps(
            {"event": "exposed", "dex_tx": "0xabc", "exposure_note": "held"}) + "\n", encoding="utf-8")
        status = await live_once.main(["--token", "POP", "--live-dir", str(tmp_path)])
        assert status == 1
        out = capsys.readouterr().out
        assert "audit log shows something still open" in out and "0xabc" in out
        assert not (tmp_path / "live.lock").exists()  # released on the way out
        logged = read_jsonl(tmp_path / "live_once.jsonl")
        assert logged[-1]["stopped"] == "audit log open"
