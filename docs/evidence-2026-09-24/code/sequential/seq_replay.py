"""Inventory-free POP cycles, built on an unchanged copy of the verifier's
replay.py (variant c: relocation-aware book memory + own pool impact with a
half-life). Nothing in replay.py is modified; its primitives are imported.

Cycle A  (KuCoin bid above the pool: the "ask" side of replay.py)
    t          decide on the engine's taker condition against the KuCoin bids
               at t, net of book memory and of POP already in transit
    t + lat    buy Q POP on the pool with chain USDT (lat = 2 s on the
               1-second file, +1 block on the block file); own impact recorded
               exactly as replay.py records it
    t + D      POP credited on KuCoin; sell it with a market order into the
               bids of the first recorded book at or after t + D, net of book
               memory; what the stored 10 levels cannot absorb waits for the
               next book (the wait is counted as exposure)
    costs      swap gas, one deposit transfer's gas, KuCoin taker fee; USDT
               goes back to the chain in batched KuCoin withdrawals ($1 each)

Cycle B  (KuCoin ask below the pool: the "bid" side of replay.py)
    t          decide and buy Q POP on KuCoin against the asks at t (the fill
               is real at t and consumed in book memory)
    per cycle  withdraw Q at once: 700 POP fee deducted, minimum 1,400 POP;
               the rest is sold on the pool at the first row at or after t + D
    batched    POP accumulates on KuCoin until it is worth `batch_usd` at the
               KuCoin mid, or its oldest part has waited `max_wait`; the batch
               (less 700 POP) is sold on the pool D after it is sent
    costs      KuCoin taker fee, 700 POP per withdrawal, swap gas; USDT goes
               back to KuCoin by deposit (BSC gas only)

Pool impact of POP bought but not yet sold on the pool (in transit, or
waiting for its batch) is counted at decision time, as replay.py counts
in-flight swaps. Exposure is the POP a cycle holds between its first and
second leg (A: from the pool buy landing to the KuCoin fill; B: from the
KuCoin fill to the pool sale), marked at the KuCoin mid.
"""
from __future__ import annotations

import bisect
import math
from dataclasses import dataclass, field

from replay import (
    Config, RouteParams, REL, depth_tokens, dex_buy_in, dex_sell_out, impact_buy, impact_sell,
    _pnl_ask, _pnl_bid, _spread_bps, _stalled_blocks, _walk_engine, BookMemory, Impact,
)

DEPOSIT_GAS = 0.006  # one BEP20 transfer to the KuCoin deposit address
POP_WD_FEE = 700.0  # KuCoin BEP20, /api/v3/currencies/POP, read 2026-09-24
POP_WD_MIN = 1400.0
USDT_WD_FEE = 1.0
USDT_WD_MIN = 10.0


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def reserve_top(levels, qty: float):
    """Remove `qty` tokens from the best levels (POP already committed to them)."""
    if qty <= 1e-12:
        return levels
    out = []
    left = qty
    for p, a, raw in levels:
        if left > 1e-12 and a > 0:
            cut = min(a, left)
            a -= cut
            left -= cut
        out.append((p, a, raw))
    return out


def sell_walk(levels, qty: float, limit_px: float | None = None):
    """Market (or limit) sell of `qty` into (price, avail, raw) bid levels."""
    taken = []
    got = 0.0
    left = qty
    for p, a, raw in levels:
        if left <= 1e-12:
            break
        if limit_px is not None and p < limit_px * (1 - REL):
            break
        if a <= 0:
            continue
        q = min(a, left)
        taken.append((p, q, raw))
        got += p * q
        left -= q
    return taken, got, left


class UsdtBooks:
    """USDT on the chain (C) and on KuCoin (K), with refills.

    chain low  -> KuCoin withdrawal, $1 fee, min $10, arrives after wd_delay
    KuCoin low -> deposit from the chain, gas only, arrives after dep_delay
    A bucket with a finite positive target is refilled when it plus what is
    in flight to it is below `trigger` x target, back to target, never more
    than the source holds.
    """

    def __init__(self, chain: float, kucoin: float, trigger: float = 0.25,
                 wd_delay: float = 1800.0, dep_delay: float = 60.0):
        self.target = {"C": chain, "K": kucoin}
        self.bal = {"C": chain, "K": kucoin}
        self.trigger = trigger
        self.wd_delay = wd_delay
        self.dep_delay = dep_delay
        self.pending: list[tuple[float, str, float]] = []
        self.fees = 0.0
        self.wd_fees = 0.0
        self.dep_fees = 0.0
        self.n_wd = 0
        self.n_dep = 0
        self.low = dict(self.bal)

    def settle(self, t: float) -> None:
        keep = []
        for ta, dest, amt in self.pending:
            if ta <= t:
                self.bal[dest] += amt
            else:
                keep.append((ta, dest, amt))
        self.pending = keep

    def inflight(self, dest: str) -> float:
        return sum(a for _, d, a in self.pending if d == dest)

    def rebalance(self, t: float) -> None:
        for dest, src in (("C", "K"), ("K", "C")):
            tgt = self.target[dest]
            if tgt <= 0 or math.isinf(tgt):
                continue
            have = self.bal[dest] + self.inflight(dest)
            if have >= self.trigger * tgt:
                continue
            need = min(tgt - have, self.bal[src])
            if dest == "C":  # KuCoin withdrawal, fee deducted from the amount
                if need < USDT_WD_MIN:
                    continue
                self.bal["K"] -= need
                self.pending.append((t + self.wd_delay, "C", need - USDT_WD_FEE))
                self.fees += USDT_WD_FEE
                self.wd_fees += USDT_WD_FEE
                self.n_wd += 1
            else:  # deposit from chain, gas paid on chain
                if need < 1.0:
                    continue
                self.bal["C"] -= need + DEPOSIT_GAS
                self.pending.append((t + self.dep_delay, "K", need))
                self.fees += DEPOSIT_GAS
                self.dep_fees += DEPOSIT_GAS
                self.n_dep += 1

    def note(self) -> None:
        for k, v in self.bal.items():
            self.low[k] = min(self.low[k], v)


# ---------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------

@dataclass
class CycA:
    t0: float
    t_land: float
    t_credit: float
    base: float  # POP bought on the pool
    usd_dec: float  # KuCoin notional walked at decision
    cost: float  # USDT paid on the pool including swap gas
    decided: float  # at the decision book and pool, net of all per-cycle costs
    remaining: float
    bid0: float = 0.0  # best bid at decision
    proceeds: float = 0.0  # KuCoin gross USDT
    fills: list = field(default_factory=list)  # (t, price, qty, synthetic)
    t_done: float | None = None
    marked_end: float = 0.0

    def delivered(self, fc: float, deposit_gas: float = DEPOSIT_GAS) -> float:
        return self.proceeds * (1 - fc) - self.cost - deposit_gas


@dataclass
class CycB:
    t0: float
    usd: float  # KuCoin notional paid (before fee)
    base: float  # POP bought on KuCoin
    decided: float  # net of the per-cycle fee (cycle) or its batch share (batch)
    p0a: float = 0.0  # pool price the decision used (own impact included)
    Rb: float = 0.0
    zero_drift: float = 0.0  # delivered had the pool not moved between decision and sale
    t_send: float | None = None
    t_arrive: float | None = None
    batch: int = -1
    proceeds: float = 0.0  # pool USDT for this cycle's share, net of gas share
    fee_pop: float = 0.0
    done: bool = False

    def delivered(self, fc: float) -> float:
        return self.proceeds - self.usd * (1 + fc)


@dataclass
class Sale:
    """A pool sale of POP that left KuCoin (one cycle, or one batch)."""
    t_send: float
    j_land: int
    members: list
    qty: float  # POP withdrawn (before fee)
    fee: float  # POP fee
    Rb: float
    dlog: float  # impact estimate used for decisions while pending
    sold: bool = False


# ---------------------------------------------------------------------------
# the replay
# ---------------------------------------------------------------------------

@dataclass
class SeqParams:
    do_a: bool = True
    do_b: bool = False
    D_a: float = 60.0  # s from decision to KuCoin credit (cycle A)
    D_b: float = 600.0  # s from withdrawal request to the pool sale (cycle B)
    b_mode: str = "cycle"  # "cycle" | "batch" | "nofee"
    batch_usd: float = 500.0
    max_wait: float = 3600.0
    fee_aware: bool = True  # B: decide net of the withdrawal fee (per cycle) or its batch share
    a_policy: str = "market"  # "market" | "patient"
    patient_wait: float = 600.0  # A patient: sell only at >= break-even until this long after credit
    usdt_chain: float = math.inf
    usdt_kucoin: float = math.inf
    usdt_wd_delay: float = 1800.0
    usdt_dep_delay: float = 60.0
    deposit_gas: float = DEPOSIT_GAS
    b_land_blocks: bool = False  # sanity mode: B lands `D_b` blocks later (block file)
    a_min_age: float = 0.0  # A: decide only if the KuCoin best bid has cleared the limit for this long


def _land_index(rows, times, blocks, i, cfg: Config):
    if cfg.kind == "sec":
        return bisect.bisect_left(times, rows[i]["t"] + cfg.latency - cfg.lat_tolerance, lo=i + 1)
    return bisect.bisect_left(blocks, rows[i]["block"] + int(cfg.latency), lo=i + 1)


def run_seq(rows, cfg: Config, rp: RouteParams, sp: SeqParams):
    times = [r["t"] for r in rows]
    blocks = [r.get("block", 0) for r in rows] if cfg.kind == "blk" else None
    mem = BookMemory(relocation=(cfg.memory == "b"), window=cfg.window) if cfg.memory in ("a", "b") else None
    imp = Impact(cfg.half_life) if cfg.impact else None
    stalled = _stalled_blocks() if (cfg.kind == "blk" and cfg.skip_stalled) else set()
    usdt = UsdtBooks(sp.usdt_chain, sp.usdt_kucoin, wd_delay=sp.usdt_wd_delay, dep_delay=sp.usdt_dep_delay)
    t_start, t_end = times[0], times[-1]
    horizon = max(sp.D_a if sp.do_a else 0.0, sp.D_b if sp.do_b else 0.0)
    t_last_dec = t_end - horizon - 5.0

    stats = {"a_candidates": 0, "a_below_floor": 0, "a_no_landing": 0, "a_usdt_blocked": 0,
             "a_synthetic_fills": 0, "a_waited_rows": 0, "a_unsold_end": 0,
             "b_candidates": 0, "b_below_floor": 0, "b_below_wd_min": 0, "b_usdt_blocked": 0,
             "b_no_landing": 0, "b_leftover_pop": 0.0, "b_batches": 0}
    a_open: list[CycA] = []
    a_all: list[CycA] = []
    b_all: list[CycB] = []
    b_acc: list[CycB] = []  # bought, not yet sent (batch mode)
    sales: list[Sale] = []  # sent, not yet sold on the pool
    all_sales: list[Sale] = []
    last_book = None
    last_Rb = None
    gap_since = None  # when the recorded best bid last started clearing the recorded limit

    for i, row in enumerate(rows):
        t = row["t"]
        mid = 0.5 * (row["bid"] + row["ask"])
        if sp.a_min_age > 0:
            lim_rec = row["spot"] * row["bridge"] * (1 + _spread_bps(row, rp, cfg) / 1e4)
            if row["bid"] >= lim_rec:
                gap_since = t if gap_since is None else gap_since
            else:
                gap_since = None
        usdt.settle(t)
        usdt.rebalance(t)
        is_stalled = bool(stalled) and row.get("block") in stalled
        has_book = ("bids" in row) and not is_stalled
        if has_book and mem is not None:
            mem.observe("asks", row["asks"], t)
            mem.observe("bids", row["bids"], t)
        if has_book:
            last_book = row
        if "dex_slip_bps" in row:
            last_Rb = depth_tokens(row, rp.fd)

        # ---------------- B: POP that reached the chain is sold on the pool
        if sales:
            keep = []
            for s in sales:
                if s.j_land <= i:
                    _sell(s, row, t, rp, cfg, imp, usdt)
                else:
                    keep.append(s)
            sales = keep

        # ---------------- decisions
        if has_book and "dex_slip_bps" in row and t <= t_last_dec:
            P0 = row["spot"]
            B0 = row["bridge"]
            Rb = depth_tokens(row, rp.fd)
            adj0 = imp.at(t, include_pending=True) if imp is not None else 0.0
            # B's POP not yet sold on the pool: counted like in-flight swaps
            adj0 += sum(s.dlog for s in sales)
            if b_acc:
                adj0 += impact_sell(sum(c.base for c in b_acc), Rb, rp.fd)
            P0a = P0 * math.exp(adj0)
            ref0 = P0a * B0
            spread = _spread_bps(row, rp, cfg) / 1e4
            lim_bid = ref0 * (1 - spread)
            lim_ask = ref0 * (1 + spread)
            asks = mem.net("asks", row["asks"]) if mem is not None else [(p, s, s) for p, s in row["asks"]]
            bids = mem.net("bids", row["bids"]) if mem is not None else [(p, s, s) for p, s in row["bids"]]
            took = False
            if sp.do_b:  # replay.py checks the bid side first
                t_b, u_b, q_b = _walk_engine(asks, "asks", lim_bid, cfg.cap_usd)
                if t_b:
                    took = True
                    stats["b_candidates"] += 1
                    c = _decide_b(t, t_b, u_b, q_b, P0a, B0, Rb, rp, cfg, sp, mem, usdt, stats, mid)
                    if c is not None:
                        b_all.append(c)
                        if sp.b_mode in ("cycle", "nofee"):
                            if cfg.kind == "blk" and sp.b_land_blocks:
                                j = bisect.bisect_left(blocks, row["block"] + int(sp.D_b), lo=i + 1)
                            else:
                                j = bisect.bisect_left(times, t + sp.D_b - cfg.lat_tolerance, lo=i + 1)
                            fee = POP_WD_FEE if sp.b_mode == "cycle" else 0.0
                            q_net = c.base - fee
                            s = Sale(t_send=t, j_land=j, members=[c], qty=c.base, fee=fee, Rb=Rb,
                                     dlog=impact_sell(q_net, Rb, rp.fd))
                            c.t_send = t
                            if j >= len(rows):
                                stats["b_no_landing"] += 1
                            sales.append(s)
                            all_sales.append(s)
                        else:
                            b_acc.append(c)
            aged = sp.a_min_age <= 0 or (gap_since is not None and t - gap_since >= sp.a_min_age)
            if sp.do_a and not took and aged:
                committed = sum(c.remaining for c in a_open)
                bids_adj = reserve_top(bids, committed)
                t_a, u_a, q_a = _walk_engine(bids_adj, "bids", lim_ask, cfg.cap_usd)
                if t_a:
                    stats["a_candidates"] += 1
                    decided, _ = _pnl_ask(t_a, u_a, q_a, P0a, B0, Rb, rp, cfg.gas)
                    decided -= sp.deposit_gas
                    if decided < cfg.floor:
                        stats["a_below_floor"] += 1
                    else:
                        j = _land_index(rows, times, blocks, i, cfg)
                        if j >= len(rows):
                            stats["a_no_landing"] += 1
                        else:
                            land = rows[j]
                            tl = land["t"]
                            P1a = land["spot"] * math.exp(imp.at(tl, include_pending=False) if imp is not None else 0.0)
                            cost = dex_buy_in(q_a, P1a, Rb, rp.fd) * B0 + cfg.gas
                            if usdt.bal["C"] < cost + sp.deposit_gas:
                                stats["a_usdt_blocked"] += 1
                            else:
                                usdt.bal["C"] -= cost + sp.deposit_gas
                                if imp is not None:
                                    imp.add(tl, impact_buy(q_a, P1a, Rb, rp.fd))
                                c = CycA(t0=t, t_land=tl, t_credit=t + sp.D_a, base=q_a, usd_dec=u_a,
                                         cost=cost, decided=decided, remaining=q_a, bid0=row["bid"])
                                a_open.append(c)
                                a_all.append(c)

        # ---------------- B: batch sending
        if sp.do_b and sp.b_mode == "batch" and b_acc:
            acc_q = sum(c.base for c in b_acc)
            oldest = min(c.t0 for c in b_acc)
            full = acc_q * mid >= sp.batch_usd
            stale = (t - oldest) >= sp.max_wait
            last_call = t >= t_last_dec
            if (full or stale or last_call) and acc_q >= POP_WD_MIN:
                j = bisect.bisect_left(times, t + sp.D_b - cfg.lat_tolerance, lo=i + 1)
                Rb_s = last_Rb
                s = Sale(t_send=t, j_land=j, members=list(b_acc), qty=acc_q, fee=POP_WD_FEE, Rb=Rb_s,
                         dlog=impact_sell(acc_q - POP_WD_FEE, Rb_s, rp.fd))
                for c in b_acc:
                    c.t_send = t
                    c.batch = stats["b_batches"]
                stats["b_batches"] += 1
                if j >= len(rows):
                    stats["b_no_landing"] += 1
                sales.append(s)
                all_sales.append(s)
                b_acc = []

        # ---------------- A: credited POP is sold on KuCoin
        if sp.do_a and a_open:
            credited = [c for c in a_open if c.t_credit <= t + 1e-9 and c.remaining > 1e-12]
            if credited:
                src = None
                if has_book:
                    src, factor, synthetic = row, 1.0, False
                elif last_book is not None and cfg.kind == "blk" and last_book["bids"]:
                    # the block file keeps books only near a recorded condition:
                    # the last book, re-anchored to this block's best bid
                    src = last_book
                    factor = row["bid"] / last_book["bids"][0][0]
                    synthetic = True
                if src is not None:
                    for c in sorted(credited, key=lambda x: x.t_credit):
                        lv = mem.net("bids", src["bids"]) if mem is not None else [(p, s, s) for p, s in src["bids"]]
                        lv_scaled = [(p * factor, a, raw) for p, a, raw in lv]
                        limit_px = None
                        if sp.a_policy == "patient" and t < c.t_credit + sp.patient_wait:
                            limit_px = (c.cost + sp.deposit_gas) / (c.base * (1 - rp.fc))
                        taken, got, left = sell_walk(lv_scaled, c.remaining, limit_px)
                        if taken:
                            if synthetic:
                                stats["a_synthetic_fills"] += 1
                            if mem is not None:
                                mem.consume("bids", [(p / factor, q, raw) for p, q, raw in taken], t)
                            c.proceeds += got
                            usdt.bal["K"] += got * (1 - rp.fc)
                            for p, q, _ in taken:
                                c.fills.append((t, p, q, synthetic))
                            c.remaining = left
                        if c.remaining <= 1e-9:
                            c.remaining = 0.0
                            c.t_done = t
                        else:
                            stats["a_waited_rows"] += 1
                a_open = [c for c in a_open if c.remaining > 1e-12]
        usdt.note()

    # ---------------- end of recording
    last = rows[-1]
    for c in a_open:
        stats["a_unsold_end"] += 1
        c.marked_end = c.remaining
        c.proceeds += c.remaining * last["bid"]
        c.fills.append((last["t"], last["bid"], c.remaining, True))
        c.remaining = 0.0
        c.t_done = last["t"]
    for s in sales:  # landing after the last row: sold at the last pool price
        _sell(s, last, last["t"], rp, cfg, imp, usdt)
    if b_acc:
        # below the withdrawal minimum at the end: sold back on KuCoin at the bid
        q = sum(c.base for c in b_acc)
        stats["b_leftover_pop"] += q
        for c in b_acc:
            c.proceeds = c.base * last["bid"] * (1 - rp.fc)
            c.t_arrive = last["t"]
            c.done = True
    return {"a": a_all, "b": b_all, "sales": all_sales, "stats": stats, "usdt": usdt,
            "t_start": t_start, "t_end": t_end, "t_last_dec": t_last_dec,
            "mem": (mem.stats if mem is not None else {})}


def _decide_b(t, taken, usd, base, P0a, B0, Rb, rp, cfg, sp, mem, usdt, stats, mid):
    decided, _ = _pnl_bid(taken, usd, base, P0a, B0, Rb, rp, cfg.gas)
    if sp.b_mode == "cycle":
        if base < POP_WD_MIN:
            stats["b_below_wd_min"] += 1
            return None
        if sp.fee_aware:
            decided = dex_sell_out(base - POP_WD_FEE, P0a, Rb, rp.fd) * B0 - usd * (1 + rp.fc) - cfg.gas
    elif sp.b_mode == "batch":
        if sp.fee_aware:
            decided -= POP_WD_FEE * mid * usd / sp.batch_usd
    if decided < cfg.floor:
        stats["b_below_floor"] += 1
        return None
    pay = usd * (1 + rp.fc)
    if usdt.bal["K"] < pay:
        stats["b_usdt_blocked"] += 1
        return None
    usdt.bal["K"] -= pay
    if mem is not None:
        mem.consume("asks", taken, t)
    return CycB(t0=t, usd=usd, base=base, decided=decided, p0a=P0a, Rb=Rb)


def _sell(s: Sale, row, t, rp, cfg, imp, usdt):
    q_net = s.qty - s.fee
    P1a = row["spot"] * math.exp(imp.at(t, include_pending=False) if imp is not None else 0.0)
    out = dex_sell_out(q_net, P1a, s.Rb, rp.fd) * row["bridge"]
    net = out - cfg.gas
    for c in s.members:
        share = c.base / s.qty
        c.proceeds = net * share
        c.fee_pop = s.fee * share
        c.t_arrive = t
        c.done = True
        # the same sale (same size, fee, slippage, gas) at the pool price the
        # decision used: what the cycle keeps if the pool does not move
        zd = (dex_sell_out(q_net, c.p0a, s.Rb, rp.fd) * row["bridge"] - cfg.gas) * share
        c.zero_drift = zd - c.usd * (1 + rp.fc)
    s.sold = True
    usdt.bal["C"] += net
    if imp is not None:
        imp.add(t, s.dlog)


# ---------------------------------------------------------------------------
# exposure
# ---------------------------------------------------------------------------

def exposure(rows, intervals, dt_cap: float = 60.0):
    """Time-weighted average and max of POP held, in $ at the KuCoin mid.

    intervals: (t_from, t_to, qty). Row gaps above dt_cap (the recorder's
    outage) are weighted as dt_cap."""
    ev = []
    for a, b, q in intervals:
        if b is None or b <= a or q <= 0:
            continue
        ev.append((a, q))
        ev.append((b, -q))
    ev.sort()
    k = 0
    held = 0.0
    area = 0.0
    wsum = 0.0
    mx = 0.0
    mx_t = None
    prev_t = None
    prev_v = 0.0
    for r in rows:
        t = r["t"]
        while k < len(ev) and ev[k][0] <= t:
            held += ev[k][1]
            k += 1
        v = max(0.0, held) * 0.5 * (r["bid"] + r["ask"])
        if prev_t is not None:
            dt = min(dt_cap, t - prev_t)
            area += prev_v * dt
            wsum += dt
        if v > mx:
            mx, mx_t = v, t
        prev_t, prev_v = t, v
    return {"avg_usd": area / wsum if wsum else 0.0, "max_usd": mx, "max_t": mx_t}


def a_intervals(cycles):
    out = []
    for c in cycles:
        for tf, _, q, _ in c.fills:
            out.append((c.t_land, tf, q))
    return out


def b_intervals(cycles):
    return [(c.t0, c.t_arrive, c.base) for c in cycles if c.t_arrive is not None]
