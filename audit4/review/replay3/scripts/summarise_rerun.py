"""Totals of rerun.py output per variant, and the pre-set verdict recomputed
with each variant's live net (engine gate, tax and standing-gap parts
unchanged, from audit3's results and side files).

    venv/Scripts/python.exe audit4/review/replay3/scripts/summarise_rerun.py b1 [b2]
"""

import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
RES = Path(__file__).resolve().parents[1] / "results"
sys.path.insert(0, str(ROOT / "audit3"))
import final_table as F  # noqa: E402


def usd(x):
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def main(stem: str, rerun_name: str | None = None) -> None:
    p = ROOT / "audit3/replay/results" / f"{stem}.json"
    base = json.loads(p.read_text())["routes"]
    fx = F.side_file(str(p), "_forensics.json")
    tr = F.side_file(str(p), "_transfers.json")
    rr = json.loads((RES / (rerun_name or f"{stem}_rerun.json")).read_text())
    variants = sorted({k for v in rr.values() for k in v.get("v", {})})
    mism = [rid for rid, v in rr.items() if "v" in v and "orig" in v["v"]
            and abs((v["v"]["orig"]["net"] or 0) - ((base[rid]["cells"].get("live_ioc_inv1000") or {}).get("net") or 0)) > 0.01]
    print(f"{stem}: {len(rr)} routes re-run; orig vs audit3 results mismatches > $0.01: {len(mism)} {mism[:5]}")
    same_m = [rid for rid, v in rr.items() if "v" in v and "same" in v["v"]
              and abs(v["v"]["same"]["net"] - v["v"]["orig"]["net"]) > 1e-6]
    print(f"patched copy with flags off differs from replay3 on {len(same_m)} routes")
    print(f"{'variant':16} {'sum all routes':>16} {'sum net>0':>14} {'routes net>0':>12} {'PROFITABLE n':>12} "
          f"{'PROFITABLE net':>15} {'dedup n':>8} {'dedup net':>12} {'reverts':>8} {'halts':>7}")
    out = {}
    for var in variants:
        tot = pos = 0.0
        npos = 0
        prof = []
        rev = halts = 0
        for rid, v in rr.items():
            x = (v.get("v") or {}).get(var)
            if x is None:
                continue
            net = x.get("net") if x.get("net") is not None else (x.get("arrived") or x.get("delivered") or 0.0)
            tot += net
            rev += x.get("reverts") or 0
            halts += x.get("halts") or 0
            if net > 0:
                pos += net
                npos += 1
            r = json.loads(json.dumps(base[rid]))
            r["cells"]["live_ioc_inv1000"] = {"net": net}
            ok, _ = F.verdict(r, fx.get(rid), tr.get(rid))
            if ok:
                prof.append((net, rid, base[rid]))
        used, kept = set(), []
        for net, rid, r in sorted(prof, key=lambda x: -x[0]):
            keys = {("book", r.get("venue"), r.get("symbol") or rid)}
            if r.get("pool"):
                keys.add(("pool", r.get("chain"), r.get("pool")))
            if r.get("chain") == "solana" and r.get("base_address"):
                keys.add(("mint", r.get("base_address")))
            if keys & used:
                continue
            used |= keys
            kept.append(net)
        out[var] = {"sum_all": tot, "sum_pos": pos, "n_pos": npos, "profitable": len(prof),
                    "profitable_net": sum(x[0] for x in prof), "dedup_n": len(kept), "dedup_net": sum(kept),
                    "profitable_ids": sorted(x[1] for x in prof)}
        print(f"{var:16} {usd(tot):>16} {usd(pos):>14} {npos:>12} {len(prof):>12} {usd(sum(x[0] for x in prof)):>15} "
              f"{len(kept):>8} {usd(sum(kept)):>12} {rev:>8} {halts:>7}")
    (RES / f"{stem}_rerun_summary.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else None)
