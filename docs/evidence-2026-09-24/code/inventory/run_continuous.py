"""Night then day with the buckets carried over, to test whether the two
windows' opposite flows rebalance each other. The night recording ends
07:33 UTC and the day one starts 10:42 UTC on the same date; the 3.1 h gap
is unrecorded, so pending transfers simply arrive and the inventory is
marked across it at the two windows' boundary mids. Book memory and own
impact start fresh in the day window (3 h is ten 300 s half-lives)."""
import json
import math
import sys

from replay import load, route_params, Config, summarize
from inv_replay import run_inv
from run_inventory import SETTINGS, VARIANT

BUCKETS = [250.0, 500.0, 1000.0, 2000.0, 4000.0]


def main():
    sname = sys.argv[1] if len(sys.argv) > 1 else "G"
    night = load("sec", "POP")
    day = load("blk", "POP")
    rp_n, rp_d = route_params(night), route_params(day)
    h_n, h_d = 12.0, (day[-1]["t"] - day[0]["t"] - 356.378) / 3600
    res = {}
    for B in BUCKETS:
        a = run_inv(night, Config(kind="sec", latency=2.0, **SETTINGS[sname], **VARIANT), rp_n, B)
        inv = a["inv"]
        gap = inv.pop_total() * (0.5 * (day[0]["bid"] + day[0]["ask"]) - a["mid_end"])
        b = run_inv(day, Config(kind="blk", latency=2.0, **SETTINGS[sname], **VARIANT), rp_d, B, inv=inv)
        xa = inv.transfers[:b["first_transfer"]]
        xb = inv.transfers[b["first_transfer"]:]
        dl_a = summarize(a["trades"])["delivered"]
        dl_b = summarize(b["trades"])["delivered"]
        cost_a = sum(x.fee_usd for x in xa)
        cost_b = sum(x.fee_usd for x in xb)
        net = dl_a + dl_b - cost_a - cost_b
        invp = a["inv_pnl"] + gap + b["inv_pnl"]
        eq_end = inv.usdt_total() + inv.pop_total() * b["mid_end"]
        rec = {
            "n": [len(a["trades"]), len(b["trades"])], "delivered": [dl_a, dl_b],
            "transfers": [len(xa), len(xb)], "transfer_cost": [cost_a, cost_b],
            "captured_net": net, "per_day": net / (h_n + h_d) * 24,
            "inv_pnl": [a["inv_pnl"], gap, b["inv_pnl"]],
            "reconcile": eq_end - a["equity0"] - (net + invp),
            "bal_after_night": {k: v for k, v in b["inv"].bal.items()},
        }
        res[int(B)] = rec
        print(f"B=${int(B):5} n={rec['n']} dlv=${dl_a:.2f}+${dl_b:.2f} xfer={rec['transfers']} "
              f"cost=${cost_a:.2f}+${cost_b:.2f} net=${net:.2f} over {h_n + h_d:.2f} h -> ${rec['per_day']:.2f}/day "
              f"inv=${a['inv_pnl']:.2f}/{gap:.2f}/{b['inv_pnl']:.2f} rec={rec['reconcile']:.4f}", flush=True)
    with open(f"continuous_{sname}.json", "w") as fh:
        json.dump(res, fh, indent=1)


if __name__ == "__main__":
    main()
