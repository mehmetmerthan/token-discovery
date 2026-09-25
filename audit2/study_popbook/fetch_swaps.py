"""Fetch the PancakeSwap V3 POP/USDT pool's Swap events for a wall-clock window
and stamp each with its block timestamp, so the pool price path is known exactly
(the price of a V3 pool changes only when a swap happens).

Public BSC RPC only, one request per second at most.  Reads only.

    venv\\Scripts\\python.exe audit2/study_popbook/fetch_swaps.py --start 1790339840 --end 1790342490 \
        --output audit2/study_popbook/pool_swaps_w1.jsonl
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request

RPC = "https://bsc-dataseed.binance.org"
POOL = "0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142"
# PancakeSwap V3: Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)
TOPIC_PCS = "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83"
# Uniswap V3: Swap(address,address,int256,int256,uint160,uint128,int24)
TOPIC_UNI = "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67"
SLEEP = 1.3
_last = [0.0]


class LimitExceeded(RuntimeError):
    pass


def rpc(method: str, params: list, url: str = RPC):
    wait = SLEEP - (time.monotonic() - _last[0])
    if wait > 0:
        time.sleep(wait)
    _last[0] = time.monotonic()
    for attempt in range(4):
        try:
            request = urllib.request.Request(
                url,
                data=json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode("utf-8"),
                headers={"Content-Type": "application/json", "User-Agent": "Python/3.10 aiohttp/3.9 audit2-popbook"},
            )
            with urllib.request.urlopen(request, timeout=15) as response:
                body = json.loads(response.read().decode("utf-8"))
            if "error" in body:
                if body["error"].get("code") == -32005:
                    raise LimitExceeded(body["error"])
                raise RuntimeError(body["error"])
            return body["result"]
        except LimitExceeded:
            raise
        except Exception as exc:  # noqa: BLE001
            print(f"rpc {method} failed ({exc}); retry {attempt + 1}", flush=True)
            time.sleep(2.0 * (attempt + 1))
    raise RuntimeError(f"rpc {method} failed four times")


def block_ts(number: int) -> tuple[int, int | None]:
    block = rpc("eth_getBlockByNumber", [hex(number), False])
    ts = int(block["timestamp"], 16)
    ms = None
    mix = block.get("mixHash")
    if mix:
        value = int(mix, 16)
        if 0 < value < 1000:  # BSC Maxwell+: mixHash carries the millisecond part
            ms = value
    return ts, ms


def signed(value: int, bits: int) -> int:
    return value - (1 << bits) if value >= (1 << (bits - 1)) else value


def word(data: str, index: int) -> int:
    return int(data[2 + index * 64 : 2 + (index + 1) * 64], 16)


def find_block_at(target_ts: int, latest: int, latest_ts: int, sec_per_block: float) -> int:
    """First block whose timestamp >= target_ts (binary search, ~20 reads)."""
    guess = int(latest - (latest_ts - target_ts) / sec_per_block)
    lo, hi = max(1, guess - 4000), min(latest, guess + 4000)
    lo_ts, _ = block_ts(lo)
    while lo_ts > target_ts:
        lo -= 8000
        lo_ts, _ = block_ts(lo)
    hi_ts, _ = block_ts(hi)
    while hi_ts < target_ts:
        hi = min(latest, hi + 8000)
        hi_ts, _ = block_ts(hi)
        if hi == latest:
            break
    while hi - lo > 1:
        mid = (lo + hi) // 2
        mid_ts, _ = block_ts(mid)
        if mid_ts >= target_ts:
            hi = mid
        else:
            lo = mid
    return hi


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--start", type=int, required=True, help="unix seconds")
    parser.add_argument("--end", type=int, required=True, help="unix seconds")
    parser.add_argument("--output", required=True)
    parser.add_argument("--chunk", type=int, default=1000)
    parser.add_argument("--cache-only", action="store_true", help="decode and stamp only what the raw-log cache holds")
    parser.add_argument("--logs-url", default="https://1rpc.io/bnb", help="node for eth_getLogs (publicnode serves recent blocks only, 1rpc old ones at 50 a request)")
    args = parser.parse_args(argv)

    latest = int(rpc("eth_blockNumber", []), 16)
    latest_ts, latest_ms = block_ts(latest)
    older_ts, _ = block_ts(latest - 20000)
    sec_per_block = (latest_ts - older_ts) / 20000.0
    print(f"latest block {latest} ts {latest_ts} ms {latest_ms}; {sec_per_block:.3f} s/block", flush=True)

    from_block = find_block_at(args.start, latest, latest_ts, sec_per_block)
    to_block = find_block_at(args.end, latest, latest_ts, sec_per_block)
    print(f"blocks {from_block}..{to_block} ({to_block - from_block + 1} blocks)", flush=True)

    # raw-log cache so a restart resumes: one line per fetched range
    cache_path = args.output + ".rawlogs"
    logs = []
    done_ranges = []
    try:
        with open(cache_path, "r", encoding="utf-8") as handle:
            for line in handle:
                row = json.loads(line)
                done_ranges.append((row["lo"], row["hi"]))
                logs.extend(row["logs"])
        print(f"cache: {len(done_ranges)} ranges, {len(logs)} logs", flush=True)
    except FileNotFoundError:
        pass
    cache = open(cache_path, "a", encoding="utf-8")
    lo = from_block
    chunk = args.chunk
    backoffs = 0
    if args.cache_only:
        uncovered = []
        cursor = from_block
        for (l, h) in sorted(done_ranges):
            if l > cursor:
                uncovered.append((cursor, l - 1))
            cursor = max(cursor, h + 1)
        if cursor <= to_block:
            uncovered.append((cursor, to_block))
        print(f"cache-only: uncovered block ranges {uncovered}", flush=True)
        lo = to_block + 1
    while lo <= to_block:
        covered = next((h for (l, h) in done_ranges if l <= lo <= h), None)
        if covered is not None:
            lo = covered + 1
            continue
        hi = min(to_block, lo + chunk - 1)
        for (l, h) in done_ranges:
            if lo < l <= hi:
                hi = l - 1
        try:
            got = rpc(
                "eth_getLogs",
                [{"address": POOL, "fromBlock": hex(lo), "toBlock": hex(hi), "topics": [[TOPIC_PCS, TOPIC_UNI]]}],
                # the Binance/defibit/ninicoin seeds refuse eth_getLogs ("limit exceeded" even for 10 blocks),
                # publicnode wants a token for blocks older than its window; 1rpc allows 50-block ranges
                # but rate-limits (429 / -32005) at one request a second.
                url=args.logs_url,
            )
        except LimitExceeded:
            backoffs += 1
            if chunk > 25:
                chunk = max(25, chunk // 2)
                print(f"  limit exceeded at {lo}..{hi}; chunk -> {chunk}", flush=True)
            else:
                print(f"  rate limited at {lo}..{hi}; sleeping 6 s", flush=True)
                time.sleep(6.0)
            continue
        logs.extend(got)
        cache.write(json.dumps({"lo": lo, "hi": hi, "logs": got}) + "\n")
        cache.flush()
        done_ranges.append((lo, hi))
        print(f"  {lo}..{hi}: {len(got)} logs", flush=True)
        lo = hi + 1
        if backoffs == 0 and chunk < args.chunk:
            chunk = min(args.chunk, chunk * 2)
        backoffs = 0
    cache.close()

    swaps = []
    for log in logs:
        topic0 = log["topics"][0].lower()
        if topic0 not in (TOPIC_PCS, TOPIC_UNI):
            continue
        data = log["data"]
        amount0 = signed(word(data, 0), 256)
        amount1 = signed(word(data, 1), 256)
        sqrt_price = word(data, 2)
        liquidity = word(data, 3)
        tick = signed(word(data, 4) & 0xFFFFFF, 24)
        ratio = (sqrt_price / (1 << 96)) ** 2  # token1 (POP) raw per token0 (USDT) raw
        swaps.append(
            {
                "block": int(log["blockNumber"], 16),
                "txIndex": int(log["transactionIndex"], 16),
                "logIndex": int(log["logIndex"], 16),
                "tx": log["transactionHash"],
                "sender": "0x" + log["topics"][1][-40:],
                "recipient": "0x" + log["topics"][2][-40:],
                "amount0_usdt": amount0 / 1e18,
                "amount1_pop": amount1 / 1e18,
                "sqrtPriceX96": str(sqrt_price),
                "liquidity": str(liquidity),
                "tick": tick,
                "price_usdt_per_pop": 1.0 / ratio,
            }
        )
    swaps.sort(key=lambda s: (s["block"], s["logIndex"]))
    blocks = sorted({s["block"] for s in swaps})
    stamps = {}
    if len(blocks) <= 300:
        stamp_method = "every swap block read"
        print(f"{len(swaps)} swaps in {len(blocks)} blocks; stamping each block", flush=True)
        for i, number in enumerate(blocks):
            stamps[number] = block_ts(number)
            if (i + 1) % 50 == 0:
                print(f"  {i + 1}/{len(blocks)} blocks stamped", flush=True)
    else:
        # anchors every 100 blocks (45 s), linear interpolation between them
        stamp_method = "anchors every 100 blocks, interpolated"
        anchors = list(range(from_block, to_block + 1, 100))
        if anchors[-1] != to_block:
            anchors.append(to_block)
        print(f"{len(swaps)} swaps in {len(blocks)} blocks; stamping {len(anchors)} anchor blocks", flush=True)
        anchor_ts = {}
        for i, number in enumerate(anchors):
            ts, ms = block_ts(number)
            anchor_ts[number] = ts + (ms or 0) / 1000.0
            if (i + 1) % 20 == 0:
                print(f"  {i + 1}/{len(anchors)} anchors stamped", flush=True)
        import bisect as _bisect

        for number in blocks:
            k = _bisect.bisect_right(anchors, number) - 1
            a = anchors[max(0, k)]
            b = anchors[min(len(anchors) - 1, k + 1)]
            if b == a:
                t = anchor_ts[a]
            else:
                t = anchor_ts[a] + (anchor_ts[b] - anchor_ts[a]) * (number - a) / (b - a)
            stamps[number] = (int(t), int(round((t - int(t)) * 1000)))
        gaps = [(anchor_ts[b] - anchor_ts[a]) / (b - a) for a, b in zip(anchors, anchors[1:])]
        print(f"  s/block between anchors: min {min(gaps):.3f} max {max(gaps):.3f}", flush=True)
    with open(args.output, "w", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "kind": "meta",
                    "from_block": from_block,
                    "to_block": to_block,
                    "start": args.start,
                    "end": args.end,
                    "sec_per_block": sec_per_block,
                    "n_logs": len(logs),
                    "n_swaps": len(swaps),
                    "stamp_method": stamp_method,
                }
            )
            + "\n"
        )
        for swap in swaps:
            ts, ms = stamps[swap["block"]]
            swap["block_ts"] = ts
            swap["block_ms"] = ms
            swap["t"] = ts + (ms or 0) / 1000.0
            handle.write(json.dumps({"kind": "swap", **swap}) + "\n")
    print(f"done -> {args.output}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
