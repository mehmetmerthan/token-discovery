"""What fee does each pool actually charge? Ask it, do not assume.

Three times now the answer has differed from the table, and each time it
cost more than the edge it was hiding:

    GIGGLE      5% transfer tax against an assumed 0      $168 of phantom profit
    V3 tiers    100 bps against an assumed 25            $126.95 became $18.22
    Aerodrome   100 bps against an assumed 30            70 bps on the two
                                                          routes carrying 22
                                                          of 26 trades

Every one was the same shape: a value the system assumed instead of
measuring.  This measures it, for every pool in the universe, in the only
way that cannot be argued with.

The method needs no per-venue knowledge and works on any constant-product
or Solidly pool.  Read the reserves, which give the spot price exactly.
Quote a swap small enough that price impact is negligible -- a millionth of
the pool -- and the shortfall against spot is the fee and nothing else::

    fee = 1 - (router_out / amount_in) / (reserve_out / reserve_in)

Concentrated pools are excluded rather than guessed at: their liquidity is
not described by reserves, so the arithmetic above does not apply.  They
declare their tier through ``fee()`` and are read that way instead.

Nothing is signed and nothing is sent.

    python -m scripts.measure_pool_fees
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.keccak import selector
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import (
    PUBLIC_ENDPOINTS,
    EvmRpcClient,
    RpcError,
    decode_reserves,
)
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.live.dex_quote import (
    decode_amounts_out,
    encode_get_amounts_out,
    encode_solidly_amounts_out,
    router_for,
    solidly_router_for,
)

logger = logging.getLogger("poolfees")

# A millionth of the pool: small enough that constant-product impact is far
# below a basis point, large enough to survive integer truncation.
PROBE_FRACTION = 1e-6

# Below this the measurement is dominated by rounding rather than the fee.
MIN_PROBE_RAW = 10**6


async def measure(rpc, route) -> dict:
    """Effective fee for one pool, or why it could not be measured."""
    pool = route.pool
    chain, address = pool.chain_id, pool.pair_address
    result = {
        "token": route.token_symbol,
        "chain": chain,
        "dex": pool.dex_id,
        "address": address,
        "assumed_bps": round(pool.fee * 10_000, 2),
        "measured_bps": None,
        "kind": "",
        "note": "",
    }

    identity = await rpc.identity(chain, address)
    if identity is None:
        result["note"] = "pool unreadable"
        return result
    result["kind"] = identity.kind

    if identity.kind == "v3":
        # Reserves do not describe a concentrated pool, so the ratio method
        # does not apply. The pool declares its tier instead.
        if identity.fee_bps is None:
            result["note"] = "concentrated pool did not declare a tier"
        else:
            result["measured_bps"] = round(identity.fee_bps, 2)
            result["note"] = "declared"
        return result

    try:
        raw0, raw1, _ = decode_reserves(
            await rpc.call(chain, address, selector("getReserves()"))
        )
    except (RpcError, ValueError) as exc:
        result["note"] = f"no reserves: {type(exc).__name__}"
        return result
    if raw0 <= 0 or raw1 <= 0:
        result["note"] = "empty pool"
        return result

    base = (pool.base_address or "").lower()
    if base == identity.token0.lower():
        reserve_in, reserve_out = raw0, raw1
        decimals_in, decimals_out = identity.decimals0, identity.decimals1
    elif base == identity.token1.lower():
        reserve_in, reserve_out = raw1, raw0
        decimals_in, decimals_out = identity.decimals1, identity.decimals0
    else:
        result["note"] = "route token is not in this pool"
        return result

    amount_in = int(reserve_in * PROBE_FRACTION)
    if amount_in < MIN_PROBE_RAW:
        result["note"] = "pool too small to probe without rounding error"
        return result

    if identity.kind == "solidly":
        router = solidly_router_for(chain)
        if router is None or identity.stable is None or not identity.factory:
            result["note"] = "no solidly router for this chain"
            return result
        data = encode_solidly_amounts_out(
            amount_in, pool.base_address, pool.quote_address,
            identity.stable, identity.factory,
        )
    else:
        router = router_for(chain, pool.dex_id)
        if router is None:
            result["note"] = "no router registered for this venue"
            return result
        data = encode_get_amounts_out(
            amount_in, [pool.base_address, pool.quote_address]
        )

    try:
        amounts = decode_amounts_out(await rpc.call(chain, router, data), expected=2)
    except (RpcError, ValueError) as exc:
        result["note"] = f"router declined: {type(exc).__name__}"
        return result

    # Spot from reserves, scaled for decimals; the quote is scaled the same.
    spot = (reserve_out / 10**decimals_out) / (reserve_in / 10**decimals_in)
    effective = (amounts[-1] / 10**decimals_out) / (amount_in / 10**decimals_in)
    if spot <= 0 or effective <= 0:
        result["note"] = "degenerate quote"
        return result
    result["measured_bps"] = round((1.0 - effective / spot) * 10_000.0, 2)
    result["note"] = "measured"
    return result


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="measure_pool_fees",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--tolerance",
        type=float,
        default=2.0,
        help="bps of disagreement treated as agreement",
    )
    parser.add_argument("--concurrency", type=int, default=6)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")

    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)

    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second
    ) as dex_http, EvmRpcClient(timeout_seconds=config.rpc.timeout_seconds) as rpc:
        discovery = await DiscoveryPipeline(
            KuCoinClient(kucoin_http),
            DexScreenerClient(
                dex_http,
                config.fees.dex_fee_overrides,
                config.filters.concentration_factor,
            ),
            config,
        ).run()

        # One measurement per pool, not per route: several routes share a pool.
        seen: dict[str, object] = {}
        for route in discovery.routes:
            seen.setdefault(f"{route.pool.chain_id}:{route.pool.pair_address}", route)
        routes = list(seen.values())
        print(f"\nMeasuring {len(routes)} distinct pools...\n")

        limiter = asyncio.Semaphore(args.concurrency)

        async def bounded(route):
            async with limiter:
                return await measure(rpc, route)

        results = await asyncio.gather(*(bounded(route) for route in routes))

    wrong, right, unknown = [], [], []
    for row in results:
        if row["measured_bps"] is None:
            unknown.append(row)
        elif abs(row["measured_bps"] - row["assumed_bps"]) > args.tolerance:
            wrong.append(row)
        else:
            right.append(row)

    print("=" * 96)
    print("POOL FEES -- measured against assumed")
    print("=" * 96)

    if wrong:
        print(f"\nDISAGREE ({len(wrong)}), worst first:")
        print(f"  {'TOKEN':10}{'CHAIN':10}{'DEX':13}{'KIND':9}{'assumed':>9}{'actual':>9}{'error':>9}")
        for row in sorted(wrong, key=lambda r: -abs(r["measured_bps"] - r["assumed_bps"])):
            error = row["measured_bps"] - row["assumed_bps"]
            print(
                f"  {row['token']:10}{row['chain']:10}{row['dex']:13}{row['kind']:9}"
                f"{row['assumed_bps']:9.1f}{row['measured_bps']:9.1f}{error:+9.1f}"
            )

    if unknown:
        reasons: dict[str, list[str]] = defaultdict(list)
        for row in unknown:
            reasons[row["note"]].append(row["token"])
        print(f"\nNOT MEASURABLE ({len(unknown)}):")
        for note, tokens in sorted(reasons.items(), key=lambda kv: -len(kv[1])):
            shown = ", ".join(sorted(tokens)[:10])
            more = f" (+{len(tokens) - 10} more)" if len(tokens) > 10 else ""
            print(f"  {len(tokens):4}  {note}")
            print(f"        {shown}{more}")

    print(f"\nAGREE ({len(right)}) within {args.tolerance:.0f} bps.")
    print("=" * 96)
    total = len(results)
    print(
        f"  {len(right)}/{total} verified, {len(wrong)}/{total} wrong, "
        f"{len(unknown)}/{total} unverifiable"
    )
    if wrong:
        worst = max(abs(r["measured_bps"] - r["assumed_bps"]) for r in wrong)
        print(f"  worst disagreement: {worst:.1f} bps")
        print(
            "\n  Every one of these has been costing exactly that many basis"
            "\n  points on every trade the route made."
        )
    else:
        print("\n  No pool charges a fee different from the one assumed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
