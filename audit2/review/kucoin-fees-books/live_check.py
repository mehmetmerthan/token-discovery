"""Live, read-only check of KuCoin's public API against what arbsim parses.

Public endpoints only, <= 3 requests a second (a 0.5 s sleep between calls).
Writes live_check.json next to this file and prints a summary.
"""

from __future__ import annotations

import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

BASE = "https://api.kucoin.com"
HERE = Path(__file__).resolve().parent
SYMBOLS = ["POP-USDT", "HANA-USDT", "UB-USDT", "AKE-USDT", "MUBARAK-USDT", "BNB-USDT"]
CURRENCIES = ["POP", "HANA", "UB", "AKE", "MUBARAK", "BNB", "USDT", "KCS", "COQ", "AIOZ"]


def get(path: str, params: dict | None = None) -> tuple[dict, float, float]:
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "arbsim-audit/1.0", "Accept": "application/json"})
    t0 = time.time()
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read()
    t1 = time.time()
    time.sleep(0.5)
    return json.loads(body), t0, t1


def main() -> int:
    out: dict = {"ran_at": time.time()}

    # 0. clock offset
    payload, t0, t1 = get("/api/v1/timestamp")
    server_ms = int(payload["data"])
    local_mid_ms = (t0 + t1) / 2 * 1000
    out["clock_offset_ms_local_minus_server"] = local_mid_ms - server_ms
    print(f"clock: local - server = {local_mid_ms - server_ms:+.0f} ms (rtt {1000*(t1-t0):.0f} ms)")

    # 1. allTickers: fee fields per symbol
    payload, _, _ = get("/api/v1/market/allTickers")
    tickers = {row["symbol"]: row for row in payload["data"]["ticker"]}
    out["tickers"] = {s: tickers.get(s) for s in SYMBOLS}
    print("\nallTickers fee fields:")
    for s in SYMBOLS:
        t = tickers.get(s)
        if t is None:
            print(f"  {s}: MISSING")
            continue
        keys = ["takerFeeRate", "makerFeeRate", "takerCoefficient", "makerCoefficient", "buy", "sell", "last", "volValue"]
        print("  " + s + ": " + ", ".join(f"{k}={t.get(k)!r}" for k in keys))
    # class distribution over USDT markets
    dist: dict[str, int] = {}
    for s, t in tickers.items():
        if s.endswith("-USDT"):
            c = str(t.get("takerCoefficient"))
            dist[c] = dist.get(c, 0) + 1
    out["usdt_taker_coefficient_distribution"] = dist
    print(f"  USDT markets by takerCoefficient: {dist}")
    missing_fee = [s for s, t in tickers.items() if s.endswith("-USDT") and not t.get("takerFeeRate")]
    out["usdt_markets_missing_takerFeeRate"] = missing_fee
    print(f"  USDT markets with no takerFeeRate in ticker: {len(missing_fee)} {missing_fee[:10]}")

    # 2. v2 symbols and 3. v1 symbols (what the engine calls)
    payload_v2, _, _ = get("/api/v2/symbols")
    v2 = {row["symbol"]: row for row in payload_v2["data"]}
    payload_v1, _, _ = get("/api/v1/symbols")
    v1 = {row["symbol"]: row for row in payload_v1["data"]}
    out["symbols_v2"] = {s: v2.get(s) for s in SYMBOLS}
    out["symbols_v1"] = {s: v1.get(s) for s in SYMBOLS}
    print("\n/api/v2/symbols order rules:")
    for s in SYMBOLS:
        r = v2.get(s)
        if r is None:
            print(f"  {s}: MISSING")
            continue
        keys = ["baseMinSize", "quoteMinSize", "baseIncrement", "quoteIncrement", "priceIncrement",
                "minFunds", "priceLimitRate", "feeCurrency", "feeCategory", "makerFeeCoefficient",
                "takerFeeCoefficient", "enableTrading", "st", "callauctionIsEnabled"]
        print("  " + s + ": " + ", ".join(f"{k}={r.get(k)!r}" for k in keys if k in r))
    diffs = {}
    for s in SYMBOLS:
        a, b = v1.get(s) or {}, v2.get(s) or {}
        d = {k: (a.get(k), b.get(k)) for k in set(a) | set(b) if a.get(k) != b.get(k)}
        if d:
            diffs[s] = d
    out["v1_vs_v2_symbol_diffs"] = diffs
    print(f"  v1 vs v2 field differences for the six symbols: {diffs if diffs else 'none'}")
    # do fee coefficients in v2/symbols agree with the ticker?
    disagreements = []
    for s, r in v2.items():
        t = tickers.get(s)
        if t is None or "takerFeeCoefficient" not in r:
            continue
        if str(r.get("takerFeeCoefficient")) != str(t.get("takerCoefficient")):
            disagreements.append((s, r.get("takerFeeCoefficient"), t.get("takerCoefficient")))
    out["symbol_vs_ticker_coefficient_disagreements"] = disagreements
    print(f"  symbols.takerFeeCoefficient != ticker.takerCoefficient: {len(disagreements)} {disagreements[:10]}")

    # 4. currencies
    payload, _, _ = get("/api/v3/currencies")
    cur = {row["currency"]: row for row in payload["data"]}
    out["currencies"] = {c: cur.get(c) for c in CURRENCIES}
    print("\n/api/v3/currencies chain rows:")
    for c in CURRENCIES:
        row = cur.get(c)
        if row is None:
            print(f"  {c}: MISSING")
            continue
        for ch in row.get("chains") or []:
            keys = ["chainName", "chainId", "contractAddress", "isDepositEnabled", "isWithdrawEnabled",
                    "withdrawalMinSize", "withdrawalMinFee", "withdrawFeeRate", "depositMinSize",
                    "withdrawPrecision", "confirms", "preConfirms", "maxWithdraw", "maxDeposit"]
            print("  " + c + ": " + ", ".join(f"{k}={ch.get(k)!r}" for k in keys if k in ch))
    pct_fee = [(c, ch.get("chainId"), ch.get("withdrawFeeRate")) for c, row in cur.items()
               for ch in (row.get("chains") or []) if ch.get("withdrawFeeRate") not in (None, "", "0", "0.0", 0)]
    out["currencies_with_withdrawFeeRate"] = pct_fee
    print(f"  chains with a percentage withdrawFeeRate: {len(pct_fee)} {pct_fee[:15]}")
    all_chain_ids = sorted({ch.get("chainId") for row in cur.values() for ch in (row.get("chains") or [])})
    out["all_chain_ids"] = all_chain_ids

    # 5. order book snapshots: sequence/time parsing and snapshot lag
    out["books"] = {}
    for sym in ["POP-USDT", "BNB-USDT"]:
        samples = []
        for _ in range(5):
            payload, t0, t1 = get("/api/v1/market/orderbook/level2_100", {"symbol": sym})
            data = payload.get("data") or {}
            samples.append({
                "local_ms": (t0 + t1) / 2 * 1000,
                "rtt_ms": (t1 - t0) * 1000,
                "time": data.get("time"),
                "time_type": type(data.get("time")).__name__,
                "sequence": data.get("sequence"),
                "sequence_type": type(data.get("sequence")).__name__,
                "n_bids": len(data.get("bids") or []),
                "n_asks": len(data.get("asks") or []),
                "best_bid": (data.get("bids") or [[None]])[0],
                "best_ask": (data.get("asks") or [[None]])[0],
                "code": payload.get("code"),
            })
        out["books"][sym] = samples
        print(f"\nlevel2_100 {sym}:")
        for s in samples:
            lag = s["local_ms"] - out["clock_offset_ms_local_minus_server"] - int(s["time"]) if s["time"] else None
            print(f"  code={s['code']} time={s['time']!r}({s['time_type']}) seq={s['sequence']!r}({s['sequence_type']}) "
                  f"levels={s['n_bids']}/{s['n_asks']} bid={s['best_bid']} ask={s['best_ask']} "
                  f"snapshot_lag_ms={lag:+.0f} rtt={s['rtt_ms']:.0f}")
        # level2_20 for comparison
        payload, t0, t1 = get("/api/v1/market/orderbook/level2_20", {"symbol": sym})
        d20 = payload.get("data") or {}
        out["books"][sym + "_l20"] = {"time": d20.get("time"), "sequence": d20.get("sequence"),
                                      "local_ms": (t0 + t1) / 2 * 1000}
        print(f"  level2_20 time={d20.get('time')} seq={d20.get('sequence')}")

    # 6. market stats for POP (also carries fee fields)
    payload, _, _ = get("/api/v1/market/stats", {"symbol": "POP-USDT"})
    out["stats_POP"] = payload.get("data")
    d = payload.get("data") or {}
    print(f"\nmarket/stats POP-USDT: takerFeeRate={d.get('takerFeeRate')} takerCoefficient={d.get('takerCoefficient')} "
          f"makerFeeRate={d.get('makerFeeRate')} makerCoefficient={d.get('makerCoefficient')}")

    (HERE / "live_check.json").write_text(json.dumps(out, indent=1, default=str), encoding="utf-8")
    print(f"\nwrote {HERE / 'live_check.json'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
