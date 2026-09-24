"""Consolidated grid for the report.

Settings
  E  engine-faithful: recorded condition (breakeven + 30 bps at $300, static
     gas $0.15), crossing depth capped at $300, gas $0.15, floor $0.10
  G  real gas: gas $0.0057, floor $0, engine threshold recomputed with it
  O  optimal size: marginal level must beat the pool by 15 bps after fees
     and marginal slippage, cap $1,000, gas $0.0057, floor $0
Variants: a, b, c30 (spec), c300 (half-life fitted to measured recovery),
cinf (our impact never recovers).
"""
import json
import sys
from replay import load, route_params, run, summarize, Config

REAL_GAS = 0.0057
SETTINGS = {
    "E": dict(),
    "G": dict(gas=REAL_GAS, floor=0.0, use_recorded_side=False),
    "O": dict(sizing="optimal", opt_margin_bps=15.0, cap_usd=1000.0, gas=REAL_GAS, floor=0.0),
}
VARIANTS = {
    "a": dict(memory="a", impact=False),
    "b": dict(memory="b", impact=False),
    "c30": dict(memory="b", impact=True, half_life=30.0),
    "c300": dict(memory="b", impact=True, half_life=300.0),
    "cinf": dict(memory="b", impact=True, half_life=0.0),
}


def main():
    kind = sys.argv[1]
    kind = 'sec' if kind == 's1' else kind
    toks = sys.argv[2].split(",")
    lats = [float(x) for x in sys.argv[3].split(",")]
    tag = sys.argv[4] if len(sys.argv) > 4 else kind
    out = {}
    for tok in toks:
        rows = load(tag if tag == 's1' else kind, tok)
        rp = route_params(rows)
        span_h = (rows[-1]["t"] - rows[0]["t"]) / 3600
        for lat in lats:
            for sname, skw in SETTINGS.items():
                line = []
                for vname, vkw in VARIANTS.items():
                    cfg = Config(kind=kind, latency=lat, **skw, **vkw)
                    trades, stats = run(rows, cfg, rp)
                    s = summarize(trades)
                    s["bid_vol"] = sum(t.notional for t in trades if t.side == "bid")
                    s["ask_vol"] = sum(t.notional for t in trades if t.side == "ask")
                    s["span_h"] = span_h
                    out[f"{tag}|{tok}|{lat:g}|{sname}|{vname}"] = s
                    r = s["ratio"]
                    line.append(f"{vname}:{s['n']}/${s['decided']:.2f}->${s['delivered']:.2f}({(f'{r*100:.0f}%' if r == r else 'n/a')})")
                print(f"{tag} {tok:8} lat={lat:g} {sname}  " + "  ".join(line), flush=True)
    with open(f"final_{tag}_{'_'.join(toks)}_{'_'.join(f'{x:g}' for x in lats)}.json", "w") as fh:
        json.dump(out, fh, indent=1)


if __name__ == "__main__":
    main()
