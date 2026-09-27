"""Deposit and withdrawal status per route, from the venues that publish it.

    python audit3/replay/transfer_status.py audit3/recordings/b1/specs.json \
        --routes id1,id2 | --results audit3/replay/results/b1.json \
        --out audit3/replay/results/b1_transfers.json

Public endpoints only: KuCoin /api/v3/currencies (every currency, per chain
isDepositEnabled / isWithdrawEnabled), Gate /api/v4/wallet/currency_chains
(per currency: is_deposit_disabled / is_withdraw_disabled), HTX
/v2/reference/currencies (per chain depositStatus / withdrawStatus).
OKX, Bybit, BingX and MEXC publish this only to signed requests: 'unknown'.
A status is a snapshot; the report states when it was read.
"""

from __future__ import annotations

import argparse
import json
import time
import urllib.request
from pathlib import Path

KUCOIN_CHAIN = {"bsc": ("bsc", "bep20"), "ethereum": ("eth", "erc20"), "base": ("base",),
                "arbitrum": ("arbitrum", "arb"), "solana": ("sol", "solana"), "avalanche": ("avaxc", "avax"),
                "optimism": ("optimism", "op")}
GATE_CHAIN = {"bsc": ("BSC",), "ethereum": ("ETH",), "base": ("BASE", "BASEEVM"), "arbitrum": ("ARBEVM", "ARB"),
              "solana": ("SOL",), "avalanche": ("AVAX_C",), "optimism": ("OPETH", "OP")}
HTX_CHAIN = {"bsc": ("BEP20", "BSC"), "ethereum": ("ERC20",), "base": ("BASE",), "arbitrum": ("ARBITRUM", "ARB"),
             "solana": ("SOL", "SOLANA", "SPL"), "avalanche": ("AVAXC", "C-CHAIN"), "optimism": ("OPTIMISM", "OP")}


def get(url: str):
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())
    except Exception as exc:  # noqa: BLE001
        return {"_error": repr(exc)[:120]}


def token_of(spec: dict) -> str:
    return spec["token"].upper()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("specs")
    ap.add_argument("--routes", default=None)
    ap.add_argument("--results", default=None)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()
    specs = {s["route_id"]: s for s in json.loads(Path(args.specs).read_text())}
    if args.routes:
        wanted = args.routes.split(",")
    else:
        res = json.loads(Path(args.results).read_text())["routes"]
        wanted = [rid for rid, r in res.items() if any(v.get("trades") for v in r["cells"].values())]
    wanted = [w for w in wanted if w in specs]
    read_at = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
    kc = {}
    if any(specs[w]["venue"] == "kucoin" for w in wanted):
        j = get("https://api.kucoin.com/api/v3/currencies")
        kc = {c["currency"]: c for c in (j.get("data") or [])}
    htx = {}
    if any(specs[w]["venue"] == "htx" for w in wanted):
        j = get("https://api.huobi.pro/v2/reference/currencies")
        htx = {c["currency"].upper(): c for c in (j.get("data") or [])}
    gate_cache: dict = {}
    out = {}
    for rid in wanted:
        s = specs[rid]
        venue, chain, tok = s["venue"], s["chain"], token_of(s)
        rec = {"venue": venue, "token": tok, "chain": chain, "deposit": None, "withdraw": None,
               "source": "unknown (signed endpoint only)", "read_at": read_at}
        if venue == "kucoin":
            c = kc.get(tok) or {}
            for ch in c.get("chains") or []:
                cid = (ch.get("chainId") or "").lower()
                if cid in KUCOIN_CHAIN.get(chain, ()):
                    rec.update(deposit=bool(ch.get("isDepositEnabled")), withdraw=bool(ch.get("isWithdrawEnabled")),
                               source="kucoin /api/v3/currencies", network=ch.get("chainName"))
                    break
            else:
                rec["source"] = "kucoin: no such chain listed" if c else "kucoin: currency not found"
        elif venue == "gate":
            cur = tok
            if cur not in gate_cache:
                gate_cache[cur] = get(f"https://api.gateio.ws/api/v4/wallet/currency_chains?currency={cur}")
                time.sleep(0.3)
            lst = gate_cache[cur] if isinstance(gate_cache[cur], list) else []
            for ch in lst:
                if (ch.get("chain") or "").upper() in GATE_CHAIN.get(chain, ()):
                    rec.update(deposit=not int(ch.get("is_deposit_disabled") or 0),
                               withdraw=not int(ch.get("is_withdraw_disabled") or 0),
                               source="gate /api/v4/wallet/currency_chains", network=ch.get("chain"))
                    break
            else:
                rec["source"] = "gate: no such chain listed" if lst else f"gate: {str(gate_cache[cur])[:80]}"
        elif venue == "htx":
            c = htx.get(tok) or {}
            for ch in c.get("chains") or []:
                names = {(ch.get("displayName") or "").upper(), (ch.get("chain") or "").upper(),
                         (ch.get("baseChain") or "").upper(), (ch.get("baseChainProtocol") or "").upper()}
                if names & set(HTX_CHAIN.get(chain, ())):
                    rec.update(deposit=ch.get("depositStatus") == "allowed",
                               withdraw=ch.get("withdrawStatus") == "allowed",
                               source="htx /v2/reference/currencies", network=ch.get("displayName"))
                    break
            else:
                rec["source"] = "htx: no such chain listed" if c else "htx: currency not found"
        out[rid] = rec
        print(f"{rid[:56]:56} dep {rec['deposit']} wd {rec['withdraw']}  {rec['source']}", flush=True)
    Path(args.out).write_text(json.dumps(out, indent=1))


if __name__ == "__main__":
    main()
