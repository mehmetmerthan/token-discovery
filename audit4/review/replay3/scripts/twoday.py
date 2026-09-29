"""The two-day verdict recomputed with each variant's live net (engine gate,
tax, standing-gap and transfer parts unchanged from audit3's files; Solana's
second day = audit3's trigger test, unchanged), plus the out-of-sample
Sunday -> Monday check per variant.

    venv/Scripts/python.exe audit4/review/replay3/scripts/twoday.py
"""

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
RES = Path(__file__).resolve().parents[1] / "results"
sys.path.insert(0, str(ROOT / "audit3"))
import final_table as F  # noqa: E402


def usd(x):
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def nets(files):
    out = {}
    for f in files:
        p = RES / f
        if p.exists():
            for rid, v in json.loads(p.read_text()).items():
                for var, x in (v.get("v") or {}).items():
                    out.setdefault(var, {})[rid] = x.get("net") if x.get("net") is not None else 0.0
    return out


def verdicts(stem, netmap):
    p = ROOT / "audit3/replay/results" / f"{stem}.json"
    base = json.loads(p.read_text())["routes"]
    fx = F.side_file(str(p), "_forensics.json")
    tr = F.side_file(str(p), "_transfers.json")
    res = {}
    for rid, net in netmap.items():
        r = json.loads(json.dumps(base[rid]))
        r["cells"]["live_ioc_inv1000"] = {"net": net}
        ok, reasons = F.verdict(r, fx.get(rid), tr.get(rid))
        st, _ = F.standing_of(fx.get(rid))
        res[rid] = (ok, net, bool(st), reasons, base[rid])
    return res


trig = json.loads((ROOT / "audit3/replay/results/triggered_summary.json").read_text())["routes"]
N1 = nets(["b1_rerun.json", "b1_rerun2.json"])
N2 = nets(["b2_rerun.json"])
# Sunday has Solana routes: use the variants that include the Solana hedge
# timing fix (fair2 = fair + hedge_nominal); Monday has no Solana routes, so
# fair and fair2 are the same there
N1["fair"] = N1.get("fair2", N1.get("fair", {}))
N1["fair_all"] = N1.get("fair2_all", N1.get("fair_all", {}))
for var in ("orig", "quotefee", "revert50", "touch", "mid", "fair_touch", "fair", "fair_touch_all", "fair_all"):
    if var not in N2 or var not in N1:
        continue
    v1, v2 = verdicts("b1", N1[var]), verdicts("b2", N2[var])
    passed = []
    for rid, (ok, net, st, _, r) in v1.items():
        if not ok:
            continue
        if r.get("chain") == "solana":
            t = trig.get(rid)
            if t and t.get("passes_rule"):
                passed.append((rid, net, None))
        elif rid in v2 and v2[rid][0]:
            passed.append((rid, net, v2[rid][1]))
    p1 = sum(x[1] for x in v1.values() if x[0])
    p2 = sum(x[1] for x in v2.values() if x[0])
    all2 = sum(x[1] for x in v2.values())
    print(f"\n== {var}: Sunday PROFITABLE {sum(1 for x in v1.values() if x[0])} {usd(p1)}; Monday PROFITABLE "
          f"{sum(1 for x in v2.values() if x[0])} {usd(p2)} (all Monday routes {usd(all2)}); two-day passes {len(passed)}")
    for rid, a, b in sorted(passed, key=lambda x: -x[1]):
        print(f"   {rid[:62]:62} Sunday {usd(a):>9}  Monday {usd(b) if b is not None else 'trigger test':>12}")
    common = [k for k in v1 if k in v2]
    sel = [k for k in common if v1[k][1] > 0 and not v1[k][2] and not any(x.startswith('tax') for x in v1[k][3])]
    rule = [k for k in common if v1[k][0]]
    print(f"   out of sample ({len(common)} routes on both days): rule picks {len(rule)} -> Monday "
          f"{usd(sum(v2[k][1] for k in rule))}; 'Sunday net > 0, not standing, tax known' {len(sel)} -> Monday "
          f"{usd(sum(v2[k][1] for k in sel))} ({sum(1 for k in sel if v2[k][1] > 0)} positive); "
          f"Sunday net <= 0 {sum(1 for k in common if v1[k][1] <= 0)} -> Monday "
          f"{usd(sum(v2[k][1] for k in common if v1[k][1] <= 0))}")
