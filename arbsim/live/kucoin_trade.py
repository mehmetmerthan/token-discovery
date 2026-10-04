"""Signed KuCoin requests: balances, orders, fills.

Separate from ``arbsim.exchanges.kucoin`` on purpose.  That client reads
public data and can be run by anyone; this one authenticates and can move
money, and the two should not be one object where a typo reaches the wrong
half.

KuCoin signs the concatenation ``timestamp + METHOD + endpoint + body`` with
HMAC-SHA256 under the API secret, base64-encoded, and separately signs the
passphrase with the same secret (the scheme of key versions 2 and 3, the
version declared in ``KC-API-KEY-VERSION`` from the credentials, "2" unless
set).  Two details bite:

* the endpoint in the signature must include the query string exactly as
  sent, so the signed string and the URL are built from one value rather
  than assembled twice;
* the body must be the byte-identical JSON that is transmitted, so it is
  serialised once and reused, never re-encoded.

Every method that changes the account -- a POST or a DELETE -- is also
reachable in a dry mode that returns what it would have sent.  That is not a
convenience: it makes the unarmed path run the same argument-building and
signing code as the armed one, so a rehearsal exercises what the real thing
will do.  A signed GET changes nothing, so it is sent armed or not: a
rehearsal that cannot read the balances, the key's permissions or an
order's fill is not rehearsing the account it would trade on.

Orders go through KuCoin's current spot order API, ``/api/v1/hf/orders*``
(its documentation calls it "Classic REST").  The ``/api/v1/orders`` family
this module used until 2026-09-29 is listed under "Abandoned Endpoints", and
KuCoin switched the equivalent margin endpoints off without notice once
their migration finished (``docs/research/kucoin-api-2026.md``).  Since
KuCoin merged its low- and high-frequency spot systems in 2024, "hf" names
the API, not a kind of account: every classic account places and reads its
orders there, and ``GET /api/v1/hf/accounts/opened`` only says whether its
spot balances are kept under ``trade_hf`` (accounts that opened
high-frequency trading before the merge) or ``trade`` (every other).  An
account in KuCoin's Unified Trading Account mode trades through a different
API (``/api/ua/v2/...``) that this module does not speak; the preflight
refuses it.
"""

from __future__ import annotations

import asyncio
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
from .safety import HEDGE, LimitBreached, TradingHalted
from . import journal
from .secret import Secret

logger = logging.getLogger(__name__)


def _body_fields(body: str | None) -> object:
    """A request body as the journal keeps it: the parsed JSON (an order's
    fields; KuCoin bodies carry no credential), or nothing."""
    if not body:
        return None
    try:
        return json.loads(body)
    except ValueError:
        return str(body)[:500]

BASE_URL = "https://api.kucoin.com"
"""KuCoin's global site.  KuCoin Turkiye is a separate site with its own
base URL (``https://api.kucoin.tr``) that this module does not speak; the
preflight refuses a key whose record names any site but ``global``."""

ORDER_ENDPOINT = "/api/v1/hf/orders/sync"
"""Where the hedge is placed: ``POST /api/v1/hf/orders`` with the same body,
in the variant that answers once matching is done.  Its answer carries the
order's ``status`` ("open" or "done") and ``dealSize``, so an
immediate-or-cancel order comes back finished, not merely acknowledged.  It
carries no ``dealFunds`` and no fee, so the order is still read back by its
id (``GET /api/v1/hf/orders/{orderId}?symbol=``) before it is booked."""

USD_QUOTES = ("USDT", "USDC")
"""Quote currencies an order's notional can be read in dollars directly."""

RATE_LIMITED_CODES = ("429", "429000")
"""KuCoin's "too many requests": refused before anything was created."""

REFUSED_BEFORE_ACCEPTANCE = frozenset({
    # the request itself: headers, clock, key, passphrase, signature, IP, permission
    "400001", "400002", "400003", "400004", "400005", "400006", "400007",
    "404000",  # no such endpoint
    "415000",  # unsupported media type
    "400100",  # parameter error
    "400200",  # forbidden to place an order
    "400500",  # country or region not supported
    "400600",  # symbol not available
    "400700",  # transaction restricted
    "411100",  # user frozen
    "102421",  # insufficient account balance (the HF order endpoints' code)
    "200001",  # order creation suspended for this pair
    "200003",  # too many open orders
    "200004",  # balance insufficient
    "200009",  # identity verification required
    "230003",  # balance insufficient (a legacy code; KuCoin now lists it for transfers)
    "600203",  # symbol cannot be traded: not enabled for trading
    "900001",  # symbol does not exist
})
"""KuCoin error codes on an order's POST that prove no order was created.

An allowlist, not a denylist: every other code on a write is uncertain --
looked up, never resent -- because a code this list does not name cannot be
shown to mean refusal.  KuCoin's spot table has 500000 "Internal Server
Error", which can come in an HTTP 200, 230005 "system busy, try again", and
102426 "duplicate user-defined unique order ID", which says an order with
that clientOid exists.  A rate limit (``RATE_LIMITED_CODES``) is the one
other refusal, and the only one worth resending.

102421 and 600203 are refusals by what they say: the order endpoint answers
at once when it denies an order "due to there being insufficient funds or
illegal parameter values", and a market not enabled for trading has no
matching engine to accept one.  Which of 102421, 200004 and 400100 the
``/api/v1/hf/orders`` family actually returns for a short balance is not
documented per endpoint; all three are here."""

ALLOWED_PERMISSIONS = frozenset({"general", "spot", "transfer", "flextransfers", "innertransfer"})
"""The only key permissions the preflight accepts, compared without case.

KuCoin states a key's permissions as one comma-separated string whose
possible values are "General, Spot, Margin, Unified, Futures, InnerTransfer,
Transfer, Earn" (``GET /api/v1/user/api-key``).  ``Transfer`` is the
withdrawal permission ("Transfer (Withdrawal)" in KuCoin's change log of
2026-02-15); ``FlexTransfers`` is what KuCoin's Flex Transfer between the
account's own Funding and Trading accounts requires
(``POST /api/v3/accounts/universal-transfer``), and ``InnerTransfer`` the
name the key's record has also used for it.  The owner decided on
2026-10-02 that the system moves its funds itself, so these three pass
beside General and Spot, and the report says plainly that the key can
withdraw.  Margin, Futures, Unified, Earn and anything KuCoin adds later
are refused.  An allowlist, because a denylist must know every name KuCoin
will ever use: the preflight once looked for the word "withdraw" and passed
a key whose withdrawal permission is called ``Transfer``."""

WITHDRAWAL_PERMISSIONS = frozenset({"transfer", "withdraw", "withdrawal"})
"""Permission names that move funds off the exchange, for the report's
"can withdraw" line.  The refusal does not depend on this list: anything
outside ``ALLOWED_PERMISSIONS`` is refused."""

CLASSIC_MODE = "CLASSIC"
"""``selfAccountMode`` of an account this trader can use.  ``UNIFIED`` (a
Unified Trading Account) places orders through ``/api/ua/v2/...`` with a
different body, and KuCoin 5.0 makes that mode the default "from October
2026", with a guided migration for existing users."""

GLOBAL_SITE = "global"
"""The ``siteType`` of a key on ``https://api.kucoin.com``.  KuCoin also
names ``turkey``, ``australia``, ``europe`` and ``thailand``."""

_CLIENT_OID = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
"""KuCoin's clientOid alphabet and length.  Checked because the id is also
a URL path segment in the lookup, where a slash would address another
endpoint."""

_SYMBOL = re.compile(r"^[A-Z0-9]{1,20}-[A-Z0-9]{1,20}$")
"""A KuCoin spot symbol, which also lands in URL paths."""

FOUND = "found"
UNKNOWN = "unknown"
"""A lookup either finds the order or does not know.  There is no "absent".
The old clientOid lookup (``/api/v1/order/client-order/{clientOid}``)
answered "order not exist" both for an order never placed and for one that
had settled, and reading that answer as absence resent a filled hedge up to
twice.  The current one (``/api/v1/hf/orders/client-order/{clientOid}``)
also returns done orders, but still cannot prove an order was never placed:
placement is asynchronous (KuCoin answers once "the matching engine receives
the order"), a record can lag its order, and KuCoin keeps a cancelled order
two days and a filled one seven.  Not found is unknown."""

DONE_ORDERS_LIMIT = 100
"""Done orders read per page, newest first: KuCoin's maximum."""

DONE_ORDERS_PAGES = 3
"""Pages of done orders read, following ``lastId``, before a lookup gives
up.  One cycle places one hedge a minute at most, so the order looked for
is on the first page; three cover an account some other tool also trades."""

OPEN_ORDERS_PAGE = 50
"""Open orders read per page: KuCoin's maximum."""

OPEN_ORDERS_PAGES = 4
"""KuCoin allows at most 200 active orders per market: four pages of 50."""

CLASSIC_TRADE = "trade"
HF_TRADE = "trade_hf"
FUNDING = "main"
"""KuCoin's Funding account, which the API calls ``main``."""
"""The two account types a classic account's spot balances can be under;
``GET /api/v1/hf/accounts/opened`` says which (true: ``trade_hf``)."""

TRADE_FEE_SYMBOLS = 10
"""Markets per ``GET /api/v1/trade-fees`` request: KuCoin answers ten at most."""

IP_HINT = (
    ". KuCoin refuses requests from this computer's internet address (400006 names it): add that "
    "address to the key's IP restriction in API Management, then run again. A home connection's "
    "address changes from time to time"
)
"""What a key refused for its IP needs (the owner's dry run of 2026-10-04:
the address had changed overnight, and the start-up said only "no key")."""
MAX_CLOCK_SKEW_MS = 3_000
"""KuCoin refuses a request whose KC-API-TIMESTAMP is too far from its own
clock (400002).  Its current documentation states no tolerance; five
seconds was the figure it used to give, and past three a busy moment's
latency is enough to cross that."""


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
    it is looked up by its clientOid and never resent: a lookup that does
    not find it leaves its fate unknown, and that halts.
    """


@dataclass
class OrderLookup:
    """What the exchange says about one clientOid: ``FOUND`` or ``UNKNOWN``.

    ``UNKNOWN`` covers "no such order" as well as a failed lookup: neither
    endpoint this reads can prove an order was never placed, so nothing
    here can justify sending it again.
    """

    state: str
    order: dict = field(default_factory=dict)
    detail: str = ""


@dataclass
class FeeCheck:
    """One market's taker fee, as the account pays it and as the engine prices it.

    Both before any KCS rebate.  The engine reads the public ticker's class
    fee (``takerFeeRate`` times ``takerCoefficient``,
    ``arbsim.exchanges.kucoin.fees_from_ticker``); the account's own rate
    is what KuCoin says it charges this key (``GET /api/v1/trade-fees``).
    They differ when the account's VIP level, or the market's class, is not
    what the engine assumed.
    """

    symbol: str
    taker: Decimal | None = None
    """The account's actual taker rate, ``takerFeeRate`` of ``/api/v1/trade-fees``."""
    maker: Decimal | None = None
    class_taker: Decimal | None = None
    """The ticker's ``takerFeeRate`` x ``takerCoefficient`` (``/api/v1/market/stats``)."""
    problems: list[str] = field(default_factory=list)
    """Why either figure is missing, if one is."""


@dataclass
class Preflight:
    """The account and the key as KuCoin describes them; nothing was changed.

    ``problems`` lists every reason not to trade, the key's and the
    account's first.  Empty means every check passed.
    """

    account_type: str = ""
    """"classic" or "hf", as ``/api/v1/hf/accounts/opened`` answers false or
    true.  Both trade through ``/api/v1/hf/orders``; it only says where the
    spot balances are (``balance_account``)."""
    balance_account: str = ""
    """"trade" or "trade_hf": the account type the spot balances are read from."""
    account_mode: str = ""
    """``selfAccountMode`` from ``/api/ua/v2/account/mode``: "CLASSIC" or "UNIFIED"."""
    site_type: str = ""
    """``siteType`` from the key's record: "global", "turkey", "australia", ..."""
    region: str = ""
    """``region`` from the key's record: the account's KYC country, two letters."""
    key_version: str = ""
    """The key's own version, as its record states it."""
    key_version_sent: str = ""
    key_remark: str = ""
    permissions: list[str] = field(default_factory=list)
    refused_permissions: list[str] = field(default_factory=list)
    """Every permission outside ``ALLOWED_PERMISSIONS``; any one refuses the key."""
    can_withdraw: bool | None = None
    ip_restricted: bool | None = None
    balances: dict[str, Decimal] = field(default_factory=dict)
    rules: dict[str, "SymbolRules"] = field(default_factory=dict)
    fees: dict[str, FeeCheck] = field(default_factory=dict)
    clock_skew_ms: int | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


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


def _decimal_or_none(value: object) -> Decimal | None:
    """A non-negative Decimal from KuCoin's text, or ``None`` when absent or unreadable."""
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        number = Decimal(str(value))
    except ArithmeticError:
        return None
    return number if number.is_finite() and number >= 0 else None


def _market(symbol: str | None) -> str:
    """A symbol fit for a URL, upper-cased; refused if it is not one.

    Symbols land in paths and query strings, where ``&status=done`` or a
    slash would address something else.
    """
    key = str(symbol or "").upper()
    if not _SYMBOL.match(key):
        raise OrderRejected(f"not a KuCoin symbol: {symbol!r}")
    return key


def order_is_active(order: dict) -> bool | None:
    """Whether KuCoin reports an order as still active; ``None`` if it does not say.

    The ``/api/v1/hf/orders`` family says ``active``; the abandoned
    ``/api/v1/orders`` said ``isActive``.  Both are read.  A value that is
    neither a boolean nor "true"/"false", or two fields that disagree, is
    ``None``: an unreadable state is not a finished order.
    """
    if not isinstance(order, dict):
        return None
    values = [order[name] for name in ("active", "isActive") if name in order and order[name] is not None]
    read: set[bool] = set()
    for value in values:
        if isinstance(value, bool):
            read.add(value)
        elif isinstance(value, str) and value.strip().lower() in ("true", "false"):
            read.add(value.strip().lower() == "true")
        else:
            return None
    return read.pop() if len(read) == 1 else None


def cancelled_size(order: dict) -> Decimal | None:
    """The size KuCoin cancelled, from either spelling it uses.

    The order record says ``cancelledSize``; the synchronous placement's
    answer says ``canceledSize``.
    """
    if not isinstance(order, dict):
        return None
    for name in ("cancelledSize", "canceledSize"):
        if order.get(name) not in (None, ""):
            return _decimal_or_none(order.get(name))
    return None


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
    price_limit_rate: Decimal | None = None
    """``priceLimitRate``, KuCoin's "threshold for price protection": a limit
    order priced further than this fraction from the market "will be directly
    cancelled".  ``None`` when the market does not state one."""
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
            price_limit_rate=_decimal_or_none(data.get("priceLimitRate")) or None,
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
    size: Decimal
    """The base quantity sent, after rounding to the increment."""
    price: Decimal
    """The limit sent: the worst price this order accepts."""
    dry: bool
    client_oid: str = ""
    raw: dict = field(default_factory=dict)
    request: "SignedRequest | None" = None
    """What was, or would have been, sent.

    Retained on a rehearsal so an operator can read the exact order before
    arming anything -- the point of a dry run is to be inspected, and an
    order you cannot see is not one you have reviewed.
    """
    status: str = ""
    """The placement's own ``status``: "done" once matching finished, "open"
    while the order is active; "" on a rehearsal or when it was not stated."""
    deal_size: Decimal | None = None
    """The placement's ``dealSize``: what matched, as the answer to the
    order itself reported it.  ``None`` when not stated."""
    cancelled_size: Decimal | None = None
    """The placement's ``canceledSize``: for an immediate-or-cancel order,
    what found no counterparty."""


@dataclass
class Fill:
    """What an order actually did, as the exchange reports it afterwards.

    Read from the order itself rather than assumed from its acknowledgement:
    an IOC order is acknowledged whether it fills in full, in part or not
    at all, and only ``dealSize`` says which.
    """

    order_id: str
    size: Decimal
    """``dealSize``: base units that traded."""
    funds: Decimal
    """``dealFunds``: quote units that changed hands."""
    fee: Decimal
    fee_currency: str
    active: bool
    raw: dict = field(default_factory=dict)
    cancelled: Decimal | None = None
    """``cancelledSize`` (or ``canceledSize``): what the order gave up, if stated."""

    @classmethod
    def from_status(cls, data: dict) -> "Fill":
        if not isinstance(data, dict) or not data.get("id"):
            raise ValueError(f"not an order status: {data!r}")
        # The HF order record says "active"; the abandoned endpoints said
        # "isActive". Either is read, and a value that is neither true nor
        # false -- or two that disagree -- is not a finished order.
        active = order_is_active(data)
        if active is None:
            raise ValueError("order status does not say readably whether it is active")

        def amount(name: str) -> Decimal:
            raw = data.get(name)
            if raw in (None, ""):
                raise ValueError(f"order status has no {name}")
            value = Decimal(str(raw))
            if value < 0:
                raise ValueError(f"order status has a negative {name}")
            return value

        return cls(
            order_id=str(data["id"]),
            size=amount("dealSize"),
            funds=amount("dealFunds"),
            fee=amount("fee"),
            fee_currency=str(data.get("feeCurrency") or "").upper(),
            active=active,
            raw=dict(data),
            cancelled=cancelled_size(data),
        )


def _hmac_b64(secret: Secret, message: str | Secret) -> str:
    """base64(HMAC-SHA256(secret, message)).

    Both are revealed inside the one expression that uses them, so no frame
    of ours holds the secret or the passphrase under a plain name: the
    signing function used to keep the encoded secret in a local, where a
    traceback that captures locals would print it.
    """
    return base64.b64encode(
        hmac.new(
            secret.reveal().encode(),
            (message.reveal() if isinstance(message, Secret) else message).encode(),
            hashlib.sha256,
        ).digest()
    ).decode()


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
    signature = _hmac_b64(credentials.secret, payload)
    passphrase = _hmac_b64(credentials.secret, credentials.passphrase)
    return SignedRequest(
        method=method.upper(),
        endpoint=endpoint,
        body=body,
        headers={
            "KC-API-KEY": credentials.key,
            "KC-API-SIGN": signature,
            "KC-API-TIMESTAMP": stamp,
            "KC-API-PASSPHRASE": passphrase,
            "KC-API-KEY-VERSION": credentials.key_version,
            "Content-Type": "application/json",
        },
    )


def read_answer(method: str, where: str, status: int, payload: object) -> dict:
    """KuCoin's answer to a signed request: the payload, or what it means.

    ``OrderRejected`` only where the answer proves nothing was created: a
    rate limit, or -- for a write -- a code in ``REFUSED_BEFORE_ACCEPTANCE``.
    ``OrderUncertain`` for everything a write cannot rule out: an HTTP 5xx,
    a body that is not an object, and any other code.  A read creates
    nothing, so any code on a GET is a plain refusal of the read.
    """
    code = str(payload.get("code")) if isinstance(payload, dict) else ""
    if status == 429 or code in RATE_LIMITED_CODES:
        raise OrderRejected(f"{where} -> rate limited", code=code or "429")
    if status >= 500:
        # A gateway error can arrive after the order was accepted.
        raise OrderUncertain(f"{where}: HTTP {status}, body {payload!r}")
    if not isinstance(payload, dict):
        raise OrderUncertain(f"{where}: unreadable response {payload!r}")
    if code != "200000":
        message = f"{where} -> {code}: {payload.get('msg')}"
        if method != "GET" and code not in REFUSED_BEFORE_ACCEPTANCE:
            # A write answered with a code that does not prove refusal --
            # 500000 in an HTTP 200, 230005 "system busy", 102426 "duplicate
            # clientOid" (an order with it exists), anything unlisted -- may
            # have created the order. Read as "no order", it made the status
            # tool print a second full sale.
            raise OrderUncertain(f"{message} (not a code that proves refusal)")
        raise OrderRejected(message, code=code)
    return payload


class KuCoinTrader:
    """Authenticated KuCoin access, refusing to send anything unless armed.

    ``armed`` is passed in rather than read from anywhere, so the object
    cannot arm itself and a caller cannot arm it by accident.  An armed
    trader must be given the safety rails: every order clears the kill
    switch and the caps, and is on the books, before it is transmitted.

    Arming and the rails are sealed once built, as on ``EvmTrader``: the
    check that an armed trader has rails is made at construction, and an
    attribute any holder could reassign afterwards -- ``_armed`` was one --
    would make that check, and the decision, revisable by accident.  Slots
    leave no ``__dict__`` to write around the guard.
    """

    __slots__ = (
        "session",
        "credentials",
        "_armed",
        "rails",
        "requests_sent",
        "dry_requests",
        "_rules",
        "_booked",
        "_key_refusal",
        "_balance_account",
        "_sealed",
    )

    SEALED = ("_armed", "rails", "_sealed")

    def __init__(
        self,
        session,
        credentials: KuCoinCredentials,
        armed: bool = False,
        *,
        rails: object | None = None,
    ):
        if armed and rails is None:
            raise OrderRejected(
                "an armed trader needs the safety rails: without them no cap, "
                "kill switch or record stands between a bug and an order"
            )
        self.session = session
        self.credentials = credentials
        self._armed = bool(armed)
        self.rails = rails
        self.requests_sent = 0
        self.dry_requests = 0
        self._rules: dict[str, SymbolRules] = {}
        self._booked: dict[str, dict] = {}
        """Orders on the rails' books, by clientOid: one booking per order,
        however many times it is transmitted."""
        self._key_refusal = ""
        self._balance_account = ""
        """``trade`` or ``trade_hf`` once read; see ``balance_account``."""
        self._sealed = True

    def __setattr__(self, name: str, value: object) -> None:
        if name in KuCoinTrader.SEALED and getattr(self, "_sealed", False):
            raise AttributeError(f"{name} is decided at construction and cannot be changed")
        object.__setattr__(self, name, value)

    def __delattr__(self, name: str) -> None:
        if name in KuCoinTrader.SEALED:
            raise AttributeError(f"{name} is decided at construction and cannot be removed")
        object.__delattr__(self, name)

    @property
    def armed(self) -> bool:
        """Decided at construction; there is no setter, by design."""
        return self._armed

    @property
    def key_refusal(self) -> str:
        """Why the last preflight found this key or account unfit to trade,
        or ``""``.  While it is set every order is refused, armed or not."""
        return self._key_refusal

    async def _send(self, request: SignedRequest, dry_result: dict) -> dict:
        """Transmit, or -- for what would change the account -- say what would be.

        Only a GET goes out unarmed: it reads the balances, an order's fill
        or the key's own permissions, and changes nothing.  A POST or a
        DELETE places or cancels, and waits for arming; unarmed it returns
        after the same signing and serialisation the real call performs, so
        an error in either shows up dry.
        """
        if request.method != "GET" and not self.armed:
            self.dry_requests += 1
            logger.info(
                "DRY %s %s body=%s", request.method, request.endpoint, request.body
            )
            journal.event("kucoin_call", method=request.method, endpoint=request.endpoint,
                          body=_body_fields(request.body), dry=True)
            return {"dry": True, "request": request, **dry_result}

        self.requests_sent += 1
        where = f"{request.method} {request.endpoint}"
        started = time.time()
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
            journal.event("kucoin_call", method=request.method, endpoint=request.endpoint,
                          body=_body_fields(request.body), seconds=round(time.time() - started, 4),
                          error=f"{type(exc).__name__}: {exc}")
            raise OrderUncertain(f"{where}: no answer ({type(exc).__name__}: {exc})") from exc
        # the request's headers carry the key and the signature: never journalled
        journal.event("kucoin_call", method=request.method, endpoint=request.endpoint,
                      body=_body_fields(request.body), status=status, seconds=round(time.time() - started, 4),
                      answer=payload)
        return read_answer(request.method, where, status, payload)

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
        key = _market(symbol)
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

    async def _get_signed(self, endpoint: str) -> dict:
        """A signed read: sent armed or not, since it changes nothing.

        Refused for its timestamp (400002), it is signed again and sent once
        more: a read creates nothing, so a second one is safe.  The first
        request of a session signs before the connection is opened, and on
        2026-10-03 the owner's first read -- the key's record -- arrived late
        enough for KuCoin to refuse it while every later one passed."""
        try:
            return await self._send(sign_request(self.credentials, "GET", endpoint), {})
        except OrderRejected as exc:
            if "400002" not in str(exc):
                raise
            logger.warning("GET %s refused for its timestamp, signed again: %s", endpoint, exc)
            return await self._send(sign_request(self.credentials, "GET", endpoint), {})

    async def balance_account(self) -> str:
        """Where this account's spot balances are kept: ``trade_hf`` or ``trade``.

        ``GET /api/v1/hf/accounts/opened`` is, in KuCoin's words, "a
        compatibility interface left over from the old version upgrade":
        true for the accounts that opened high-frequency trading before
        2024, whose balances KuCoin still keeps under ``trade_hf``, false for
        every other, whose balances are under ``trade``.  It says nothing
        about where orders go -- both place and read them through
        ``/api/v1/hf/orders`` -- but asking the wrong account for balances
        reads empty, not an error.  Read once and remembered.
        """
        opened = (await self._get_signed("/api/v1/hf/accounts/opened")).get("data")
        if not isinstance(opened, bool):
            raise OrderRejected(f"unreadable account type {opened!r}")
        self._balance_account = HF_TRADE if opened else CLASSIC_TRADE
        return self._balance_account

    async def balances(self, account_type: str | None = None) -> dict[str, Decimal]:
        """Available balance per currency, in the account's spot balances.

        Reads the *available* figure, not the total: funds held against a
        resting order are not ours to spend, and treating them as spendable
        is how an account double-commits.  ``account_type`` is ``trade`` or
        ``trade_hf``; without one, the account's own (``balance_account``,
        read now unless the preflight or an earlier call already did), since
        asking the wrong one reads empty, not an error.  ``main`` (the
        Funding account) is read for KCS alone: KuCoin may take the KCS fee
        deduction from it (support article 30380295503769).
        """
        account = account_type or self._balance_account or await self.balance_account()
        if account not in (CLASSIC_TRADE, HF_TRADE, FUNDING):
            raise OrderRejected(f"unknown trading account {account!r}")
        payload = await self._get_signed(f"/api/v1/accounts?type={account}")
        balances: dict[str, Decimal] = {}
        for row in payload.get("data") or []:
            if not isinstance(row, dict):
                continue
            currency = str(row.get("currency") or "").upper()
            try:
                available = Decimal(str(row.get("available") or "0"))
            except ArithmeticError:
                continue
            if currency:
                balances[currency] = balances.get(currency, Decimal(0)) + available
        return balances

    async def open_orders(self, symbol: str | None = None) -> list[dict]:
        """Orders still active on the spot account, newest first per market.

        Signed GETs, so they go out armed or not.  KuCoin's open-order list
        (``GET /api/v1/hf/orders/active/page``) needs a market, so without
        ``symbol`` the markets that have any open order are read first
        (``GET /api/v1/hf/orders/active/symbols``) and each is listed.  This
        trader only ever places immediate-or-cancel orders, so anything
        listed here is either one of ours caught in the moment before it
        finishes or an order placed by someone else with the same key --
        both a reason to stop and look before sending another.
        """
        if symbol is not None:
            markets = [_market(symbol)]
        else:
            payload = await self._get_signed("/api/v1/hf/orders/active/symbols")
            data = payload.get("data")
            listed = data.get("symbols") if isinstance(data, dict) else None
            if not isinstance(listed, list):
                raise OrderRejected(f"unreadable list of markets with open orders {data!r}")
            # Each name goes into a URL next, so it is checked like any
            # caller's symbol; one that is not a symbol stops the read.
            markets = list(dict.fromkeys(_market(str(name)) for name in listed))
        orders: list[dict] = []
        for key in markets:
            orders.extend(await self._open_orders_on(key))
        return orders

    async def _open_orders_on(self, key: str) -> list[dict]:
        """One market's open orders, page by page (at most 200 exist)."""
        orders: list[dict] = []
        for page in range(1, OPEN_ORDERS_PAGES + 1):
            payload = await self._get_signed(
                f"/api/v1/hf/orders/active/page?symbol={key}&pageNum={page}&pageSize={OPEN_ORDERS_PAGE}"
            )
            data = payload.get("data")
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                raise OrderRejected(f"unreadable open-order list {data!r}")
            orders.extend(item for item in items if isinstance(item, dict))
            pages = data.get("totalPage")
            if not isinstance(pages, int) or isinstance(pages, bool) or page >= pages:
                break
        return orders

    async def accounts(self) -> dict[str, float]:
        """Available balance per currency in the account's spot balances
        (``trade`` or ``trade_hf``, as ``balance_account`` says)."""
        return {currency: float(amount) for currency, amount in (await self.balances()).items()}

    async def preflight(
        self,
        symbols: list[str],
        needs: dict[str, Decimal | float | int | str] | None = None,
    ) -> "Preflight":
        """Read everything a first order depends on, and change nothing.

        The key's own record (``GET /api/v1/user/api-key``): its version,
        its permissions and the KuCoin site it belongs to.  Any permission
        but General, Spot, Transfer (withdrawal) and FlexTransfers (moving
        between the account's own Funding and Trading) is refused -- the
        system moves its own funds since 2026-10-02, and nothing else -- and
        so is any site but the global one this trader sends to.  The account's mode (``GET
        /api/ua/v2/account/mode``): a Unified Trading Account orders through
        an API this trader does not speak, so only ``CLASSIC`` passes.  The
        account type (``GET /api/v1/hf/accounts/opened``), which says where
        the spot balances are kept, and those balances against ``needs``;
        each symbol's rules; the account's actual fee on each symbol beside
        the class fee the engine reads from the ticker; and the clock
        against KuCoin's.

        Anything about the key or the account that cannot be read is a
        refusal too: an unverified key is not a verified one.  Every refusal
        about the key or the account is remembered, and this trader places
        no order while it stands.  A fee that cannot be read, or differs
        from the engine's, is reported in ``fees`` for the operator to
        judge; it is a cost, not a safety property, so it refuses nothing.
        """
        report = Preflight(key_version_sent=self.credentials.key_version)
        key_problems: list[str] = []

        # KuCoin's clock first, unsigned: it opens the connection before any
        # signed request is timestamped, and says how far off the clock is
        try:
            server = (await self._get_public("/api/v1/timestamp")).get("data")
            report.clock_skew_ms = int(time.time() * 1000) - int(server)
            if abs(report.clock_skew_ms) > MAX_CLOCK_SKEW_MS:
                report.problems.append(
                    f"the clock is {report.clock_skew_ms} ms off KuCoin's, past the "
                    f"{MAX_CLOCK_SKEW_MS:,} ms this trader allows: KuCoin refuses a request whose "
                    "KC-API-TIMESTAMP is too far from its own clock (400002). Synchronise the clock"
                )
        except (OrderRejected, OrderUncertain, TypeError, ValueError) as exc:
            report.problems.append(f"KuCoin's clock could not be read: {exc}")

        try:
            info = (await self._get_signed("/api/v1/user/api-key")).get("data")
            if not isinstance(info, dict):
                raise OrderRejected(f"unreadable key record {info!r}")
        except (OrderRejected, OrderUncertain) as exc:
            key_problems.append(
                f"the key's record (permissions, version, site) could not be read: {exc}"
                + (IP_HINT if "400006" in str(exc) else self._version_hint())
            )
        else:
            key_problems.extend(self._key_problems(report, info))

        try:
            report.account_mode = await self._account_mode()
            if report.account_mode != CLASSIC_MODE:
                key_problems.append(
                    f"the account is in {report.account_mode} mode, not {CLASSIC_MODE}: a Unified "
                    "Trading Account places orders through KuCoin's UTA API (/api/ua/v2/...), which "
                    "this trader does not speak. Switch the account back to Classic, or port the "
                    "trader first"
                )
        except (OrderRejected, OrderUncertain) as exc:
            key_problems.append(f"the account mode (Classic or Unified) could not be read: {exc}")

        try:
            report.balance_account = await self.balance_account()
            report.account_type = "hf" if report.balance_account == HF_TRADE else "classic"
        except (OrderRejected, OrderUncertain) as exc:
            key_problems.append(f"the account type (trade or trade_hf) could not be read: {exc}")

        account = report.balance_account
        if not account:
            # Reading the wrong account reads empty, which would look like
            # a shortfall rather than what it is.
            report.problems.append("the balances were not read: the account type is unknown")
        else:
            try:
                report.balances = await self.balances(account)
            except (OrderRejected, OrderUncertain) as exc:
                report.problems.append(f"the {account} balances could not be read: {exc}")
            for currency, amount in (needs or {}).items():
                wanted = to_decimal(amount)
                held = report.balances.get(currency.upper(), Decimal(0))
                if held < wanted:
                    report.problems.append(
                        f"{format_decimal(held)} {currency.upper()} available in {account}, "
                        f"{format_decimal(wanted)} needed"
                    )

        markets: list[str] = []
        for symbol in symbols:
            try:
                rules = await self.symbol_rules(symbol, max_age=0.0)
            except (OrderRejected, OrderUncertain) as exc:
                report.problems.append(f"{symbol}: rules could not be read: {exc}")
                continue
            report.rules[rules.symbol] = rules
            markets.append(rules.symbol)
            if not rules.enable_trading:
                report.problems.append(f"{rules.symbol} is not open for trading")
        report.fees = await self._fee_checks(markets)

        report.problems[:0] = key_problems
        self._key_refusal = "; ".join(key_problems)
        return report

    def _key_problems(self, report: Preflight, info: dict) -> list[str]:
        """Fill the report from the key's record; return what in it refuses the key."""
        report.permissions = [
            part.strip() for part in str(info.get("permission") or "").split(",") if part.strip()
        ]
        report.key_version = str(info.get("apiVersion") or "")
        report.key_remark = str(info.get("remark") or "")
        report.ip_restricted = bool(str(info.get("ipWhitelist") or "").strip())
        report.site_type = str(info.get("siteType") or "").strip()
        report.region = str(info.get("region") or "").strip()
        lowered = [permission.lower() for permission in report.permissions]
        report.refused_permissions = [
            permission for permission in report.permissions
            if permission.lower() not in ALLOWED_PERMISSIONS
        ]
        report.can_withdraw = any(
            permission in WITHDRAWAL_PERMISSIONS or "withdraw" in permission for permission in lowered
        )
        problems: list[str] = []
        if report.refused_permissions:
            problems.append(
                "the key has permissions beyond General, Spot, Transfer and FlexTransfers: "
                + ", ".join(report.refused_permissions)
                + ". Create a key with General, Spot, Withdraw (Transfer) and Universal Transfer "
                "(FlexTransfers) only"
            )
        if "spot" not in lowered:
            problems.append(
                f"the key has no spot trading permission ({', '.join(report.permissions) or 'none'})"
            )
        if report.key_version and report.key_version != self.credentials.key_version:
            problems.append(
                f"the key is version {report.key_version} but requests declare "
                f"{self.credentials.key_version}; set KUCOIN_API_KEY_VERSION={report.key_version}"
            )
        site = report.site_type.lower()
        if site != GLOBAL_SITE:
            if site == "turkey":
                problems.append(
                    "the key belongs to KuCoin Turkiye (siteType turkey), a separate site whose API "
                    "is https://api.kucoin.tr; this trader sends everything to https://api.kucoin.com "
                    "and does not support it"
                )
            elif site:
                problems.append(
                    f"the key belongs to KuCoin's {site} site (siteType {report.site_type}), not the "
                    "global one; this trader sends everything to https://api.kucoin.com and supports "
                    "only siteType global"
                )
            else:
                problems.append(
                    "the key's record does not say which KuCoin site it belongs to (no siteType); "
                    "this trader supports only the global site, https://api.kucoin.com"
                )
        return problems

    def _version_hint(self) -> str:
        """Why a key record may not read at all: a key declared at the wrong version."""
        if self.credentials.key_version == "3":
            return ""
        return (
            f". Requests declare key version {self.credentials.key_version}, and KuCoin refuses "
            "a request declaring the wrong one; keys created now are version 3, so if API "
            "Management shows 3, set KUCOIN_API_KEY_VERSION=3"
        )

    async def _account_mode(self) -> str:
        """``selfAccountMode`` from ``GET /api/ua/v2/account/mode``, upper-cased."""
        data = (await self._get_signed("/api/ua/v2/account/mode")).get("data")
        mode = data.get("selfAccountMode") if isinstance(data, dict) else None
        if not isinstance(mode, str) or not mode.strip():
            raise OrderRejected(f"unreadable account mode {data!r}")
        return mode.strip().upper()

    async def _fee_checks(self, markets: list[str]) -> dict[str, FeeCheck]:
        """Each market's taker fee: the account's own, and the ticker's class fee.

        The account's from ``GET /api/v1/trade-fees`` (signed, at most ten
        markets a request); the class fee from the public ticker
        (``GET /api/v1/market/stats``), ``takerFeeRate`` x
        ``takerCoefficient`` exactly as the engine reads it.  What cannot be
        read is noted on the check, not raised.
        """
        checks = {key: FeeCheck(symbol=key) for key in markets}
        keys = list(checks)
        for start in range(0, len(keys), TRADE_FEE_SYMBOLS):
            chunk = keys[start:start + TRADE_FEE_SYMBOLS]
            try:
                rows = (await self._get_signed(f"/api/v1/trade-fees?symbols={','.join(chunk)}")).get("data")
                if not isinstance(rows, list):
                    raise OrderRejected(f"unreadable fee list {rows!r}")
            except (OrderRejected, OrderUncertain) as exc:
                for key in chunk:
                    checks[key].problems.append(f"the account's fee could not be read: {exc}")
                continue
            for row in rows:
                key = str(row.get("symbol") or "").upper() if isinstance(row, dict) else ""
                if key in checks:
                    checks[key].taker = _decimal_or_none(row.get("takerFeeRate"))
                    checks[key].maker = _decimal_or_none(row.get("makerFeeRate"))
            for key in chunk:
                if checks[key].taker is None:
                    checks[key].problems.append("the account's fee list states no taker rate for it")
        for key in keys:
            try:
                stats = (await self._get_public(f"/api/v1/market/stats?symbol={key}")).get("data")
                if not isinstance(stats, dict):
                    raise OrderRejected(f"unreadable ticker {stats!r}")
            except (OrderRejected, OrderUncertain) as exc:
                checks[key].problems.append(f"the ticker's fee could not be read: {exc}")
                continue
            rate = _decimal_or_none(stats.get("takerFeeRate"))
            if not rate:
                checks[key].problems.append("the ticker states no taker fee rate")
                continue
            coefficient = _decimal_or_none(stats.get("takerCoefficient"))
            checks[key].class_taker = rate * (coefficient or Decimal(1))
        return checks

    async def place_limit_ioc(
        self,
        symbol: str,
        side: str,
        size_base: Decimal | float | int | str,
        limit_price: Decimal | float | int | str,
        client_id: str | None = None,
        closing: bool = False,
    ) -> OrderResult:
        """Send an immediate-or-cancel limit order: bounded in price and size.

        ``closing`` marks the hedge of a swap that has already settled: the
        rails let it through a halt (``SafetyRails.check``), since refusing
        it is what would leave a position open.

        The only order this trader places.  A market order on a thin book
        has no worst price -- it walks down the levels until it is filled --
        and the books this project trades are thin enough for a $50 order
        to cross several of them.  An IOC limit takes what is available at
        the limit or better and cancels the rest, so the worst outcome is a
        partial fill at an acceptable price, which the caller reads back and
        treats as an open position.

        ``size_base`` rounds down to the base increment; ``limit_price``
        rounds toward the stricter side of the price increment.  Both are
        checked against the market's minimums before anything is built.

        Sent to ``POST /api/v1/hf/orders/sync`` (``ORDER_ENDPOINT``), which
        answers after matching with the order's ``status`` and
        ``dealSize``; both are kept on the result.  Every uncertainty rule
        stands: an answer that is not a clear refusal, an accepted order
        with no id, or one answered for another clientOid raises
        ``OrderUncertain`` -- look it up by its clientOid, never send it
        again.
        """
        side = side.lower()
        if side not in ("buy", "sell"):
            raise OrderRejected(f"side must be buy or sell, got {side!r}")
        if self._key_refusal:
            raise OrderRejected(f"refused: the preflight found {self._key_refusal}")
        client_oid = client_id or new_client_oid()
        if not _CLIENT_OID.match(client_oid):
            raise OrderRejected(f"clientOid {client_oid!r} is not 1-40 letters, digits, - or _")
        wanted_size = to_decimal(size_base)
        wanted_price = to_decimal(limit_price)
        if not wanted_size > 0:
            raise OrderRejected(f"non-positive size {size_base}")
        if not wanted_price > 0:
            raise OrderRejected(f"non-positive limit price {limit_price}")

        # Rounded to the market's own increments, and checked against its
        # minimums, before anything is built: KuCoin rejects a size that is
        # not a multiple of baseIncrement, and a rejection after the swap
        # has settled leaves the cycle exposed.
        rules = await self.symbol_rules(symbol)
        size = rules.round_size(wanted_size)
        price = rules.round_price(wanted_price, side)
        problem = rules.refusal(size=size, price=price)
        if problem:
            raise OrderRejected(problem)
        order = {
            "clientOid": client_oid,
            "symbol": rules.symbol,
            "side": side,
            "type": "limit",
            "price": format_decimal(price),
            "size": format_decimal(size),
            "timeInForce": "IOC",
        }
        self._clear_with_rails(rules, size * price, order, closing=closing)

        # Serialised once and reused: the signature must cover the exact
        # bytes transmitted, and re-encoding is how the two diverge.
        body = json.dumps(order, separators=(",", ":"))
        request = sign_request(self.credentials, "POST", ORDER_ENDPOINT, body)
        payload = await self._send(
            request, {"data": {"orderId": f"dry-{client_oid[:12]}", "clientOid": client_oid}}
        )
        dry = bool(payload.get("dry"))
        data = payload.get("data") or {}
        if not isinstance(data, dict):
            data = {}
        order_id = str(data.get("orderId") or "")
        if not order_id and not dry:
            # Accepted, and no id to read its fill by: the order exists as
            # far as anyone can tell, so it is looked up by its clientOid,
            # never read as "not placed" and sold again.
            raise OrderUncertain(
                f"POST {ORDER_ENDPOINT} answered 200000 without an orderId for clientOid "
                f"{client_oid}: {payload!r}"
            )
        echoed = str(data.get("clientOid") or "")
        if echoed and echoed != client_oid and not dry:
            # The id may name somebody else's order, whose fill would be
            # booked as ours. Ours is found by its own clientOid instead.
            raise OrderUncertain(
                f"POST {ORDER_ENDPOINT} answered for clientOid {echoed}, not the {client_oid} "
                f"sent: {payload!r}"
            )
        return OrderResult(
            order_id=order_id,
            symbol=rules.symbol,
            side=side,
            size=size,
            price=price,
            dry=dry,
            client_oid=client_oid,
            raw=payload if not dry else {},
            request=request,
            status="" if dry else str(data.get("status") or "").strip().lower(),
            deal_size=None if dry else _decimal_or_none(data.get("dealSize")),
            cancelled_size=None if dry else cancelled_size(data),
        )

    def _clear_with_rails(self, rules: SymbolRules, value: Decimal, order: dict, closing: bool = False) -> None:
        """Put the order through the rails, and on the books, before sending.

        The order's notional is its own size times its own limit -- the
        most it can trade -- not a figure handed in by the caller.  Only
        dollar-quoted markets can be valued without a price from elsewhere,
        so an order on any other market is refused rather than guessed at.
        Unarmed, the same caps are checked (all but arming) and nothing is
        booked, so a rehearsal fails where the real order would.

        A clientOid is one order however often it is transmitted.  A resend
        -- only ever after a rate limit, which creates nothing -- is booked
        once: counting it again filled the day's
        order and notional caps with attempts, and a cap reached that way
        refuses the resend of a hedge whose swap has already settled.  The
        resend still clears the kill switch, since a halt means no more
        orders, and its transmission is still written down first.
        """
        if self.rails is None:
            return
        if rules.quote_currency not in USD_QUOTES:
            raise OrderRejected(
                f"the rails cannot value an order quoted in {rules.quote_currency}"
            )
        notional = float(value)
        client_oid = order["clientOid"]
        booked = self._booked.get(client_oid)
        if booked is not None:
            if booked != order:
                raise OrderRejected(
                    f"clientOid {client_oid} already names a different order: {booked}"
                )
            halted, reason = self.rails.is_halted()
            if halted and not closing:
                raise OrderRejected(f"refused by the safety rails: {reason or 'halted'}")
        else:
            try:
                self.rails.check(notional, kind=HEDGE, rehearsal=not self.armed, closing=closing)
            except (LimitBreached, TradingHalted) as exc:
                raise OrderRejected(f"refused by the safety rails: {exc}") from exc
        if not self.armed:
            return
        written = self.rails.record(
            "cex_order",
            {**order, "notional_usd": round(notional, 6), "resend": booked is not None, "closing": closing},
        )
        if written is False:
            raise OrderRejected("refused: the audit log could not record the order")
        if booked is None:
            if self.rails.note_order(notional, kind=HEDGE) is False:
                raise OrderRejected("refused: the books could not be written before the order")
            self._booked[client_oid] = dict(order)

    async def order_status(self, order_id: str, symbol: str) -> dict:
        """What actually filled, which is not what we asked for.

        ``GET /api/v1/hf/orders/{orderId}?symbol=``: KuCoin requires the
        market.  The record says ``active``, ``dealSize``, ``dealFunds``,
        ``fee``, ``feeCurrency``, ``cancelledSize`` and ``cancelReason``.
        """
        if not _CLIENT_OID.match(order_id or ""):
            raise OrderRejected(f"malformed order id {order_id!r}")
        key = _market(symbol)
        endpoint = f"/api/v1/hf/orders/{order_id}?symbol={key}"
        request = sign_request(self.credentials, "GET", endpoint)
        payload = await self._send(request, {"data": {"id": order_id, "dry": True}})
        return payload.get("data") or {}

    async def confirm_fill(
        self,
        order_id: str,
        symbol: str,
        *,
        checks: int = 5,
        delay: float = 0.5,
        matched_size: Decimal | None = None,
    ) -> Fill:
        """Read the order back until it is done, and report what it did.

        An IOC order finishes at once, but the record the exchange serves
        can lag it by a moment, so an order still shown active, or not yet
        found, is read again.  ``matched_size`` is the ``dealSize`` the
        placement itself answered once matching was done: a finished record
        that disagrees with it is read again too, since two answers about
        one order cannot both be booked.  One that stays active, stays in
        disagreement, or cannot be read at all raises ``OrderUncertain``:
        its fill is not known, which is not the same as its fill being zero.
        """
        try:
            key = _market(symbol)
        except OrderRejected as exc:
            raise OrderUncertain(f"order {order_id}: fill unknown, the market cannot be read ({exc})") from exc
        last = "not read"
        for attempt in range(max(1, checks)):
            if attempt:
                await asyncio.sleep(delay)
            try:
                fill = Fill.from_status(await self.order_status(order_id, key))
            except (OrderRejected, OrderUncertain, ValueError) as exc:
                last = f"{type(exc).__name__}: {exc}"
                continue
            if fill.order_id != order_id:
                last = f"asked for order {order_id} and was answered with {fill.order_id}"
                continue
            if fill.active:
                last = "still active"
                continue
            if matched_size is not None and fill.size != matched_size:
                last = (
                    f"its record says dealSize {fill.size}, the placement's answer said "
                    f"{matched_size}"
                )
                continue
            return fill
        raise OrderUncertain(f"order {order_id}: fill unknown after {checks} reads ({last})")

    async def find_order(self, client_oid: str, symbol: str | None = None) -> OrderLookup:
        """Find an order whose answer was lost, active or already settled.

        GETs only, on one market (KuCoin's order reads all need it).  First
        the clientOid lookup, ``GET
        /api/v1/hf/orders/client-order/{clientOid}?symbol=``, which returns
        the order active or done; then the market's done orders, ``GET
        /api/v1/hf/orders/done?symbol=&limit=100``, newest first, following
        ``lastId`` for a few pages, searched for the clientOid.  Found in
        either is ``FOUND``; anything else is ``UNKNOWN``.  Neither read can
        prove an order was never placed: placement is asynchronous, a
        record can lag its order, and KuCoin keeps a cancelled order -- an
        IOC that filled nothing -- for two days and a filled one for seven.
        Without a market nothing can be read, and that is ``UNKNOWN`` too.
        """
        if not _CLIENT_OID.match(client_oid or ""):
            return OrderLookup(UNKNOWN, detail=f"malformed clientOid {client_oid!r}")
        if symbol is None:
            return OrderLookup(
                UNKNOWN, detail="not looked up: KuCoin's order lookups need the market, and none was given"
            )
        try:
            key = _market(symbol)
        except OrderRejected:
            return OrderLookup(UNKNOWN, detail=f"not a KuCoin symbol: {symbol!r}")
        details: list[str] = []
        try:
            payload = await self._get_signed(f"/api/v1/hf/orders/client-order/{client_oid}?symbol={key}")
        except (OrderRejected, OrderUncertain) as exc:
            details.append(f"clientOid lookup: {exc}")
        else:
            data = payload.get("data")
            if self._names(data, client_oid, key):
                return OrderLookup(FOUND, order=data)
            details.append(f"clientOid lookup: not found ({data!r})")

        last_id = ""
        seen = 0
        for _ in range(DONE_ORDERS_PAGES):
            endpoint = f"/api/v1/hf/orders/done?symbol={key}&limit={DONE_ORDERS_LIMIT}"
            if last_id:
                endpoint += f"&lastId={last_id}"
            try:
                payload = await self._get_signed(endpoint)
            except (OrderRejected, OrderUncertain) as exc:
                details.append(f"done orders: {exc}")
                return OrderLookup(UNKNOWN, detail="; ".join(details))
            data = payload.get("data")
            items = data.get("items") if isinstance(data, dict) else None
            if not isinstance(items, list):
                details.append(f"done orders: unreadable answer {data!r}")
                return OrderLookup(UNKNOWN, detail="; ".join(details))
            for item in items:
                if self._names(item, client_oid, key):
                    return OrderLookup(FOUND, order=item)
            seen += len(items)
            following = str(data.get("lastId") or "")
            if len(items) < DONE_ORDERS_LIMIT or not following.isdigit() or following == last_id:
                break
            last_id = following
        details.append(f"done orders: not among the latest {seen} on {key}")
        return OrderLookup(UNKNOWN, detail="; ".join(details))

    @staticmethod
    def _names(order: object, client_oid: str, market: str) -> bool:
        """Whether a record is the order looked for: its clientOid, an id, and
        not another market's.  A record that does not say its clientOid is
        not taken on trust -- found, its fill would be booked as ours."""
        if not isinstance(order, dict) or not order.get("id"):
            return False
        if order.get("clientOid") != client_oid:
            return False
        stated = str(order.get("symbol") or "").upper()
        return not stated or stated == market
