"""Solana trigger test (audit4): when a KuCoin/Gate/HTX/... book and Jupiter's
aggregate price disagree by more than the costs, what do executable Jupiter
quotes say -- at the trigger, and again 2 s later, when a swap sent at the
trigger would land?

Adapted from audit3/replay/jupiter_triggered.py (reviewed); changes:
* the decision is this audit's own (audit4/replay4/market.py): synthetic
  half-TVL pool at the aggregate price, the venue's taker fee after its
  discount, the pool fee, gas $0.02; it fires at a marginal edge above
  TRIGGER_BPS (10 bps, below the engine's 30 bps margin, so the analysis
  can apply any threshold afterwards); size = the profit-maximising size on
  that model, $10-$300;
* every trigger takes two quotes of the same trade: at the trigger (q1) and
  at trigger + 2.0 s (q2, the landing proxy), with the exchange book (top 10)
  saved at the trigger, at q1's return and at q2's return;
* every second in which the rule fires is counted per route (episodes =
  runs of consecutive firing seconds), so sampled quotes can be scaled to the
  day's openings;
* aggregate prices polled every 10 s in chunks of 50 mints, sharing the
  keyless budget (one request per 2.2 s overall, <= 0.45 req/s).

Read-only: nothing is signed or sent.

    venv/Scripts/python.exe audit4/solana/trigger.py --specs audit4/candidates/week_solana.json \
        --duration 43200 --out audit4/solana/day1.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from pathlib import Path

import aiohttp

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "audit4" / "recorder"))
sys.path.insert(0, str(ROOT / "audit4" / "replay4"))
sys.path.insert(0, str(ROOT))
from record import KucoinBooks  # noqa: E402
from ws_venues import WsBooks  # noqa: E402
from market import Costs, Pool, best_size, marginal_edge, price_buy_cex, price_buy_dex  # noqa: E402

log = logging.getLogger("trigger")
PRICE = "https://lite-api.jup.ag/price/v3"
QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
TRIGGER_BPS = 10.0
MAX_TRADE = 300.0
MIN_TRADE = 10.0
GAS_USD = 0.02
QUOTE_GAP = 2.2
PRICE_EVERY = 10.0
ROUTE_GAP = 20.0
ROUTE_GAP_BUSY = 120.0
BUSY_AFTER = 30
LAND_S = 2.0


class Budget:
    def __init__(self, gap: float) -> None:
        self.gap = gap
        self.last = 0.0
        self.lock = asyncio.Lock()
        self.n = 0

    async def wait(self) -> None:
        async with self.lock:
            now = time.time()
            if now - self.last < self.gap:
                await asyncio.sleep(self.gap - (now - self.last))
            self.last = time.time()
            self.n += 1


async def prices_loop(session, mints, latest, budget, stop):
    while not stop.is_set():
        started = time.time()
        for i in range(0, len(mints), 50):
            await budget.wait()
            try:
                async with session.get(PRICE, params={"ids": ",".join(mints[i:i + 50])},
                                       timeout=aiohttp.ClientTimeout(total=10)) as r:
                    j = await r.json(content_type=None)
                for mint, v in (j or {}).items():
                    if isinstance(v, dict) and v.get("usdPrice"):
                        latest[mint] = (float(v["usdPrice"]), time.time())
            except Exception as exc:  # noqa: BLE001
                log.debug("price failed %r", exc)
        await asyncio.sleep(max(0.0, PRICE_EVERY - (time.time() - started)))


async def decimals_of(session, mints):
    out = {}
    for m in mints:
        for url in ("https://api.mainnet-beta.solana.com", "https://solana-rpc.publicnode.com"):
            try:
                async with session.post(url, json={"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply",
                                                   "params": [m]}, timeout=aiohttp.ClientTimeout(total=15)) as r:
                    j = await r.json(content_type=None)
                out[m] = int(j["result"]["value"]["decimals"])
                break
            except Exception as exc:  # noqa: BLE001
                log.warning("decimals for %s via %s failed: %r", m, url, exc)
        await asyncio.sleep(0.5)
    return out


async def quote(session, budget, inp, out, amount):
    await budget.wait()
    t = time.time()
    try:
        async with session.get(QUOTE, params={"inputMint": inp, "outputMint": out, "amount": str(int(amount)),
                                              "slippageBps": "50", "restrictIntermediateTokens": "true"},
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            j = await r.json(content_type=None)
    except Exception as exc:  # noqa: BLE001
        j = {"_error": repr(exc)[:160]}
    if isinstance(j, dict):
        j["_sent"] = t
        j["_got"] = time.time()
    return j


def decide(spec, book, usd):
    """Marginal edge on (book, aggregate price); size by this audit's model."""
    _, bids, asks, _ = book
    if not bids or not asks or bids[0][0] >= asks[0][0] or usd <= 0:
        return None
    fee = float(spec["fee_bps"]) / 1e4
    taker = float(spec["cex_taker_fee_bps"]) / 1e4 * (1 - float(spec.get("discount", 0.2)))
    tvl = float(spec.get("tvl_usd") or 0.0)
    if tvl <= 0:
        return None
    rb = tvl / 2.0 / usd
    pool = Pool(rb, rb * usd, fee)
    c = Costs(cex_fee=taker, gas_usd=GAS_USD)
    best = None
    for direction in ("buy_cex", "buy_dex"):
        e = marginal_edge(direction, bids, asks, pool, c, False)
        if e * 1e4 <= TRIGGER_BPS:
            continue
        px = asks[0][0] if direction == "buy_cex" else bids[0][0]
        side = asks if direction == "buy_cex" else bids
        q_hi = min(MAX_TRADE / px, sum(s for _, s in side))
        q_lo = MIN_TRADE / px
        if q_hi < q_lo:
            continue
        fn = (lambda q: price_buy_cex(asks, pool, c, q)) if direction == "buy_cex" else \
            (lambda q: price_buy_dex(bids, pool, c, q))
        q, leg = best_size(fn, q_lo, q_hi)
        if leg.feasible and (best is None or e > best[1]):
            best = (direction, e, q, leg, taker)
    return best


def top(levels, n=10):
    return [[p, s] for p, s in levels[:n]]


async def run_trigger(session, budget, s, dec, book_src, d, px_used, fh, extra=None):
    direction, edge, q, leg, taker = d
    t0 = time.time()
    b0 = book_src.latest.get(s["symbol"])
    rec = {"t": t0, "route": s["route_id"], "venue": s["venue"], "symbol": s["symbol"],
           "mint": s["base_address"], "direction": direction, "edge_bps": round(edge * 1e4, 2),
           "qty": q, "notional": round(leg.usd_in, 4), "model_profit": round(leg.profit, 5),
           "agg_price": px_used[0], "agg_age": round(t0 - px_used[1], 2), "taker": taker,
           "book0": [top(b0[1]), top(b0[2]), b0[0], b0[3]] if b0 else None, **(extra or {})}
    if direction == "buy_cex":
        # sell q tokens for USDC on Jupiter; exchange buys them
        amt = q * 10 ** dec
        q1 = await quote(session, budget, s["base_address"], USDC, amt)
    else:
        amt = leg.usd_in * 1e6
        q1 = await quote(session, budget, USDC, s["base_address"], amt)
    b1 = book_src.latest.get(s["symbol"])
    wait = t0 + LAND_S - time.time()
    if wait > 0:
        await asyncio.sleep(wait)
    if direction == "buy_cex":
        q2 = await quote(session, budget, s["base_address"], USDC, amt)
    else:
        q2 = await quote(session, budget, USDC, s["base_address"], amt)
    b2 = book_src.latest.get(s["symbol"])
    for k, qq in (("q1", q1), ("q2", q2)):
        if isinstance(qq, dict) and "outAmount" in qq:
            out = int(qq["outAmount"]) / (1e6 if direction == "buy_cex" else 10 ** dec)
            rec[k] = {"out": out, "sent": qq.get("_sent"), "got": qq.get("_got"),
                      "impact": qq.get("priceImpactPct"),
                      "hops": len(qq.get("routePlan") or []),
                      "labels": [((x.get("swapInfo") or {}).get("label")) for x in (qq.get("routePlan") or [])][:4]}
        else:
            rec[k] = {"error": str(qq)[:200]}
    rec["amount_in_units"] = amt
    rec["book1"] = [top(b1[1]), top(b1[2]), b1[0], b1[3]] if b1 else None
    rec["book2"] = [top(b2[1]), top(b2[2]), b2[0], b2[3]] if b2 else None
    fh.write(json.dumps(rec) + "\n")
    fh.flush()


async def main_async(args):
    specs = [s for s in json.loads(Path(args.specs).read_text(encoding="utf-8"))
             if s.get("chain") == "solana" and s.get("strategy", "two_point") == "two_point"]
    if args.routes:
        want = {x.strip() for x in Path(args.routes).read_text(encoding="utf-8").splitlines() if x.strip()}
        specs = [s for s in specs if s["route_id"] in want]
    mints = sorted({s["base_address"] for s in specs})
    by_venue: dict = {}
    for s in specs:
        by_venue.setdefault(s["venue"], set()).add(s["symbol"])
    stop = asyncio.Event()
    budget = Budget(QUOTE_GAP)
    px: dict = {}
    last_q: dict = {}
    quoted: dict = {}
    firing: dict = {}   # route -> [seconds firing, episodes, in_episode]
    out = Path(args.out)
    counts_path = out.with_suffix(".counts.json")
    async with aiohttp.ClientSession(headers={"User-Agent": "audit4/1.0"}) as session:
        decs = await decimals_of(session, mints)
        specs = [s for s in specs if s["base_address"] in decs]
        print(f"{len(specs)} route(s) on {len(mints)} mint(s); venues {sorted(by_venue)}", flush=True)
        books = {}
        tasks = []
        for venue, syms in by_venue.items():
            kb = KucoinBooks(session, sorted(syms)) if venue == "kucoin" else WsBooks(session, venue, sorted(syms))
            books[venue] = kb
            tasks.append(asyncio.create_task(kb.run(stop)))
        tasks.append(asyncio.create_task(prices_loop(session, mints, px, budget, stop)))
        end = time.time() + args.duration
        pending = set()
        last_counts = time.time()
        with open(out, "a", encoding="utf-8") as fh:
            while time.time() < end:
                t0 = time.time()
                for s in specs:
                    rid = s["route_id"]
                    f = firing.setdefault(rid, [0, 0, False, 0.0])
                    book = books[s["venue"]].latest.get(s["symbol"])
                    p = px.get(s["base_address"])
                    if not book or not p or t0 - p[1] > 25 or t0 - book[3] > 120:
                        f[2] = False
                        continue
                    d = decide(s, book, p[0])
                    if d is None:
                        f[2] = False
                        continue
                    f[0] += 1
                    if not f[2]:
                        f[1] += 1
                        f[2] = True
                        f[3] = t0
                    gap = ROUTE_GAP if quoted.get(rid, 0) < BUSY_AFTER else ROUTE_GAP_BUSY
                    if t0 - last_q.get(rid, 0.0) < gap or len(pending) >= 2:
                        continue
                    last_q[rid] = t0
                    quoted[rid] = quoted.get(rid, 0) + 1
                    task = asyncio.create_task(run_trigger(session, budget, s, decs[s["base_address"]],
                                                           books[s["venue"]], d, p, fh,
                                                           {"episode": f[1], "episode_age_s": round(t0 - f[3], 1)}))
                    pending.add(task)
                    task.add_done_callback(pending.discard)
                if time.time() - last_counts > 60:
                    last_counts = time.time()
                    counts_path.write_text(json.dumps({"t": time.time(), "requests": budget.n,
                                                       "firing": firing, "quoted": quoted}), encoding="utf-8")
                await asyncio.sleep(max(0.0, 1.0 - (time.time() - t0)))
            for task in list(pending):
                try:
                    await asyncio.wait_for(task, 15)
                except Exception:  # noqa: BLE001
                    pass
        stop.set()
        for t in tasks:
            t.cancel()
        counts_path.write_text(json.dumps({"t": time.time(), "requests": budget.n, "firing": firing,
                                           "quoted": quoted, "done": True}), encoding="utf-8")
    print(f"{sum(quoted.values())} triggers, {budget.n} Jupiter requests", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True)
    ap.add_argument("--routes", default=None, help="file of route ids to keep")
    ap.add_argument("--duration", type=float, default=3600.0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
