"""Print replay results as one table per recording: key cells per route.

    python audit3/replay/table.py audit3/replay/results/hist_*.json
"""

import json
import sys

KEY = ["engine", "a2_S", "mem_none", "mem_price", "mem_pct1", "imp_300", "imp_inf",
       "strict", "inv_500", "inv_1000", "inv_2000", "one_second", "lat_4", "margin_10"]


def main(paths):
    for path in paths:
        d = json.load(open(path))
        print(f"\n=== {path} (gas {d.get('gas')})")
        for rid, r in d["routes"].items():
            tok = rid.split("|")[0]
            e = r["cells"]["engine"]
            ph = r.get("phase_delivered")
            print(f"{tok:9} {r['hours']:5.2f} h | engine: {e['trades']:4d} trades, decided ${e['decided']:7.2f}, "
                  f"delivered ${e['delivered']:7.2f} ({(e['kept'] or 0) * 100:3.0f}%), wins {e['wins']}, "
                  f"still 1 s {e['still_1s']:.2f} / 6 s {e['still_6s']:.2f}, median ${e['median_notional']:.2f}, "
                  f"gate {'PASS' if e['pass'] else 'fail'}"
                  + (f" | phases ${ph['min']:.2f}..${ph['max']:.2f} (mean ${ph['mean']:.2f})" if ph else ""))
            cells = []
            for c in KEY[1:]:
                v = r["cells"].get(c)
                if v is None:
                    continue
                val = v["strict"] if c == "strict" else (v["net"] if c.startswith("inv") else v["delivered"])
                extra = f" ({v['transfers']} xfer ${v['transfer_cost']:.2f})" if c.startswith("inv") else ""
                cells.append(f"{c} {v['trades']}/${val:.2f}{extra}")
            print("          " + "; ".join(cells))
            inv = r["cells"].get("inv_1000")
            if inv:
                print(f"          token half at $1,000/bucket marked to market: low ${inv['token_mtm_lo']:.2f}, "
                      f"high ${inv['token_mtm_hi']:.2f}, end ${inv['token_mtm_end']:.2f}"
                      + (f"; bridge half low ${inv['bridge_mtm_lo']:.2f} high ${inv['bridge_mtm_hi']:.2f}"
                         if inv.get('bridge_mtm_lo') or inv.get('bridge_mtm_hi') else ""))


if __name__ == "__main__":
    main(sys.argv[1:])
