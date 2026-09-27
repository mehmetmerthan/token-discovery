"""Triggered test of the Solana routes: when a route's gap opens by the
replay's own rule, what does an executable Jupiter quote say it was worth?

    python audit3/replay/jupiter_triggered.py --specs audit3/recordings/b1/specs.json \
        --routes id1,id2,... --duration 43200 --out audit3/replay/results/jupiter_triggered.jsonl

The recorder priced a Solana route's pool at Jupiter's aggregate USD price
(refreshed about every 5 s) and the replay traded against that price with a
synthetic half-TVL pool; random-time quotes (jupiter_check.py) showed the
aggregate price is not the executable mid. Trades fire exactly when the
aggregate price disagrees with the exchange, so the question is conditional:

* exchange books from the public websockets (the recorder's classes);
* Jupiter's aggregate price for all the routes' mints, one request per 5 s;
* every second, per route, the replay's decision rule on (book, price):
  break-even = exchange taker fee after the discount + 30 bps assumed pool
  fee + synthetic slippage at the size + gas, plus the 30 bps margin; buy on
  the exchange if the ask is under price x (1 - spread), buy on Jupiter if
  the bid is over price x (1 + spread); size = what crosses, <= $300;
* on a trigger (at most one quote per 2.2 s overall, one per route per 20 s,
  one per route per 2 min once a route has been quoted 30 times, so routes
  that stay open cannot take the budget from rarer openings)
  a keyless Jupiter quote for that direction and size, and the exchange
  book again when the quote returns. Written per trigger: the replay's
  modelled profit, the executable profit with the exchange leg on the
  trigger-time book, and with the exchange leg on the book when the quote
  returned (the live design's order: swap first, hedge after).

Read-only; nothing is signed or sent. Keyless Jupiter <= 0.5 req/s in total:
run it only while no recorder polls Jupiter.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from pathlib import Path

import aiohttp

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "recorder"))
sys.path.insert(0, str(HERE))
from record import KucoinBooks  # noqa: E402
from ws_venues import WsBooks  # noqa: E402

import replay3 as R  # noqa: E402

log = logging.getLogger("jupiter_triggered")
PRICE = "https://lite-api.jup.ag/price/v3"
QUOTE = "https://lite-api.jup.ag/swap/v1/quote"
USDC = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
MARGIN_BPS = 30.0
MAX_TRADE = 300.0
MIN_TRADE = 10.0
GAS_USD = 0.02
QUOTE_GAP = 2.2
ROUTE_GAP = 20.0
ROUTE_GAP_BUSY = 120.0  # after BUSY_AFTER quotes, a route that stays open is sampled every 2 min
BUSY_AFTER = 30


class Budget:
    def __init__(self, gap: float) -> None:
        self.gap = gap
        self.last = 0.0
        self.lock = asyncio.Lock()

    async def wait(self) -> None:
        async with self.lock:
            now = time.time()
            if now - self.last < self.gap:
                await asyncio.sleep(self.gap - (now - self.last))
            self.last = time.time()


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
                        latest[mint] = (float(v["usdPrice"]), time.time(), int(v.get("decimals") or 0))
            except Exception as exc:  # noqa: BLE001
                log.debug("price failed %r", exc)
        await asyncio.sleep(max(0.0, 5.0 - (time.time() - started)))


async def decimals_of(session, mints):
    out = {}
    for m in mints:
        try:
            async with session.post("https://api.mainnet-beta.solana.com",
                                    json={"jsonrpc": "2.0", "id": 1, "method": "getTokenSupply", "params": [m]},
                                    timeout=aiohttp.ClientTimeout(total=15)) as r:
                j = await r.json(content_type=None)
            out[m] = int(j["result"]["value"]["decimals"])
        except Exception as exc:  # noqa: BLE001
            log.warning("decimals for %s failed: %r", m, exc)
        await asyncio.sleep(0.5)
    return out


async def quote(session, budget, inp, out, amount):
    await budget.wait()
    try:
        async with session.get(QUOTE, params={"inputMint": inp, "outputMint": out, "amount": str(int(amount)),
                                              "slippageBps": "50", "restrictIntermediateTokens": "true"},
                               timeout=aiohttp.ClientTimeout(total=10)) as r:
            return await r.json(content_type=None)
    except Exception as exc:  # noqa: BLE001
        return {"_error": repr(exc)[:160]}


def decide(spec, book, px):
    """The replay's decision on (book, aggregate price): direction, notional, model profit."""
    _, bids, asks, _ = book
    usd = px[0]
    if not bids or not asks or bids[0][0] >= asks[0][0] or usd <= 0:
        return None
    fee = spec["fee_bps"] / 1e4
    taker = spec["cex_taker_fee_bps"] / 1e4 * (1 - float(spec.get("discount", 0.2)))
    tvl = float(spec.get("tvl_usd") or 0.0)
    rb = tvl / 2.0 / usd if tvl > 0 else 1e30
    pool = R.PoolState(rb, rb * usd, fee)
    size = MAX_TRADE
    x_eff = size / usd * (1 - fee)
    slip = x_eff / (rb + x_eff)
    spread = max(20.0, (taker + fee + slip) * 1e4 + GAS_USD / size * 1e4 + MARGIN_BPS)
    bid_px, ask_px = usd * (1 - spread / 1e4), usd * (1 + spread / 1e4)
    if asks[0][0] <= bid_px:
        direction = "buy_cex"
        notional = min(MAX_TRADE, R.crossing_notional(asks, bid_px, "bid"))
    elif bids[0][0] >= ask_px:
        direction = "buy_dex"
        notional = min(MAX_TRADE, R.crossing_notional(bids, ask_px, "ask"))
    else:
        return None
    if notional < MIN_TRADE:
        return None
    cyc = R.price_cycle(direction, notional, bids, asks, pool, 1.0, False, taker, 0.0, GAS_USD)
    if cyc.exhausted or not (cyc.profit >= R.MIN_PROFIT_USD):
        return None
    return direction, notional, cyc, taker, spread


def cex_leg_buy(asks, notional, taker):
    base, spent, _, ex = R.walk_buy(asks, notional)
    return base, spent * (1 + taker), ex


def cex_leg_sell(bids, base, taker):
    sold, got, _, ex = R.walk_sell(bids, base)
    return sold, got * (1 - taker), ex


def cex_buy_qty(asks, qty, taker):
    """Cost (after the taker fee) of buying exactly ``qty`` tokens; None if the book is too thin."""
    got = spent = 0.0
    for p, s in asks:
        q = min(s, qty - got)
        got += q
        spent += q * p
        if got >= qty * (1 - 1e-12):
            return spent * (1 + taker)
    return None


async def main_async(args):
    specs = {s["route_id"]: s for s in json.loads(Path(args.specs).read_text())}
    routes = [specs[r] for r in args.routes.split(",") if r in specs and specs[r]["strategy"] == "two_point"]
    mints = sorted({s["base_address"] for s in routes})
    by_venue: dict = {}
    for s in routes:
        by_venue.setdefault(s["venue"], set()).add(s["symbol"])
    stop = asyncio.Event()
    budget = Budget(QUOTE_GAP)
    px: dict = {}
    last_q: dict = {}
    quoted: dict = {}
    if Path(args.out).exists():  # a restart keeps each route's quote count
        for raw in open(args.out, encoding="utf-8"):
            try:
                rid = json.loads(raw).get("route")
            except json.JSONDecodeError:
                continue
            if rid:
                quoted[rid] = quoted.get(rid, 0) + 1
    n = 0
    async with aiohttp.ClientSession(headers={"User-Agent": "audit3/1.0"}) as session:
        decs = await decimals_of(session, mints)
        routes = [s for s in routes if s["base_address"] in decs]
        print(f"{len(routes)} route(s), decimals {decs}", flush=True)
        books = {}
        tasks = []
        for venue, syms in by_venue.items():
            if venue == "kucoin":
                kb = KucoinBooks(session, sorted(syms))
                books[venue] = kb
            else:
                kb = WsBooks(session, venue, sorted(syms))
                books[venue] = kb
            tasks.append(asyncio.create_task(kb.run(stop)))
        tasks.append(asyncio.create_task(prices_loop(session, mints, px, budget, stop)))
        end = time.time() + args.duration
        with open(args.out, "a", encoding="utf-8") as fh:
            while time.time() < end:
                t0 = time.time()
                for s in routes:
                    book = books[s["venue"]].latest.get(s["symbol"])
                    p = px.get(s["base_address"])
                    if not book or not p or time.time() - p[1] > 15 or time.time() - book[3] > 10:
                        continue
                    gap = ROUTE_GAP if quoted.get(s["route_id"], 0) < BUSY_AFTER else ROUTE_GAP_BUSY
                    if time.time() - last_q.get(s["route_id"], 0.0) < gap:
                        continue
                    d = decide(s, book, p)
                    if d is None:
                        continue
                    direction, notional, cyc, taker, spread = d
                    last_q[s["route_id"]] = time.time()
                    quoted[s["route_id"]] = quoted.get(s["route_id"], 0) + 1
                    dec = decs[s["base_address"]]
                    rec = {"t": time.time(), "route": s["route_id"], "direction": direction,
                           "price": p[0], "price_age_s": round(time.time() - p[1], 2),
                           "notional": round(notional, 2), "spread_bps": round(spread, 1),
                           "model_profit": round(cyc.profit, 4), "bid": book[1][0][0], "ask": book[2][0][0]}
                    if direction == "buy_cex":
                        base, cost, _ = cex_leg_buy(book[2], notional, taker)
                        q = await quote(session, budget, s["base_address"], USDC, base * 10 ** dec)
                        if "outAmount" in q:
                            usdc = int(q["outAmount"]) / 1e6
                            rec["exe_profit"] = round(usdc - cost - GAS_USD, 4)
                            later = books[s["venue"]].latest.get(s["symbol"])
                            if later:
                                # the swap sold ``base`` tokens: buy the same count back on the later book
                                cost2 = cex_buy_qty(later[2], base, taker)
                                rec["exe_profit_hedge_after"] = (round(usdc - cost2 - GAS_USD, 4)
                                                                 if cost2 is not None else None)
                        else:
                            rec["quote_error"] = str(q)[:160]
                    else:
                        q = await quote(session, budget, USDC, s["base_address"], notional * 1e6)
                        if "outAmount" in q:
                            tokens = int(q["outAmount"]) / 10 ** dec
                            sold, got, ex = cex_leg_sell(book[1], tokens, taker)
                            rec["exe_profit"] = round(got - notional - GAS_USD, 4) if not ex else None
                            later = books[s["venue"]].latest.get(s["symbol"])
                            if later:
                                sold2, got2, ex2 = cex_leg_sell(later[1], tokens, taker)
                                rec["exe_profit_hedge_after"] = round(got2 - notional - GAS_USD, 4) if not ex2 else None
                        else:
                            rec["quote_error"] = str(q)[:160]
                    fh.write(json.dumps(rec) + "\n")
                    fh.flush()
                    n += 1
                    print(f"{time.strftime('%H:%M:%S', time.gmtime(rec['t']))} {s['route_id'][:34]:34} {direction} "
                          f"${notional:.0f} model {cyc.profit:+.2f} exe {rec.get('exe_profit')} "
                          f"after {rec.get('exe_profit_hedge_after')}", flush=True)
                await asyncio.sleep(max(0.0, 1.0 - (time.time() - t0)))
        stop.set()
        for t in tasks:
            t.cancel()
    print(f"{n} triggers", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True)
    ap.add_argument("--routes", required=True)
    ap.add_argument("--duration", type=float, default=3600.0)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(main_async(args))


if __name__ == "__main__":
    main()
