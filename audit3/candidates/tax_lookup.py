"""Transfer taxes for the batch's tokens that the scan never priced.

    python audit3/candidates/tax_lookup.py audit3/candidates/batch1.json \
        audit3/candidates/tax_from_scan.json audit3/candidates/tax_lookup.json

GoPlus token_security (public, keyless), one token per call at 20 calls a
minute (its limit is about 24). EVM: buy_tax / sell_tax from GoPlus's own
simulated buy and sell; Solana: the Token-2022 transfer fee, applied both
ways. Tokens GoPlus cannot price are probed with the engine's own getter
screen (arbsim.discovery.tax, public RPC eth_calls, read-only) and labelled
``getters_none`` (no tax getter answers, the engine's accept rule) or
``getter`` (a getter answers: a tax exists that nobody has priced).
Output: {"by_token": {"chain|address": [buy, sell, source, blocked]}}.
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{cid}?contract_addresses={a}"
GOPLUS_SOL = "https://api.gopluslabs.io/api/v1/solana/token_security?contract_addresses={a}"
CHAIN_IDS = {"ethereum": 1, "bsc": 56, "base": 8453, "arbitrum": 42161, "avalanche": 43114,
             "optimism": 10}
PAUSE = 3.0  # 20 calls a minute


def get(url: str) -> dict | None:
    req = urllib.request.Request(url, headers={"User-Agent": "audit3/1.0"})
    try:
        return json.loads(urllib.request.urlopen(req, timeout=30).read())
    except Exception as exc:  # noqa: BLE001
        print("  error", url[:90], repr(exc)[:120], flush=True)
        return None


def num(v) -> float | None:
    if v in (None, ""):
        return None
    try:
        return min(1.0, max(0.0, float(v)))
    except (TypeError, ValueError):
        return None


def goplus(chain: str, address: str) -> list | None:
    if chain == "solana":
        j = get(GOPLUS_SOL.format(a=urllib.parse.quote(address)))
    elif chain in CHAIN_IDS:
        j = get(GOPLUS_EVM.format(cid=CHAIN_IDS[chain], a=address))
    else:
        return None
    if not j or not isinstance(j.get("result"), dict):
        return None
    res = j["result"]
    e = res.get(address) or res.get(address.lower()) or next(iter(res.values()), None)
    if not isinstance(e, dict) or not e:
        return None
    blocked = []
    if chain == "solana":
        if str(e.get("non_transferable") or "0") == "1":
            blocked.append("non_transferable")
        fee = e.get("transfer_fee")
        rate = 0.0
        if isinstance(fee, dict) and fee:
            rate = None
            for key in ("fee_rate", "current_fee_rate", "rate"):
                if key in fee:
                    rate = num(fee[key])
                    break
            if rate is None:
                blocked.append("transfer_fee_unpriced")
        return [rate, rate, "goplus", ",".join(blocked)]
    for flag in ("is_honeypot", "cannot_sell_all", "cannot_buy"):
        if str(e.get(flag)) == "1":
            blocked.append(flag)
    return [num(e.get("buy_tax")), num(e.get("sell_tax")), "goplus", ",".join(blocked)]


async def getter_probe(pairs: list) -> dict:
    """The engine's own screen: which tax getters answer (read-only eth_calls)."""
    from arbsim.discovery.tax import TransferTaxScreen
    from arbsim.exchanges.evm_rpc import EvmRpcClient

    out = {}
    async with EvmRpcClient() as rpc:
        screen = TransferTaxScreen(rpc)
        for chain, address in pairs:
            out[(chain, address)] = await screen.taxes_for(chain, address)
            await asyncio.sleep(0.3)  # public RPC: a few requests a second
    return out


def main(specs_path: str, scan_path: str, out_path: str) -> None:
    specs = json.loads(Path(specs_path).read_text())
    known = json.loads(Path(scan_path).read_text())["by_token"]
    prev = {}
    if Path(out_path).exists():
        prev = json.loads(Path(out_path).read_text())["by_token"]
    todo = []
    for s in specs:
        addr = s.get("base_address") or ""
        key = s["chain"] + "|" + (addr if s["chain"] == "solana" else addr.lower())
        k_scan = s["chain"] + "|" + addr.lower()
        v = known.get(k_scan)
        if v is not None and v[0] is not None and v[1] is not None:
            continue
        if key in prev and prev[key][2] != "error" or (s["chain"], addr) in todo:
            continue
        todo.append((s["chain"], addr))
    print(f"{len(todo)} token(s) to look up on GoPlus", flush=True)
    found = dict(prev)
    for i, (chain, addr) in enumerate(todo):
        key = chain + "|" + (addr if chain == "solana" else addr.lower())
        r = goplus(chain, addr)
        found[key] = r if r is not None else [None, None, "goplus_none", ""]
        print(f"[{i + 1}/{len(todo)}] {key[:60]:60} {found[key]}", flush=True)
        Path(out_path).write_text(json.dumps({"by_token": found}, indent=1))
        time.sleep(PAUSE)
    unpriced = [(k.split("|")[0], k.split("|")[1]) for k, v in found.items()
                if (v[0] is None or v[1] is None) and k.split("|")[0] != "solana"]
    print(f"{len(unpriced)} EVM token(s) GoPlus could not price: engine getter probe", flush=True)
    if unpriced:
        probed = asyncio.run(getter_probe(unpriced))
        for (chain, addr), getters in probed.items():
            key = chain + "|" + addr
            prior = found[key]
            if getters is None:
                found[key] = [None, None, "unverifiable", prior[3]]
            elif getters:
                found[key] = [None, None, "getter", "tax_getter_unpriced:" + ",".join(sorted(getters))]
            else:
                found[key] = [0.0, 0.0, "getters_none", prior[3]]
        Path(out_path).write_text(json.dumps({"by_token": found}, indent=1))
    print("done ->", out_path)


if __name__ == "__main__":
    main(*sys.argv[1:4])
