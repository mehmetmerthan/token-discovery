"""New defect: the depth audit quotes a *different pool* for V3 forks (SushiSwap V3 on Ethereum).

arbsim/live/dex_quote.py quoter_for() returns Uniswap's QuoterV2 for every non-Pancake V3 venue on
ethereum/base/arbitrum/optimism/polygon, and _quote_v3() passes only (tokenIn, tokenOut, amount, fee):
QuoterV2 then addresses the pool its own factory would deploy for that pair and tier -- Uniswap's pool,
not the fork's. arbsim/discovery/depth.py uses that quote to set the route's max_notional_usd.

Offline proof with CREATE2 (pure keccak from arbsim/core/keccak.py, no network):
  * the LINK route's pool in runs/real1 and audit2/engine_run is 0xA5F43B0E... (sushiswap, v3, 30 bps);
  * CREATE2(SushiSwap V3 factory, LINK/WETH/3000) reproduces that address -> it is Sushi's pool;
  * CREATE2(Uniswap V3 factory, LINK/WETH/3000) is a different address -> the pool QuoterV2 prices;
  * both reports carry max_notional_usd = 1000.0 ("verified") for that route.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.core.keccak import keccak256  # noqa: E402
from arbsim.live.dex_quote import V3_QUOTERS, quoter_for  # noqa: E402

LINK = "0x514910771AF9Ca656af840dff83E8264EcF986CA"
WETH = "0xC02aaA39b223FE8D0A0e5C4F27eAD9083C756Cc2"
UNI_V3_FACTORY = "0x1F98431c8aD98523631AE4a59f267346ea31F984"
SUSHI_V3_FACTORY = "0xbACEB8eC6b9355Dfc0269C18bac9d6E2Bdc29C4F"
INIT_CODE_HASH = "e34f199b19b2b4f47f68442619d555527d244f78a3297ea89325f843f87b8b54"  # V3 pool init code (shared by the Sushi fork)


def create2_pool(factory: str, token_a: str, token_b: str, fee_pips: int) -> str:
    t0, t1 = sorted([token_a.lower(), token_b.lower()])
    salt = keccak256(bytes.fromhex(t0[2:].rjust(64, "0") + t1[2:].rjust(64, "0") + f"{fee_pips:064x}"))
    digest = keccak256(b"\xff" + bytes.fromhex(factory[2:]) + salt + bytes.fromhex(INIT_CODE_HASH))
    return "0x" + digest[12:].hex()


def main() -> None:
    uni = create2_pool(UNI_V3_FACTORY, LINK, WETH, 3000)
    sushi = create2_pool(SUSHI_V3_FACTORY, LINK, WETH, 3000)
    print(f"CREATE2 Uniswap V3 factory  LINK/WETH 0.30%: {uni}")
    print(f"CREATE2 SushiSwap V3 factory LINK/WETH 0.30%: {sushi}")
    print(f"quoter_for('ethereum', 'sushiswap') = {quoter_for('ethereum', 'sushiswap')} "
          f"(V3_QUOTERS['ethereum'] = {V3_QUOTERS['ethereum']}, Uniswap QuoterV2)")
    for run in ("runs/real1", "audit2/engine_run"):
        report = json.loads((ROOT / run / "report.json").read_text(encoding="utf-8"))
        for token in report["tokens"]:
            for route in token["all_routes"]:
                pool = route["pool"]
                if pool["dex"] == "sushiswap" and "v3" in pool["labels"]:
                    addr = pool["pair_address"].lower()
                    print(f"{run}: {token['token']} route pool {pool['pair_address']} fee {pool['fee_bps']} bps "
                          f"({pool['fee_source']}), max_notional_usd {route.get('max_notional_usd')}, "
                          f"trades {route['trades']} -> route pool == Sushi CREATE2: {addr == sushi}, "
                          f"== Uniswap CREATE2 (what QuoterV2 prices): {addr == uni}")


if __name__ == "__main__":
    main()
