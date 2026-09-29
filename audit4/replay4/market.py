"""Pricing primitives for the audit4 replay (independent of arbsim and audit3).

Conventions
-----------
* A book side is a list of (price, size) tuples, best first; sizes in tokens,
  prices in the exchange's quote currency (USDT, taken as $1).
* A pool is a constant-product curve with ``rb`` base tokens and ``rq`` units
  of the pool's quote asset (a stablecoin for two-point routes, the chain's
  native coin for triangular ones), fee ``fee`` charged on the input.
  Concentrated pools are represented by the recorder's balanced synthetic
  curve (half the TVL on each side), or by their in-range virtual reserves
  where decimals are known (sensitivity only).
* Token transfer taxes: ``tax_sell`` shrinks what reaches the pool when we
  sell into it; ``tax_buy`` shrinks what reaches us when we buy from it.
* Directions: ``buy_cex`` = buy the token on the exchange, sell it into the
  pool; ``buy_dex`` = buy the token from the pool, sell it on the exchange.

Every function is pure; nothing here knows about time.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

EPS = 1e-12


# ---------------------------------------------------------------------------
# exchange book
# ---------------------------------------------------------------------------


def walk(levels, qty):
    """Take ``qty`` tokens from a book side. Returns (filled_qty, quote_value,
    worst_price). Fills what the side holds if it is shorter than ``qty``."""
    left = qty
    value = 0.0
    worst = None
    for p, s in levels:
        if left <= EPS:
            break
        if s <= 0:
            continue
        take = s if s < left else left
        value += take * p
        left -= take
        worst = p
    return qty - max(left, 0.0), value, worst


def walk_limit(levels, qty, limit, side):
    """IOC limit order: take up to ``qty`` from levels no worse than ``limit``.
    ``side`` is the side WE trade: 'buy' takes asks (price <= limit), 'sell'
    takes bids (price >= limit). Returns (filled, value, worst, per_level) with
    per_level a list of (price, taken)."""
    left = qty
    value = 0.0
    worst = None
    taken = []
    for p, s in levels:
        if left <= EPS:
            break
        if side == "buy" and p > limit * (1 + 1e-12):
            break
        if side == "sell" and p < limit * (1 - 1e-12):
            break
        if s <= 0:
            continue
        take = s if s < left else left
        value += take * p
        left -= take
        worst = p
        taken.append((p, take))
    return qty - max(left, 0.0), value, worst, taken


def depth_qty(levels):
    return sum(s for _, s in levels if s > 0)


def walk_quote(levels, quote_amount):
    """Spend ``quote_amount`` of quote currency on a side (asks for a buy).
    Returns (tokens, quote_spent)."""
    left = quote_amount
    got = 0.0
    for p, s in levels:
        if left <= EPS:
            break
        if s <= 0:
            continue
        cost = s * p
        if cost <= left:
            got += s
            left -= cost
        else:
            got += left / p
            left = 0.0
    return got, quote_amount - left


# ---------------------------------------------------------------------------
# pool
# ---------------------------------------------------------------------------


@dataclass
class Pool:
    rb: float          # base-token reserve (tokens)
    rq: float          # quote reserve (pool quote units)
    fee: float         # fraction, on input

    @property
    def price(self) -> float:  # quote units per token, marginal, before fee
        return self.rq / self.rb

    def sell_base(self, qty_in: float) -> float:
        """Quote received for ``qty_in`` tokens arriving at the pool."""
        e = qty_in * (1.0 - self.fee)
        return self.rq * e / (self.rb + e)

    def buy_base_for_out(self, base_out: float) -> float:
        """Quote to send so that ``base_out`` tokens leave the pool (inf if
        the pool cannot deliver it)."""
        if base_out >= self.rb:
            return math.inf
        return self.rq * base_out / ((self.rb - base_out) * (1.0 - self.fee))

    def buy_base_with(self, quote_in: float) -> float:
        e = quote_in * (1.0 - self.fee)
        return self.rb * e / (self.rq + e)

    def after_sell_base(self, qty_in: float) -> "Pool":
        out = self.sell_base(qty_in)
        return Pool(self.rb + qty_in, self.rq - out, self.fee)

    def after_buy_base(self, base_out: float) -> "Pool":
        q_in = self.buy_base_for_out(base_out)
        return Pool(self.rb - base_out, self.rq + q_in, self.fee)

    def shifted(self, log_move: float) -> "Pool":
        """Same invariant k, price multiplied by exp(log_move)."""
        if log_move == 0.0:
            return self
        f = math.exp(0.5 * log_move)
        return Pool(self.rb / f, self.rq * f, self.fee)


# ---------------------------------------------------------------------------
# cycle pricing
# ---------------------------------------------------------------------------


@dataclass
class Costs:
    cex_fee: float            # taker fee fraction on the token market, after discount
    bridge_fee: float = 0.0   # taker fee fraction on the bridge market (triangular)
    conv: float = 0.0         # stable conversion cost fraction (USDC vs USDT)
    gas_usd: float = 0.0
    tax_buy: float = 0.0
    tax_sell: float = 0.0
    extra_buy: float = 0.0    # extra fractional cost on the pool leg when buying (e.g. Solana correction)
    extra_sell: float = 0.0


@dataclass
class Leg:
    """Result of pricing a cycle at a size."""
    qty: float          # tokens moved through the cycle (exchange side)
    usd_in: float       # dollars spent (exchange buy, or pool input incl. bridge purchase)
    usd_out: float      # dollars received
    profit: float       # usd_out - usd_in - gas
    cex_worst: float | None
    cex_value: float    # exchange token-leg value before fee
    pool_in: float      # what went into the pool (tokens for buy_cex, quote units for buy_dex)
    pool_out: float
    feasible: bool = True


def price_buy_cex(asks, pool: Pool, c: Costs, qty: float, bridge_bids=None, bridge_mid=None) -> Leg:
    """Buy ``qty`` tokens on the exchange, sell them into the pool."""
    filled, value, worst = walk(asks, qty)
    if filled < qty * (1 - 1e-9):
        return Leg(qty, 0, 0, -math.inf, worst, value, 0, 0, False)
    usd_in = value * (1.0 + c.cex_fee)
    arrive = qty * (1.0 - c.tax_sell)
    out_q = pool.sell_base(arrive) * (1.0 - c.extra_sell)
    if bridge_bids is not None or bridge_mid is not None:
        # quote is the native coin: sell it on the bridge market
        if bridge_bids:
            nf, nv, _ = walk(bridge_bids, out_q)
            if nf < out_q * (1 - 1e-9):
                # book too short: price the rest at the last level
                last = bridge_bids[-1][0] if bridge_bids else (bridge_mid or 0.0)
                nv += (out_q - nf) * last
            usd_out = nv * (1.0 - c.bridge_fee)
        else:
            usd_out = out_q * bridge_mid * (1.0 - c.bridge_fee)
    else:
        usd_out = out_q * (1.0 - c.conv)
    return Leg(qty, usd_in, usd_out, usd_out - usd_in - c.gas_usd, worst, value, arrive, out_q)


def price_buy_dex(bids, pool: Pool, c: Costs, qty: float, bridge_asks=None, bridge_mid=None) -> Leg:
    """Buy from the pool so that ``qty`` tokens reach us, sell them on the exchange."""
    out_pre_tax = qty / (1.0 - c.tax_buy) if c.tax_buy < 1 else math.inf
    q_in = pool.buy_base_for_out(out_pre_tax)
    if not math.isfinite(q_in):
        return Leg(qty, 0, 0, -math.inf, None, 0, 0, 0, False)
    q_in *= (1.0 + c.extra_buy)
    filled, value, worst = walk(bids, qty)
    if filled < qty * (1 - 1e-9):
        return Leg(qty, 0, 0, -math.inf, worst, value, q_in, out_pre_tax, False)
    usd_out = value * (1.0 - c.cex_fee)
    if bridge_asks is not None or bridge_mid is not None:
        if bridge_asks:
            nf, nv, _ = walk(bridge_asks, q_in)
            if nf < q_in * (1 - 1e-9):
                last = bridge_asks[-1][0] if bridge_asks else (bridge_mid or 0.0)
                nv += (q_in - nf) * last
            usd_in = nv * (1.0 + c.bridge_fee)
        else:
            usd_in = q_in * bridge_mid * (1.0 + c.bridge_fee)
    else:
        usd_in = q_in * (1.0 + c.conv)
    return Leg(qty, usd_in, usd_out, usd_out - usd_in - c.gas_usd, worst, value, q_in, out_pre_tax)


def marginal_edge(direction, bids, asks, pool: Pool, c: Costs, tri: bool,
                  bridge_bid: float = 1.0, bridge_ask: float = 1.0) -> float:
    """Profit per dollar of the first infinitesimal unit, before gas. Profit is
    concave in size, so a non-positive marginal edge means no size pays."""
    if direction == "buy_cex":
        if not asks:
            return -math.inf
        cost = asks[0][0] * (1 + c.cex_fee)
        rev = pool.price * (1 - c.tax_sell) * (1 - pool.fee) * (1 - c.extra_sell)
        rev *= bridge_bid * (1 - c.bridge_fee) if tri else (1 - c.conv)
        return rev / cost - 1.0
    if not bids:
        return -math.inf
    rev = bids[0][0] * (1 - c.cex_fee)
    cost = pool.price / ((1 - pool.fee) * (1 - c.tax_buy)) * (1 + c.extra_buy)
    cost *= bridge_ask * (1 + c.bridge_fee) if tri else (1 + c.conv)
    return rev / cost - 1.0


def best_size(fn, q_lo: float, q_hi: float, iters: int = 40, key=None):
    """Golden-section search for the maximum of a concave objective on [q_lo, q_hi].
    ``fn`` returns a Leg; ``key`` maps a Leg to the objective (default: its
    profit; with a margin m, profit - m x dollars in, which takes exactly the
    units whose marginal edge exceeds m). Returns (q, Leg)."""
    if key is None:
        def key(leg):
            return leg.profit
    if q_hi <= q_lo:
        leg = fn(q_hi)
        return q_hi, leg
    g = (math.sqrt(5) - 1) / 2
    a, b = q_lo, q_hi
    c = b - g * (b - a)
    d = a + g * (b - a)
    fc, fd = fn(c), fn(d)
    kc, kd = key(fc), key(fd)
    for _ in range(iters):
        if kc >= kd:
            b, d, fd, kd = d, c, fc, kc
            c = b - g * (b - a)
            fc = fn(c)
            kc = key(fc)
        else:
            a, c, fc, kc = c, d, fd, kd
            d = a + g * (b - a)
            fd = fn(d)
            kd = key(fd)
        if b - a < 1e-7 * max(1.0, b):
            break
    best, kb = (fc, kc) if kc >= kd else (fd, kd)
    # the edges can beat the interior on a kinked (piecewise) profit curve
    for q in (q_hi, q_lo):
        leg = fn(q)
        k = key(leg)
        if k > kb:
            best, kb = leg, k
    return best.qty, best
