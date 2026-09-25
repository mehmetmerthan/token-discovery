"""Three public KuCoin calls: fee formula, POP order rules, POP transfer rules.

Compares what the venue publishes now with what the engine used on
runs/real1 and audit2/engine_run (route cex_taker_fee_bps in report.json),
and re-rounds every POP CEX leg in runs/real1 to baseIncrement.
"""
import json
import math
import sys
import time
import urllib.request

ROOT = "C:/Projects/Finance/token-discovery"
SYMS = ["POP-USDT", "HANA-USDT", "UB-USDT", "AKE-USDT", "MUBARAK-USDT", "BNB-USDT"]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "arbsim-audit/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


out = {}
tick = get("https://api.kucoin.com/api/v1/market/allTickers")["data"]["ticker"]
time.sleep(0.6)
syms = get("https://api.kucoin.com/api/v2/symbols")["data"]
time.sleep(0.6)
cur = get("https://api.kucoin.com/api/v3/currencies")["data"]

by = {t["symbol"]: t for t in tick}
print("fee = takerFeeRate x takerCoefficient x 0.8 (KCS), in bps:")
fees = {}
for s in SYMS:
    t = by[s]
    rate, coef = float(t["takerFeeRate"]), float(t.get("takerCoefficient") or 1)
    fees[s] = rate * coef * 0.8 * 1e4
    print(f"  {s:13s} rate={rate} coef={coef:.0f} -> undiscounted {rate*coef*1e4:.0f} bps, with KCS {fees[s]:.1f} bps; last={t['last']}")
out["fees_bps_with_kcs"] = fees

# what the engine used
for run in ("runs/real1", "audit2/engine_run"):
    rep = json.load(open(f"{ROOT}/{run}/report.json"))
    seen = {}
    for tok in rep["tokens"]:
        for rt in tok["all_routes"]:
            s = rt["cex_symbol"]
            if s in SYMS and s not in seen:
                seen[s] = (rt["cex_taker_fee_bps"], rt.get("cex_fee_source"), rt.get("bridge_taker_fee_bps"))
    print(f"{run}: route cex_taker_fee_bps (pre-KCS) / source / bridge:")
    for s, v in sorted(seen.items()):
        live = fees[s] / 0.8
        flag = "OK" if abs(v[0] - live) < 0.01 else f"DIFFERS from live {live:.0f}"
        print(f"  {s:13s} {v}  {flag}")

sym = {s["symbol"]: s for s in syms}
p = sym["POP-USDT"]
keys = ["baseMinSize", "quoteMinSize", "baseIncrement", "quoteIncrement", "priceIncrement", "minFunds", "priceLimitRate", "feeCategory", "enableTrading"]
print("POP-USDT order rules:", {k: p.get(k) for k in keys})
out["pop_rules"] = {k: p.get(k) for k in keys}

pop = next(c for c in cur if c["currency"] == "POP")
usdt = next(c for c in cur if c["currency"] == "USDT")
for c in (pop, usdt):
    for ch in c["chains"]:
        if ch["chainId"] == "bsc":
            print(f"{c['currency']} bsc: withdrawMinFee={ch['withdrawalMinFee']} withdrawMinSize={ch['withdrawalMinSize']} withdrawFeeRate={ch.get('withdrawFeeRate')} dep={ch['isDepositEnabled']} wd={ch['isWithdrawEnabled']} confirms={ch.get('confirms')} pre={ch.get('preConfirms')}")
pct = [(c["currency"], ch["chainId"], ch.get("withdrawFeeRate")) for c in cur for ch in c.get("chains") or [] if float(ch.get("withdrawFeeRate") or 0) > 0]
print("currencies with a percentage withdrawFeeRate (ignored by arbsim ChainToken):", pct)

# POP rounding on real1: every CEX leg re-rounded to baseIncrement / baseMinSize
inc = float(p["baseIncrement"]); bmin = float(p["baseMinSize"]); qmin = float(p["quoteMinSize"]); mf = float(p["minFunds"])
n = 0; dust = 0.0; unplace = 0; sizes = []
for line in open(f"{ROOT}/runs/real1/trades.jsonl"):
    d = json.loads(line)
    if d["token"] != "POP":
        continue
    for leg in d["legs"]:
        if not leg.get("leg", "").startswith("cex_"):
            continue
        qty = leg.get("token_in") or leg.get("token_out") or 0.0
        px = leg.get("average_price") or 0.0
        usd = leg.get("usd_in") or leg.get("usd_out") or 0.0
        n += 1; sizes.append(usd)
        rounded = math.floor(qty / inc) * inc
        dust += (qty - rounded) * px
        if rounded < bmin or usd < mf or usd < qmin:
            unplace += 1
sizes.sort()
print(f"POP real1: {n} CEX legs, notional min ${sizes[0]:.2f} median ${sizes[len(sizes)//2]:.2f} max ${sizes[-1]:.2f}; "
      f"unplaceable under baseMinSize/minFunds: {unplace}; value lost to baseIncrement rounding: ${dust:.4f}")
out["pop_rounding"] = {"legs": n, "unplaceable": unplace, "dust_usd": round(dust, 4)}
json.dump(out, open(f"{ROOT}/audit2/review/inventory-report-fees/live_kucoin_check.json", "w"), indent=1)
