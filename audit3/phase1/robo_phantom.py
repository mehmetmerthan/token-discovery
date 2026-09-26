"""Reproduce the scanner's ROBO phantom: a pool that cannot absorb a sell.

scripts/scan_venues.py listed kucoin/gate/okx/bybit/bingx/mexc ROBO-USDT vs
the Uniswap V3 ROBO/USDC 1% pool on Ethereum (0x468fb0CD...) as open in
every sample, buy at the exchange and sell into the pool, ~$11 net per
$1,000 on KuCoin, labelled transfers on and contract identity. Its quote had
failed ("quote": "unavailable") and it fell back to the pool's spot price with
half the TVL assumed on each side.

This asks Uniswap's QuoterV2 for both directions in ONE block (Multicall3):
selling ROBO returns 0 USDC at every size and leaves the price at
MIN_SQRT_RATIO + 1 (no USDC liquidity at or below the current tick), while
buying ROBO quotes normally. eth_call only.

    python audit3/phase1/robo_phantom.py
"""

import json
import urllib.request

from eth_abi import decode, encode

RPC = "https://ethereum-rpc.publicnode.com"
QUOTER = "0x61fFE014bA17989E743c5F6cB21bF9697530B21e"  # Uniswap V3 QuoterV2 (Ethereum)
MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
POOL = "0x468fb0CD8D52b5B7db6F35F249E87f08AD90F644"
ROBO = "0x32b4d049fe4c888d2b92eecaf729f44df6b1f36e"
USDC = "0xa0b86991c6218b36c1d19d4a2e9eb0ce3606eb48"
MIN_SQRT_RATIO = 4295128739


def call(to, data):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "eth_call",
                       "params": [{"to": to, "data": data}, "latest"]}).encode()
    req = urllib.request.Request(RPC, data=body, headers={"Content-Type": "application/json",
                                                         "User-Agent": "audit3"})
    return json.loads(urllib.request.urlopen(req, timeout=20).read())["result"]


def quote(tin, tout, amount):
    return bytes.fromhex("c6a5026a") + encode(
        ["address", "address", "uint256", "uint24", "uint160"], [tin, tout, amount, 10000, 0])


def main():
    sizes = (10, 100, 1000)
    slot0 = bytes.fromhex(call(POOL, "0x3850c7bd")[2:])
    sq = int.from_bytes(slot0[:32], "big")
    price = (sq / 2**96) ** 2 * 10 ** (18 - 6)  # ROBO is token0 (18 dp), USDC token1 (6 dp)
    calls = [(POOL, True, bytes.fromhex("3850c7bd"))]
    calls += [(QUOTER, True, quote(ROBO, USDC, int(s / price * 10**18))) for s in sizes]
    calls += [(QUOTER, True, quote(USDC, ROBO, int(s * 10**6))) for s in sizes]
    res = call(MULTICALL3, "0x82ad56cb" + encode(["(address,bool,bytes)[]"], [calls]).hex())
    (out,) = decode(["(bool,bytes)[]"], bytes.fromhex(res[2:]))
    print(f"ROBO spot ${price:.6f}")
    for i, s in enumerate(sizes):
        ok, b = out[1 + i]
        got, after = int.from_bytes(b[:32], "big") / 1e6, int.from_bytes(b[32:64], "big")
        print(f"sell ${s:>5} of ROBO -> {got:.4f} USDC; price after "
              f"{'MIN_SQRT_RATIO+1' if after == MIN_SQRT_RATIO + 1 else after}")
    for i, s in enumerate(sizes):
        ok, b = out[1 + len(sizes) + i]
        got = int.from_bytes(b[:32], "big") / 1e18
        print(f"buy  with ${s:>5} -> {got:,.1f} ROBO ({got * price / s * 100 - 100:+.2f}% vs spot, 1% fee included)")


if __name__ == "__main__":
    main()
