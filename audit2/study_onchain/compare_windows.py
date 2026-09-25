"""Compare the bot-contract population of two history windows (Part A): overlap of unlabelled log
senders per pool, the senders that take transaction index 0-2, and their gas prices.

Usage: compare_windows.py hist_w1_swaps.jsonl hist_w2_swaps.jsonl
"""
import collections
import json
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import common  # noqa: E402

SYMS = ["POP", "HANA", "UB", "AKE"]


def load(p):
    return [json.loads(l) for l in open(p)]


def main():
    w1, w2 = load(sys.argv[1]), load(sys.argv[2])
    out = {}
    for sym in SYMS:
        a = [s for s in w1 if s["sym"] == sym]
        b = [s for s in w2 if s["sym"] == sym]
        bots_a = {s["sender"] for s in a if not common.label(s["sender"])}
        bots_b = {s["sender"] for s in b if not common.label(s["sender"])}
        top_a = collections.Counter(s["sender"] for s in a if s["txi"] <= 2 and not common.label(s["sender"]))
        top_b = collections.Counter(s["sender"] for s in b if s["txi"] <= 2 and not common.label(s["sender"]))
        both = a + b
        # senders that appear at index 0-2 at least 3 times over both windows = the "top-of-block" set
        tob = collections.Counter(s["sender"] for s in both if s["txi"] <= 2 and not common.label(s["sender"]))
        tob_set = {k for k, v in tob.items() if v >= 3}
        # what share of all index-1 swaps do they take
        idx1 = [s for s in both if s["txi"] == 1]
        gas_tob = [s["gas_price_gwei"] for s in both if s["sender"] in tob_set and s.get("gas_price_gwei") is not None]
        gas_rest = [s["gas_price_gwei"] for s in both if s["sender"] not in tob_set and not common.label(s["sender"]) and s.get("gas_price_gwei") is not None]
        # tx types (0 = legacy gasPrice, 2 = EIP-1559) among the top-of-block set
        types = collections.Counter(s.get("tx_type") for s in both if s["sender"] in tob_set)
        out[sym] = {
            "swaps_w1": len(a), "swaps_w2": len(b),
            "bot_senders_w1": len(bots_a), "bot_senders_w2": len(bots_b), "bot_senders_both": len(bots_a & bots_b),
            "bot_senders_union": len(bots_a | bots_b),
            "index0_2_senders_w1": len(top_a), "index0_2_senders_w2": len(top_b), "index0_2_senders_both": len(set(top_a) & set(top_b)),
            "top_of_block_set_ge3": len(tob_set),
            "top_of_block_set": [{"addr": k, "n_idx_le2": v, "n_all": sum(1 for s in both if s["sender"] == k)} for k, v in tob.most_common() if v >= 3],
            "index1_swaps_both_windows": len(idx1),
            "index1_taken_by_top_set": sum(1 for s in idx1 if s["sender"] in tob_set),
            "gas_gwei_top_set_median": round(statistics.median(gas_tob), 4) if gas_tob else None,
            "gas_gwei_other_bots_median": round(statistics.median(gas_rest), 4) if gas_rest else None,
            "tx_types_top_set": dict(types),
        }
    json.dump(out, open(os.path.join(os.path.dirname(sys.argv[1]), "compare_windows.json"), "w"), indent=1)
    for sym, d in out.items():
        print(f"{sym}: bots w1 {d['bot_senders_w1']} w2 {d['bot_senders_w2']} both {d['bot_senders_both']} union {d['bot_senders_union']} | "
              f"idx0-2 senders w1 {d['index0_2_senders_w1']} w2 {d['index0_2_senders_w2']} both {d['index0_2_senders_both']} | "
              f"top set(>=3 at idx<=2) {d['top_of_block_set_ge3']} takes {d['index1_taken_by_top_set']}/{d['index1_swaps_both_windows']} of index-1 swaps | "
              f"gas top {d['gas_gwei_top_set_median']} others {d['gas_gwei_other_bots_median']} types {d['tx_types_top_set']}")


if __name__ == "__main__":
    main()
