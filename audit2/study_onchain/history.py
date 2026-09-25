"""Part A: who swaps in the POP, HANA, UB and AKE pools, from the chain (read-only).

Fetches every V3 Swap log of each pool over N blocks ending at TO_BLOCK (default: latest),
in ranges of <= 1000 blocks, then eth_getTransactionByHash for every tx (batched) for the
sender ('from'), the contract called ('to') and the gas price. Writes:
  <prefix>_swaps.jsonl  one line per swap
  <prefix>_summary.json tables per pool

Usage: history.py PREFIX RPC_URL MIN_INTERVAL_S N_BLOCKS [TO_BLOCK]
"""
import collections
import json
import os
import statistics
import sys
import time
import urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

TOPICS = [common.TOPIC_V3_SWAP_UNI, common.TOPIC_V3_SWAP_PCS]
SYMS = ["POP", "HANA", "UB", "AKE"]


def bnb_usdt():
    req = urllib.request.Request("https://api.kucoin.com/api/v1/market/orderbook/level1?symbol=BNB-USDT",
                                 headers={"User-Agent": "audit2-study-onchain/1.0"})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.load(r)
    return float(d["data"]["price"])


def fetch_logs(ep, addr, b_from, b_to):
    logs = []
    b = b_from
    while b <= b_to:
        e = min(b + 999, b_to)
        flt = {"fromBlock": hex(b), "toBlock": hex(e), "address": addr, "topics": [TOPICS]}
        logs.extend(ep.call("eth_getLogs", [flt]))
        b = e + 1
    return logs


def main():
    prefix, url, min_interval, n_blocks = sys.argv[1], sys.argv[2], float(sys.argv[3]), int(sys.argv[4])
    ep = common.Endpoint(url, min_interval=min_interval, timeout=30)
    meta = common.pool_metadata(ep)
    bnb = bnb_usdt()
    to_block = int(sys.argv[5]) if len(sys.argv) > 5 else common.hex_to_int(ep.call("eth_blockNumber", []))
    from_block = to_block - n_blocks + 1
    print(f"window blocks {from_block}..{to_block} ({n_blocks}), BNB {bnb:.2f} USDT, rpc {url}", flush=True)

    swaps = []
    for sym in SYMS:
        m = meta[sym]
        addr = m["pool"]
        # price before the first swap of the window: the last swap in the 1000 blocks before it
        # (public nodes do not serve slot0 at a block 5000 back: "missing trie node")
        pre = fetch_logs(ep, addr, from_block - 1000, from_block - 1)
        pre.sort(key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))
        if pre:
            sqrt_prev = common.decode_v3_swap(pre[-1]["data"])[2]
            p_prev = common.token_price_from_sqrt(m, sqrt_prev)
        else:
            p_prev = None
        logs = fetch_logs(ep, addr, from_block, to_block)
        logs.sort(key=lambda lg: (int(lg["blockNumber"], 16), int(lg["logIndex"], 16)))
        quote_usd = bnb if m["quote_symbol"].upper() == "WBNB" else 1.0
        qdec = m["dec1"] if m["quote_side"] == 1 else m["dec0"]
        tdec = m["dec0"] if m["quote_side"] == 1 else m["dec1"]
        for lg in logs:
            a0, a1, sp, liq, tick = common.decode_v3_swap(lg["data"])
            aq = a1 if m["quote_side"] == 1 else a0
            at = a0 if m["quote_side"] == 1 else a1
            p = common.token_price_from_sqrt(m, sp)
            swaps.append({
                "sym": sym, "block": int(lg["blockNumber"], 16), "txi": int(lg["transactionIndex"], 16),
                "logi": int(lg["logIndex"], 16), "tx": lg["transactionHash"],
                "sender": common.topic_addr(lg["topics"][1]).lower(), "recipient": common.topic_addr(lg["topics"][2]).lower(),
                "quote_amt": aq / 10 ** qdec, "token_amt": at / 10 ** tdec,
                "usd": abs(aq) / 10 ** qdec * quote_usd,
                "side": "buy_token" if at < 0 else "sell_token",   # pool pays token out => trader buys token
                "p_before": p_prev, "p_after": p, "move_bps": (p / p_prev - 1) * 1e4 if p_prev else 0.0,
                "liquidity": str(liq), "tick": tick,
            })
            p_prev = p
        print(f"{sym}: {len(logs)} swaps, rpc calls so far {ep.calls}, errors {ep.errors}", flush=True)

    hashes = sorted({s["tx"] for s in swaps})
    txs = {}
    for i in range(0, len(hashes), 40):
        chunk = hashes[i:i + 40]
        res = ep.batch([("eth_getTransactionByHash", [h]) for h in chunk])
        for h, r in zip(chunk, res):
            if isinstance(r, dict) and "hash" in r:
                txs[h] = r
    print(f"{len(hashes)} txs, {len(txs)} resolved, rpc calls {ep.calls}, errors {ep.errors}", flush=True)
    for s in swaps:
        tx = txs.get(s["tx"])
        if tx:
            s["from"] = (tx.get("from") or "").lower()
            s["to"] = (tx.get("to") or "").lower()
            s["gas_price_gwei"] = int(tx.get("gasPrice", "0x0"), 16) / 1e9
            s["prio_gwei"] = int(tx["maxPriorityFeePerGas"], 16) / 1e9 if tx.get("maxPriorityFeePerGas") else None
            s["tx_type"] = int(tx.get("type", "0x0"), 16)
            s["gas_limit"] = int(tx.get("gas", "0x0"), 16)
            s["nonce"] = int(tx.get("nonce", "0x0"), 16)

    with open(prefix + "_swaps.jsonl", "w") as f:
        for s in swaps:
            f.write(json.dumps(s, separators=(",", ":")) + "\n")

    summary = {"window": {"from_block": from_block, "to_block": to_block, "n_blocks": n_blocks,
                          "bnb_usdt": bnb, "rpc": url, "fetched_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())},
               "pools": {}}
    for sym in SYMS:
        ss = [s for s in swaps if s["sym"] == sym]
        m = meta[sym]
        d = {"pool": m["pool"], "pair": f"{m['sym0']}/{m['sym1']}", "fee_ppm": m["fee"], "n_swaps": len(ss),
             "n_blocks_with_swaps": len({s["block"] for s in ss}), "usd_volume": round(sum(s["usd"] for s in ss), 2)}
        if not ss:
            summary["pools"][sym] = d
            continue
        txi = collections.Counter(s["txi"] for s in ss)
        d["txi_hist"] = {str(k): v for k, v in sorted(txi.items())}
        d["txi_0_2"] = sum(v for k, v in txi.items() if k <= 2)
        d["txi_0_2_share"] = round(d["txi_0_2"] / len(ss), 3)
        d["txi_median"] = statistics.median(s["txi"] for s in ss)
        d["txi_1"] = txi.get(1, 0)

        def top(key, n=12):
            cnt = collections.Counter(); vol = collections.Counter(); txis = collections.defaultdict(list)
            gas = collections.defaultdict(list); moves = collections.defaultdict(list)
            for s in ss:
                k = s.get(key) or "?"
                cnt[k] += 1; vol[k] += s["usd"]; txis[k].append(s["txi"]); moves[k].append(abs(s["move_bps"]))
                if s.get("gas_price_gwei") is not None:
                    gas[k].append(s["gas_price_gwei"])
            rows = []
            for k, c in cnt.most_common(n):
                rows.append({"addr": k, "label": common.label(k) or "-", "n": c, "usd": round(vol[k], 2),
                             "txi_median": statistics.median(txis[k]), "txi_le2": sum(1 for t in txis[k] if t <= 2),
                             "gas_gwei_median": round(statistics.median(gas[k]), 3) if gas[k] else None,
                             "abs_move_bps_median": round(statistics.median(moves[k]), 2)})
            by_vol = [{"addr": k, "label": common.label(k) or "-", "n": cnt[k], "usd": round(v, 2)} for k, v in vol.most_common(n)]
            return rows, by_vol, len(cnt)

        d["by_tx_from"], d["by_tx_from_volume"], d["distinct_tx_from"] = top("from")
        d["by_log_sender"], d["by_log_sender_volume"], d["distinct_log_sender"] = top("sender")
        d["by_tx_to"], d["by_tx_to_volume"], d["distinct_tx_to"] = top("to")
        unl = {s["sender"] for s in ss if not common.label(s["sender"])}
        d["distinct_unlabelled_log_senders"] = len(unl)
        d["swaps_via_unlabelled_sender"] = sum(1 for s in ss if not common.label(s["sender"]))
        d["swaps_via_unlabelled_sender_share"] = round(d["swaps_via_unlabelled_sender"] / len(ss), 3)
        # EOAs calling the pool directly (log sender == tx from)
        d["swaps_sender_is_eoa"] = sum(1 for s in ss if s.get("from") and s["sender"] == s["from"])
        # index 0-2 swaps by sender label
        lab = collections.Counter()
        for s in ss:
            if s["txi"] <= 2:
                lab[common.label(s["sender"]) or ("bot/unlabelled " + s["sender"][:10])] += 1
        d["txi_0_2_by_sender"] = dict(lab.most_common(12))
        gp = [s["gas_price_gwei"] for s in ss if s.get("gas_price_gwei") is not None]
        if gp:
            d["gas_gwei"] = {"min": round(min(gp), 3), "median": round(statistics.median(gp), 3), "p90": round(sorted(gp)[int(len(gp) * .9)], 3), "max": round(max(gp), 3)}
        mv = [abs(s["move_bps"]) for s in ss]
        d["abs_move_bps"] = {"median": round(statistics.median(mv), 2), "p90": round(sorted(mv)[int(len(mv) * .9)], 2), "max": round(max(mv), 2)}
        d["usd_per_swap"] = {"median": round(statistics.median(s["usd"] for s in ss), 2), "max": round(max(s["usd"] for s in ss), 2)}
        # same-block chains: blocks with >= 2 swaps, and whether the block's first swap was at txi 0-2
        per_block = collections.defaultdict(list)
        for s in ss:
            per_block[s["block"]].append(s)
        d["blocks_with_2plus_swaps"] = sum(1 for v in per_block.values() if len(v) >= 2)
        d["first_swap_in_block_txi_le2"] = sum(1 for v in per_block.values() if min(x["txi"] for x in v) <= 2)
        summary["pools"][sym] = d
    summary["rpc_calls"] = ep.calls
    summary["rpc_errors"] = ep.errors
    with open(prefix + "_summary.json", "w") as f:
        json.dump(summary, f, indent=1)
    for sym, d in summary["pools"].items():
        print(f"{sym}: swaps {d['n_swaps']} vol ${d['usd_volume']:,.0f} txi<=2 {d.get('txi_0_2')} ({d.get('txi_0_2_share')}) "
              f"distinct from {d.get('distinct_tx_from')} log-senders {d.get('distinct_log_sender')} unlabelled-senders {d.get('distinct_unlabelled_log_senders')}")


if __name__ == "__main__":
    main()
