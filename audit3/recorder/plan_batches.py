"""Split recorder specs into batches that respect per-venue REST rates.

    python audit3/recorder/plan_batches.py --specs a.json,b.json,c.json \
        --out audit3/candidates/batch --rates '{"mexc":25,"gate":15,...}'

KuCoin routes are read from the public websocket and cost no REST budget,
so every batch carries all of them. Every other venue polls one book per
symbol per second (bridge symbols shared), so a batch holds at most
``rate`` distinct symbols per venue; routes are assigned in order of their
scan evidence (the spec's ``evidence`` field, most first) so a partial run
still covers the strongest candidates first. Specs whose depth audit
dropped them (``max_notional_usd`` == 0) are kept out and listed.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

DEFAULT_RATES = {"mexc": 25, "gate": 15, "bybit": 15, "okx": 15, "bitget": 15, "htx": 10, "bingx": 8}


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True, help="comma list of spec files")
    ap.add_argument("--out", required=True, help="prefix; writes <prefix>1.json, <prefix>2.json, ...")
    ap.add_argument("--rates", default=json.dumps(DEFAULT_RATES))
    args = ap.parse_args(argv)
    rates = json.loads(args.rates)
    specs, seen = [], set()
    for path in args.specs.split(","):
        for s in json.loads(Path(path).read_text(encoding="utf-8")):
            key = (s["venue"], s["symbol"], s["chain"], s["pool"].lower(), s["strategy"])
            if key in seen:
                continue
            seen.add(key)
            specs.append(s)
    dropped = [s for s in specs if s.get("max_notional_usd") == 0.0]
    usable = [s for s in specs if s.get("max_notional_usd") != 0.0]
    kucoin = [s for s in usable if s["venue"] == "kucoin"]
    others = sorted((s for s in usable if s["venue"] != "kucoin"),
                    key=lambda s: -(s.get("evidence") or 0))
    batches: list[list[dict]] = []
    load: list[dict] = []
    for s in others:
        need = {s["symbol"]} | ({s["bridge_symbol"]} if s.get("bridge_symbol") else set())
        placed = False
        for i, used in enumerate(load):
            venue_used = used.setdefault(s["venue"], set())
            if len(venue_used | need) <= rates.get(s["venue"], 5):
                venue_used |= need
                batches[i].append(s)
                placed = True
                break
        if not placed:
            batches.append([s])
            load.append({s["venue"]: set(need)})
    if not batches:
        batches = [[]]
    for i, b in enumerate(batches, 1):
        path = Path(f"{args.out}{i}.json")
        path.write_text(json.dumps(kucoin + b, indent=1), encoding="utf-8")
        per = {}
        for s in b:
            per[s["venue"]] = per.get(s["venue"], 0) + 1
        print(f"{path}: {len(kucoin)} KuCoin + {len(b)} other routes {per}; symbols per venue "
              f"{ {v: len(u) for v, u in load[i - 1].items()} if i - 1 < len(load) else {} }")
    print(f"kept out (depth audit dropped them): {len(dropped)}: "
          + ", ".join(s["route_id"] for s in dropped))


if __name__ == "__main__":
    main()
