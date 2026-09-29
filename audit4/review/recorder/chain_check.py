"""Independent re-read of a handful of recorded pools on chain NOW (read-only eth_call, public RPCs).

Does not reuse the recorder's code: separate eth_calls (no Multicall3), price from both sqrtPriceX96 and
the tick for V3/V4, token order and decimals read here, Solidly/Camelot stable flags probed. Compares with
the last recorded row (end of audit3/recordings/b2b) and with KuCoin's current level-1 mid (public REST,
<= 2 req/s).

    venv/Scripts/python.exe audit4/review/recorder/chain_check.py
"""
from __future__ import annotations

import json
import os
import time
import urllib.request
from pathlib import Path

for k in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(k, None)

ROOT = Path(__file__).resolve().parents[3]
RPC = {"bsc": "https://bsc-rpc.publicnode.com", "ethereum": "https://ethereum-rpc.publicnode.com",
       "base": "https://base-rpc.publicnode.com", "arbitrum": "https://arbitrum-one-rpc.publicnode.com",
       "optimism": "https://optimism-rpc.publicnode.com", "avalanche": "https://avalanche-c-chain-rpc.publicnode.com"}
STATEVIEW = "0x7fFE42C4a5DEeA5b0feC41C94C136Cf115597227"
ROUTES = [
    "4STOCK|two_point|bsc:pancakeswap:0x2Fe13112|4STOCK-USDT",
    "LINK|triangular|ethereum:uniswap:0xb2b56189|LINK-USDT+ETH-USDT",
    "USDS|two_point|ethereum:uniswap:0x3b1b1f2e|USDS-USDT",
    "VVV|triangular|base:aerodrome:0x01784ef3|VVV-USDT+ETH-USDT",
    "SPK|two_point|ethereum:uniswap:0xcba24593|SPK-USDT",
    "SPK|triangular|ethereum:uniswap:0x39f748f2|SPK-USDT+ETH-USDT",
    "gate:BOBA_USDT:ethereum",
    "PENDLE|triangular|arbitrum:camelot:0xBfCa4230|PENDLE-USDT+ETH-USDT",
    "QI|triangular|avalanche:traderjoe:0x27745168|QI-USDT+AVAX-USDT",
    "kucoin:GMT-USDT:bsc",
    "bingx:TOWER-USDT:base",
    "AIXBT|triangular|base:uniswap:0x7464850C|AIXBT-USDT+VIRTUAL-USDT",
    "mexc:VISTAUSDT:ethereum",
    "mexc:AIDOGEUSDT:arbitrum",
]
SEL = {"token0": "0dfe1681", "token1": "d21220a7", "decimals": "313ce567", "slot0": "3850c7bd",
       "getReserves": "0902f1ac", "stable": "22be3de1", "stableSwap": "9e548b7f", "symbol": "95d89b41"}


def post(url, body):
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "audit4-review"})
    return json.loads(urllib.request.urlopen(req, timeout=20).read())


def call(chain, to, data):
    time.sleep(0.25)
    j = post(RPC[chain], {"jsonrpc": "2.0", "id": 1, "method": "eth_call", "params": [{"to": to, "data": "0x" + data}, "latest"]})
    return j.get("result")


def word(res, i=0):
    return int(res[2 + 64 * i: 2 + 64 * (i + 1)], 16)


def sword(res, i):
    v = word(res, i)
    return v - (1 << 256) if v >> 255 else v


def kucoin_mid(sym):
    time.sleep(0.6)
    req = urllib.request.Request(f"https://api.kucoin.com/api/v1/market/orderbook/level1?symbol={sym}",
                                 headers={"User-Agent": "audit4-review"})
    d = json.loads(urllib.request.urlopen(req, timeout=15).read()).get("data") or {}
    if not d.get("bestBid"):
        return None
    return 0.5 * (float(d["bestBid"]) + float(d["bestAsk"]))


def last_row(rec: Path, rid: str):
    name = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in rid)[:150]
    p = rec / "rows" / f"{name}.jsonl"
    with p.open("rb") as fh:
        fh.seek(max(0, p.stat().st_size - 400_000))
        lines = fh.read().split(b"\n")
    for line in reversed(lines):
        try:
            return json.loads(line)
        except Exception:  # noqa: BLE001
            continue
    return None


def main():
    specs = {s["route_id"]: s for s in json.loads((ROOT / "audit3/recordings/b2b/specs.json").read_text())}
    out = []
    for rid in ROUTES:
        s = specs[rid]
        ch = s["chain"]
        r = {"route": rid, "chain": ch, "dex": s["dex"]}
        try:
            if len(s["pool"]) == 66:
                res = call(ch, STATEVIEW, "c815641c" + s["pool"][2:])
                sq, tick = word(res, 0), sword(res, 1)
                t0, t1 = s["v4_currency0"], s["v4_currency1"]
                d0 = 18 if int(t0, 16) == 0 else word(call(ch, t0, SEL["decimals"]))
                d1 = word(call(ch, t1, SEL["decimals"]))
                kind = "v4"
            else:
                t0 = "0x" + call(ch, s["pool"], SEL["token0"])[-40:]
                t1 = "0x" + call(ch, s["pool"], SEL["token1"])[-40:]
                d0 = word(call(ch, t0, SEL["decimals"]))
                d1 = word(call(ch, t1, SEL["decimals"]))
                s0 = None
                try:
                    s0 = call(ch, s["pool"], SEL["slot0"])
                except Exception:  # noqa: BLE001
                    s0 = None
                if s0 and len(s0) >= 130:
                    kind = "v3"
                    sq, tick = word(s0, 0), sword(s0, 1)
                else:
                    kind = "v2"
                    rv = call(ch, s["pool"], SEL["getReserves"])
                    r0, r1 = word(rv, 0) / 10 ** d0, word(rv, 1) / 10 ** d1
                    for flag in ("stable", "stableSwap"):
                        try:
                            f = call(ch, s["pool"], SEL[flag])
                            if f and len(f) >= 66:
                                r[flag] = bool(word(f))
                        except Exception:  # noqa: BLE001
                            pass
            if kind in ("v3", "v4"):
                p_sqrt = (sq / 2 ** 96) ** 2 * 10 ** (d0 - d1)
                p_tick = 1.0001 ** tick * 10 ** (d0 - d1)
                p10 = p_sqrt
                r["tick_vs_sqrt_bps"] = round((p_tick / p_sqrt - 1) * 1e4, 2)
            else:
                p10 = r1 / r0
            base_is0 = t0.lower() == s["base_address"].lower()
            price = p10 if base_is0 else 1 / p10
            r.update({"kind": kind, "token0": t0, "token1": t1, "d0": d0, "d1": d1, "base_is0": base_is0,
                      "price_in_quote_now": price})
            last = last_row(ROOT / "audit3/recordings/b2b", rid)
            if last:
                r["recorded_spot_last"] = last["spot"]
                r["recorded_t_last"] = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(last["t"]))
                r["now_over_recorded"] = round(price / last["spot"], 4)
                r["recorded_ref_over_mid"] = round(last["reference"] / (0.5 * (last["bid"] + last["ask"])), 4)
            ku_sym = s["symbol"] if s["venue"] == "kucoin" else f"{s['token']}-USDT"
            mid = kucoin_mid(ku_sym)
            bridge = 1.0
            if s["strategy"] == "triangular":
                bsym = s.get("bridge_symbol") or ""
                bsym = {"ETHUSDT": "ETH-USDT", "ETH_USDT": "ETH-USDT", "BNBUSDT": "BNB-USDT"}.get(bsym, bsym)
                bridge = kucoin_mid(bsym) if bsym else None
            if mid and bridge:
                r["kucoin_mid_now"] = mid
                r["pool_usd_now_over_kucoin_mid"] = round(price * bridge / mid, 4)
        except Exception as exc:  # noqa: BLE001
            r["error"] = repr(exc)[:200]
        print(json.dumps(r))
        out.append(r)
    (Path(__file__).parent / "chain_check_out.json").write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
