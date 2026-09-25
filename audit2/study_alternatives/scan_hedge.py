"""Hedge availability for the KuCoin POP token (BSC, pool
0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142).

1. Resolve the token from DexScreener (contract address, symbol, name).
2. Pull the public perpetual instrument lists of Binance USD-M futures, Bybit
   linear, OKX swaps, Bitget USDT-futures, Gate USDT futures, MEXC futures,
   KuCoin futures, Hyperliquid, Aster and look for anything named POP.
3. Pull the public spot symbol lists of the same venues (plus HTX) to see
   which venues list a POP at all, and for those that expose chain/contract
   metadata publicly (KuCoin, Gate, OKX, Bitget) whether it is the same token.
4. Margin / borrow: Binance spot exchangeInfo permissions, KuCoin
   /api/v3/margin/currencies and /api/v2/symbols isMarginEnabled, Bybit spot
   instruments marginTrading.

Public endpoints only, <= 2 req/s.  Writes hedge_raw.json.
"""
import asyncio
import json
import os
import sys
import time
from datetime import datetime, timezone

import aiohttp

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, "hedge_raw.json")
POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
UA = {"User-Agent": "arbsim-audit2/0.1 (read-only public data)"}
TO = aiohttp.ClientTimeout(total=40)


async def req(session, method, url, params=None, json_body=None, headers=None):
    h = dict(UA)
    if headers:
        h.update(headers)
    for attempt in range(3):
        try:
            async with session.request(method, url, params=params, json=json_body, headers=h, timeout=TO) as r:
                txt = await r.text()
                if r.status != 200:
                    print(f"  HTTP {r.status} {url} -> {txt[:160]}", file=sys.stderr)
                    await asyncio.sleep(1 + attempt)
                    continue
                try:
                    return json.loads(txt)
                except Exception:  # noqa: BLE001
                    return {"_text": txt[:2000]}
        except Exception as e:  # noqa: BLE001
            print(f"  error {e!r} on {url}", file=sys.stderr)
            await asyncio.sleep(1 + attempt)
    return None


def find_pop(names):
    """names: iterable of strings. Return those containing POP as a token word."""
    hits = []
    for n in names:
        if n is None:
            continue
        u = str(n).upper()
        # match POP as the base asset: POPUSDT, POP-USDT, POP_USDT, POP/USDT, POP-USDT-SWAP, POPUSDTM, "POP"
        import re
        if re.match(r"^POP([-_/]|USD|$)", u) or re.search(r"[-_/:]POP([-_/]|USD|$)", u):
            hits.append(n)
    return hits


async def main():
    t0 = time.time()
    out = {"fetched_at": datetime.now(timezone.utc).isoformat(), "pool": POOL}
    async with aiohttp.ClientSession() as s:
        # ---- 1. DexScreener ------------------------------------------------
        ds = await req(s, "GET", f"https://api.dexscreener.com/latest/dex/pairs/bsc/{POOL}")
        await asyncio.sleep(1.1)
        pair = None
        if ds and ds.get("pairs"):
            p = ds["pairs"][0]
            pair = {k: p.get(k) for k in ("chainId", "dexId", "pairAddress", "baseToken", "quoteToken", "priceUsd",
                                          "liquidity", "volume", "fdv", "marketCap", "pairCreatedAt", "priceChange")}
        out["dexscreener"] = pair
        token_addr = (pair or {}).get("baseToken", {}).get("address")
        token_sym = (pair or {}).get("baseToken", {}).get("symbol")
        print("dexscreener:", token_sym, token_addr, "liq", (pair or {}).get("liquidity"), flush=True)
        if token_addr:
            tk = await req(s, "GET", f"https://api.dexscreener.com/token-pairs/v1/bsc/{token_addr}")
            await asyncio.sleep(1.1)
            out["dexscreener_token_pairs"] = [
                {k: p.get(k) for k in ("dexId", "pairAddress", "priceUsd", "liquidity", "volume", "quoteToken")}
                for p in (tk or [])][:20] if isinstance(tk, list) else tk

        # ---- 2. Perpetual instrument lists ---------------------------------
        perps = {}

        d = await req(s, "GET", "https://fapi.binance.com/fapi/v1/exchangeInfo")
        await asyncio.sleep(0.6)
        syms = [x["symbol"] for x in (d or {}).get("symbols", [])]
        perps["binance_usdm"] = {"n": len(syms), "pop": find_pop(syms),
                                 "pop_detail": [x for x in (d or {}).get("symbols", []) if x["symbol"] in find_pop(syms)]}

        # Bybit linear (paginated)
        allb, cursor = [], ""
        for _ in range(10):
            d = await req(s, "GET", "https://api.bybit.com/v5/market/instruments-info",
                          {"category": "linear", "limit": 1000, **({"cursor": cursor} if cursor else {})})
            await asyncio.sleep(0.6)
            if not d or d.get("retCode") != 0:
                break
            allb += d["result"]["list"]
            cursor = d["result"].get("nextPageCursor") or ""
            if not cursor:
                break
        syms = [x["symbol"] for x in allb]
        perps["bybit_linear"] = {"n": len(syms), "pop": find_pop(syms),
                                 "pop_detail": [x for x in allb if x["symbol"] in find_pop(syms)]}

        d = await req(s, "GET", "https://www.okx.com/api/v5/public/instruments", {"instType": "SWAP"})
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", [])
        syms = [x["instId"] for x in lst]
        perps["okx_swap"] = {"n": len(syms), "pop": find_pop(syms),
                             "pop_detail": [x for x in lst if x["instId"] in find_pop(syms)]}

        d = await req(s, "GET", "https://api.bitget.com/api/v2/mix/market/contracts", {"productType": "USDT-FUTURES"})
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", [])
        syms = [x["symbol"] for x in lst]
        perps["bitget_usdt_futures"] = {"n": len(syms), "pop": find_pop(syms),
                                        "pop_detail": [x for x in lst if x["symbol"] in find_pop(syms)]}

        d = await req(s, "GET", "https://api.gateio.ws/api/v4/futures/usdt/contracts")
        await asyncio.sleep(0.6)
        lst = d if isinstance(d, list) else []
        syms = [x["name"] for x in lst]
        perps["gate_usdt_futures"] = {"n": len(syms), "pop": find_pop(syms),
                                      "pop_detail": [{k: x.get(k) for k in ("name", "type", "in_delisting", "funding_rate", "trade_size", "index_price", "last_price")}
                                                     for x in lst if x["name"] in find_pop(syms)]}

        d = await req(s, "GET", "https://contract.mexc.com/api/v1/contract/detail")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        syms = [x["symbol"] for x in lst]
        perps["mexc_futures"] = {"n": len(syms), "pop": find_pop(syms),
                                 "pop_detail": [{k: x.get(k) for k in ("symbol", "displayName", "state", "baseCoin", "quoteCoin", "contractSize", "maxLeverage", "apiAllowed")}
                                                for x in lst if x["symbol"] in find_pop(syms)]}

        d = await req(s, "GET", "https://api-futures.kucoin.com/api/v1/contracts/active")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        syms = [x["symbol"] for x in lst]
        perps["kucoin_futures"] = {"n": len(syms), "pop": find_pop(syms),
                                   "pop_detail": [{k: x.get(k) for k in ("symbol", "baseCurrency", "status", "multiplier", "maxLeverage", "fundingFeeRate", "openInterest", "turnoverOf24h")}
                                                  for x in lst if x["symbol"] in find_pop(syms)]}

        d = await req(s, "POST", "https://api.hyperliquid.xyz/info", json_body={"type": "meta"})
        await asyncio.sleep(0.6)
        uni = (d or {}).get("universe", []) if isinstance(d, dict) else []
        syms = [x["name"] for x in uni]
        perps["hyperliquid"] = {"n": len(syms), "pop": find_pop(syms),
                                "pop_detail": [x for x in uni if x["name"] in find_pop(syms)]}
        # Hyperliquid spot too (HIP-1 tokens)
        d = await req(s, "POST", "https://api.hyperliquid.xyz/info", json_body={"type": "spotMeta"})
        await asyncio.sleep(0.6)
        toks = (d or {}).get("tokens", []) if isinstance(d, dict) else []
        perps["hyperliquid_spot_tokens"] = {"n": len(toks), "pop": [t["name"] for t in toks if t["name"].upper().startswith("POP")]}

        # Aster (Binance-style API)
        d = await req(s, "GET", "https://fapi.asterdex.com/fapi/v1/exchangeInfo")
        await asyncio.sleep(0.6)
        syms = [x["symbol"] for x in (d or {}).get("symbols", [])] if isinstance(d, dict) else []
        perps["aster"] = {"n": len(syms), "pop": find_pop(syms), "raw_ok": bool(syms),
                          "pop_detail": [x for x in (d or {}).get("symbols", []) if x["symbol"] in find_pop(syms)] if isinstance(d, dict) else []}
        out["perps"] = perps
        for k, v in perps.items():
            print(f"perp {k}: n={v.get('n')} pop={v.get('pop')}", flush=True)

        # ---- 3. Spot listings + chain metadata -----------------------------
        spot = {}
        d = await req(s, "GET", "https://api.kucoin.com/api/v2/symbols")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        pops = [x for x in lst if x.get("baseCurrency") == "POP"]
        spot["kucoin"] = {"n": len(lst), "pop": [x["symbol"] for x in pops],
                          "detail": [{k: x.get(k) for k in ("symbol", "baseCurrency", "isMarginEnabled", "enableTrading", "feeCategory", "makerFeeCoefficient", "takerFeeCoefficient", "st")} for x in pops]}
        d = await req(s, "GET", "https://api.kucoin.com/api/v3/currencies/POP")
        await asyncio.sleep(0.6)
        spot["kucoin_currency_POP"] = (d or {}).get("data") if isinstance(d, dict) else d

        d = await req(s, "GET", "https://api.binance.com/api/v3/exchangeInfo")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("symbols", []) if isinstance(d, dict) else []
        pops = [x for x in lst if x.get("baseAsset") == "POP"]
        spot["binance"] = {"n": len(lst), "pop": [x["symbol"] for x in pops],
                           "detail": [{k: x.get(k) for k in ("symbol", "status", "isMarginTradingAllowed", "permissions", "permissionSets")} for x in pops]}

        allb, cursor = [], ""
        for _ in range(10):
            d = await req(s, "GET", "https://api.bybit.com/v5/market/instruments-info",
                          {"category": "spot", "limit": 1000, **({"cursor": cursor} if cursor else {})})
            await asyncio.sleep(0.6)
            if not d or d.get("retCode") != 0:
                break
            allb += d["result"]["list"]
            cursor = d["result"].get("nextPageCursor") or ""
            if not cursor:
                break
        pops = [x for x in allb if x.get("baseCoin") == "POP"]
        spot["bybit"] = {"n": len(allb), "pop": [x["symbol"] for x in pops], "detail": pops}

        d = await req(s, "GET", "https://www.okx.com/api/v5/public/instruments", {"instType": "SPOT"})
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        pops = [x for x in lst if x.get("baseCcy") == "POP"]
        spot["okx"] = {"n": len(lst), "pop": [x["instId"] for x in pops]}
        d = await req(s, "GET", "https://www.okx.com/api/v5/public/instruments", {"instType": "MARGIN"})
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        spot["okx_margin"] = {"n": len(lst), "pop": [x["instId"] for x in lst if x.get("baseCcy") == "POP"]}

        d = await req(s, "GET", "https://api.gateio.ws/api/v4/spot/currency_pairs")
        await asyncio.sleep(0.6)
        lst = d if isinstance(d, list) else []
        pops = [x for x in lst if x.get("base") == "POP"]
        spot["gate"] = {"n": len(lst), "pop": [x["id"] for x in pops], "detail": pops}
        d = await req(s, "GET", "https://api.gateio.ws/api/v4/spot/currencies/POP")
        await asyncio.sleep(0.6)
        spot["gate_currency_POP"] = d

        d = await req(s, "GET", "https://api.mexc.com/api/v3/exchangeInfo")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("symbols", []) if isinstance(d, dict) else []
        pops = [x for x in lst if x.get("baseAsset") == "POP"]
        spot["mexc"] = {"n": len(lst), "pop": [x["symbol"] for x in pops],
                        "detail": [{k: x.get(k) for k in ("symbol", "status", "isSpotTradingAllowed", "isMarginTradingAllowed", "fullName")} for x in pops]}

        d = await req(s, "GET", "https://api.bitget.com/api/v2/spot/public/symbols")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        pops = [x for x in lst if x.get("baseCoin") == "POP"]
        spot["bitget"] = {"n": len(lst), "pop": [x["symbol"] for x in pops], "detail": pops}
        d = await req(s, "GET", "https://api.bitget.com/api/v2/spot/public/coins", {"coin": "POP"})
        await asyncio.sleep(0.6)
        spot["bitget_coin_POP"] = (d or {}).get("data") if isinstance(d, dict) else d

        d = await req(s, "GET", "https://api.huobi.pro/v1/common/symbols")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        pops = [x for x in lst if str(x.get("base-currency", "")).lower() == "pop"]
        spot["htx"] = {"n": len(lst), "pop": [x.get("symbol") for x in pops], "detail": pops}

        out["spot"] = spot
        for k, v in spot.items():
            if isinstance(v, dict) and "pop" in v:
                print(f"spot {k}: n={v.get('n')} pop={v.get('pop')}", flush=True)

        # ---- 4. Margin / borrow ---------------------------------------------
        margin = {}
        d = await req(s, "GET", "https://api.kucoin.com/api/v3/margin/currencies", {"isIsolated": "false"})
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        margin["kucoin_cross_currencies"] = {"n": len(lst), "pop": [x for x in lst if x.get("currency") == "POP"],
                                             "sample": lst[:2], "raw_head": str(d)[:300] if not lst else None}
        d = await req(s, "GET", "https://api.kucoin.com/api/v3/margin/currencies", {"isIsolated": "true", "symbol": "POP-USDT"})
        await asyncio.sleep(0.6)
        margin["kucoin_isolated_POP"] = (d or {}).get("data") if isinstance(d, dict) else d
        d = await req(s, "GET", "https://api.kucoin.com/api/v1/isolated/symbols")
        await asyncio.sleep(0.6)
        margin["kucoin_isolated_symbols"] = {"raw_head": str(d)[:300]}
        if isinstance(d, dict) and isinstance(d.get("data"), list):
            margin["kucoin_isolated_symbols"] = {"n": len(d["data"]), "pop": [x for x in d["data"] if "POP" in str(x.get("symbol"))]}
        d = await req(s, "GET", "https://api.kucoin.com/api/v3/project/list")
        await asyncio.sleep(0.6)
        lst = (d or {}).get("data", []) if isinstance(d, dict) else []
        margin["kucoin_lending_projects"] = {"n": len(lst), "pop": [x for x in lst if x.get("currency") == "POP"],
                                             "raw_head": str(d)[:300] if not lst else None}
        # Bybit spot marginTrading field for POP (from list above)
        margin["bybit_spot_marginTrading_POP"] = [{"symbol": x["symbol"], "marginTrading": x.get("marginTrading")} for x in spot["bybit"]["detail"]]
        # Binance margin pairs (public isolated/cross listings via bapi are not stable); exchangeInfo permissions covers it
        margin["binance_spot_POP_permissions"] = spot["binance"]["detail"]
        # Aave/Venus style lending on BSC: Venus markets list (public)
        d = await req(s, "GET", "https://api.venus.io/markets/core-pool", {"chainId": 56})
        await asyncio.sleep(0.6)
        margin["venus_bsc_core_pool"] = {"raw_head": str(d)[:200] if d is not None else None}
        if isinstance(d, dict):
            res = d.get("result", d)
            items = res.get("markets", res) if isinstance(res, dict) else res
            if isinstance(items, list):
                margin["venus_bsc_core_pool"] = {"n": len(items),
                                                 "pop": [m for m in items if str(m.get("underlyingSymbol", m.get("symbol", ""))).upper() in ("POP", "VPOP")]}
        out["margin"] = margin
        for k, v in margin.items():
            print("margin", k, json.dumps(v)[:300], flush=True)

    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=1, default=str)
    print("wrote", OUT, "in %.1fs" % (time.time() - t0))


if __name__ == "__main__":
    asyncio.run(main())
