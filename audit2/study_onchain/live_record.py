"""Part B: live recorder (read-only, no keys).

One KuCoin public websocket (match + level2Depth5 for POP, HANA, UB, AKE, plus BNB-USDT depth
for AKE's WBNB quote) and a 300 ms poll of the public BSC nodes: one JSON-RPC batch per poll
[eth_blockNumber, slot0 x4 at 'latest', eth_blockNumber], alternating between the endpoints
given on the command line (3.33 req/s total, so <= 1.67 req/s per endpoint with two).

For every KuCoin mid move of >= MOVE_BPS within WINDOW_S seconds an event opens; at each new
block the pool price is compared with the pool price at event open; the event closes when the
pool has moved at least HALF of KuCoin's move in the same direction (or after TIMEOUT_S), and the
Swap logs of the blocks between open and close are fetched with the tx senders.

Usage: live_record.py OUTPUT.jsonl DURATION_S RPC_URL [RPC_URL ...]
"""
import asyncio
import json
import os
import sys
import time
import uuid

import aiohttp

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

MOVE_BPS = 15.0
WINDOW_S = 5.0
HALF = 0.5
TIMEOUT_S = 60.0
COOLDOWN_S = 3.0
POLL_S = 0.30
SYMS = ["POP", "HANA", "UB", "AKE"]
KSYMS = {s: common.POOLS[s][1] for s in SYMS}
KSYM_TO_SYM = {v: k for k, v in KSYMS.items()}
DEPTH_SYMBOLS = [KSYMS[s] for s in SYMS] + ["BNB-USDT"]
MATCH_SYMBOLS = [KSYMS[s] for s in SYMS]
TOPICS_SWAP = [common.TOPIC_V3_SWAP_UNI, common.TOPIC_V3_SWAP_PCS]


class Recorder:
    def __init__(self, out_path, duration, rpcs):
        self.out = open(out_path, "a", buffering=1)
        self.duration = duration
        self.rpcs = rpcs
        self.t_end = time.time() + duration
        self.meta = None
        self.best = {}          # ksym -> (bid, ask, bidsz, asksz, ts_ms, t_local)
        self.mid_hist = {s: [] for s in SYMS}   # (t, mid)
        self.pool_hist = {s: [] for s in SYMS}  # (t, block, price)
        self.last_block = 0
        self.last_block_t = 0.0
        self.events = {s: None for s in SYMS}
        self.cooldown_until = {s: 0.0 for s in SYMS}
        self.n_events = 0
        self.stats = {"polls": 0, "poll_errors": 0, "new_blocks": 0, "ambiguous": 0, "stale": 0,
                      "ws_msgs": 0, "depth_msgs": 0, "match_msgs": 0, "events": 0,
                      "resolved": 0, "timeouts": 0, "log_fetches": 0, "poll_ms_sum": 0.0,
                      "back_to_back_skipped_blocks": 0}
        self.sessions = {}
        self.rpc_i = 0
        self.bnb = None

    def write(self, obj):
        obj["t"] = obj.get("t", time.time())
        self.out.write(json.dumps(obj, separators=(",", ":")) + "\n")

    # ------------------------------------------------------------------ RPC
    async def rpc(self, url, payload, timeout=6.0):
        sess = self.sessions[url]
        async with sess.post(url, json=payload, timeout=aiohttp.ClientTimeout(total=timeout)) as r:
            return await r.json()

    def slot0_call(self, sym, i):
        return common.rpc_body("eth_call", [{"to": common.POOLS[sym][0], "data": common.SEL["slot0"]}, "latest"], i)

    async def poll_once(self):
        url = self.rpcs[self.rpc_i % len(self.rpcs)]
        self.rpc_i += 1
        payload = [common.rpc_body("eth_blockNumber", [], 0)]
        for i, s in enumerate(SYMS):
            payload.append(self.slot0_call(s, i + 1))
        payload.append(common.rpc_body("eth_blockNumber", [], 9))
        t0 = time.perf_counter()
        t_send = time.time()
        try:
            res = await self.rpc(url, payload)
        except Exception as e:  # noqa: BLE001
            self.stats["poll_errors"] += 1
            self.write({"type": "error", "where": "poll", "url": url, "err": str(e)[:200]})
            return
        ms = (time.perf_counter() - t0) * 1000
        self.stats["polls"] += 1
        self.stats["poll_ms_sum"] += ms
        try:
            by_id = {item["id"]: item.get("result") for item in res}
            b0 = int(by_id[0], 16)
            b9 = int(by_id[9], 16)
        except Exception as e:  # noqa: BLE001
            self.stats["poll_errors"] += 1
            self.write({"type": "error", "where": "poll_decode", "url": url, "err": str(e)[:200], "res": str(res)[:300]})
            return
        t_recv = time.time()
        if b0 <= self.last_block:
            self.stats["stale"] += 1
            return
        ambiguous = b0 != b9
        if ambiguous:
            self.stats["ambiguous"] += 1
        if self.last_block and b0 > self.last_block + 1:
            self.stats["back_to_back_skipped_blocks"] += b0 - self.last_block - 1
        prices = {}
        line = {"type": "block", "t": t_recv, "t_send": t_send, "block": b0, "block_end": b9, "amb": ambiguous,
                "rpc": url.split("//")[1].split("/")[0], "ms": round(ms, 1), "pools": {}}
        for i, s in enumerate(SYMS):
            r = by_id.get(i + 1)
            if not r or len(r) < 130:
                line["pools"][s] = None
                continue
            sqrt_p, tick = common.decode_slot0(r)
            price_q = common.token_price_from_sqrt(self.meta[s], sqrt_p)
            price_usd = price_q
            if self.meta[s]["quote_symbol"].upper() == "WBNB":
                price_usd = price_q * self.bnb if self.bnb else None
            line["pools"][s] = {"sqrt": str(sqrt_p), "tick": tick, "pq": price_q, "pusd": price_usd}
            prices[s] = price_usd
        self.last_block = b0
        self.last_block_t = t_recv
        self.stats["new_blocks"] += 1
        self.write(line)
        # comparison price = the pool's own quote (USDT/USDC, or WBNB for AKE, matched by the KuCoin cross)
        cmp_prices = {}
        for s in SYMS:
            pool = line["pools"].get(s)
            if pool:
                cmp_prices[s] = pool["pq"]
                h = self.pool_hist[s]
                h.append((t_recv, b0, pool["pq"]))
                if len(h) > 400:
                    del h[:100]
        await self.check_events_on_block(b0, t_recv, cmp_prices)

    async def poll_loop(self):
        while time.time() < self.t_end:
            t0 = time.perf_counter()
            await self.poll_once()
            el = time.perf_counter() - t0
            if el < POLL_S:
                await asyncio.sleep(POLL_S - el)

    async def fetch_swaps(self, sym, from_block, to_block):
        """Swap logs of one pool in [from_block, to_block] with tx senders (batched)."""
        url = self.rpcs[self.rpc_i % len(self.rpcs)]
        self.rpc_i += 1
        self.stats["log_fetches"] += 1
        flt = {"fromBlock": hex(from_block), "toBlock": hex(to_block), "address": common.POOLS[sym][0],
               "topics": [TOPICS_SWAP]}
        try:
            res = await self.rpc(url, common.rpc_body("eth_getLogs", [flt]), timeout=15)
            logs = res.get("result") or []
        except Exception as e:  # noqa: BLE001
            self.write({"type": "error", "where": "getLogs", "err": str(e)[:200]})
            return [{"error": "getLogs failed"}]
        swaps = []
        for lg in logs:
            a0, a1, sp, liq, tick = common.decode_v3_swap(lg["data"])
            swaps.append({"block": int(lg["blockNumber"], 16), "txi": int(lg["transactionIndex"], 16),
                          "logi": int(lg["logIndex"], 16), "tx": lg["transactionHash"],
                          "sender": common.topic_addr(lg["topics"][1]), "recipient": common.topic_addr(lg["topics"][2]),
                          "amount0": str(a0), "amount1": str(a1), "sqrt_after": str(sp), "tick_after": tick,
                          "pusd_after": None})
            m = self.meta[sym]
            pq = common.token_price_from_sqrt(m, sp)
            swaps[-1]["pq_after"] = pq
        hashes = sorted({s["tx"] for s in swaps})
        if hashes:
            url = self.rpcs[self.rpc_i % len(self.rpcs)]
            self.rpc_i += 1
            payload = [common.rpc_body("eth_getTransactionByHash", [h], i) for i, h in enumerate(hashes)]
            try:
                res = await self.rpc(url, payload, timeout=15)
                txs = {}
                for item in res:
                    r = item.get("result")
                    if r:
                        txs[r["hash"]] = r
                for s in swaps:
                    tx = txs.get(s["tx"])
                    if tx:
                        s["from"] = tx.get("from")
                        s["to"] = tx.get("to")
                        s["gas_price_gwei"] = int(tx.get("gasPrice", "0x0"), 16) / 1e9
                        s["tx_type"] = tx.get("type")
            except Exception as e:  # noqa: BLE001
                self.write({"type": "error", "where": "getTx", "err": str(e)[:200]})
        return swaps

    # --------------------------------------------------------------- events
    def kucoin_move(self, sym, now):
        """(ref_t, ref_mid, cur_mid, move_frac) using the oldest sample within WINDOW_S."""
        h = self.mid_hist[sym]
        if len(h) < 2:
            return None
        cur_t, cur_mid = h[-1]
        ref = None
        for t, m in h:
            if t >= now - WINDOW_S:
                ref = (t, m)
                break
        if ref is None or ref[0] == cur_t:
            return None
        return ref[0], ref[1], cur_mid, cur_mid / ref[1] - 1.0

    def pool_price_at(self, sym, t):
        """Last pool observation at or before t: (t, block, price) or None."""
        last = None
        for obs in self.pool_hist[sym]:
            if obs[0] <= t:
                last = obs
            else:
                break
        return last

    def maybe_open_event(self, sym, now):
        if self.events[sym] is not None or now < self.cooldown_until[sym]:
            return
        mv = self.kucoin_move(sym, now)
        if mv is None:
            return
        ref_t, ref_mid, cur_mid, frac = mv
        if abs(frac) * 1e4 < MOVE_BPS:
            return
        h = self.pool_hist[sym]
        if not h:
            return
        pool_now = h[-1]
        pool_ref = self.pool_price_at(sym, ref_t) or h[0]
        pre_frac = (pool_now[2] / pool_ref[2] - 1.0) / frac
        self.n_events += 1
        ev = {"id": self.n_events, "sym": sym, "t_open": now, "t_ref": ref_t, "k_ref": ref_mid, "k_open": cur_mid,
              "k_move_bps": round(frac * 1e4, 2), "dir": "up" if frac > 0 else "down",
              "pool_ref": {"t": pool_ref[0], "block": pool_ref[1], "pq": pool_ref[2]},
              "pool_open": {"t": pool_now[0], "block": pool_now[1], "pq": pool_now[2]},
              "pool_pre_frac": round(pre_frac, 3), "frac": frac, "max_frac": pre_frac, "obs": 0,
              "best": self.best.get(KSYMS[sym])}
        self.events[sym] = ev
        self.stats["events"] += 1
        self.write({"type": "event_open", **{k: v for k, v in ev.items() if k not in ("frac",)}})

    async def close_event(self, sym, status, block, t_now, pool_price, frac_now):
        ev = self.events[sym]
        self.events[sym] = None
        self.cooldown_until[sym] = t_now + COOLDOWN_S
        k_now = self.mid_hist[sym][-1][1] if self.mid_hist[sym] else None
        out = {"type": "event_close", "id": ev["id"], "sym": sym, "status": status, "t_open": ev["t_open"],
               "t_ref": ev["t_ref"], "k_move_bps": ev["k_move_bps"], "dir": ev["dir"],
               "pool_pre_frac": ev["pool_pre_frac"], "block_open": ev["pool_open"]["block"],
               "block_close": block, "blocks": (block - ev["pool_open"]["block"]) if block else None,
               "seconds_from_open": round(t_now - ev["t_open"], 3), "seconds_from_ref": round(t_now - ev["t_ref"], 3),
               "pool_open_pq": ev["pool_open"]["pq"], "pool_close_pq": pool_price,
               "frac_at_close": round(frac_now, 3) if frac_now is not None else None,
               "max_frac": round(ev["max_frac"], 3), "obs": ev["obs"], "k_now": k_now,
               "k_now_move_bps": round((k_now / ev["k_ref"] - 1) * 1e4, 2) if k_now else None}
        if status == "resolved":
            self.stats["resolved"] += 1
            b_from = ev["pool_ref"]["block"] + 1 if ev["pool_pre_frac"] >= HALF else ev["pool_open"]["block"] + 1
            b_from = min(b_from, block)
            out["swaps"] = await self.fetch_swaps(sym, b_from, block)
            out["swaps_from_block"] = b_from
        else:
            self.stats["timeouts"] += 1
        self.write(out)

    async def check_events_on_block(self, block, t_now, prices):
        for sym in SYMS:
            ev = self.events[sym]
            if ev is None:
                continue
            p = prices.get(sym)
            if p is None:
                continue
            ev["obs"] += 1
            frac_now = (p / ev["pool_open"]["pq"] - 1.0) / ev["frac"]
            if frac_now > ev["max_frac"]:
                ev["max_frac"] = frac_now
            if ev["pool_pre_frac"] >= HALF:
                await self.close_event(sym, "resolved", block, t_now, p, frac_now)
            elif frac_now >= HALF:
                await self.close_event(sym, "resolved", block, t_now, p, frac_now)
            elif t_now - ev["t_open"] > TIMEOUT_S:
                await self.close_event(sym, "timeout", block, t_now, p, frac_now)

    # ------------------------------------------------------------- KuCoin ws
    async def ws_loop(self):
        while time.time() < self.t_end:
            try:
                await self.ws_session()
            except Exception as e:  # noqa: BLE001
                self.write({"type": "error", "where": "ws", "err": str(e)[:300]})
                await asyncio.sleep(3)

    async def ws_session(self):
        async with aiohttp.ClientSession() as sess:
            async with sess.post("https://api.kucoin.com/api/v1/bullet-public", timeout=aiohttp.ClientTimeout(total=15)) as r:
                d = await r.json()
            token = d["data"]["token"]
            inst = d["data"]["instanceServers"][0]
            url = f"{inst['endpoint']}?token={token}&connectId={uuid.uuid4().hex}"
            ping_s = inst.get("pingInterval", 18000) / 1000.0
            async with sess.ws_connect(url, timeout=aiohttp.ClientWSTimeout(ws_close=10), heartbeat=None) as ws:
                msg = await ws.receive(timeout=15)
                hello = json.loads(msg.data)
                self.write({"type": "ws_connected", "endpoint": inst["endpoint"], "hello": hello.get("type")})
                await ws.send_json({"id": "1", "type": "subscribe", "topic": "/market/match:" + ",".join(MATCH_SYMBOLS),
                                    "privateChannel": False, "response": True})
                await ws.send_json({"id": "2", "type": "subscribe", "topic": "/spotMarket/level2Depth5:" + ",".join(DEPTH_SYMBOLS),
                                    "privateChannel": False, "response": True})
                last_ping = time.time()
                while time.time() < self.t_end:
                    try:
                        msg = await ws.receive(timeout=ping_s)
                    except asyncio.TimeoutError:
                        msg = None
                    if time.time() - last_ping > ping_s * 0.8:
                        await ws.send_json({"id": str(int(time.time() * 1000)), "type": "ping"})
                        last_ping = time.time()
                    if msg is None:
                        continue
                    if msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSING):
                        self.write({"type": "error", "where": "ws_closed", "err": str(msg.type)})
                        return
                    if msg.type != aiohttp.WSMsgType.TEXT:
                        continue
                    self.stats["ws_msgs"] += 1
                    self.handle_ws(json.loads(msg.data))

    def handle_ws(self, m):
        now = time.time()
        typ = m.get("type")
        if typ != "message":
            if typ in ("ack", "error"):
                self.write({"type": "ws_" + typ, "msg": m})
            return
        topic = m.get("topic", "")
        d = m.get("data", {})
        if topic.startswith("/market/match:"):
            ksym = topic.split(":", 1)[1]
            sym = KSYM_TO_SYM.get(ksym)
            self.stats["match_msgs"] += 1
            ts_ns = int(d.get("time", 0))
            self.write({"type": "match", "sym": sym, "price": float(d["price"]), "size": float(d["size"]),
                        "side": d.get("side"), "ts": ts_ns / 1e9, "lag_ms": round(now * 1000 - ts_ns / 1e6),
                        "seq": d.get("sequence")})
            return
        if topic.startswith("/spotMarket/level2Depth5:"):
            ksym = topic.split(":", 1)[1]
            asks = d.get("asks") or []
            bids = d.get("bids") or []
            if not asks or not bids:
                return
            bid, bidsz = float(bids[0][0]), float(bids[0][1])
            ask, asksz = float(asks[0][0]), float(asks[0][1])
            ts = d.get("timestamp")
            prev = self.best.get(ksym)
            self.best[ksym] = (bid, ask, bidsz, asksz, ts, now)
            self.stats["depth_msgs"] += 1
            if ksym == "BNB-USDT":
                self.bnb = (bid + ask) / 2
                if prev is None or abs(self.bnb / ((prev[0] + prev[1]) / 2) - 1) > 2e-4:
                    self.write({"type": "bnb", "mid": self.bnb, "ts": ts})
                # the AKE cross moves when BNB moves
                self.push_mid("AKE", now)
                return
            sym = KSYM_TO_SYM[ksym]
            if prev is None or prev[0] != bid or prev[1] != ask or prev[2] != bidsz or prev[3] != asksz:
                self.write({"type": "depth", "sym": sym, "bid": bid, "ask": ask, "bs": bidsz, "as": asksz, "ts": ts,
                            "lag_ms": round(now * 1000 - ts) if ts else None})
            self.push_mid(sym, now)

    def push_mid(self, sym, now):
        """KuCoin-side comparison price: mid for USDT-quoted pools; AKE-USDT mid / BNB-USDT mid for the WBNB pool."""
        b = self.best.get(KSYMS[sym])
        if b is None:
            return
        mid = (b[0] + b[1]) / 2
        if self.meta[sym]["quote_symbol"].upper() == "WBNB":
            if not self.bnb:
                return
            mid = mid / self.bnb
        h = self.mid_hist[sym]
        h.append((now, mid))
        if len(h) > 2000:
            del h[:500]
        self.maybe_open_event(sym, now)

    async def stats_loop(self):
        t_start = time.time()
        b_start = None
        while time.time() < self.t_end:
            await asyncio.sleep(60)
            if b_start is None and self.last_block:
                b_start = (self.last_block, self.last_block_t)
            st = dict(self.stats)
            st["avg_poll_ms"] = round(st["poll_ms_sum"] / max(1, st["polls"]), 1)
            if b_start and self.last_block > b_start[0]:
                st["block_rate_per_s"] = round((self.last_block - b_start[0]) / (self.last_block_t - b_start[1]), 3)
            st["elapsed_s"] = round(time.time() - t_start)
            st["last_block"] = self.last_block
            st["active_events"] = [s for s in SYMS if self.events[s]]
            self.write({"type": "stats", **st})

    async def run(self):
        ep = common.Endpoint(self.rpcs[0], min_interval=0.5)
        self.meta = common.pool_metadata(ep)
        self.write({"type": "meta", "meta": self.meta, "rpcs": self.rpcs, "duration": self.duration,
                    "params": {"MOVE_BPS": MOVE_BPS, "WINDOW_S": WINDOW_S, "HALF": HALF, "TIMEOUT_S": TIMEOUT_S,
                               "POLL_S": POLL_S, "COOLDOWN_S": COOLDOWN_S},
                    "topics_swap": TOPICS_SWAP})
        for u in self.rpcs:
            self.sessions[u] = aiohttp.ClientSession(headers={"User-Agent": "audit2-study-onchain/1.0"})
        try:
            # wait for a BNB price before polling starts so AKE's USD price exists from the first block
            ws_task = asyncio.create_task(self.ws_loop())
            for _ in range(100):
                if self.bnb:
                    break
                await asyncio.sleep(0.2)
            await asyncio.gather(self.poll_loop(), self.stats_loop(), ws_task)
        finally:
            for s in self.sessions.values():
                await s.close()
            st = dict(self.stats)
            st["avg_poll_ms"] = round(st["poll_ms_sum"] / max(1, st["polls"]), 1)
            self.write({"type": "final_stats", **st})
            self.out.close()


if __name__ == "__main__":
    out_path, duration = sys.argv[1], float(sys.argv[2])
    rpcs = sys.argv[3:] or common.RPCS
    asyncio.run(Recorder(out_path, duration, rpcs).run())
