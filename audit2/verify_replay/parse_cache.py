"""Parse each raw recording once into a compact per-route pickle.

Usage: python parse_cache.py out/taker_reality_pop_day2.jsonl
Writes audit2/verify_replay/cache/<basename>_<ROUTE>.pkl
"""
import json
import os
import pickle
import sys

FIELDS = ["t", "spot", "reference", "bridge", "bid", "ask", "breakeven_bps",
          "cex_taker_fee_bps", "bridge_taker_fee_bps", "dex_fee_bps",
          "dex_slip_bps", "gas_usd", "latency_s", "max_notional_usd",
          "kcs_discount", "sequence"]


def main(path):
    base = os.path.basename(path)
    outdir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cache")
    os.makedirs(outdir, exist_ok=True)
    routes = {}
    n = 0
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            r = json.loads(line)
            n += 1
            tok = r["token"]
            d = routes.get(tok)
            if d is None:
                d = {k: [] for k in FIELDS}
                d["bids"] = []
                d["asks"] = []
                d["strategy"] = r["strategy"]
                d["route"] = r["route"]
                routes[tok] = d
            for k in FIELDS:
                d[k].append(r.get(k))
            d["bids"].append([(float(p), float(s)) for p, s in r["bids"]])
            d["asks"].append([(float(p), float(s)) for p, s in r["asks"]])
    for tok, d in routes.items():
        # sanity: rows must be time-ordered
        ts = d["t"]
        unordered = sum(1 for i in range(1, len(ts)) if ts[i] < ts[i - 1])
        with open(os.path.join(outdir, f"{base}_{tok}.pkl"), "wb") as fh:
            pickle.dump(d, fh, protocol=pickle.HIGHEST_PROTOCOL)
        print(f"{base} {tok}: rows={len(ts)} strategy={d['strategy']} "
              f"t0={ts[0]:.0f} t1={ts[-1]:.0f} span_h={(ts[-1]-ts[0])/3600:.2f} "
              f"unordered={unordered} gas={sorted(set(d['gas_usd']))[:3]} "
              f"lat={sorted(set(d['latency_s']))} maxn={sorted(set(d['max_notional_usd']))[:3]} "
              f"kcs={sorted(set(d['kcs_discount']))} cexfee={sorted(set(d['cex_taker_fee_bps']))} "
              f"brfee={sorted(set(d['bridge_taker_fee_bps']))} dexfee={sorted(set(d['dex_fee_bps']))}")
    print("total rows", n)


if __name__ == "__main__":
    main(sys.argv[1])
