"""Out-of-sample check of the verdict rule: select routes on Sunday (b1),
score them on Monday (b2) with the live-design cell at $1,000 per bucket.
Reads audit3/replay/results/b1.json, b2.json and their forensics/transfer
side files (read-only)."""
import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3"))
import final_table as F  # noqa: E402

D = {}
for stem in ("b1", "b2"):
    p = ROOT / "audit3/replay/results" / f"{stem}.json"
    d = json.loads(p.read_text())
    fx = F.side_file(str(p), "_forensics.json")
    tr = F.side_file(str(p), "_transfers.json")
    out = {}
    for rid, r in d["routes"].items():
        c = r["cells"]
        if not c.get("engine", {}).get("trades"):
            continue
        ok, reasons = F.verdict(r, fx.get(rid), tr.get(rid))
        st, _ = F.standing_of(fx.get(rid))
        out[rid] = dict(ok=ok, reasons=reasons, net=(c.get("live_ioc_inv1000") or {}).get("net") or 0.0,
                        standing=bool(st), r=r)
    D[stem] = out
b1, b2 = D["b1"], D["b2"]
common = [k for k in b1 if k in b2]


def dedup(keys):
    used, kept = set(), []
    for k in sorted(keys, key=lambda k: -b1[k]["net"]):
        r = b1[k]["r"]
        ks = {("book", r.get("venue"), r.get("symbol") or k)}
        if r.get("pool"):
            ks.add(("pool", r.get("chain"), r.get("pool")))
        if r.get("chain") == "solana" and r.get("base_address"):
            ks.add(("mint", r.get("base_address")))
        if ks & used:
            continue
        used |= ks
        kept.append(k)
    return kept


def show(name, sel):
    a = sum(b1[k]["net"] for k in sel)
    b = sum(b2[k]["net"] for k in sel)
    b_ns = sum(b2[k]["net"] for k in sel if not b2[k]["standing"])
    pos = sum(1 for k in sel if b2[k]["net"] > 0)
    print(f"{name:58} routes {len(sel):4}  Sunday ${a:9,.2f}  Monday ${b:9,.2f} "
          f"(Monday non-standing ${b_ns:9,.2f})  Monday positive {pos}")


print(f"routes that traded in the engine cell on both days: {len(common)}")
show("Sunday PROFITABLE (audit rule)", [k for k in common if b1[k]["ok"]])
show("Sunday live net > 0, any gate", [k for k in common if b1[k]["net"] > 0])
show("Sunday live net > 0, not standing, tax known",
     [k for k in common if b1[k]["net"] > 0 and not b1[k]["standing"]
      and not any(x.startswith("tax") for x in b1[k]["reasons"])])
show("Sunday fails only the engine gate", [k for k in common if b1[k]["reasons"] == ["gate"]])
show("Sunday live net > 0, deduplicated", dedup([k for k in common if b1[k]["net"] > 0]))
show("Sunday live net <= 0", [k for k in common if b1[k]["net"] <= 0])
show("all common routes", common)
