"""Step 5, transfers: each one written down before it is sent, followed to the
end, and never sent twice."""

from __future__ import annotations

import asyncio
import json
from decimal import Decimal

import pytest

from arbsim.live.credentials import KuCoinCredentials
from arbsim.live.evm_trade import SwapResult
from arbsim.live.kucoin_trade import KuCoinTrader
from arbsim.live.safety import SafetyRails
from arbsim.multi.funds import KuCoinFunds, find_deposit, find_withdrawal
from arbsim.multi.store import Store
from arbsim.multi.transfers import (
    CONFIRMED,
    CREDITED,
    DEPOSIT,
    FAILED,
    REHEARSED,
    SENT,
    UNCERTAIN,
    WITHDRAW,
    CurrencyFacts,
    SideTarget,
    TransferExecutor,
    rotation,
    track_lows,
)

CREDS = KuCoinCredentials(key="apikey", secret="apisecret", passphrase="passphrase")
WALLET = "0x" + "ab" * 20
KUCOIN_DEPOSIT = "0x" + "cd" * 20
USDT = "0x55d398326f99059ff775485246999027b3197955"


class KuCoin:
    """KuCoin's funding endpoints as documented; records every request."""

    def __init__(self, *, withdraw_enabled=True, available="500", withdraw_answer="ok", history=None,
                 deposits=None, addresses=None, withdrawal_status="SUCCESS", trading="0"):
        self.withdraw_enabled, self.available = withdraw_enabled, available
        self.trading = trading
        """What the Trading account holds beyond the quota's availableAmount."""
        self.withdraw_answer = withdraw_answer
        self.history = history if history is not None else []
        self.deposits = deposits if deposits is not None else []
        self.addresses = addresses if addresses is not None else [
            {"address": "0x" + "ee" * 20, "memo": "", "chainId": "bsc", "to": "MAIN", "currency": "USDT"},
            {"address": KUCOIN_DEPOSIT, "memo": "", "chainId": "bsc", "to": "TRADE", "currency": "USDT"}]
        self.withdrawal_status = withdrawal_status
        self.requests: list[tuple[str, str, dict | None]] = []

    def request(self, method, url, data=None, headers=None):
        endpoint = url.split("api.kucoin.com", 1)[1]
        body = json.loads(data) if data else None
        self.requests.append((method, endpoint, body))
        kucoin = self

        class _Response:
            def __init__(self, body, status=200):
                self.body, self.status = body, status

            async def json(self, content_type=None):
                return self.body

        class _Context:
            async def __aenter__(self_inner):
                if method == "POST" and endpoint == "/api/v3/withdrawals" and kucoin.withdraw_answer == "lost":
                    raise asyncio.TimeoutError("read timed out")
                return _Response(kucoin.answer(method, endpoint, body))

            async def __aexit__(self_inner, *exc):
                return False

        return _Context()

    def answer(self, method, endpoint, body):
        ok = lambda data: {"code": "200000", "data": data}  # noqa: E731
        path = endpoint.split("?", 1)[0]
        if path == "/api/v1/withdrawals/quotas":
            return ok({"currency": "USDT", "availableAmount": self.available, "remainAmount": "100000",
                       "withdrawMinFee": "1", "innerWithdrawMinFee": "0", "withdrawMinSize": "10",
                       "isWithdrawEnabled": self.withdraw_enabled, "precision": 6, "chain": "BEP20",
                       "limitBTCAmount": "0", "usedBTCAmount": "0", "quotaCurrency": "USDT",
                       "limitQuotaCurrencyAmount": "0", "usedQuotaCurrencyAmount": "0", "lockedAmount": "0"})
        if method == "POST" and path == "/api/v3/accounts/universal-transfer":
            moved = Decimal(body["amount"])
            if body["fromAccountType"] != "TRADE" or moved > Decimal(self.trading):
                return {"code": "200004", "msg": "Balance insufficient!"}
            self.trading = str(Decimal(self.trading) - moved)
            self.available = str(Decimal(self.available) + moved)
            return ok({"orderId": "f1"})
        if method == "POST" and path == "/api/v3/withdrawals":
            if self.withdraw_answer == "refused":
                return {"code": "429000", "msg": "Too many requests"}
            if self.withdraw_answer == "no id":
                self.history.append({"id": "w9", "currency": body["currency"], "chain": "bsc",
                                     "status": "PROCESSING", "address": body["toAddress"], "amount": body["amount"],
                                     "fee": "1", "walletTxId": None, "remark": body["remark"], "createdAt": 0})
                return ok({})
            self.history.append({"id": "w1", "currency": body["currency"], "chain": "bsc", "status": "PROCESSING",
                                 "address": body["toAddress"], "amount": body["amount"], "fee": "1",
                                 "walletTxId": None, "remark": body["remark"], "createdAt": 0})
            return ok({"withdrawalId": "w1"})
        if method == "GET" and path == "/api/v1/withdrawals":
            return ok({"currentPage": 1, "pageSize": 100, "totalNum": len(self.history), "totalPage": 1,
                       "items": self.history})
        if method == "GET" and path.startswith("/api/v1/withdrawals/"):
            item = dict(self.history[0])
            item["status"] = self.withdrawal_status
            item["walletTxId"] = "0x" + "77" * 32 if self.withdrawal_status == "SUCCESS" else None
            return ok(item)
        if method == "GET" and path == "/api/v3/deposit-addresses":
            return ok(self.addresses)
        if method == "POST" and path == "/api/v3/deposit-address/create":
            # KuCoin keeps one address a coin (the owner's session of 2026-10-04)
            return {"code": "110006", "msg": "Deposit address already exists."}
        if method == "GET" and path == "/api/v1/deposits":
            return ok({"currentPage": 1, "pageSize": 100, "totalNum": len(self.deposits), "totalPage": 1,
                       "items": self.deposits})
        raise AssertionError(f"unexpected {method} {endpoint}")


class Wallet:
    """``EvmTrader.transfer_token`` as a fake: what the chain would say."""

    def __init__(self, result: SwapResult) -> None:
        self.result, self.calls = result, []

    async def transfer_token(self, chain, token, to, amount_raw, notional_usd):
        self.calls.append((chain, token, to, amount_raw, notional_usd))
        return self.result


class Rpc:
    def __init__(self, status="0x1", found=True) -> None:
        self.status, self.found = status, found

    async def receipt(self, chain, tx_hash):
        if not self.found:
            return None
        return {"status": self.status, "transactionHash": tx_hash, "blockNumber": "0x64"}


async def no_sleep(seconds):
    return None


def executor(tmp_path, kucoin: KuCoin, armed=True, wallet=None, max_transfer=250.0):
    rails = SafetyRails(tmp_path / "live", armed=armed, max_transfer_usd=max_transfer)
    trader = KuCoinTrader(kucoin, CREDS, armed=armed, rails=rails if armed else None)
    store = Store(tmp_path / "s.db")
    run = TransferExecutor(store=store, funds=KuCoinFunds(trader), evm=wallet or Wallet(SwapResult()), rpc=Rpc(),
                           rails=rails, wallet_address=WALLET, sleep=no_sleep)
    return run, store, rails


def test_a_withdrawal_is_written_down_sent_once_and_followed_to_the_wallet(tmp_path):
    kucoin = KuCoin()
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100.1234567"), 100.12, "float"))
    assert t["status"] == SENT and t["kucoin_id"] == "w1"
    posts = [r for r in kucoin.requests if r[0] == "POST"]
    assert len(posts) == 1
    body = posts[0][2]
    assert body == {"currency": "USDT", "toAddress": WALLET, "amount": "100.123456", "withdrawType": "ADDRESS",
                    "chain": "bsc", "isInner": False, "remark": t["remark"], "feeDeductType": "INTERNAL"}
    audit = [json.loads(line) for line in rails.audit_path.read_text().splitlines()]
    assert [a.get("stage") for a in audit if a["event"] == "withdraw"] == ["intent", "sent"]
    assert [(h["from"], h["to"]) for h in t["history"]] == [("planned", "sending"), ("sending", "sent")]
    t = asyncio.run(run.advance(t))
    # KuCoin's SUCCESS is followed by the receipt in the same look: never a
    # round counted both in the wallet and in transit
    assert t["status"] == CREDITED and t["tx_hash"] == "0x" + "77" * 32
    assert [h["to"] for h in t["history"]][-2:] == ["confirmed", "credited"]
    assert store.transfers([CREDITED])[0]["id"] == t["id"]
    store.close()
    # not mined yet where we look: confirmed, and in transit until it is
    run, store, rails = executor(tmp_path / "later", KuCoin())
    run.rpc = Rpc(found=False)
    t = asyncio.run(run.advance(asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))))
    assert t["status"] == CONFIRMED
    store.close()


@pytest.mark.parametrize("kucoin, amount, why", [
    (KuCoin(withdraw_enabled=False), "100", "closed"),
    (KuCoin(), "5", "minimum"),
])
def test_a_withdrawal_kucoin_would_refuse_is_never_sent(tmp_path, kucoin, amount, why):
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal(amount), float(amount), "float"))
    assert t["status"] == FAILED and why in t["reason"]
    assert not [r for r in kucoin.requests if r[0] == "POST"]
    store.close()


def test_the_rails_cap_a_transfer(tmp_path):
    kucoin = KuCoin()
    run, store, rails = executor(tmp_path, kucoin, max_transfer=50.0)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == FAILED and "per-transfer cap" in t["reason"]
    assert not [r for r in kucoin.requests if r[0] == "POST"]
    store.close()


def test_a_lost_answer_is_found_by_its_remark_and_not_sent_again(tmp_path):
    kucoin = KuCoin(withdraw_answer="lost")   # the POST's answer never arrives
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == UNCERTAIN, "nothing in the history: it stays uncertain"
    assert rails.is_halted()[0] and "never sent again" in rails.is_halted()[1]
    assert len([r for r in kucoin.requests if r[0] == "POST"]) == 1
    # had KuCoin listed it, the lookup would have found it
    kucoin.history.append({"id": "w9", "address": WALLET, "amount": "100", "remark": t["remark"],
                           "status": "PROCESSING"})
    found = asyncio.run(run.resolve_withdrawal(t))
    assert found["status"] == SENT and found["kucoin_id"] == "w9"
    assert len([r for r in kucoin.requests if r[0] == "POST"]) == 1
    store.close()


def test_a_refusal_that_proves_nothing_was_created_fails_without_a_halt(tmp_path):
    kucoin = KuCoin(withdraw_answer="refused")
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == FAILED and "refused" in t["reason"]
    assert not rails.is_halted()[0]
    store.close()


def test_unarmed_nothing_is_sent(tmp_path):
    kucoin = KuCoin()
    run, store, rails = executor(tmp_path, kucoin, armed=False)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == REHEARSED and t["request"]["amount"] == "100"
    assert not [r for r in kucoin.requests if r[0] == "POST"]
    store.close()


def test_a_deposit_goes_to_the_trading_address_and_is_credited_by_its_hash(tmp_path):
    tx = "0x" + "99" * 32
    kucoin = KuCoin(deposits=[{"currency": "USDT", "status": "SUCCESS", "walletTxId": tx, "amount": "40",
                               "fee": "0"}])
    wallet = Wallet(SwapResult(tx_hash=tx, sent=True, mined=True, succeeded=True, block_number=7))
    run, store, rails = executor(tmp_path, kucoin, wallet=wallet)
    t = asyncio.run(run.deposit("USDT", USDT, 18, Decimal("40"), 40.0, "float"))
    assert t["status"] == CONFIRMED and t["address"] == KUCOIN_DEPOSIT
    assert wallet.calls == [("bsc", USDT, KUCOIN_DEPOSIT, 40 * 10**18, 40.0)]
    t = asyncio.run(run.advance(t))
    assert t["status"] == CREDITED
    assert store.meta("deposit_addresses") == {"USDT": KUCOIN_DEPOSIT}
    store.close()


def test_usdt_comes_in_through_the_funding_address_when_there_is_no_trading_one(tmp_path):
    # the owner's session of 2026-10-04: the account's one USDT address
    # credits Funding (it once took USDT in on the site), and KuCoin refuses
    # a Trading one (110006); the trader sweeps Funding's USDT to Trading
    main = "0x" + "ee" * 20
    kucoin = KuCoin(addresses=[{"address": main, "memo": "", "chainId": "bsc", "to": "MAIN", "currency": "USDT"}])
    run, store, rails = executor(tmp_path, kucoin)
    assert asyncio.run(run.funds.deposit_address("USDT")) == main
    assert not [r for r in kucoin.requests if r[0] == "POST"], "nothing created"
    store.close()


def test_a_token_never_comes_in_through_a_funding_address(tmp_path):
    from arbsim.live.kucoin_trade import OrderRejected, OrderUncertain

    main = "0x" + "ee" * 20
    kucoin = KuCoin(addresses=[{"address": main, "memo": "", "chainId": "bsc", "to": "MAIN", "currency": "WOD"}])
    run, store, rails = executor(tmp_path, kucoin)
    with pytest.raises((OrderRejected, OrderUncertain), match="110006"):   # no address: the deposit is not sent
        asyncio.run(run.funds.deposit_address("WOD"))
    store.close()


@pytest.mark.parametrize("result, status", [
    (SwapResult(sent=True, unknown=True, tx_hash="0x" + "11" * 32, reason="no receipt"), UNCERTAIN),
    (SwapResult(sent=True, mined=True, succeeded=False, tx_hash="0x" + "12" * 32, reason="reverted"), FAILED),
    (SwapResult(sent=False, reason="not armed", rehearsed=[{"tx_hash": "0x" + "13" * 32}]), REHEARSED),
    (SwapResult(sent=False, reason="deposit reverts on estimate"), FAILED),
])
def test_what_the_chain_says_about_a_deposit(tmp_path, result, status):
    run, store, rails = executor(tmp_path, KuCoin(), wallet=Wallet(result))
    t = asyncio.run(run.deposit("USDT", USDT, 18, Decimal("40"), 40.0, "float"))
    assert t["status"] == status
    store.close()


def test_a_deposit_kucoin_holds_back_halts(tmp_path):
    tx = "0x" + "98" * 32
    kucoin = KuCoin(deposits=[{"currency": "USDT", "status": "TRM_MGT_REJECTED", "walletTxId": tx}])
    run, store, rails = executor(tmp_path, kucoin, wallet=Wallet(SwapResult(tx_hash=tx, sent=True, mined=True,
                                                                            succeeded=True)))
    t = asyncio.run(run.deposit("USDT", USDT, 18, Decimal("40"), 40.0, "float"))
    t = asyncio.run(run.advance(t))
    assert t["status"] == UNCERTAIN and rails.is_halted()[0]
    store.close()


def test_matching_kucoins_records():
    items = [{"remark": "arbsimx", "address": WALLET.upper().replace("0X", "0x"), "amount": "100.000000"},
             {"remark": "arbsimx", "address": "0x" + "00" * 20, "amount": "100"}]
    assert find_withdrawal(items, "arbsimx", WALLET, Decimal("100")) is items[0]
    assert find_withdrawal(items, "other", WALLET, Decimal("100")) is None
    assert find_deposit([{"walletTxId": "0xABC@3"}], "0xabc") is not None


# -- the rotation -------------------------------------------------------------------


FACTS = {"WOD": CurrencyFacts(True, True, Decimal(90), Decimal(180)),
         "USDT": CurrencyFacts(True, True, Decimal(1), Decimal(10)),
         "BNB": CurrencyFacts(True, True, Decimal("0.0005"), Decimal("0.002"))}
WOD_TARGET = SideTarget("WOD", wallet_target=Decimal(6000), kucoin_target=Decimal(6000), floor=Decimal(3000),
                        price_usd=0.0057, token="0xwod", purpose="kucoin:WOD-USDT:bsc:0xp")


def test_a_wallet_side_low_long_enough_is_refilled_from_kucoin():
    intents = rotation([WOD_TARGET], {"WOD": Decimal(1000)}, {"WOD": Decimal(11000)}, FACTS, set(),
                       {"wallet:WOD": 0.0}, now=700.0, patience_s=600.0, max_transfer_usd=250.0)
    assert len(intents) == 1 and intents[0].kind == WITHDRAW
    assert intents[0].amount == Decimal(5000 + 90)   # to its target, the fee on top
    early = rotation([WOD_TARGET], {"WOD": Decimal(1000)}, {"WOD": Decimal(11000)}, FACTS, set(),
                     {"wallet:WOD": 300.0}, now=700.0, patience_s=600.0, max_transfer_usd=250.0)
    assert early == [], "not low for long enough: a cycle the other way may refill it"


def test_a_kucoin_side_low_is_refilled_by_a_deposit():
    intents = rotation([WOD_TARGET], {"WOD": Decimal(10000)}, {"WOD": Decimal(500)}, FACTS, set(),
                       {"kucoin:WOD": 0.0}, now=700.0, patience_s=600.0, max_transfer_usd=250.0)
    assert intents[0].kind == DEPOSIT and intents[0].amount == Decimal(5500)


def test_nothing_moves_that_kucoin_would_refuse_or_the_cap_forbids():
    busy = rotation([WOD_TARGET], {"WOD": Decimal(0)}, {"WOD": Decimal(11000)}, FACTS, {"WOD"},
                    {"wallet:WOD": 0.0}, now=700.0, patience_s=0.0, max_transfer_usd=250.0)
    assert busy == []
    thin = rotation([WOD_TARGET], {"WOD": Decimal(0)}, {"WOD": Decimal(3100)}, FACTS, set(),
                    {"wallet:WOD": 0.0}, now=700.0, patience_s=0.0, max_transfer_usd=250.0)
    assert thin == [], "KuCoin can spare 100, under the 180 minimum"
    capped = rotation([WOD_TARGET], {"WOD": Decimal(0)}, {"WOD": Decimal(50000)}, FACTS, set(),
                      {"wallet:WOD": 0.0}, now=700.0, patience_s=0.0, max_transfer_usd=10.0)
    assert capped[0].usd <= 10.0 + 1e-9


def test_gas_money_is_only_ever_withdrawn():
    bnb = SideTarget("BNB", wallet_target=Decimal("0.004"), kucoin_target=Decimal(0), floor=Decimal("0.002"),
                     price_usd=770.0, deposit=False)
    intents = rotation([bnb], {"BNB": Decimal("0.001")}, {"BNB": Decimal("0.01")}, FACTS, set(), {}, now=0.0,
                       patience_s=0.0, max_transfer_usd=250.0)
    assert intents[0].kind == WITHDRAW and intents[0].amount == Decimal("0.0035")
    assert rotation([bnb], {"BNB": Decimal("0.01")}, {"BNB": Decimal(0)}, FACTS, set(), {}, now=0.0,
                    patience_s=0.0, max_transfer_usd=250.0) == []


def test_lows_are_tracked_from_when_they_began():
    lows = track_lows([WOD_TARGET], {"WOD": Decimal(1000)}, {"WOD": Decimal(9000)}, {}, now=5.0)
    assert lows == {"wallet:WOD": 5.0}
    lows = track_lows([WOD_TARGET], {"WOD": Decimal(1000)}, {"WOD": Decimal(9000)}, lows, now=9.0)
    assert lows == {"wallet:WOD": 5.0}
    assert track_lows([WOD_TARGET], {"WOD": Decimal(4000)}, {"WOD": Decimal(9000)}, lows, now=12.0) == {}


def test_the_owner_closes_an_uncertain_transfer_with_a_note(tmp_path, capsys):
    from decimal import Decimal as D

    from scripts import multi_transfers
    from arbsim.multi.store import Store
    from arbsim.multi.transfers import new_transfer

    db = tmp_path / "s.db"
    store = Store(db)
    lost = new_transfer("withdraw", "USDT", D("50"), 50.0, "float", 1000.0)
    lost.update(status="uncertain", reason="no clear answer")
    done = new_transfer("deposit", "WOD", D("1000"), 5.6, "WOD back", 1001.0)
    done.update(status="credited")
    store.save_transfer(lost)
    store.save_transfer(done)
    store.close()
    assert multi_transfers.main(["--db", str(db)]) == 0
    assert "OPEN (1)" in capsys.readouterr().out
    assert multi_transfers.main(["--db", str(db), "--resolve", lost["id"][:8], "--as", "failed"]) == 1, \
        "a note is required"
    assert multi_transfers.main(["--db", str(db), "--resolve", done["id"][:8], "--as", "failed", "--note", "x"]) == 1
    assert multi_transfers.main(["--db", str(db), "--resolve", lost["id"][:8], "--as", "failed",
                                 "--note", "not in KuCoin's withdrawal history by its remark"]) == 0
    store = Store(db)
    (closed,) = [t for t in store.transfers() if t["id"] == lost["id"]]
    store.close()
    assert closed["status"] == "failed" and "withdrawal history" in closed["reason"]
    assert closed["history"][-1]["from"] == "uncertain" and closed["history"][-1]["to"] == "failed"


def test_a_shortfall_in_funding_is_moved_from_trading_first(tmp_path):
    """KuCoin's site withdraws from Funding; the trader keeps its USDT in
    Trading.  The shortfall moves across, the quota is read again, then the
    withdrawal goes; with nothing to move, nothing is sent."""
    kucoin = KuCoin(available="50", trading="300")
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == SENT and t["moved_from_trading"] == "50"
    posts = [r for r in kucoin.requests if r[0] == "POST"]
    assert [r[1] for r in posts] == ["/api/v3/accounts/universal-transfer", "/api/v3/withdrawals"]
    assert posts[0][2]["fromAccountType"] == "TRADE" and posts[0][2]["toAccountType"] == "MAIN"
    store.close()
    empty = KuCoin(available="50", trading="0")
    run, store, rails = executor(tmp_path / "empty", empty)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == FAILED and "could not be moved from Trading" in t["reason"]
    assert [r[1] for r in empty.requests if r[0] == "POST"] == ["/api/v3/accounts/universal-transfer"]
    store.close()


def test_an_accepted_withdrawal_without_its_id_is_looked_up_not_sent_again(tmp_path):
    kucoin = KuCoin(withdraw_answer="no id")
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == SENT and t["kucoin_id"] == "w9", "found in the history by its remark"
    assert len([r for r in kucoin.requests if r[0] == "POST"]) == 1
    store.close()


def test_a_transfer_a_stopped_run_left_behind_is_settled_or_halts(tmp_path):
    from arbsim.multi.transfers import PLANNED, SENDING, new_transfer

    kucoin = KuCoin()
    run, store, rails = executor(tmp_path, kucoin)
    planned = new_transfer(WITHDRAW, "USDT", Decimal("50"), 50.0, "float", 0.0, address=WALLET)
    planned["status"] = PLANNED
    store.save_transfer(planned)
    assert asyncio.run(run.advance(planned))["status"] == FAILED, "planned: nothing was sent"
    # a withdrawal stopped while sending, which KuCoin did take: found by its remark
    sending = new_transfer(WITHDRAW, "USDT", Decimal("50"), 50.0, "float", 0.0, address=WALLET)
    sending["status"] = SENDING
    kucoin.history.append({"id": "w5", "currency": "USDT", "chain": "bsc", "status": "PROCESSING",
                           "address": WALLET, "amount": "50", "fee": "1", "walletTxId": None,
                           "remark": sending["remark"], "createdAt": 0})
    store.save_transfer(sending)
    found = asyncio.run(run.advance(sending))
    assert found["status"] == SENT and found["kucoin_id"] == "w5" and not rails.is_halted()[0]
    # a deposit stopped while sending, its hash never written down: a halt
    deposit = new_transfer(DEPOSIT, "WOD", Decimal("1000"), 5.6, "back", 0.0, token="0x" + "01" * 20)
    deposit["status"] = SENDING
    store.save_transfer(deposit)
    left = asyncio.run(run.advance(deposit))
    halted, why = rails.is_halted()
    assert left["status"] == UNCERTAIN and halted and "audit log" in why
    store.close()


def test_a_deposit_at_the_cap_is_sent_with_its_rounded_dollars(tmp_path):
    wallet = Wallet(SwapResult(sent=True, succeeded=True, tx_hash="0x" + "99" * 32, block_number=123))
    run, store, rails = executor(tmp_path, KuCoin(), wallet=wallet, max_transfer=100.0)
    t = asyncio.run(run.deposit("USDT", USDT, 18, Decimal("100"), 100.00000000000001, "float"))
    assert t["status"] == CONFIRMED and wallet.calls[0][4] == 100.0
    assert run.min_block == 123, "the wallet is read no older than our deposit"
    store.close()


def test_a_credited_withdrawal_raises_the_block_the_wallet_is_read_at(tmp_path):
    kucoin = KuCoin()
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    t = asyncio.run(run.advance(asyncio.run(run.advance(t))))
    assert t["status"] == CREDITED and run.min_block == 100
    store.close()



def test_a_dry_run_settles_nothing_on_a_shared_state_file(tmp_path):
    from arbsim.multi.transfers import PLANNED, new_transfer

    run, store, rails = executor(tmp_path, KuCoin(), armed=False)
    planned = new_transfer(WITHDRAW, "USDT", Decimal("50"), 50.0, "float", 0.0, address=WALLET)
    planned["status"] = PLANNED
    store.save_transfer(planned)                       # an armed run's record, mid-send
    assert asyncio.run(run.advance_all()) == []
    assert store.transfers()[0]["status"] == PLANNED
    store.close()



def test_money_a_withdrawal_may_have_left_in_funding_is_on_its_record(tmp_path):
    # KuCoin fails a withdrawal it had accepted: its refund is due back
    kucoin = KuCoin(withdrawal_status="FAILURE")
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.advance(asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))))
    assert t["status"] == FAILED and t["refund_expected"] == "100"
    assert [d["id"] for d in run.returns_due()] == [t["id"]]
    run.mark_moved_back(t, Decimal(100), "moved back")
    assert run.returns_due() == []
    store.close()
    # the move to Funding had no clear answer and the withdrawal was not sent:
    # the record says it may be there
    unclear = KuCoin(available="50", trading="300")
    run, store, rails = executor(tmp_path / "unclear", unclear)

    async def lost(*args, **kwargs):
        from arbsim.live.kucoin_trade import OrderUncertain
        raise OrderUncertain("read timed out")

    run.funds.flex_transfer = lost
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float"))
    assert t["status"] == FAILED and t["moved_from_trading"] == "50"
    assert [d["id"] for d in run.returns_due()] == [t["id"]]
    store.close()



def test_a_withdrawal_does_not_take_the_owners_own_funding_coins(tmp_path):
    # Funding holds 400 of the owner's USDT; the trader's 300 are in Trading
    kucoin = KuCoin(available="400", trading="300")
    run, store, rails = executor(tmp_path, kucoin)
    t = asyncio.run(run.withdraw("USDT", Decimal("100"), 100.0, "float", funding_before=Decimal(400)))
    assert t["status"] == SENT and t["moved_from_trading"] == "100" and t["funding_before"] == "400"
    assert kucoin.trading == "200", "the 100 came from the trader's Trading account"
    store.close()
