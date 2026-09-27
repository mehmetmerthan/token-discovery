"""C11 re-check: gross funding carry (long spot, short perpetual) on BTC, ETH, SOL
over the last 179 days, from Bybit's public funding history. Read-only."""
import json
import time
import urllib.request


def get(u):
    return json.loads(urllib.request.urlopen(urllib.request.Request(u, headers={"User-Agent": "audit3"}), timeout=25).read())


def main():
    end = int(time.time() * 1000)
    start = end - 179 * 86400 * 1000
    aprs = []
    for sym in ("BTCUSDT", "ETHUSDT", "SOLUSDT"):
        rates, e = {}, end
        while e > start:
            j = get(f"https://api.bybit.com/v5/market/funding/history?category=linear&symbol={sym}"
                    f"&startTime={start}&endTime={e}&limit=200")
            rows = j["result"]["list"]
            if not rows:
                break
            for r in rows:
                rates[int(r["fundingRateTimestamp"])] = float(r["fundingRate"])
            e = min(int(r["fundingRateTimestamp"]) for r in rows) - 1
            time.sleep(0.3)
        vals = [v for t, v in rates.items() if t >= start]
        apr = sum(vals) * 365 / 179 * 100
        aprs.append(apr)
        print(f"Bybit {sym}: {len(vals)} funding payments in 179 days, sum {sum(vals) * 100:.3f}% -> {apr:.2f}% APR gross")
    print(f"equal weight: {sum(aprs) / len(aprs):.2f}% APR gross, before spot and perp fees and margin cost")


if __name__ == "__main__":
    main()
