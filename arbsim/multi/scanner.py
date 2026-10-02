"""Step 2: the scanner -- the live decision on every route, every second.

Read-only: no key is loaded, nothing is signed or sent.  Each second:

1. every pool in the universe is read at one block (one multicall);
2. every route's KuCoin book comes from the websocket, less what earlier
   paper fills took (``BookMemory``), and its pool price carries our own
   earlier paper swaps (``Footprints``);
3. the engine's taker condition is evaluated at each notional of the ladder
   (``arbsim.live.once.taker_condition``); where it points a way, the pool's
   quoter is asked for every such size of every such route in one batch;
4. the live decision (``arbsim.live.runner.price_opportunity``: the quote,
   the book walked to the hedge's limit, the minimum profit) is taken at
   each size and the best is the trade, as the trader would send it; a book
   older than 3 s is read again over REST first, as ``LiveLoop`` does;
5. a trade is booked as a paper trade, the route waits out a cycle and the
   cooldown, and the trade is priced again at our latency (``paper``).

Every ten minutes each route's watched seconds, the seconds its condition
and its decision held, and its depth within 25 bps are written, and the list
is scored (``arbsim.multi.score``).  Triangular routes (WBNB pools) are
decided the same way with the bridge's book (``BNB-USDT``) as a second
hedge; the trader does not place that leg yet, so they are watched only.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from dataclasses import dataclass, field, replace
from decimal import Decimal

from ..config import Config
from ..core.amm import Side, slippage_exact
from ..core.models import Strategy
from ..core.orderbook import OrderBook
from ..core.costs import SWAP_GAS_UNITS, gas_usd_from_price
from ..live.cycle import Direction
from ..live.evm_trade import current_fees
from ..live.kucoin_trade import SymbolRules
from ..live.once import TakerCondition, quote_raw_for_usd, raw_from_units, sale_size, taker_condition
from ..live.runner import RouteSetup, Settings, price_opportunity
from ..live.ws_book import REST_BOOK_URL
from ..sim.bookmemory import BookMemory
from ..sim.quoting import (
    breakeven_spread_bps,
    build_quote,
    choose_spread_bps,
    quote_is_marketable,
    reference_price_usd,
    venue_fees,
)
from .chain import PoolKey, PoolReader, QuoteRequest, log_move, pool_key
from .paper import (
    Footprints,
    adjusted_out,
    Latency,
    PaperSettings,
    PaperTrade,
    PoolReading,
    amount_in_for,
    as_fill,
    land,
    land_triangular,
    settle,
    slippage_bps,
    triangular_executable,
)
from .universe import BRIDGES, WATCHED_RULES, decision_route, rules_from_spec

logger = logging.getLogger(__name__)

BUCKET_S = 600.0
"""Observation windows and the list are written every ten minutes."""
DEPTH_SAMPLE_S = 60.0
POOL_MAX_AGE_S = 5.0
"""A pool reading older than this is not decided on: the read is failing."""
BRIDGE_SYMBOL = "BNB-USDT"
EXTRA_SYMBOLS = (BRIDGE_SYMBOL, "KCS-USDT")
DEPTH_BPS = 25.0


def make_config(kcs_discount: bool = True) -> Config:
    """The decision's configuration, as ``live_run`` builds it."""
    config = Config()
    config.fees.holds_kcs = bool(kcs_discount)
    return config


def depth_within(book: OrderBook, bps: float) -> tuple[float, float]:
    """Dollars on each side within ``bps`` of its own touch: (bids, asks)."""
    if not book.is_valid:
        return 0.0, 0.0
    bid0, ask0 = book.best_bid, book.best_ask
    bids = sum(l.price * l.size for l in book.bids if l.price >= bid0 * (1 - bps / 1e4))
    asks = sum(l.price * l.size for l in book.asks if l.price <= ask0 * (1 + bps / 1e4))
    return bids, asks


def triangular_condition(route, pool, book: OrderBook, config: Config, notional: float, bridge_mid: float,
                         now: float) -> TakerCondition:
    """``taker_condition`` for a WBNB pool: the reference is the pool's price
    times BNB's, and the break-even counts the bridge market's fee
    (``triangular_trade_cost``).  Same quote, same marketability test."""
    fees = venue_fees(route, config)
    empty = TakerCondition(direction="", reference=0.0, breakeven_bps=0.0, spread_bps=0.0, our_bid=0.0,
                           our_ask=0.0, best_bid=book.best_bid if book.is_valid else 0.0,
                           best_ask=book.best_ask if book.is_valid else 0.0, edge_bps=0.0,
                           taker_fee=fees.cex_market_fee)
    if not book.is_valid or not bridge_mid > 0:
        return empty
    reference = reference_price_usd(route, pool, bridge_mid)
    if reference <= 0:
        return empty
    dex_slippage = slippage_exact(pool, notional / reference, Side.SELL_BASE)
    breakeven = breakeven_spread_bps(route, config, notional, dex_slippage, 0.0, style="taker")
    spread = choose_spread_bps(route, config, notional, dex_slippage, 0.0, style="taker")
    quote = build_quote(route, pool, bridge_mid, notional, notional, spread, now)
    bid_ok, ask_ok = quote_is_marketable(quote, book)
    direction = Direction.BUY_CEX_SELL_DEX if bid_ok else (Direction.BUY_DEX_SELL_CEX if ask_ok else "")
    edge = max((book.best_bid / reference - 1.0) * 1e4, (1.0 - book.best_ask / reference) * 1e4)
    return TakerCondition(direction=direction, reference=reference, breakeven_bps=breakeven, spread_bps=spread,
                          our_bid=quote.bid_price, our_ask=quote.ask_price, best_bid=book.best_bid,
                          best_ask=book.best_ask, edge_bps=edge, taker_fee=fees.cex_market_fee)


@dataclass
class Bucket:
    start: float
    seen: int = 0
    cond: dict = field(default_factory=lambda: {Direction.BUY_DEX_SELL_CEX: 0, Direction.BUY_CEX_SELL_DEX: 0})
    trade: dict = field(default_factory=lambda: {Direction.BUY_DEX_SELL_CEX: 0, Direction.BUY_CEX_SELL_DEX: 0})
    max_edge_bps: float = -1e9
    capped: int = 0
    """Seconds the gap was above the cap on a tradeable edge."""
    depth: list = field(default_factory=list)
    """(bid dollars, ask dollars) within 25 bps, once a minute."""
    mids: list = field(default_factory=list)
    last_sample: float = 0.0
    trades: int = 0


@dataclass
class RouteState:
    spec: dict
    key: PoolKey
    rules: SymbolRules
    base_is_token0: bool
    busy_until: float = 0.0
    episode: dict | None = None
    bucket: Bucket | None = None

    @property
    def route_id(self) -> str:
        return self.spec["route_id"]

    @property
    def triangular(self) -> bool:
        return self.spec.get("strategy") == Strategy.TRIANGULAR.value

    @property
    def paper_trades(self) -> bool:
        """Only a route that could be closed is paper-traded; every route is watched."""
        return not self.spec.get("offlist")


@dataclass
class Candidate:
    """One route this second: its snapshot and the sizes its condition allows."""

    state: RouteState
    book: OrderBook
    age: float
    source: str
    reading: PoolReading
    setup: RouteSetup | None
    base_shift: float
    conditions: dict = field(default_factory=dict)
    """notional -> TakerCondition."""
    requests: dict = field(default_factory=dict)
    """(direction, amount_in) -> index into the second's quote batch."""
    sized: dict = field(default_factory=dict)
    """notional -> (direction, amount_in): the swap each size of the ladder sends."""
    capped: bool = False
    """The gap was above the engine's cap on a tradeable edge this second."""


@dataclass
class Stats:
    started: float = field(default_factory=time.time)
    seconds: int = 0
    pool_reads_failed: int = 0
    observed: int = 0
    conditions: int = 0
    decided: int = 0
    near_misses: int = 0
    booked: int = 0
    landed: int = 0
    unpriced: int = 0
    reverted: int = 0
    exposed: int = 0
    delivered_usd: float = 0.0
    delivered_by: dict = field(default_factory=dict)
    """Delivered dollars by kind of route: ``tradable`` (the trader can carry
    it and it is on the list), ``watched`` (on the list, another venue or a
    triangular pool), ``off the list`` (a tax, closed transfers, a mismatch):
    a total that mixed them once read $579.09 for Gate, $570.52 of it LUCIC's
    4.5% tax."""
    rest_reads: int = 0
    step_ms_last: float = 0.0
    step_ms_max: float = 0.0
    route_errors: int = 0
    parts_ms: dict = field(default_factory=dict)
    """The last second's time by part: the pool read, the conditions, the
    quote batch, the decisions; and how many quotes it asked for."""


class Scanner:
    """The scanner loop over a universe of route specifications.

    ``books`` is a ``KuCoinBooks`` (or a fake with ``book(symbol)``),
    ``reader`` a ``PoolReader``, ``store`` a ``Store``; ``http`` serves the
    REST re-read of a stale book.  ``on_bucket(now)`` is called every ten
    minutes after the observation windows are written (the list)."""

    def __init__(self, *, store, books, reader: PoolReader, rpc, http=None, settings: PaperSettings | None = None,
                 latency: Latency | None = None, config: Config | None = None, clock=time.time,
                 sleep=asyncio.sleep, out=print, on_bucket=None, watch=None) -> None:
        self.store, self.books, self.reader, self.rpc, self.http = store, books, reader, rpc, http
        self.watch = watch
        """``WatchBooks`` for MEXC and Gate, or None."""
        self.settings = settings or PaperSettings()
        self.latency = latency or Latency()
        self.config = config or make_config()
        self.config_plain = make_config(kcs_discount=False)
        """For a watched venue, whose fee arrives with its own discount applied."""
        self.clock, self.sleep, self.out = clock, sleep, out
        self.on_bucket = on_bucket
        self.memory = BookMemory()
        self.footprints = Footprints()
        self.states: dict[str, RouteState] = {}
        self.stats = Stats()
        self.gas_price_wei = 50_000_000
        self.tasks: set[asyncio.Task] = set()
        self.stop_requested = False
        self._last_gas = 0.0
        self._bucket_start = 0.0
        self.bridge_rules: SymbolRules | None = None
        self.bridge_fee_rates: tuple[float, float] = (0.001, 0.001)
        self._error_shown: dict[str, float] = {}

    # -- the universe ---------------------------------------------------------------

    def load(self, specs: list[dict]) -> None:
        """Take the routes the scanner can read: a pool family it decodes and
        decimals known.  A route already watched keeps its state."""
        states: dict[str, RouteState] = {}
        for spec in specs:
            key = pool_key(spec)
            rules = rules_from_spec(spec) if spec.get("rules") else None
            if key is None or rules is None:
                continue
            old = self.states.get(spec["route_id"])
            if old is not None:
                old.spec, old.key, old.rules = spec, key, rules
                states[spec["route_id"]] = old
            else:
                states[spec["route_id"]] = RouteState(spec=spec, key=key, rules=rules,
                                                      base_is_token0=spec["base_address"].lower() == key.token0)
        self.states = states

    def symbols(self) -> list[str]:
        """KuCoin's markets to stream."""
        return sorted({s.spec["symbol"] for s in self.states.values() if s.spec["venue"] == "kucoin"}
                      | set(EXTRA_SYMBOLS))

    def watch_symbols(self) -> dict[str, list[str]]:
        """Each watched venue's markets to stream, its BNB market included."""
        out: dict[str, set[str]] = {}
        for state in self.states.values():
            venue = state.spec["venue"]
            if venue != "kucoin":
                out.setdefault(venue, {BRIDGES[venue]}).add(state.spec["symbol"])
        return {venue: sorted(symbols) for venue, symbols in out.items()}

    def pool_keys(self) -> list[PoolKey]:
        return list({s.key.address: s.key for s in self.states.values()}.values())

    # -- a route's venue -------------------------------------------------------------

    def book_of(self, venue: str, symbol: str):
        """(book, age, source) for a market on any venue, or None."""
        if venue == "kucoin":
            return self.books.book(symbol)
        return self.watch.book(venue, symbol) if self.watch is not None else None

    def config_for(self, spec: dict) -> Config:
        return self.config if spec.get("venue") == "kucoin" else self.config_plain

    def bridge_of(self, spec: dict) -> str:
        return BRIDGES.get(spec.get("venue") or "kucoin", BRIDGE_SYMBOL)

    def bridge_rules_for(self, spec: dict) -> SymbolRules | None:
        if spec.get("venue") == "kucoin":
            return self.bridge_rules
        return SymbolRules.from_api(dict(WATCHED_RULES, symbol=self.bridge_of(spec), baseCurrency="BNB",
                                         quoteCurrency="USDT"))

    # -- prices the decision needs ---------------------------------------------------

    def mid(self, symbol: str, venue: str = "kucoin") -> float:
        got = self.book_of(venue, symbol)
        return got[0].mid_price if got is not None and got[0].is_valid else 0.0

    def gas_usd(self) -> float:
        return gas_usd_from_price(self.gas_price_wei, self.mid("BNB-USDT"), SWAP_GAS_UNITS)

    async def refresh_gas(self, now: float) -> None:
        if now - self._last_gas < 60.0:
            return
        self._last_gas = now
        try:
            fees = await current_fees(self.rpc, "bsc")
            self.gas_price_wei = int(fees.get("gasPrice") or fees.get("maxFeePerGas") or self.gas_price_wei)
        except Exception as exc:  # noqa: BLE001 - the last price serves until the next read
            logger.debug("gas price unread: %s", exc)

    # -- one second --------------------------------------------------------------------

    def snapshot(self, state: RouteState, now: float) -> Candidate | None:
        """The route's book and pool this second, or None when either is missing.

        A route whose gap at the touch is under its condition's floor is
        recorded with that gap and nothing else is built for it: the ladder,
        the book memory and the decision's objects are for routes that could
        meet the condition (most routes, most seconds, cannot)."""
        spec = state.spec
        got = self.book_of(spec["venue"], spec["symbol"])
        pool = self.reader.latest.get(state.key.address)
        if got is None or pool is None or now - pool.observed_at > POOL_MAX_AGE_S:
            return None
        book, age, source = got
        if not book.is_valid:
            return None
        base = spec["base_address"]
        shift = self.footprints.base_shift(state.key.address, state.base_is_token0)
        price = pool.price_native(base) * math.exp(shift)
        reserve_base, reserve_quote = pool.reserves(base)
        if reserve_base is not None and reserve_quote is not None and shift:
            reserve_base, reserve_quote = reserve_base * math.exp(-shift / 2), reserve_quote * math.exp(shift / 2)
        reading = PoolReading(price_native=price, reserve_base=reserve_base, reserve_quote=reserve_quote,
                              observed_at=pool.observed_at, block=pool.block)
        cand = Candidate(state=state, book=book, age=age, source=source, reading=reading, setup=None,
                         base_shift=shift)
        if self.below_floor(cand):
            return cand
        if self.memory.holds(spec["symbol"]):
            cand.book = self.memory.effective(book, now)
            if not cand.book.is_valid:
                return None
        if not state.triangular:
            cand.setup = self.route_setup(state, price)
        return cand

    def route_setup(self, state: RouteState, price_native: float) -> RouteSetup:
        spec = state.spec
        route = decision_route(spec, price_native, 1.0, self.gas_usd())
        # MEXC writes WODUSDT and Gate WOD_USDT: the names come from the spec
        base_symbol, quote_symbol = spec["base"], state.rules.quote_currency or "USDT"
        return RouteSetup(
            route=route, symbol=spec["symbol"], chain=spec["chain"], dex=spec.get("dex") or "",
            pool=spec["pool"], base=spec["base_address"], quote=spec["quote_address"], base_symbol=base_symbol,
            quote_symbol=quote_symbol, native="BNB", kind=spec["kind"], fee_bps=spec.get("fee_bps"), stable=None,
            factory="", pool_factory=spec.get("pool_factory") or "", base_decimals=int(spec["base_decimals"]),
            quote_decimals=int(spec["quote_decimals"]), rules=state.rules,
        )

    def conditions(self, cand: Candidate, now: float) -> None:
        """The condition at each notional of the ladder, and the quotes it needs."""
        state = cand.state
        config = self.config_for(state.spec)
        if cand.conditions:
            return  # under the floor: recorded by ``below_floor``
        if state.triangular:
            bridge_mid = self.mid(self.bridge_of(state.spec), state.spec["venue"])
            route = decision_route(state.spec, cand.reading.price_native, bridge_mid, self.gas_usd(),
                                   bridge_fees=self.bridge_fees(state.spec))
            snapshot = route.pool.repriced(price_native=cand.reading.price_native,
                                           reserve_base=cand.reading.reserve_base,
                                           reserve_quote=cand.reading.reserve_quote,
                                           observed_at=cand.reading.observed_at, fee_bps=state.spec.get("fee_bps"))
            routed = replace(route, pool=snapshot)
            for notional in self.settings.notionals():
                cand.conditions[notional] = (triangular_condition(routed, snapshot.to_pool(), cand.book, config,
                                                                  notional, bridge_mid, now), routed)
            return
        snapshot = cand.setup.route.pool.repriced(
            price_native=cand.reading.price_native, reserve_base=cand.reading.reserve_base,
            reserve_quote=cand.reading.reserve_quote, observed_at=cand.reading.observed_at,
            fee_bps=cand.setup.fee_bps)
        routed = replace(cand.setup.route, pool=snapshot)
        for notional in self.settings.notionals():
            cand.conditions[notional] = (taker_condition(routed, snapshot.to_pool(), cand.book, config, notional,
                                                         now=now), routed)

    def floor_bps(self, spec: dict) -> float:
        """The least spread the condition can ask of this route at any size.

        The condition's spread is break-even plus the target margin, clamped
        to the configured band (``choose_spread_bps``), and break-even is at
        least the two fees -- the token market's taker fee (after the KCS
        discount on KuCoin), the pool's fee, and on a triangular route the
        bridge market's fee."""
        config = self.config_for(spec)
        strategy = config.strategy
        if not strategy.auto_spread:
            return strategy.spread_bps
        taker = float(spec.get("cex_taker_fee") or config.fees.cex_taker_fee)
        bridge = 0.0
        if spec.get("strategy") == Strategy.TRIANGULAR.value:
            bridge = self.bridge_fees(spec)[1]
        if config.fees.holds_kcs:
            taker *= 1.0 - config.fees.kcs_discount
            bridge *= 1.0 - config.fees.kcs_discount
        fees_bps = (taker + bridge) * 1e4 + float(spec.get("fee_bps") or 0.0)
        return max(strategy.min_spread_bps, fees_bps + strategy.target_margin_bps)

    def below_floor(self, cand: Candidate) -> bool:
        """True when the gap at the touch is under ``floor_bps``: no size can
        meet the condition, so the ladder is skipped and the second is
        recorded with its gap alone.  Measured on the book as it stands,
        before our own fills are taken off it, which can only widen the gap
        this lets through, never hide one."""
        spec = cand.state.spec
        reference = cand.reading.price_native
        if cand.state.triangular:
            reference *= self.mid(self.bridge_of(spec), spec["venue"])
        smallest = self.settings.notionals()[0]
        if not reference > 0:
            # no price for the pool in dollars yet (the bridge book has not arrived)
            cand.conditions[smallest] = (TakerCondition(
                direction="", reference=0.0, breakeven_bps=0.0, spread_bps=0.0, our_bid=0.0, our_ask=0.0,
                best_bid=cand.book.best_bid, best_ask=cand.book.best_ask, edge_bps=0.0, taker_fee=0.0,
                reason="no dollar price for the pool"), None)
            return True
        edge = max(cand.book.best_bid / reference - 1.0, 1.0 - cand.book.best_ask / reference) * 1e4
        cap = self.config_for(spec).strategy.max_tradeable_edge_bps
        if edge > cap:
            # the engine's rule: a gap this wide is a different asset under the
            # ticker or a stale feed, never an edge; counted, never traded
            cand.capped = True
            cand.conditions[smallest] = (TakerCondition(
                direction="", reference=reference, breakeven_bps=0.0, spread_bps=0.0, our_bid=0.0, our_ask=0.0,
                best_bid=cand.book.best_bid, best_ask=cand.book.best_ask, edge_bps=edge, taker_fee=0.0,
                reason=f"a {edge:,.0f} bps gap is above the {cap:,.0f} bps cap: not an edge"), None)
            return True
        floor = self.floor_bps(spec)
        if edge >= floor:
            return False
        cand.conditions[smallest] = (TakerCondition(
            direction="", reference=reference, breakeven_bps=floor, spread_bps=floor, our_bid=0.0, our_ask=0.0,
            best_bid=cand.book.best_bid, best_ask=cand.book.best_ask, edge_bps=edge, taker_fee=0.0,
            reason="the gap is under the condition's floor"), None)
        return True

    def bridge_fees(self, spec: dict) -> tuple[float, float]:
        """The bridge market's (maker, taker): KuCoin's BNB-USDT before its KCS
        discount, from its ticker; a watched venue's at its own taker fee."""
        if spec.get("venue") == "kucoin":
            return self.bridge_fee_rates
        fee = float(spec.get("cex_taker_fee") or 0.001)
        return fee, fee

    def quote_requests(self, cand: Candidate, batch: list[QuoteRequest]) -> None:
        state, spec = cand.state, cand.state.spec
        bd, qd = int(spec["base_decimals"]), int(spec["quote_decimals"])
        for notional, (condition, _) in cand.conditions.items():
            direction = condition.direction
            if not direction:
                continue
            if state.triangular:
                if direction == Direction.BUY_DEX_SELL_CEX:
                    bnb = self.mid(self.bridge_of(spec), spec["venue"])
                    amount = quote_raw_for_usd(notional, bnb, qd) if bnb > 0 else 0
                else:
                    reference = condition.reference
                    amount = raw_from_units(sale_size(notional, reference, state.rules), bd) if reference > 0 else 0
            else:
                amount = amount_in_for(direction, notional, condition.reference or cand.reading.price_native,
                                       state.rules, bd, qd)
            if amount <= 0:
                continue
            cand.sized[notional] = (direction, amount)
            if (direction, amount) in cand.requests:
                continue
            token_in = spec["quote_address"] if direction == Direction.BUY_DEX_SELL_CEX else spec["base_address"]
            cand.requests[(direction, amount)] = len(batch)
            batch.append(QuoteRequest(state.key, token_in.lower(), amount))

    async def decide_two_point(self, cand: Candidate, answers: list, now: float):
        """The live decision at every size the condition allows; the best trade."""
        best = None
        near = None

        async def quote_out(direction: str, amount_in: int) -> int | None:
            index = cand.requests.get((direction, amount_in))
            answer = answers[index] if index is not None else None
            if answer is None:
                return None
            return adjusted_out(answer.amount_out_raw, direction, cand.base_shift)

        for notional, (condition, _) in cand.conditions.items():
            if not condition.direction:
                continue
            settings = Settings(notional=notional, margin_bps=self.settings.margin_bps,
                                min_profit_usd=self.settings.min_profit_usd)
            _, opp = await price_opportunity(cand.setup, self.config_for(cand.state.spec), settings, cand.book,
                                             cand.reading, quote_out, now=now, book_age=cand.age,
                                             book_source=cand.source)
            if opp is None:
                continue
            if opp.decision.trade:
                if best is None or (opp.priced.pnl_usd or 0.0) > (best[0].priced.pnl_usd or 0.0):
                    best = (opp, notional)
            elif near is None:
                near = opp
        return best, near

    def decide_triangular(self, cand: Candidate, answers: list):
        state, spec = cand.state, cand.state.spec
        bridge = self.book_of(spec["venue"], self.bridge_of(spec))
        bridge_rules = self.bridge_rules_for(spec)
        if bridge is None or bridge_rules is None:
            return None
        bridge_book = bridge[0]
        best = None
        bd, qd = int(spec["base_decimals"]), int(spec["quote_decimals"])
        for notional, (condition, routed) in cand.conditions.items():
            direction = condition.direction
            if not direction or notional not in cand.sized:
                continue
            _, amount = cand.sized[notional]
            index = cand.requests.get((direction, amount))
            answer = answers[index] if index is not None else None
            if answer is None:
                continue
            out = adjusted_out(answer.amount_out_raw, direction, cand.base_shift)
            if direction == Direction.BUY_DEX_SELL_CEX:
                dex_in, dex_out = Decimal(amount).scaleb(-qd), Decimal(out).scaleb(-bd)
            else:
                dex_in, dex_out = Decimal(amount).scaleb(-bd), Decimal(out).scaleb(-qd)
            fees = venue_fees(routed, self.config_for(spec))
            pnl, size, limit, leg, problem = triangular_executable(
                direction, dex_in=dex_in, dex_out=dex_out, token_rules=state.rules, bridge_rules=bridge_rules,
                book=cand.book, bridge_book=bridge_book, margin_bps=self.settings.margin_bps,
                taker_fee=fees.cex_market_fee, bridge_fee=fees.bridge_market_fee, gas_usd=routed.gas_usd)
            if problem or pnl is None or pnl < self.settings.min_profit_usd:
                continue
            if best is None or pnl > best[0]:
                best = (pnl, notional, direction, amount, out, size, limit, leg, condition, fees.cex_market_fee)
        return best

    # -- booking and landing ------------------------------------------------------------

    def book_two_point(self, cand: Candidate, opp, notional: float, now: float) -> PaperTrade:
        state = cand.state
        priced = opp.priced
        trade = PaperTrade(
            route_id=state.route_id, t=now, direction=opp.direction, notional=notional,
            amount_in_raw=opp.amount_in_raw, quoted_out_raw=opp.quoted_out_raw, hedge_size=priced.size,
            limit=opp.limit, cex_price=opp.cex_price, decided_usd=priced.pnl_usd or 0.0,
            gas_usd=cand.setup.route.gas_usd, taker_fee=opp.condition.taker_fee,
            base_decimals=cand.setup.base_decimals, quote_decimals=cand.setup.quote_decimals,
            slippage_bps=slippage_bps(priced.pnl_usd, self.settings.min_profit_usd, notional,
                                      self.settings.slippage_bps),
            edge_bps=opp.condition.edge_bps, book_age_s=cand.age, block=cand.reading.block,
        )
        trade.detail = {"book_source": cand.source, "breakeven_bps": opp.condition.breakeven_bps,
                        "condition_bps": opp.condition.spread_bps, "reference": opp.condition.reference,
                        "footprint_bps": cand.base_shift * 1e4, "kind": state.spec.get("kind")}
        return trade

    def book_triangular(self, cand: Candidate, best, now: float) -> tuple[PaperTrade, object]:
        pnl, notional, direction, amount, out, size, limit, leg, condition, taker = best
        spec = cand.state.spec
        trade = PaperTrade(
            route_id=cand.state.route_id, t=now, direction=direction, notional=notional, amount_in_raw=amount,
            quoted_out_raw=out, hedge_size=size, limit=limit,
            cex_price=condition.best_ask if direction == Direction.BUY_CEX_SELL_DEX else condition.best_bid,
            decided_usd=pnl, gas_usd=self.gas_usd(), taker_fee=taker, base_decimals=int(spec["base_decimals"]),
            quote_decimals=int(spec["quote_decimals"]),
            slippage_bps=slippage_bps(pnl, self.settings.min_profit_usd, notional, self.settings.slippage_bps),
            edge_bps=condition.edge_bps, book_age_s=cand.age, block=cand.reading.block,
        )
        trade.detail = {"book_source": cand.source, "triangular": True, "bridge_size": str(leg.size),
                        "bridge_limit": str(leg.limit), "breakeven_bps": condition.breakeven_bps,
                        "footprint_bps": cand.base_shift * 1e4, "kind": spec.get("kind")}
        return trade, leg

    async def sleep_until(self, t: float) -> None:
        left = t - self.clock()
        if left > 0:
            await self.sleep(left)

    async def requote(self, state: RouteState, trade: PaperTrade, own_shift: float = 0.0):
        """The pool's answer now to the trade's swap, with our footprint on it
        (less ``own_shift``: this trade's own move, for the slower pricing)."""
        token_in = (state.spec["quote_address"] if trade.direction == Direction.BUY_DEX_SELL_CEX
                    else state.spec["base_address"]).lower()
        answers = await self.reader.quote([QuoteRequest(state.key, token_in, trade.amount_in_raw)])
        answer = answers[0]
        if answer is None:
            return None, None
        shift = self.footprints.base_shift(state.key.address, state.base_is_token0) - own_shift
        return adjusted_out(answer.amount_out_raw, trade.direction, shift), answer

    def hedge_book(self, venue: str, symbol: str, now: float, remembered: bool = True) -> OrderBook | None:
        got = self.book_of(venue, symbol)
        if got is None:
            return None
        return self.memory.effective(got[0], now) if remembered else got[0]

    async def land_trade(self, state: RouteState, trade: PaperTrade, leg=None) -> None:
        """Price the trade at our latency and twice it, then write it."""
        try:
            lat = self.latency
            await self.sleep_until(trade.t + lat.swap_s)
            out, answer = await self.requote(state, trade)
            before = self.reader.latest.get(state.key.address)
            await self.sleep_until(trade.t + lat.hedge_s)
            now = self.clock()
            venue = state.spec["venue"]
            book = self.hedge_book(venue, state.spec["symbol"], now)
            bridge_book = self.hedge_book(venue, self.bridge_of(state.spec), now) if leg is not None else None
            if out is None or book is None or (leg is not None and bridge_book is None):
                self.stats.unpriced += 1
                return
            if leg is None:
                first = land(trade, out, book, state.rules)
            else:
                first = land_triangular(trade, out, book, bridge_book, state.rules, leg)
            own = 0.0
            if not first.reverted:
                if first.taken:
                    side = "bids" if trade.direction == Direction.BUY_DEX_SELL_CEX else "asks"
                    raw = self.book_of(venue, state.spec["symbol"])
                    self.memory.record(state.spec["symbol"], side, as_fill(first.taken), now,
                                       raw[0] if raw else book, owner=state.route_id)
                if answer is not None and answer.price01_after and before is not None:
                    move01 = log_move(before.price01, answer.price01_after)
                    self.footprints.add(state.key.address, move01)
                    own = move01 if state.base_is_token0 else -move01
            await self.sleep_until(trade.t + lat.robust_factor * lat.swap_s)
            slow_out, _ = await self.requote(state, trade, own_shift=own)
            await self.sleep_until(trade.t + lat.robust_factor * lat.hedge_s)
            later = self.clock()
            slow_book = self.hedge_book(venue, state.spec["symbol"], later, remembered=False)
            slow_bridge = (self.hedge_book(venue, self.bridge_of(state.spec), later, remembered=False)
                           if leg is not None else None)
            robust = None
            if slow_out is not None and slow_book is not None:
                if leg is None:
                    robust = land(trade, slow_out, slow_book, state.rules)
                elif slow_bridge is not None:
                    robust = land_triangular(trade, slow_out, slow_book, slow_bridge, state.rules, leg)
            settle(trade, first, robust, self.settings.dust_usd)
            self.store.add_paper_trade(trade.as_row())
            self.stats.landed += 1
            self.stats.reverted += int(trade.reverted)
            self.stats.exposed += int(trade.exposed)
            self.stats.delivered_usd += trade.delivered_usd or 0.0
            kind = ("off the list" if state.spec.get("offlist") else
                    "tradable" if state.spec.get("tradable") else "watched")
            self.stats.delivered_by[kind] = self.stats.delivered_by.get(kind, 0.0) + (trade.delivered_usd or 0.0)
        except Exception as exc:  # noqa: BLE001 - one paper trade, never the scanner
            logger.warning("landing %s failed: %r", trade.route_id, exc)
            self.stats.unpriced += 1

    def spawn(self, coro) -> None:
        task = asyncio.ensure_future(coro)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    # -- the record of what was watched -----------------------------------------------------

    def observe(self, state: RouteState, cand: Candidate, now: float, decided: str, edge: float,
                booked: bool = False) -> None:
        bucket = state.bucket
        if bucket is None or bucket.start != self._bucket_start:
            bucket = state.bucket = Bucket(start=self._bucket_start)
        bucket.seen += 1
        bucket.trades += int(booked)
        bucket.capped += int(cand.capped)
        first = next(iter(cand.conditions.values()), None)
        if first is not None and first[0].direction:
            bucket.cond[first[0].direction] += 1
        if decided:
            bucket.trade[decided] += 1
        bucket.max_edge_bps = max(bucket.max_edge_bps, edge)
        if now - bucket.last_sample >= DEPTH_SAMPLE_S:
            bucket.last_sample = now
            raw = self.book_of(state.spec["venue"], state.spec["symbol"])
            if raw is not None:
                bucket.depth.append(depth_within(raw[0], DEPTH_BPS))
                bucket.mids.append(raw[0].mid_price)
        episode = state.episode
        if decided and (episode is None or episode["direction"] != decided):
            self.close_episode(state, now)
            state.episode = {"direction": decided, "start": now, "last": now, "max_edge": edge,
                             "trades": int(booked)}
        elif decided:
            episode["last"] = now
            episode["max_edge"] = max(episode["max_edge"], edge)
            episode["trades"] += int(booked)
        elif episode is not None:
            self.close_episode(state, now)

    def close_episode(self, state: RouteState, now: float) -> None:
        episode = state.episode
        state.episode = None
        if episode is None:
            return
        seconds = episode["last"] - episode["start"] + 1.0
        self.store.add_episode(state.route_id, episode["direction"], episode["start"], episode["last"] + 1.0,
                               seconds, episode["max_edge"], episode["trades"])

    def flush_buckets(self, end: float) -> None:
        rows = []
        for state in self.states.values():
            bucket = state.bucket
            if bucket is None or bucket.seen == 0:
                continue
            bids = sorted(d[0] for d in bucket.depth)
            asks = sorted(d[1] for d in bucket.depth)
            detail = {
                "cond": bucket.cond, "trade": bucket.trade, "max_edge_bps": round(bucket.max_edge_bps, 2),
                "capped": bucket.capped,
                "depth_bid_usd": bids[len(bids) // 2] if bids else None,
                "depth_ask_usd": asks[len(asks) // 2] if asks else None,
                "mid_first": bucket.mids[0] if bucket.mids else None,
                "mid_last": bucket.mids[-1] if bucket.mids else None, "trades": bucket.trades,
                "depth_samples": len(bucket.depth),
            }
            rows.append((state.route_id, "scanner", bucket.start, end, float(bucket.seen), detail))
            state.bucket = None
        if rows:
            self.store.add_observations(rows)

    # -- the loop --------------------------------------------------------------------------

    async def step(self, now: float) -> None:
        """One second of the whole universe."""
        await self.refresh_gas(now)
        started = self.clock()
        try:
            await self.reader.read(self.pool_keys())
        except Exception as exc:  # noqa: BLE001 - a failed read is a missing second
            self.stats.pool_reads_failed += 1
            logger.debug("pool read failed: %s", exc)
        read_done = self.clock()
        for key in self.pool_keys():
            state = self.reader.latest.get(key.address)
            if state is not None:
                self.footprints.observe(key.address, state.price01)
        candidates: list[Candidate] = []
        batch: list[QuoteRequest] = []
        for state in self.states.values():
            try:
                cand = self.snapshot(state, now)
                if cand is None:
                    continue
                self.conditions(cand, now)
                if state.paper_trades and self.reader.quotable(state.key):
                    if any(c.direction for c, _ in cand.conditions.values()):
                        self.stats.conditions += 1
                        self.quote_requests(cand, batch)
            except Exception as exc:  # noqa: BLE001 - one route's second, never the scanner's
                self.route_error(state, exc)
                continue
            self.stats.observed += 1
            candidates.append(cand)
        conditions_done = self.clock()
        answers = await self.reader.quote(batch) if batch else []
        quotes_done = self.clock()
        for cand in candidates:
            try:
                await self.decide(cand, answers, now)
            except Exception as exc:  # noqa: BLE001
                self.route_error(cand.state, exc)
        self.stats.parts_ms = {"read": (read_done - started) * 1e3, "conditions": (conditions_done - read_done) * 1e3,
                               "quotes": (quotes_done - conditions_done) * 1e3,
                               "decisions": (self.clock() - quotes_done) * 1e3, "quoted": len(batch)}

    async def decide_routes(self, route_ids: list[str], now: float,
                            caps: dict[str, float]) -> list[tuple[RouteState, Candidate, object, float]]:
        """The live decision on these routes this second, for the trader:
        each route's best trade at the sizes its cap allows, as ``(state,
        candidate, opportunity, notional)``.  The scanner's own code path --
        the pools at one block, the condition, the batched quotes,
        ``price_opportunity``, a REST re-read of a quiet book -- with no paper
        trade booked and nothing recorded.  Two-point routes only: the trader
        places no bridge leg."""
        states = [self.states[rid] for rid in route_ids if rid in self.states
                  and not self.states[rid].triangular]
        if not states:
            return []
        try:
            await self.reader.read(list({s.key.address: s.key for s in states}.values()))
        except Exception as exc:  # noqa: BLE001 - a failed read is a missing second
            logger.debug("pool read failed: %s", exc)
        candidates: list[Candidate] = []
        batch: list[QuoteRequest] = []
        for state in states:
            try:
                cand = self.snapshot(state, now)
                if cand is None:
                    continue
                self.conditions(cand, now)
                cap = caps.get(state.route_id, self.settings.max_notional)
                cand.conditions = {n: c for n, c in cand.conditions.items() if n <= cap + 1e-9}
                if any(c.direction for c, _ in cand.conditions.values()) and self.reader.quotable(state.key):
                    self.quote_requests(cand, batch)
                    candidates.append(cand)
            except Exception as exc:  # noqa: BLE001
                self.route_error(state, exc)
        answers = await self.reader.quote(batch) if batch else []
        out = []
        for cand in candidates:
            try:
                best, _ = await self.decide_two_point(cand, answers, now)
                if best is not None and cand.age > self.settings.max_book_age_s and cand.state.spec["venue"] == "kucoin":
                    best = await self.redecide_on_rest(cand, answers, now)
                if best is not None:
                    out.append((cand.state, cand, best[0], best[1]))
            except Exception as exc:  # noqa: BLE001
                self.route_error(cand.state, exc)
        return out

    def route_error(self, state: RouteState, exc: Exception) -> None:
        """Count a route's failed second; say why at most once a minute a route."""
        self.stats.route_errors += 1
        now = self.clock()
        if now - self._error_shown.get(state.route_id, 0.0) >= 60.0:
            self._error_shown[state.route_id] = now
            logger.warning("route %s: %r", state.route_id, exc)

    async def decide(self, cand: Candidate, answers: list, now: float) -> None:
        """The live decision on one route this second, a paper trade if it
        says trade and the route is free, and the second recorded."""
        state = cand.state
        first = next(iter(cand.conditions.values()), None)
        edge = first[0].edge_bps if first else 0.0
        decided, booked = "", False
        free = now >= state.busy_until
        if cand.requests:
            # A busy route is still decided, so how long a gap stays open is
            # measured on the decision; it trades once its cycle is over.
            if state.triangular:
                best = self.decide_triangular(cand, answers)
                if best is not None:
                    decided = best[2]
                    if free:
                        trade, leg = self.book_triangular(cand, best, now)
                        self.start(state, trade, leg, now)
                        booked = True
            else:
                best, near = await self.decide_two_point(cand, answers, now)
                if (best is not None and free and cand.age > self.settings.max_book_age_s
                        and state.spec["venue"] == "kucoin"):
                    # a watched venue's quiet book is decided on as it stands
                    best = await self.redecide_on_rest(cand, answers, now)
                if best is not None:
                    opp, notional = best
                    decided = opp.direction
                    if free:
                        self.start(state, self.book_two_point(cand, opp, notional, now), None, now)
                        booked = True
                elif near is not None and free:
                    self.stats.near_misses += 1
        if decided:
            self.stats.decided += 1
        self.observe(state, cand, now, decided, edge, booked)

    def start(self, state: RouteState, trade: PaperTrade, leg, now: float) -> None:
        self.stats.booked += 1
        state.busy_until = now + self.latency.hedge_s + self.settings.cooldown_s
        self.spawn(self.land_trade(state, trade, leg))

    async def redecide_on_rest(self, cand: Candidate, answers: list, now: float):
        """The stream's book has not changed for a while: decide again on a
        REST snapshot (``LiveLoop.step``)."""
        if self.http is None:
            return None
        self.stats.rest_reads += 1
        try:
            payload = await self.http.get_json(REST_BOOK_URL, params={"symbol": cand.state.spec["symbol"]})
        except Exception:  # noqa: BLE001 - no fresh book, no trade
            return None
        data = (payload or {}).get("data") or {}
        if (payload or {}).get("code") != "200000":
            return None
        fresh = OrderBook.from_raw(cand.state.spec["symbol"], data.get("bids") or [], data.get("asks") or [],
                                   int(data.get("time") or 0), int(data.get("sequence") or 0))
        fresh = self.memory.effective(fresh, now)
        if not fresh.is_valid:
            return None
        cand.book, cand.age, cand.source = fresh, 0.0, "REST"
        self.conditions(cand, now)
        best, _ = await self.decide_two_point(cand, answers, now)
        return best

    def heartbeat(self, now: float) -> None:
        s = self.stats
        books = self.books.stats() if hasattr(self.books, "stats") else {}
        watched = self.watch.stats() if self.watch is not None and hasattr(self.watch, "stats") else {}
        others = ", ".join(f"{venue} {v['books']}/{v['markets']}" for venue, v in watched.items())
        self.out(f"  {time.strftime('%H:%M:%S')}  routes {len(self.states)} (watched this second {s.observed}), "
                 f"books KuCoin {books.get('books', '?')}/{books.get('markets', '?')}"
                 + (f", {others}" if others else "")
                 + f"; a second's work {s.step_ms_last:.0f} ms (max {s.step_ms_max:.0f}; "
                 + ", ".join(f"{k} {v:.0f}" for k, v in s.parts_ms.items()) + f"); conditions {s.conditions}, "
                 f"paper trades {s.booked} booked / {s.landed} priced ({s.reverted} reverted, {s.exposed} exposed), "
                 "delivered " + (", ".join(f"{kind} ${s.delivered_by.get(kind, 0.0):,.2f}"
                                           for kind in ("tradable", "watched", "off the list")) or "$0.00"))
        s.step_ms_max = 0.0

    async def _write_list(self, tick: float) -> None:
        try:
            await self.on_bucket(tick)
        except Exception as exc:  # noqa: BLE001 - the list is redone next time
            logger.warning("the list was not written: %r", exc)

    async def run(self, *, until: float = float("inf"), heartbeat_s: float = 60.0) -> Stats:
        """Watch every second until ``until`` or a stop."""
        self._bucket_start = math.floor(self.clock() / BUCKET_S) * BUCKET_S
        last_beat = 0.0
        while not self.stop_requested and self.clock() < until:
            tick = self.clock()
            bucket = math.floor(tick / BUCKET_S) * BUCKET_S
            if bucket != self._bucket_start:
                self.flush_buckets(bucket)
                self._bucket_start = bucket
                if self.on_bucket is not None:
                    # in the background: the list reads the network (volatility,
                    # fees) and must not stop the seconds while it does
                    self.spawn(self._write_list(tick))
            self.stats.observed = 0
            await self.step(tick)
            self.stats.seconds += 1
            self.stats.step_ms_last = (self.clock() - tick) * 1000.0
            self.stats.step_ms_max = max(self.stats.step_ms_max, self.stats.step_ms_last)
            if tick - last_beat >= heartbeat_s:
                last_beat = tick
                self.heartbeat(tick)
            left = 1.0 - (self.clock() - tick)
            if left > 0:
                await self.sleep(left)
        for state in self.states.values():
            self.close_episode(state, self.clock())
        if self.tasks:
            await asyncio.gather(*list(self.tasks), return_exceptions=True)
        self.flush_buckets(self.clock())
        return self.stats
