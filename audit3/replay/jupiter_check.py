"""Is Jupiter's aggregate price, which the recorder uses as the Solana pool
price, a price anyone can trade at?

    python audit3/replay/jupiter_check.py --mints MINT1,MINT2,... --duration 18000 \
        [--sizes 100,300] [--pause 10] [--with-price] --out audit3/replay/results/jupiter_check.jsonl

Rotating over the mints, per sample and size: a keyless Jupiter quote for
USDC -> token (ExactIn, $size) and, right after, token -> USDC for exactly
the tokens that quote returned: the executable buy price, the executable
sell price and the round trip, at the moment. Each sample is later matched
to the recorder's aggregate price for the same mint at the same second
(audit3/replay/jupiter_match.py). The replay prices a Solana swap at the
aggregate price, 30 bps assumed pool fee and synthetic half-TVL slippage;
if the executable prices sit further from the aggregate price than that,
the replay's Solana edge is overstated by the difference.

Pacing: one request every ``--pause`` s (default 10 s: 0.1 req/s, so with
the recorder's 0.4 req/s of price reads the keyless 0.5 req/s is kept);
``--with-price`` adds one price read per sample (only when the recorder is
not running). Decimals come once per mint from the public Solana RPC.
Read-only; nothing is signed or sent.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request

PRICE = "https://lite-api.jup.ag/price/v3?ids={ids}"
QUOTE = ("https://lite-api.jup.ag/swap/v1/quote?inputMint={i}&outputMint={o}&amount={a}"
         "&slippageBps=50&restrictIntermediateTokens=true")
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
SOLANA_RPC = "https://api.mainnet-beta.solana.com"


def get(url: str, pause: float):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=20).read())
    except Exception as exc:  # noqa: BLE001
        return {"_error": repr(exc)[:160]}
    finally:
        time.sleep(pause)


def decimals(mint: str) -> int | None:
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [mint]}).encode()
    req = urllib.request.Request(SOLANA_RPC, data=body, headers={"Content-Type": "application/json",
                                                                 "User-Agent": "audit3/1.0"})
    try:
        j = json.loads(urllib.request.urlopen(req, timeout=20).read())
        return int(j["result"]["value"]["decimals"])
    except Exception:  # noqa: BLE001
        return None
    finally:
        time.sleep(0.5)


def labels(q: dict) -> list:
    return [r.get("swapInfo", {}).get("label") for r in q.get("routePlan", [])]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--mints", required=True)
    ap.add_argument("--duration", type=float, default=3600.0)
    ap.add_argument("--sizes", default="100,300")
    ap.add_argument("--pause", type=float, default=10.0)
    ap.add_argument("--with-price", action="store_true")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    mints = [m for m in args.mints.split(",") if m]
    sizes = [float(s) for s in args.sizes.split(",")]
    dec = {m: decimals(m) for m in mints}
    print("decimals", dec, flush=True)
    end = time.time() + args.duration
    n = 0
    with open(args.out, "a", encoding="utf-8") as fh:
        while time.time() < end:
            for mint in mints:
                if time.time() >= end:
                    break
                if dec.get(mint) is None:
                    continue
                for usd in sizes:
                    rec = {"mint": mint, "usd": usd, "decimals": dec[mint]}
                    if args.with_price:
                        p = get(PRICE.format(ids=mint), args.pause)
                        rec["price_v3"] = float(((p or {}).get(mint) or {}).get("usdPrice") or 0) or None
                    rec["t_buy"] = time.time()
                    qb = get(QUOTE.format(i=USDC_MINT, o=mint, a=int(usd * 1e6)), args.pause)
                    if "outAmount" not in qb:
                        rec["buy_error"] = str(qb)[:160]
                        fh.write(json.dumps(rec) + "\n")
                        fh.flush()
                        print(f"{mint[:8]} ${usd:.0f} buy failed: {rec['buy_error'][:100]}", flush=True)
                        continue
                    raw = int(qb["outAmount"])
                    tokens = raw / 10 ** dec[mint]
                    rec.update(tokens=tokens, buy_px=usd / tokens if tokens else None,
                               buy_impact_pct=qb.get("priceImpactPct"), buy_route=labels(qb))
                    rec["t_sell"] = time.time()
                    qs = get(QUOTE.format(i=mint, o=USDC_MINT, a=raw), args.pause)
                    if "outAmount" in qs:
                        back = int(qs["outAmount"]) / 1e6
                        rec.update(usdc_back=back, sell_px=back / tokens if tokens else None,
                                   round_trip_bps=(back / usd - 1.0) * 1e4,
                                   sell_impact_pct=qs.get("priceImpactPct"), sell_route=labels(qs))
                    else:
                        rec["sell_error"] = str(qs)[:160]
                    fh.write(json.dumps(rec) + "\n")
                    fh.flush()
                    n += 1
                    rt = rec.get("round_trip_bps")
                    print(f"{time.strftime('%H:%M:%S', time.gmtime(rec['t_buy']))} {mint[:8]} ${usd:.0f} "
                          f"round trip {rt:+.0f} bps" if rt is not None else f"{mint[:8]} ${usd:.0f} sell failed",
                          flush=True)
    print(f"{n} samples", flush=True)


if __name__ == "__main__":
    main()
