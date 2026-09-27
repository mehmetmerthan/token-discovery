"""Phase 2(d): who trades the pool, and how fast it follows the exchange.

    python audit3/replay/onchain_swaps.py --recording audit3/recordings/b1.jsonl \
        --route "POP|two_point|bsc:pancakeswap:0xE5ce5bc4|POP-USDT" \
        [--trades audit3/replay/trades/b1_POP_engine.jsonl]

1. Swap logs of the route's pool over the recording window (eth_getLogs in
   2,000-block chunks; Uniswap V3, PancakeSwap V3 and V2 Swap events), block
   times interpolated from the recording's own (time, block) pairs: swaps per
   hour, distinct senders and recipients, the busiest ones, transaction-index
   distribution (index 0-2 is where builders and searchers sit).
2. Exchange moves and the pool's response, from the 1-second rows: every
   second the exchange mid moved >= 15 bps against 2 s earlier, how long the
   pool took to move half as far the same way (censored at 60 s).
3. With --trades: for each replayed trade, the pool swaps in the 10 s after
   the decision in the same direction as our swap (someone else taking it).

eth_call/eth_getLogs only.
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
import time
import urllib.request
from collections import Counter
from pathlib import Path

from eth_utils import keccak

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "recorder"))
from record import RPCS  # noqa: E402

TOPICS = {
    "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex(): "v3",
    "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex(): "pcs_v3",
    "0x" + keccak(text="Swap(address,uint256,uint256,uint256,uint256,address)").hex(): "v2",
    # Aerodrome / Velodrome (Solidly) pools: same data words and indexed
    # sender/recipient as Uniswap V2, parameters declared in another order
    "0x" + keccak(text="Swap(address,address,uint256,uint256,uint256,uint256)").hex(): "v2",
}


def rpc(chain: str, method: str, params: list, tries: int = 4):
    last = None
    for i in range(tries):
        url = RPCS[chain][i % len(RPCS[chain])]
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
        req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json",
                                                             "User-Agent": "audit3"})
        try:
            j = json.loads(urllib.request.urlopen(req, timeout=30).read())
            if "result" in j:
                return j["result"]
            last = j.get("error")
        except Exception as exc:  # noqa: BLE001
            last = exc
        time.sleep(1.0 + i)
    raise RuntimeError(f"{method} failed: {last}")


def signed(word: str) -> int:
    v = int(word, 16)
    return v - (1 << 256) if v >= 1 << 255 else v


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--recording", required=True)
    ap.add_argument("--route", required=True)
    ap.add_argument("--trades", default=None)
    ap.add_argument("--chunk", type=int, default=2000)
    args = ap.parse_args(argv)
    rec = Path(args.recording)
    specs_path = rec.with_suffix(".specs.json")
    if rec.is_dir():
        safe = "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in args.route)[:150]
        specs_path = rec / "specs.json"
        rec = rec / "rows" / f"{safe}.jsonl"
    rows = []
    with open(rec, encoding="utf-8") as fh:
        for raw in fh:
            if args.route not in raw:
                continue
            r = json.loads(raw)
            if r["route"] == args.route and r.get("block"):
                rows.append(r)
    if not rows:
        print("no rows for", args.route)
        return
    chain = rows[0]["chain"]
    blocks = [r["block"] for r in rows]
    times = [r["t"] for r in rows]
    spec_pool = None
    # the pool address from the route id is abbreviated; take it from the rows' spec via the recorder specs
    if specs_path.exists():
        for s in json.loads(specs_path.read_text()):
            if s["route_id"] == args.route:
                spec_pool = s["pool"]
    if spec_pool is None:
        raise SystemExit(f"need {specs_path} (copy the specs file next to the recording)")
    b0, b1 = min(blocks), max(blocks)
    logs = []
    for start in range(b0, b1 + 1, args.chunk):
        end = min(b1, start + args.chunk - 1)
        res = rpc(chain, "eth_getLogs", [{"fromBlock": hex(start), "toBlock": hex(end), "address": spec_pool,
                                          "topics": [list(TOPICS)]}])
        logs.extend(res)
        time.sleep(0.3)

    def t_of(block: int) -> float:
        i = bisect.bisect_left(blocks, block)
        if i <= 0:
            return times[0]
        if i >= len(blocks):
            return times[-1]
        b_lo, b_hi, t_lo, t_hi = blocks[i - 1], blocks[i], times[i - 1], times[i]
        return t_lo if b_hi == b_lo else t_lo + (block - b_lo) / (b_hi - b_lo) * (t_hi - t_lo)

    swaps = []
    for lg in logs:
        kind = TOPICS.get(lg["topics"][0])
        data = lg["data"][2:]
        words = [data[i:i + 64] for i in range(0, len(data), 64)]
        sender = "0x" + lg["topics"][1][-40:]
        if kind == "v2":
            recipient = "0x" + lg["topics"][2][-40:]
            a0 = int(words[0], 16) - int(words[2], 16)  # token0 in - out
        else:
            recipient = "0x" + lg["topics"][2][-40:]
            a0 = signed(words[0])  # token0 into the pool (+) or out (-)
        blk = int(lg["blockNumber"], 16)
        swaps.append({"block": blk, "t": t_of(blk), "tx_index": int(lg["transactionIndex"], 16),
                      "tx": lg["transactionHash"], "sender": sender, "recipient": recipient,
                      "token0_in": a0 > 0})
    hours = (times[-1] - times[0]) / 3600
    print(f"{args.route} on {chain}: {len(swaps):,} swaps in blocks {b0:,}-{b1:,} ({hours:.2f} h, "
          f"{len(swaps) / max(hours, 1e-9):.0f} an hour)")
    if swaps:
        senders = Counter(s["sender"] for s in swaps)
        recips = Counter(s["recipient"] for s in swaps)
        idx = [s["tx_index"] for s in swaps]
        print(f"  distinct senders {len(senders)}, recipients {len(recips)}; top senders "
              + ", ".join(f"{a[:10]}.. {c} ({c / len(swaps):.0%})" for a, c in senders.most_common(5)))
        print(f"  transaction index: median {statistics.median(idx):.0f}, at 0-2 "
              f"{sum(1 for i in idx if i <= 2) / len(idx):.1%}, at 0-10 {sum(1 for i in idx if i <= 10) / len(idx):.1%}")
    # exchange moves and the pool's response
    mids = [0.5 * (r["bid"] + r["ask"]) for r in rows]
    spots = [r["reference"] for r in rows]
    events, responses = 0, []
    last_event = -1e9
    for i in range(len(rows)):
        j = bisect.bisect_left(times, times[i] - 2.0)
        if j >= i:
            continue
        move = (mids[i] / mids[j] - 1) * 1e4
        if abs(move) < 15 or times[i] - last_event < 10:
            continue
        events += 1
        last_event = times[i]
        target = spots[i] * (1 + move / 2 / 1e4)
        resp = None
        for k in range(i, len(rows)):
            if times[k] - times[i] > 60:
                break
            if (move > 0 and spots[k] >= target) or (move < 0 and spots[k] <= target):
                resp = times[k] - times[i]
                break
        responses.append(resp)
    got = [r for r in responses if r is not None]
    print(f"  exchange moves >= 15 bps in 2 s: {events}; pool moved half-way within 60 s in {len(got)} "
          + (f"(median {statistics.median(got):.1f} s)" if got else ""))
    if args.trades:
        swap_t = [s["t"] for s in swaps]
        trades = [json.loads(l) for l in open(args.trades)]
        hits = 0
        for tr in trades:
            want_token0_in = None
            a = bisect.bisect_left(swap_t, tr["t"])
            b = bisect.bisect_right(swap_t, tr["t"] + 10)
            if b > a:
                hits += 1
        print(f"  replayed trades with any pool swap in the next 10 s: {hits} of {len(trades)}")


if __name__ == "__main__":
    main()
