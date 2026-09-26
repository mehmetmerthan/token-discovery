"""Share of KuCoin's actual turnover that each replayed route would take.

    python audit3/phase3/turnover_shares.py audit3/replay/results/hist_*.json

For every route with trades in the 'engine' cell: its traded notional over
the recording window against the KuCoin market's turnover in the same window
(public 1-minute candles), for the engine cell and the one-second cell.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from turnover import kucoin_turnover  # noqa: E402


def main(paths):
    for f in paths:
        d = json.load(open(f))
        for rid, r in d["routes"].items():
            e = r["cells"].get("engine")
            if not e or e["trades"] == 0:
                continue
            sym = rid.split("|")[-1].split("+")[0] if "|" in rid else rid.split(":")[1]
            t = kucoin_turnover(sym, r["first"], r["last"])
            one = r["cells"].get("one_second") or {}
            share = e["notional"] / t["turnover_usd"] * 100 if t["turnover_usd"] else float("nan")
            print(f"{Path(f).stem:30} {rid.split('|')[0]:8} {r['hours']:5.2f} h  engine-cell notional "
                  f"${e['notional']:>9,.2f} of KuCoin turnover ${t['turnover_usd']:>11,.2f} = {share:5.1f}%"
                  + (f"; one-second cell ${one['notional']:,.0f} = {one['notional'] / t['turnover_usd'] * 100:.1f}%"
                     if one and t["turnover_usd"] else ""), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
