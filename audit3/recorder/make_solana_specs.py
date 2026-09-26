"""Recorder specs for KuCoin's Solana routes (a blind spot of the engine).

    python audit3/recorder/make_solana_specs.py audit3/discover_allchains/routes.json \
        audit3/candidates/specs_solana.json

The mint is the contract address KuCoin itself publishes for the token on
Solana (/api/v3/currencies, read from the engine's discovery cache). The
recorder prices these routes from Jupiter's USD price every 5 s, so a
triangular route (token/SOL pool) is recorded in USD terms; its SOL-USDT
exchange leg is not recorded, and its taker fee (class 1, 10 bps before the
KCS discount) is added to the pool fee so the shortcut does not flatter it.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def main(src: str, dst: str) -> None:
    url = "https://api.kucoin.com/api/v3/currencies"
    cache = ROOT / "data" / "cache" / f"{hashlib.sha256(url.encode()).hexdigest()[:32]}.json"
    cur = {c["currency"]: c for c in json.loads(cache.read_text())["data"]}
    routes = [r for r in json.loads(Path(src).read_text())["routes"] if r["pool"]["chain"] == "solana"]
    specs, missing = [], []
    for r in routes:
        mint = None
        for ch in (cur.get(r["token"]) or {}).get("chains") or []:
            if (ch.get("chainId") or "").lower() in ("sol", "solana", "spl"):
                mint = (ch.get("contractAddress") or "").strip() or None
        if not mint:
            missing.append(r["route_id"])
            continue
        tri = r["strategy"] == "triangular"
        fee = float(r["pool"]["fee_bps"]) + (float(r.get("bridge_taker_fee_bps") or 10.0) * 0.8 if tri else 0.0)
        specs.append({
            "route_id": r["route_id"], "venue": "kucoin", "symbol": r["cex_symbol"], "bridge_symbol": None,
            "token": r["token"], "strategy": "two_point", "recorded_as_usd": tri, "chain": "solana",
            "pool": r["pool"]["pair_address"], "dex": r["pool"]["dex"], "base_address": mint,
            "quote_usd": "peg", "fee_bps": fee, "tvl_usd": r["pool"]["liquidity_usd"],
            "cex_taker_fee_bps": r["cex_taker_fee_bps"], "bridge_taker_fee_bps": 0.0, "discount": 0.2,
            "max_notional_usd": None, "needs_stable_conversion": False, "source": "solana_blind_spot",
            "depth_status": "jupiter_price_only",
        })
    Path(dst).write_text(json.dumps(specs, indent=1))
    print(f"{len(specs)} Solana spec(s) -> {dst}; {len(missing)} without a KuCoin-published mint: {missing}")


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
