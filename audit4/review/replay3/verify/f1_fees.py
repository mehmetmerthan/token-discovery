"""F1 check: the quote-side withdrawal fee run_batch gives each triangular
route, from the first recorded row (bridge price) and the KuCoin fee cache.
Reads only the first line of each route file."""
import json
import sys
from collections import Counter, defaultdict
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
import run_batch as B  # noqa: E402
from run_replay import safe_name  # noqa: E402

rec = ROOT / "audit3" / "recordings" / sys.argv[1]
specs = json.loads((rec / "specs.json").read_text())
cur = B.kucoin_fees()
traded = set()
tf = ROOT / "audit4" / "review" / "replay3" / "results" / f"{sys.argv[1]}_traded_ids.txt"
if tf.exists():
    traded = {x.strip() for x in tf.read_text().splitlines() if x.strip()}
buckets = defaultdict(list)
for s in specs:
    rid = s["route_id"]
    p = rec / "rows" / f"{safe_name(rid)}.jsonl"
    if not p.exists():
        continue
    with p.open(encoding="utf-8") as fh:
        first = None
        for line in fh:
            try:
                r = json.loads(line)
            except json.JSONDecodeError:
                continue
            if r.get("route") == rid and r.get("bids") and r.get("asks"):
                first = r
                break
    if first is None:
        continue
    strat = first.get("strategy") or ""
    tri = strat == "triangular" or "|triangular|" in rid
    if not tri:
        continue
    f = B.fee_for(s, cur)
    bridge = float(first.get("bridge") or 1.0)
    q = f.get("quote_units", 1.0) * bridge
    key = (s["venue"] == "kucoin", s["chain"], strat)
    buckets[key].append((q, bridge, rid in traded))
for key, v in sorted(buckets.items()):
    qs = sorted(x[0] for x in v)
    br = sorted(x[1] for x in v)
    print(f"kucoin={key[0]!s:5} chain={key[1]:9} strategy={key[2]:10} routes={len(v):4} traded={sum(x[2] for x in v):4} "
          f"quote_fee_usd min=${qs[0]:,.2f} median=${qs[len(qs)//2]:,.2f} max=${qs[-1]:,.2f} bridge median={br[len(br)//2]:,.4f}")
