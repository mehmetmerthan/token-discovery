"""Pen-and-paper recompute of three of the audit's trades from the raw rows.

Each check takes the audit's own decision price P and landing price P_land as
given (they depend on the whole prior trade path through the own-impact
factor) and re-derives every other number from the raw row with explicit
arithmetic: spread, limit, book walk, fees, pool reserves, pool output,
decided and delivered profit.
"""
import json
import pickle

AUD = "../replay/trades/"


def load_cache(name):
    with open("cache/" + name, "rb") as fh:
        return pickle.load(fh)


def row_at(d, t):
    for i, tt in enumerate(d["t"]):
        if abs(tt - t) < 1e-6:
            return i
    raise KeyError(t)


def land_row(d, t, lat=2.0):
    for i, tt in enumerate(d["t"]):
        if tt >= t + lat:
            return i


def audit_trade(path, t):
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            x = json.loads(line)
            if abs(x["t"] - t) < 1e-6:
                return x


def reserves(slip_bps, ref, fee_bps):
    f = fee_bps / 1e4
    s = slip_bps / 1e4
    x = 300.0 / ref
    xe = x * (1 - f)
    r_base = xe * (1 - s) / s
    return r_base * ref, r_base, f


def spread_of(d, i):
    be_adj = d["breakeven_bps"][i] - 1e4 * (d["gas_usd"][i] - 0.0057) / 300.0
    return max(20.0, be_adj + 30.0)


def check_pop_day2():
    print("=" * 78)
    print("CHECK 1: POP day2, 1-second cadence, audit trade t=1790244394.191 (audit-only)")
    d = load_cache("taker_reality_pop_day2.jsonl_POP.pkl")
    t = 1790244394.191
    a = audit_trade(AUD + "taker_reality_pop_day2.jsonl_POP_one_b0_stale.jsonl", t)
    i = row_at(d, t)
    ref = d["reference"][i]
    spread = spread_of(d, i)
    print(f"row i={i}: reference={ref:.9g} spot={d['spot'][i]:.9g} slip={d['dex_slip_bps'][i]} dexfee={d['dex_fee_bps'][i]} "
          f"cexfee={d['cex_taker_fee_bps'][i]} be={d['breakeven_bps'][i]} gas={d['gas_usd'][i]}")
    print(f"spread = max(20, {d['breakeven_bps'][i]} - 1e4*({d['gas_usd'][i]}-0.0057)/300 + 30) = {spread:.4f}  (audit {a['spread_bps']:.4f})")
    P = a["p_dec"]
    print(f"P_dec (audit) = {P:.10g} = ref * (1 {a['impact_bps']:+.4f} bps)  -> ref*(1+imp) = {ref * (1 + a['impact_bps'] / 1e4):.10g}")
    lim = P * (1 - spread / 1e4)
    print(f"limit for buying on KuCoin = P*(1-spread) = {lim:.10g}; raw asks = {d['asks'][i][:3]}")
    inside = [(p, s) for p, s in d["asks"][i] if p <= lim]
    print(f"asks at or below the limit: {inside}")
    q = 8866.0
    notional = 0.001851 * q
    fee = 30 * 0.8 / 1e4
    cost = notional * (1 + fee) + 0.0057
    print(f"notional = 0.001851*8866 = {notional:.6f}; fee 30*0.8 = 24 bps -> {notional * fee:.6f}; gas 0.0057; cost = {cost:.6f}")
    r_quote, r_base, f = reserves(d["dex_slip_bps"][i], ref, d["dex_fee_bps"][i])
    print(f"reserves from slip: x=300/ref={300 / ref:.2f} tokens, x_eff=x*(1-f), s={d['dex_slip_bps'][i]}bps -> R_base={r_base:.2f} tokens, R_quote=${r_quote:.4f}")
    rb = r_quote / P
    out_dec = r_quote * q * (1 - f) / (rb + q * (1 - f))
    print(f"at P_dec: R_base=R_quote/P={rb:.2f}; sell 8866 -> out = R_quote*q(1-f)/(R_base+q(1-f)) = ${out_dec:.6f}")
    print(f"decided = {out_dec:.6f} - {cost:.6f} = {out_dec - cost:.6f}   (audit {a['decided']:.6f})")
    j = land_row(d, t)
    print(f"landing row j={j} t={d['t'][j]:.3f} (first row >= t+2.0): spot={d['spot'][j]:.10g}; audit P_land={a['p_land']:.10g} "
          f"= spot*(1{(a['p_land'] / d['spot'][j] - 1) * 1e4:+.4f} bps)")
    rbl = r_quote / a["p_land"]
    out_land = r_quote * q * (1 - f) / (rbl + q * (1 - f))
    print(f"delivered = {out_land:.6f} - {cost:.6f} = {out_land - cost:.6f}   (audit {a['delivered']:.6f})")
    print("-- why my replay does not have this trade (book memory):")
    prev = None
    for k, tt in enumerate(d["t"]):
        if 1790244070 <= tt <= 1790244400:
            sz = dict(d["asks"][k]).get(0.001842)
            hits = [(p, s) for p, s in d["asks"][k] if s in (8866.0, 8947.0)]
            key = (sz, tuple(hits))
            if key != prev:
                print(f"   t={tt:.3f} shown size at 0.001842={sz}; ask levels of size 8947 or 8866: {hits}")
                prev = key
    print("   the level taken at t=...072/076 (8947 @ 0.001842) showed 8866 from t=...198 (same price), vanished at t=...292")
    print("   with last shown size 8866, and a level of size 8866 appeared at 0.001866 at t=...358 (66 s < 300 s).")
    print("   spec: 'a level NEWLY appears ... with exactly the vanished level's last size' -> the consumption moves with it;")
    print("   the audit keys the vanished level by the size it had when consumed (8947), so it re-eats the same walker.")


def check_mubarak():
    print("=" * 78)
    print("CHECK 2: MUBARAK final, 1-second cadence, audit trade t=1790139668.418 (triangular, bid side)")
    d = load_cache("taker_reality_final.jsonl_MUBARAK.pkl")
    t = 1790139668.418
    a = audit_trade(AUD + "taker_reality_final.jsonl_MUBARAK_one_b0_stale.jsonl", t)
    i = row_at(d, t)
    ref = d["reference"][i]
    spread = spread_of(d, i)
    print(f"row i={i}: reference={ref:.9g} = spot {d['spot'][i]:.9g} * bridge {d['bridge'][i]:.4f}; slip={d['dex_slip_bps'][i]} dexfee={d['dex_fee_bps'][i]} "
          f"cexfee={d['cex_taker_fee_bps'][i]} brfee={d['bridge_taker_fee_bps'][i]} be={d['breakeven_bps'][i]} gas={d['gas_usd'][i]}")
    print(f"spread = max(20, {d['breakeven_bps'][i]} - 1e4*({d['gas_usd'][i]}-0.0057)/300 + 30) = {spread:.4f}  (audit {a['spread_bps']:.4f})")
    P = a["p_dec"]
    lim = P * (1 - spread / 1e4)
    print(f"P_dec (audit) = {P:.10g}; limit = P*(1-spread) = {lim:.10g}; raw asks = {d['asks'][i]}")
    inside = [(p, s) for p, s in d["asks"][i] if p <= lim]
    print(f"asks at or below the limit: {inside}; their notional = ${sum(p * s for p, s in inside):.4f} (cap 300)")
    cons = a["consumed"]
    notional = sum(p * q for p, q in cons)
    q = sum(q for _, q in cons)
    print(f"audit consumed {cons}: qty={q:.1f} notional=${notional:.6f} (audit {a['notional']:.6f})")
    fee = 10 * 0.8 / 1e4
    br = (10 * 0.8 + 1) / 1e4
    cost = notional * (1 + fee) + 0.0057
    print(f"KuCoin fee 10*0.8 = 8 bps -> {notional * fee:.6f}; gas 0.0057; cost = {cost:.6f}")
    r_quote, r_base, f = reserves(d["dex_slip_bps"][i], ref, d["dex_fee_bps"][i])
    rb = r_quote / P
    out_dec = r_quote * q * (1 - f) / (rb + q * (1 - f))
    print(f"reserves: R_quote=${r_quote:.2f}; at P_dec R_base={rb:.2f}; sell {q:.1f} at 25 bps fee -> ${out_dec:.6f}; "
          f"bridge leg 10*0.8+1 = 9 bps -> ${out_dec * (1 - br):.6f}")
    decided = out_dec * (1 - br) - cost
    print(f"decided = {decided:.6f}   (audit {a['decided']:.6f})")
    j = land_row(d, t)
    rbl = r_quote / a["p_land"]
    out_land = r_quote * q * (1 - f) / (rbl + q * (1 - f))
    print(f"landing row j={j} t={d['t'][j]:.3f}: spot*bridge={d['spot'][j] * d['bridge'][j]:.10g}; audit P_land={a['p_land']:.10g} "
          f"({(a['p_land'] / (d['spot'][j] * d['bridge'][j]) - 1) * 1e4:+.4f} bps impact)")
    delivered = out_land * (1 - br) - cost
    print(f"delivered = {out_land * (1 - br):.6f} - {cost:.6f} = {delivered:.6f}   (audit {a['delivered']:.6f})")
    print("-- the sixth level (0.06917, 456.9): my memory holds it as the 468.1 order taken at 0.07153 at t=...608.051")
    prev = None
    for k, tt in enumerate(d["t"]):
        if 1790139606 <= tt <= 1790139669:
            hits = [(p, s) for p, s in d["asks"][k] if s in (468.1, 456.9)]
            if hits != prev:
                print(f"   t={tt:.3f} ask levels of size 468.1 or 456.9: {hits}")
                prev = hits
    mine_notional = sum(p * q for p, q in cons[:5])
    print(f"   without that level: qty={q - 456.9:.1f} notional=${mine_notional:.6f} (my replay: 240.039695)")


def check_ake():
    print("=" * 78)
    print("CHECK 3: AKE final, 1-second cadence, audit trade t=1790110092.609 (triangular, ask side)")
    d = load_cache("taker_reality_final.jsonl_AKE.pkl")
    t = 1790110092.609
    a = audit_trade(AUD + "taker_reality_final.jsonl_AKE_one_b0_stale.jsonl", t)
    i = row_at(d, t)
    ref = d["reference"][i]
    spread = spread_of(d, i)
    print(f"row i={i}: reference={ref:.9g}; slip={d['dex_slip_bps'][i]} dexfee={d['dex_fee_bps'][i]} cexfee={d['cex_taker_fee_bps'][i]} "
          f"brfee={d['bridge_taker_fee_bps'][i]} be={d['breakeven_bps'][i]} gas={d['gas_usd'][i]}")
    print(f"spread = {spread:.4f} (audit {a['spread_bps']:.4f})")
    P = a["p_dec"]
    lim = P * (1 + spread / 1e4)
    print(f"P_dec (audit) = {P:.10g}; limit for selling on KuCoin = P*(1+spread) = {lim:.10g}")
    print(f"raw bids = {d['bids'][i]}")
    inside = [(p, s) for p, s in d["bids"][i] if p >= lim]
    print(f"bids at or above the limit: {inside}; tokens = {sum(s for _, s in inside):.1f}")
    r_quote, r_base, f = reserves(d["dex_slip_bps"][i], ref, d["dex_fee_bps"][i])
    rb = r_quote / P
    x = 300.0
    q_dec = rb * x * (1 - f) / (r_quote + x * (1 - f))
    print(f"reserves: R_quote=${r_quote:.2f}, at P_dec R_base={rb:.2f}; buy with $300 at 1 bp fee -> q_dec = {q_dec:.6f} tokens (audit qty {a['qty']:.6f})")
    cons = a["consumed"]
    notional = sum(p * q for p, q in cons)
    print(f"audit consumed {[(p, round(q, 3)) for p, q in cons]} -> {sum(q for _, q in cons):.6f} tokens, notional ${notional:.6f} (audit {a['notional']:.6f})")
    # my walk: no consumption at 0.0504793
    rem = q_dec
    mine = []
    for p, s in inside:
        take = min(s, rem)
        mine.append((p, take))
        rem -= take
        if rem <= 0:
            break
    mine_notional = sum(p * q for p, q in mine)
    print(f"walk with the raw book (no memory at 0.0504793): {[(p, round(q, 3)) for p, q in mine]} -> notional ${mine_notional:.6f} (my replay 303.410918)")
    fee = 30 * 0.8 / 1e4
    br = (10 * 0.8 + 1) / 1e4
    proceeds = notional * (1 - fee)
    spend = x * (1 + br) + 0.0057
    decided = proceeds - spend
    print(f"proceeds = notional*(1-24 bps) = {proceeds:.6f}; spend = 300*(1+9 bps)+0.0057 = {spend:.6f}; decided = {decided:.6f} (audit {a['decided']:.6f})")
    j = land_row(d, t)
    rbl = r_quote / a["p_land"]
    q_land = rbl * x * (1 - f) / (r_quote + x * (1 - f))
    delivered = decided + (q_land - q_dec) * a["p_land"]
    print(f"landing row j={j} t={d['t'][j]:.3f} spot*bridge={d['spot'][j] * d['bridge'][j]:.10g}, audit P_land={a['p_land']:.10g}: "
          f"q_land={q_land:.6f}; short {q_dec - q_land:.4f} tokens bought at P_land = ${(q_dec - q_land) * a['p_land']:.6f}")
    print(f"delivered = {decided:.6f} - {(q_dec - q_land) * a['p_land']:.6f} = {delivered:.6f} (audit {a['delivered']:.6f})")
    print("-- the audit's memory: 4121 shown at 0.0504793, 1058.835 available -> 3062.165 consumed; the first AKE trade")
    i0 = row_at(d, 1790107410.311)
    print(f"   at t=1790107410.311 took 3062.2 of the 4121 level at 0.0506439: bids then = {d['bids'][i0][:4]}")
    print("   2682 s earlier; the audit's chain followed that grid order through its re-quotes, mine broke where the")
    print("   level's shown size changed (another grid order merged at the same price), see the trace note in README.")


if __name__ == "__main__":
    check_pop_day2()
    check_mubarak()
    check_ake()
