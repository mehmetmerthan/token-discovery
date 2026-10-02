"""Step 5: the system's own funds, moved between KuCoin and the wallet.

Two jobs: placing a funded route's inventory (KuCoin buys it; half goes to
the wallet), and rotation -- every cycle moves the token one way and USDT
the other, so a route that trades mostly one way empties a side.  A side
below one trade's worth for longer than ``patience_s`` is refilled from the
other, in one batch (the old simulator's rotation waited the same way,
``arbsim/sim/portfolio.py``).

Each transfer is a persisted state machine, written to the store at every
change and before the step that follows it::

    planned -> sending -> sent -> confirmed -> credited
                      \\-> failed            (nothing moved, or KuCoin said so)
                      \\-> uncertain         (a halt: the owner looks first)

*A withdrawal* (KuCoin -> wallet) is ``POST /api/v3/withdrawals``, which has
no client id: each carries a unique ``remark``, written down before the
request.  An answer that does not prove a refusal is looked up in KuCoin's
withdrawal history by that remark; found, it is sent; not found, it stays
uncertain and the rails halt.  It is never sent again.  Sent becomes
confirmed when KuCoin reports SUCCESS with the chain transaction, credited
when that transaction is mined in our favour.

*A deposit* (wallet -> KuCoin) is an ERC-20 transfer to the address KuCoin
gives for the currency on BSC with ``to: trade``, so it is credited where
the hedges trade from.  ``EvmTrader.transfer_token`` builds and signs it,
writes its hash to the audit log before sending, sends it privately and
waits for the receipt; a send of unknown fate halts there.  Mined, it is
confirmed; credited when KuCoin's deposit history shows its hash as SUCCESS.

Every transfer clears the rails first (``kind=transfer``: the halt, arming,
the daily loss limit, the day's order count, the per-transfer cap), and
withdraws only to the configured wallet.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from ..live import journal
from ..live.kucoin_trade import OrderRejected, OrderUncertain, format_decimal, to_decimal
from ..live.once import raw_from_units
from ..live.safety import TRANSFER, LimitBreached, TradingHalted
from .funds import REMARK_PREFIX, find_deposit, find_withdrawal

logger = logging.getLogger(__name__)

WITHDRAW = "withdraw"
DEPOSIT = "deposit"

PLANNED = "planned"
SENDING = "sending"
SENT = "sent"
CONFIRMED = "confirmed"
CREDITED = "credited"
FAILED = "failed"
UNCERTAIN = "uncertain"
REHEARSED = "rehearsed"
OPEN = (PLANNED, SENDING, SENT, CONFIRMED, UNCERTAIN)

LOOKUPS = 3
LOOKUP_DELAY_S = 10.0
"""An answer in doubt is looked for three times, ten seconds apart: KuCoin
lists a withdrawal as soon as it exists."""
STUCK_AFTER_S = 2 * 3600.0
"""A transfer not credited within two hours halts: the owner looks."""


def floor_to(amount: Decimal, places: int) -> Decimal:
    with localcontext() as context:
        context.prec = 80
        step = Decimal(1).scaleb(-int(places))
        return (to_decimal(amount) / step).to_integral_value(rounding=ROUND_FLOOR) * step


def new_transfer(kind: str, currency: str, amount: Decimal, usd: float, purpose: str, now: float, *,
                 address: str = "", token: str = "", decimals: int = 18) -> dict:
    transfer_id = uuid.uuid4().hex
    return {
        "id": transfer_id, "kind": kind, "currency": currency.upper(), "amount": format_decimal(amount),
        "usd": round(float(usd), 6), "purpose": purpose, "address": address, "token": token, "decimals": decimals,
        "status": PLANNED, "remark": f"{REMARK_PREFIX}{transfer_id[:12]}", "kucoin_id": "", "tx_hash": "",
        "fee": "", "reason": "", "created_at": now, "updated_at": now, "sent_at": None, "credited_at": None,
        "history": [],
    }


class TransferExecutor:
    """Carries out transfers and follows them to the end, one state at a time.

    ``funds`` is a ``KuCoinFunds``; ``evm`` an ``EvmTrader`` for the wallet;
    ``rpc`` reads receipts; ``rails`` the trader's ``SafetyRails``.  Unarmed,
    every check runs and nothing is sent: a withdrawal returns the request
    it would make, a deposit the signed transaction (``rehearsed``)."""

    def __init__(self, *, store, funds, evm, rpc, rails, wallet_address: str, chain: str = "bsc",
                 clock=time.time, sleep=asyncio.sleep) -> None:
        self.store, self.funds, self.evm, self.rpc, self.rails = store, funds, evm, rpc, rails
        self.wallet_address = wallet_address
        self.chain = chain
        self.clock, self.sleep = clock, sleep
        self.min_block = 0
        """The latest block a transfer of ours was seen mined in: the trader
        reads the wallet no older than this (a lagging node would still show
        the wallet before it, and the rotation would move the money again)."""

    # -- the record ----------------------------------------------------------------

    def save(self, transfer: dict, **changes) -> dict:
        now = self.clock()
        if "status" in changes and changes["status"] != transfer.get("status"):
            transfer["history"] = list(transfer.get("history") or []) + [
                {"t": round(now, 3), "from": transfer.get("status"), "to": changes["status"],
                 "reason": changes.get("reason", "")}]
        transfer.update(changes)
        transfer["updated_at"] = now
        self.store.save_transfer(transfer)
        # The session's journal holds every state too, for the report and the owner.
        journal.event("transfer", **{k: v for k, v in transfer.items() if k != "history"})
        return transfer

    def open_transfers(self) -> list[dict]:
        return self.store.transfers(OPEN)

    def busy(self, currency: str) -> bool:
        """A currency with a transfer still on its way moves nothing else."""
        return any(t["currency"] == currency.upper() for t in self.open_transfers())

    def _clear(self, transfer: dict) -> str:
        """The rails' word on this transfer: "" to go on, or why not."""
        try:
            self.rails.check(transfer["usd"], kind=TRANSFER, rehearsal=not self.funds.armed)
        except (LimitBreached, TradingHalted) as exc:
            return str(exc)
        return ""

    # -- KuCoin -> wallet ------------------------------------------------------------

    async def withdraw(self, currency: str, amount: Decimal, usd: float, purpose: str,
                       funding_before: Decimal | None = None) -> dict:
        """Withdraw ``amount`` of ``currency`` on BSC to the wallet (KuCoin's
        fee comes off it).  ``funding_before`` is the Funding account's
        balance of it now: what the trader may later move back is only what
        is there above it."""
        now = self.clock()
        quotas = await self.funds.quotas(currency, self.chain)
        precision = int(quotas.get("precision") or 8)
        amount = floor_to(amount, precision)
        transfer = new_transfer(WITHDRAW, currency, amount, usd, purpose, now, address=self.wallet_address)
        if funding_before is not None:
            transfer["funding_before"] = format_decimal(funding_before)
        transfer["fee"] = str(quotas.get("withdrawMinFee") or "")
        problem = ""
        if not quotas.get("isWithdrawEnabled", False):
            problem = f"KuCoin's withdrawals of {currency} on {self.chain} are closed"
        elif amount <= 0 or amount < to_decimal(str(quotas.get("withdrawMinSize") or "0")):
            problem = f"{format_decimal(amount)} {currency} is under KuCoin's minimum {quotas.get('withdrawMinSize')}"
        elif amount <= to_decimal(str(quotas.get("withdrawMinFee") or "0")):
            problem = f"{format_decimal(amount)} {currency} does not cover the {quotas.get('withdrawMinFee')} fee"
        problem = problem or self._clear(transfer)
        if not problem:
            problem, moved = await self._make_available(currency, amount, quotas, precision,
                                                        funding_before or Decimal(0))
            if moved:
                transfer["moved_from_trading"] = format_decimal(moved)
        if problem:
            return self.save(transfer, status=FAILED, reason=f"not sent: {problem}")
        self.save(transfer, status=PLANNED)
        if self.funds.armed:
            intent = {"stage": "intent", "id": transfer["id"], "currency": currency, "amount": transfer["amount"],
                      "to": self.wallet_address, "remark": transfer["remark"], "usd": transfer["usd"]}
            if self.rails.record("withdraw", intent) is False or \
                    self.rails.note_order(transfer["usd"], kind=TRANSFER) is False:
                return self.save(transfer, status=FAILED, reason="not sent: the rails could not record it first")
        self.save(transfer, status=SENDING)
        try:
            answer = await self.funds.withdraw(currency, self.wallet_address, amount, transfer["remark"], self.chain)
        except OrderRejected as exc:
            # a refusal that proves nothing was created (a rate limit, a listed code)
            return self.save(transfer, status=FAILED, reason=f"refused: {exc}")
        except OrderUncertain as exc:
            self.save(transfer, status=UNCERTAIN, reason=f"no clear answer: {exc}")
            return await self.resolve_withdrawal(transfer)
        if answer.get("dry"):
            return self.save(transfer, status=REHEARSED, reason="not armed: the request was built, not sent",
                             request=answer.get("fields"))
        self.rails.record("withdraw", {"stage": "sent", "id": transfer["id"], "withdrawal_id": answer["withdrawalId"]})
        return self.save(transfer, status=SENT, kucoin_id=answer["withdrawalId"], sent_at=self.clock())

    async def _make_available(self, currency: str, amount: Decimal, quotas: dict,
                              precision: int, owners: Decimal = Decimal(0)) -> tuple[str, Decimal]:
        """Make ``amount`` withdrawable without the owner's own coins: what
        Funding already held before (``owners``) is not counted, and the
        rest is moved from the Trading account to Funding (FlexTransfers),
        then the quota is read again.  Returns (problem, moved).  (If KuCoin's
        quota counts Trading too, nothing moves and KuCoin chooses the coins.)"""
        available = to_decimal(str(quotas.get("availableAmount") or "0")) - owners
        if available >= amount:
            return "", Decimal(0)
        step = Decimal(1).scaleb(-precision)
        short = ((amount - available) / step).to_integral_value(rounding=ROUND_CEILING) * step
        try:
            answer = await self.funds.flex_transfer(currency, short, "TRADE", "MAIN", uuid.uuid4().hex)
        except (OrderRejected, OrderUncertain) as exc:
            # refused: nothing moved; unclear: it may have, and the record
            # says so, so the trader moves it back if it is in Funding
            maybe = short if isinstance(exc, OrderUncertain) else Decimal(0)
            return (f"KuCoin lets {format_decimal(available)} {currency} be withdrawn, {format_decimal(amount)} "
                    f"asked, and {format_decimal(short)} could not be moved from Trading to Funding ({exc})",
                    maybe)
        journal.event("withdraw_funding", currency=currency, moved=short, dry=bool(answer.get("dry")))
        if answer.get("dry"):
            return "", short  # unarmed: the move is rehearsed with the withdrawal
        again = await self.funds.quotas(currency, self.chain)
        now_available = to_decimal(str(again.get("availableAmount") or "0")) - owners
        if now_available < amount:
            return (f"KuCoin lets {format_decimal(now_available)} {currency} be withdrawn after moving "
                    f"{format_decimal(short)} from Trading, {format_decimal(amount)} asked"), short
        return "", short

    async def resolve_withdrawal(self, transfer: dict) -> dict:
        """Find a withdrawal whose request had no clear answer, by its remark.
        Never resent: not found, it stays uncertain and the rails halt."""
        start_ms = int((transfer["created_at"] - 120.0) * 1000)
        amount = to_decimal(transfer["amount"])
        for attempt in range(LOOKUPS):
            await self.sleep(LOOKUP_DELAY_S)
            try:
                items = await self.funds.withdrawals(transfer["currency"], start_ms)
            except (OrderRejected, OrderUncertain) as exc:
                logger.warning("withdrawal history unread (%s): %s", transfer["id"], exc)
                continue
            found = find_withdrawal(items, transfer["remark"], transfer["address"], amount)
            if found is not None:
                self.rails.record("withdraw", {"stage": "found", "id": transfer["id"], "withdrawal_id": found.get("id")})
                return self.save(transfer, status=SENT, kucoin_id=str(found.get("id") or ""), sent_at=self.clock(),
                                 reason=f"found in KuCoin's history after: {transfer['reason']}")
        note = (f"withdrawal {transfer['id']} of {transfer['amount']} {transfer['currency']} (remark "
                f"{transfer['remark']}) had no clear answer and is not in KuCoin's history: look it up there "
                "before anything else; it is never sent again")
        self.rails.halt(note)
        return self.save(transfer, status=UNCERTAIN, reason=note)

    # -- wallet -> KuCoin ------------------------------------------------------------------

    async def deposit(self, currency: str, token: str, decimals: int, amount: Decimal, usd: float,
                      purpose: str) -> dict:
        """Send ``amount`` of ``currency`` from the wallet to KuCoin's Trading
        account, through its deposit address for BSC."""
        now = self.clock()
        transfer = new_transfer(DEPOSIT, currency, amount, usd, purpose, now, token=token, decimals=decimals)
        try:
            address = await self.deposit_address(currency)
        except (OrderRejected, OrderUncertain) as exc:
            return self.save(transfer, status=FAILED, reason=f"not sent: no deposit address ({exc})")
        transfer["address"] = address
        amount_raw = raw_from_units(to_decimal(amount), decimals)
        problem = self._clear(transfer) or ("" if amount_raw > 0 else "nothing to send")
        if problem:
            return self.save(transfer, status=FAILED, reason=f"not sent: {problem}")
        self.save(transfer, status=SENDING)
        try:
            # the rounded dollars the rails were cleared with: an unrounded
            # $100.00000000000001 is over a $100 cap and would be refused
            result = await self.evm.transfer_token(self.chain, token, address, amount_raw, transfer["usd"])
        except Exception as exc:  # noqa: BLE001 - EvmTrader raises only before anything is sent
            return self.save(transfer, status=FAILED, reason=f"not sent: {type(exc).__name__}: {exc}")
        tx_hash = result.tx_hash or ((result.rehearsed or [{}])[0].get("tx_hash") if result.rehearsed else "")
        if not result.sent:
            if result.reason == "not armed":
                return self.save(transfer, status=REHEARSED, tx_hash=tx_hash or "",
                                 reason="not armed: built and signed, not sent")
            return self.save(transfer, status=FAILED, reason=f"not sent: {result.reason}")
        if result.unknown:
            # EvmTrader has written it down and halted the rails
            return self.save(transfer, status=UNCERTAIN, tx_hash=tx_hash, sent_at=self.clock(), reason=result.reason)
        if not result.succeeded:
            return self.save(transfer, status=FAILED, tx_hash=tx_hash, sent_at=self.clock(),
                             reason=f"reverted on chain: {result.reason}")
        self.min_block = max(self.min_block, int(result.block_number or 0))
        return self.save(transfer, status=CONFIRMED, tx_hash=tx_hash, sent_at=self.clock(),
                         block=int(result.block_number or 0), reason=f"mined in block {result.block_number}")

    async def deposit_address(self, currency: str) -> str:
        """KuCoin's Trading-account address for ``currency`` on BSC, kept once read."""
        known = dict(self.store.meta("deposit_addresses") or {})
        address = known.get(currency.upper())
        if address:
            return address
        address = await self.funds.deposit_address(currency, self.chain)
        if not (address.startswith("0x") and len(address) == 42):
            raise OrderRejected(f"KuCoin gave {address!r} as {currency}'s BSC deposit address")
        known[currency.upper()] = address
        self.store.set_meta("deposit_addresses", known)
        return address

    # -- following them to the end --------------------------------------------------------

    async def advance(self, transfer: dict) -> dict:
        """One look at an open transfer; returns it as it now stands."""
        status, kind = transfer["status"], transfer["kind"]
        # A run does one transfer at a time and finishes it before the next
        # round, so a record still planned or sending was left by a run that
        # was stopped in the middle of it.
        if status == PLANNED:
            return self.save(transfer, status=FAILED, reason="interrupted before sending: nothing was sent")
        if status == SENDING:
            return await self.interrupted(transfer)
        if status == UNCERTAIN and kind == WITHDRAW and not transfer.get("kucoin_id"):
            return await self.resolve_withdrawal(transfer)
        if status in (SENT, CONFIRMED) and self.clock() - float(transfer.get("sent_at") or transfer["created_at"]) \
                > STUCK_AFTER_S:
            note = (f"{kind} {transfer['id']} of {transfer['amount']} {transfer['currency']} is not credited "
                    f"after {STUCK_AFTER_S / 3600:.0f} h (KuCoin id {transfer.get('kucoin_id') or '-'}, tx "
                    f"{transfer.get('tx_hash') or '-'})")
            self.rails.halt(note)
            return self.save(transfer, status=UNCERTAIN, reason=note)
        if kind == WITHDRAW and status == SENT:
            item = await self.funds.withdrawal(transfer["kucoin_id"])
            state = str(item.get("status") or "")
            if state == "SUCCESS" and item.get("walletTxId"):
                transfer = self.save(transfer, status=CONFIRMED, tx_hash=str(item["walletTxId"]).split("@")[0],
                                     fee=str(item.get("fee") or transfer.get("fee") or ""))
                # usually mined already: credited in the same look, so the
                # money is never counted in the wallet and in transit at once
                return await self.advance(transfer)
            if state == "FAILURE":
                # KuCoin gives a failed withdrawal back to the account it drew on
                return self.save(transfer, status=FAILED, refund_expected=transfer["amount"],
                                 reason=f"KuCoin: {item.get('failureReason')} "
                                        f"{item.get('failureReasonMsg') or ''}".strip())
            return self.save(transfer, kucoin_status=state)
        if kind == WITHDRAW and status == CONFIRMED:
            receipt = await self.rpc.receipt(self.chain, transfer["tx_hash"])
            if receipt and str(receipt.get("status")) in ("0x1", "1"):
                block = int(str(receipt.get("blockNumber") or "0x0"), 16)
                self.min_block = max(self.min_block, block)
                return self.save(transfer, status=CREDITED, credited_at=self.clock(), block=block)
            return transfer
        if kind == DEPOSIT and status == CONFIRMED:
            items = await self.funds.deposits(transfer["currency"], int((transfer["created_at"] - 120.0) * 1000))
            found = find_deposit(items, transfer["tx_hash"])
            if found is None:
                return transfer
            state = str(found.get("status") or "")
            if state == "SUCCESS":
                return self.save(transfer, status=CREDITED, credited_at=self.clock(), fee=str(found.get("fee") or ""))
            if state in ("FAILURE", "TRM_MGT_REJECTED"):
                note = f"KuCoin did not credit deposit {transfer['tx_hash']} ({state}): the funds are held there"
                self.rails.halt(note)
                return self.save(transfer, status=UNCERTAIN, reason=note)
            return self.save(transfer, kucoin_status=state)
        return transfer

    async def interrupted(self, transfer: dict) -> dict:
        """A transfer whose send a stopped run left unanswered.  A withdrawal
        is looked up by its remark (found: followed; not found: a halt).  A
        deposit is looked up by its hash; without one written down, the
        audit log holds it, and the owner looks."""
        if transfer["kind"] == WITHDRAW:
            transfer = self.save(transfer, status=UNCERTAIN, reason="the run stopped while sending it")
            return await self.resolve_withdrawal(transfer)
        tx_hash = transfer.get("tx_hash") or ""
        receipt = await self.rpc.receipt(self.chain, tx_hash) if tx_hash else None
        if receipt:
            if str(receipt.get("status")) in ("0x1", "1"):
                block = int(str(receipt.get("blockNumber") or "0x0"), 16)
                self.min_block = max(self.min_block, block)
                return self.save(transfer, status=CONFIRMED, sent_at=self.clock(), block=block,
                                 reason="found mined after the run that sent it stopped")
            return self.save(transfer, status=FAILED, reason="reverted on chain (found after the run stopped)")
        seen = f"its transaction {tx_hash} is not found" if tx_hash else "no hash was written to its record"
        note = (f"deposit {transfer['id']} of {transfer['amount']} {transfer['currency']} was being sent when the "
                f"run stopped and {seen}: the audit log (live_status) holds the transaction; look it up on chain "
                "before anything else, then close it with multi_transfers --resolve")
        self.rails.halt(note)
        return self.save(transfer, status=UNCERTAIN, reason=note)

    def returns_due(self) -> list[dict]:
        """Withdrawals not sent or failed whose money may wait in Funding: a
        shortfall moved from Trading for them, or KuCoin's refund."""
        return [t for t in self.store.transfers([FAILED])
                if t["kind"] == WITHDRAW and not t.get("moved_back")
                and (t.get("moved_from_trading") or t.get("refund_expected"))]

    def mark_moved_back(self, transfer: dict, amount: Decimal, note: str) -> dict:
        return self.save(transfer, moved_back=format_decimal(amount), moved_back_note=note)

    async def advance_all(self) -> list[dict]:
        """Every open transfer, one look each -- by an armed run only: a dry
        run on the same state file must not settle the armed run's records."""
        if not self.funds.armed:
            return []
        out = []
        for transfer in self.open_transfers():
            try:
                out.append(await self.advance(transfer))
            except (OrderRejected, OrderUncertain) as exc:
                logger.warning("transfer %s not advanced: %s", transfer["id"], exc)
                out.append(transfer)
        return out


# -- what to move: the rotation, a pure function ------------------------------------------


@dataclass
class SideTarget:
    """What one currency should hold on each venue, and when a side is low."""

    currency: str
    wallet_target: Decimal
    kucoin_target: Decimal
    floor: Decimal
    """One trade's worth: a side under it cannot fund the next cycle."""
    price_usd: float
    token: str = ""
    """The ERC-20 contract, for a deposit; "" for the chain's own coin."""
    decimals: int = 18
    purpose: str = ""
    deposit: bool = True
    """False for a currency only ever withdrawn (BNB for gas)."""


@dataclass
class CurrencyFacts:
    """KuCoin's word on moving a currency on BSC, read before planning."""

    withdraw_enabled: bool
    deposit_enabled: bool
    withdraw_fee: Decimal
    withdraw_min: Decimal
    deposit_min: Decimal = Decimal(0)
    contract: str = ""
    """The contract KuCoin credits on BSC ("" for the chain's own coin): a
    token sent from another contract is not credited."""


@dataclass
class Intent:
    kind: str
    currency: str
    amount: Decimal
    usd: float
    purpose: str
    reason: str
    token: str = ""
    decimals: int = 18


def rotation(targets: list[SideTarget], wallet: dict[str, Decimal], kucoin: dict[str, Decimal],
             facts: dict[str, CurrencyFacts], busy: set[str], low_since: dict[str, float], now: float,
             patience_s: float, max_transfer_usd: float) -> list[Intent]:
    """The transfers that refill a side below its floor from the other.

    A side must have been low for ``patience_s``: a cycle the other way may
    refill it for free.  The batch is what brings the low side to its
    target, no more than the other side can spare above its own floor, at
    most ``max_transfer_usd``; a batch under KuCoin's minimum, or that its
    fee would mostly eat, is not sent.  One transfer per currency at a time.
    """
    intents: list[Intent] = []
    for target in targets:
        currency = target.currency.upper()
        if currency in busy:
            continue
        fact = facts.get(currency)
        if fact is None or target.price_usd <= 0:
            continue
        w, k = wallet.get(currency, Decimal(0)), kucoin.get(currency, Decimal(0))
        cap_units = Decimal(str(max_transfer_usd / target.price_usd))
        wallet_low = w < target.floor and now - low_since.get(f"wallet:{currency}", now) >= patience_s
        kucoin_low = target.deposit and k < target.floor and \
            now - low_since.get(f"kucoin:{currency}", now) >= patience_s
        if wallet_low and fact.withdraw_enabled:
            spare = k - (target.floor if target.deposit else Decimal(0))
            amount = min(target.wallet_target - w + fact.withdraw_fee, spare, cap_units)
            if amount >= fact.withdraw_min and amount > 2 * fact.withdraw_fee and amount > 0:
                intents.append(Intent(WITHDRAW, currency, amount, float(amount) * target.price_usd, target.purpose,
                                      f"the wallet holds {format_decimal(w)} {currency}, under one trade "
                                      f"({format_decimal(target.floor)})", target.token, target.decimals))
            continue
        if kucoin_low and fact.deposit_enabled:
            spare = w - target.floor
            amount = min(target.kucoin_target - k, spare, cap_units)
            if amount > 0 and amount >= fact.deposit_min:
                intents.append(Intent(DEPOSIT, currency, amount, float(amount) * target.price_usd, target.purpose,
                                      f"KuCoin holds {format_decimal(k)} {currency}, under one trade "
                                      f"({format_decimal(target.floor)})", target.token, target.decimals))
    return intents


def track_lows(targets: list[SideTarget], wallet: dict[str, Decimal], kucoin: dict[str, Decimal],
               low_since: dict[str, float], now: float) -> dict[str, float]:
    """When each side first went under its floor; a side back above it is forgotten."""
    out = dict(low_since)
    for target in targets:
        currency = target.currency.upper()
        for side, held in (("wallet", wallet.get(currency, Decimal(0))), ("kucoin", kucoin.get(currency, Decimal(0)))):
            key = f"{side}:{currency}"
            if held < target.floor:
                out.setdefault(key, now)
            else:
                out.pop(key, None)
    return out
