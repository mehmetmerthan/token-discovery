"""Independent replay of 1-second taker recordings (audit 2026-09-26).

Written from the engine's semantics (arbsim/sim/bot.py, execution.py,
quoting.py, bookmemory.py, portfolio.py) without importing arbsim or any of
the project's analysers, so it is a second implementation, not a re-run.

Input: rows in the schema of scripts/measure_taker_reality.py (a superset is
fine): per route per second the chain price of the pool (``spot``, in pool
quote units per token), ``reference`` (USD), ``bridge`` (USD per pool quote
unit, 1 for two-point), top-of-book and up to N levels a side, the venue's
taker fees, the pool fee, the slippage a $``nominal`` sell would pay on the
engine's synthetic depth (``dex_slip_bps``) and gas.

What a replay does, per route and per cell:

decide  at every ``cadence``-th second (engine: 6 s), on the book less our
        own earlier fills (memory mode) and the pool plus our own pending
        swaps where they make the price worse (impact half-life), exactly as
        the engine does: quote size from inventory and depth caps, spread =
        break-even at that size + 30 bps margin (min 20, max 1000), send only
        if the quote is marketable, the reference moved >= 5 bps since the
        last trade and the route already has one open-gap follow-up of its
        own; notional = min(quote size, depth crossing the quote), capped by
        the depth ceiling and floored at the gas floor; decided profit must
        be >= $0.10.
deliver the same cycle with the DEX leg priced on the pool ``latency`` s
        later (first row at or after), the CEX leg filled as decided (the
        engine's assumption) or, with ``strict``, only the part of each
        taken level that still stands 1 s later.
gate    >= 10 trades, delivered >= 50% of decided, >= 30% of the taken
        notional still at its price 6 s later.

Numbers are per route with its own capital. Nothing here reaches a network.
"""

from __future__ import annotations

import bisect
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

# engine constants (config.yaml / arbsim defaults)
TARGET_MARGIN_BPS = 30.0
MIN_SPREAD_BPS = 20.0
MAX_SPREAD_BPS = 1000.0
MIN_TRADE_USD = 10.0
MIN_PROFIT_USD = 0.10
MAX_TRADE_USD = 300.0
MAX_GAS_FRACTION = 0.02
MAX_DEX_SLIPPAGE = 0.005
MAX_CEX_SLIPPAGE = 0.005
REPEAT_MOVE_BPS = 5.0
MAX_TRADEABLE_EDGE_BPS = 1000.0


# ---------------------------------------------------------------------------
# recording
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class Row:
    t: float
    spot: float
    reference: float
    bridge: float
    bids: tuple
    asks: tuple
    sequence: int
    cex_fee: float  # fraction, class x base, before KCS
    bridge_fee: float  # fraction, before KCS
    dex_fee: float  # fraction
    reserve_base: float  # tokens, synthetic CPMM depth implied by the row
    gas_usd: float
    max_notional: float | None
    kcs: float
    block: int | None = None  # EVM: block of the pool read
    obs_age: float = 0.0  # Solana: age of the aggregate price at ``t`` (s)
    bridge_bids: tuple = ()  # triangular: the bridge market's book (recorder: 5 levels)
    bridge_asks: tuple = ()


def implied_reserve_base(row: dict, nominal: float) -> float:
    """Base reserve of the constant-product pool whose exact slippage for a
    ``nominal`` sell is the recorded ``dex_slip_bps``.

    slip = x(1-f) / (R + x(1-f))  =>  R = x(1-f)(1-slip)/slip, x = nominal/ref.
    """
    slip = float(row.get("dex_slip_bps") or 0.0) / 10_000.0
    ref = float(row["reference"])
    fee = float(row.get("dex_fee_bps") or 0.0) / 10_000.0
    if slip <= 0 or ref <= 0:
        return float("inf")
    x_eff = nominal / ref * (1.0 - fee)
    return x_eff * (1.0 - slip) / slip


def load_events(path: Path, symbols: set | None = None) -> dict:
    """``{symbol: (receive_times, bids_list, asks_list)}`` from the recorder's
    ``--events`` log (every KuCoin book change, local receive time)."""
    out: dict = {}
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            try:
                e = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if e.get("k") == "t":  # a trade print, not a book
                continue
            if symbols is not None and e["s"] not in symbols:
                continue
            t, b, a = out.setdefault(e["s"], ([], [], []))
            t.append(float(e["rx"]))
            b.append(tuple((float(p), float(s)) for p, s in e["b"]))
            a.append(tuple((float(p), float(s)) for p, s in e["a"]))
    return out


def load_trades(path: Path, symbols: set | None = None) -> dict:
    """``{symbol: [(receive_time, price, size, taker_side, maker_order_id), ...]}``
    from the recorder's event log: KuCoin's public trade prints."""
    out: dict = {}
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            if '"k":"t"' not in raw:
                continue
            e = json.loads(raw)
            if symbols is not None and e["s"] not in symbols:
                continue
            out.setdefault(e["s"], []).append((float(e["rx"]), float(e["p"]), float(e["q"]),
                                               e.get("side"), e.get("mo")))
    return out


STRATEGY: dict = {}
"""route id -> the recorded ``strategy`` field, filled by :func:`load`."""


def load(path: Path, nominal: float = 300.0, routes: set | None = None,
         gas_override: float | None = None, levels: int = 50) -> dict:
    """``{route_id: [Row, ...]}`` sorted by time, duplicates dropped."""
    out: dict = {}
    with path.open("r", encoding="utf-8") as fh:
        for raw in fh:
            try:
                r = json.loads(raw)
            except json.JSONDecodeError:
                continue
            rid = r.get("route")
            if rid is None or (routes is not None and rid not in routes):
                continue
            if not r.get("bids") or not r.get("asks") or float(r.get("reference") or 0) <= 0:
                continue
            if rid not in STRATEGY:
                STRATEGY[rid] = r.get("strategy") or ("triangular" if "|triangular|" in rid else "two_point")
            gas = gas_override if gas_override is not None else float(r.get("gas_usd") or 0.0)
            kcs = float(r.get("kcs_discount", 0.2) if r.get("kcs_discount") is not None else 0.2)
            out.setdefault(rid, []).append(
                Row(
                    t=float(r["t"]),
                    spot=float(r["spot"]),
                    reference=float(r["reference"]),
                    bridge=float(r.get("bridge") or 1.0),
                    bids=tuple((float(p), float(s)) for p, s in r["bids"][:levels]),
                    asks=tuple((float(p), float(s)) for p, s in r["asks"][:levels]),
                    sequence=int(r.get("sequence") or 0),
                    cex_fee=float(r.get("cex_taker_fee_bps") or 10.0) / 10_000.0,
                    bridge_fee=float(r.get("bridge_taker_fee_bps") or 10.0) / 10_000.0,
                    dex_fee=float(r.get("dex_fee_bps") or 25.0) / 10_000.0,
                    reserve_base=implied_reserve_base(r, float(r.get("nominal", nominal))),
                    gas_usd=gas,
                    max_notional=r.get("max_notional_usd"),
                    kcs=kcs,
                    block=int(r["block"]) if r.get("block") is not None else None,
                    obs_age=float(r.get("price_age_s") or 0.0),
                    bridge_bids=tuple((float(p), float(s)) for p, s in (r.get("bridge_bids") or [])),
                    bridge_asks=tuple((float(p), float(s)) for p, s in (r.get("bridge_asks") or [])),
                )
            )
    for rid, rows in out.items():
        rows.sort(key=lambda row: row.t)
        dedup = []
        for row in rows:
            if dedup and row.t == dedup[-1].t:
                continue
            dedup.append(row)
        out[rid] = dedup
    return out


# ---------------------------------------------------------------------------
# books
# ---------------------------------------------------------------------------


def walk_buy(asks, quote_budget: float):
    """Spend up to ``quote_budget`` on the asks. -> (base, quote, consumed, exhausted)"""
    base = spent = 0.0
    consumed = []
    for price, size in asks:
        cap = price * size
        left = quote_budget - spent
        if left <= cap:
            q = left / price
            base += q
            spent += left
            consumed.append((price, q))
            return base, spent, consumed, False
        base += size
        spent += cap
        consumed.append((price, size))
    return base, spent, consumed, spent < quote_budget * (1 - 1e-12)


def walk_sell(bids, base_amount: float):
    """Sell ``base_amount`` into the bids. -> (base, quote, consumed, exhausted)"""
    sold = got = 0.0
    consumed = []
    for price, size in bids:
        left = base_amount - sold
        if left <= size:
            sold += left
            got += left * price
            consumed.append((price, left))
            return sold, got, consumed, False
        sold += size
        got += size * price
        consumed.append((price, size))
    return sold, got, consumed, sold < base_amount * (1 - 1e-12)


def crossing_notional(levels, price: float, our_side: str) -> float:
    """Quote notional that would trade against our order at ``price``."""
    total = 0.0
    if our_side == "bid":  # we buy: asks at or below our bid
        for p, s in levels:
            if p > price:
                break
            total += p * s
    else:  # we sell: bids at or above our ask
        for p, s in levels:
            if p < price:
                break
            total += p * s
    return total


def depth_from_touch(levels, limit: float, asks: bool) -> float:
    if not levels:
        return 0.0
    touch = levels[0][0]
    total = 0.0
    for p, s in levels:
        if (p / touch - 1.0 if asks else 1.0 - p / touch) > limit:
            break
        total += p * s
    return total


def size_at(levels, price: float) -> float:
    for p, s in levels:
        if abs(p - price) <= abs(price) * 1e-12:
            return s
    return 0.0


# ---------------------------------------------------------------------------
# book memory (our own fills)
# ---------------------------------------------------------------------------


@dataclass
class Taken:
    price: float
    qty: float
    size_seen: float
    size_last: float
    filled_at: float
    vanished_at: float | None = None


class Memory:
    """What our fills took, by side. Modes:

    none      nothing is remembered (the pre-audit engine)
    price     a level stays reduced while its price shows; forgotten once gone
    exact     as price, and a vanished level that reappears at another price
              with exactly its last (or first-seen) size within 300 s is the
              same order moved: subtract there (the engine's rule)
    pct1      as exact with the size matched within 1%
    """

    def __init__(self, mode: str, relocation_s: float = 300.0,
                 release_on_growth: bool = False, last_size_only: bool = False) -> None:
        self.mode = mode
        self.relocation_s = relocation_s
        # the 2026-09-25 replay's reading: a price-keyed level is released
        # once it grows past the size seen, and a moved order is matched on
        # its last size only; the engine does neither
        self.release_on_growth = release_on_growth
        self.last_size_only = last_size_only
        self.taken = {"asks": [], "bids": []}
        self.vanished = {"asks": [], "bids": []}
        self.prev = {"asks": (), "bids": ()}

    def _match(self, a: float, b: float) -> bool:
        if self.mode == "pct1":
            return abs(a - b) <= 0.01 * max(a, b)
        return abs(a - b) <= 1e-9 * max(a, b)

    def effective(self, side: str, levels: tuple, now: float) -> tuple:
        if self.mode == "none":
            return levels
        entries = self.taken[side]
        pending = [e for e in self.vanished[side]
                   if now - (e.vanished_at or now) <= self.relocation_s]
        prev = self.prev[side]
        self.prev[side] = levels
        if not entries and not pending:
            self.vanished[side] = []
            return levels
        kept = []
        for e in entries:
            s = size_at(levels, e.price)
            if s <= 0:
                e.vanished_at = now
                if self.mode != "price":
                    pending.append(e)
                continue
            if self.release_on_growth and self.mode == "price" and s > e.size_seen * (1 + 1e-9):
                continue
            e.size_last = s
            kept.append(e)
        if pending and self.mode in ("exact", "pct1"):
            prev_set = {(p, s) for p, s in prev}
            fresh = [(p, s) for p, s in levels if (p, s) not in prev_set]
            claimed: dict = {}
            still = []
            for e in sorted(pending, key=lambda x: -(x.vanished_at or now)):
                moved = False
                for p, s in fresh:
                    if self.last_size_only:
                        if not self._match(s, e.size_last):
                            continue
                    elif not (self._match(s, e.size_last) or self._match(s, e.size_seen)):
                        continue
                    owner = claimed.get(p)
                    if owner is not None and owner != e.price:
                        continue
                    claimed.setdefault(p, e.price)
                    e.price = p
                    e.size_last = s
                    e.vanished_at = None
                    kept.append(e)
                    moved = True
                    break
                if not moved:
                    still.append(e)
            pending = still
        else:
            pending = [] if self.mode == "price" else pending
        self.taken[side] = kept
        self.vanished[side] = pending
        if not kept:
            return levels
        reduce: dict = {}
        for e in kept:
            reduce[e.price] = reduce.get(e.price, 0.0) + e.qty
        out = []
        for p, s in levels:
            r = reduce.get(p)
            if r is None:
                out.append((p, s))
            elif s - r > s * 1e-12:
                out.append((p, s - r))
        return tuple(out)

    def peek(self, side: str, levels: tuple) -> tuple:
        """``levels`` less what our standing fills took, without touching state
        (for pricing an order's arrival, not for classifying snapshots)."""
        if self.mode == "none" or not self.taken[side]:
            return levels
        reduce: dict = {}
        for e in self.taken[side]:
            reduce[e.price] = reduce.get(e.price, 0.0) + e.qty
        out = []
        for p, s in levels:
            r = reduce.get(p)
            if r is None:
                out.append((p, s))
            elif s - r > s * 1e-12:
                out.append((p, s - r))
        return tuple(out)

    def record(self, side: str, consumed, levels: tuple, now: float) -> None:
        if self.mode == "none":
            return
        for price, qty in consumed:
            seen = size_at(levels, price) or qty
            self.taken[side].append(Taken(price, qty, seen, seen, now))


# ---------------------------------------------------------------------------
# pool and cycles
# ---------------------------------------------------------------------------


def cpmm_out(r_in: float, r_out: float, amount_in: float, fee: float) -> float:
    x = amount_in * (1.0 - fee)
    return r_out * x / (r_in + x)


@dataclass
class PoolState:
    rb: float  # base reserve (tokens)
    rq: float  # quote reserve (pool quote units)
    fee: float

    @property
    def spot(self) -> float:
        return self.rq / self.rb

    def swap(self, side: str, amount: float) -> "PoolState":
        if side == "sell_base":
            out = cpmm_out(self.rb, self.rq, amount, self.fee)
            return PoolState(self.rb + amount, self.rq - out, self.fee)
        out = cpmm_out(self.rq, self.rb, amount, self.fee)
        return PoolState(self.rb - out, self.rq + amount, self.fee)


def pool_of(row: Row) -> PoolState:
    rb = row.reserve_base if math.isfinite(row.reserve_base) else 1e30
    return PoolState(rb, rb * row.spot, row.dex_fee)


@dataclass
class Cycle:
    direction: str  # "buy_cex" (bid marketable) or "buy_dex"
    notional: float
    profit: float
    consumed: list
    dex_side: str
    dex_amount: float
    exhausted: bool = False


HALT_STATS: dict = {"n": 0, "top_consumed": 0}  # VERIFY: halts priced with halt_mark="next"

BRIDGE_BOOK: dict = {}
"""``{"bids": levels, "asks": levels}`` of the bridge market for the cycle being
priced (set by :func:`replay` per row; empty: price the bridge at mid +/- the
cell's half spread). A module slot rather than one more argument on every
pricing call; the replay is single-threaded per process."""


def bridge_usd_for(units: float, side: str, mid: float, half_spread: float) -> float:
    """USD received for selling (``side`` "sell") or paid for buying ``units``
    of the bridge: walked through the recorded bridge book when there is one,
    the rest (or everything, without a book) at mid -/+ ``half_spread``."""
    levels = BRIDGE_BOOK.get("bids" if side == "sell" else "asks") or ()
    value, rest = 0.0, units
    for p, s in levels:
        q = min(s, rest)
        value += q * p
        rest -= q
        if rest <= units * 1e-12:
            return value
    edge = mid * (1.0 - half_spread) if side == "sell" else mid * (1.0 + half_spread)
    if levels:  # beyond the recorded depth: no better than its last level
        last = levels[-1][0]
        edge = min(edge, last) if side == "sell" else max(edge, last)
    return value + rest * edge


def price_cycle(direction: str, notional: float, bids, asks, pool: PoolState,
                bridge_usd: float, triangular: bool, fee_cex: float,
                fee_bridge: float, gas: float, bridge_half_spread: float = 0.0,
                tax_buy: float = 0.0, tax_sell: float = 0.0) -> Cycle:
    """Settle one taker cycle leg by leg (Eq. 32-43 of the paper, taker form).

    Fees are the effective rates (class x base x (1 - KCS)). The bridge leg of
    a triangular route is priced at the bridge mid +/- ``bridge_half_spread``
    (the project's recordings keep only the bridge ticker). A token transfer
    tax is charged in the DEX leg as scripts/scan_venues.py does: a sell tax
    shrinks the tokens that reach the pool, a buy tax the tokens that reach
    us."""
    if direction == "buy_cex":
        base, spent, consumed, exhausted = walk_buy(asks, notional)
        if exhausted or base <= 0:
            return Cycle(direction, notional, float("nan"), consumed, "sell_base", 0.0, True)
        fee_t = spent * fee_cex
        out_quote = cpmm_out(pool.rb, pool.rq, base * (1.0 - tax_sell), pool.fee)
        if triangular:
            usd = bridge_usd_for(out_quote, "sell", bridge_usd, bridge_half_spread)
            usd -= usd * fee_bridge
        else:
            usd = out_quote
        profit = usd - spent - fee_t - gas
        return Cycle(direction, spent, profit, consumed, "sell_base", base)
    # buy on the DEX, sell at the exchange
    quote_in = notional / bridge_usd if triangular else notional
    base = cpmm_out(pool.rq, pool.rb, quote_in, pool.fee) * (1.0 - tax_buy)
    sold, got, consumed, exhausted = walk_sell(bids, base)
    if exhausted or sold <= 0:
        return Cycle(direction, notional, float("nan"), consumed, "buy_base", quote_in, True)
    fee_t = got * fee_cex
    if triangular:
        cost = bridge_usd_for(quote_in, "buy", bridge_usd, bridge_half_spread)
        cost += cost * fee_bridge
    else:
        cost = notional
    profit = got - fee_t - cost - gas
    return Cycle(direction, notional, profit, consumed, "buy_base", quote_in)


def reprice_dex(cycle: Cycle, pool_later: PoolState, bids, asks, bridge_usd: float,
                triangular: bool, fee_cex: float, fee_bridge: float, gas: float,
                bridge_half_spread: float = 0.0, tax_buy: float = 0.0,
                tax_sell: float = 0.0) -> float:
    """Profit of the same fills with the swap landing on ``pool_later``.

    The CEX leg is what was decided (the consumed levels); only the pool
    changed. For buy_cex the token bought is sold into the later pool; for
    buy_dex the same quote amount buys fewer or more tokens, and the excess
    or shortfall against what was sold at the exchange is valued at the
    later pool price (it stays in or leaves the token inventory)."""
    if cycle.direction == "buy_cex":
        spent = sum(p * q for p, q in cycle.consumed)
        base = sum(q for _, q in cycle.consumed)
        out_quote = cpmm_out(pool_later.rb, pool_later.rq, base * (1.0 - tax_sell), pool_later.fee)
        usd = bridge_usd_for(out_quote, "sell", bridge_usd, bridge_half_spread) if triangular else out_quote
        if triangular:
            usd -= usd * fee_bridge
        return usd - spent - spent * fee_cex - gas
    got = sum(p * q for p, q in cycle.consumed)
    sold = sum(q for _, q in cycle.consumed)
    quote_in = cycle.dex_amount
    base_now = cpmm_out(pool_later.rq, pool_later.rb, quote_in, pool_later.fee) * (1.0 - tax_buy)
    token_usd = pool_later.spot * (bridge_usd if triangular else 1.0)
    shortfall_usd = (sold - base_now) * token_usd
    cost = bridge_usd_for(quote_in, "buy", bridge_usd, bridge_half_spread) if triangular else quote_in
    if triangular:
        cost += cost * fee_bridge
    return got - got * fee_cex - cost - gas - shortfall_usd


def hedge_ioc(cycle: Cycle, pool_later: PoolState, bids, asks, bridge_usd: float,
              triangular: bool, fee_cex: float, fee_bridge: float, gas: float,
              bridge_half_spread: float = 0.0, tax_buy: float = 0.0, tax_sell: float = 0.0,
              margin_bps: float = 25.0, halt_mark: str = "walk") -> tuple:
    """The project's live design (arbsim/live/cycle.py): the swap first, on
    ``pool_later``; then one immediate-or-cancel limit on the exchange for
    what the swap measurably moved, limited at the decided price -/+
    ``margin_bps`` (here the worst decided level, the generous reading of
    "decided price"), on the book as it stands then (``bids``/``asks``).
    A part the IOC cannot fill is a half-done cycle -- the live bot halts --
    and is valued as an immediate unwind: a market order for the rest into
    the same book beyond the IOC's levels, after the taker fee (beyond the
    last displayed level, at that level's price).
    Returns ``(profit, halted, consumed, left_units)``."""
    m = margin_bps / 10_000.0

    def unwind_walk(levels, start: int, first_left: float, qty: float) -> float:
        """Quote value of ``qty`` walked through ``levels`` from ``start``
        (``first_left`` still available at that level)."""
        value, rest, last = 0.0, qty, None
        for i in range(start, len(levels)):
            p, s = levels[i]
            avail = first_left if i == start else s
            q = min(avail, rest)
            value += q * p
            rest -= q
            last = p
            if rest <= qty * 1e-12:
                return value
        return value + rest * (last if last is not None else 0.0)

    if cycle.direction == "buy_cex":
        base = sum(q for _, q in cycle.consumed)
        limit = max(p for p, _ in cycle.consumed) * (1.0 + m)
        out_quote = cpmm_out(pool_later.rb, pool_later.rq, base * (1.0 - tax_sell), pool_later.fee)
        usd = bridge_usd_for(out_quote, "sell", bridge_usd, bridge_half_spread) if triangular else out_quote
        if triangular:
            usd -= usd * fee_bridge
        got = spent = 0.0
        consumed = []
        idx, left_at = len(asks), 0.0
        for i, (p, s) in enumerate(asks):
            if p > limit or got >= base:
                idx, left_at = i, s
                break
            q = min(s, base - got)
            got += q
            spent += q * p
            consumed.append((p, q))
            if q < s:
                idx, left_at = i, s - q
        short = max(0.0, base - got)
        rebuy = 0.0
        if short > 0 and halt_mark == "mid" and asks and bids:
            rebuy = short * 0.5 * (asks[0][0] + bids[0][0])  # AUDIT4: held, marked at mid
        elif short > 0 and halt_mark == "touch" and asks:
            rebuy = short * asks[0][0] * (1.0 + fee_cex)  # AUDIT4: bought back later at the touch
        elif short > 0 and halt_mark == "next":
            # VERIFY: the touch AFTER our own IOC (first level it did not empty)
            HALT_STATS["n"] += 1
            HALT_STATS["top_consumed"] += 1 if consumed else 0
            px = asks[idx][0] if idx < len(asks) else (asks[-1][0] if asks else limit)
            rebuy = short * px * (1.0 + fee_cex)
        elif short > 0:
            fallback = asks[-1][0] if asks else limit
            rebuy = (unwind_walk(asks, idx, left_at, short) if idx < len(asks) else short * fallback)
            rebuy *= 1.0 + fee_cex
        return usd - spent * (1.0 + fee_cex) - gas - rebuy, short > base * 1e-9, consumed, short
    quote_in = cycle.dex_amount
    base_now = cpmm_out(pool_later.rq, pool_later.rb, quote_in, pool_later.fee) * (1.0 - tax_buy)
    limit = min(p for p, _ in cycle.consumed) * (1.0 - m)
    sold = got = 0.0
    consumed = []
    idx, left_at = len(bids), 0.0
    for i, (p, s) in enumerate(bids):
        if p < limit or sold >= base_now:
            idx, left_at = i, s
            break
        q = min(s, base_now - sold)
        sold += q
        got += q * p
        consumed.append((p, q))
        if q < s:
            idx, left_at = i, s - q
    left = max(0.0, base_now - sold)
    unwind = 0.0
    if left > 0 and halt_mark == "mid" and asks and bids:
        unwind = left * 0.5 * (asks[0][0] + bids[0][0])  # AUDIT4: held, marked at mid
    elif left > 0 and halt_mark == "touch" and bids:
        unwind = left * bids[0][0] * (1.0 - fee_cex)  # AUDIT4: sold later at the touch
    elif left > 0 and halt_mark == "next":
        # VERIFY: the touch AFTER our own IOC (first level it did not empty)
        HALT_STATS["n"] += 1
        HALT_STATS["top_consumed"] += 1 if consumed else 0
        px = bids[idx][0] if idx < len(bids) else (bids[-1][0] if bids else limit)
        unwind = left * px * (1.0 - fee_cex)
    elif left > 0:
        fallback = bids[-1][0] if bids else limit
        unwind = (unwind_walk(bids, idx, left_at, left) if idx < len(bids) else left * fallback)
        unwind *= 1.0 - fee_cex
    cost = bridge_usd_for(quote_in, "buy", bridge_usd, bridge_half_spread) if triangular else quote_in
    if triangular:
        cost += cost * fee_bridge
    return got * (1.0 - fee_cex) + unwind - cost - gas, left > base_now * 1e-9, consumed, left


# ---------------------------------------------------------------------------
# inventory
# ---------------------------------------------------------------------------


@dataclass
class Inventory:
    """Four buckets in USD at trade prices, as the engine keeps them.
    Triangular routes use the bridge as the on-chain quote and a fifth bucket
    (CEX bridge); two-point routes have none."""

    bucket: float
    triangular: bool
    cex_usdt: float = 0.0
    cex_token: float = 0.0
    cex_bridge: float = 0.0
    dex_token: float = 0.0
    dex_quote: float = 0.0
    transit: list = field(default_factory=list)  # (arrive_t, name, usd)
    low_since: dict = field(default_factory=dict)
    transfers: int = 0
    transfer_cost: float = 0.0

    def __post_init__(self) -> None:
        self.cex_usdt = self.bucket
        self.cex_token = self.bucket
        self.dex_token = self.bucket
        self.dex_quote = self.bucket
        self.cex_bridge = self.bucket if self.triangular else 0.0

    def available(self, direction: str) -> float:
        if direction == "buy_cex":
            terms = [self.cex_usdt, self.dex_token]
            if self.triangular:
                terms.append(self.cex_bridge)
            return min(terms)
        return min(self.cex_token, self.dex_quote)

    def spend(self, direction: str, notional: float, profit: float) -> None:
        if direction == "buy_cex":
            self.dex_token = max(0.0, self.dex_token - notional)
            self.dex_quote += notional
            self.cex_token += notional
            if self.triangular:
                self.cex_bridge = max(0.0, self.cex_bridge - notional)
            else:
                self.cex_usdt = max(0.0, self.cex_usdt - notional)
        else:
            self.cex_token = max(0.0, self.cex_token - notional)
            self.dex_quote = max(0.0, self.dex_quote - notional)
            self.dex_token += notional
            if self.triangular:
                self.cex_bridge += notional
            else:
                self.cex_usdt += notional
        self.cex_usdt = max(0.0, self.cex_usdt + profit)

    def settle(self, now: float) -> None:
        keep = []
        for arrive, name, usd in self.transit:
            if arrive <= now:
                setattr(self, name, getattr(self, name) + usd)
            else:
                keep.append((arrive, name, usd))
        self.transit = keep

    def rebalance(self, now: float, fees: dict, delays: dict, gas: float,
                  earned: float, patience: float = 600.0, multiple: float = 2.0) -> float:
        """The engine's rule: a bucket below a quarter of its size for
        ``patience`` s is refilled with one bucket from its counterpart,
        paid for only once the route has netted ``multiple`` x the cost.
        Returns the cost paid now."""
        self.settle(now)
        low = self.bucket * 0.25
        amount = self.bucket
        cex_q = "cex_bridge" if self.triangular else "cex_usdt"
        moves = (
            ("cex_token", "dex_token", "withdraw_token"),
            ("dex_token", "cex_token", "deposit"),
            (cex_q, "dex_quote", "withdraw_quote"),
            ("dex_quote", cex_q, "deposit"),
        )
        paid = 0.0
        for src, dst, kind in moves:
            if getattr(self, dst) >= low:
                self.low_since.pop(dst, None)
                continue
            since = self.low_since.setdefault(dst, now)
            if now - since < patience:
                continue
            if any(name == dst for _, name, _ in self.transit):
                continue
            if getattr(self, src) < amount + low:
                continue
            cost = gas if kind == "deposit" else fees.get(kind, 1.0)
            if earned - paid < multiple * cost:
                continue
            delay = delays["deposit"] if kind == "deposit" else delays["withdraw"]
            setattr(self, src, getattr(self, src) - amount)
            self.transit.append((now + delay, dst, amount - (0.0 if kind == "deposit" else cost)))
            self.transfers += 1
            self.transfer_cost += cost
            paid += cost
        return paid


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


@dataclass
class Cell:
    cadence: int = 6  # seconds between decisions (rows are ~1 s)
    phase: int = 0
    latency: float = 2.0
    memory: str = "exact"
    half_life: float = 2000.0  # own impact; 0 = no impact; inf = no recovery
    strict: bool = False
    bucket: float = 1000.0  # per bucket; 0 = unbounded (no inventory limit)
    gas: float | None = None  # override the recorded gas
    kcs: float | None = None
    fee_scale: float = 1.0  # multiplies the exchange taker fees (lower VIP tier: < 1)
    withdraw_fee_token_usd: float = 1.0
    withdraw_fee_quote_usd: float = 1.0
    withdraw_delay: float = 900.0
    deposit_delay: float = 600.0
    require_followup: bool = True
    repeat_guard: bool = True  # the engine's 5 bps reference-move rule
    cex_depth_cap: bool = True  # engine: quote size <= book within 0.5% of the touch
    book_lag: float = 0.0  # decide on the book this many seconds old (engine REST: ~2.4)
    arrival: float | None = None  # fill the exchange leg on the book this long after deciding
    memory_every_row: bool = False  # engine: memory sees only decision snapshots
    a2_memory_rules: bool = False  # 2026-09-25 replay: release on growth, last size only
    breakeven_nominal: float | None = None  # None: engine (at the quote size)
    margin_bps: float = TARGET_MARGIN_BPS
    max_trade: float = MAX_TRADE_USD
    bridge_half_spread: float = 0.0
    turnover_cap: float = 0.0  # max share of venue turnover (0 = off)
    tax_buy: float = 0.0  # token transfer tax on a pool buy (fraction)
    tax_sell: float = 0.0  # token transfer tax on a pool sell (fraction)
    # the live design: swap first, then an IOC hedge ``hedge_delay`` s after
    # the swap lands, limited at the decided price -/+ ``ioc_margin_bps``
    swap_first: bool = False
    hedge_delay: float = 0.3
    ioc_margin_bps: float = 25.0
    rotate: bool = True  # False: buckets are never refilled (a route whose transfers are closed)
    # the swap lands on the first pool observation made at or after ``latency``
    # that is new: a later block than the decision's (EVM), a price observed
    # after the landing time (Solana's 5 s aggregate); False: the row
    # ``latency`` s later, whatever it re-reads (the pre-fix reading)
    fresh_pool: bool = True
    max_landing_wait: float = 60.0
    # AUDIT4 PATCH FLAGS (defaults reproduce replay3 exactly)
    # swap-first cells: the swap carries amountOutMin = decided output x
    # (1 - swap_revert_bps); below it the swap reverts: gas only, nothing else
    # happens (scripts/live_once.py --slippage-bps default 50)
    swap_revert_bps: float | None = None
    # swap-first cells: an IOC remainder is "walk" (market order through the
    # book, replay3) or "mid" (kept in inventory, valued at the hedge book's mid)
    halt_mark: str = "walk"
    # swap-first cells on Solana-style rows (price observed with an age): the
    # IOC leaves at decision + latency + hedge_delay (when the swap lands),
    # not 0.3 s after the first price observed after landing (replay3)
    hedge_nominal: bool = False


@dataclass
class Trade:
    t: float
    direction: str
    notional: float
    decided: float
    delivered: float
    strict_delivered: float | None
    still_1s: float
    still_6s: float
    impact_bps: float
    token_units: float
    arrived: float | None = None
    consumed: list | None = None  # (price, base qty) taken at the decision
    halted: bool = False  # swap-first: the IOC hedge filled only in part
    reverted: bool = False  # AUDIT4: swap reverted under amountOutMin


def _use_bridge(row) -> None:
    BRIDGE_BOOK["bids"] = row.bridge_bids
    BRIDGE_BOOK["asks"] = row.bridge_asks


def _later(rows, times, t: float) -> int | None:
    i = bisect.bisect_left(times, t)
    return i if i < len(rows) else None


def _landing(rows, times, idx: int, t: float, fresh: bool, max_wait: float) -> int | None:
    """Row the swap decided at ``rows[idx]`` lands on, ``t`` = decision + latency.
    ``fresh``: the first row at or after ``t`` whose pool observation is new --
    a block after the decision's, or an aggregate price observed at or after
    ``t``. None when the recording ends (or nothing new arrives within
    ``max_wait`` s: returned as -1, the decision is skipped)."""
    j = _later(rows, times, t)
    if j is None or not fresh:
        return j
    b0 = rows[idx].block
    while j < len(rows):
        r = rows[j]
        if r.t - t > max_wait:
            return -1
        new_block = b0 is None or r.block is None or r.block > b0
        observed = r.t - r.obs_age >= t - 1e-9
        if new_block and observed:
            return j
        j += 1
    return None


def _standing_fraction(consumed, levels) -> float:
    """Notional share of the taken levels still at their price with at least
    the quantity taken."""
    tot = keep = 0.0
    for p, q in consumed:
        tot += p * q
        keep += p * min(q, size_at(levels, p))
    return keep / tot if tot > 0 else 0.0


def replay(rows: list, triangular: bool, cell: Cell, turnover_usd: float = 0.0,
           events: tuple | None = None) -> dict:
    """``events``: ``(receive_times, bids_list, asks_list)`` of the route's
    token book from the recorder's event log; with ``cell.arrival`` the
    exchange leg then fills on the book exactly ``arrival`` s after the
    decision instead of the next 1-second row."""
    times = [r.t for r in rows]
    mem_asks = Memory(cell.memory, release_on_growth=cell.a2_memory_rules,
                      last_size_only=cell.a2_memory_rules)
    mem_bids = Memory(cell.memory, release_on_growth=cell.a2_memory_rules,
                      last_size_only=cell.a2_memory_rules)
    inv = Inventory(cell.bucket if cell.bucket > 0 else 1e12, triangular)
    pending: list = []  # (side, amount, placed_t)
    trades: list[Trade] = []
    last_ref = 0.0
    followups = 0
    prev_condition = False
    earned = 0.0
    traded_notional = 0.0
    start = rows[0].t if rows else 0.0
    # A balanced cycle leaves the token count unchanged, so the token half
    # of the inventory is a fixed number of tokens bought at the start: two
    # buckets' worth (exchange + chain). Its value moves with the price and
    # the engine never marks it; this is that mark, at the exchange mid.
    mid0 = 0.5 * (rows[0].bids[0][0] + rows[0].asks[0][0]) if rows else 0.0
    bucket = cell.bucket if cell.bucket > 0 else 1000.0
    token_units = 2.0 * bucket / mid0 if mid0 > 0 else 0.0
    bridge0 = rows[0].bridge if rows else 1.0
    bridge_units = (2.0 * bucket / bridge0) if triangular and bridge0 > 0 else 0.0
    mtm_lo = mtm_hi = 0.0
    bridge_lo = bridge_hi = 0.0

    def impacted(pool: PoolState, side: str, now: float) -> tuple:
        if cell.half_life == 0 or not pending:
            return pool, 0.0
        moved = pool
        for s, amount, placed in pending:
            if math.isinf(cell.half_life):
                a = amount
            else:
                a = amount * 0.5 ** ((now - placed) / cell.half_life)
            if a > 0:
                moved = moved.swap(s, a)
        before, after = pool.spot, moved.spot
        adverse = (side == "sell_base" and after < before) or (side == "buy_base" and after > before)
        if not adverse:
            return pool, 0.0
        return moved, (after / before - 1.0) * 10_000.0

    for idx, row in enumerate(rows):
        # the engine sees the book only when it decides; memory classifies
        # levels on the snapshots it is given, so only decision rows feed it
        # (``memory_every_row`` feeds it every row, as the 2026-09-25 replay)
        deciding = (idx - cell.phase) % cell.cadence == 0
        if not deciding and not cell.memory_every_row:
            continue
        now = row.t
        book_row = row
        if cell.book_lag > 0:
            # the engine prices on a book fetched seconds before it decides
            k = bisect.bisect_right(times, now - cell.book_lag) - 1
            book_row = rows[max(0, k)]
        asks = mem_asks.effective("asks", book_row.asks, now)
        bids = mem_bids.effective("bids", book_row.bids, now)
        if not deciding:
            continue
        if cell.bucket > 0 and cell.rotate:
            paid = inv.rebalance(now, {"withdraw_token": cell.withdraw_fee_token_usd,
                                       "withdraw_quote": cell.withdraw_fee_quote_usd},
                                 {"withdraw": cell.withdraw_delay, "deposit": cell.deposit_delay},
                                 cell.gas if cell.gas is not None else row.gas_usd, earned)
            earned -= paid
        kcs = row.kcs if cell.kcs is None else cell.kcs
        fee_cex = row.cex_fee * (1.0 - kcs) * cell.fee_scale
        fee_bridge = row.bridge_fee * (1.0 - kcs) * cell.fee_scale
        gas = cell.gas if cell.gas is not None else row.gas_usd
        mid = 0.5 * (row.bids[0][0] + row.asks[0][0])
        mark = token_units * (mid - mid0)
        mtm_lo, mtm_hi = min(mtm_lo, mark), max(mtm_hi, mark)
        if triangular:
            bmark = bridge_units * (row.bridge - bridge0)
            bridge_lo, bridge_hi = min(bridge_lo, bmark), max(bridge_hi, bmark)
        if not asks or not bids or bids[0][0] >= asks[0][0]:
            prev_condition = False
            continue
        pool_obs = pool_of(row)
        ref = row.reference
        # quote sizes (Eq. 22-25): inventory, max trade, depth caps
        dex_cap_base = pool_obs.rb * MAX_DEX_SLIPPAGE / (1 - MAX_DEX_SLIPPAGE) / (1 - pool_obs.fee)
        dex_cap = dex_cap_base * ref
        cap_bid = depth_from_touch(asks, MAX_CEX_SLIPPAGE, True) if cell.cex_depth_cap else float("inf")
        cap_ask = depth_from_touch(bids, MAX_CEX_SLIPPAGE, False) if cell.cex_depth_cap else float("inf")
        bid_usd = min(inv.available("buy_cex"), cell.max_trade, dex_cap, cap_bid)
        ask_usd = min(inv.available("buy_dex"), cell.max_trade, dex_cap, cap_ask)
        bid_usd = bid_usd if bid_usd >= MIN_TRADE_USD else 0.0
        ask_usd = ask_usd if ask_usd >= MIN_TRADE_USD else 0.0
        size = max(bid_usd, ask_usd, MIN_TRADE_USD)
        if cell.breakeven_nominal:
            size = cell.breakeven_nominal
        qty = size / ref
        x_eff = qty * (1 - pool_obs.fee)
        dex_slip = x_eff / (pool_obs.rb + x_eff)
        cex_slip = 0.0
        if triangular:
            sold, got, _, _ = walk_sell(bids, qty)
            if sold > 0:
                cex_slip = 1.0 - (got / sold) / bids[0][0]
        if triangular:
            cost_bps = (fee_cex + fee_bridge + pool_obs.fee + cex_slip + dex_slip) * 1e4
        else:
            cost_bps = (fee_cex + pool_obs.fee + dex_slip) * 1e4
        breakeven = cost_bps + gas / size * 1e4
        # a transfer tax is a cost of the side whose pool leg pays it
        spread_bid = max(MIN_SPREAD_BPS, min(MAX_SPREAD_BPS, breakeven + cell.tax_sell * 1e4 + cell.margin_bps))
        spread_ask = max(MIN_SPREAD_BPS, min(MAX_SPREAD_BPS, breakeven + cell.tax_buy * 1e4 + cell.margin_bps))
        bid_px = ref * (1 - spread_bid / 1e4)
        ask_px = ref * (1 + spread_ask / 1e4)
        bid_ok = bid_usd > 0 and bid_px >= asks[0][0]
        ask_ok = ask_usd > 0 and ask_px <= bids[0][0]
        moved = (not cell.repeat_guard or last_ref <= 0
                 or abs(ref / last_ref - 1.0) * 1e4 >= REPEAT_MOVE_BPS)
        if not moved:
            bid_ok = ask_ok = False
        # the follow-up that closes the previous condition is read now
        if prev_condition:
            followups += 1
        prev_condition = bid_ok or ask_ok
        if not (bid_ok or ask_ok):
            continue
        if cell.require_followup and followups == 0:
            continue
        direction = "buy_cex" if bid_ok else "buy_dex"
        if direction == "buy_cex":
            notional = min(bid_usd, crossing_notional(asks, bid_px, "bid"))
        else:
            notional = min(ask_usd, crossing_notional(bids, ask_px, "ask"))
        ceiling = row.max_notional
        floor = max(MIN_TRADE_USD, gas / MAX_GAS_FRACTION)
        if ceiling is not None and notional > ceiling:
            if ceiling < floor:
                continue
            notional = ceiling
        if cell.turnover_cap > 0 and turnover_usd > 0:
            elapsed = max(1.0, now - start)
            budget = turnover_usd * cell.turnover_cap * elapsed / max(1.0, rows[-1].t - start)
            notional = min(notional, max(0.0, budget - traded_notional))
        if notional < floor:
            continue
        dex_side = "sell_base" if direction == "buy_cex" else "buy_base"
        pool_px, impact_bps = impacted(pool_obs, dex_side, now)
        taxes = (cell.tax_buy, cell.tax_sell)
        _use_bridge(row)
        cyc = price_cycle(direction, notional, bids, asks, pool_px, row.bridge, triangular,
                          fee_cex, fee_bridge, gas, cell.bridge_half_spread, *taxes)
        if cyc.exhausted or not (cyc.profit >= MIN_PROFIT_USD):
            continue
        if cyc.profit / cyc.notional * 1e4 > MAX_TRADEABLE_EDGE_BPS:
            continue
        # delivered: the pool one latency later, our pending swaps still in it
        j = _landing(rows, times, idx, now + cell.latency, cell.fresh_pool, cell.max_landing_wait)
        if j is None:
            break
        if j < 0:
            continue  # no new pool observation within max_landing_wait: cannot price the landing
        later = rows[j]
        pool_later, _ = impacted(pool_of(later), dex_side, later.t)
        _use_bridge(later)
        delivered = reprice_dex(cyc, pool_later, bids, asks, later.bridge, triangular,
                                fee_cex, fee_bridge, gas, cell.bridge_half_spread, *taxes)
        # persistence of what we took, on the raw books
        k1 = _later(rows, times, now + 1.0)
        k6 = _later(rows, times, now + 6.0)
        if k1 is None or k6 is None:
            break  # the recording ends before the persistence checks
        book_side = "asks" if direction == "buy_cex" else "bids"
        lv1 = getattr(rows[k1], book_side)
        lv6 = getattr(rows[k6], book_side)
        still1 = _standing_fraction(cyc.consumed, lv1)
        still6 = _standing_fraction(cyc.consumed, lv6)
        strict_delivered = None
        if cell.strict:
            kept = [(p, min(q, size_at(lv1, p))) for p, q in cyc.consumed]
            kept = [(p, q) for p, q in kept if q > 0]
            if kept:
                n2 = sum(p * q for p, q in kept)
                if n2 >= floor:
                    _use_bridge(row)
                    c2 = price_cycle(direction, n2, bids, asks, pool_px, row.bridge, triangular,
                                     fee_cex, fee_bridge, gas, cell.bridge_half_spread, *taxes)
                    if not c2.exhausted:
                        _use_bridge(later)
                        strict_delivered = reprice_dex(
                            c2, pool_later, bids, asks, later.bridge, triangular,
                            fee_cex, fee_bridge, gas, cell.bridge_half_spread, *taxes)
            if strict_delivered is None:
                strict_delivered = 0.0
        # arrival: the exchange leg fills on the book as it stands when the
        # order arrives, the swap on the pool one latency later
        arrived = None
        halted = False
        fill = cyc
        mem_consumed, mem_levels = cyc.consumed, (book_row.asks if direction == "buy_cex" else book_row.bids)
        if cell.swap_first and cell.swap_revert_bps is not None:
            # AUDIT4: amountOutMin from the quote at the decision
            if direction == "buy_cex":
                amt = cyc.dex_amount * (1.0 - cell.tax_sell)
                q_dec = cpmm_out(pool_px.rb, pool_px.rq, amt, pool_px.fee)
                q_land = cpmm_out(pool_later.rb, pool_later.rq, amt, pool_later.fee)
            else:
                q_dec = cpmm_out(pool_px.rq, pool_px.rb, cyc.dex_amount, pool_px.fee)
                q_land = cpmm_out(pool_later.rq, pool_later.rb, cyc.dex_amount, pool_later.fee)
            if q_land < q_dec * (1.0 - cell.swap_revert_bps / 1e4):
                trades.append(Trade(now, direction, cyc.notional, cyc.profit, delivered,
                                    strict_delivered, still1, still6, impact_bps,
                                    sum(q for _, q in cyc.consumed), -gas,
                                    [[p, q] for p, q in cyc.consumed], False, True))
                earned -= gas
                continue
        if cell.swap_first:
            # the hedge leaves once the swap has landed, on the book then
            t_h = later.t + cell.hedge_delay
            if cell.hedge_nominal and later.obs_age > 0:  # AUDIT4
                t_h = min(t_h, now + cell.latency + cell.hedge_delay)
            kh = _later(rows, times, t_h)
            if kh is None:
                break
            h_bids, h_asks = rows[kh].bids, rows[kh].asks
            if events is not None:
                ev_t, ev_b, ev_a = events
                ke = bisect.bisect_right(ev_t, t_h) - 1
                if ke >= 0 and ev_t[ke] >= now - 60.0:
                    h_bids, h_asks = ev_b[ke], ev_a[ke]
            _use_bridge(later)
            arrived, halted, h_consumed, _ = hedge_ioc(
                cyc, pool_later, mem_bids.peek("bids", h_bids), mem_asks.peek("asks", h_asks),
                later.bridge, triangular, fee_cex, fee_bridge, gas, cell.bridge_half_spread,
                cell.tax_buy, cell.tax_sell, cell.ioc_margin_bps, cell.halt_mark)
            mem_consumed, mem_levels = h_consumed, (h_asks if direction == "buy_cex" else h_bids)
        elif cell.arrival is not None:
            ka = _later(rows, times, now + cell.arrival)
            if ka is None:
                break
            arr = rows[ka]
            arr_bids, arr_asks = arr.bids, arr.asks
            if events is not None:
                ev_t, ev_b, ev_a = events
                ke = bisect.bisect_right(ev_t, now + cell.arrival) - 1
                if ke >= 0 and ev_t[ke] >= now - 60.0:
                    arr_bids, arr_asks = ev_b[ke], ev_a[ke]
            _use_bridge(later)
            ca = price_cycle(direction, notional, mem_bids.peek("bids", arr_bids),
                             mem_asks.peek("asks", arr_asks), pool_later, later.bridge,
                             triangular, fee_cex, fee_bridge, gas, cell.bridge_half_spread, *taxes)
            arrived = 0.0 if ca.exhausted else ca.profit
            if not ca.exhausted:
                fill = ca
                mem_consumed, mem_levels = ca.consumed, (arr_asks if direction == "buy_cex" else arr_bids)
        # book the trade
        if arrived is not None:
            realised = arrived
        else:
            realised = strict_delivered if cell.strict else delivered
        trades.append(Trade(now, direction, cyc.notional, cyc.profit, delivered,
                            strict_delivered, still1, still6, impact_bps,
                            sum(q for _, q in cyc.consumed), arrived,
                            [[p, q] for p, q in cyc.consumed], halted))
        earned += realised
        traded_notional += cyc.notional
        inv.spend(direction, cyc.notional, realised)
        last_ref = ref
        if direction == "buy_cex":
            mem_asks.record("asks", mem_consumed, mem_levels, now)
        else:
            mem_bids.record("bids", mem_consumed, mem_levels, now)
        if cell.half_life != 0:
            # what reaches the pool: a sell tax keeps part of the tokens out of it
            reach = cyc.dex_amount * ((1.0 - cell.tax_sell) if dex_side == "sell_base" else 1.0)
            pending.append((dex_side, reach, now))
            if not math.isinf(cell.half_life):
                pending[:] = [p for p in pending if now - p[2] <= 12 * cell.half_life]
    decided = sum(t.decided for t in trades)
    delivered = sum(t.delivered for t in trades)
    strict = sum(t.strict_delivered for t in trades) if cell.strict else None
    live = cell.arrival is not None or cell.swap_first
    arrived_total = sum(t.arrived for t in trades) if live else None
    taken = sum(t.notional for t in trades)
    still6 = (sum(t.still_6s * t.notional for t in trades) / taken) if taken else 0.0
    still1 = (sum(t.still_1s * t.notional for t in trades) / taken) if taken else 0.0
    realised = arrived_total if live else (strict if cell.strict else delivered)
    hours = (rows[-1].t - rows[0].t) / 3600.0 if len(rows) > 1 else 0.0
    passed = (
        len(trades) >= 10
        and delivered > 0
        and delivered >= 0.5 * decided
        and still6 >= 0.30
    )
    return {
        "trades": len(trades),
        "buys_cex": sum(1 for t in trades if t.direction == "buy_cex"),
        "decided": decided,
        "delivered": delivered,
        "strict": strict,
        "arrived": arrived_total,
        "kept": (delivered / decided) if decided > 0 else None,
        "wins": sum(1 for t in trades if t.delivered > 0),
        "notional": taken,
        "median_notional": sorted(t.notional for t in trades)[len(trades) // 2] if trades else 0.0,
        "still_1s": still1,
        "still_6s": still6,
        "halts": sum(1 for t in trades if t.halted),
        "reverts": sum(1 for t in trades if t.reverted),
        "first_halt": next((t.t for t in trades if t.halted), None),
        "wins_realised": sum(1 for t in trades if (t.arrived if live else
                                                   (t.strict_delivered if cell.strict else t.delivered)) > 0),
        "transfers": inv.transfers,
        "transfer_cost": inv.transfer_cost,
        "net": (realised or 0.0) - inv.transfer_cost,
        "hours": hours,
        "pass": passed,
        "token_mtm_lo": mtm_lo,
        "token_mtm_hi": mtm_hi,
        "token_mtm_end": token_units * (0.5 * (rows[-1].bids[0][0] + rows[-1].asks[0][0]) - mid0) if rows else 0.0,
        "bridge_mtm_lo": bridge_lo,
        "bridge_mtm_hi": bridge_hi,
        "trade_log": [t.__dict__ for t in trades],
    }
