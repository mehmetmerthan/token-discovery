"""Independent replay of the 1-second and per-block recordings.

Written from scratch for the 2026-09-25 audit. Imports nothing from scripts/ or
docs/evidence-*/; it reads the raw rows and prices every opportunity itself.

Trade model (per route, per polled row):
  spread   = max(20, breakeven_adj + 30) bps, breakeven_adj = recorded breakeven
             re-priced to the gas actually used (the recorder amortised gas over $300)
  bid side = KuCoin best ask <= P x (1 - spread): buy on KuCoin, sell on the pool
  ask side = KuCoin best bid >= P x (1 + spread): sell on KuCoin, buy on the pool
  P        = the recorded pool price (reference, USD), shifted by our own earlier
             swaps' decaying impact when that variant is on
  CEX leg  = walk the stored 10 levels at or better than the limit, capped at $300
             and the depth ceiling; fee = class fee x (1 - KCS discount)
  DEX leg  = constant product on the depth implied by the recorded dex_slip_bps at
             $300; pool fee on the input; decided at the decision row's pool,
             delivered at the landing row's pool (t + latency, or block + k)
  gas      = one swap per cycle

Book memory: NONE, P (price-keyed), S (moved order recognised by exact size),
T (moved order within 1% of size). Own impact: NONE or exponential decay with
a half-life. See audit2/replay/README.md for every rule and assumption.
"""
from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import pickle
import time
from collections import defaultdict
from dataclasses import dataclass, field

NOMINAL = 300.0
MIN_NOTIONAL = 10.0
MARGIN_BPS = 30.0
MIN_SPREAD_BPS = 20.0
RELOCATION_S = 300.0
BRIDGE_HALF_SPREAD = 1e-4  # 1 bp assumed on BNB-USDT
REAL_GAS = 0.0057


# --------------------------------------------------------------------------- loading


@dataclass
class Row:
    t: float
    block: int
    spot: float
    ref: float
    bridge: float
    bid: float
    ask: float
    be: float          # recorded breakeven_bps
    cex_fee: float     # bps before discount
    bridge_fee: float  # bps before discount
    dex_fee: float     # bps
    dex_slip: float    # bps at $300
    gas: float         # USD recorded
    latency: float
    cap: float
    kcs: float
    seq: int
    side: str
    bids: list
    asks: list
    book_age_ms: float


def load(path: str, cache_dir: str = "audit2/replay/cache") -> dict[str, list[Row]]:
    os.makedirs(cache_dir, exist_ok=True)
    key = os.path.basename(path) + "_" + str(os.path.getsize(path)) + ".pkl"
    cpath = os.path.join(cache_dir, key)
    if os.path.exists(cpath):
        with open(cpath, "rb") as fh:
            return pickle.load(fh)
    routes: dict[str, list[Row]] = defaultdict(list)
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            if not line.strip():
                continue
            r = json.loads(line)
            if "route" not in r or "t" not in r:
                continue
            routes[r["route"]].append(
                Row(
                    t=float(r["t"]),
                    block=int(r.get("block") or 0),
                    spot=float(r["spot"]),
                    ref=float(r["reference"]),
                    bridge=float(r.get("bridge") or 1.0),
                    bid=float(r["bid"]),
                    ask=float(r["ask"]),
                    be=float(r["breakeven_bps"]),
                    cex_fee=float(r.get("cex_taker_fee_bps") or 0.0),
                    bridge_fee=float(r.get("bridge_taker_fee_bps") or 0.0),
                    dex_fee=float(r.get("dex_fee_bps") or 0.0),
                    dex_slip=float(r.get("dex_slip_bps") or 0.0),
                    gas=float(r.get("gas_usd") or 0.0),
                    latency=float(r.get("latency_s") or 2.0),
                    cap=float(r.get("max_notional_usd") or NOMINAL),
                    kcs=float(r.get("kcs_discount") or 0.0),
                    seq=int(r.get("sequence") or 0),
                    side=r.get("side") or "",
                    bids=[[float(p), float(s)] for p, s in (r.get("bids") or [])],
                    asks=[[float(p), float(s)] for p, s in (r.get("asks") or [])],
                    book_age_ms=float(r.get("book_age_ms") or 0.0),
                )
            )
    for rows in routes.values():
        rows.sort(key=lambda x: (x.t, x.block))
    routes = dict(routes)
    with open(cpath, "wb") as fh:
        pickle.dump(routes, fh, protocol=pickle.HIGHEST_PROTOCOL)
    return routes


# --------------------------------------------------------------------------- pool maths


def implied_reserves(row: Row, price_usd: float) -> tuple[float, float]:
    """(R_base, R_quote_usd) of a constant-product pool whose recorded slippage
    for selling $300/ref of base at $300 is row.dex_slip (bps).

    slippage_exact = x_eff / (R_in + x_eff), x_eff = x(1 - f)  =>  R_in = x_eff (1 - s) / s.
    R_quote is held in USD so the depth stays the same when the price moves."""
    s = row.dex_slip / 1e4
    f = row.dex_fee / 1e4
    q = NOMINAL / row.ref
    x_eff = q * (1.0 - f)
    if s <= 0:
        r_base = 1e12  # effectively infinite depth
    else:
        r_base = x_eff * (1.0 - s) / s
    r_quote_usd = r_base * row.ref
    # re-anchor to the price asked for (own impact or landing): keep R_quote
    r_base_at = r_quote_usd / price_usd
    return r_base_at, r_quote_usd


def sell_base_out(r_base: float, r_quote: float, q: float, fee: float) -> float:
    x = q * (1.0 - fee)
    return r_quote * x / (r_base + x)


def buy_base_out(r_base: float, r_quote: float, x_quote: float, fee: float) -> float:
    x = x_quote * (1.0 - fee)
    return r_base * x / (r_quote + x)


def quote_in_for_base(r_base: float, r_quote: float, out: float, fee: float) -> float:
    if out >= r_base:
        return float("inf")
    x = r_quote * out / (r_base - out)
    return x / (1.0 - fee)


# --------------------------------------------------------------------------- book memory


@dataclass
class Vanished:
    qty: float
    size_last: float
    vanished_at: float


@dataclass
class SideMemory:
    taken: dict = field(default_factory=dict)      # price -> qty consumed
    seen: dict = field(default_factory=dict)       # price -> size when consumed
    vanished: list = field(default_factory=list)   # Vanished entries
    prev_sig: set = field(default_factory=set)     # (price,size) of previous polled snapshot
    relocated: int = 0
    hops: int = 0

    def update(self, levels: list, now: float, rule: str) -> list:
        """Apply the memory to a raw snapshot; returns the net levels [price, size]."""
        if rule == "none":
            return [[p, s] for p, s in levels]
        size_at = {}
        for p, s in levels:
            size_at[p] = size_at.get(p, 0.0) + s
        # levels we remembered
        for price in list(self.taken):
            size_now = size_at.get(price)
            qty = self.taken[price]
            if size_now is None:
                if rule in ("S", "T"):
                    self.vanished.append(Vanished(qty, self.seen.get(price, qty), now))
                del self.taken[price]
                self.seen.pop(price, None)
                continue
            if rule == "P" and size_now > self.seen.get(price, qty) * (1.0 + 1e-9):
                del self.taken[price]
                self.seen.pop(price, None)
        # relocation
        if rule in ("S", "T") and self.vanished:
            self.vanished = [v for v in self.vanished if now - v.vanished_at <= RELOCATION_S]
            tol = 1e-9 if rule == "S" else 1e-2
            fresh = [(p, s) for p, s in levels if (p, s) not in self.prev_sig]
            claimed = set()
            remaining = []
            for v in sorted(self.vanished, key=lambda x: -x.vanished_at):
                bound = False
                for p, s in fresh:
                    if p in claimed:
                        continue
                    if math.isclose(s, v.size_last, rel_tol=tol, abs_tol=0.0):
                        claimed.add(p)
                        self.taken[p] = self.taken.get(p, 0.0) + v.qty
                        self.seen[p] = s
                        self.relocated += 1
                        self.hops += 1
                        bound = True
                        break
                if not bound:
                    remaining.append(v)
            self.vanished = remaining
        self.prev_sig = {(p, s) for p, s in levels}
        out = []
        for p, s in levels:
            left = s - self.taken.get(p, 0.0)
            if left > 1e-12:
                out.append([p, left])
        return out

    def record(self, consumed: list, raw_levels: list) -> None:
        size_at = {p: s for p, s in raw_levels}
        for p, q in consumed:
            self.taken[p] = self.taken.get(p, 0.0) + q
            if p not in self.seen and p in size_at:
                self.seen[p] = size_at[p]


# --------------------------------------------------------------------------- walking


def walk_asks(levels: list, budget: float, limit: float):
    """Spend up to budget on asks priced <= limit. Returns (qty, spent, consumed)."""
    spent = qty = 0.0
    consumed = []
    for p, s in levels:
        if p > limit * (1 + 1e-12):
            break
        cap = p * s
        rem = budget - spent
        if rem <= cap:
            take = rem / p
            qty += take
            spent += rem
            consumed.append((p, take))
            break
        qty += s
        spent += cap
        consumed.append((p, s))
    return qty, spent, consumed


def walk_bids(levels: list, quantity: float, limit: float):
    """Sell up to quantity into bids priced >= limit. Returns (filled, received, consumed)."""
    filled = received = 0.0
    consumed = []
    for p, s in levels:
        if p < limit * (1 - 1e-12):
            break
        rem = quantity - filled
        if rem <= s:
            filled += rem
            received += rem * p
            consumed.append((p, rem))
            break
        filled += s
        received += s * p
        consumed.append((p, s))
    return filled, received, consumed


def crossing(levels: list, limit: float, side: str) -> float:
    total = 0.0
    for p, s in levels:
        if (side == "bid" and p > limit * (1 + 1e-12)) or (side == "ask" and p < limit * (1 - 1e-12)):
            break
        total += p * s
    return total


# --------------------------------------------------------------------------- the replay


@dataclass
class Params:
    cadence: str = "engine"      # engine | one
    latency_s: float = 2.0       # for 1-second files
    blocks: int = 0              # for block files: land at block + k (0 = use latency_s in time)
    memory: str = "S"            # none | P | S | T
    half_life: float | None = 2000.0   # None = no own impact; math.inf = no recovery
    gas: float = REAL_GAS
    strict: bool = False
    phase: int = 0
    stale_filter: bool = True    # block file: skip decisions with book_age_ms > 2000
    cap: float = NOMINAL

    def key(self) -> dict:
        hl = None if self.half_life is None else ("inf" if math.isinf(self.half_life) else self.half_life)
        return {
            "cadence": self.cadence, "latency_s": self.latency_s, "blocks": self.blocks,
            "memory": self.memory, "impact": hl, "gas": self.gas, "strict": self.strict,
            "phase": self.phase, "stale_filter": self.stale_filter, "cap": self.cap,
        }


def _first_at_or_after(times: list, rows: list, t: float, tolerance: float = 3.0):
    i = bisect.bisect_left(times, t)
    if i >= len(rows) or rows[i].t - t > tolerance:
        return None
    return rows[i]


def _first_block_at_or_after(blocks: list, rows: list, b: int, tolerance: int = 20):
    i = bisect.bisect_left(blocks, b)
    if i >= len(rows) or rows[i].block - b > tolerance:
        return None
    return rows[i]


def replay_route(rows: list[Row], prm: Params, triangular: bool) -> tuple[dict, list]:
    times = [r.t for r in rows]
    blocks = [r.block for r in rows] if rows and rows[0].block else None
    is_block_file = blocks is not None and prm.blocks > 0
    mem = {"asks": SideMemory(), "bids": SideMemory()}
    impacts: list[tuple[float, float]] = []  # (t, ln shift)
    trades = []
    last_trade_t = -1e18
    next_poll_t = None

    def impact_factor(t: float) -> float:
        if prm.half_life is None or not impacts:
            return 1.0
        total = 0.0
        for ti, d in impacts:
            if math.isinf(prm.half_life):
                total += d
            else:
                total += d * 0.5 ** ((t - ti) / prm.half_life)
        return math.exp(total)

    n = len(rows)
    idx = prm.phase if prm.cadence == "engine" and not is_block_file else 0
    step = 6 if (prm.cadence == "engine" and not is_block_file) else 1
    for i in range(idx, n, step):
        row = rows[i]
        if is_block_file:
            # poll on a clock: engine every 6 s, one every 1 s; only rows with a book can decide
            interval = 6.0 if prm.cadence == "engine" else 1.0
            if next_poll_t is None:
                next_poll_t = row.t + (prm.phase if prm.cadence == "engine" else 0)
            if row.t < next_poll_t:
                continue
            next_poll_t = row.t + interval
        if not row.bids or not row.asks:
            continue
        min_gap = 6.0 if prm.cadence == "engine" else prm.latency_s
        if row.t - last_trade_t < min_gap:
            continue
        if is_block_file and prm.stale_filter and row.book_age_ms > 2000:
            continue
        # memory sees every polled snapshot
        asks = mem["asks"].update(row.asks, row.t, prm.memory)
        bids = mem["bids"].update(row.bids, row.t, prm.memory)
        be_adj = row.be - 1e4 * (row.gas - prm.gas) / NOMINAL
        spread = max(MIN_SPREAD_BPS, be_adj + MARGIN_BPS) / 1e4
        fac = impact_factor(row.t)
        p_dec = row.ref * fac
        bid_limit = p_dec * (1.0 - spread)
        ask_limit = p_dec * (1.0 + spread)
        if asks and asks[0][0] <= bid_limit:
            side = "bid"
        elif bids and bids[0][0] >= ask_limit:
            side = "ask"
        else:
            continue
        # landing row
        if is_block_file:
            later = _first_block_at_or_after(blocks, rows, row.block + prm.blocks)
        else:
            later = _first_at_or_after(times, rows, row.t + prm.latency_s)
        if later is None:
            continue
        p_land = later.spot * later.bridge * impact_factor(later.t)
        bridge_dec = row.bridge if triangular else 1.0
        bridge_land = later.bridge if triangular else 1.0
        cex_fee = row.cex_fee * (1.0 - row.kcs) / 1e4
        br_fee = (row.bridge_fee * (1.0 - row.kcs) / 1e4 + BRIDGE_HALF_SPREAD) if triangular else 0.0
        f = row.dex_fee / 1e4
        cap = min(prm.cap, row.cap if row.cap > 0 else prm.cap)
        r_base, r_quote = implied_reserves(row, p_dec)
        r_base_l, r_quote_l = implied_reserves(row, p_land)

        if side == "bid":
            notional = min(cap, crossing(asks, bid_limit, "bid"))
            if notional < MIN_NOTIONAL:
                continue
            qty, spent, consumed = walk_asks(asks, notional, bid_limit)
            if qty <= 0:
                continue
            if prm.strict:
                nxt = _first_at_or_after(times, rows, row.t + 1.0)
                if nxt is None:
                    continue
                size_next = {}
                for p, s in nxt.asks:
                    size_next[p] = size_next.get(p, 0.0) + s
                consumed = [(p, min(q, size_next.get(p, 0.0))) for p, q in consumed]
                consumed = [(p, q) for p, q in consumed if q > 0]
                qty = sum(q for _, q in consumed)
                spent = sum(p * q for p, q in consumed)
                if spent < MIN_NOTIONAL:
                    continue
            fee_usd = spent * cex_fee
            out_dec = sell_base_out(r_base, r_quote, qty, f)   # USD (quote held in USD)
            out_land = sell_base_out(r_base_l, r_quote_l, qty, f)
            # triangular: the quote is BNB; USD depth was built from the USD reference, so the
            # USD proceeds already embed the bridge; charge the bridge sale fee on them.
            dec = out_dec * (1.0 - br_fee) - spent - fee_usd - prm.gas
            land = out_land * (1.0 - br_fee) - spent - fee_usd - prm.gas
            # own impact: selling qty into the pool
            x = qty * (1.0 - f)
            new_price = (r_quote - r_quote * x / (r_base + x)) / (r_base + qty)
            shift = math.log(new_price / p_dec)
            book_side = "asks"
            raw = row.asks
            kucoin_notional = spent
            token_qty = qty
        else:
            notional = min(cap, crossing(bids, ask_limit, "ask"))
            if notional < MIN_NOTIONAL:
                continue
            x_usd = notional
            tokens_dec = buy_base_out(r_base, r_quote, x_usd, f)
            filled, received, consumed = walk_bids(bids, tokens_dec, ask_limit)
            if filled < tokens_dec * (1 - 1e-9):
                # bids inside the limit hold fewer tokens: shrink the pool leg to what sells
                tokens_dec = filled
                x_usd = quote_in_for_base(r_base, r_quote, tokens_dec, f)
                if not math.isfinite(x_usd) or x_usd < MIN_NOTIONAL:
                    continue
            if prm.strict:
                nxt = _first_at_or_after(times, rows, row.t + 1.0)
                if nxt is None:
                    continue
                size_next = {}
                for p, s in nxt.bids:
                    size_next[p] = size_next.get(p, 0.0) + s
                consumed = [(p, min(q, size_next.get(p, 0.0))) for p, q in consumed]
                consumed = [(p, q) for p, q in consumed if q > 0]
                filled = sum(q for _, q in consumed)
                received = sum(p * q for p, q in consumed)
                if received < MIN_NOTIONAL:
                    continue
                tokens_dec = filled
                x_usd = quote_in_for_base(r_base, r_quote, tokens_dec, f)
                if not math.isfinite(x_usd):
                    continue
            fee_usd = received * cex_fee
            tokens_land = buy_base_out(r_base_l, r_quote_l, x_usd, f)
            shortfall = (tokens_dec - tokens_land) * p_land   # bought back at the landing price
            dec = received - fee_usd - x_usd * (1.0 + br_fee) - prm.gas
            land = received - fee_usd - x_usd * (1.0 + br_fee) - shortfall - prm.gas
            x = x_usd * (1.0 - f)
            new_price = (r_quote + x) / (r_base - tokens_dec)
            shift = math.log(new_price / p_dec)
            book_side = "bids"
            raw = row.bids
            kucoin_notional = received
            token_qty = tokens_dec
        # still there 6 s later?
        later6 = _first_at_or_after(times, rows, row.t + 6.0)
        still = 0.0
        taken_notional = sum(p * q for p, q in consumed)
        if later6 is not None:
            size6 = {}
            for p, s in (later6.asks if book_side == "asks" else later6.bids):
                size6[p] = size6.get(p, 0.0) + s
            still = sum(p * min(q, size6.get(p, 0.0)) for p, q in consumed)
        mem[book_side].record(consumed, raw)
        if prm.half_life is not None:
            impacts.append((row.t, shift))
        trades.append({
            "t": row.t, "block": row.block, "side": side, "notional": kucoin_notional,
            "qty": token_qty, "decided": dec, "delivered": land, "consumed": consumed,
            "taken_notional": taken_notional, "still6": still, "p_dec": p_dec, "p_land": p_land,
            "ref": row.ref, "impact_bps": (fac - 1.0) * 1e4, "edge_bps": max((row.bid / row.ref - 1) * 1e4, (1 - row.ask / row.ref) * 1e4),
            "spread_bps": spread * 1e4, "mid": 0.5 * (row.bid + row.ask),
        })
        last_trade_t = row.t
    return summarize(rows, trades), trades


def summarize(rows: list[Row], trades: list) -> dict:
    hours = (rows[-1].t - rows[0].t) / 3600.0 if len(rows) > 1 else 0.0
    dec = sum(t["decided"] for t in trades)
    land = sum(t["delivered"] for t in trades)
    taken = sum(t["taken_notional"] for t in trades)
    still = sum(t["still6"] for t in trades)
    wins = sum(1 for t in trades if t["delivered"] > 0)
    buys = [t for t in trades if t["side"] == "bid"]
    sells = [t for t in trades if t["side"] == "ask"]
    gate = (wins > 0 and len(trades) >= 10 and land > 0 and dec > 0 and land >= 0.5 * dec
            and taken > 0 and still / taken >= 0.30)
    per_hour = defaultdict(float)
    for t in trades:
        per_hour[time.strftime("%H", time.gmtime(t["t"]))] += t["delivered"]
    return {
        "trades": len(trades), "wins": wins, "notional_usd": round(sum(t["notional"] for t in trades), 2),
        "decided_usd": round(dec, 2), "delivered_usd": round(land, 2),
        "kept": round(land / dec, 3) if dec else None,
        "still_6s_share": round(still / taken, 3) if taken else None,
        "buys": len(buys), "sells": len(sells),
        "notional_buy_usd": round(sum(t["notional"] for t in buys), 2),
        "notional_sell_usd": round(sum(t["notional"] for t in sells), 2),
        "gate": "PASS" if gate else "FAIL", "hours": round(hours, 2),
        "per_hour_usd": {h: round(v, 2) for h, v in sorted(per_hour.items())},
        "median_notional": round(sorted(t["notional"] for t in trades)[len(trades) // 2], 2) if trades else None,
    }


# --------------------------------------------------------------------------- inventory


def inventory_run(trades: list, B: float, withdraw_fee_token: float, withdraw_min_token: float,
                  usdt_fee: float = 1.0, usdt_min: float = 10.0, deposit_gas: float = 0.006,
                  withdraw_delay: float = 900.0, deposit_delay: float = 600.0,
                  mids: list | None = None) -> dict:
    """Four buckets of B (USD at start). A bid trade spends USDT@KuCoin and token@chain."""
    if not trades:
        return {"trades": 0}
    mid0 = trades[0]["mid"]
    bk = {"usdt_k": B, "tok_k": B / mid0, "usdt_c": B, "tok_c": B / mid0}
    pending: list[tuple[float, str, float]] = []  # (arrive_t, bucket, amount)
    n = 0
    delivered = 0.0
    transfers = 0
    cost = 0.0
    mtm = []
    for tr in trades:
        t = tr["t"]
        for p in [p for p in pending if p[0] <= t]:
            bk[p[1]] += p[2]
            pending.remove(p)
        mid = tr["mid"]
        if tr["side"] == "bid":
            need_usdt, need_tok = tr["notional"], tr["qty"]
            if bk["usdt_k"] >= need_usdt and bk["tok_c"] >= need_tok:
                bk["usdt_k"] -= need_usdt
                bk["tok_k"] += tr["qty"]
                bk["tok_c"] -= need_tok
                bk["usdt_c"] += need_usdt + tr["delivered"]  # profit realised in USDT on chain
                n += 1
                delivered += tr["delivered"]
        else:
            need_tok, need_usdt = tr["qty"], tr["notional"] - tr["delivered"]
            if bk["tok_k"] >= need_tok and bk["usdt_c"] >= max(need_usdt, 0.0):
                bk["tok_k"] -= need_tok
                bk["usdt_k"] += tr["notional"]
                bk["usdt_c"] -= need_usdt
                bk["tok_c"] += tr["qty"]
                n += 1
                delivered += tr["delivered"]
        # refills: a spending bucket below 25% of B is topped up from the venue where the asset sits
        in_flight = {b: sum(a for (_, bb, a) in pending if bb == b) for b in bk}
        if bk["usdt_k"] + in_flight["usdt_k"] < 0.25 * B and bk["usdt_c"] > usdt_min:
            amt = min(B - bk["usdt_k"], bk["usdt_c"])
            if amt >= usdt_min:
                bk["usdt_c"] -= amt
                pending.append((t + deposit_delay, "usdt_k", amt))
                transfers += 1
                cost += deposit_gas
        if bk["tok_c"] + in_flight["tok_c"] < 0.25 * B / mid and bk["tok_k"] * mid > 1.0:
            amt = min(B / mid - bk["tok_c"], bk["tok_k"])
            if amt >= withdraw_min_token and amt > withdraw_fee_token:
                bk["tok_k"] -= amt
                pending.append((t + withdraw_delay, "tok_c", amt - withdraw_fee_token))
                transfers += 1
                cost += withdraw_fee_token * mid
        if bk["tok_k"] + in_flight["tok_k"] < 0.25 * B / mid and bk["tok_c"] * mid > 1.0:
            amt = min(B / mid - bk["tok_k"], bk["tok_c"])
            if amt * mid >= 1.0:
                bk["tok_c"] -= amt
                pending.append((t + deposit_delay, "tok_k", amt))
                transfers += 1
                cost += deposit_gas
        if bk["usdt_c"] + in_flight["usdt_c"] < 0.25 * B and bk["usdt_k"] > usdt_min:
            amt = min(B - bk["usdt_c"], bk["usdt_k"])
            if amt >= usdt_min:
                bk["usdt_k"] -= amt
                pending.append((t + withdraw_delay, "usdt_c", amt - usdt_fee))
                transfers += 1
                cost += usdt_fee
        in_flight = {b: sum(a for (_, bb, a) in pending if bb == b) for b in bk}
        tok_total = bk["tok_k"] + bk["tok_c"] + in_flight["tok_k"] + in_flight["tok_c"]
        mtm.append(tok_total * mid - 2 * B)
    return {
        "B": B, "trades": n, "delivered_usd": round(delivered, 2), "transfers": transfers,
        "transfer_cost_usd": round(cost, 2), "net_usd": round(delivered - cost, 2),
        "mtm_end_usd": round(mtm[-1], 2) if mtm else 0.0,
        "mtm_low_usd": round(min(mtm), 2) if mtm else 0.0, "mtm_high_usd": round(max(mtm), 2) if mtm else 0.0,
    }


# --------------------------------------------------------------------------- driver


def route_label(route: str) -> tuple[str, bool]:
    token = route.split("|")[0]
    return token, "triangular" in route


STANDARD = [
    dict(cadence="engine", memory="none", half_life=None),
    dict(cadence="engine", memory="P", half_life=None),
    dict(cadence="engine", memory="S", half_life=None),
    dict(cadence="engine", memory="S", half_life=2000.0),
    dict(cadence="engine", memory="T", half_life=2000.0),
    dict(cadence="engine", memory="S", half_life=300.0),
    dict(cadence="engine", memory="S", half_life=math.inf),
    dict(cadence="engine", memory="S", half_life=2000.0, strict=True),
    dict(cadence="engine", memory="P", half_life=None, gas=0.15),
    dict(cadence="one", memory="none", half_life=None),
    dict(cadence="one", memory="P", half_life=None),
    dict(cadence="one", memory="S", half_life=None),
    dict(cadence="one", memory="S", half_life=2000.0),
    dict(cadence="one", memory="T", half_life=2000.0),
    dict(cadence="one", memory="S", half_life=2000.0, strict=True),
]


def run_file(path: str, out: str, blocks_mode: bool, phases: bool, latencies: bool, inventory: dict | None,
             cells: list[dict] | None = None, trade_dir: str | None = None) -> list:
    routes = load(path)
    results = []
    key_trades = {}
    grid = cells or STANDARD
    for route, rows in routes.items():
        token, tri = route_label(route)
        for base in grid:
            variants = [dict(base)]
            if blocks_mode:
                variants = [dict(base, blocks=1)]
                if base.get("memory") == "S" and base.get("half_life") == 2000.0 and not base.get("strict") and base["cadence"] == "engine":
                    variants += [dict(base, blocks=2), dict(base, blocks=5), dict(base, blocks=1, stale_filter=False)]
            for v in variants:
                prm = Params(**v)
                summary, trades = replay_route(rows, prm, tri)
                cell = {"file": os.path.basename(path), "route": token, **prm.key(), **summary}
                results.append(cell)
                if v.get("memory") == "S" and v.get("half_life") == 2000.0 and not v.get("strict"):
                    key_trades[(token, v["cadence"], v.get("blocks", 0), v.get("stale_filter", True))] = trades
        # phase and latency sweeps on the key cell
        key = dict(cadence="engine", memory="S", half_life=2000.0)
        if blocks_mode:
            key["blocks"] = 1
        if phases:
            for ph in range(1, 6):
                prm = Params(**dict(key, phase=ph))
                summary, _ = replay_route(rows, prm, tri)
                results.append({"file": os.path.basename(path), "route": token, **prm.key(), **summary})
        if latencies and not blocks_mode:
            for lat in (1.0, 4.0, 6.0):
                prm = Params(**dict(key, latency_s=lat))
                summary, _ = replay_route(rows, prm, tri)
                results.append({"file": os.path.basename(path), "route": token, **prm.key(), **summary})
        if inventory and token in inventory:
            fee_tok, min_tok = inventory[token]
            for (tk, cad, blk, stale), trades in key_trades.items():
                if tk != token or not stale:
                    continue
                if blocks_mode and blk != 1:
                    continue
                for B in (500.0, 1000.0, 2000.0):
                    inv = inventory_run(trades, B, fee_tok, min_tok)
                    hours = (rows[-1].t - rows[0].t) / 3600.0
                    inv.update({"file": os.path.basename(path), "route": token, "cadence": cad, "blocks": blk,
                                "kind": "inventory", "hours": round(hours, 2),
                                "per_day_projection_usd": round(inv.get("net_usd", 0.0) / hours * 24, 2) if hours else None})
                    results.append(inv)
        if trade_dir:
            os.makedirs(trade_dir, exist_ok=True)
            for (tk, cad, blk, stale), trades in key_trades.items():
                if tk != token:
                    continue
                fn = os.path.join(trade_dir, f"{os.path.basename(path)}_{tk}_{cad}_b{blk}_{'stale' if stale else 'nostale'}.jsonl")
                with open(fn, "w", encoding="utf-8") as fh:
                    for tr in trades:
                        fh.write(json.dumps(tr) + "\n")
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(results, fh, indent=1)
    return results


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--blocks", action="store_true", help="the file is a per-block recording")
    ap.add_argument("--phases", action="store_true")
    ap.add_argument("--latencies", action="store_true")
    ap.add_argument("--inventory", default="", help="TOKEN:withdraw_fee:withdraw_min,...")
    ap.add_argument("--trades", default="", help="directory for the key cell's trade logs")
    args = ap.parse_args()
    inv = None
    if args.inventory:
        inv = {}
        for item in args.inventory.split(","):
            tk, fee, mn = item.split(":")
            inv[tk] = (float(fee), float(mn))
    t0 = time.time()
    res = run_file(args.file, args.out, args.blocks, args.phases, args.latencies, inv, trade_dir=args.trades or None)
    print(f"{len(res)} cells in {time.time() - t0:.0f}s -> {args.out}")
    for c in res:
        if c.get("kind") == "inventory":
            print(f"INV {c['route']:8} {c['cadence']:6} B={c['B']:.0f} trades={c['trades']} delivered={c['delivered_usd']} "
                  f"transfers={c['transfers']} (${c['transfer_cost_usd']}) net={c['net_usd']} /day={c['per_day_projection_usd']} "
                  f"mtm end/low/high={c['mtm_end_usd']}/{c['mtm_low_usd']}/{c['mtm_high_usd']}")
        else:
            print(f"{c['route']:8} {c['cadence']:6} lat={c['latency_s']} b={c['blocks']} mem={c['memory']:4} imp={str(c['impact']):6} gas={c['gas']} "
                  f"strict={int(c['strict'])} ph={c['phase']} stale={int(c['stale_filter'])} | n={c['trades']:4} wins={c['wins']:4} "
                  f"dec={c['decided_usd']:8.2f} del={c['delivered_usd']:8.2f} kept={c['kept']} still6={c['still_6s_share']} "
                  f"buy/sell={c['buys']}/{c['sells']} {c['gate']}")


if __name__ == "__main__":
    main()
