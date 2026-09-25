"""Stream out/venues_day1.jsonl once and write compact extracts.

Nothing under out/ is touched.  Outputs (all under audit2/review/scanner/):

* rows.jsonl      one compact record per route row (the fields the audit needs)
* samples.jsonl   the sample summary rows, verbatim
* universes.jsonl per universe: version, ts, rejections, gas, args, markets,
                  and per route a compact pool-fee state (no full pool blobs)
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

SRC = Path(r"C:\Projects\Finance\token-discovery\out\venues_day1.jsonl")
OUT = Path(r"C:\Projects\Finance\token-discovery\audit2\review\scanner")

KEEP = (
    "sample", "ts", "universe", "route_id", "direction", "venue", "symbol", "base", "chain", "token",
    "identity", "transfers", "withdraw_fee_usd", "vol24h_usd", "cex_bid", "cex_ask", "book_bid",
    "book_ask", "book_ts", "other_venues_mid", "cex_vs_other_venues_bps", "cex_vs_same_symbol_bps",
    "taker_fee_bps", "fee_source", "pool", "dex", "labels", "counter", "counter_usd",
    "counter_usd_source", "liquidity_usd", "dex_fee_bps", "dex_fee_source", "bridge_bps", "tax_buy",
    "tax_sell", "tax_source", "blocked", "gas_usd", "gas_source", "impact_model", "dex_price_feed",
    "dex_price", "dex_price_source", "raw_gap_bps", "raw_gap_bps_book", "cex_depth_usd_within_gap",
    "cex_depth_usd_profitable", "best_size", "best_net_usd", "best_net_bps", "pending_confirm",
    "pending_reason", "open", "taking_levels",
)


def main() -> None:
    rows_out = (OUT / "rows.jsonl").open("w", encoding="utf-8")
    samples_out = (OUT / "samples.jsonl").open("w", encoding="utf-8")
    universes_out = (OUT / "universes.jsonl").open("w", encoding="utf-8")
    counts = {"route": 0, "sample": 0, "universe": 0, "bad": 0}
    with SRC.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                counts["bad"] += 1
                continue
            kind = row.get("type")
            if kind == "route":
                counts["route"] += 1
                rec = {k: row.get(k) for k in KEEP}
                sizes = row.get("sizes") or {}
                rec["sizes"] = {
                    k: (None if v is None else {
                        "filled_usd": v.get("filled_usd"), "net_usd": v.get("net_usd"),
                        "net_bps": v.get("net_bps"), "capped": v.get("capped"),
                        "extrapolated": v.get("extrapolated", False), "cex_vwap": v.get("cex_vwap"),
                        "cex_levels": v.get("cex_levels")})
                    for k, v in sizes.items()
                }
                confirm = row.get("confirm") if isinstance(row.get("confirm"), dict) else {}
                rec["confirm"] = {k: confirm.get(k) for k in (
                    "kind", "feed_vs_chain_bps", "quote_size_usd", "quote_scale", "quote_router", "quote",
                    "chain_read", "jupiter", "jupiter_size_usd", "jupiter_scale", "jupiter_impact",
                    "chain_price_usd") if k in confirm}
                rows_out.write(json.dumps(rec, separators=(",", ":")) + "\n")
            elif kind == "sample":
                counts["sample"] += 1
                samples_out.write(json.dumps(row, separators=(",", ":")) + "\n")
            elif kind == "universe":
                counts["universe"] += 1
                routes = []
                for r in row.get("routes") or []:
                    pool = r.get("pool") or {}
                    routes.append({
                        "route_id": r.get("route_id"), "venue": r.get("venue"), "symbol": r.get("symbol"),
                        "base": r.get("base"), "chain": r.get("chain"), "token_address": r.get("token_address"),
                        "identity": r.get("identity"), "deposit": r.get("deposit"), "withdraw": r.get("withdraw"),
                        "delayed": r.get("delayed"), "withdraw_fee_token": r.get("withdraw_fee_token"),
                        "taker_fee": r.get("taker_fee"), "fee_source": r.get("fee_source"),
                        "vol_usd": r.get("vol_usd"), "pool_key": r.get("pool_key"), "transfers": r.get("transfers"),
                        "identity_note": r.get("identity_note"),
                        "pair_address": pool.get("pair_address"), "dex_id": pool.get("dex_id"),
                        "labels": pool.get("labels"), "counter_symbol": pool.get("counter_symbol"),
                        "counter_kind": pool.get("counter_kind"), "liquidity_usd": pool.get("liquidity_usd"),
                        "price_usd": pool.get("price_usd"), "fee_bps": pool.get("fee_bps"),
                        "fee_source_pool": pool.get("fee_source"),
                        "fee_resolution_tried": pool.get("fee_resolution_tried"), "chain_kind": pool.get("chain_kind"),
                    })
                universes_out.write(json.dumps({
                    "version": row.get("version"), "ts": row.get("ts"), "venue_errors": row.get("venue_errors"),
                    "markets": row.get("markets"), "rejections": row.get("rejections"), "gas": row.get("gas"),
                    "args": row.get("args"), "routes": routes,
                }, separators=(",", ":")) + "\n")
    for f in (rows_out, samples_out, universes_out):
        f.close()
    print(counts)


if __name__ == "__main__":
    main()
