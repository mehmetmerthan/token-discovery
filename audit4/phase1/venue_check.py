"""Check the engine's fee inputs against the venues (public, keyless, tiny).

* ONE KuCoin request: GET /api/v1/market/allTickers. For the route symbols
  below, the taker fee the engine charges before the KCS discount is
  ``takerFeeRate x takerCoefficient``; compared with what audit3/engine_full
  recorded for the same routes (routes carried ``cex_taker_fee_bps``).
  USDC-USDT is included to test the ``stable_conversion_fee`` assumption (1 bps).
* FIVE eth_call fee() (selector 0xddca3f43) on concentrated pools the engine
  traded, against the ``fee_bps`` the engine used (fee_source 'declared').

    venv/Scripts/python.exe -m audit4.phase1.venue_check

Writes outputs/venue_inputs.json. No keys are read; nothing is signed.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request

OUT = os.path.join(os.path.dirname(__file__), "outputs")
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

SYMBOLS = ["POP-USDT", "Q-USDT", "QNT-USDT", "PAAL-USDT", "ANYONE-USDT", "PHA-USDT",
           "WOD-USDT", "SOON-USDT", "ACN-USDT", "XCN-USDT", "ETH-USDT", "BNB-USDT", "USDC-USDT"]

POOLS = [  # (token, chain, address)
    ("POP", "bsc", "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"),
    ("Q", "bsc", "0x8Bafe0bdD3eB9ae0539f5B32e771C1a72A189b7f"),
    ("WOD", "bsc", "0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4"),
    ("QNT", "ethereum", "0x24EE2c6B9597F035088CDa8575E9D5e15a84B9DF"),
    ("ANYONE", "ethereum", "0xc593Fe9193B745447e86b45eA0Bf62565eE030cc"),
]
RPC = {"bsc": "https://bsc-rpc.publicnode.com", "ethereum": "https://ethereum-rpc.publicnode.com"}


def _get(url: str, data: bytes | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers={
        "User-Agent": "arbsim-audit4-phase1", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def engine_route_fees() -> dict:
    report = json.load(open(os.path.join(ROOT, "audit3", "engine_full", "report.json"),
                            encoding="utf-8"))
    out = {}
    for t in report["tokens"]:
        for rt in t["all_routes"]:
            out.setdefault(rt["cex_symbol"], rt["cex_taker_fee_bps"])
            if rt.get("bridge_symbol"):
                out.setdefault(rt["bridge_symbol"], rt["bridge_taker_fee_bps"])
            p = rt["pool"]
            out.setdefault("pool:" + p["pair_address"].lower(), p["fee_bps"])
    return out


def main() -> None:
    engine = engine_route_fees()
    result = {"checked_at_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
              "kucoin": [], "pools": []}
    data = _get("https://api.kucoin.com/api/v1/market/allTickers")
    tickers = {t["symbol"]: t for t in data["data"]["ticker"]}
    classes = {}
    for t in tickers.values():
        if t["symbol"].endswith("-USDT"):
            classes[t.get("takerCoefficient")] = classes.get(t.get("takerCoefficient"), 0) + 1
    result["usdt_markets_by_taker_coefficient"] = classes
    for sym in SYMBOLS:
        t = tickers.get(sym)
        if t is None:
            result["kucoin"].append({"symbol": sym, "listed": False})
            continue
        rate = float(t["takerFeeRate"])
        coef = float(t["takerCoefficient"])
        venue_bps = rate * coef * 1e4
        result["kucoin"].append({
            "symbol": sym, "takerFeeRate": t["takerFeeRate"], "takerCoefficient": t["takerCoefficient"],
            "makerFeeRate": t.get("makerFeeRate"), "makerCoefficient": t.get("makerCoefficient"),
            "venue_taker_bps_before_kcs": round(venue_bps, 4),
            "venue_taker_bps_after_kcs": round(venue_bps * 0.8, 4),
            "engine_full_taker_bps_before_kcs": engine.get(sym),
            "match": engine.get(sym) is None or abs(engine[sym] - venue_bps) < 1e-6,
        })
    for token, chain, address in POOLS:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                           "params": [{"to": address, "data": "0xddca3f43"}, "latest"]}).encode()
        try:
            answer = _get(RPC[chain], body)
            raw = answer.get("result")
            fee_bps = int(raw, 16) / 100.0 if raw and raw != "0x" else None
            err = answer.get("error")
        except Exception as exc:  # noqa: BLE001
            fee_bps, err = None, str(exc)
        used = engine.get("pool:" + address.lower())
        result["pools"].append({"token": token, "chain": chain, "address": address,
                                "chain_fee_bps": fee_bps, "engine_fee_bps": used,
                                "match": fee_bps is not None and used is not None
                                and abs(fee_bps - used) < 1e-9, "error": err})
        time.sleep(0.5)
    os.makedirs(OUT, exist_ok=True)
    with open(os.path.join(OUT, "venue_inputs.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, indent=1)
    print(json.dumps(result, indent=1))


if __name__ == "__main__":
    main()
