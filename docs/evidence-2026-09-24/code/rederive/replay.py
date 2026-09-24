"""Independent replay of the two recordings (does not import scripts/analyse_*).

Per route: if a bot had traded every time the taker condition held, with the
CEX taker leg at the book levels at decision time and the DEX leg at the
pool price after a latency, at each market's own fees and gas, without
re-eating its own fills -- what would it have decided and delivered?

Variants
  a  book memory keyed by price: a consumed level stays consumed while its
     price is present at <= the (raw) size seen when we took from it.
  b  a + relocation: an order of exactly the consumed level's raw size that
     newly appears at another price within `window` seconds of the consumed
     order disappearing is the same, already-taken order.
  c  b + our own pool impact carried forward, decaying with a half-life.

Economics (all in USD):
  bid side (CEX ask below pool): buy Q tokens on CEX walking asks, pay
      taker fee; sell Q on the pool (CPMM on the depth inferred from the
      row's dex_slip_bps at the $300 nominal), pool fee; triangular routes
      sell the native proceeds on the bridge market at the decision-time
      bridge mid less the bridge taker fee; gas.
  ask side (CEX bid above pool): sell Q on CEX walking bids, taker fee; buy
      Q on the pool; triangular routes buy back the bridge; gas.
  decided   = DEX leg at the decision-time pool price
  delivered = DEX leg at the pool price `latency` later (seconds for the
              1-second file, blocks for the block file)
"""
from __future__ import annotations

import bisect
import math
import os
import pickle
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
CACHE = os.path.join(HERE, "cache")
NOMINAL = 300.0  # the recorders' nominal (0.30 x $1,000); dex_slip_bps is at this size
REL = 1e-9


def load(tag: str, token: str) -> list[dict]:
    with open(os.path.join(CACHE, f"{tag}_{token}.pkl"), "rb") as fh:
        return pickle.load(fh)


def same(a: float, b: float) -> bool:
    return abs(a - b) <= REL * max(abs(a), abs(b))


# ---------------------------------------------------------------------------
# route parameters
# ---------------------------------------------------------------------------

@dataclass
class RouteParams:
    token: str
    strategy: str
    fc: float  # CEX token-market taker fee after KCS discount (fraction)
    fb: float  # bridge-market taker fee after discount (0 for two-point)
    fd: float  # pool fee
    stable: float  # stable conversion cost (fraction), from the breakeven residual
    max_notional: float
    recorded_gas: float


def route_params(rows: list[dict]) -> RouteParams:
    full = next(r for r in rows if "cex_taker_fee_bps" in r)
    kcs = full.get("kcs_discount", 0.0)
    fc = full["cex_taker_fee_bps"] * (1 - kcs) / 1e4
    fb = (full["bridge_taker_fee_bps"] * (1 - kcs) / 1e4) if full["strategy"] == "triangular" else 0.0
    fd = full["dex_fee_bps"] / 1e4
    gas = full["gas_usd"]
    cex_slip = full.get("cex_slip_bps", 0.0) if full["strategy"] == "triangular" else 0.0
    parts = (fc + fb + fd) * 1e4 + full["dex_slip_bps"] + cex_slip + gas / NOMINAL * 1e4
    residual_bps = full["breakeven_bps"] - parts
    # The block recorder does not store cex_slip_bps, so on a triangular
    # route the residual there is the CEX slippage probe, not a cost of its
    # own. Only a two-point residual (or one with cex_slip recorded) can be
    # a stable conversion.
    can_infer = full["strategy"] == "two_point" or "cex_slip_bps" in full
    stable = (max(0.0, round(residual_bps, 2)) / 1e4) if (can_infer and residual_bps > 0.5) else 0.0
    return RouteParams(
        token="",
        strategy=full["strategy"], fc=fc, fb=fb, fd=fd, stable=stable,
        max_notional=full.get("max_notional_usd") or 1000.0, recorded_gas=gas,
    )


def breakeven_check(rows: list[dict], n: int = 2000) -> tuple[float, float]:
    """Max abs residual between the recorded breakeven and its components."""
    worst = 0.0
    seen = 0
    for r in rows:
        if "cex_taker_fee_bps" not in r:
            continue
        kcs = r.get("kcs_discount", 0.0)
        fc = r["cex_taker_fee_bps"] * (1 - kcs)
        fb = r["bridge_taker_fee_bps"] * (1 - kcs) if r["strategy"] == "triangular" else 0.0
        cs = r.get("cex_slip_bps", 0.0) if r["strategy"] == "triangular" else 0.0
        parts = fc + fb + r["dex_fee_bps"] + r["dex_slip_bps"] + cs + r["gas_usd"] / NOMINAL * 1e4
        worst = max(worst, abs(r["breakeven_bps"] - parts))
        seen += 1
        if seen >= n:
            break
    return worst, seen


# ---------------------------------------------------------------------------
# pool arithmetic (constant product on the inferred depth)
# ---------------------------------------------------------------------------

def depth_tokens(row: dict, fd: float) -> float:
    """Base reserve (tokens) implied by dex_slip_bps at the $300 nominal."""
    s = row["dex_slip_bps"] / 1e4
    q = NOMINAL / row["reference"]
    x = q * (1 - fd)
    return x * (1 - s) / s


def dex_sell_out(Q: float, P: float, Rb: float, fd: float) -> float:
    x = Q * (1 - fd)
    return P * Rb * x / (Rb + x)


def dex_buy_in(Q: float, P: float, Rb: float, fd: float) -> float:
    if Q >= Rb:
        return math.inf
    return P * Rb * Q / ((Rb - Q) * (1 - fd))


def impact_sell(Q: float, Rb: float, fd: float) -> float:
    x = Q * (1 - fd)
    return math.log(Rb * Rb / ((Rb + x) * (Rb + Q)))


def impact_buy(Q: float, P: float, Rb: float, fd: float) -> float:
    y = dex_buy_in(Q, P, Rb, fd)
    return math.log((P * Rb + y) / (P * (Rb - Q)))


# ---------------------------------------------------------------------------
# book memory
# ---------------------------------------------------------------------------

@dataclass
class MemEntry:
    s_ref: float  # raw size seen at the price when we first took from it
    q: float  # quantity we have taken from it
    token: "RelocToken | None" = None


@dataclass
class RelocToken:
    size: float  # raw size of the consumed order (its identity)
    q: float  # what we took of it
    price: float | None  # price it is bound to, None while unbound
    t_last: float  # last time it was seen bound
    alive: bool = True


class BookMemory:
    def __init__(self, relocation: bool, window: float = 300.0):
        self.relocation = relocation
        self.window = window
        self.mem: dict[str, dict[float, MemEntry]] = {"asks": {}, "bids": {}}
        self.tokens: dict[str, list[RelocToken]] = {"asks": [], "bids": []}
        self.prev: dict[str, dict[float, float]] = {"asks": {}, "bids": {}}
        self.stats = {"released_absent": 0, "released_grew": 0, "relocated": 0,
                      "reloc_expired": 0}

    def observe(self, side: str, levels, t: float) -> None:
        snap = {p: s for p, s in levels}
        mem = self.mem[side]
        # (a): price-keyed memory survives while the price is present at <= size seen
        for p in list(mem):
            e = mem[p]
            s = snap.get(p)
            if s is None:
                del mem[p]
                self.stats["released_absent"] += 1
                if e.token is not None:
                    e.token.price = None
            elif s > e.s_ref * (1 + REL):
                del mem[p]
                self.stats["released_grew"] += 1
                if e.token is not None:
                    e.token.price = None
            elif e.token is not None:
                e.token.t_last = t
        if self.relocation:
            prev = self.prev[side]
            toks = self.tokens[side]
            for tok in toks:
                if not tok.alive or tok.price is not None:
                    continue
                if t - tok.t_last > self.window:
                    tok.alive = False
                    self.stats["reloc_expired"] += 1
                    continue
                # a newly appeared level of exactly this size, at a price we hold no memory for
                cands = [
                    p for p, s in snap.items()
                    if same(s, tok.size) and p not in mem and not (p in prev and same(prev[p], s))
                ]
                if not cands:
                    continue
                p_new = min(cands) if side == "asks" else max(cands)
                mem[p_new] = MemEntry(s_ref=tok.size, q=tok.q, token=tok)
                tok.price = p_new
                tok.t_last = t
                self.stats["relocated"] += 1
            self.tokens[side] = [tok for tok in toks if tok.alive]
        self.prev[side] = snap

    def net(self, side: str, levels):
        mem = self.mem[side]
        out = []
        for p, s in levels:
            e = mem.get(p)
            avail = s if e is None else max(0.0, s - e.q)
            out.append((p, avail, s))
        return out

    def consume(self, side: str, taken, t: float) -> None:
        mem = self.mem[side]
        for p, q, raw in taken:
            e = mem.get(p)
            if e is None:
                e = MemEntry(s_ref=raw, q=q)
                mem[p] = e
                if self.relocation:
                    tok = RelocToken(size=raw, q=q, price=p, t_last=t)
                    e.token = tok
                    self.tokens[side].append(tok)
            else:
                e.q += q
                if e.token is not None:
                    e.token.q += q


# ---------------------------------------------------------------------------
# own impact
# ---------------------------------------------------------------------------

class Impact:
    def __init__(self, half_life: float):
        self.half_life = half_life
        self.events: list[tuple[float, float]] = []  # (t_land, dlog)

    def at(self, t: float, include_pending: bool) -> float:
        total = 0.0
        keep = []
        for tl, d in self.events:
            if tl <= t:
                age = t - tl
                if self.half_life is None or self.half_life <= 0:
                    r = d  # no recovery
                else:
                    r = d * 0.5 ** (age / self.half_life)
                if abs(r) < 1e-9 and age > 0:
                    continue
                total += r
            elif include_pending:
                total += d
            keep.append((tl, d))
        self.events = keep
        return total

    def add(self, t_land: float, dlog: float) -> None:
        self.events.append((t_land, dlog))


# ---------------------------------------------------------------------------
# the replay
# ---------------------------------------------------------------------------

@dataclass
class Config:
    kind: str  # "sec" or "blk"
    latency: float  # seconds (sec) or blocks (blk)
    memory: str = "a"  # "a" | "b" | "none"
    impact: bool = False
    half_life: float = 30.0
    gas: float = 0.15
    floor: float = 0.10
    min_notional: float = 0.0
    sizing: str = "engine"  # "engine" | "optimal"
    margin_bps: float = 30.0  # engine: spread = breakeven + margin (recomputed with `gas`)
    opt_margin_bps: float = 5.0  # optimal: marginal level must beat the pool by this
    cap_usd: float = NOMINAL
    use_recorded_side: bool = True  # engine: only rows where the recorder saw the condition
    window: float = 300.0
    lat_tolerance: float = 0.05
    depth_usd: float = 0.0  # >0 overrides the depth inferred from dex_slip_bps (base side, USD)
    cex_delay: float = 0.0  # >0: the CEX order executes against the first full book this much later
    skip_stalled: bool = True  # blk: no decision on a book from a stalled KuCoin feed


@dataclass
class Trade:
    t: float
    side: str
    notional: float
    base: float
    levels: int
    decided: float
    delivered: float
    drift_bps: float
    p0: float
    p1: float
    t_land: float
    exhausted10: bool
    fees_usd: float
    gas: float
    impact_bps: float


def _spread_bps(row: dict, rp: RouteParams, cfg: Config) -> float:
    be = row["breakeven_bps"] - (rp.recorded_gas - cfg.gas) / NOMINAL * 1e4
    return max(20.0, min(1000.0, be + cfg.margin_bps))


def _pnl_bid(taken, spent, base, P, B, Rb, rp: RouteParams, gas: float) -> tuple[float, float]:
    out_native = dex_sell_out(base, P, Rb, rp.fd)
    out_usd = out_native * B * (1 - rp.fb) * (1 - rp.stable)
    fees = spent * rp.fc
    return out_usd - spent - fees - gas, fees


def _pnl_ask(taken, got, base, P, B, Rb, rp: RouteParams, gas: float) -> tuple[float, float]:
    in_native = dex_buy_in(base, P, Rb, rp.fd)
    in_usd = in_native * B * (1 + rp.fb) * (1 + rp.stable)
    fees = got * rp.fc
    return got - fees - in_usd - gas, fees


def _walk_engine(net, side: str, limit: float, cap: float):
    taken = []
    usd = 0.0
    base = 0.0
    for p, a, raw in net:
        if side == "asks" and p > limit * (1 + REL):
            break
        if side == "bids" and p < limit * (1 - REL):
            break
        if a <= 0:
            continue
        room = cap - usd
        if room <= 1e-12:
            break
        take_usd = min(a * p, room)
        q = take_usd / p
        taken.append((p, q, raw))
        usd += take_usd
        base += q
    return taken, usd, base


def _walk_optimal(net, side: str, P: float, B: float, Rb: float, rp: RouteParams, m: float, cap: float):
    """Take levels while the marginal unit still beats the pool by m."""
    taken = []
    usd = 0.0
    base = 0.0
    for p, a, raw in net:
        if a <= 0:
            continue
        if side == "asks":
            # marginal pool proceeds per token after selling `base`: P B (1-fb)(1-fd) Rb^2/(Rb+x)^2
            r = p * (1 + rp.fc) * (1 + m) / (P * B * (1 - rp.fb) * (1 - rp.fd) * (1 - rp.stable))
            if r >= 1.0:
                break
            qmax = Rb * (1 / math.sqrt(r) - 1) / (1 - rp.fd)
        else:
            r = P * B * (1 + rp.fb) * (1 + rp.stable) / ((1 - rp.fd) * p * (1 - rp.fc) * (1 - m))
            if r >= 1.0:
                break
            qmax = Rb * (1 - math.sqrt(r))
        room_q = qmax - base
        if room_q <= 0:
            break
        q = min(a, room_q, (cap - usd) / p)
        if q <= 0:
            break
        taken.append((p, q, raw))
        usd += q * p
        base += q
        if q < a or usd >= cap * (1 - 1e-12):
            break
    return taken, usd, base


_STALLED: set | None = None


def _stalled_blocks() -> set:
    """Blocks where even the freshest route's book was >= 2 s old (feed stall);
    produced by stalls.py. All of them fall in 17:15:09-17:15:40 UTC, right
    after the recorder's own 356 s outage."""
    global _STALLED
    if _STALLED is None:
        path = os.path.join(CACHE, "stalled_blocks.pkl")
        with open(path, "rb") as fh:
            _STALLED = pickle.load(fh)
    return _STALLED


def run(rows: list[dict], cfg: Config, rp: RouteParams | None = None):
    rp = rp or route_params(rows)
    times = [r["t"] for r in rows]
    blocks = [r.get("block", 0) for r in rows] if cfg.kind == "blk" else None
    mem = BookMemory(relocation=(cfg.memory == "b"), window=cfg.window) if cfg.memory in ("a", "b") else None
    imp = Impact(cfg.half_life) if cfg.impact else None
    trades: list[Trade] = []
    stats = {"candidates": 0, "no_net_liquidity": 0, "below_min_notional": 0, "below_floor": 0,
             "no_landing": 0, "exhausted10": 0, "stalled_skipped": 0}
    stalled = _stalled_blocks() if (cfg.kind == "blk" and cfg.skip_stalled) else set()
    for i, row in enumerate(rows):
        if "bids" not in row:
            continue
        if stalled and row["block"] in stalled:
            if row["side"]:
                stats["stalled_skipped"] += 1
            continue
        t0 = row["t"]
        if mem is not None:
            mem.observe("asks", row["asks"], t0)
            mem.observe("bids", row["bids"], t0)
        if cfg.sizing == "engine" and cfg.use_recorded_side and not row["side"]:
            continue
        if "dex_slip_bps" not in row:
            continue
        stats["candidates"] += 1
        P0 = row["spot"]
        B0 = row["bridge"]
        Rb = (cfg.depth_usd / row["reference"]) if cfg.depth_usd > 0 else depth_tokens(row, rp.fd)
        adj0 = imp.at(t0, include_pending=True) if imp is not None else 0.0
        P0a = P0 * math.exp(adj0)
        ref0 = P0a * B0
        asks = mem.net("asks", row["asks"]) if mem is not None else [(p, s, s) for p, s in row["asks"]]
        bids = mem.net("bids", row["bids"]) if mem is not None else [(p, s, s) for p, s in row["bids"]]

        side = None
        taken, usd, base = [], 0.0, 0.0
        if cfg.sizing == "engine":
            spread = _spread_bps(row, rp, cfg) / 1e4
            lim_bid = ref0 * (1 - spread)
            lim_ask = ref0 * (1 + spread)
            want = row["side"] if cfg.use_recorded_side else None
            if want in (None, "bid"):
                taken, usd, base = _walk_engine(asks, "asks", lim_bid, cfg.cap_usd)
                if taken:
                    side = "bid"
            if side is None and want in (None, "ask"):
                taken, usd, base = _walk_engine(bids, "bids", lim_ask, cfg.cap_usd)
                if taken:
                    side = "ask"
        else:
            m = cfg.opt_margin_bps / 1e4
            t_b, u_b, q_b = _walk_optimal(asks, "asks", P0a, B0, Rb, rp, m, cfg.cap_usd)
            t_a, u_a, q_a = _walk_optimal(bids, "bids", P0a, B0, Rb, rp, m, cfg.cap_usd)
            best = None
            if t_b:
                d, _ = _pnl_bid(t_b, u_b, q_b, P0a, B0, Rb, rp, cfg.gas)
                best = ("bid", t_b, u_b, q_b, d)
            if t_a:
                d, _ = _pnl_ask(t_a, u_a, q_a, P0a, B0, Rb, rp, cfg.gas)
                if best is None or d > best[4]:
                    best = ("ask", t_a, u_a, q_a, d)
            if best is not None:
                side, taken, usd, base = best[0], best[1], best[2], best[3]
        if side is None:
            stats["no_net_liquidity"] += 1
            continue
        if usd < cfg.min_notional:
            stats["below_min_notional"] += 1
            continue
        if side == "bid":
            decided, fees = _pnl_bid(taken, usd, base, P0a, B0, Rb, rp, cfg.gas)
        else:
            decided, fees = _pnl_ask(taken, usd, base, P0a, B0, Rb, rp, cfg.gas)
        if decided < cfg.floor:
            stats["below_floor"] += 1
            continue
        # CEX execution delay: the same limit order meets a later book
        if cfg.cex_delay > 0:
            k = bisect.bisect_left(times, t0 + cfg.cex_delay - cfg.lat_tolerance, lo=i + 1)
            while k < len(rows) and "bids" not in rows[k]:
                k += 1
            if k >= len(rows):
                stats["no_landing"] += 1
                continue
            later = rows[k]
            lim_px = max(p for p, _, _ in taken) if side == "bid" else min(p for p, _, _ in taken)
            if side == "bid":
                lv = mem.net("asks", later["asks"]) if mem is not None else [(p, s, s) for p, s in later["asks"]]
                taken2, usd2, base2 = _walk_engine(lv, "asks", lim_px, usd)
            else:
                lv = mem.net("bids", later["bids"]) if mem is not None else [(p, s, s) for p, s in later["bids"]]
                taken2, usd2, base2 = _walk_engine(lv, "bids", lim_px, usd)
            stats["cex_delay_kept_usd"] = stats.get("cex_delay_kept_usd", 0.0) + usd2
            stats["cex_delay_decided_usd"] = stats.get("cex_delay_decided_usd", 0.0) + usd
            if not taken2:
                stats["cex_delay_missed"] = stats.get("cex_delay_missed", 0) + 1
                continue
            taken, usd, base = taken2, usd2, base2
        # landing
        if cfg.kind == "sec":
            j = bisect.bisect_left(times, t0 + cfg.latency - cfg.lat_tolerance, lo=i + 1)
        else:
            j = bisect.bisect_left(blocks, row["block"] + int(cfg.latency), lo=i + 1)
        if j >= len(rows):
            stats["no_landing"] += 1
            continue
        land = rows[j]
        tl = land["t"]
        P1 = land["spot"]
        adj1 = 0.0
        if imp is not None:
            adj1 = imp.at(tl, include_pending=False)
        P1a = P1 * math.exp(adj1)
        if side == "bid":
            delivered, _ = _pnl_bid(taken, usd, base, P1a, B0, Rb, rp, cfg.gas)
            dlog = impact_sell(base, Rb, rp.fd)
        else:
            delivered, _ = _pnl_ask(taken, usd, base, P1a, B0, Rb, rp, cfg.gas)
            dlog = impact_buy(base, P1a, Rb, rp.fd)
        raw_side = row["asks"] if side == "bid" else row["bids"]
        exhausted = (
            len(raw_side) >= 10 and bool(taken) and same(taken[-1][0], raw_side[-1][0])
            and usd < cfg.cap_usd * 0.999
        )
        if exhausted:
            stats["exhausted10"] += 1
        trades.append(Trade(
            t=t0, side=side, notional=usd, base=base, levels=len(taken), decided=decided,
            delivered=delivered, drift_bps=(P1 / P0 - 1) * 1e4, p0=P0a, p1=P1a, t_land=tl,
            exhausted10=bool(exhausted), fees_usd=fees, gas=cfg.gas, impact_bps=dlog * 1e4,
        ))
        if mem is not None:
            mem.consume("asks" if side == "bid" else "bids", taken, t0)
        if imp is not None:
            imp.add(tl, dlog)
    if mem is not None:
        stats.update({f"mem_{k}": v for k, v in mem.stats.items()})
    return trades, stats


def summarize(trades: list[Trade]) -> dict:
    n = len(trades)
    dec = sum(t.decided for t in trades)
    dlv = sum(t.delivered for t in trades)
    pos = sum(1 for t in trades if t.delivered > 0)
    vol = sum(t.notional for t in trades)
    return {
        "n": n, "decided": dec, "delivered": dlv, "ratio": (dlv / dec) if dec > 0 else float("nan"),
        "pos": pos, "volume": vol,
        "med_notional": sorted(t.notional for t in trades)[n // 2] if n else 0.0,
        "bid": sum(1 for t in trades if t.side == "bid"), "ask": sum(1 for t in trades if t.side == "ask"),
    }
