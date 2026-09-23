"""Signed KuCoin requests: balances, orders, fills.

Separate from ``arbsim.exchanges.kucoin`` on purpose.  That client reads
public data and can be run by anyone; this one authenticates and can move
money, and the two should not be one object where a typo reaches the wrong
half.

KuCoin signs the concatenation ``timestamp + METHOD + endpoint + body`` with
HMAC-SHA256 under the API secret, base64-encoded, and separately signs the
passphrase with the same secret (the v2 scheme, selected by the
``KC-API-KEY-VERSION: 2`` header).  Two details bite:

* the endpoint in the signature must include the query string exactly as
  sent, so the signed string and the URL are built from one value rather
  than assembled twice;
* the body must be the byte-identical JSON that is transmitted, so it is
  serialised once and reused, never re-encoded.

Every method here is also reachable in a dry mode that returns what it
would have sent.  That is not a convenience: it makes the unarmed path run
the same argument-building and signing code as the armed one, so a rehearsal
exercises what the real thing will do.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, localcontext

from .credentials import KuCoinCredentials

logger = logging.getLogger(__name__)

BASE_URL = "https://api.kucoin.com"

RATE_LIMITED_CODES = ("429", "429000")
"""KuCoin's "too many requests": refused before anything was created."""

_CLIENT_OID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
"""KuCoin's clientOid alphabet and length.  Checked because the id is also
a URL path segment in the lookup, where a slash would address another
endpoint."""

_SYMBOL = re.compile(r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}$")
"""A KuCoin spot symbol, which also lands in URL paths."""

FOUND = "found"
ABSENT = "absent"
UNKNOWN = "unknown"


class OrderRejected(RuntimeError):
    """The exchange refused an order, or we refused to send it.

    Definitive: no order exists.  ``code`` is the exchange's own error code
    when it answered with one.
    """

    def __init__(self, message: str, code: str = "") -> None:
        super().__init__(message)
        self.code = str(code or "")

    @property
    def rate_limited(self) -> bool:
        """Refused for rate, not content: resending the same order is safe."""
        return self.code in RATE_LIMITED_CODES


class OrderUncertain(RuntimeError):
    """A request went out and no clear answer came back.

    The order may exist.  Resending it could place a second, real order, so
    the only safe next step is to look it up by its clientOid.
    """


@dataclass
class OrderLookup:
    """What the exchange says about one clientOid.

    ``ABSENT`` only when the exchange positively says there is no such
    order; a lookup that fails for any other reason is ``UNKNOWN``, which
    must never be read as absent -- that is how one hedge becomes two.
    """

    state: str
    order: dict = field(default_factory=dict)
    detail: str = ""


def _says_absent(message: str) -> bool:
    text = message.lower()
    return "not exist" in text or "not found" in text or "does not exist" in text


def new_client_oid() -> str:
    """One per logical order, reused on every attempt to place it."""
    return uuid.uuid4().hex


# -- symbol rules ---------------------------------------------------------------

RULES_MAX_AGE = 86_400.0
"""Seconds before a symbol's rules are read again.  KuCoin changes
increments and minimums rarely but without notice; a day-old copy is the
most this trusts."""

_PRECISION = 80
"""Decimal digits for rounding.  The default context keeps 28, and a raw
18-decimal amount of a cheap token can carry thirty: rounding that to 28
digits first can push it up across an increment, so a sell would exceed
what is held."""


def to_decimal(value: Decimal | float | int | str) -> Decimal:
    """A Decimal from a caller's number, reading a float as its shortest text.

    ``Decimal(0.3)`` is 0.29999999999999998889..., which floored to an
    increment of 0.000001 loses a whole increment nobody meant to lose.
    """
    if isinstance(value, Decimal):
        return value
    if isinstance(value, float):
        return Decimal(repr(value))
    return Decimal(value)


def format_decimal(value: Decimal) -> str:
    """Plain positional text, never an exponent: KuCoin rejects ``1E+3``."""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _floor_to(value: Decimal, increment: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = _PRECISION
        steps = (value / increment).to_integral_value(rounding=ROUND_FLOOR)
        return steps * increment


def _ceil_to(value: Decimal, increment: Decimal) -> Decimal:
    with localcontext() as context:
        context.prec = _PRECISION
        steps = (value / increment).to_integral_value(rounding=ROUND_CEILING)
        return steps * increment


@dataclass(frozen=True)
class SymbolRules:
    """One KuCoin market's increments and minimums, as the exchange states them.

    Read from the public ``/api/v2/symbols/{symbol}`` endpoint.  Every field
    is required: a defaulted increment is a guess, and a guessed increment
    is an order the exchange rejects after the swap has already settled.
    """

    symbol: str
    base_currency: str
    quote_currency: str
    base_increment: Decimal
    quote_increment: Decimal
    price_increment: Decimal
    base_min_size: Decimal
    quote_min_size: Decimal
    min_funds: Decimal
    base_max_size: Decimal | None = None
    enable_trading: bool = True
    fetched_at: float = 0.0

    @classmethod
    def from_api(cls, data: dict, fetched_at: float | None = None) -> "SymbolRules":
        if not isinstance(data, dict):
            raise ValueError(f"symbol rules are not an object: {data!r}")

        def required(name: str) -> Decimal:
            raw = data.get(name)
            if raw in (None, ""):
                raise ValueError(f"symbol rules have no {name}")
            value = Decimal(str(raw))
            if value < 0:
                raise ValueError(f"symbol rules have a negative {name}: {raw!r}")
            return value

        increments = {
            name: required(name)
            for name in ("baseIncrement", "quoteIncrement", "priceIncrement")
        }
        for name, value in increments.items():
            if value <= 0:
                raise ValueError(f"symbol rules have a non-positive {name}")
        # KuCoin states minFunds on most markets; where it does not, the
        # quote minimum is the floor an order's value must clear.
        min_funds = data.get("minFunds")
        max_size = data.get("baseMaxSize")
        symbol = str(data.get("symbol") or "")
        base = str(data.get("baseCurrency") or "")
        quote = str(data.get("quoteCurrency") or "")
        if not (symbol and base and quote):
            raise ValueError("symbol rules do not name the market and its currencies")
        return cls(
            symbol=symbol.upper(),
            base_currency=base.upper(),
            quote_currency=quote.upper(),
            base_increment=increments["baseIncrement"],
            quote_increment=increments["quoteIncrement"],
            price_increment=increments["priceIncrement"],
            base_min_size=required("baseMinSize"),
            quote_min_size=required("quoteMinSize"),
            min_funds=Decimal(str(min_funds)) if min_funds not in (None, "") else required("quoteMinSize"),
            base_max_size=Decimal(str(max_size)) if max_size not in (None, "") else None,
            enable_trading=bool(data.get("enableTrading", False)),
            fetched_at=time.time() if fetched_at is None else fetched_at,
        )

    def round_size(self, size: Decimal | float | int | str) -> Decimal:
        """Base quantity, down to the increment: never more than was asked."""
        return _floor_to(to_decimal(size), self.base_increment)

    def round_funds(self, funds: Decimal | float | int | str) -> Decimal:
        """Quote amount, down to the increment: never more than was asked."""
        return _floor_to(to_decimal(funds), self.quote_increment)

    def round_price(self, price: Decimal | float | int | str, side: str) -> Decimal:
        """A limit price, rounded toward the stricter side.

        A sell's limit is the least it accepts, so it rounds up; a buy's is
        the most it pays, so it rounds down.  Either way the rounded limit
        is never worse than the one computed.
        """
        value = to_decimal(price)
        if side == "sell":
            return _ceil_to(value, self.price_increment)
        return _floor_to(value, self.price_increment)

    def refusal(
        self,
        *,
        size: Decimal | None = None,
        funds: Decimal | None = None,
        price: Decimal | None = None,
    ) -> str:
        """Why an order of this size cannot be placed, or ``""`` if it can.

        ``size`` and ``funds`` are already rounded.  With a ``price`` the
        order's value is checked against the funds minimum too.
        """
        if not self.enable_trading:
            return f"{self.symbol} is not open for trading"
        if size is not None:
            if size <= 0 or size < self.base_min_size:
                return (
                    f"size {format_decimal(size)} is below {self.symbol}'s "
                    f"minimum of {format_decimal(self.base_min_size)}"
                )
            if self.base_max_size is not None and size > self.base_max_size:
                return (
                    f"size {format_decimal(size)} is above {self.symbol}'s "
                    f"maximum of {format_decimal(self.base_max_size)}"
                )
            if price is not None:
                funds = size * price
        if funds is not None:
            floor = max(self.min_funds, self.quote_min_size)
            if funds <= 0 or funds < floor:
                return (
                    f"value {format_decimal(funds)} {self.quote_currency} is below "
                    f"{self.symbol}'s minimum of {format_decimal(floor)}"
                )
        return ""


@dataclass(repr=False)
class SignedRequest:
    """Exactly what would go over the wire, for signing and for rehearsal."""

    method: str
    endpoint: str
    body: str
    headers: dict = field(default_factory=dict)

    @property
    def url(self) -> str:
        return BASE_URL + self.endpoint

    def __repr__(self) -> str:
        # The headers carry the API key in clear and the signature of the
        # secret. A rehearsal is meant to be printed and read, so what it
        # prints must not be the credential.
        return (
            f"SignedRequest(method={self.method!r}, endpoint={self.endpoint!r}, "
            f"body={self.body!r}, headers=<{len(self.headers)} redacted>)"
        )


@dataclass
class OrderResult:
    """What came back, normalised. ``dry`` means nothing was sent."""

    order_id: str
    symbol: str
    side: str
    size_quote_usd: float
    dry: bool
    raw: dict = field(default_factory=dict)
    request: "SignedRequest | None" = None
    """What was, or would have been, sent.

    Retained on a rehearsal so an operator can read the exact order before
    arming anything -- the point of a dry run is to be inspected, and an
    order you cannot see is not one you have reviewed.
    """


def sign_request(
    credentials: KuCoinCredentials,
    method: str,
    endpoint: str,
    body: str = "",
    timestamp_ms: int | None = None,
) -> SignedRequest:
    """Build the signed headers for one request.

    ``endpoint`` must already carry its query string: the signature covers
    the path *as sent*, and building it twice is how signatures silently
    stop matching when a parameter is added.
    """
    stamp = str(timestamp_ms if timestamp_ms is not None else int(time.time() * 1000))
    payload = f"{stamp}{method.upper()}{endpoint}{body}"
    secret = credentials.secret.encode()
    signature = base64.b64encode(
        hmac.new(secret, payload.encode(), hashlib.sha256).digest()
    ).decode()
    passphrase = base64.b64encode(
        hmac.new(secret, credentials.passphrase.encode(), hashlib.sha256).digest()
    ).decode()
    return SignedRequest(
        method=method.upper(),
        endpoint=endpoint,
        body=body,
        headers={
            "KC-API-KEY": credentials.key,
            "KC-API-SIGN": signature,
            "KC-API-TIMESTAMP": stamp,
            "KC-API-PASSPHRASE": passphrase,
            "KC-API-KEY-VERSION": "2",
            "Content-Type": "application/json",
        },
    )


class KuCoinTrader:
    """Authenticated KuCoin access, refusing to send anything unless armed.

    ``armed`` is passed in rather than read from anywhere, so the object
    cannot arm itself and a caller cannot arm it by accident.
    """

    def __init__(self, session, credentials: KuCoinCredentials, armed: bool = False):
        self.session = session
        self.credentials = credentials
        self._armed = bool(armed)
        self.requests_sent = 0
        self.dry_requests = 0
        self._rules: dict[str, SymbolRules] = {}

    @property
    def armed(self) -> bool:
        """Decided at construction; there is no setter, by design."""
        return self._armed

    async def _send(self, request: SignedRequest, dry_result: dict) -> dict:
        """Transmit, or return what would have been transmitted.

        The rehearsal returns after the same signing and serialisation the
        real call performs, so an error in either shows up dry.
        """
        if not self.armed:
            self.dry_requests += 1
            logger.info(
                "DRY %s %s body=%s", request.method, request.endpoint, request.body
            )
            return {"dry": True, "request": request, **dry_result}

        self.requests_sent += 1
        where = f"{request.method} {request.endpoint}"
        try:
            async with self.session.request(
                request.method,
                request.url,
                data=request.body or None,
                headers=request.headers,
            ) as response:
                status = int(getattr(response, "status", 200) or 200)
                try:
                    payload = await response.json(content_type=None)
                except ValueError:
                    payload = None
        except Exception as exc:  # noqa: BLE001 - every transport failure is the same state
            # The request may have reached the exchange: a timeout on the
            # read says nothing about whether the order was created.
            raise OrderUncertain(f"{where}: no answer ({type(exc).__name__}: {exc})") from exc

        code = str(payload.get("code")) if isinstance(payload, dict) else ""
        if status == 429 or code in RATE_LIMITED_CODES:
            raise OrderRejected(f"{where} -> rate limited", code=code or "429")
        if status >= 500:
            # A gateway error can arrive after the order was accepted.
            raise OrderUncertain(f"{where}: HTTP {status}, body {payload!r}")
        if not isinstance(payload, dict):
            raise OrderUncertain(f"{where}: unreadable response {payload!r}")
        if code != "200000":
            raise OrderRejected(f"{where} -> {code}: {payload.get('msg')}", code=code)
        return payload

    async def _get_public(self, endpoint: str) -> dict:
        """An unsigned read of public market data.

        Sent whether or not the trader is armed: it carries no credential
        and changes nothing, exactly like the simulator's own KuCoin reads.
        """
        request = SignedRequest(method="GET", endpoint=endpoint, body="", headers={})
        try:
            async with self.session.request("GET", request.url) as response:
                payload = await response.json(content_type=None)
        except Exception as exc:  # noqa: BLE001 - reported to the caller as unreadable
            raise OrderUncertain(f"GET {endpoint}: no answer ({type(exc).__name__}: {exc})") from exc
        if not isinstance(payload, dict) or str(payload.get("code")) != "200000":
            raise OrderRejected(f"GET {endpoint} -> {payload!r}")
        return payload

    async def symbol_rules(self, symbol: str, max_age: float = RULES_MAX_AGE) -> SymbolRules:
        """The market's increments and minimums, read at most ``max_age`` ago."""
        key = symbol.upper()
        if not _SYMBOL.match(key):
            raise OrderRejected(f"not a KuCoin symbol: {symbol!r}")
        cached = self._rules.get(key)
        if cached is not None and time.time() - cached.fetched_at < max_age:
            return cached
        payload = await self._get_public(f"/api/v2/symbols/{key}")
        try:
            rules = SymbolRules.from_api(payload.get("data"))
        except ValueError as exc:
            raise OrderRejected(f"{key}: unreadable symbol rules: {exc}") from exc
        if rules.symbol != key:
            raise OrderRejected(f"asked for {key}'s rules and was given {rules.symbol}'s")
        self._rules[key] = rules
        return rules

    async def accounts(self) -> dict[str, float]:
        """Available balance per currency.

        Reads the *available* figure, not the total: funds held against a
        resting order are not ours to spend, and treating them as spendable
        is how an account double-commits.
        """
        endpoint = "/api/v1/accounts?type=trade"
        request = sign_request(self.credentials, "GET", endpoint)
        payload = await self._send(request, {"data": []})
        balances: dict[str, float] = {}
        for row in payload.get("data") or []:
            if not isinstance(row, dict):
                continue
            currency = row.get("currency")
            try:
                available = float(row.get("available") or 0.0)
            except (TypeError, ValueError):
                continue
            if currency:
                balances[currency] = balances.get(currency, 0.0) + available
        return balances

    async def place_market_order(
        self,
        symbol: str,
        side: str,
        funds_usd: float | None = None,
        size_base: float | None = None,
        client_id: str | None = None,
    ) -> OrderResult:
        """Send a market order, sized in quote currency or in base units.

        A buy is sized in ``funds`` (quote spent) and a sell in ``size``
        (base sold), which is what KuCoin accepts and also what the two legs
        naturally know: entering a cycle we know the dollars, leaving it we
        know the tokens.
        """
        side = side.lower()
        if side not in ("buy", "sell"):
            raise OrderRejected(f"side must be buy or sell, got {side!r}")
        if (funds_usd is None) == (size_base is None):
            raise OrderRejected("specify exactly one of funds_usd or size_base")
        client_oid = client_id or new_client_oid()
        if not _CLIENT_OID.match(client_oid):
            raise OrderRejected(f"clientOid {client_oid!r} is not 1-40 letters, digits, - or _")
        if funds_usd is not None and funds_usd <= 0:
            raise OrderRejected(f"non-positive funds {funds_usd}")
        if size_base is not None and size_base <= 0:
            raise OrderRejected(f"non-positive size {size_base}")

        # Rounded down to the market's own increments, and checked against
        # its minimums, before anything is built: KuCoin rejects a size that
        # is not a multiple of baseIncrement, and a rejection after the swap
        # has settled leaves the cycle exposed.
        rules = await self.symbol_rules(symbol)
        order: dict = {
            "clientOid": client_oid,
            "symbol": rules.symbol,
            "side": side,
            "type": "market",
        }
        if funds_usd is not None:
            funds = rules.round_funds(funds_usd)
            problem = rules.refusal(funds=funds)
            order["funds"] = format_decimal(funds)
        else:
            size = rules.round_size(size_base)
            problem = rules.refusal(size=size)
            order["size"] = format_decimal(size)
        if problem:
            raise OrderRejected(problem)

        # Serialised once and reused: the signature must cover the exact
        # bytes transmitted, and re-encoding is how the two diverge.
        body = json.dumps(order, separators=(",", ":"))
        request = sign_request(self.credentials, "POST", "/api/v1/orders", body)
        payload = await self._send(
            request, {"data": {"orderId": f"dry-{order['clientOid'][:12]}"}}
        )
        data = payload.get("data") or {}
        return OrderResult(
            order_id=str(data.get("orderId", "")),
            symbol=symbol,
            side=side,
            size_quote_usd=float(funds_usd or 0.0),
            dry=bool(payload.get("dry")),
            raw=payload if not payload.get("dry") else {},
            request=request,
        )

    async def order_status(self, order_id: str) -> dict:
        """What actually filled, which is not what we asked for.

        A market order's realised price is only knowable after the fact, and
        the difference between it and the expected price is the number this
        whole exercise is trying to measure.
        """
        endpoint = f"/api/v1/orders/{order_id}"
        request = sign_request(self.credentials, "GET", endpoint)
        payload = await self._send(request, {"data": {"id": order_id, "dry": True}})
        return payload.get("data") or {}

    async def find_order(self, client_oid: str) -> OrderLookup:
        """Ask the exchange whether an order with this clientOid exists.

        The step between a failed send and a resend.  Anything short of a
        positive answer either way is ``UNKNOWN``: a lookup that timed out
        has not shown the order to be absent.
        """
        if not _CLIENT_OID.match(client_oid or ""):
            return OrderLookup(UNKNOWN, detail=f"malformed clientOid {client_oid!r}")
        endpoint = f"/api/v1/order/client-order/{client_oid}"
        request = sign_request(self.credentials, "GET", endpoint)
        try:
            payload = await self._send(request, {"data": None})
        except OrderRejected as exc:
            if _says_absent(str(exc)):
                return OrderLookup(ABSENT, detail=str(exc))
            return OrderLookup(UNKNOWN, detail=str(exc))
        except OrderUncertain as exc:
            return OrderLookup(UNKNOWN, detail=str(exc))
        if payload.get("dry"):
            return OrderLookup(UNKNOWN, detail="dry run: nothing was looked up")
        data = payload.get("data")
        if isinstance(data, dict) and data.get("id"):
            return OrderLookup(FOUND, order=data)
        if data is None or data == {} or data == []:
            return OrderLookup(ABSENT, detail="the exchange has no order with this clientOid")
        return OrderLookup(UNKNOWN, detail=f"unreadable lookup answer {data!r}")
