"""Independent replay of the taker-reality trade model (blind re-derivation).

Implements the model exactly as specified in the verifier's brief; reads only
the compact caches built by parse_cache.py from the raw recordings.

Usage:
  python replay_verify.py <cache.pkl> <cadence: engine|one> [--trades out.jsonl]
"""
import json
import math
import os
import pickle
import sys

GAS_USD = 0.0057          # charged per cycle
GAS_REF_USD = 0.0057      # gas the recorded breakeven is re-based to
CAP_USD = 300.0
MIN_NOTIONAL_USD = 10.0
LATENCY_S = 2.0
LAND_WINDOW_S = 5.0
VANISH_KEEP_S = 300.0
IMPACT_HALFLIFE_S = 2000.0
STILL_S = 6.0
CEX_DELAY_S = 0.0         # sensitivity only: walk the book of the first row >= t + delay instead of the decision row
EPS_QTY = 1e-9


# ---------------------------------------------------------------- pool maths
def reserves_from_row(slip_bps, reference, dex_fee_bps):
    """Constant-product reserves implied by the recorded slippage of a $300 sell."""
    f = dex_fee_bps / 1e4
    s = slip_bps / 1e4
    if s <= 0 or reference <= 0:
        return None, None
    x = CAP_USD / reference            # tokens sold for the slip measurement
    xe = x * (1.0 - f)
    r_base = xe * (1.0 - s) / s
    r_quote = r_base * reference
    return r_quote, r_base


def sell_out(r_quote, r_base, q, f):
    qe = q * (1.0 - f)
    return r_quote * qe / (r_base + qe)


def buy_tokens(r_quote, r_base, x, f):
    xe = x * (1.0 - f)
    return r_base * xe / (r_quote + xe)


def spend_for_tokens(r_quote, r_base, q, f):
    """Inverse of buy_tokens: USD needed so the pool delivers q tokens."""
    return r_quote * q / ((r_base - q) * (1.0 - f))


# ---------------------------------------------------------------- book memory (S)
TRACE = None
MEMORY_MODE = "last"   # "last": spec (last shown size); "ident": size when consumed; "pair": (price,size) identity


class SideMemory:
    def __init__(self, name=""):
        self.name = name
        self.consumed = {}        # price -> qty consumed
        self.vanished = []        # list of [t_vanish, price, last_size, qty]
        self.prev_snap = None     # dict price -> size at the previous poll
        self.prev_pairs = None    # set of (price, size) at the previous poll
        self.ident = {}           # price -> size the tracked order had when consumed/relocated (variants only)

    def observe(self, t, levels):
        snap = {p: s for p, s in levels}
        pairs = set(snap.items())
        # forget vanished entries older than the keep window
        self.vanished = [v for v in self.vanished if t - v[0] <= VANISH_KEEP_S]
        # consumed prices that are no longer shown -> vanished (last size = previous shown size)
        for p in list(self.consumed.keys()):
            if MEMORY_MODE == "last":
                gone = p not in snap
                last = self.prev_snap.get(p) if self.prev_snap else None
            elif MEMORY_MODE == "ident":
                gone = p not in snap
                last = self.ident.get(p)
            else:
                last = self.ident.get(p)
                gone = (p, last) not in pairs
            if gone:
                if last is None:
                    last = 0.0
                self.ident.pop(p, None)
                self.vanished.append([t, p, last, self.consumed.pop(p)])
                if TRACE and TRACE[0] <= t <= TRACE[1]:
                    print(f"TRACE {self.name} t={t:.3f} VANISH price={p} last_size={last} qty={self.vanished[-1][3]}")
        # a newly shown (price,size) with a vanished level's exact size inherits its consumption
        if self.prev_pairs is not None:
            for p, s in levels:
                if (p, s) in self.prev_pairs:
                    continue
                for k in range(len(self.vanished) - 1, -1, -1):
                    last = self.vanished[k][2]
                    if last > 0 and abs(s - last) <= 1e-9 * last:
                        self.consumed[p] = self.consumed.get(p, 0.0) + self.vanished[k][3]
                        self.ident[p] = s
                        if TRACE and TRACE[0] <= t <= TRACE[1]:
                            print(f"TRACE {self.name} t={t:.3f} RELOCATE from={self.vanished[k][1]} (vanished {self.vanished[k][0]:.3f}) to={p} size={s} qty={self.vanished[k][3]}")
                        del self.vanished[k]
                        break
        self.prev_snap = snap
        self.prev_pairs = pairs

    def net(self, levels):
        out = []
        for p, s in levels:
            n = s - self.consumed.get(p, 0.0)
            if n > EPS_QTY:
                out.append((p, n))
        return out

    def consume(self, taken, levels=()):
        shown = dict(levels)
        for p, q in taken:
            self.consumed[p] = self.consumed.get(p, 0.0) + q
            if p in shown:
                self.ident[p] = shown[p]


# ---------------------------------------------------------------- replay
def replay(d, cadence, trades_path=None, debug_times=()):
    T = d["t"]
    n = len(T)
    is_tri = d["strategy"] == "triangular"
    step = 6 if cadence == "engine" else 1
    min_gap = 6.0 if cadence == "engine" else 2.0

    mem_bid = SideMemory("bids")   # KuCoin bids (we sell into them on the ask side)
    mem_ask = SideMemory("asks")   # KuCoin asks (we buy from them on the bid side)
    impacts = []             # (t_i, delta_i)

    def impact_factor(t):
        acc = 0.0
        if IMPACT_HALFLIFE_S <= 0:
            return 1.0
        for ti, di in impacts:
            if ti <= t:
                acc += di * 0.5 ** ((t - ti) / IMPACT_HALFLIFE_S)
        return math.exp(acc)

    trades = []
    last_trade_t = -1e18
    skipped_no_landing = 0
    skipped_small = 0
    cond_hits = 0
    land_idx = 0
    still_idx = 0

    for i in range(0, n, step):
        t = T[i]
        bids = d["bids"][i]
        asks = d["asks"][i]
        mem_bid.observe(t, bids)
        mem_ask.observe(t, asks)
        if t < last_trade_t + min_gap:
            continue
        ref = d["reference"][i]
        if not ref or ref <= 0:
            continue
        gas_rec = d["gas_usd"][i]
        be_adj = d["breakeven_bps"][i] - 1e4 * (gas_rec - GAS_REF_USD) / CAP_USD
        spread = max(20.0, be_adj + 30.0)
        imp = impact_factor(t)
        P = ref * imp
        nb = mem_bid.net(bids)
        na = mem_ask.net(asks)
        if not nb or not na:
            continue
        best_bid = max(p for p, _ in nb)
        best_ask = min(p for p, _ in na)
        lim_buy = P * (1.0 - spread / 1e4)
        lim_sell = P * (1.0 + spread / 1e4)
        if any(abs(t - dt) <= 7.0 for dt in debug_times):
            print(f"DBG i={i} t={t:.3f} ref={ref:.9g} imp_bps={(imp-1)*1e4:.3f} P={P:.9g} spread={spread:.4f} "
                  f"best_ask_net={best_ask:.9g} lim_buy={lim_buy:.9g} best_bid_net={best_bid:.9g} lim_sell={lim_sell:.9g} "
                  f"raw_ask={asks[0]} raw_bid={bids[0]} last_trade_t={last_trade_t:.3f}")
            print(f"     consumed_asks={mem_ask.consumed} vanished_asks={[(round(v[0],3), v[1], v[2], round(v[3],1)) for v in mem_ask.vanished]}")
            print(f"     consumed_bids={mem_bid.consumed} vanished_bids={[(round(v[0],3), v[1], v[2], round(v[3],1)) for v in mem_bid.vanished]}")
            print(f"     impacts={[(round(a,3), round(b*1e4,3)) for a,b in impacts[-4:]]}")
        if best_ask <= lim_buy:
            side = "bid"
        elif best_bid >= lim_sell:
            side = "ask"
        else:
            continue
        cond_hits += 1
        if CEX_DELAY_S > 0:
            k = i
            while k < n and T[k] < t + CEX_DELAY_S:
                k += 1
            if k >= n:
                continue
            nb = mem_bid.net(d["bids"][k])
            na = mem_ask.net(d["asks"][k])

        cex_fee = d["cex_taker_fee_bps"][i] * 0.8 / 1e4
        br = (d["bridge_taker_fee_bps"][i] * 0.8 + 1.0) / 1e4 if is_tri else 0.0
        f = d["dex_fee_bps"][i] / 1e4
        r_quote, r_base0 = reserves_from_row(d["dex_slip_bps"][i], ref, d["dex_fee_bps"][i])
        if r_quote is None:
            continue
        r_base_dec = r_quote / P
        cap = min(CAP_USD, d["max_notional_usd"][i])

        taken = []
        if side == "bid":
            # buy on KuCoin: walk asks at or below the limit, cheapest first
            levels = sorted((p, q) for p, q in na if p <= lim_buy)
            acc = 0.0
            for p, q in levels:
                room = cap - acc
                if room <= 0:
                    break
                take = min(q, room / p)
                if take <= 0:
                    continue
                taken.append((p, take))
                acc += take * p
            notional = acc
            if notional < MIN_NOTIONAL_USD:
                skipped_small += 1
                continue
            qty = sum(q for _, q in taken)
            x_spend = 0.0
        else:
            # sell on KuCoin what the pool buy delivers; walk bids at or above the limit
            levels = sorted(((p, q) for p, q in nb if p >= lim_sell), reverse=True)
            q_cross = sum(q for _, q in levels)
            x_spend = cap
            q_dec = buy_tokens(r_quote, r_base_dec, x_spend, f)
            if q_dec > q_cross:
                q_dec = q_cross
                x_spend = spend_for_tokens(r_quote, r_base_dec, q_dec, f)
            rem = q_dec
            acc = 0.0
            for p, q in levels:
                if rem <= 0:
                    break
                take = min(q, rem)
                taken.append((p, take))
                acc += take * p
                rem -= take
            notional = acc
            if notional < MIN_NOTIONAL_USD:
                skipped_small += 1
                continue
            qty = q_dec

        # landing row: first row with t >= t + latency, must be within the window
        while land_idx < n and T[land_idx] < t + LATENCY_S:
            land_idx += 1
        if land_idx >= n or T[land_idx] > t + LAND_WINDOW_S:
            skipped_no_landing += 1
            continue
        j = land_idx
        t_land = T[j]
        imp_land = impact_factor(t_land)
        P_land = d["spot"][j] * d["bridge"][j] * imp_land
        r_base_land = r_quote / P_land

        if side == "bid":
            out_dec = sell_out(r_quote, r_base_dec, qty, f) * (1.0 - br)
            out_land = sell_out(r_quote, r_base_land, qty, f) * (1.0 - br)
            cost = notional * (1.0 + cex_fee) + GAS_USD
            decided = out_dec - cost
            delivered = out_land - cost
            # own impact from the landed swap (sell qty tokens at P_land)
            out_raw = sell_out(r_quote, r_base_land, qty, f)
            p_after = (r_quote - out_raw) / (r_base_land + qty)
        else:
            proceeds = notional * (1.0 - cex_fee)
            spend = x_spend * (1.0 + br) + GAS_USD
            decided = proceeds - spend
            q_land = buy_tokens(r_quote, r_base_land, x_spend, f)
            delivered = proceeds - spend + (q_land - qty) * P_land
            p_after = (r_quote + x_spend * (1.0 - f)) / (r_base_land - q_land)
        delta = math.log(p_after / P_land)
        impacts.append((t_land, delta))

        # still-6s: size shown at the same price in the first row >= t + 6 s
        while still_idx < n and T[still_idx] < t + STILL_S:
            still_idx += 1
        still = 0.0
        if still_idx < n:
            book6 = d["asks"][still_idx] if side == "bid" else d["bids"][still_idx]
            sz6 = {p: s for p, s in book6}
            for p, q in taken:
                still += p * min(q, sz6.get(p, 0.0))

        (mem_ask if side == "bid" else mem_bid).consume(taken, asks if side == "bid" else bids)
        if TRACE and TRACE[0] <= t <= TRACE[1]:
            print(f"TRACE TRADE t={t:.3f} side={side} taken={taken} notional={notional:.2f}")
        last_trade_t = t
        trades.append({
            "t": t, "i": i, "side": side, "notional": round(notional, 6), "qty": qty,
            "x_spend": x_spend, "decided": decided, "delivered": delivered,
            "consumed": [[p, q] for p, q in taken], "still6": still,
            "p_dec": P, "p_land": P_land, "ref": ref, "impact_bps": (imp - 1) * 1e4,
            "spread_bps": spread, "t_land": t_land, "delta_bps": delta * 1e4,
        })

    dec = sum(x["decided"] for x in trades)
    dlv = sum(x["delivered"] for x in trades)
    notional = sum(x["notional"] for x in trades)
    still = sum(x["still6"] for x in trades)
    summary = {
        "route": d["route"].split("|")[0], "cadence": cadence,
        "trades": len(trades), "wins": sum(1 for x in trades if x["delivered"] > 0),
        "decided_usd": round(dec, 2), "delivered_usd": round(dlv, 2),
        "kept": round(dlv / dec, 3) if dec else None,
        "still_6s_share": round(still / notional, 3) if notional else None,
        "buys": sum(1 for x in trades if x["side"] == "bid"),
        "sells": sum(1 for x in trades if x["side"] == "ask"),
        "notional_usd": round(notional, 2),
        "median_notional": round(sorted(x["notional"] for x in trades)[len(trades) // 2], 2) if trades else None,
        "cond_hits": cond_hits, "skipped_small": skipped_small,
        "skipped_no_landing": skipped_no_landing, "rows": n,
        "hours": round((T[-1] - T[0]) / 3600, 2),
    }
    if trades_path:
        with open(trades_path, "w", encoding="utf-8") as fh:
            for x in trades:
                fh.write(json.dumps(x) + "\n")
    return summary, trades


def main():
    path = sys.argv[1]
    cadence = sys.argv[2]
    trades_path = None
    if "--trades" in sys.argv:
        trades_path = sys.argv[sys.argv.index("--trades") + 1]
    global TRACE, MEMORY_MODE, LATENCY_S, IMPACT_HALFLIFE_S
    global CEX_DELAY_S
    if "--cex-delay" in sys.argv:
        CEX_DELAY_S = float(sys.argv[sys.argv.index("--cex-delay") + 1])
    if "--latency" in sys.argv:
        LATENCY_S = float(sys.argv[sys.argv.index("--latency") + 1])
    if "--halflife" in sys.argv:
        IMPACT_HALFLIFE_S = float(sys.argv[sys.argv.index("--halflife") + 1])
    if "--memory" in sys.argv:
        MEMORY_MODE = sys.argv[sys.argv.index("--memory") + 1]
    if "--trace" in sys.argv:
        TRACE = tuple(float(x) for x in sys.argv[sys.argv.index("--trace") + 1].split(","))
    debug_times = ()
    if "--debug" in sys.argv:
        debug_times = tuple(float(x) for x in sys.argv[sys.argv.index("--debug") + 1].split(","))
    with open(path, "rb") as fh:
        d = pickle.load(fh)
    summary, _ = replay(d, cadence, trades_path, debug_times)
    print(json.dumps(summary))


if __name__ == "__main__":
    main()
