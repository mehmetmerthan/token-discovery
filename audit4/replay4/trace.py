"""Print a few trades of one route under one variant, leg by leg, with the books
and pool states the replay used -- a manual check of the simulation.

    venv/Scripts/python.exe audit4/replay4/trace.py --rec audit3/recordings/b2,audit3/recordings/b2b \
        --route "POP|two_point|bsc:pancakeswap:0xE5ce5bc4|POP-USDT" --variant REAL --n 5
"""

import argparse
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from data import load_events, load_rows, load_specs  # noqa: E402
from sim import RouteSim  # noqa: E402
import variants as V  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--rec", required=True)
    ap.add_argument("--route", required=True)
    ap.add_argument("--variant", default="REAL")
    ap.add_argument("--n", type=int, default=5)
    ap.add_argument("--skip", type=int, default=0)
    a = ap.parse_args()
    rec = [Path(x) for x in a.rec.split(",")]
    specs = load_specs(rec)
    rows, meta = load_rows(rec, a.route)
    ev = load_events(rec, meta["symbol"]) if meta.get("venue") == "kucoin" else None
    v = {x.name: x for x in V.SETS["full"]}[a.variant]
    s = RouteSim(rows, meta, specs.get(a.route, {}), v, events=ev).run()
    import datetime as dt
    for tr in s.trades[a.skip: a.skip + a.n]:
        i = s.row_at(tr.t, "next")
        r = rows[i]
        print(f"\n{dt.datetime.utcfromtimestamp(tr.t):%H:%M:%S} {tr.direction} q={tr.qty:.4f} notional ${tr.notional:.2f} "
              f"decided ${tr.decided:.4f} realised ${tr.realised:.4f} rev={tr.reverted} unfilled={tr.unfilled:.4f} "
              f"land {tr.land_dt:.1f}s edge {tr.edge_bps:.1f} bps still6 {tr.still6}")
        print(f"  decision row: bid {r.bids[:3]} ask {r.asks[:3]} pool {r.spot:.8g} block {r.block} gas {r.gas:.4f} age {r.t - r.got:.2f}s")
        for k in range(i + 1, min(i + 4, len(rows))):
            rk = rows[k]
            print(f"  row +{rk.t - r.t:.1f}s: bid {rk.bids[:2]} ask {rk.asks[:2]} pool {rk.spot:.8g} block {rk.block}")
        if ev is not None:
            for dtau in (0.3, 1.3, 2.3):
                b = ev.book_at(tr.t + tr.land_dt + dtau - 1.0 + 1.0) if tr.land_dt else ev.book_at(tr.t + dtau)
                if b:
                    print(f"  events book at decision+{tr.land_dt + dtau:.1f}s: bid {b[0][:2]} ask {b[1][:2]}")


if __name__ == "__main__":
    main()
