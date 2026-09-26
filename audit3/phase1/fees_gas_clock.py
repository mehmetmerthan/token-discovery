"""Phase 1: KuCoin fee classes, gas prices and clock skew, from public data.

* fees: one allTickers call; for every route the engine simulates, the
  class fee (takerFeeRate x takerCoefficient) and the KCS-discounted rate
  the engine charges (x 0.8), against what routes_at_start.jsonl says the
  engine adopted.
* gas: eth_gasPrice on each chain the engine trades, priced at 150k gas and
  the native token's KuCoin mid, against the engine's static fallback table.
* clock: KuCoin /api/v1/timestamp against the local clock, five times, so
  the book ages the engine run logs can be read correctly.

Read-only; about ten requests in total.
"""

from __future__ import annotations

import json
import statistics
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RPCS = {
    "bsc": "https://bsc-dataseed1.bnbchain.org",
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "base": "https://mainnet.base.org",
    "arbitrum": "https://arb1.arbitrum.io/rpc",
    "optimism": "https://mainnet.optimism.io",
}
NATIVE = {"bsc": "BNB", "ethereum": "ETH", "base": "ETH", "arbitrum": "ETH", "optimism": "ETH"}
TABLE = {"ethereum": 0.05, "bsc": 0.006, "arbitrum": 0.031, "base": 0.023, "optimism": 0.03}


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def rpc(url: str, method: str, params=None):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params or []}).encode()
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                          "User-Agent": "audit3/1.0"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())["result"]


def main() -> None:
    skews = []
    for _ in range(5):
        t0 = time.time()
        server = get("https://api.kucoin.com/api/v1/timestamp")["data"] / 1000.0
        t1 = time.time()
        skews.append((server - (t0 + t1) / 2, t1 - t0))
        time.sleep(0.3)
    print("clock: KuCoin minus local, seconds (round trip):",
          ", ".join(f"{s:+.3f} ({rt:.3f})" for s, rt in skews))
    print(f"       median skew {statistics.median(s for s, _ in skews):+.3f} s\n")

    tickers = {t["symbol"]: t for t in get("https://api.kucoin.com/api/v1/market/allTickers")["data"]["ticker"]}
    routes = [json.loads(l) for l in open(ROOT / "audit3/engine_full/routes_at_start.jsonl")]
    mism = 0
    classes = {}
    print(f"{'route':62} {'class':>5} {'venue bps':>9} {'engine bps':>10} {'x0.8':>6}")
    for r in routes:
        for sym, key in ((r["cex_symbol"], "cex_taker_fee_bps"), (r.get("bridge_symbol"), "bridge_taker_fee_bps")):
            if not sym:
                continue
            t = tickers.get(sym) or {}
            rate = float(t.get("takerFeeRate") or 0)
            coef = float(t.get("takerCoefficient") or 1)
            venue = rate * coef * 1e4
            engine = float(r.get(key) or 0)
            classes[sym] = coef
            flag = "" if abs(venue - engine) < 0.01 else "  <-- differs"
            mism += bool(flag)
            if key == "cex_taker_fee_bps":
                print(f"{r['route_id'][:62]:62} {coef:5.0f} {venue:9.2f} {engine:10.2f} {venue * 0.8:6.2f}{flag}")
    cc = {}
    for c in classes.values():
        cc[c] = cc.get(c, 0) + 1
    all_usdt = [t for s, t in tickers.items() if s.endswith("-USDT")]
    dist = {}
    for t in all_usdt:
        c = float(t.get("takerCoefficient") or 1)
        dist[c] = dist.get(c, 0) + 1
    rates = {float(t.get("takerFeeRate") or 0) for t in all_usdt}
    makers_eq = sum(1 for t in all_usdt if t.get("makerFeeRate") == t.get("takerFeeRate")
                    and t.get("makerCoefficient") == t.get("takerCoefficient"))
    print(f"\n{mism} route fee(s) differ from the venue; route markets by class {cc}")
    print(f"all {len(all_usdt)} USDT markets by taker class {dict(sorted(dist.items()))}; "
          f"base taker rates seen {sorted(rates)}; maker == taker on {makers_eq}")

    print("\ngas: eth_gasPrice x 150,000 x native mid (KuCoin)")
    for chain, url in RPCS.items():
        try:
            wei = int(rpc(url, "eth_gasPrice"), 16)
        except Exception as exc:  # noqa: BLE001
            print(f"  {chain:9} read failed: {exc}")
            continue
        t = tickers.get(f"{NATIVE[chain]}-USDT") or {}
        mid = 0.5 * (float(t.get("buy") or 0) + float(t.get("sell") or 0))
        usd = wei * 150_000 / 1e18 * mid
        print(f"  {chain:9} {wei / 1e9:10.4f} gwei  native ${mid:,.2f}  swap ${usd:.5f}  "
              f"(table ${TABLE[chain]:.3f})")


if __name__ == "__main__":
    main()
