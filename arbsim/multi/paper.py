"""Paper trades: the live decision, then what our latency leaves of it.

A paper trade is booked when the live decision says trade -- the engine's
taker condition, the cycle priced from the pool's quoter and the book walked
to the hedge's limit, the minimum profit (``arbsim.live.once``,
``arbsim.live.runner.price_opportunity``) -- at the size the trader would
send: of a ladder of notionals, the one the decision prices highest.

It is then priced again the way the live path executes it, from what the
venues show at our measured latency (the first live cycle, 2026-10-01):

* the swap lands ``Latency.swap_s`` after the decision (2.14 s): the pool's
  quoter is asked again for the same amount; under the swap's minimum
  output (``LiveLoop.slippage_bps``: the decided profit above the minimum,
  at most 50 bps) it reverts and the gas is lost;
* the hedge reaches KuCoin ``Latency.hedge_s`` after it (2.81 s): one IOC
  at the decided price less (sell) or plus (buy) the margin, walked on the
  book as it stands then, less what our earlier paper fills took (book
  memory, ``arbsim.sim.bookmemory``), for what the swap moved
  (``CycleRunner``: a buy on chain is hedged up to its quote plus 1%);
* whatever the IOC leaves is valued by walking the rest of the book: what
  closing it would cost (the audit replay's REAL design).  The live trader
  halts on such a remainder instead, so a paper trade that leaves more than
  ``dust_usd`` is marked ``exposed`` and counted.

The delivered P&L is what counts; a gap bots close inside a block counts
zero (or the gas).  The same trade priced at twice the latencies is kept as
``robust``: gaps that survive a slow moment on our side.

Our own swap moves the pool (``Footprints``): its move, read from the
quoter's ``sqrtPriceX96After`` (V3) or the reserves (V2), stays on the pool
until the market moves the same way by as much (the replay's "absorb"
model), and every later decision on that pool prices it with the move on.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field
from decimal import Decimal

from ..core.orderbook import Fill, OrderBook
from ..live.cycle import HEDGE_HEADROOM, Direction
from ..live.kucoin_trade import SymbolRules, to_decimal
from ..live.once import min_out_raw, quote_raw_for_usd, raw_from_units, sale_size, units_from_raw


@dataclass
class Latency:
    """Decision to swap mined, and to hedge done, in seconds.  Measured on
    the one live cycle; updated from the live journals as cycles accumulate."""

    swap_s: float = 2.14
    hedge_s: float = 2.81
    robust_factor: float = 2.0


@dataclass
class PaperSettings:
    """The trader's own settings: the scanner decides as the trader would."""

    ladder: tuple[float, ...] = (10.0, 15.0, 20.0, 30.0, 45.0, 70.0, 100.0, 150.0)
    """Notionals the decision is priced at; the best is the size traded."""
    max_notional: float = 150.0
    margin_bps: float = 25.0
    """How far past the decided price the hedge may fill (``live_run --margin-bps``)."""
    min_profit_usd: float = 0.01
    slippage_bps: int = 50
    """The swap's minimum output may sit at most this far under its quote."""
    cooldown_s: float = 10.0
    """After a cycle the route waits this long (``live_run --cooldown``)."""
    max_book_age_s: float = 3.0
    dust_usd: float = 0.50

    def notionals(self) -> list[float]:
        return [n for n in self.ladder if n <= self.max_notional]


@dataclass
class PoolReading:
    """What ``price_opportunity`` reads from a pool: the live loop's chain read."""

    price_native: float
    reserve_base: float | None
    reserve_quote: float | None
    observed_at: float
    block: int = 0


def amount_in_for(direction: str, notional: float, reference: float, rules: SymbolRules,
                  base_decimals: int, quote_decimals: int) -> int:
    """Raw units the swap spends at ``notional``: exactly what
    ``price_opportunity`` computes, so a quote fetched in advance is the one
    it asks for."""
    if direction == Direction.BUY_DEX_SELL_CEX:
        return quote_raw_for_usd(notional, 1.0, quote_decimals)
    if not reference > 0:
        return 0
    return raw_from_units(sale_size(notional, reference, rules), base_decimals)


def slippage_bps(pnl_usd: float | None, min_profit_usd: float, notional: float, cap_bps: int) -> int:
    """``LiveLoop.slippage_bps``: the decided profit above the minimum, in bps
    of the notional, at least 1 and at most ``cap_bps``."""
    room = ((pnl_usd or 0.0) - min_profit_usd) / max(notional, 1e-9)
    return max(1, min(cap_bps, int(room * 1e4)))


# -- the book at the hedge ---------------------------------------------------------


def walk(book: OrderBook, side: str, size: Decimal, limit: Decimal | None,
         skip: dict[float, float] | None = None) -> tuple[Decimal, Decimal, list[tuple[float, float]]]:
    """An order of ``size`` against ``book``: a sell takes bids at or above
    ``limit``, a buy asks at or below it (``None``: no limit).  ``skip`` is
    what an earlier walk of the same order already took, by price.  Returns
    (filled, quote amount, [(price, quantity) taken])."""
    levels = book.bids if side == "sell" else book.asks
    filled = amount = Decimal(0)
    taken: list[tuple[float, float]] = []
    for level in levels:
        if filled >= size:
            break
        price = to_decimal(level.price)
        if limit is not None and ((side == "sell" and price < limit) or (side == "buy" and price > limit)):
            break
        available = to_decimal(level.size) - to_decimal((skip or {}).get(level.price, 0.0))
        if available <= 0:
            continue
        take = min(size - filled, available)
        filled += take
        amount += take * price
        taken.append((level.price, float(take)))
    return filled, amount, taken


@dataclass
class HedgeResult:
    filled: Decimal
    funds: Decimal
    """Quote received (sell) or paid (buy) by the IOC."""
    unwind_size: Decimal
    unwind_funds: Decimal
    """Quote the remainder fetches (sell) or costs (buy) walked through the
    rest of the book; for a remainder the book cannot hold, the last level's
    price stands in."""
    taken: list[tuple[float, float]]

    @property
    def residual(self) -> Decimal:
        return self.unwind_size


POOL_EXIT_HAIRCUT = Decimal("0.02")
"""A remainder no book can take goes back through the pool: at the swap's
own price, less a round trip of fee and impact."""


def hedge(book: OrderBook, side: str, size: Decimal, limit: Decimal,
          fallback: Decimal = Decimal(0)) -> HedgeResult:
    """The IOC at ``limit`` and the cost of closing what it leaves: the rest of
    the book, then ``fallback`` a unit for anything beyond it (the last
    level's price while the book has one; with that side empty, what the
    pool would give back -- a book seen empty was once booked as a total
    loss, $450.37 on ten MEXC WKC trades)."""
    filled, funds, taken = walk(book, side, size, limit)
    rest = size - filled
    unwind_funds = Decimal(0)
    if rest > 0:
        skip: dict[float, float] = {}
        for price, quantity in taken:
            skip[price] = skip.get(price, 0.0) + quantity
        more, more_funds, more_taken = walk(book, side, rest, None, skip)
        unwind_funds = more_funds
        taken = taken + more_taken
        if more < rest:
            levels = book.bids if side == "sell" else book.asks
            last = to_decimal(levels[-1].price) if levels else fallback
            unwind_funds += (rest - more) * last
    return HedgeResult(filled=filled, funds=funds, unwind_size=rest, unwind_funds=unwind_funds, taken=taken)


def as_fill(taken: list[tuple[float, float]]) -> Fill:
    """What a hedge took, in the shape ``BookMemory.record`` reads."""
    base = sum(q for _, q in taken)
    quote = sum(p * q for p, q in taken)
    return Fill(base_amount=base, quote_amount=quote, average_price=quote / base if base else 0.0,
                slippage=0.0, levels_consumed=len(taken), exhausted=False, consumed=tuple(taken))


# -- one paper trade ----------------------------------------------------------------


@dataclass
class PaperTrade:
    """A decided trade, then what it delivered at our latency."""

    route_id: str
    t: float
    direction: str
    notional: float
    amount_in_raw: int
    quoted_out_raw: int
    hedge_size: Decimal
    """The IOC's size as decided: the sale on chain (buy hedge), or the
    quoted delivery (sell hedge); a sell hedge sells what was delivered."""
    limit: Decimal
    cex_price: float
    decided_usd: float
    gas_usd: float
    taker_fee: float
    base_decimals: int
    quote_decimals: int
    slippage_bps: int
    edge_bps: float = 0.0
    book_age_s: float = 0.0
    block: int = 0
    # what landed
    landed_out_raw: int | None = None
    reverted: bool = False
    delivered_usd: float | None = None
    residual_base: float = 0.0
    residual_usd: float = 0.0
    exposed: bool = False
    hedge_filled_share: float | None = None
    robust_usd: float | None = None
    swap_vs_quote_bps: float | None = None
    detail: dict = field(default_factory=dict)

    def min_out_raw(self) -> int:
        return min_out_raw(self.quoted_out_raw, self.slippage_bps)

    def as_row(self, source: str = "scanner") -> dict:
        detail = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in asdict(self).items()
                  if k not in ("detail", "route_id", "t", "direction", "notional", "decided_usd",
                               "delivered_usd", "robust_usd", "reverted", "exposed", "residual_usd")}
        detail.update(self.detail)
        return {"route_id": self.route_id, "source": source, "t": self.t, "direction": self.direction,
                "notional": self.notional, "decided": self.decided_usd, "delivered": self.delivered_usd or 0.0,
                "robust": self.robust_usd, "reverted": self.reverted, "exposed": self.exposed,
                "residual_usd": self.residual_usd, "detail": detail}


@dataclass
class Landing:
    """One pricing of a paper trade at some latency."""

    delivered_usd: float
    reverted: bool
    residual_base: Decimal = Decimal(0)
    residual_usd: float = 0.0
    filled_share: float | None = None
    taken: list[tuple[float, float]] = field(default_factory=list)
    out_raw: int | None = None


def land(trade: PaperTrade, out_raw: int, book: OrderBook, rules: SymbolRules) -> Landing:
    """What the trade delivers if the swap returns ``out_raw`` and the hedge
    meets ``book``: the cycle's own arithmetic (``CycleRunner``), in dollars."""
    if out_raw < trade.min_out_raw():
        # under its minimum the swap reverts; a pool that moved before the
        # send would be refused at its simulation for free, so the gas is
        # the worst of the two
        return Landing(delivered_usd=-trade.gas_usd, reverted=True, out_raw=out_raw)
    fee_rate = to_decimal(trade.taker_fee)
    if trade.direction == Direction.BUY_DEX_SELL_CEX:
        delivered = units_from_raw(out_raw, trade.base_decimals)
        ceiling = units_from_raw(trade.quoted_out_raw, trade.base_decimals) * (1 + HEDGE_HEADROOM)
        size = rules.round_size(min(delivered, ceiling))
        spent = units_from_raw(trade.amount_in_raw, trade.quote_decimals)
        exit_price = spent / delivered * (1 - POOL_EXIT_HAIRCUT) if delivered > 0 else Decimal(0)
        result = hedge(book, "sell", size, trade.limit, exit_price)
        received = result.funds + result.unwind_funds
        pnl = received * (1 - fee_rate) - spent
        # base rounded off the hedge, or delivered above its ceiling, stays in
        # the wallet: valued at the decided price, as a held token
        leftover = delivered - size
        pnl += leftover * to_decimal(trade.cex_price)
        share = float(result.filled / size) if size > 0 else None
    else:
        size = trade.hedge_size
        received = units_from_raw(out_raw, trade.quote_decimals)
        sold = units_from_raw(trade.amount_in_raw, trade.base_decimals)
        exit_price = received / sold * (1 + POOL_EXIT_HAIRCUT) if sold > 0 else Decimal(0)
        result = hedge(book, "buy", size, trade.limit, exit_price)
        paid = result.funds + result.unwind_funds
        pnl = received - paid * (1 + fee_rate)
        share = float(result.filled / size) if size > 0 else None
    residual_usd = float(result.residual) * trade.cex_price
    return Landing(delivered_usd=float(pnl) - trade.gas_usd, reverted=False, residual_base=result.residual,
                   residual_usd=residual_usd, filled_share=share, taken=result.taken, out_raw=out_raw)


def settle(trade: PaperTrade, first: Landing, robust: Landing | None, dust_usd: float) -> PaperTrade:
    """Write the landing at our latency (and at twice it) onto the trade."""
    trade.landed_out_raw = first.out_raw
    trade.reverted = first.reverted
    trade.delivered_usd = first.delivered_usd
    trade.residual_base = float(first.residual_base)
    trade.residual_usd = first.residual_usd
    trade.exposed = first.residual_usd > dust_usd
    trade.hedge_filled_share = first.filled_share
    trade.robust_usd = robust.delivered_usd if robust is not None else None
    if first.out_raw and trade.quoted_out_raw:
        trade.swap_vs_quote_bps = (first.out_raw / trade.quoted_out_raw - 1.0) * 1e4
    return trade


# -- triangular routes (watched: the trader does not place the bridge leg) ---------------


@dataclass
class BridgeLeg:
    """The second hedge of a WBNB-quoted pool: BNB bought back on KuCoin for
    the WBNB a buy on chain spent, or sold for the WBNB a sale on chain got."""

    side: str
    size: Decimal
    limit: Decimal
    price: float
    fee: float


def triangular_executable(direction: str, *, dex_in: Decimal, dex_out: Decimal, token_rules: SymbolRules,
                          bridge_rules: SymbolRules, book: OrderBook, bridge_book: OrderBook, margin_bps: float,
                          taker_fee: float, bridge_fee: float, gas_usd: float
                          ) -> tuple[float | None, Decimal, Decimal, BridgeLeg, str]:
    """Both hedges of a triangular cycle priced on the books inside their
    limits: (P&L or None, token hedge size, its limit, the bridge leg, problem).

    ``dex_in``/``dex_out`` are whole units: WBNB in and the token out for a
    buy on chain, the token in and WBNB out for a sale.  Like ``executable``,
    a hedge the book cannot fill in full inside its limit is a problem, not a
    smaller trade."""
    margin = to_decimal(margin_bps) / Decimal(10_000)
    if direction == Direction.BUY_DEX_SELL_CEX:
        size = token_rules.round_size(dex_out)
        limit = token_rules.round_price(to_decimal(book.best_bid) * (1 - margin), "sell")
        bridge = BridgeLeg("buy", bridge_rules.round_size(dex_in),
                           bridge_rules.round_price(to_decimal(bridge_book.best_ask) * (1 + margin), "buy"),
                           bridge_book.best_ask, bridge_fee)
        filled, usdt_in, _ = walk(book, "sell", size, limit)
        b_filled, usdt_out, _ = walk(bridge_book, "buy", bridge.size, bridge.limit)
        pnl = float(usdt_in * (1 - to_decimal(taker_fee)) - usdt_out * (1 + to_decimal(bridge_fee))) - gas_usd
    else:
        size = token_rules.round_size(dex_in)
        limit = token_rules.round_price(to_decimal(book.best_ask) * (1 + margin), "buy")
        bridge = BridgeLeg("sell", bridge_rules.round_size(dex_out),
                           bridge_rules.round_price(to_decimal(bridge_book.best_bid) * (1 - margin), "sell"),
                           bridge_book.best_bid, bridge_fee)
        filled, usdt_out, _ = walk(book, "buy", size, limit)
        b_filled, usdt_in, _ = walk(bridge_book, "sell", bridge.size, bridge.limit)
        pnl = float(usdt_in * (1 - to_decimal(bridge_fee)) - usdt_out * (1 + to_decimal(taker_fee))) - gas_usd
    problem = ""
    if size <= 0 or bridge.size <= 0:
        problem = "a hedge rounds to nothing"
    elif filled < size:
        problem = "the token's book cannot take the hedge inside its limit"
    elif b_filled < bridge.size:
        problem = "BNB-USDT cannot take the bridge leg inside its limit"
    return (None if problem else pnl), size, limit, bridge, problem


def land_triangular(trade: PaperTrade, out_raw: int, book: OrderBook, bridge_book: OrderBook,
                    token_rules: SymbolRules, bridge: BridgeLeg) -> Landing:
    """A triangular paper trade landed: the swap's delivery, the token's IOC
    and the bridge's IOC on the books at the hedge, remainders walked out."""
    if out_raw < trade.min_out_raw():
        return Landing(delivered_usd=-trade.gas_usd, reverted=True, out_raw=out_raw)
    fee = to_decimal(trade.taker_fee)
    bridge_fee = to_decimal(bridge.fee)
    if trade.direction == Direction.BUY_DEX_SELL_CEX:
        delivered = units_from_raw(out_raw, trade.base_decimals)
        size = token_rules.round_size(delivered)
        token = hedge(book, "sell", size, trade.limit)
        wbnb = hedge(bridge_book, "buy", bridge.size, bridge.limit)
        pnl = (token.funds + token.unwind_funds) * (1 - fee) - (wbnb.funds + wbnb.unwind_funds) * (1 + bridge_fee)
        pnl += (delivered - size) * to_decimal(trade.cex_price)
    else:
        size = trade.hedge_size
        got = units_from_raw(out_raw, trade.quote_decimals)
        token = hedge(book, "buy", size, trade.limit)
        wbnb = hedge(bridge_book, "sell", got, bridge.limit)
        pnl = (wbnb.funds + wbnb.unwind_funds) * (1 - bridge_fee) - (token.funds + token.unwind_funds) * (1 + fee)
    share = float(token.filled / size) if size > 0 else None
    residual_usd = float(token.residual) * trade.cex_price + float(wbnb.residual) * bridge.price
    return Landing(delivered_usd=float(pnl) - trade.gas_usd, reverted=False, residual_base=token.residual,
                   residual_usd=residual_usd, filled_share=share, taken=token.taken, out_raw=out_raw)


# -- our own swaps on the pools ---------------------------------------------------------


class Footprints:
    """Each pool's price move our paper swaps made and the market has not yet
    made for us, in ``log(price01)`` (token1 per token0).

    A move the market makes in the direction we pushed is flow our swap
    pre-empted: it closes our footprint instead of adding to it.  A move the
    other way leaves it standing."""

    def __init__(self) -> None:
        self.shift: dict[str, float] = {}
        self.last: dict[str, float] = {}

    def observe(self, pool: str, price01: float) -> None:
        last = self.last.get(pool)
        self.last[pool] = price01
        shift = self.shift.get(pool, 0.0)
        if not shift or last is None or not (last > 0 and price01 > 0):
            return
        move = math.log(price01 / last)
        if shift > 0 and move > 0:
            shift = max(0.0, shift - move)
        elif shift < 0 and move < 0:
            shift = min(0.0, shift - move)
        if shift:
            self.shift[pool] = shift
        else:
            self.shift.pop(pool, None)

    def add(self, pool: str, move01: float) -> None:
        if move01:
            self.shift[pool] = self.shift.get(pool, 0.0) + move01

    def base_shift(self, pool: str, base_is_token0: bool) -> float:
        """The footprint as a move in the base token's price."""
        shift = self.shift.get(pool, 0.0)
        return shift if base_is_token0 else -shift


def adjusted_out(out_raw: int, direction: str, base_shift: float) -> int:
    """A quote of the real pool, moved by our footprint on it.

    With the base's price up by ``base_shift`` (in log), a purchase of the
    base gets ``exp(-shift)`` as much and a sale fetches ``exp(shift)`` as
    much: first order in the move, which is a few bps for our sizes."""
    if not base_shift or out_raw <= 0:
        return out_raw
    factor = math.exp(-base_shift if direction == Direction.BUY_DEX_SELL_CEX else base_shift)
    return int(out_raw * factor)
