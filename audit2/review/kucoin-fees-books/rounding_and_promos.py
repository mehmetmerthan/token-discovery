"""Two live checks the engine's fee/size handling depends on (2 public requests).

1. Order-size rounding: the simulator never rounds a CEX fill to the
   market's baseIncrement nor checks baseMinSize/minFunds.  Replay every
   real1 CEX leg against today's /api/v2/symbols rules and price the
   difference.
2. Zero-fee promotions: fees_from_ticker() returns None when makerFeeRate
   is 0, which throws away the taker rate too.  Count live USDT tickers
   where that happens.
"""

from __future__ import annotations

import json
import math
import sys
import time
import urllib.request
from decimal import Decimal, ROUND_FLOOR
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from arbsim.exchanges.kucoin import fees_from_ticker  # noqa: E402

BASE = "https://api.kucoin.com"
HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[2]


def get(path: str) -> dict:
    req = urllib.request.Request(BASE + path, headers={"User-Agent": "arbsim-audit/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        body = resp.read()
    time.sleep(0.5)
    return json.loads(body)


def floor_to(value: float, step: str) -> float:
    step_d = Decimal(step)
    return float((Decimal(repr(value)) / step_d).to_integral_value(rounding=ROUND_FLOOR) * step_d)


def main() -> int:
    symbols = {r["symbol"]: r for r in get("/api/v2/symbols")["data"]}
    tickers = {r["symbol"]: r for r in get("/api/v1/market/allTickers")["data"]["ticker"]}

    # ---- 1. rounding replay over runs/real1/trades.jsonl -----------------
    rows = [json.loads(line) for line in open(ROOT / "runs/real1/trades.jsonl", encoding="utf-8")]
    total_value_shift = 0.0
    below_min = []
    per_token: dict[str, list[float]] = {}
    n_legs = 0
    for row in rows:
        route = row["route_id"].split("|")
        symbol = route[3].split("+")[0]
        rules = symbols.get(symbol)
        if rules is None:
            continue
        for leg in row["legs"]:
            if leg["leg"] == "cex_market_buy_token":
                qty, price, usd = leg["token_out"], leg["average_price"], leg["usd_out"]
            elif leg["leg"] == "cex_market_sell_token":
                qty, price, usd = leg["token_in"], leg["average_price"], leg["usd_in"]
            else:
                continue
            n_legs += 1
            floored = floor_to(qty, rules["baseIncrement"])
            shift = (qty - floored) * price  # value of the dust the venue would not have traded
            total_value_shift += shift
            per_token.setdefault(row["token"], []).append(shift)
            if floored < float(rules["baseMinSize"]) or usd < float(rules["minFunds"]) or usd < float(rules["quoteMinSize"]):
                below_min.append((row["token"], leg["leg"], qty, usd))
    print("1. order-size rounding replay on runs/real1 (%d CEX token legs, %d trades)" % (n_legs, len(rows)))
    print("   legs below baseMinSize / minFunds / quoteMinSize: %d" % len(below_min))
    for token, shifts in sorted(per_token.items()):
        print("   %-9s legs %3d  dust value total $%.4f  max $%.4f" % (token, len(shifts), sum(shifts), max(shifts)))
    print("   total value of unrounded dust over the run: $%.4f (gross $69.68)" % total_value_shift)
    for s in ("POP-USDT", "UB-USDT", "HANA-USDT", "AKE-USDT", "MUBARAK-USDT"):
        r = symbols[s]
        px = float(tickers[s]["last"])
        print("   %-13s baseMinSize=%s (=$%.4f) baseIncrement=%s (=$%.4f) minFunds=%s quoteMinSize=%s priceLimitRate=%s"
              % (s, r["baseMinSize"], float(r["baseMinSize"]) * px, r["baseIncrement"],
                 float(r["baseIncrement"]) * px, r["minFunds"], r["quoteMinSize"], r["priceLimitRate"]))

    # ---- 2. zero-fee promotions vs fees_from_ticker --------------------
    zero_maker = [(s, t.get("makerFeeRate"), t.get("takerFeeRate"), t.get("takerCoefficient"))
                  for s, t in tickers.items() if s.endswith("-USDT") and float(t.get("makerFeeRate") or 0) <= 0]
    zero_taker = [(s, t.get("makerFeeRate"), t.get("takerFeeRate"))
                  for s, t in tickers.items() if s.endswith("-USDT") and float(t.get("takerFeeRate") or 0) <= 0]
    print("\n2. live USDT tickers with makerFeeRate <= 0: %d %s" % (len(zero_maker), zero_maker[:10]))
    print("   live USDT tickers with takerFeeRate <= 0: %d %s" % (len(zero_taker), zero_taker[:10]))
    dropped = [s for s, *_ in zero_maker if fees_from_ticker(tickers[s]) is None and float(tickers[s].get("takerFeeRate") or 0) > 0]
    print("   markets whose published taker fee fees_from_ticker() discards because maker is 0: %d %s" % (len(dropped), dropped[:10]))
    # feeCategory in /v2/symbols vs takerCoefficient in the ticker, across all markets
    mismatch = [(s, r.get("feeCategory"), tickers[s].get("takerCoefficient")) for s, r in symbols.items()
                if s in tickers and str(r.get("feeCategory")) != str(tickers[s].get("takerCoefficient"))]
    print("   /v2/symbols.feeCategory != ticker.takerCoefficient: %d of %d %s" % (len(mismatch), len(symbols), mismatch[:10]))
    disabled_but_ticked = [s for s, r in symbols.items() if not r.get("enableTrading") and s in tickers]
    print("   symbols with enableTrading=false that still have a ticker row: %d %s" % (len(disabled_but_ticked), disabled_but_ticked[:8]))
    json.dump({"zero_maker": zero_maker, "zero_taker": zero_taker, "dropped": dropped, "mismatch": mismatch,
               "disabled_but_ticked": disabled_but_ticked, "rounding_dust_usd": total_value_shift,
               "below_min": below_min}, open(HERE / "rounding_and_promos.json", "w"), indent=1)
    return 0


if __name__ == "__main__":
    sys.exit(main())
