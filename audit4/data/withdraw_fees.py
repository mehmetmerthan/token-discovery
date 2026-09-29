"""Withdrawal fees and transfer status from public endpoints (no key).

KuCoin /api/v3/currencies and HTX /v2/reference/currencies publish, per coin
and chain, the withdrawal fee and whether deposits/withdrawals are open. Gate's
/api/v4/spot/currencies publishes the status per chain but not the fee. MEXC,
Bybit, BingX and OKX publish neither without a signed request.

    venv/Scripts/python.exe audit4/data/withdraw_fees.py

Writes audit4/data/withdraw_fees.json (venue, asset, chain, units, usd,
deposit, withdraw) and the raw responses under audit4/data/raw/ with a UTC
stamp. Three requests in total.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import urllib.request
from pathlib import Path

for _secret in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(_secret, None)

HERE = Path(__file__).resolve().parent
RAW = HERE / "raw"

KUCOIN_CHAIN = {"bsc": "bsc", "bep20": "bsc", "eth": "ethereum", "erc20": "ethereum", "base": "base",
                "arbitrum": "arbitrum", "arbitrumone": "arbitrum", "optimism": "optimism",
                "avaxc": "avalanche", "avax c-chain": "avalanche", "sol": "solana", "solana": "solana"}
HTX_CHAIN_HINTS = [("bep20", "bsc"), ("bsc", "bsc"), ("erc20", "ethereum"), ("arbi", "arbitrum"),
                   ("base", "base"), ("op", "optimism"), ("avax", "avalanche"), ("sol", "solana"),
                   ("spl", "solana")]


def get(url):
    req = urllib.request.Request(url, headers={"User-Agent": "audit4/1.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read().decode("utf-8"))


def main():
    RAW.mkdir(parents=True, exist_ok=True)
    stamp = dt.datetime.utcnow().strftime("%Y%m%dT%H%M%SZ")
    out = []
    ku = get("https://api.kucoin.com/api/v3/currencies")
    (RAW / f"kucoin_currencies_{stamp}.json").write_text(json.dumps(ku), encoding="utf-8")
    for c in ku.get("data") or []:
        for ch in c.get("chains") or []:
            key = (ch.get("chainId") or "").lower()
            chain = KUCOIN_CHAIN.get(key) or KUCOIN_CHAIN.get((ch.get("chainName") or "").lower())
            if not chain:
                continue
            fee = ch.get("withdrawalMinFee")
            out.append({"venue": "kucoin", "asset": c["currency"], "chain": chain,
                        "units": float(fee) if fee not in (None, "") else None, "usd": None,
                        "deposit": bool(ch.get("isDepositEnabled")), "withdraw": bool(ch.get("isWithdrawEnabled")),
                        "confirms": ch.get("confirms"), "pre_confirms": ch.get("preConfirms"),
                        "contract": (ch.get("contractAddress") or "").lower()})
    hx = get("https://api.huobi.pro/v2/reference/currencies")
    (RAW / f"htx_currencies_{stamp}.json").write_text(json.dumps(hx), encoding="utf-8")
    for c in hx.get("data") or []:
        asset = (c.get("currency") or "").upper()
        for ch in c.get("chains") or []:
            name = (ch.get("chain") or "").lower() + " " + (ch.get("displayName") or "").lower()
            chain = None
            for hint, val in HTX_CHAIN_HINTS:
                if hint in name:
                    chain = val
                    break
            if chain is None and (ch.get("chain") or "").lower() == asset.lower():
                chain = "ethereum"  # HTX names an ERC-20 coin's main chain after the coin
            if chain is None:
                continue
            fee = ch.get("transactFeeWithdraw")
            out.append({"venue": "htx", "asset": asset, "chain": chain,
                        "units": float(fee) if fee not in (None, "") else None, "usd": None,
                        "deposit": ch.get("depositStatus") == "allowed",
                        "withdraw": ch.get("withdrawStatus") == "allowed",
                        "htx_chain": ch.get("chain"), "contract": ""})
    gt = get("https://api.gateio.ws/api/v4/spot/currencies")
    (RAW / f"gate_currencies_{stamp}.json").write_text(json.dumps(gt), encoding="utf-8")
    gate_status = 0
    for c in gt or []:
        for ch in c.get("chains") or []:
            n = (ch.get("name") or "").lower()
            chain = {"bsc": "bsc", "eth": "ethereum", "base": "base", "arbevm": "arbitrum",
                     "opeth": "optimism", "avax_c": "avalanche", "sol": "solana"}.get(n)
            if not chain:
                continue
            gate_status += 1
            out.append({"venue": "gate", "asset": (c.get("currency") or "").split("_")[0].upper(), "chain": chain,
                        "units": None, "usd": None,
                        "deposit": not ch.get("deposit_disabled"), "withdraw": not ch.get("withdraw_disabled"),
                        "contract": (ch.get("addr") or "").lower()})
    # a row with neither units nor usd falls back to the replay's assumed $1.00
    (HERE / "withdraw_fees.json").write_text(json.dumps(out, indent=0), encoding="utf-8")
    snap = HERE / "status_snapshots"
    snap.mkdir(exist_ok=True)
    (snap / f"withdraw_fees_{stamp}.json").write_text(json.dumps(out), encoding="utf-8")
    by = {}
    for r in out:
        by[r["venue"]] = by.get(r["venue"], 0) + 1
    print(f"{len(out)} rows {by} (gate: status only, {gate_status} chain rows) stamp {stamp}")


if __name__ == "__main__":
    main()
