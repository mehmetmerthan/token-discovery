"""KuCoin's money-moving endpoints, as the transfer executor uses them.

Read from KuCoin's API documentation on 2026-10-02 (the OpenAPI blocks of
docs-new, ``/rest/account-info/...``):

* ``POST /api/v3/withdrawals`` -- permission Withdrawal (the key's record
  calls it ``Transfer``), Management pool, weight 5.  Body: currency,
  toAddress, amount ("a multiple of the amount precision"), withdrawType
  ADDRESS, chain (the chainId, ``bsc``), isInner, remark, feeDeductType
  (INTERNAL: the fee comes off the amount).  Answers ``withdrawalId``.  **It
  takes no client id**: a retry after an uncertain answer is a second
  withdrawal, so each carries a unique ``remark`` and is looked up by it.
* ``GET /api/v1/withdrawals`` (General, weight 20): by currency and time,
  each with status (PROCESSING, REVIEW, WALLET_PROCESSING, SUCCESS,
  FAILURE), amount, fee, walletTxId and the remark.
  ``GET /api/v1/withdrawals/{withdrawalId}`` (General, 20) reads one.
* ``GET /api/v1/withdrawals/quotas`` (General, 20): availableAmount,
  remainAmount (today), withdrawMinFee, withdrawMinSize, isWithdrawEnabled,
  precision.
* ``GET /api/v3/deposit-addresses`` and ``POST /api/v3/deposit-address/create``
  (General, 20): ``to`` is ``main`` (Funding, the default) or ``trade``
  (Spot) -- the account a deposit to that address is credited to.  A
  ``trade`` address puts a deposit straight where the hedges trade from.
* ``GET /api/v1/deposits`` (General, weight 5): by currency and time, each
  with status (PROCESSING, SUCCESS, FAILURE, WAIT_TRM_MGT, TRM_MGT_REJECTED),
  amount, fee and walletTxId -- the transaction we sent.
* ``POST /api/v3/accounts/universal-transfer`` (FlexTransfers, weight 4):
  between the account's own MAIN (Funding) and TRADE (Spot) accounts, with a
  required clientOid.  Which account a withdrawal draws on is not settled in
  our notes (KuCoin's site withdraws from Funding), so the executor reads
  the quota's ``availableAmount`` and, when it is short, moves the shortfall
  from Trading to Funding first, then reads it again.

Every request goes through ``KuCoinTrader``: signed with its credentials,
and a POST waits for arming (unarmed it returns the request it would send).
"""

from __future__ import annotations

import json
from decimal import Decimal
from urllib.parse import urlencode

from ..live.kucoin_trade import (
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
    format_decimal,
    sign_request,
    to_decimal,
)

CHAIN = "bsc"
WITHDRAWALS = "/api/v3/withdrawals"
WITHDRAWAL_HISTORY = "/api/v1/withdrawals"
WITHDRAWAL_QUOTAS = "/api/v1/withdrawals/quotas"
DEPOSIT_ADDRESSES = "/api/v3/deposit-addresses"
DEPOSIT_ADDRESS_CREATE = "/api/v3/deposit-address/create"
DEPOSITS = "/api/v1/deposits"
FLEX_TRANSFER = "/api/v3/accounts/universal-transfer"
REMARK_PREFIX = "arbsim"


def body_json(fields: dict) -> str:
    """The exact JSON that is signed and sent: compact, in this order."""
    return json.dumps(fields, separators=(",", ":"))


def with_query(path: str, params: dict) -> str:
    kept = {k: v for k, v in params.items() if v not in (None, "")}
    return f"{path}?{urlencode(kept)}" if kept else path


class KuCoinFunds:
    """``KuCoinFunds(trader)``: withdrawals, deposits and Flex Transfers."""

    def __init__(self, trader: KuCoinTrader) -> None:
        self.trader = trader

    @property
    def armed(self) -> bool:
        return self.trader.armed

    async def _get(self, endpoint: str) -> dict:
        return await self.trader._get_signed(endpoint)

    async def _post(self, endpoint: str, fields: dict, dry: dict) -> dict:
        request = sign_request(self.trader.credentials, "POST", endpoint, body_json(fields))
        return await self.trader._send(request, dry)

    # -- withdrawals -------------------------------------------------------------

    async def quotas(self, currency: str, chain: str = CHAIN) -> dict:
        payload = await self._get(with_query(WITHDRAWAL_QUOTAS, {"currency": currency.upper(), "chain": chain}))
        data = payload.get("data")
        if not isinstance(data, dict):
            raise OrderRejected(f"unreadable withdrawal quotas for {currency}: {data!r}")
        return data

    async def withdraw(self, currency: str, address: str, amount: Decimal, remark: str,
                       chain: str = CHAIN) -> dict:
        """Ask KuCoin to send ``amount`` (the fee comes off it) to ``address``.

        Returns the answer's ``data`` (``withdrawalId``), or, unarmed, the
        request that would have been sent with ``dry`` set."""
        fields = {"currency": currency.upper(), "toAddress": address, "amount": format_decimal(to_decimal(amount)),
                  "withdrawType": "ADDRESS", "chain": chain, "isInner": False, "remark": remark,
                  "feeDeductType": "INTERNAL"}
        answer = await self._post(WITHDRAWALS, fields, {"data": {"withdrawalId": ""}})
        if answer.get("dry"):
            return {"dry": True, "request": answer.get("request"), "fields": fields}
        data = answer.get("data")
        if not isinstance(data, dict) or not data.get("withdrawalId"):
            # KuCoin accepted the request (a refusal raises before this) and
            # gave no id: the withdrawal may exist.  Uncertain, so it is looked
            # up by its remark -- never "refused", which would send it again.
            raise OrderUncertain(f"a withdrawal accepted without its id: {answer!r}")
        return data

    async def withdrawals(self, currency: str, start_ms: int, end_ms: int | None = None) -> list[dict]:
        """KuCoin's withdrawals of ``currency`` since ``start_ms``, newest first."""
        payload = await self._get(with_query(WITHDRAWAL_HISTORY, {
            "currency": currency.upper(), "startAt": int(start_ms), "endAt": end_ms and int(end_ms),
            "pageSize": 100}))
        items = ((payload.get("data") or {}).get("items")) or []
        return [item for item in items if isinstance(item, dict)]

    async def withdrawal(self, withdrawal_id: str) -> dict:
        payload = await self._get(f"{WITHDRAWAL_HISTORY}/{withdrawal_id}")
        data = payload.get("data")
        if not isinstance(data, dict):
            raise OrderRejected(f"unreadable withdrawal {withdrawal_id}: {data!r}")
        return data

    async def currency_chain(self, currency: str, chain: str = CHAIN) -> dict:
        """KuCoin's record of ``currency`` on ``chain`` (``GET /api/v3/currencies/{currency}``):
        isDepositEnabled, depositMinSize, contractAddress, the withdrawal fee."""
        payload = await self._get(with_query(f"/api/v3/currencies/{currency.upper()}", {"chain": chain}))
        for row in ((payload.get("data") or {}).get("chains")) or []:
            if isinstance(row, dict) and str(row.get("chainId") or "").lower() == chain:
                return row
        raise OrderRejected(f"KuCoin lists no {chain} chain for {currency}")

    # -- deposits ------------------------------------------------------------------

    async def deposit_address(self, currency: str, chain: str = CHAIN) -> str:
        """The address a deposit of ``currency`` on ``chain`` is credited to the
        Trading account from: an existing ``trade`` address, or one created.

        USDT may come in through an existing Funding (``main``) address:
        KuCoin keeps one address a currency, so an account that once took
        USDT in on the site has a ``main`` one and cannot create a ``trade``
        one (110006, the owner's session of 2026-10-04); the trader moves
        Funding's USDT to Trading itself (``MultiTrader.sweep_funding``), and
        counts it there meanwhile.  Any other coin needs a ``trade`` address."""
        payload = await self._get(with_query(DEPOSIT_ADDRESSES, {"currency": currency.upper(), "chain": chain}))
        usable = [row for row in payload.get("data") or []
                  if isinstance(row, dict) and str(row.get("chainId") or chain).lower() == chain
                  and not row.get("memo") and row.get("address")]
        for row in usable:
            if str(row.get("to") or "").lower() == "trade":
                return str(row["address"])
        if currency.upper() == "USDT":
            for row in usable:
                if str(row.get("to") or "").lower() == "main":
                    return str(row["address"])
        answer = await self._post(DEPOSIT_ADDRESS_CREATE, {"currency": currency.upper(), "chain": chain,
                                                           "to": "trade"}, {"data": {}})
        if answer.get("dry"):
            raise OrderRejected(f"no Trading-account deposit address for {currency} on {chain} yet, and an "
                                "unarmed run does not create one")
        data = answer.get("data") or {}
        if str(data.get("to") or "").lower() != "trade" or data.get("memo"):
            raise OrderRejected(f"KuCoin created a deposit address for {currency} that does not credit Trading, "
                                f"or needs a memo: {data!r}")
        return str(data["address"])

    async def deposits(self, currency: str, start_ms: int, end_ms: int | None = None) -> list[dict]:
        payload = await self._get(with_query(DEPOSITS, {
            "currency": currency.upper(), "startAt": int(start_ms), "endAt": end_ms and int(end_ms),
            "pageSize": 100}))
        items = ((payload.get("data") or {}).get("items")) or []
        return [item for item in items if isinstance(item, dict)]

    # -- between the account's own accounts -----------------------------------------------

    async def flex_transfer(self, currency: str, amount: Decimal, from_account: str, to_account: str,
                            client_oid: str) -> dict:
        """Move funds between MAIN (Funding) and TRADE (Spot); same clientOid
        on every attempt."""
        fields = {"clientOid": client_oid, "type": "INTERNAL", "currency": currency.upper(),
                  "amount": format_decimal(to_decimal(amount)), "fromAccountType": from_account.upper(),
                  "toAccountType": to_account.upper()}
        answer = await self._post(FLEX_TRANSFER, fields, {"data": {"orderId": ""}})
        if answer.get("dry"):
            return {"dry": True, "fields": fields}
        return answer.get("data") or {}


def find_withdrawal(items: list[dict], remark: str, address: str, amount: Decimal) -> dict | None:
    """Our withdrawal among KuCoin's, by the remark we gave it (and the address
    and amount, so a remark reused by hand cannot match another)."""
    for item in items:
        if str(item.get("remark") or "") != remark:
            continue
        if str(item.get("address") or "").lower() != address.lower():
            continue
        try:
            if to_decimal(str(item.get("amount"))) != to_decimal(amount):
                continue
        except (ArithmeticError, ValueError):
            continue
        return item
    return None


def find_deposit(items: list[dict], tx_hash: str) -> dict | None:
    """Our deposit among KuCoin's, by the transaction that sent it."""
    wanted = tx_hash.lower()
    for item in items:
        if str(item.get("walletTxId") or "").lower().split("@")[0] == wanted:
            return item
    return None
