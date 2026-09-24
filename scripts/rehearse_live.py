"""Run the entire live path against the real chain, and stop before sending.

This script cannot send.  It builds no arming flag, accepts no ``--arm``,
and constructs its trader with ``armed=False`` as a literal.  To broadcast
anything you would have to edit it, which is the intended amount of
friction.

What it actually proves, against live state rather than a fixture:

1. the router we would approve and call belongs to the same factory as the
   pool we would trade -- the check that stands between a swap and sending
   tokens to a stranger;
2. the quoter answers for the exact pool, tier and size we would send;
3. the calldata we build decodes back to precisely the arguments we meant,
   so the ABI packing is right rather than merely accepted;
4. the minimum output is derived from that live quote and sits inside the
   slippage ceiling;
5. the transaction signs, producing a raw payload of a plausible shape.

What it cannot prove without funds and a key: that ``eth_estimateGas``
passes (it reverts on a zero balance, which is not informative), and that
a broadcast is accepted.  Those are the two steps a first real trade
tests, and nothing here should be read as having tested them.

    python -m scripts.rehearse_live --token HANA --notional 50
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, EvmRpcClient, RpcError
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.live.dex_quote import quote_exact_in
from arbsim.live.evm_trade import (
    CHAIN_IDS,
    SELECTOR_EXACT_INPUT_SINGLE,
    SELECTOR_EXACT_INPUT_SINGLE_DEADLINE,
    SELECTOR_MULTICALL_DEADLINE,
    EvmTrader,
    SwapPlan,
    UnsafePlan,
    decode_multicall,
    router_for_swap,
)
from arbsim.live.wallet import Wallet

logger = logging.getLogger("rehearse")

# Hardhat's published account #0. In every tutorial on earth, holds
# nothing, and used here precisely because a rehearsal key that might be
# real is a liability.
REHEARSAL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"

SLIPPAGE_BPS = 50


def raw_amount(notional_usd: float, price_usd: float, decimals: int) -> int:
    """Raw units worth ``notional_usd`` at ``price_usd``, in exact decimal
    arithmetic: a float quantity times 10**decimals loses what a double
    cannot hold."""
    quantity = Decimal(repr(notional_usd)) / Decimal(repr(price_usd))
    return int(quantity.scaleb(decimals))


def min_out_for(quoted_raw: int, slippage_bps: int) -> int:
    """The minimum output, in integers from the router's own integer quote."""
    return quoted_raw * (10_000 - slippage_bps) // 10_000


def _decode_exact_input_single(data: str) -> dict:
    """Unpack our own calldata, to check it says what we meant.

    Encoding that the chain merely accepts is not the same as encoding
    that is correct: a swapped pair of words produces a valid transaction
    that trades the wrong direction or the wrong size.  A swap wrapped in
    ``multicall(deadline, [swap])`` is unwrapped first; the original
    SwapRouter's struct carries its deadline as its fifth member.  Either
    way the deadline is reported with the rest.
    """
    deadline = None
    if data.startswith(SELECTOR_MULTICALL_DEADLINE):
        deadline, calls = decode_multicall(data)
        if len(calls) != 1:
            raise ValueError(f"expected one call in the multicall, found {len(calls)}")
        data = calls[0]
    if data.startswith(SELECTOR_EXACT_INPUT_SINGLE_DEADLINE):
        words = _words(data.removeprefix(SELECTOR_EXACT_INPUT_SINGLE_DEADLINE), 8)
        deadline = int(words.pop(4), 16)
    elif data.startswith(SELECTOR_EXACT_INPUT_SINGLE):
        words = _words(data.removeprefix(SELECTOR_EXACT_INPUT_SINGLE), 7)
    else:
        raise ValueError(f"not exactInputSingle calldata: {data[:10]}")
    return {
        "deadline": deadline,
        "token_in": "0x" + words[0][24:],
        "token_out": "0x" + words[1][24:],
        "fee_pips": int(words[2], 16),
        "recipient": "0x" + words[3][24:],
        "amount_in": int(words[4], 16),
        "min_out": int(words[5], 16),
        "sqrt_limit": int(words[6], 16),
    }


def _words(body: str, expected: int) -> list[str]:
    words = [body[i : i + 64] for i in range(0, len(body), 64)]
    if len(words) != expected:
        raise ValueError(f"expected {expected} words, found {len(words)}")
    return words


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rehearse_live",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--token", type=str, default="HANA")
    parser.add_argument("--notional", type=float, default=50.0)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(message)s")

    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)
    checks: list[tuple[bool, str]] = []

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

        candidates = [
            r for r in discovery.routes if r.token_symbol == args.token.upper()
        ]
        if not candidates:
            print(f"{args.token} is not routable today.", file=sys.stderr)
            return 1
        route = max(candidates, key=lambda r: r.pool.liquidity_usd)
        pool = route.pool

        print("=" * 92)
        print(f"LIVE REHEARSAL -- {route.token_symbol} on {pool.chain_id}/{pool.dex_id}")
        print("=" * 92)
        print(f"  pool        {pool.pair_address}")
        print(f"  strategy    {route.strategy.value}")
        print(f"  notional    ${args.notional:,.2f}")
        print("\n  This script cannot send. It is built with armed=False.\n")

        identity = await rpc.identity(pool.chain_id, pool.pair_address)
        if identity is None:
            print("  pool identity unreadable; cannot rehearse", file=sys.stderr)
            return 1
        print(f"  family      {identity.kind}   declared fee {identity.fee_bps} bps")

        pool_factory = ""
        try:
            from arbsim.exchanges.evm_rpc import decode_address

            pool_factory = decode_address(
                await rpc.call(pool.chain_id, pool.pair_address, "0xc45a0155")
            )
        except RpcError:
            pass

        # -- 1. the router, verified rather than trusted --------------------
        wallet = Wallet(address="0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
                        _private_key=REHEARSAL_KEY)
        trader = EvmTrader(rpc=rpc, wallet=wallet, armed=False)

        base = pool.base_address
        quote = pool.quote_address
        reference = pool.price_usd
        if reference <= 0 or not base or not quote:
            print("  pool has no usable price or addresses", file=sys.stderr)
            return 1
        decimals_in, decimals_out = (
            (identity.decimals0, identity.decimals1)
            if base.lower() == identity.token0.lower()
            else (identity.decimals1, identity.decimals0)
        )
        amount_in_raw = raw_amount(args.notional, reference, decimals_in)

        # -- 2. a live quote for exactly this pool, tier and size -----------
        quoted = await quote_exact_in(
            rpc, pool.chain_id, pool.dex_id, base, quote, amount_in_raw,
            decimals_in, decimals_out, 0.0,
            kind=identity.kind, fee_bps=identity.fee_bps,
            stable=identity.stable, factory=identity.factory,
        )
        if quoted is None:
            print("  no quoter answered for this pool", file=sys.stderr)
            return 1
        quoted_raw = quoted.amount_out_raw
        checks.append((quoted_raw > 0, f"quoter answered: {quoted.amount_out:.8f} out"))

        min_out_raw = min_out_for(quoted_raw, SLIPPAGE_BPS)

        try:
            plan = SwapPlan(
                chain=pool.chain_id,
                dex=pool.dex_id,
                kind=identity.kind,
                token_in=base,
                token_out=quote,
                amount_in_raw=amount_in_raw,
                min_out_raw=min_out_raw,
                quoted_out_raw=quoted_raw,
                recipient=wallet.address,
                fee_bps=identity.fee_bps,
                stable=identity.stable,
                pool_factory=pool_factory or identity.factory,
            )
        except UnsafePlan as exc:
            print(f"\n  PLAN REFUSED: {exc}")
            return 1
        checks.append((True, f"plan built, slippage {plan.slippage_bps:.0f} bps"))

        try:
            router = await trader.verified_router(plan)
            checks.append(
                (True, f"router {router[:10]}... factory matches the pool's")
            )
        except UnsafePlan as exc:
            checks.append((False, f"router verification FAILED: {exc}"))
            router = router_for_swap(plan.chain, plan.dex, plan.kind) or ""

        # -- 3. our calldata, decoded back ----------------------------------
        try:
            data = plan.calldata()
        except UnsafePlan as exc:
            checks.append((False, f"calldata refused: {exc}"))
            data = ""
        if identity.kind == "v3" and data:
            try:
                unpacked = _decode_exact_input_single(data)
                matches = (
                    unpacked["token_in"].lower() == base.lower()
                    and unpacked["token_out"].lower() == quote.lower()
                    and unpacked["amount_in"] == amount_in_raw
                    and unpacked["min_out"] == min_out_raw
                    and unpacked["recipient"].lower() == wallet.address.lower()
                    and unpacked["deadline"] == plan.deadline
                )
                checks.append((matches, "calldata decodes back to the intended swap"))
                print("\n  calldata round trip:")
                for key, value in unpacked.items():
                    print(f"    {key:<12} {value}")
            except ValueError as exc:
                checks.append((False, f"calldata malformed: {exc}"))

        # -- 4. signing ------------------------------------------------------
        try:
            chain_id = await rpc.chain_id(plan.chain)
            expected_id = CHAIN_IDS.get(plan.chain.lower())
            checks.append(
                (chain_id == expected_id,
                 f"endpoint serves chain id {chain_id} (expected {expected_id})")
            )
            raw = wallet.sign_transaction(
                {
                    "chainId": chain_id,
                    "nonce": 0,
                    "gas": 250_000,
                    "gasPrice": await rpc.gas_price(plan.chain),
                    "to": router,
                    "value": 0,
                    "data": data,
                }
            )
            checks.append(
                (len(raw) > 200, f"signed for chain {chain_id}: {len(raw)} hex chars")
            )
        except Exception as exc:  # noqa: BLE001 - a rehearsal reports, never raises
            checks.append((False, f"signing FAILED: {exc}"))

        # -- 5. the send, which must not happen ------------------------------
        checks.append((trader.armed is False, "trader is unarmed and will not send"))

    print("\n" + "=" * 92)
    print("REHEARSAL RESULT")
    print("=" * 92)
    for ok, note in checks:
        print(f"  [{'PASS' if ok else 'FAIL'}]  {note}")
    passed = all(ok for ok, _ in checks)
    print("\n" + ("  Every step up to the broadcast works against live state."
                  if passed else "  Something failed; do not arm anything."))
    print(
        "\n  NOT tested here, and only a funded first trade can test them:"
        "\n    - eth_estimateGas against a real balance and allowance"
        "\n    - a broadcast being accepted and mined"
        "\n    - the CEX leg filling at the price the book showed"
    )
    print("=" * 92)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
