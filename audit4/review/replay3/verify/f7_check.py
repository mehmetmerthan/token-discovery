"""F7 check, written independently of the reviewer's oos_selection.py:
the verdict reasons are re-derived here from the raw cells (engine pass,
live_ioc_inv1000 net, tax source, forensics standing test, transfers), then
the Sunday selections are scored on Monday per route (mean, median, per
$1,000 of buckets) rather than only summed."""
import json
import statistics
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
RES = ROOT / "audit3" / "replay" / "results"


def side(stem, suffix):
    p = RES / f"{stem}{suffix}"
    if not p.exists():
        return {}
    d = json.loads(p.read_text())
    return {x["route"]: x for x in d if "route" in x} if isinstance(d, list) else d


def standing(fx):
    if not fx or "open_share_buy_dex" not in fx:
        return None
    return any(fx[f"open_share_{s}"] >= 0.70 and fx[f"longest_open_{s}_min"] >= 60.0 for s in ("buy_dex", "buy_cex"))


def load(stem):
    d = json.loads((RES / f"{stem}.json").read_text())
    fxs, trs = side(stem, "_forensics.json"), side(stem, "_transfers.json")
    out = {}
    for rid, r in d["routes"].items():
        c = r["cells"]
        e = c.get("engine") or {}
        if not e.get("trades"):
            continue
        live = c.get("live_ioc_inv1000") or {}
        net = live.get("net") or 0.0
        src = r.get("tax_source") or "none"
        tax_ok = not (src == "none" or src.startswith("unpriced") or r.get("tax_blocked"))
        st = standing(fxs.get(rid))
        tr = trs.get(rid)
        others = (fxs.get(rid) or {}).get("others") or []
        agree = None if not others else all(abs(o["median_other_mid_vs_pool_bps"]) <= 100.0 for o in others)
        st_ok = (not st) or (bool(tr) and tr.get("deposit") is True and tr.get("withdraw") is True and agree is not False)
        gate = bool(e.get("pass"))
        out[rid] = dict(net=net, gate=gate, tax_ok=tax_ok, standing=bool(st), st_ok=st_ok,
                        ok=gate and net > 0 and tax_ok and st_ok, trades=e.get("trades"),
                        tri=(r.get("chain") != "solana") and ("|triangular|" in rid),
                        live_trades=live.get("trades", 0))
    return out


b1, b2 = load("b1"), load("b2")
common = [k for k in b1 if k in b2]
print(f"routes traded (engine cell) on both days: {len(common)}; b1 {len(b1)}, b2 {len(b2)}")


def show(name, sel):
    s1 = sum(b1[k]["net"] for k in sel)
    s2 = [b2[k]["net"] for k in sel]
    if not sel:
        print(name, "none")
        return
    print(f"{name:52} n={len(sel):3}  Sun ${s1:9,.2f}  Mon ${sum(s2):9,.2f}  Mon/route mean ${statistics.mean(s2):6,.2f} "
          f"median ${statistics.median(s2):6,.2f}  Mon>0 {sum(1 for x in s2 if x > 0):3}  "
          f"Mon PROFITABLE {sum(1 for k in sel if b2[k]['ok']):3}  Mon standing {sum(1 for k in sel if b2[k]['standing']):3}")


rule = [k for k in common if b1[k]["ok"]]
gate_only = [k for k in common if (not b1[k]["gate"]) and b1[k]["net"] > 0 and b1[k]["tax_ok"] and b1[k]["st_ok"]]
show("Sunday PROFITABLE (rule)", rule)
show("Sunday fails only the gate", gate_only)
show("  ... of which < 10 engine trades", [k for k in gate_only if b1[k]["trades"] < 10])
show("  ... of which >= 10 engine trades", [k for k in gate_only if b1[k]["trades"] >= 10])
show("Sunday live net > 0, not standing, tax known",
     [k for k in common if b1[k]["net"] > 0 and not b1[k]["standing"] and b1[k]["tax_ok"]])
show("Sunday live net <= 0", [k for k in common if b1[k]["net"] <= 0])
# Monday outcome if the gate-only set were traded: how much is carried by the top few
g = sorted((b2[k]["net"] for k in gate_only), reverse=True)
print("gate-only Monday nets, top 5:", [f"${x:,.2f}" for x in g[:5]], " sum without top 5: $%0.2f" % sum(g[5:]))
r = sorted((b2[k]["net"] for k in rule), reverse=True)
print("rule picks Monday nets, top 5:", [f"${x:,.2f}" for x in r[:5]], " sum without top 5: $%0.2f" % sum(r[5:]))
