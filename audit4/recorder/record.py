"""1-second recorder for any CEX-DEX route (audit 2026-09-26). Places nothing.

Records, once a second per route, what a taker would have faced, in a
superset of the schema of scripts/measure_taker_reality.py so the same
replay reads both:

* the exchange book, top 20 levels a side, with the venue's timestamp --
  KuCoin from its public websocket (level2Depth50, pushed on change, no REST
  budget), every other venue by REST through scripts/scan_venues.py's own
  book parsers at a per-venue rate;
* the pool, read on chain every second with one Multicall3 ``aggregate3``
  per chain (slot0 + liquidity for V3-style pools, getReserves for V2), and
  the engine's synthetic depth for it (half the feed TVL on each side at the
  chain price for concentrated pools, the real reserves for V2);
* the bridge book for triangular routes, the venue's class fee, the pool's
  fee, gas read from the chain every 10 minutes.

    python audit3/recorder/record.py --specs audit3/recorder/specs.json \
        --duration 21600 --output audit3/recordings/batch1.jsonl

Specs: a JSON list, one object per route::

    {"route_id", "venue", "symbol", "bridge_symbol" (or null), "token",
     "strategy" ("two_point"|"triangular"), "chain", "pool", "dex",
     "base_address", "quote_address", "quote_usd" ("peg"|"bridge"),
     "fee_bps" (declared pool fee), "tvl_usd", "cex_taker_fee_bps" (class
     fee before discount), "bridge_taker_fee_bps", "discount",
     "max_notional_usd" (or null), "needs_stable_conversion"}

Nothing is signed; eth_call only; no API key is read.

audit4 copy (reviewed, audit4/review/recorder): writes pools_meta_<t>.json
(token order, decimals, kind); forgets KuCoin books on a websocket drop;
reads Arbitrum's L2 block from ArbSys; pool fees come from specs whose fee_bps
was read from chain (audit4/data/pool_fees.py).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import os
import sys
import time
import uuid
from pathlib import Path

import aiohttp
from eth_abi import decode, encode

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET",
                "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

log = logging.getLogger("record")

MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
SEL = {
    "aggregate3": bytes.fromhex("82ad56cb"),
    "slot0": bytes.fromhex("3850c7bd"),
    "liquidity": bytes.fromhex("1a686502"),
    "getReserves": bytes.fromhex("0902f1ac"),
    "token0": bytes.fromhex("0dfe1681"),
    "token1": bytes.fromhex("d21220a7"),
    "decimals": bytes.fromhex("313ce567"),
    "getBlockNumber": bytes.fromhex("42cbb15c"),
    "v4_getSlot0": bytes.fromhex("c815641c"),  # StateView.getSlot0(bytes32)
    "v4_getLiquidity": bytes.fromhex("fa6793d5"),  # StateView.getLiquidity(bytes32)
}
STATEVIEW = {  # Uniswap V4 StateView (read-only lens over the PoolManager)
    "ethereum": "0x7fFE42C4a5DEeA5b0feC41C94C136Cf115597227",
}
RPCS = {
    "bsc": ["https://bsc-dataseed1.bnbchain.org", "https://bsc-rpc.publicnode.com",
            "https://bsc-dataseed2.defibit.io"],
    "ethereum": ["https://ethereum-rpc.publicnode.com", "https://eth.drpc.org"],
    "base": ["https://mainnet.base.org", "https://base-rpc.publicnode.com"],
    "arbitrum": ["https://arb1.arbitrum.io/rpc", "https://arbitrum-one-rpc.publicnode.com"],
    "optimism": ["https://mainnet.optimism.io", "https://optimism-rpc.publicnode.com"],
    "avalanche": ["https://api.avax.network/ext/bc/C/rpc", "https://avalanche-c-chain-rpc.publicnode.com"],
}
NATIVE = {"bsc": "BNB", "ethereum": "ETH", "base": "ETH", "arbitrum": "ETH",
          "optimism": "ETH", "avalanche": "AVAX"}
LATENCY = {"bsc": 2.0, "arbitrum": 2.0, "base": 4.0, "optimism": 4.0, "avalanche": 4.0,
           "ethereum": 15.0}
LEVELS = 20
NOMINAL = 300.0
SWAP_GAS = 150_000


# ---------------------------------------------------------------------------
# chain
# ---------------------------------------------------------------------------


class Chain:
    def __init__(self, session: aiohttp.ClientSession, name: str) -> None:
        self.session = session
        self.name = name
        self.urls = RPCS[name]
        self.i = 0
        self.failures = 0

    async def rpc(self, method: str, params: list):
        body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
        last = None
        for _ in range(len(self.urls)):
            url = self.urls[self.i % len(self.urls)]
            try:
                async with self.session.post(url, json=body,
                                             timeout=aiohttp.ClientTimeout(total=4)) as r:
                    j = await r.json(content_type=None)
                if "result" in j:
                    return j["result"]
                last = j.get("error")
            except Exception as exc:  # noqa: BLE001
                last = exc
            self.i += 1
            self.failures += 1
        raise RuntimeError(f"{self.name} rpc failed: {last}")

    async def multicall(self, calls: list[tuple[str, bytes]]) -> list[tuple[bool, bytes]]:
        data = SEL["aggregate3"] + encode(
            ["(address,bool,bytes)[]"], [[(to, True, cd) for to, cd in calls]])
        res = await self.rpc("eth_call", [{"to": MULTICALL3, "data": "0x" + data.hex()}, "latest"])
        (out,) = decode(["(bool,bytes)[]"], bytes.fromhex(res[2:]))
        return out


def _u(b: bytes, i: int = 0) -> int:
    return int.from_bytes(b[32 * i: 32 * (i + 1)], "big")


def _a(b: bytes) -> str:
    return "0x" + b[12:32].hex()


class PoolReader:
    """Every route pool on one chain, read with one multicall a second."""

    def __init__(self, chain: Chain, specs: list[dict]) -> None:
        self.chain = chain
        self.specs = specs
        self.meta: dict[str, dict] = {}

    async def resolve(self) -> None:
        # Uniswap V4 pools have no contract of their own: the spec carries the
        # pool id and its two currencies; StateView answers slot0/liquidity
        for s in self.specs:
            if len(s["pool"]) == 66 and s.get("v4_currency0"):
                self.meta[s["pool"].lower()] = {
                    "token0": s["v4_currency0"].lower(), "token1": s["v4_currency1"].lower(),
                    "kind": "v4", "d0": int(s["v4_decimals0"]), "d1": int(s["v4_decimals1"])}
        calls = []
        pools = sorted({s["pool"].lower() for s in self.specs if len(s["pool"]) == 42})
        for p in pools:
            calls += [(p, SEL["token0"]), (p, SEL["token1"]), (p, SEL["slot0"]),
                      (p, SEL["getReserves"])]
        out = await self.chain.multicall(calls)
        tokens = set()
        for k, p in enumerate(pools):
            t0ok, t0 = out[4 * k]
            t1ok, t1 = out[4 * k + 1]
            s0ok, s0 = out[4 * k + 2]
            rok, rv = out[4 * k + 3]
            if not (t0ok and t1ok) or len(t0) < 32 or len(t1) < 32:
                log.warning("%s %s: token0/token1 unreadable", self.chain.name, p)
                continue
            kind = "v3" if s0ok and len(s0) >= 64 else ("v2" if rok and len(rv) >= 64 else None)
            self.meta[p] = {"token0": _a(t0), "token1": _a(t1), "kind": kind}
            tokens |= {_a(t0), _a(t1)}
        tokens = sorted(tokens)
        dec = await self.chain.multicall([(t, SEL["decimals"]) for t in tokens])
        decimals = {t: _u(b) for t, (ok, b) in zip(tokens, dec) if ok}
        for p, m in self.meta.items():
            if m["kind"] == "v4":
                continue  # decimals came with the spec; only V2/V3 tokens were read here
            m["d0"] = decimals.get(m["token0"], 18)
            m["d1"] = decimals.get(m["token1"], 18)

    async def read(self) -> tuple[dict, int | None]:
        pools = [p for p in self.meta if self.meta[p]["kind"]]
        if self.chain.name == "arbitrum":
            # block.number on Arbitrum is the L1 block; ArbSys gives the L2 block
            calls = [("0x0000000000000000000000000000000000000064", bytes.fromhex("a3b1b31d"))]
        else:
            calls = [(MULTICALL3, SEL["getBlockNumber"])]
        for p in pools:
            if self.meta[p]["kind"] == "v3":
                calls += [(p, SEL["slot0"]), (p, SEL["liquidity"])]
            elif self.meta[p]["kind"] == "v4":
                pid = bytes.fromhex(p[2:])
                calls += [(STATEVIEW[self.chain.name], SEL["v4_getSlot0"] + pid),
                          (STATEVIEW[self.chain.name], SEL["v4_getLiquidity"] + pid)]
            else:
                calls += [(p, SEL["getReserves"]), (p, SEL["getReserves"])]
        out = await self.chain.multicall(calls)
        block = _u(out[0][1]) if out[0][0] else None
        states = {}
        for k, p in enumerate(pools):
            m = self.meta[p]
            ok, b = out[1 + 2 * k]
            if not ok or len(b) < 64:
                continue
            if m["kind"] in ("v3", "v4"):
                sqrtp = _u(b, 0)
                if sqrtp == 0:
                    continue
                p1_per_0 = (sqrtp / 2**96) ** 2 * 10 ** (m["d0"] - m["d1"])
                lok, lb = out[2 + 2 * k]
                states[p] = {"p1_per_0": p1_per_0, "liquidity": _u(lb) if lok else None,
                             "r0": None, "r1": None}
            else:
                r0, r1 = _u(b, 0) / 10 ** m["d0"], _u(b, 1) / 10 ** m["d1"]
                if r0 <= 0 or r1 <= 0:
                    continue
                states[p] = {"p1_per_0": r1 / r0, "liquidity": None, "r0": r0, "r1": r1}
        return states, block


# ---------------------------------------------------------------------------
# exchange books
# ---------------------------------------------------------------------------


class KucoinBooks:
    """Latest level2Depth50 snapshot per symbol from the public websocket."""

    def __init__(self, session: aiohttp.ClientSession, symbols: list[str],
                 events=None, event_symbols: set | None = None,
                 latest: dict | None = None) -> None:
        self.session = session
        self.symbols = sorted(set(symbols))
        # shared across connections when the symbol set is split
        self.latest: dict[str, tuple] = latest if latest is not None else {}
        self.reconnects = 0
        self.messages = 0
        self.seeded = 0
        # every book change of the token markets, top 10, for arrival fills
        # at sub-second resolution in the replay
        self.events = events
        self.event_symbols = event_symbols or set()

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            try:
                await self._session_once(stop)
            except Exception as exc:  # noqa: BLE001
                log.warning("kucoin ws dropped: %r", exc)
            # audit4: a book not refreshed since the drop is not current
            for sym in self.symbols:
                self.latest.pop(sym, None)
            self.reconnects += 1
            await asyncio.sleep(min(30, 2 ** min(self.reconnects, 4)))

    async def _seed(self, since: float) -> None:
        for sym in self.symbols:
            current = self.latest.get(sym)
            if current is not None and current[3] >= since:
                continue  # a push arrived after (re)subscribing
            try:
                async with self.session.get(
                    "https://api.kucoin.com/api/v1/market/orderbook/level2_20",
                    params={"symbol": sym}, timeout=aiohttp.ClientTimeout(total=10)) as r:
                    j = await r.json(content_type=None)
                data = j.get("data") or {}
                current = self.latest.get(sym)
                if current is None or current[3] < since:
                    self.latest[sym] = (
                        int(data.get("time") or 0),
                        [(float(p), float(s)) for p, s in (data.get("bids") or [])[:LEVELS] if float(s) > 0],
                        [(float(p), float(s)) for p, s in (data.get("asks") or [])[:LEVELS] if float(s) > 0],
                        time.time(),
                    )
                    self.seeded += 1
            except Exception as exc:  # noqa: BLE001
                log.debug("seed %s failed: %r", sym, exc)
            await asyncio.sleep(0.5)  # 2 requests/s

    async def _session_once(self, stop: asyncio.Event) -> None:
        async with self.session.post("https://api.kucoin.com/api/v1/bullet-public") as r:
            j = await r.json(content_type=None)
        token = j["data"]["token"]
        server = j["data"]["instanceServers"][0]
        ping_s = server["pingInterval"] / 1000.0
        url = f"{server['endpoint']}?token={token}&connectId={uuid.uuid4().hex}"
        async with self.session.ws_connect(url, heartbeat=None, max_msg_size=0) as ws:
            await ws.receive_json(timeout=10)
            for i in range(0, len(self.symbols), 50):
                chunk = ",".join(self.symbols[i: i + 50])
                await ws.send_json({"id": uuid.uuid4().hex, "type": "subscribe",
                                    "topic": f"/spotMarket/level2Depth50:{chunk}",
                                    "privateChannel": False, "response": True})
                await asyncio.sleep(0.2)
            if self.events is not None and self.event_symbols:
                # every public trade print of the token markets: who else
                # takes the levels a replay would have taken
                ev = sorted(self.event_symbols)
                for i in range(0, len(ev), 50):
                    await ws.send_json({"id": uuid.uuid4().hex, "type": "subscribe",
                                        "topic": f"/market/match:{','.join(ev[i: i + 50])}",
                                        "privateChannel": False, "response": True})
                    await asyncio.sleep(0.2)
            # level2Depth50 pushes on change and sends no snapshot on
            # subscribe: a quiet book (WOD changed twice in 30 s) has no state
            # until it moves. Seed each market once by REST, never over a push.
            asyncio.create_task(self._seed(time.time()))
            last_ping = time.time()
            last_frame = time.time()
            while not stop.is_set():
                if time.time() - last_ping > ping_s * 0.8:
                    await ws.send_json({"id": uuid.uuid4().hex, "type": "ping"})
                    last_ping = time.time()
                try:
                    msg = await ws.receive(timeout=5)
                except asyncio.TimeoutError:
                    # audit4: a feed that answers nothing, not even a pong, for 30 s is dead
                    if time.time() - last_frame > 30:
                        raise RuntimeError("kucoin feed silent for 30 s")
                    continue
                last_frame = time.time()
                if msg.type != aiohttp.WSMsgType.TEXT:
                    raise RuntimeError(f"ws message {msg.type}")
                d = json.loads(msg.data)
                if d.get("type") != "message":
                    continue
                sym = d["topic"].split(":", 1)[1]
                data = d["data"]
                got = time.time()
                if d["topic"].startswith("/market/match:"):
                    fh = self.events.get(data.get("symbol", sym)) if self.events else None
                    if fh is not None:
                        fh.write(json.dumps({
                            "s": data.get("symbol", sym), "k": "t",
                            "ts": int(int(data.get("time") or 0) // 1_000_000), "rx": round(got, 3),
                            "p": float(data.get("price") or 0), "q": float(data.get("size") or 0),
                            "side": data.get("side"), "mo": data.get("makerOrderId"),
                            "to": data.get("takerOrderId")}, separators=(",", ":")) + "\n")
                    continue
                bids = [(float(p), float(s)) for p, s in data["bids"][:LEVELS] if float(s) > 0]
                asks = [(float(p), float(s)) for p, s in data["asks"][:LEVELS] if float(s) > 0]
                self.latest[sym] = (int(data.get("timestamp") or 0), bids, asks, got)
                self.messages += 1
                fh = self.events.get(sym) if self.events else None
                if fh is not None:
                    fh.write(json.dumps({"s": sym, "ts": int(data.get("timestamp") or 0),
                                                  "rx": round(got, 3), "b": bids[:10], "a": asks[:10]},
                                                 separators=(",", ":")) + "\n")


class SolanaPrices:
    """Jupiter's keyless USD price for Solana mints, every 5 s.

    The pool side of a Solana route cannot be read at 1 s without a key
    (keyless quotes are 0.5 req/s), but the price endpoint takes many mints
    per request and is cached 5 s at the edge, so 50 mints cost one request
    per 5 s. The price is Jupiter's aggregate over Solana venues, not the
    route's own pool; depth is left to the route's TVL."""

    URL = "https://lite-api.jup.ag/price/v3"

    def __init__(self, session: aiohttp.ClientSession, mints: list[str]) -> None:
        self.session = session
        self.mints = sorted(set(mints))
        self.latest: dict[str, tuple] = {}
        self.errors = 0

    async def run(self, stop: asyncio.Event) -> None:
        while not stop.is_set():
            started = time.time()
            for i in range(0, len(self.mints), 50):
                chunk = self.mints[i: i + 50]
                try:
                    async with self.session.get(self.URL, params={"ids": ",".join(chunk)},
                                                timeout=aiohttp.ClientTimeout(total=10)) as r:
                        j = await r.json(content_type=None)
                    for mint, v in (j or {}).items():
                        if isinstance(v, dict) and v.get("usdPrice"):
                            self.latest[mint] = (float(v["usdPrice"]), int(v.get("blockId") or 0),
                                                 float(v.get("liquidity") or 0), time.time())
                except Exception as exc:  # noqa: BLE001
                    self.errors += 1
                    log.debug("jupiter price failed: %r", exc)
                await asyncio.sleep(2.1)  # <= 0.5 requests/s keyless
            await asyncio.sleep(max(0.0, 5.0 - (time.time() - started)))


def build_solana_row(spec: dict, px: tuple, book: tuple, now: float) -> dict | None:
    """A row for a Solana route: the pool price is Jupiter's USD price; the
    depth is the engine's half-TVL model on the route's pool TVL."""
    usd, slot, liq, got_at = px
    kucoin_ts, bids, asks, book_got = book
    if not bids or not asks or bids[0][0] >= asks[0][0] or usd <= 0:
        return None
    fee = spec["fee_bps"] / 10_000.0
    tvl = float(spec.get("tvl_usd") or 0.0)
    rb = tvl / 2.0 / usd if tvl > 0 else 0.0
    dex_slip = slip_sell(rb, fee, NOMINAL / usd)
    disc = float(spec.get("discount", 0.2))
    taker = spec["cex_taker_fee_bps"] * (1 - disc)
    breakeven = taker + spec["fee_bps"] + dex_slip * 1e4 + 0.02 / NOMINAL * 1e4
    edge = max((bids[0][0] / usd - 1) * 1e4, (1 - asks[0][0] / usd) * 1e4)
    return {
        "t": round(now, 3), "route": spec["route_id"], "token": spec["token"], "venue": spec["venue"],
        "symbol": spec["symbol"], "chain": "solana", "strategy": "two_point",
        "spot": usd, "reference": usd, "bridge": 1.0, "bid": bids[0][0], "ask": asks[0][0],
        "sequence": 0, "book_ts": kucoin_ts, "book_got_at": round(book_got, 3),
        "price_source": "jupiter_price_v3", "price_age_s": round(now - got_at, 3), "slot": slot,
        "jupiter_liquidity": liq, "edge_bps": round(edge, 4), "breakeven_bps": round(breakeven, 4),
        "spread_bps": round(max(20.0, breakeven + 30.0), 4),
        "cex_taker_fee_bps": spec["cex_taker_fee_bps"], "bridge_taker_fee_bps": 0.0,
        "dex_fee_bps": spec["fee_bps"], "dex_slip_bps": round(dex_slip * 1e4, 4), "cex_slip_bps": 0.0,
        "gas_usd": 0.02, "latency_s": 2.0, "max_notional_usd": spec.get("max_notional_usd"),
        "kcs_discount": disc, "nominal": NOMINAL, "depth_source": "synthetic_half_tvl",
        "pool_tvl_usd": tvl, "side": "", "crossing_usd": 0.0, "fill_usd": 0.0, "consumed": [],
        "bids": [[p, s] for p, s in bids[:LEVELS]], "asks": [[p, s] for p, s in asks[:LEVELS]],
    }


class RestBooks:
    """Other venues' books by REST through scan_venues' own parsers."""

    def __init__(self, venue: str, symbols: list[str], rate: float) -> None:
        import scripts.scan_venues as sv
        from arbsim.exchanges.http import HttpClient

        self.venue_name = venue
        self.venue = sv.build_venues()[venue]
        self.symbols = sorted(set(symbols))
        self.http = HttpClient(rate_per_second=rate, timeout_seconds=4.0, max_retries=0,
                               max_concurrent=8)
        self.latest: dict[str, tuple] = {}
        self.errors = 0

    async def __aenter__(self):
        await self.http.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.http.__aexit__(*exc)

    async def run(self, stop: asyncio.Event) -> None:
        """Poll every symbol once a second, independently of the sampler, so
        a slow round trip delays a book, never the 1-second row clock."""
        while not stop.is_set():
            started = time.time()
            try:
                await self.poll()
            except Exception as exc:  # noqa: BLE001
                log.debug("%s poll failed: %r", self.venue_name, exc)
            await asyncio.sleep(max(0.0, 1.0 - (time.time() - started)))

    async def poll(self) -> None:
        async def one(sym):
            try:
                b = await self.venue.book(self.http, sym)
            except Exception:  # noqa: BLE001
                self.errors += 1
                return
            if b is None or not b.bids or not b.asks:
                self.errors += 1
                return
            self.latest[sym] = (int(b.timestamp_ms or 0),
                                [(l.price, l.size) for l in b.bids[:LEVELS]],
                                [(l.price, l.size) for l in b.asks[:LEVELS]], time.time())
        await asyncio.gather(*(one(s) for s in self.symbols))


# ---------------------------------------------------------------------------
# rows
# ---------------------------------------------------------------------------


def slip_sell(rb: float, fee: float, qty: float) -> float:
    x = qty * (1.0 - fee)
    return x / (rb + x) if rb > 0 else 0.0


def _inrange_base(meta: dict, st: dict, base_is0: bool):
    """audit4: the base token's in-range virtual reserve of a V3/V4 pool
    (L / sqrtP for token0, L x sqrtP for token1, in token units), i.e. the depth
    of the current tick range as a constant-product curve; None for V2."""
    L = st.get("liquidity")
    if not L or meta.get("kind") not in ("v3", "v4"):
        return None
    try:
        d0, d1 = int(meta["d0"]), int(meta["d1"])
        price_raw = st["p1_per_0"] * 10 ** (d1 - d0)
        sq = math.sqrt(price_raw)
        if sq <= 0:
            return None
        return (L / sq) / 10 ** d0 if base_is0 else (L * sq) / 10 ** d1
    except Exception:  # noqa: BLE001
        return None


def build_row(spec: dict, meta: dict, st: dict, book: tuple, bridge: tuple | None,
              gas_usd: float, block: int | None, now: float) -> dict | None:
    kucoin_ts, bids, asks, got_at = book
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    base_is0 = meta["token0"].lower() == spec["base_address"].lower()
    price_native = st["p1_per_0"] if base_is0 else 1.0 / st["p1_per_0"]
    if spec["quote_usd"] == "bridge":
        if bridge is None or not bridge[1] or not bridge[2]:
            return None
        bridge_usd = 0.5 * (bridge[1][0][0] + bridge[2][0][0])
    else:
        bridge_usd = 1.0
    reference = price_native * bridge_usd
    fee = spec["fee_bps"] / 10_000.0
    if meta["kind"] == "v2" and st["r0"]:
        rb = st["r0"] if base_is0 else st["r1"]
        depth_source = "reserves"
    else:
        tvl = float(spec.get("tvl_usd") or 0.0)
        rb = tvl / 2.0 / reference if reference > 0 and tvl > 0 else 0.0
        depth_source = "synthetic_half_tvl"
    qty = NOMINAL / reference if reference > 0 else 0.0
    dex_slip = slip_sell(rb, fee, qty)
    disc = float(spec.get("discount", 0.2))
    taker = spec["cex_taker_fee_bps"] * (1 - disc)
    bridge_fee = (spec.get("bridge_taker_fee_bps") or 0.0) * (1 - disc)
    tri = spec["strategy"] == "triangular"
    cex_slip = 0.0
    if tri and qty > 0:
        left, got = qty, 0.0
        for p, s in bids:
            take = min(left, s)
            got += take * p
            left -= take
            if left <= 0:
                break
        if left <= 0 and got > 0:
            cex_slip = 1.0 - (got / qty) / bids[0][0]
    conv = 1.0 if spec.get("needs_stable_conversion") else 0.0
    breakeven = (taker + (bridge_fee if tri else 0.0) + spec["fee_bps"] + dex_slip * 1e4
                 + cex_slip * 1e4 + conv + gas_usd / NOMINAL * 1e4)
    spread = max(20.0, min(1000.0, breakeven + 30.0))
    edge = max((bids[0][0] / reference - 1) * 1e4, (1 - asks[0][0] / reference) * 1e4)
    row = {
        "t": round(now, 3), "route": spec["route_id"], "token": spec["token"],
        "venue": spec["venue"], "symbol": spec["symbol"], "chain": spec["chain"],
        "strategy": spec["strategy"],
        "spot": price_native, "reference": reference, "bridge": bridge_usd,
        "bid": bids[0][0], "ask": asks[0][0], "sequence": 0,
        "book_ts": kucoin_ts, "book_got_at": round(got_at, 3),
        "edge_bps": round(edge, 4), "breakeven_bps": round(breakeven, 4),
        "spread_bps": round(spread, 4),
        "cex_taker_fee_bps": spec["cex_taker_fee_bps"],
        "bridge_taker_fee_bps": spec.get("bridge_taker_fee_bps") or 0.0,
        "dex_fee_bps": spec["fee_bps"], "dex_slip_bps": round(dex_slip * 1e4, 4),
        "cex_slip_bps": round(cex_slip * 1e4, 4), "gas_usd": round(gas_usd, 6),
        "latency_s": LATENCY.get(spec["chain"], 12.0),
        "max_notional_usd": spec.get("max_notional_usd"), "kcs_discount": disc,
        "nominal": NOMINAL, "depth_source": depth_source, "pool_tvl_usd": spec.get("tvl_usd"),
        "v3_liquidity": st.get("liquidity"), "block": block,
        "inrange_base": _inrange_base(meta, st, base_is0),
        "side": "", "crossing_usd": 0.0, "fill_usd": 0.0, "consumed": [],
        "bids": [[p, s] for p, s in bids[:LEVELS]], "asks": [[p, s] for p, s in asks[:LEVELS]],
    }
    if tri and bridge is not None:
        row["bridge_bids"] = [[p, s] for p, s in bridge[1][:5]]
        row["bridge_asks"] = [[p, s] for p, s in bridge[2][:5]]
    return row


# ---------------------------------------------------------------------------
# main loop
# ---------------------------------------------------------------------------


async def native_prices(session) -> dict[str, float]:
    async with session.get("https://api.kucoin.com/api/v1/market/allTickers") as r:
        j = await r.json(content_type=None)
    out = {}
    for t in j["data"]["ticker"]:
        if t["symbol"] in ("BNB-USDT", "ETH-USDT", "AVAX-USDT"):
            out[t["symbol"].split("-")[0]] = 0.5 * (float(t["buy"]) + float(t["sell"]))
    return out


def safe_name(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in text)[:150]


async def run(args) -> None:
    specs = json.loads(Path(args.specs).read_text())
    out_dir = Path(args.output)
    (out_dir / "rows").mkdir(parents=True, exist_ok=True)
    (out_dir / "specs.json").write_text(json.dumps(specs, indent=1))
    out_path = out_dir
    stop = asyncio.Event()
    async with aiohttp.ClientSession(headers={"User-Agent": "audit3-recorder/1.0"}) as session:
        chains = {c: Chain(session, c) for c in sorted({s["chain"] for s in specs}) if c in RPCS}
        readers = {c: PoolReader(chains[c], [s for s in specs if s["chain"] == c]) for c in chains}
        for c, r in readers.items():
            await r.resolve()
            log.info("%s: %d pools resolved (%s)", c, len(r.meta),
                     {k: sum(1 for m in r.meta.values() if m["kind"] == k) for k in ("v3", "v2", None)})
        # audit4: keep what was resolved (token order, decimals, kind) so a replay
        # can rebuild in-range V3 depth from the recorded liquidity
        (out_dir / f"pools_meta_{int(time.time())}.json").write_text(json.dumps(
            {c: r.meta for c, r in readers.items()}, indent=0))
        ku_syms = [s["symbol"] for s in specs if s["venue"] == "kucoin"]
        ku_syms += [s["bridge_symbol"] for s in specs if s["venue"] == "kucoin" and s.get("bridge_symbol")]
        ku_syms = sorted(set(ku_syms))
        token_syms = {s["symbol"] for s in specs if s["venue"] == "kucoin"}
        events = None
        if args.events:
            (out_dir / "events").mkdir(exist_ok=True)
            events = {sym: open(out_dir / "events" / f"{safe_name(sym)}.jsonl", "a", encoding="utf-8")
                      for sym in token_syms}
        latest: dict = {}
        # one connection per 100 markets: depth + trade topics stay under
        # KuCoin's 400 subscriptions per connection
        kus = [KucoinBooks(session, ku_syms[i: i + 100], events=events,
                           event_symbols=token_syms & set(ku_syms[i: i + 100]), latest=latest)
               for i in range(0, len(ku_syms), 100)]
        ku = kus[0] if kus else None
        rest: dict = {}
        ws_venues = {v.strip() for v in (args.ws_venues or "").split(",") if v.strip()}
        for v in sorted({s["venue"] for s in specs} - {"kucoin"}):
            syms = [s["symbol"] for s in specs if s["venue"] == v]
            syms += [s["bridge_symbol"] for s in specs if s["venue"] == v and s.get("bridge_symbol")]
            if v in ws_venues:
                from ws_venues import WsBooks
                rest[v] = WsBooks(session, v, syms)
                log.info("%s: %d book symbol(s) by public websocket", v, len(set(syms)))
                continue
            rate = json.loads(args.rest_rates).get(v, args.rest_rate) if args.rest_rates else args.rest_rate
            rest[v] = await RestBooks(v, syms, rate).__aenter__()
            log.info("%s: %d book symbol(s) by REST at %.1f req/s", v, len(set(syms)), rate)
        sol_mints = [s["base_address"] for s in specs if s["chain"] == "solana"]
        sol = SolanaPrices(session, sol_mints) if sol_mints else None
        if sol:
            log.info("solana: %d mint(s) priced from Jupiter every 5 s", len(set(sol_mints)))
        ws_tasks = [asyncio.create_task(k.run(stop)) for k in kus]
        if sol:
            ws_tasks.append(asyncio.create_task(sol.run(stop)))
        rest_tasks = [asyncio.create_task(rb.run(stop)) for rb in rest.values()]
        handles = {s["route_id"]: open(out_dir / "rows" / f"{safe_name(s['route_id'])}.jsonl", "a",
                                       encoding="utf-8") for s in specs}
        gas: dict[str, float] = {}
        gas_at = 0.0
        deadline = time.time() + args.duration
        written = skipped = samples = 0
        route_errors: dict = {}
        last_log = time.time()
        await asyncio.sleep(3.0)  # let the websocket fill
        if True:
            while time.time() < deadline:
                tick = math.floor(time.time()) + 1.0
                await asyncio.sleep(max(0.0, tick - time.time()))
                if time.time() - gas_at > 600:
                    try:
                        nat = await native_prices(session)
                        for c, ch in chains.items():
                            wei = int(await ch.rpc("eth_gasPrice", []), 16)
                            gas[c] = wei * SWAP_GAS / 1e18 * nat.get(NATIVE[c], 0.0)
                        gas_at = time.time()
                    except Exception as exc:  # noqa: BLE001
                        log.warning("gas refresh failed: %r", exc)
                        gas_at = time.time() - 540
                reads = await asyncio.gather(
                    *(r.read() for r in readers.values()),
                    return_exceptions=True,
                )
                now = time.time()
                pool_states = {}
                blocks = {}
                for c, res in zip(readers, reads[: len(readers)]):
                    if isinstance(res, BaseException):
                        log.debug("%s pool read failed: %r", c, res)
                        continue
                    pool_states[c], blocks[c] = res
                samples += 1
                for s in specs:
                    # one route's bad input (a drained pool, a malformed book level) must cost that
                    # route one sample, not the recording: batch 2 died on an unguarded exception
                    # here at 2026-09-28 17:17:20 UTC with its traceback cut off
                    try:
                        c = s["chain"]
                        if c == "solana":
                            books = latest if s["venue"] == "kucoin" else (
                                rest[s["venue"]].latest if s["venue"] in rest else {})
                            px = sol.latest.get(s["base_address"]) if sol else None
                            book = books.get(s["symbol"])
                            row = build_solana_row(s, px, book, now) if px and book else None
                            if row is None:
                                skipped += 1
                                continue
                            handles[s["route_id"]].write(json.dumps(row) + "\n")
                            written += 1
                            continue
                        st = pool_states.get(c, {}).get(s["pool"].lower())
                        meta = readers[c].meta.get(s["pool"].lower()) if c in readers else None
                        books = latest if s["venue"] == "kucoin" else (
                            rest[s["venue"]].latest if s["venue"] in rest else {})
                        book = books.get(s["symbol"])
                        bridge = books.get(s["bridge_symbol"]) if s.get("bridge_symbol") else None
                        if st is None or meta is None or book is None:
                            skipped += 1
                            continue
                        row = build_row(s, meta, st, book, bridge, gas.get(c, 0.0), blocks.get(c), now)
                        if row is None:
                            skipped += 1
                            continue
                        handles[s["route_id"]].write(json.dumps(row) + "\n")
                        written += 1
                    except Exception:  # noqa: BLE001
                        skipped += 1
                        route_errors[s["route_id"]] = route_errors.get(s["route_id"], 0) + 1
                        if route_errors[s["route_id"]] in (1, 10, 100, 1000):
                            log.exception("row for %s failed (%d so far); skipped",
                                          s["route_id"], route_errors[s["route_id"]])
                try:
                    for h in handles.values():
                        h.flush()
                    if events is not None:
                        for h in events.values():
                            h.flush()
                except Exception:  # noqa: BLE001
                    # audit4: a failed flush (disk, antivirus lock) must not end the day
                    log.exception("flush failed; continuing")
                if time.time() - last_log > 300:
                    last_log = time.time()
                    log.info("samples %d, rows %d, skipped %d, ws msgs %s, reconnects %s, seeded %s, "
                             "rest errors %s, rpc failures %s, route errors %d",
                             samples, written, skipped, sum(k.messages for k in kus),
                             sum(k.reconnects for k in kus), sum(k.seeded for k in kus),
                             {v: r.errors for v, r in rest.items()},
                             {c: ch.failures for c, ch in chains.items()}, sum(route_errors.values()))
        stop.set()
        for task in ws_tasks:
            task.cancel()
        for task in rest_tasks:
            task.cancel()
        for h in handles.values():
            h.close()
        if events is not None:
            for h in events.values():
                h.close()
        for r in rest.values():
            if hasattr(r, "__aexit__"):
                await r.__aexit__(None, None, None)
    log.info("done: %d samples, %d rows, %d skipped -> %s", samples, written, skipped, out_path)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--specs", required=True)
    ap.add_argument("--duration", type=float, default=21600.0)
    ap.add_argument("--output", required=True, help="output directory (rows/, events/, specs.json)")
    ap.add_argument("--rest-rate", type=float, default=5.0, help="per non-KuCoin venue, req/s")
    ap.add_argument("--events", action="store_true",
                    help="also log every KuCoin token-book change and trade print (events/)")
    ap.add_argument("--ws-venues", default="",
                    help="non-KuCoin venues to read by public websocket (gate,okx,bybit,htx,bingx,mexc)")
    ap.add_argument("--rest-rates", default=None,
                    help='per-venue REST rates as JSON, e.g. {"mexc": 25, "gate": 15}')
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
