"""Per-route gate counters from audit2/engine_run/report.json (read only)."""
from __future__ import annotations

import json
from pathlib import Path

RUN = Path(__file__).resolve().parents[3] / "audit2" / "engine_run"


def main() -> None:
    report = json.loads((RUN / "report.json").read_text(encoding="utf-8"))
    tokens = report["tokens"]
    sample = tokens[0]
    print("token keys:", [k for k in sample if k not in ("best_route",)])
    print("best_route keys:", list(sample["best_route"].keys()))
    routes = []
    for token in tokens:
        for key in ("routes_detail", "all_routes", "route_list"):
            if key in token:
                routes.extend(token[key])
        routes.append(token["best_route"])
    print(f"\nroutes with counters: {len(routes)}")

    print("\n== the 24-slot cap: routes flagged often but confirmed rarely ==")
    print(f"{'route':60s} {'ticks':>5s} {'conf':>5s} {'nogap':>6s} {'opp%':>5s} {'p90':>6s} {'b/e':>6s} {'trades':>6s} {'stale':>5s} {'floor':>5s} {'unprof':>6s}")
    rows = []
    for route in routes:
        ticks = route.get("ticks", 0)
        confirmed = route.get("chain_confirmed_cycles", 0)
        rows.append((route.get("opportunity_rate", 0.0), route))
    for opp, route in sorted(rows, key=lambda r: -r[0])[:30]:
        print(f"{route['route_id'][:60]:60s} {route.get('ticks',0):5d} {route.get('chain_confirmed_cycles',0):5d} "
              f"{route.get('no_gap_cycles',0):6d} {100*opp:5.1f} {route.get('edge_p90_bps',0):6.1f} {route.get('breakeven_bps',0):6.1f} "
              f"{route.get('trades',0):6d} {route.get('rejected_stale_repeat',0):5d} {route.get('declined_below_floor',0):5d} {route.get('declined_unprofitable_taker',0):6d}")

    print("\n== believability ceiling polluted by an implausible screen edge ==")
    for route in routes:
        if route.get("rejected_implausible_edge", 0) or route.get("edge_max_bps", 0) > 1000:
            print(f"{route['route_id'][:70]:70s} implausible={route.get('rejected_implausible_edge',0)} "
                  f"edge_max={route.get('edge_max_bps',0):.0f} trades={route.get('trades',0)} "
                  f"implausible_outcome={route.get('rejected_implausible_outcome',0)}")

    print("\n== implausible outcome refusals per route ==")
    for route in routes:
        if route.get("rejected_implausible_outcome", 0):
            print(f"{route['route_id'][:70]:70s} refused={route['rejected_implausible_outcome']} "
                  f"edge_max={route.get('edge_max_bps',0):.0f} trades={route.get('trades',0)} "
                  f"profit={route.get('profit_usd',0):.2f}")


if __name__ == "__main__":
    main()
