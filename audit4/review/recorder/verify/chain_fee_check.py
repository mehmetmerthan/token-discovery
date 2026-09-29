"""Independent, read-only re-check of R1 (pool fee) and R3 (Arbitrum block number).

Plain eth_call per value (no Multicall3 for fees), own selectors computed with keccak.
    venv/Scripts/python.exe audit4/review/recorder/verify/chain_fee_check.py
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request

for k in ("ARBSIM_EVM_PRIVATE_KEY", "KUCOIN_API_KEY", "KUCOIN_API_SECRET", "KUCOIN_API_PASSPHRASE"):
    os.environ.pop(k, None)

from eth_utils import keccak  # noqa: E402

RPC = {
    "base": "https://mainnet.base.org",
    "bsc": "https://bsc-rpc.publicnode.com",
    "ethereum": "https://ethereum-rpc.publicnode.com",
    "arbitrum": "https://arb1.arbitrum.io/rpc",
}


def sel(sig: str) -> str:
    return keccak(text=sig)[:4].hex()


def call(chain: str, method: str, params: list):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}).encode()
    req = urllib.request.Request(RPC[chain], data=body, headers={"Content-Type": "application/json",
                                                                 "User-Agent": "audit4-verify"})
    with urllib.request.urlopen(req, timeout=10) as r:
        j = json.loads(r.read())
    time.sleep(0.4)
    return j.get("result"), j.get("error")


def eth_call(chain: str, to: str, data: str):
    return call(chain, "eth_call", [{"to": to, "data": "0x" + data}, "latest"])


def u(hexs: str | None, i: int = 0):
    if not hexs or hexs == "0x":
        return None
    b = bytes.fromhex(hexs[2:])
    return int.from_bytes(b[32 * i: 32 * (i + 1)], "big")


def main() -> None:
    out = {}
    v3 = [
        ("CLANKER kucoin tri", "base", "0xC1a6FBeDAe68E1472DbB91FE29B51F7a0Bd44F97", 30),
        ("MARSCOIN kucoin uni", "bsc", "0xEEE6C8b83bE11E53388227F161ba9C0962e785Df", 30),
        ("MARSCOIN kucoin pancake", "bsc", "0x14ca9d552eD2CF0D5dFD1f89Bc6793a464e2ed16", 25),
        ("WLD kucoin tri", "ethereum", "0x841820459769cd629B10a36FD12E603938cc2679", 30),
        ("PIN kucoin tri", "ethereum", "0x241fC1CdBF9f741933e5Fa515C5b884da93b81b6", 30),
        ("4STOCK 0x90c3", "bsc", "0x90c3c770087eB9e63ad47E99a66e260aA10c31Ae", 25),
        ("4STOCK 0x2Fe1", "bsc", "0x2Fe13112be502026671A6E76aF45d14eC394022D", 25),
        ("BOBA", "ethereum", "0x256bD88baf707EAaD1B73Dc8B2b8a5D599B45584", 30),
    ]
    for name, chain, pool, spec in v3:
        res, err = eth_call(chain, pool, sel("fee()"))
        f = u(res)
        out[name] = {"pool": pool, "spec_bps": spec, "fee_raw": f, "fee_bps": None if f is None else f / 100,
                     "err": err}
        print(name, out[name])
    # Aerodrome V2 pool (DEUS): stable(), factory(), factory.getFee(pool, stable)
    for name, pool in [("DEUS kucoin tri aerodrome", "0x3E97c5EC8c73e7d566aCA606472141a9b9a8C1Fa"),
                       ("DEUS kucoin two_point aerodrome", "0x58dBa34e6ee6eb76Ef71A6ca0f18871CAE817D3b")]:
        st, _ = eth_call("base", pool, sel("stable()"))
        fac, _ = eth_call("base", pool, sel("factory()"))
        stable = u(st)
        facaddr = "0x" + fac[-40:] if fac else None
        arg = pool[2:].lower().rjust(64, "0") + hex(stable or 0)[2:].rjust(64, "0")
        gf, err = eth_call("base", facaddr, sel("getFee(address,bool)") + arg) if facaddr else (None, "no factory")
        out[name] = {"pool": pool, "stable": stable, "factory": facaddr, "getFee_raw": u(gf), "err": err,
                     "note": "Aerodrome fee unit: 1 = 0.01% (bps)"}
        print(name, out[name])
    # Arbitrum: eth_blockNumber vs Multicall3.getBlockNumber vs ArbSys.arbBlockNumber
    bn, _ = call("arbitrum", "eth_blockNumber", [])
    mc, _ = eth_call("arbitrum", "0xcA11bde05977b3631167028862bE2a173976CA11", sel("getBlockNumber()"))
    arbsys, _ = eth_call("arbitrum", "0x0000000000000000000000000000000000000064", sel("arbBlockNumber()"))
    ebn, _ = call("ethereum", "eth_blockNumber", [])
    out["arbitrum_block"] = {"eth_blockNumber": int(bn, 16), "multicall3_getBlockNumber": u(mc),
                             "arbsys_arbBlockNumber": u(arbsys), "ethereum_eth_blockNumber": int(ebn, 16),
                             "sel_getBlockNumber": sel("getBlockNumber()"), "sel_arbBlockNumber": sel("arbBlockNumber()")}
    print(out["arbitrum_block"])
    with open(os.path.join(os.path.dirname(__file__), "chain_fee_check_out.json"), "w") as fh:
        json.dump(out, fh, indent=1)


if __name__ == "__main__":
    sys.exit(main())
