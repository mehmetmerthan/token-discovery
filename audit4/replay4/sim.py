"""Per-route simulation of a CEX-DEX taker bot on a 1-second recording.

Independent of arbsim and of audit3's replay: written from the paper's cycle
(buy on the cheap venue, sell on the dear one, inventory on both sides) and
from what the recordings contain. One ``Variant`` fixes every rule and
assumption; ``simulate`` walks the rows once and returns the trades and totals.

Time model
----------
Rows arrive once a second. A decision at row i sees row i's book and pool
(with our own earlier footprint applied). Legs that happen later are priced on
what the market showed then:

* a swap lands on the first row at or after ``t_send + latency`` whose block
  is newer than the decision's block (EVM); it executes against that row's
  pool (plus our footprint) and reverts if the output is worse than the
  decided output by more than ``dex_slip_limit`` (gas is still paid);
* an exchange order at time tau fills against the book at tau: KuCoin's
  recorded book events (every change, top 10) when available, else the next
  row's book (``fill_book='next'``) or the previous row's (``'prev'``).
"""

from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field, replace

from market import Costs, Pool, best_size, marginal_edge, price_buy_cex, price_buy_dex, walk, walk_limit

LANDING_FAST = {"bsc": 1.0, "arbitrum": 1.0, "base": 1.0, "optimism": 1.0, "avalanche": 1.0,
                "ethereum": 1.0, "solana": 1.0}
LANDING_AUDIT3 = {k: 2.0 for k in LANDING_FAST}
LANDING_ENGINE = {"bsc": 2.0, "arbitrum": 2.0, "base": 4.0, "optimism": 4.0, "avalanche": 4.0,
                  "ethereum": 15.0, "solana": 2.0}


@dataclass
class Variant:
    name: str
    cadence: float = 1.0
    margin_bps: float = 30.0
    min_profit: float = 0.10
    max_notional: float = 300.0
    min_notional: float = 10.0
    max_gas_frac: float | None = 0.02
    max_slip: float | None = 0.005
    max_edge_bps: float | None = 1000.0
    repeat_bps: float | None = 5.0
    depth_cap: bool = True
    execution: str = "live"            # instant | live | cex_first | simul
    latency: dict = field(default_factory=lambda: dict(LANDING_FAST))
    cex_delay: float = 0.3             # decision -> exchange order fills (cex_first, simul)
    hedge_delay: float = 0.3           # swap landing -> hedge fills (live)
    hedge_margin_bps: float = 25.0
    remainder: str = "market"          # market | patient | hold
    patient_s: float = 60.0
    dex_slip_limit: float = 0.005
    revert_gas_frac: float = 0.4
    impact: str = "absorb"             # absorb | halflife | persist | none
    impact_halflife: float = 2000.0
    memory: str = "size"               # size | price | none
    reloc_s: float = 300.0
    bucket_usd: float | None = 1000.0
    patience_s: float = 600.0
    low_frac: float = 0.25
    wd_delay: float = 900.0
    dep_delay: float = 600.0
    earn_multiple: float | None = 2.0
    fee_mult: float = 1.0
    fill_book: str = "next"            # next | prev (venues without book events)
    mev_worst: bool = False            # a sandwich takes everything up to the slippage limit
    depth: str = "synthetic"           # synthetic | min_inrange (V3/V4: min of half-TVL and in-range depth)
    l_guard: float | None = 0.25       # no decision while in-range L < this x the recording's first L
    max_land_wait: float = 60.0

    def but(self, name: str, **kw) -> "Variant":
        return replace(self, name=name, **kw)


# ---------------------------------------------------------------------------
# book memory: what we took from resting orders stays taken
# ---------------------------------------------------------------------------


class _Entry:
    __slots__ = ("k", "last", "gone_at")

    def __init__(self, k, last):
        self.k = k          # tokens we took from this order/level
        self.last = last    # size last seen in the recording
        self.gone_at = None


class BookMemory:
    def __init__(self, mode: str, reloc_s: float) -> None:
        self.mode = mode
        self.reloc_s = reloc_s
        self.side = {"bids": {}, "asks": {}}

    def empty(self) -> bool:
        return not self.side["bids"] and not self.side["asks"]

    def observe(self, name: str, levels, t: float) -> None:
        """Follow the recorded book: levels that stand keep their memory;
        a level that leaves is forgotten, unless (mode 'size') an order of the
        size it last showed appears at another price within reloc_s."""
        mem = self.side[name]
        if not mem:
            return
        present = {p: s for p, s in levels}
        for p, e in list(mem.items()):
            if p in present:
                e.last = present[p]
                e.gone_at = None
            elif e.gone_at is None:
                e.gone_at = t
        if self.mode == "size":
            gone = [(p, e) for p, e in mem.items() if e.gone_at is not None]
            if gone:
                for p2, s2 in levels:
                    if p2 in mem:
                        continue
                    for p, e in gone:
                        if e.gone_at is not None and abs(s2 - e.last) <= 1e-9 * max(1.0, e.last):
                            del mem[p]
                            e.gone_at = None
                            mem[p2] = e
                            break
        horizon = self.reloc_s if self.mode == "size" else 0.0
        for p, e in list(mem.items()):
            if e.gone_at is not None and t - e.gone_at >= horizon:
                del mem[p]

    def apply(self, name: str, levels):
        mem = self.side[name]
        if not mem:
            return levels
        out = []
        for p, s in levels:
            e = mem.get(p)
            if e is not None:
                s = s - e.k
                if s <= 1e-12:
                    continue
            out.append((p, s))
        return out

    def take(self, name: str, taken, levels_raw) -> None:
        if self.mode == "none":
            return
        mem = self.side[name]
        raw = {p: s for p, s in levels_raw}
        for p, q in taken:
            e = mem.get(p)
            if e is None:
                mem[p] = _Entry(q, raw.get(p, q))
            else:
                e.k += q


# ---------------------------------------------------------------------------
# inventory
# ---------------------------------------------------------------------------


class Inventory:
    """Buckets in units: two-point cex_usd, cex_tok, dex_q, dex_tok;
    triangular adds cex_nat and dex_q is the native coin."""

    def __init__(self, bucket_usd, price, tri, nat_price):
        self.on = bucket_usd is not None
        self.tri = tri
        b = bucket_usd or 0.0
        self.init = {"cex_usd": b, "cex_tok": b / price, "dex_tok": b / price,
                     "dex_q": b / nat_price if tri else b}
        if tri:
            self.init["cex_nat"] = b / nat_price
        self.bal = dict(self.init)
        self.low_since = {k: None for k in self.bal}
        self.inflight = []   # (arrive_t, bucket, amount)
        self.pair_busy = set()
        self.transfers = 0
        self.transfer_cost = 0.0
        self.refused = 0

    def room(self, direction):
        """Largest token qty the buckets allow (triangular in native for the pool leg)."""
        if not self.on:
            return math.inf, math.inf
        if direction == "buy_cex":
            return self.bal["dex_tok"], self.bal["cex_usd"]
        return self.bal["cex_tok"], self.bal["dex_q"]


# ---------------------------------------------------------------------------
# simulation
# ---------------------------------------------------------------------------


@dataclass
class Trade:
    t: float
    direction: str
    qty: float
    notional: float
    decided: float
    realised: float
    gas: float
    reverted: bool = False
    unfilled: float = 0.0       # tokens the exchange leg did not fill at its limit
    still6: float | None = None # share of the taken exchange notional still quoted 6 s later
    land_dt: float = 0.0
    edge_bps: float = 0.0


def _mid(bids, asks):
    return 0.5 * (bids[0][0] + asks[0][0])


class RouteSim:
    def __init__(self, rows, meta, spec, v: Variant, events=None, tax=(0.0, 0.0), extra=(0.0, 0.0),
                 wfee=None):
        self.rows = rows
        self.times = [r.t for r in rows]
        self.meta = meta
        self.spec = spec or {}
        self.v = v
        self.events = events
        self.chain = meta.get("chain") or self.spec.get("chain")
        self.tri = (meta.get("strategy") or self.spec.get("strategy")) == "triangular"
        disc = float(meta.get("kcs_discount") if meta.get("kcs_discount") is not None else 0.2)
        self.fee_c = float(meta.get("cex_taker_fee_bps") or 10.0) * (1 - disc) / 1e4 * v.fee_mult
        self.fee_b = (float(meta.get("bridge_taker_fee_bps") or 0.0) * (1 - disc) / 1e4 * v.fee_mult
                      if self.tri else 0.0)
        self.conv = 1e-4 if self.spec.get("needs_stable_conversion") else 0.0
        self.tax_buy, self.tax_sell = tax
        self.extra_buy, self.extra_sell = extra
        cap = self.spec.get("max_notional_usd", meta.get("max_notional_usd"))
        self.depth_cap = float(cap) if (cap is not None and v.depth_cap) else math.inf
        self.wfee = wfee or {}
        self.lat = v.latency.get(self.chain, 2.0)
        # state
        self.impact = 0.0
        self.pending_impact = []     # (t_apply, delta)
        self.mem = BookMemory(v.memory, v.reloc_s)
        self.trades: list[Trade] = []
        self.counters = {"open_rows": 0, "cap_edge": 0, "repeat": 0, "below_margin": 0, "gas_frac": 0,
                         "min_profit": 0, "no_inventory": 0, "no_landing": 0, "busy": 0}
        self.realised_net = 0.0

    # -- books at arbitrary times ------------------------------------------

    def row_at(self, t, how="next"):
        if how == "next":
            j = bisect.bisect_left(self.times, t - 1e-9)
            return j if j < len(self.rows) else None
        j = bisect.bisect_right(self.times, t + 1e-9) - 1
        return j if j >= 0 else None

    def book_at(self, t):
        """(bids, asks) an order sent to arrive at t would meet (before our memory)."""
        if self.events is not None:
            b = self.events.book_at(t)
            if b is not None:
                return b
        j = self.row_at(t, self.v.fill_book)
        if j is None:
            return None
        r = self.rows[j]
        return r.bids, r.asks

    def bridge_at(self, t):
        j = self.row_at(t, "next")
        if j is None:
            j = len(self.rows) - 1
        r = self.rows[j]
        return r.bbids, r.basks, r.bmid

    # -- own pool impact --------------------------------------------------------

    def _evolve(self, I, r_prev, r):
        mode = self.v.impact
        if I == 0.0 or mode == "persist":
            return I
        if mode == "none":
            return 0.0
        if mode == "halflife":
            return I * 0.5 ** ((r.t - r_prev.t) / self.v.impact_halflife)
        # absorb: a recorded move in the direction we pushed is flow that our
        # own trade pre-empted; it closes our footprint instead of adding to it
        d = math.log(r.spot / r_prev.spot)
        if I > 0 and d > 0:
            I = max(0.0, I - d)
        elif I < 0 and d < 0:
            I = min(0.0, I - d)
        return I

    def impact_at(self, i, j):
        """Impact state at row j given the state at row i (no new trade)."""
        I = self.impact
        pend = list(self.pending_impact)
        for k in range(i + 1, j + 1):
            I = self._evolve(I, self.rows[k - 1], self.rows[k])
            for p in list(pend):
                if p[0] <= self.rows[k].t:
                    I += p[1]
                    pend.remove(p)
        return I

    def pool(self, j, I):
        r = self.rows[j]
        if self.v.depth == "min_inrange" and r.inr and r.inr < r.rb:
            return Pool(r.inr, r.inr * r.spot, r.fee).shifted(I)
        return Pool(r.rb, r.rq, r.fee).shifted(I)

    # -- pricing -----------------------------------------------------------------

    def costs(self, gas):
        return Costs(self.fee_c, self.fee_b, self.conv, gas, self.tax_buy, self.tax_sell,
                     self.extra_buy, self.extra_sell)

    def price(self, direction, bids, asks, pool, c, q, bb, ba, bmid):
        if direction == "buy_cex":
            return price_buy_cex(asks, pool, c, q, bridge_bids=bb if self.tri else None,
                                 bridge_mid=bmid if self.tri else None)
        return price_buy_dex(bids, pool, c, q, bridge_asks=ba if self.tri else None,
                             bridge_mid=bmid if self.tri else None)

    # -- main loop ---------------------------------------------------------------

    def run(self):
        v = self.v
        rows = self.rows
        if len(rows) < 10:
            return self
        r0 = rows[0]
        p0 = _mid(r0.bids, r0.asks)
        self.inv = Inventory(v.bucket_usd, p0, self.tri, r0.bmid if self.tri else 1.0)
        self.tok0 = (self.inv.init["cex_tok"] + self.inv.init["dex_tok"]) if self.inv.on else 0.0
        self.mtm = [0.0, 0.0, 0.0]  # lo, hi, end: token inventory value change at the exchange mid
        next_t = -math.inf
        busy_until = -math.inf
        last_ref = None
        L0 = next((float(r.L) for r in rows if r.L), None)
        for i, r in enumerate(rows):
            if i > 0:
                self.impact = self._evolve(self.impact, rows[i - 1], r)
            if self.pending_impact:
                keep = []
                for p in self.pending_impact:
                    if p[0] <= r.t:
                        self.impact += p[1]
                    else:
                        keep.append(p)
                self.pending_impact = keep
            if not self.mem.empty():
                self.mem.observe("bids", r.bids, r.t)
                self.mem.observe("asks", r.asks, r.t)
            if self.inv.on:
                self._transfers(r, i)
                if i % 60 == 0:
                    self._mark(r)
            if r.t < next_t:
                continue
            if r.t < busy_until:
                continue
            next_t = r.t + v.cadence - 0.5
            if v.l_guard is not None and L0 and r.L and float(r.L) < v.l_guard * L0:
                # the pool's liquidity at the price has collapsed since the start:
                # its half-TVL depth no longer describes it
                self.counters["l_collapse"] = self.counters.get("l_collapse", 0) + 1
                continue
            pool = self.pool(i, self.impact)
            bids = self.mem.apply("bids", r.bids)
            asks = self.mem.apply("asks", r.asks)
            if not bids or not asks:
                continue
            c = self.costs(r.gas)
            bb, ba, bmid = r.bbids, r.basks, r.bmid
            bbid = (bb[0][0] if bb else bmid) if self.tri else 1.0
            bask = (ba[0][0] if ba else bmid) if self.tri else 1.0
            e_bc = marginal_edge("buy_cex", bids, asks, pool, c, self.tri, bbid, bask)
            e_bd = marginal_edge("buy_dex", bids, asks, pool, c, self.tri, bbid, bask)
            direction, edge = ("buy_cex", e_bc) if e_bc >= e_bd else ("buy_dex", e_bd)
            if edge <= 0:
                continue
            self.counters["open_rows"] += 1
            if edge <= v.margin_bps / 1e4:
                self.counters["below_margin"] += 1
                continue
            if v.max_edge_bps is not None and edge > v.max_edge_bps / 1e4:
                self.counters["cap_edge"] += 1
                continue
            if v.repeat_bps is not None and last_ref is not None and \
                    abs(math.log(r.ref / last_ref)) < v.repeat_bps / 1e4:
                self.counters["repeat"] += 1
                continue
            leg = self._size(direction, bids, asks, pool, c, bb, ba, bmid)
            if leg is None:
                continue
            notional = leg.usd_in
            if leg.profit < v.min_profit:
                self.counters["min_profit"] += 1
                continue
            if leg.profit < v.margin_bps / 1e4 * notional:
                self.counters["below_margin"] += 1
                continue
            if v.max_gas_frac is not None and r.gas > v.max_gas_frac * notional:
                self.counters["gas_frac"] += 1
                continue
            tr, done_t = self._execute(i, direction, leg, bids, asks, pool, c, bb, ba, bmid, edge)
            if tr is None:
                continue
            self.trades.append(tr)
            self.realised_net += tr.realised
            last_ref = r.ref
            busy_until = done_t
        if self.inv.on:
            self._mark(rows[-1])
        return self

    # -- sizing ------------------------------------------------------------------

    def _size(self, direction, bids, asks, pool, c, bb, ba, bmid):
        v = self.v
        px = asks[0][0] if direction == "buy_cex" else bids[0][0]
        q_hi = min(v.max_notional, self.depth_cap) / px
        # exchange slippage: keep the average price within max_slip of the touch
        side = asks if direction == "buy_cex" else bids
        depth = sum(s for _, s in side)
        q_hi = min(q_hi, depth)
        if v.max_slip is not None:
            lim = side[0][0] * (1 + v.max_slip) if direction == "buy_cex" else side[0][0] * (1 - v.max_slip)
            q_ok = 0.0
            for p, s in side:
                if (direction == "buy_cex" and p > lim) or (direction == "buy_dex" and p < lim):
                    break
                q_ok += s
            # levels beyond the limit can still be partly used while the average stays inside;
            # use only the levels inside the limit (conservative, simple)
            q_hi = min(q_hi, q_ok)
            # pool price impact <= max_slip
            if direction == "buy_cex":
                e_max = v.max_slip * pool.rb / (1 - v.max_slip)
                q_hi = min(q_hi, e_max / max(1e-12, (1 - c.tax_sell) * (1 - pool.fee)))
            else:
                g_max = v.max_slip * pool.rb / (1 + v.max_slip)
                q_hi = min(q_hi, g_max * (1 - c.tax_buy))
        # inventory
        if self.inv.on:
            tok_room, other = self.inv.room(direction)
            q_hi = min(q_hi, tok_room * 0.999)
            if direction == "buy_cex":
                # exchange dollars pay the token leg
                q_hi = min(q_hi, other * 0.999 / (px * (1 + c.cex_fee)))
                if self.tri:
                    # the native coin the pool pays us is sold on the exchange from its bucket
                    q_hi = min(q_hi, self.inv.bal["cex_nat"] * 0.99 / max(1e-18, pool.price))
            else:
                # pool quote pays for the tokens (in pool quote units)
                q_hi = min(q_hi, other * 0.999 / max(1e-18, pool.price) * (1 - pool.fee) * 0.99)
                if self.tri:
                    # the native coin is bought back on the exchange with its dollars
                    q_hi = min(q_hi, self.inv.bal["cex_usd"] * 0.99 / max(1e-18, pool.price * bmid))
        q_lo = v.min_notional / px
        if q_hi < q_lo:
            if self.inv.on:
                self.counters["no_inventory"] += 1
            return None

        def fn(q):
            return self.price(direction, bids, asks, pool, c, q, bb, ba, bmid)

        m = v.margin_bps / 1e4

        def objective(leg):
            return leg.profit - m * leg.usd_in if leg.feasible else -math.inf

        _, leg = best_size(fn, q_lo, q_hi, key=objective)
        if not leg.feasible:
            return None
        return leg

    # -- execution ---------------------------------------------------------------

    def _landing(self, i, t_send):
        """Row index where a swap sent at t_send lands, or None."""
        # rows are sampled a few ms either side of each second: a 1 s latency
        # means the next row, not the one after it
        t_min = t_send + self.lat - 0.25
        j = bisect.bisect_left(self.times, t_min)
        # Arbitrum's recorded 'block' is the L1 block number (Multicall3's
        # block.number there); its own blocks are 0.25 s, so any later row is new
        b0 = None if self.chain == "arbitrum" else self.rows[i].block
        while j < len(self.rows):
            r = self.rows[j]
            if r.t - t_send > self.v.max_land_wait:
                return None
            if b0 is None or r.block is None or r.block > b0:
                return j
            j += 1
        return None

    def _cex(self, side, qty, tau, limit):
        """IOC at tau: 'buy' takes asks <= limit, 'sell' takes bids >= limit.
        Returns (filled, value, remaining_levels) with memory applied and updated."""
        bk = self.book_at(tau)
        if bk is None:
            return 0.0, 0.0, []
        name = "asks" if side == "buy" else "bids"
        raw = bk[1] if side == "buy" else bk[0]
        lv = self.mem.apply(name, raw)
        f, val, _, taken = walk_limit(lv, qty, limit, side)
        self.mem.take(name, taken, raw)
        rest = []
        took = dict(taken)
        for p, s in lv:
            s2 = s - took.get(p, 0.0)
            if s2 > 1e-12:
                rest.append((p, s2))
        return f, val, rest

    def _unwind(self, side, qty, tau, rest_now):
        """Close ``qty`` tokens left over from a leg: 'buy' buys them back,
        'sell' sells them. Returns (dollars, tokens) with dollars negative
        when paid and tokens positive when bought."""
        v = self.v
        if qty <= 1e-12:
            return 0.0, 0.0
        signed = qty if side == "buy" else -qty
        if v.remainder == "hold":
            bk = self.book_at(tau)
            m = _mid(bk[0], bk[1]) if bk else 0.0
            return (-qty * m if side == "buy" else qty * m), signed
        name = "asks" if side == "buy" else "bids"
        if v.remainder == "patient":
            bk = self.book_at(tau + v.patient_s) or self.book_at(tau)
            raw = (bk[1] if side == "buy" else bk[0]) if bk else []
            lv = self.mem.apply(name, raw)
        else:
            lv = rest_now
            raw = lv
        f, val, _, taken = walk_limit(lv, qty, math.inf if side == "buy" else 0.0, side)
        if f < qty:
            # the visible book is exhausted: the rest 2% through the last level we saw
            if lv:
                last = lv[-1][0]
            else:
                bk = self.book_at(tau)
                last = _mid(bk[0], bk[1]) if bk else 0.0
            val += (qty - f) * last * (1.02 if side == "buy" else 0.98)
        if v.remainder == "patient":
            self.mem.take(name, taken, raw)
        return (-val * (1 + self.fee_c) if side == "buy" else val * (1 - self.fee_c)), signed

    def _bridge(self, side, native, tau):
        """Dollars for selling (side='sell') / buying ('buy') ``native`` pool-quote
        units: the bridge market for triangular routes, par (less the stable
        conversion cost) for two-point routes. Always returns a positive amount."""
        if native <= 0:
            return 0.0
        if not self.tri:
            return native * ((1 - self.conv) if side == "sell" else (1 + self.conv))
        bb, ba, bmid = self.bridge_at(tau)
        lv = bb if side == "sell" else ba
        if lv:
            f, val, _ = walk(lv, native)
            if f < native:
                val += (native - f) * lv[-1][0]
        else:
            val = native * bmid
        return val * (1 - self.fee_b) if side == "sell" else val * (1 + self.fee_b)

    def _still6(self, t, taken, side):
        j = self.row_at(t + 6.0, "next")
        if j is None or not taken:
            return None
        lv = self.rows[j].asks if side == "buy" else self.rows[j].bids
        have = {p: s for p, s in lv}
        tot = sum(p * q for p, q in taken)
        kept = sum(p * min(q, have.get(p, 0.0)) for p, q in taken)
        return kept / tot if tot > 0 else None

    def _cex_cash(self, cex_side, val):
        return -val * (1 + self.fee_c) if cex_side == "buy" else val * (1 - self.fee_c)

    def _imbalance(self, tokens_long, tau):
        """Close a token imbalance at tau through the book (remainder policy):
        positive = we hold extra tokens (sell them). Returns (dollars, tokens)."""
        if abs(tokens_long) <= 1e-12:
            return 0.0, 0.0
        side = "sell" if tokens_long > 0 else "buy"
        bk = self.book_at(tau)
        lv = self.mem.apply("bids" if side == "sell" else "asks",
                            (bk[0] if side == "sell" else bk[1]) if bk else [])
        return self._unwind(side, abs(tokens_long), tau, lv)

    def _swap(self, i, j, direction, q, ref_leg):
        """The swap priced on row j's pool plus our footprint. ``q`` tokens are
        sold (buy_cex) or ``ref_leg.pool_in`` quote units spent (buy_dex).
        Returns (tokens out of our hands (+) / into them (-), pool quote units
        received (+) / paid (-)) or None if the slippage limit reverts it."""
        v = self.v
        I = self.impact_at(i, j)
        pool = self.pool(j, I)
        if direction == "buy_cex":
            arrive = q * (1 - self.tax_sell)
            out = pool.sell_base(arrive) * (1 - self.extra_sell)
            if out < ref_leg.pool_out * (1 - v.dex_slip_limit):
                return None
            if v.mev_worst:
                out = ref_leg.pool_out * (1 - v.dex_slip_limit)
            after = pool.after_sell_base(arrive)
            self.pending_impact.append((self.rows[j].t, math.log(after.price / pool.price)))
            return q, out
        q_in = ref_leg.pool_in
        got = pool.buy_base_with(q_in / (1 + self.extra_buy))
        if got < ref_leg.pool_out * (1 - v.dex_slip_limit):
            return None
        if v.mev_worst:
            got = ref_leg.pool_out * (1 - v.dex_slip_limit)
        after = pool.after_buy_base(got)
        self.pending_impact.append((self.rows[j].t, math.log(after.price / pool.price)))
        return -got * (1 - self.tax_buy), -q_in

    def _execute(self, i, direction, leg, bids, asks, pool0, c, bb, ba, bmid, edge):
        """Returns (Trade or None, time the bot is free again)."""
        v = self.v
        r = self.rows[i]
        t = r.t
        q = leg.qty
        gas = r.gas
        cex_side = "buy" if direction == "buy_cex" else "sell"
        dname = "asks" if cex_side == "buy" else "bids"
        dside = asks if cex_side == "buy" else bids
        _, _, worst0, taken0 = walk_limit(dside, q, math.inf if cex_side == "buy" else 0.0, cex_side)
        still = self._still6(t, taken0, cex_side)
        tr = Trade(t, direction, q, leg.usd_in, leg.profit, 0.0, gas, still6=still, edge_bps=edge * 1e4)
        m = v.hedge_margin_bps / 1e4
        limit = worst0 * (1 + m) if cex_side == "buy" else worst0 * (1 - m)
        # flows of the cycle
        cash = 0.0      # exchange token-market dollars, incl. unwinds
        tok_cex = 0.0   # tokens bought (+) / sold (-) on the exchange
        tok_dex = 0.0   # tokens put into the pool (+) / taken out (-)
        dq = 0.0        # pool quote units received (+) / paid (-)
        gas_paid = 0.0
        done = t

        if v.execution == "instant":
            # both legs at the decision on the decision's book and pool (the
            # engine's assumption; an upper bound)
            raw = r.asks if cex_side == "buy" else r.bids
            self.mem.take(dname, taken0, raw)
            if direction == "buy_cex":
                after = pool0.after_sell_base(leg.pool_in)
                cash, tok_cex, tok_dex, dq = -leg.cex_value * (1 + self.fee_c), q, q, leg.pool_out
            else:
                after = pool0.after_buy_base(leg.pool_out)
                cash, tok_cex, tok_dex, dq = leg.cex_value * (1 - self.fee_c), -q, -q, -leg.pool_in
            self.impact += math.log(after.price / pool0.price)
            gas_paid = gas
            done = t + v.cadence - 0.5
            tau_dex = t
        elif v.execution == "live":
            # swap first; one IOC on the exchange after it lands
            j = self._landing(i, t)
            if j is None:
                self.counters["no_landing"] += 1
                return None, t
            tr.land_dt = self.rows[j].t - t
            dex = self._swap(i, j, direction, q, leg)
            if dex is None:
                tr.reverted = True
                tr.realised = -gas * v.revert_gas_frac
                return tr, self.rows[j].t
            tok_dex, dq = dex
            gas_paid = gas
            tau = self.rows[j].t + v.hedge_delay
            need = abs(tok_dex)
            f, val, rest = self._cex(cex_side, need, tau, limit)
            cash = self._cex_cash(cex_side, val)
            tok_cex = f if cex_side == "buy" else -f
            if need - f > 1e-12:
                tr.unfilled = need - f
                c2, t2 = self._unwind(cex_side, need - f, tau, rest)
                cash += c2
                tok_cex += t2
            done = tau
            tau_dex = tau
        elif v.execution in ("cex_first", "simul"):
            tau1 = t + v.cex_delay
            f, val, rest = self._cex(cex_side, q, tau1, limit)
            cash = self._cex_cash(cex_side, val)
            tok_cex = f if cex_side == "buy" else -f
            if v.execution == "cex_first":
                if f * worst0 < 1.0:
                    return None, tau1   # nothing filled, nothing sent
                ref_leg = self.price(direction, bids, asks, pool0, c, f, bb, ba, bmid)
                j = self._landing(i, tau1)
            else:
                ref_leg = leg
                j = self._landing(i, t)
            if j is None:
                self.counters["no_landing"] += 1
                c2, t2 = self._imbalance(tok_cex, tau1 + 60.0)
                tr.realised = cash + c2
                tr.unfilled = abs(tok_cex)
                return tr, tau1 + 60.0
            tr.land_dt = self.rows[j].t - t
            dex = self._swap(i, j, direction, ref_leg.qty, ref_leg)
            tau2 = max(tau1, self.rows[j].t) + v.hedge_delay
            if dex is None:
                tr.reverted = True
                gas_paid = gas * v.revert_gas_frac
            else:
                tok_dex, dq = dex
                gas_paid = gas
            # tokens we are long after both legs: bought on the exchange less put into the pool
            long_ = tok_cex - tok_dex
            if abs(long_) > 1e-12:
                tr.unfilled = abs(long_)
                c2, t2 = self._imbalance(long_, tau2)
                cash += c2
                tok_cex += t2
            done = tau2
            tau_dex = tau2
        else:
            raise ValueError(v.execution)

        # the pool leg in dollars: the bridge market (triangular) or par (two-point)
        if dq > 0:
            dex_usd = self._bridge("sell", dq, tau_dex)
        elif dq < 0:
            dex_usd = -self._bridge("buy", -dq, tau_dex)
        else:
            dex_usd = 0.0
        tr.realised = cash + dex_usd - gas_paid
        self._book_flows(cash, dex_usd, tok_cex, tok_dex, dq)
        return tr, done

    # -- inventory ---------------------------------------------------------------

    def _book_flows(self, cash, dex_usd, tok_cex, tok_dex, dq):
        inv = self.inv
        if not inv.on:
            return
        b = inv.bal
        b["cex_usd"] += cash
        b["cex_tok"] += tok_cex
        b["dex_tok"] -= tok_dex
        b["dex_q"] += dq
        if self.tri:
            # the native coin is bought or sold on the exchange's bridge market
            b["cex_nat"] -= dq
            b["cex_usd"] += dex_usd

    def _transfers(self, r, i):
        v = self.v
        inv = self.inv
        b = inv.bal
        # arrivals
        if inv.inflight:
            keep = []
            for arr in inv.inflight:
                if arr[0] <= r.t:
                    b[arr[1]] += arr[2]
                    inv.pair_busy.discard(arr[3])
                else:
                    keep.append(arr)
            inv.inflight = keep
        if i % 10:
            return
        pairs = [("cex_tok", "dex_tok", "tok"), ("cex_usd", "dex_q", "q")] if not self.tri else \
            [("cex_tok", "dex_tok", "tok"), ("cex_nat", "dex_q", "nat")]
        for a, bb, key in pairs:
            if key in inv.pair_busy:
                continue
            for low, high in ((a, bb), (bb, a)):
                if b[low] < v.low_frac * inv.init[low]:
                    if inv.low_since[low] is None:
                        inv.low_since[low] = r.t
                    if r.t - inv.low_since[low] < v.patience_s:
                        continue
                    amt = min(inv.init[low] - b[low], b[high] - v.low_frac * inv.init[high])
                    if amt <= 0:
                        continue
                    cost = self._transfer_cost(high, key, amt, r)
                    if v.earn_multiple is not None and \
                            self.realised_net - inv.transfer_cost < v.earn_multiple * cost:
                        inv.refused += 1
                        inv.low_since[low] = r.t   # try again after another patience period
                        continue
                    b[high] -= amt
                    delay = v.wd_delay if high.startswith("cex") else v.dep_delay
                    inv.inflight.append((r.t + delay, low, amt, key))
                    inv.pair_busy.add(key)
                    inv.transfers += 1
                    inv.transfer_cost += cost
                    inv.low_since[low] = None
                    break
                else:
                    inv.low_since[low] = None

    def _transfer_cost(self, src, key, amt, r):
        """Dollars for moving ``amt`` units out of bucket ``src``."""
        if src.startswith("dex"):
            # an ERC-20 transfer to the exchange's deposit address: ~50k gas
            return r.gas * 0.35
        venue = self.meta.get("venue") or self.spec.get("venue")
        asset = {"tok": self.meta.get("token") or self.spec.get("token"),
                 "q": "USDT", "nat": {"bsc": "BNB", "avalanche": "AVAX"}.get(self.chain, "ETH")}[key]
        fee = self.wfee.get((venue, asset, self.chain)) or self.wfee.get((venue, (asset or "").upper(), self.chain))
        if fee is None or (fee[0] is None and fee[1] is None):
            return 1.0   # assumed where the venue does not publish it
        units, usd_fixed = fee
        if usd_fixed is not None:
            return usd_fixed
        px = _mid(r.bids, r.asks) if key == "tok" else (r.bmid if key == "nat" else 1.0)
        return units * px

    def _mark(self, r):
        if not self.inv.on:
            return
        b = self.inv.bal
        tok = b["cex_tok"] + b["dex_tok"] + sum(a[2] for a in self.inv.inflight if a[1].endswith("tok"))
        m = _mid(r.bids, r.asks)
        p0 = _mid(self.rows[0].bids, self.rows[0].asks)
        val = tok * m - self.tok0 * p0
        self.mtm[0] = min(self.mtm[0], val)
        self.mtm[1] = max(self.mtm[1], val)
        self.mtm[2] = val

    # -- summary -----------------------------------------------------------------

    def summary(self) -> dict:
        tr = self.trades
        dec = sum(x.decided for x in tr)
        real = sum(x.realised for x in tr)
        tc = self.inv.transfer_cost if getattr(self, "inv", None) and self.inv.on else 0.0
        taken = [x for x in tr if x.still6 is not None]
        still = (sum(x.still6 * x.notional for x in taken) / sum(x.notional for x in taken)) if taken else None
        hours = (self.rows[-1].t - self.rows[0].t) / 3600 if len(self.rows) > 1 else 0.0
        best10 = 0.0
        if tr:
            ts = sorted((x.t, x.realised) for x in tr)
            lo = 0
            run = 0.0
            for hi in range(len(ts)):
                run += ts[hi][1]
                while ts[hi][0] - ts[lo][0] > 600:
                    run -= ts[lo][1]
                    lo += 1
                best10 = max(best10, run)
        gate = (len(tr) >= 10 and dec > 0 and real >= 0.5 * dec and (still or 0) >= 0.30)
        return {
            "trades": len(tr), "decided": dec, "realised": real, "transfer_cost": tc,
            "transfers": self.inv.transfers if getattr(self, "inv", None) and self.inv.on else 0,
            "net": real - tc, "notional": sum(x.notional for x in tr),
            "wins": sum(1 for x in tr if x.realised > 0), "reverted": sum(1 for x in tr if x.reverted),
            "unfilled_trades": sum(1 for x in tr if x.unfilled > 0), "still6": still,
            "gate": gate, "hours": hours, "best10": best10,
            "buy_cex": sum(1 for x in tr if x.direction == "buy_cex"),
            "mtm": list(self.mtm) if getattr(self, "inv", None) and self.inv.on else None,
            "refused_transfers": self.inv.refused if getattr(self, "inv", None) and self.inv.on else 0,
            "counters": dict(self.counters),
        }


def simulate(rows, meta, spec, v, **kw):
    return RouteSim(rows, meta, spec, v, **kw).run()
