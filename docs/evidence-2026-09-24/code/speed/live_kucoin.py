"""Record KuCoin level-1 ticker and trades for the five tokens + BNB, public ws only.

Read-only market data. Writes one JSON line per message with local receive time.
"""
import asyncio, json, sys, time
import aiohttp

SYMS = ["AKE-USDT", "MUBARAK-USDT", "POP-USDT", "HANA-USDT", "UB-USDT", "BNB-USDT"]
DURATION = float(sys.argv[1]) if len(sys.argv) > 1 else 2700
OUT = sys.argv[2] if len(sys.argv) > 2 else "kucoin_live.jsonl"


async def clock_offset(session):
    best = None
    for _ in range(5):
        t0 = time.time()
        async with session.get("https://api.kucoin.com/api/v1/timestamp") as r:
            srv = (await r.json())["data"] / 1000.0
        t1 = time.time()
        rtt = t1 - t0
        off = srv - (t0 + t1) / 2
        if best is None or rtt < best[0]:
            best = (rtt, off)
    return best


async def main():
    deadline = time.time() + DURATION
    async with aiohttp.ClientSession() as session:
        rtt, off = await clock_offset(session)
        with open(OUT, "a") as fh:
            fh.write(json.dumps({"kind": "clock", "t": time.time(), "rtt": rtt, "kucoin_minus_local": off}) + "\n")
            while time.time() < deadline:
                try:
                    async with session.post("https://api.kucoin.com/api/v1/bullet-public") as r:
                        p = await r.json()
                    srv = p["data"]["instanceServers"][0]
                    url = f"{srv['endpoint']}?token={p['data']['token']}&connectId=speedprobe"
                    ping_every = float(srv.get("pingInterval", 18000)) / 1000
                    async with session.ws_connect(url, heartbeat=None) as ws:
                        await ws.receive_json()
                        for i, topic in enumerate(["/market/ticker:", "/market/match:"]):
                            await ws.send_json({"id": str(i + 1), "type": "subscribe", "topic": topic + ",".join(SYMS), "response": True})
                        last_ping = time.monotonic()
                        n = 0
                        while time.time() < deadline:
                            if time.monotonic() - last_ping > ping_every:
                                await ws.send_json({"id": str(int(time.time() * 1000)), "type": "ping"})
                                last_ping = time.monotonic()
                            m = await ws.receive(timeout=ping_every + 5)
                            if m.type != aiohttp.WSMsgType.TEXT:
                                if m.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                                    raise ConnectionError("closed")
                                continue
                            b = json.loads(m.data)
                            if b.get("type") != "message":
                                continue
                            d = b["data"]
                            sym = b["topic"].split(":", 1)[1]
                            if b["topic"].startswith("/market/ticker"):
                                row = {"kind": "tick", "sym": sym, "rt": round(time.time(), 4), "ts": d.get("time"),
                                       "bid": float(d["bestBid"]), "ask": float(d["bestAsk"]),
                                       "bsz": float(d["bestBidSize"]), "asz": float(d["bestAskSize"]), "seq": d.get("sequence")}
                            else:
                                row = {"kind": "trade", "sym": sym, "rt": round(time.time(), 4), "ts": int(d["time"]) // 1_000_000,
                                       "side": d["side"], "px": float(d["price"]), "sz": float(d["size"])}
                            fh.write(json.dumps(row) + "\n")
                            n += 1
                            if n % 200 == 0:
                                fh.flush()
                except Exception as e:  # noqa: BLE001
                    fh.write(json.dumps({"kind": "err", "t": time.time(), "e": str(e)[:200]}) + "\n")
                    await asyncio.sleep(2)
            rtt, off = await clock_offset(session)
            fh.write(json.dumps({"kind": "clock", "t": time.time(), "rtt": rtt, "kucoin_minus_local": off}) + "\n")


asyncio.run(main())
