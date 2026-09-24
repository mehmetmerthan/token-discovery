"""Per-hit perp snapshot: price, funding (now + 30 d history), volume, OI, depth."""

import json
import time
from concurrent.futures import ThreadPoolExecutor

from common import depth_within, f, get

NOW_MS = int(time.time() * 1000)
DAY_MS = 86_400_000


def lv(levels, pi=0, qi=1):
    out = []
    for x in levels or []:
        if isinstance(x, dict):
            out.append((f(x["p"]), f(x["s"])))
        else:
            out.append((f(x[pi]), f(x[qi])))
    return [(p, q) for p, q in out if p and q]


def _win(pairs, days):
    cut = NOW_MS - days * DAY_MS
    p = [(t, r) for t, r in pairs if t >= cut]
    if len(p) < 2:
        return None
    ts = [t for t, _ in p]
    rs = [r for _, r in p]
    span_d = (ts[-1] - ts[0]) / DAY_MS
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]))
    med_gap_h = gaps[len(gaps) // 2] / 3_600_000
    srt = sorted(rs)
    med = srt[len(srt) // 2]
    return {"n": len(rs), "span_d": round(span_d, 1),
            "ann": sum(rs) / span_d * 365 if span_d > 0.5 else None,
            "ann_median": med * 24 / med_gap_h * 365,
            "share_pos": round(sum(r > 0 for r in rs) / len(rs), 2), "min": min(rs), "max": max(rs)}


def hist_stats(times_ms, rates):
    """Funding actually settled over the last 7 and 30 days.

    ``ann`` sums every settlement and scales the covered span to a year, so a
    change of interval (HTX moved AKE between 1 h, 3 h and 12 h) is counted
    correctly; ``ann_median`` shows the typical settlement without the spikes."""
    pairs = sorted((int(t), r) for t, r in zip(times_ms, rates) if t and r is not None)
    seen, uniq = set(), []
    for t, r in pairs:
        if t not in seen:
            seen.add(t)
            uniq.append((t, r))
    ts = [t for t, _ in uniq if t >= NOW_MS - 2 * DAY_MS]
    gaps = sorted(b - a for a, b in zip(ts, ts[1:]))
    return {"interval_h_recent": round(gaps[len(gaps) // 2] / 3_600_000, 2) if gaps else None,
            "d7": _win(uniq, 7), "d30": _win(uniq, 30)}


def binance(h):
    s = h["symbol"]
    b = "https://fapi.binance.com"
    pi = get(b + "/fapi/v1/premiumIndex", {"symbol": s})
    t = get(b + "/fapi/v1/ticker/24hr", {"symbol": s})
    oi = get(b + "/fapi/v1/openInterest", {"symbol": s})
    info = get(b + "/fapi/v1/fundingInfo")
    interval = 8
    if isinstance(info, list):
        for x in info:
            if x.get("symbol") == s:
                interval = x.get("fundingIntervalHours", 8)
    dp = get(b + "/fapi/v1/depth", {"symbol": s, "limit": 500})
    hist = get(b + "/fapi/v1/fundingRate", {"symbol": s, "startTime": NOW_MS - 30 * DAY_MS, "limit": 1000})
    price = f(pi.get("markPrice"))
    return dict(price=price, last=f(t.get("lastPrice")), rate=f(pi.get("lastFundingRate")), interval_h=interval,
                vol_usd=f(t.get("quoteVolume")), oi_usd=(f(oi.get("openInterest")) or 0) * (price or 0),
                bids=lv(dp.get("bids")), asks=lv(dp.get("asks")), mult=1.0,
                hist=hist_stats([x["fundingTime"] for x in hist], [f(x["fundingRate"]) for x in hist]) if isinstance(hist, list) else {})


def bybit(h):
    s = h["symbol"]
    b = "https://api.bybit.com/v5/market"
    t = get(b + "/tickers", {"category": "linear", "symbol": s})["result"]["list"][0]
    dp = get(b + "/orderbook", {"category": "linear", "symbol": s, "limit": 500})["result"]
    hist = get(b + "/funding/history", {"category": "linear", "symbol": s, "limit": 200})["result"]["list"]
    while hist and int(hist[-1]["fundingRateTimestamp"]) > NOW_MS - 30 * DAY_MS:
        more = get(b + "/funding/history", {"category": "linear", "symbol": s, "limit": 200,
                                            "endTime": int(hist[-1]["fundingRateTimestamp"]) - 1})["result"]["list"]
        if not more:
            break
        hist += more
    interval = (f(h["raw"].get("fundingInterval")) or 480) / 60
    return dict(price=f(t["markPrice"]), last=f(t["lastPrice"]), rate=f(t["fundingRate"]), interval_h=interval,
                vol_usd=f(t["turnover24h"]), oi_usd=f(t["openInterestValue"]),
                bids=lv(dp["b"]), asks=lv(dp["a"]), mult=1.0,
                hist=hist_stats([int(x["fundingRateTimestamp"]) for x in hist], [f(x["fundingRate"]) for x in hist]))


def okx(h):
    s = h["symbol"]
    b = "https://www.okx.com/api/v5"
    ctval = f(h["raw"]["ctVal"])
    t = get(b + "/market/ticker", {"instId": s})["data"][0]
    fr = get(b + "/public/funding-rate", {"instId": s})["data"][0]
    oi = get(b + "/public/open-interest", {"instType": "SWAP", "instId": s})["data"][0]
    mk = get(b + "/public/mark-price", {"instType": "SWAP", "instId": s})["data"][0]
    dp = get(b + "/market/books", {"instId": s, "sz": 400})["data"][0]
    hist = get(b + "/public/funding-rate-history", {"instId": s, "limit": 100})["data"]
    while hist and int(hist[-1]["fundingTime"]) > NOW_MS - 30 * DAY_MS:
        more = get(b + "/public/funding-rate-history", {"instId": s, "limit": 100, "after": hist[-1]["fundingTime"]})["data"]
        if not more:
            break
        hist += more
    interval = (int(fr["nextFundingTime"]) - int(fr["fundingTime"])) / 3_600_000
    last = f(t["last"])
    return dict(price=f(mk["markPx"]), last=last, rate=f(fr["fundingRate"]), interval_h=interval,
                vol_usd=f(t["volCcy24h"]) * last, oi_usd=f(oi["oiUsd"]),
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=ctval,
                hist=hist_stats([int(x["fundingTime"]) for x in hist], [f(x["realizedRate"] or x["fundingRate"]) for x in hist]))


def gate(h):
    s = h["symbol"]
    b = "https://api.gateio.ws/api/v4/futures/usdt"
    c = get(b + "/contracts/" + s)
    t = get(b + "/tickers", {"contract": s})[0]
    dp = get(b + "/order_book", {"contract": s, "limit": 200})
    hist = get(b + "/funding_rate", {"contract": s, "limit": 1000})
    mult = f(c["quanto_multiplier"])
    price = f(t["mark_price"])
    return dict(price=price, last=f(t["last"]), rate=f(c["funding_rate"]), interval_h=c["funding_interval"] / 3600,
                vol_usd=f(t.get("volume_24h_quote")), oi_usd=f(t["total_size"]) * mult * price,
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=mult,
                hist=hist_stats([x["t"] * 1000 for x in hist], [f(x["r"]) for x in hist]) if isinstance(hist, list) else {})


def mexc(h):
    s = h["symbol"]
    b = "https://contract.mexc.com/api/v1/contract"
    mult = f(h["raw"]["contractSize"])
    t = get(b + "/ticker", {"symbol": s})["data"]
    fr = get(b + "/funding_rate/" + s)["data"]
    dp = get(b + "/depth/" + s, {"limit": 200})["data"]
    hist = []
    for page in range(1, 5):
        chunk = get(b + "/funding_rate/history", {"symbol": s, "page_num": page, "page_size": 100})["data"]["resultList"]
        hist += chunk
        if not chunk or chunk[-1]["settleTime"] < NOW_MS - 30 * DAY_MS:
            break
    price = f(t["fairPrice"])
    return dict(price=price, last=f(t["lastPrice"]), rate=f(fr["fundingRate"]), interval_h=fr.get("collectCycle"),
                vol_usd=f(t["amount24"]), oi_usd=f(t["holdVol"]) * mult * price,
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=mult,
                hist=hist_stats([x["settleTime"] for x in hist], [f(x["fundingRate"]) for x in hist]))


def bitget(h):
    s = h["symbol"]
    b = "https://api.bitget.com/api/v2/mix/market"
    t = get(b + "/ticker", {"symbol": s, "productType": "USDT-FUTURES"})["data"][0]
    fr = get(b + "/current-fund-rate", {"symbol": s, "productType": "USDT-FUTURES"})["data"][0]
    dp = get(b + "/merge-depth", {"symbol": s, "productType": "usdt-futures", "limit": "max"})["data"]
    hist = []
    for page in range(1, 5):
        chunk = get(b + "/history-fund-rate", {"symbol": s, "productType": "usdt-futures", "pageSize": 100, "pageNo": page})["data"]
        hist += chunk
        if not chunk or int(chunk[-1]["fundingTime"]) < NOW_MS - 30 * DAY_MS:
            break
    price = f(t["markPrice"])
    return dict(price=price, last=f(t["lastPr"]), rate=f(fr["fundingRate"]), interval_h=f(fr.get("fundingRateInterval")),
                vol_usd=f(t["usdtVolume"]), oi_usd=f(t["holdingAmount"]) * price,
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=1.0,
                hist=hist_stats([int(x["fundingTime"]) for x in hist], [f(x["fundingRate"]) for x in hist]))


def kucoinf(h):
    s = h["symbol"]
    b = "https://api-futures.kucoin.com/api/v1"
    c = get(b + "/contracts/" + s)["data"]
    dp = get(b + "/level2/snapshot", {"symbol": s})["data"]
    hist = []
    for k in range(6):
        chunk = get(b + "/contract/funding-rates", {"symbol": s, "from": NOW_MS - (k + 1) * 5 * DAY_MS, "to": NOW_MS - k * 5 * DAY_MS})
        hist += chunk.get("data") or []
    mult = f(c["multiplier"])
    price = f(c["markPrice"])
    return dict(price=price, last=f(c["lastTradePrice"]), rate=f(c["fundingFeeRate"]),
                interval_h=c["fundingRateGranularity"] / 3_600_000,
                vol_usd=f(c["turnoverOf24h"]), oi_usd=f(c["openInterest"]) * mult * price,
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=mult,
                hist=hist_stats([x["timepoint"] for x in hist], [f(x["fundingRate"]) for x in hist]))


def htx(h):
    s = h["symbol"]
    b = "https://api.hbdm.com"
    mult = f(h["raw"]["contract_size"])
    t = get(b + "/linear-swap-ex/market/detail/merged", {"contract_code": s})["tick"]
    fr = get(b + "/linear-swap-api/v1/swap_funding_rate", {"contract_code": s})["data"]
    oi = get(b + "/linear-swap-api/v1/swap_open_interest", {"contract_code": s})["data"][0]
    dp = get(b + "/linear-swap-ex/market/depth", {"contract_code": s, "type": "step0"})["tick"]
    hist = []
    for page in range(1, 10):
        chunk = get(b + "/linear-swap-api/v1/swap_historical_funding_rate", {"contract_code": s, "page_size": 50, "page_index": page})["data"]["data"]
        hist += chunk
        if not chunk or int(chunk[-1]["funding_time"]) < NOW_MS - 30 * DAY_MS:
            break
    hs = hist_stats([int(x["funding_time"]) for x in hist], [f(x["realized_rate"] or x["funding_rate"]) for x in hist])
    last = f(t["close"])
    return dict(price=last, last=last, rate=f(fr["funding_rate"]), interval_h=hs.get("interval_h_recent"),
                vol_usd=f(t.get("trade_turnover")), oi_usd=f(oi.get("value")),
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=mult,
                hist=hist_stats([int(x["funding_time"]) for x in hist], [f(x["realized_rate"] or x["funding_rate"]) for x in hist]))


def bingx(h):
    s = h["symbol"]
    b = "https://open-api.bingx.com/openApi/swap/v2/quote"
    pi = get(b + "/premiumIndex", {"symbol": s})["data"]
    t = get(b + "/ticker", {"symbol": s})["data"]
    oi = get(b + "/openInterest", {"symbol": s})["data"]
    dp = get(b + "/depth", {"symbol": s, "limit": 1000})["data"]
    hist = get(b + "/fundingRate", {"symbol": s, "limit": 1000})["data"]
    hs = hist_stats([int(x["fundingTime"]) for x in hist], [f(x["fundingRate"]) for x in hist])
    return dict(price=f(pi["markPrice"]), last=f(t["lastPrice"]), rate=f(pi["lastFundingRate"]),
                interval_h=hs.get("interval_h_recent"),
                vol_usd=f(t["quoteVolume"]), oi_usd=f(oi["openInterest"]),
                bids=lv(dp["bids"]), asks=lv(dp["asks"]), mult=1.0, hist=hs, _raw_depth_sample=(dp["bids"][:2], dp["asks"][:2]))


FUN = dict(binance=binance, bybit=bybit, okx=okx, gate=gate, mexc=mexc, bitget=bitget, kucoinf=kucoinf, htx=htx, bingx=bingx)


def kucoin_spot():
    d = get("https://api.kucoin.com/api/v1/market/allTickers", save="kucoin_alltickers.json")
    return {x["symbol"].split("-")[0]: x for x in d["data"]["ticker"] if x["symbol"].endswith("-USDT")}


def run(h):
    try:
        r = FUN[h["venue"]](h)
    except Exception as e:  # noqa: BLE001
        return {**{k: h[k] for k in ("venue", "token", "symbol", "status")}, "error": repr(e)}
    bids, asks = r.pop("bids"), r.pop("asks")
    mult = r["mult"]
    r["bid"], r["ask"] = (bids[0][0] if bids else None), (asks[0][0] if asks else None)
    r["levels"] = (len(bids), len(asks))
    for pct in (0.5, 1, 2):
        r[f"depth_{pct}"] = depth_within(bids, asks, pct, mult)
    return {**{k: h[k] for k in ("venue", "token", "symbol", "base", "status")}, **r}


def main():
    hits = json.load(open("hits.json"))
    spot = kucoin_spot()
    with ThreadPoolExecutor(8) as ex:
        res = list(ex.map(run, hits))
    for r in res:
        k = spot.get(r["token"])
        kmid = (f(k["buy"]) + f(k["sell"])) / 2 if k else None
        r["kucoin_mid"] = kmid
        r["kucoin_vol_usd"] = f(k["volValue"]) if k else None
        if r.get("price") and kmid:
            r["dev_vs_kucoin_pct"] = (r["price"] / kmid - 1) * 100
            r["last_dev_pct"] = (r["last"] / kmid - 1) * 100 if r.get("last") else None
        if r.get("rate") is not None and r.get("interval_h"):
            r["rate_8h"] = r["rate"] * 8 / r["interval_h"]
            r["ann_now"] = r["rate"] * 24 / r["interval_h"] * 365
    json.dump(res, open("perps.json", "w"), indent=1, default=str)
    def pct(x):
        return "n/a" if x is None else format(x, "+.1%")

    def dep(x):
        return None if x[0] is None else tuple(round(v) for v in x)

    for r in sorted(res, key=lambda x: (x["token"], x["venue"])):
        if "error" in r:
            print(r["token"], r["venue"], r["symbol"], r["status"], "ERROR", r["error"])
            continue
        h = r["hist"]
        d7, d30 = h.get("d7") or {}, h.get("d30") or {}
        print(f"{r['token']:8} {r['venue']:8} {r['symbol']:18} st={r['status']} px={r['price']:.6g} dev={r.get('dev_vs_kucoin_pct', float('nan')):+.2f}% "
              f"int={r['interval_h']}h rate={r['rate']:+.5%} 8h={r.get('rate_8h') or 0:+.5%} annNow={pct(r.get('ann_now'))} "
              f"7d={pct(d7.get('ann'))}/med{pct(d7.get('ann_median'))} 30d={pct(d30.get('ann'))}/med{pct(d30.get('ann_median'))} span30={d30.get('span_d')} pos30={d30.get('share_pos')} min30={d30.get('min')} "
              f"vol=${r['vol_usd'] or 0:,.0f} oi=${r['oi_usd'] or 0:,.0f} d0.5={dep(r['depth_0.5'])} d1={dep(r['depth_1'])} lv={r['levels']}")


if __name__ == "__main__":
    main()
