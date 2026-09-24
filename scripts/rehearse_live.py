"""Run the entire live path against the real chain, and stop before sending.

This script cannot send.  It builds no arming flag, accepts no ``--arm``,
constructs every trader with ``armed=False`` as a literal, and runs the
trader's own ``execute()`` through an RPC view whose ``send_raw`` raises.
To broadcast anything you would have to edit it, which is the intended
amount of friction.

What it proves, against live state rather than a fixture:

1. the router we would approve and call belongs to the same factory as the
   pool we would trade -- the check that stands between a swap and sending
   tokens to a stranger;
2. the quoter answers for the exact pool, tier and size we would send;
3. the calldata we build decodes back to precisely the arguments we meant,
   so the ABI packing is right rather than merely accepted;
4. the endpoint serves the chain it claims to;
5. ``EvmTrader.execute()`` and ``_send()`` run end to end, in **both
   directions** (selling the token and buying it) and through **both router
   families** (V3 and V2, where the pair has a pool of each on the venue):
   the balance check, the rails, the approval, the swap's ``eth_call``
   simulation, ``eth_estimateGas``, the gas price and its ceiling, the
   signature -- stopping only at the broadcast.

Step 5 needs a balance and an allowance the rehearsal address does not
have.  ``eth_call`` and ``eth_estimateGas`` accept a state override, so each
direction runs twice against the real pool at the real block: once with the
token balance written into the token's own storage and the allowance forced
to zero (the approval is built, estimated and signed), and once with the
allowance written in as well (the swap is simulated, estimated and signed).
The storage slots are found by probing, not assumed.  This is how the
review of 2026-09-24 found the bugs that had stopped every cycle; it now
runs as part of the rehearsal instead of a scratch script.

What it still cannot prove: that a broadcast is accepted and mined, that
the wallet's real balances are what the override pretends, and anything on
the exchange side.  Those are the first real trade's.

    python -m scripts.rehearse_live --token POP --notional 50
    python -m scripts.rehearse_live --token POP --pool 0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import tempfile
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.core.keccak import selector
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import (
    PUBLIC_ENDPOINTS,
    RpcError,
    decode_address,
    decode_uint,
)
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.live.cycle import NATIVE_SYMBOL
from arbsim.live.dex_quote import quote_exact_in
from arbsim.live.evm_trade import (
    CHAIN_IDS,
    SELECTOR_EXACT_INPUT_SINGLE,
    SELECTOR_EXACT_INPUT_SINGLE_DEADLINE,
    SELECTOR_MULTICALL_DEADLINE,
    SELECTOR_SWAP_V2,
    EvmTrader,
    LiveRpc,
    SwapPlan,
    SwapResult,
    UnsafePlan,
    decode_multicall,
    encode_approve,
    router_for_swap,
)
from arbsim.live.override import (
    OverrideRpc,
    ReadOnlyRpc,
    StorageSlot,
    allowance_override,
    balance_override,
    find_allowance_slot,
    find_balance_slot,
    merge,
    native_override,
)
from arbsim.live.safety import SafetyRails
from arbsim.live.wallet import Wallet

logger = logging.getLogger("rehearse")

# Hardhat's published account #0. In every tutorial on earth, holds
# nothing, and used here precisely because a rehearsal key that might be
# real is a liability.
REHEARSAL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
REHEARSAL_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"

SLIPPAGE_BPS = 50

GAS_MONEY_WEI = 10**18
"""The native balance the override gives the rehearsal address: one whole
coin, far more than any estimate needs, so gas is never why a step fails."""

V3_TIERS = (100, 500, 2500, 3000, 10000)
"""Fee tiers, in hundredths of a basis point, a V3 factory is asked about."""

SELECTOR_GET_PAIR = selector("getPair(address,address)")
SELECTOR_GET_POOL = selector("getPool(address,address,uint24)")
SELECTOR_FACTORY = selector("factory()")
SELECTOR_BALANCE_OF = selector("balanceOf(address)")
ZERO_ADDRESS = "0x" + "0" * 40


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


def decode_swap_v2(data: str) -> dict:
    """Unpack ``swapExactTokensForTokens(amountIn, minOut, path, to, deadline)``.

    The path is a dynamic array: its head word is an offset (0xa0, after
    five head words), then its length and one address per word.  Read by
    the offset rather than by position, so a wrong offset shows up here.
    """
    if not data.startswith(SELECTOR_SWAP_V2):
        raise ValueError(f"not swapExactTokensForTokens calldata: {data[:10]}")
    body = data.removeprefix(SELECTOR_SWAP_V2)
    words = [body[i : i + 64] for i in range(0, len(body), 64)]
    if len(words) < 6:
        raise ValueError("V2 swap calldata too short")
    offset = int(words[2], 16)
    if offset % 32:
        raise ValueError(f"path offset {offset} is not word-aligned")
    start = offset // 32
    if start >= len(words):
        raise ValueError("path offset points past the calldata")
    length = int(words[start], 16)
    if start + 1 + length != len(words):
        raise ValueError(f"path claims {length} tokens in {len(words) - start - 1} words")
    return {
        "amount_in": int(words[0], 16),
        "min_out": int(words[1], 16),
        "path": ["0x" + word[24:] for word in words[start + 1 : start + 1 + length]],
        "recipient": "0x" + words[3][24:],
        "deadline": int(words[4], 16),
    }


def _words(body: str, expected: int) -> list[str]:
    words = [body[i : i + 64] for i in range(0, len(body), 64)]
    if len(words) != expected:
        raise ValueError(f"expected {expected} words, found {len(words)}")
    return words


def _pad(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(64, "0")


@dataclass
class Venue:
    """One pool of one router family for the traded pair."""

    kind: str
    address: str
    factory: str
    fee_bps: float | None = None
    stable: bool | None = None
    note: str = ""


async def sibling_venue(rpc, chain: str, dex: str, kind: str, base: str, quote: str) -> Venue | None:
    """The same pair's pool of the other family on the same venue, if any.

    Asked of the factory the venue's own router names -- the factory that
    router would be verified against -- so a pool found here is one the
    trader could actually route through.  For V3 every standard tier is
    asked and the one holding most of the token is taken.
    """
    router = router_for_swap(chain, dex, kind)
    if router is None:
        return None
    try:
        factory = decode_address(await rpc.call(chain, router, SELECTOR_FACTORY))
        if kind == "v2":
            pair = decode_address(
                await rpc.call(chain, factory, SELECTOR_GET_PAIR + _pad(base) + _pad(quote))
            )
            if pair.lower() == ZERO_ADDRESS:
                return None
            # The pool's own word on its factory, which the router is then
            # verified against -- not the factory we asked, which would make
            # the verification a tautology.
            made_by = decode_address(await rpc.call(chain, pair, SELECTOR_FACTORY))
            return Venue("v2", pair, made_by, note="found by the V2 factory's getPair")
        best: tuple[int, str, int] | None = None
        for fee_pips in V3_TIERS:
            pool = decode_address(
                await rpc.call(
                    chain, factory, SELECTOR_GET_POOL + _pad(base) + _pad(quote) + f"{fee_pips:064x}"
                )
            )
            if pool.lower() == ZERO_ADDRESS:
                continue
            held = decode_uint(await rpc.call(chain, base, SELECTOR_BALANCE_OF + _pad(pool)))
            if best is None or held > best[0]:
                best = (held, pool, fee_pips)
        if best is None:
            return None
        made_by = decode_address(await rpc.call(chain, best[1], SELECTOR_FACTORY))
    except (RpcError, ValueError) as exc:
        logger.warning("no %s sibling for %s/%s: %s", kind, base, quote, exc)
        return None
    return Venue("v3", best[1], made_by, fee_bps=best[2] / 100.0,
                 note="the V3 tier holding most of the token")


class SlotBook:
    """Each token's balance and allowance slots, probed once."""

    def __init__(self, rpc, chain: str, holder: str) -> None:
        self.rpc = rpc
        self.chain = chain
        self.holder = holder
        self._balance: dict[str, StorageSlot | None] = {}
        self._allowance: dict[str, StorageSlot | None] = {}

    async def balance(self, token: str) -> StorageSlot | None:
        key = token.lower()
        if key not in self._balance:
            self._balance[key] = await find_balance_slot(self.rpc, self.chain, token, self.holder)
        return self._balance[key]

    async def allowance(self, token: str, spender: str) -> StorageSlot | None:
        """The allowance mapping's slot is the token's, whoever the spender."""
        key = token.lower()
        if key not in self._allowance:
            self._allowance[key] = await find_allowance_slot(
                self.rpc, self.chain, token, self.holder, spender
            )
        return self._allowance[key]

    def found(self) -> dict[str, tuple[StorageSlot | None, StorageSlot | None]]:
        """Each probed token's (balance, allowance) slots, for the report."""
        tokens = set(self._balance) | set(self._allowance)
        return {token: (self._balance.get(token), self._allowance.get(token)) for token in sorted(tokens)}


def describe(built: dict, native: str) -> list[str]:
    """What an unarmed send built, as the operator would read it."""
    price = int(built.get("maxFeePerGas", built.get("gasPrice", 0)))
    ceiling_cost = Decimal(int(built.get("gas", 0)) * price).scaleb(-18)
    return [
        f"      {built['label']:<8} to {built['to']}  nonce {built['nonce']}  chain {built['chainId']}",
        f"               gas estimate {built['gas_estimate']:,}, limit {built['gas']:,}, "
        f"max fee {price / 1e9:.4f} gwei (at most {ceiling_cost:.8f} {native})",
        f"               calldata {len(built['data']) // 2 - 1:,} bytes, would-be hash {built['tx_hash']}",
    ]


async def rehearse_direction(
    rpc,
    wallet: Wallet,
    slots: SlotBook,
    *,
    chain: str,
    dex: str,
    venue: Venue,
    base: str,
    quote: str,
    base_decimals: int,
    quote_decimals: int,
    sells_base: bool,
    notional_usd: float,
    base_usd: float,
    quote_usd: float,
    native: str,
) -> tuple[list[tuple[bool, str]], list[str]]:
    """``execute()`` twice under state overrides, for one family and direction.

    Returns the checks and the lines describing what was built.
    """
    label = f"{venue.kind} {'sell' if sells_base else 'buy'}"
    checks: list[tuple[bool, str]] = []
    lines: list[str] = []
    token_in, token_out = (base, quote) if sells_base else (quote, base)
    decimals_in, decimals_out = (
        (base_decimals, quote_decimals) if sells_base else (quote_decimals, base_decimals)
    )
    amount_in_raw = raw_amount(notional_usd, base_usd if sells_base else quote_usd, decimals_in)

    quoted = await quote_exact_in(
        rpc, chain, dex, token_in, token_out, amount_in_raw, decimals_in, decimals_out, 0.0,
        kind=venue.kind, fee_bps=venue.fee_bps, stable=venue.stable, factory=venue.factory,
    )
    if quoted is None or quoted.amount_out_raw <= 0:
        checks.append((False, f"[{label}] no quote from the {venue.kind} quoter"))
        return checks, lines
    try:
        plan = SwapPlan(
            chain=chain, dex=dex, kind=venue.kind,
            token_in=token_in, token_out=token_out,
            amount_in_raw=amount_in_raw,
            min_out_raw=min_out_for(quoted.amount_out_raw, SLIPPAGE_BPS),
            quoted_out_raw=quoted.amount_out_raw,
            recipient=wallet.address,
            fee_bps=venue.fee_bps, stable=venue.stable, pool_factory=venue.factory,
            quote_token=quote, quote_usd=quote_usd,
        )
        router = await EvmTrader(rpc=rpc, wallet=wallet, armed=False).verified_router(plan)
    except UnsafePlan as exc:
        checks.append((False, f"[{label}] plan or router refused: {exc}"))
        return checks, lines
    lines.append(
        f"    {label}: {Decimal(amount_in_raw).scaleb(-decimals_in):f} in -> "
        f"quoted {quoted.amount_out:.8f} out, minimum at {SLIPPAGE_BPS} bps; router {router}"
    )
    paid_usd = quoted.amount_out * (quote_usd if sells_base else base_usd)
    if abs(paid_usd / notional_usd - 1.0) > 0.05:
        lines.append(
            f"      note: the pool pays about ${paid_usd:,.2f} for ${notional_usd:,.2f}: far too thin "
            "to trade, rehearsed for the router's mechanics only"
        )

    balance_slot = await slots.balance(token_in)
    allowance_slot = await slots.allowance(token_in, router)
    if balance_slot is None or allowance_slot is None:
        checks.append(
            (False, f"[{label}] the token's balance or allowance slot was not found by probing; "
                    "this direction cannot be rehearsed under an override")
        )
        return checks, lines
    funded = merge(
        balance_override(token_in, wallet.address, amount_in_raw, balance_slot),
        native_override(wallet.address, GAS_MONEY_WEI),
    )
    unapproved = merge(funded, allowance_override(token_in, wallet.address, router, 0, allowance_slot))
    approved = merge(
        funded, allowance_override(token_in, wallet.address, router, amount_in_raw, allowance_slot)
    )

    with tempfile.TemporaryDirectory(prefix="arbsim-rehearsal-") as scratch:
        # Real rails, unarmed, in a directory that disappears: every check but
        # arming runs, and nothing reaches the operator's live books. The cap
        # is widened to the size asked, since this tests the plumbing at that
        # size, not the cap.
        rails = SafetyRails(
            Path(scratch), armed=False, max_trade_usd=max(50.0, notional_usd * 1.05)
        )

        # -- pass A: no allowance, so execute() builds the approval ----------
        first = EvmTrader(rpc=OverrideRpc(rpc, unapproved), wallet=wallet, rails=rails, armed=False)
        try:
            a = await first.execute(plan)
        except Exception as exc:  # noqa: BLE001 - a rehearsal reports, never raises
            a = SwapResult(reason=f"{type(exc).__name__}: {exc}")
        approval = a.rehearsed[0] if a.rehearsed else None
        approval_ok = (
            approval is not None
            and approval["label"] == "approve"
            and approval["to"].lower() == token_in.lower()
            and approval["data"] == encode_approve(router, amount_in_raw)
            and approval["gas_estimate"] > 0
            and not a.sent
            and a.reason == "approval did not succeed: not armed"
        )
        checks.append(
            (approval_ok,
             f"[{label}] execute() with no allowance built, estimated and signed the exact "
             f"approval, then stopped: {a.reason!r}")
        )
        if approval is not None:
            lines.extend(describe(approval, native))

        # -- pass B: allowance in place, so execute() builds the swap --------
        second = EvmTrader(rpc=OverrideRpc(rpc, approved), wallet=wallet, rails=rails, armed=False)
        try:
            b = await second.execute(plan)
        except Exception as exc:  # noqa: BLE001
            b = SwapResult(reason=f"{type(exc).__name__}: {exc}")
        swap = b.rehearsed[0] if b.rehearsed else None
        swap_ok = (
            swap is not None
            and swap["label"] == "swap"
            and swap["to"].lower() == router.lower()
            and swap["data"] == plan.calldata()
            and swap["gas_estimate"] > 0
            and not b.sent
            and b.reason == "not armed"
            and b.simulated_out_raw >= plan.min_out_raw
        )
        drift = (
            (b.simulated_out_raw / quoted.amount_out_raw - 1.0) * 10_000.0
            if b.simulated_out_raw else float("nan")
        )
        checks.append(
            (swap_ok,
             f"[{label}] execute() with the allowance simulated the swap "
             f"({drift:+.2f} bps against the quote), estimated and signed it, then stopped: "
             f"{b.reason!r}")
        )
        if swap is not None:
            lines.extend(describe(swap, native))
            try:
                if venue.kind == "v3":
                    unpacked = _decode_exact_input_single(swap["data"])
                    path_ok = (
                        unpacked["token_in"] == token_in.lower()
                        and unpacked["token_out"] == token_out.lower()
                    )
                else:
                    unpacked = decode_swap_v2(swap["data"])
                    path_ok = unpacked["path"] == [token_in.lower(), token_out.lower()]
                decoded_ok = (
                    path_ok
                    and unpacked["amount_in"] == amount_in_raw
                    and unpacked["min_out"] == plan.min_out_raw
                    and unpacked["recipient"] == wallet.address.lower()
                    and unpacked["deadline"] == plan.deadline
                )
            except ValueError as exc:
                decoded_ok = False
                lines.append(f"      calldata malformed: {exc}")
            checks.append((decoded_ok, f"[{label}] the swap's calldata decodes back to the intended swap"))

        booked = rails.exposure.orders_placed == 0 and not rails.is_halted()[0]
        checks.append((booked, f"[{label}] the rails booked nothing and did not halt: nothing was sent"))
    return checks, lines


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="rehearse_live",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--token", type=str, default="HANA")
    parser.add_argument("--notional", type=float, default=50.0)
    parser.add_argument("--pool", type=str, default="",
                        help="rehearse this pool rather than the token's deepest")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s")

    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)
    checks: list[tuple[bool, str]] = []

    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second
    ) as dex_http, LiveRpc(timeout_seconds=config.rpc.timeout_seconds) as rpc:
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
        if args.pool:
            candidates = [r for r in candidates if r.pool.pair_address.lower() == args.pool.lower()]
        if not candidates:
            print(f"{args.token} is not routable today{' on that pool' if args.pool else ''}.",
                  file=sys.stderr)
            return 1
        route = max(candidates, key=lambda r: r.pool.liquidity_usd)
        pool = route.pool
        chain = pool.chain_id

        print("=" * 92)
        print(f"LIVE REHEARSAL -- {route.token_symbol} on {chain}/{pool.dex_id}")
        print("=" * 92)
        print(f"  pool        {pool.pair_address}")
        print(f"  strategy    {route.strategy.value}")
        print(f"  notional    ${args.notional:,.2f}")
        print("\n  This script cannot send. Every trader is built with armed=False, and")
        print("  execute() runs through an RPC view whose send_raw raises.\n")

        identity = await rpc.identity(chain, pool.pair_address)
        if identity is None:
            print("  pool identity unreadable; cannot rehearse", file=sys.stderr)
            return 1
        print(f"  family      {identity.kind}   declared fee {identity.fee_bps} bps")

        pool_factory = ""
        try:
            pool_factory = decode_address(await rpc.call(chain, pool.pair_address, "0xc45a0155"))
        except RpcError:
            pass

        wallet = Wallet(address=REHEARSAL_ADDRESS, _private_key=REHEARSAL_KEY)
        trader = EvmTrader(rpc=rpc, wallet=wallet, armed=False)

        base = pool.base_address
        quote = pool.quote_address
        reference = pool.price_usd
        if reference <= 0 or not base or not quote or pool.price_native <= 0:
            print("  pool has no usable price or addresses", file=sys.stderr)
            return 1
        # A two-point route's quote is a dollar stablecoin, valued at par as
        # the simulator values it; anything else at the feed's own ratio.
        quote_usd = (
            1.0 if route.strategy is Strategy.TWO_POINT else reference / pool.price_native
        )
        base_decimals, quote_decimals = (
            (identity.decimals0, identity.decimals1)
            if base.lower() == identity.token0.lower()
            else (identity.decimals1, identity.decimals0)
        )
        amount_in_raw = raw_amount(args.notional, reference, base_decimals)

        # -- 1-3. the route's own pool: quote, plan, router, calldata --------
        quoted = await quote_exact_in(
            rpc, chain, pool.dex_id, base, quote, amount_in_raw,
            base_decimals, quote_decimals, 0.0,
            kind=identity.kind, fee_bps=identity.fee_bps,
            stable=identity.stable, factory=identity.factory,
        )
        if quoted is None:
            print("  no quoter answered for this pool", file=sys.stderr)
            return 1
        checks.append((quoted.amount_out_raw > 0, f"quoter answered: {quoted.amount_out:.8f} out"))
        min_out_raw = min_out_for(quoted.amount_out_raw, SLIPPAGE_BPS)
        try:
            plan = SwapPlan(
                chain=chain, dex=pool.dex_id, kind=identity.kind,
                token_in=base, token_out=quote,
                amount_in_raw=amount_in_raw, min_out_raw=min_out_raw,
                quoted_out_raw=quoted.amount_out_raw, recipient=wallet.address,
                fee_bps=identity.fee_bps, stable=identity.stable,
                pool_factory=pool_factory or identity.factory,
            )
        except UnsafePlan as exc:
            print(f"\n  PLAN REFUSED: {exc}")
            return 1
        checks.append((True, f"plan built, slippage {plan.slippage_bps:.0f} bps"))
        try:
            router = await trader.verified_router(plan)
            checks.append((True, f"router {router[:10]}... factory matches the pool's"))
        except UnsafePlan as exc:
            checks.append((False, f"router verification FAILED: {exc}"))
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
            except ValueError as exc:
                checks.append((False, f"calldata malformed: {exc}"))

        # -- 4. the chain ------------------------------------------------------
        try:
            chain_id = await rpc.chain_id(chain)
            expected_id = CHAIN_IDS.get(chain.lower())
            checks.append(
                (chain_id == expected_id, f"endpoint serves chain id {chain_id} (expected {expected_id})")
            )
        except RpcError as exc:
            checks.append((False, f"chain id unreadable: {exc}"))

        # -- 5. execute() under state overrides, both ways, both families -----
        own = Venue(
            identity.kind, pool.pair_address, pool_factory or identity.factory,
            fee_bps=identity.fee_bps, stable=identity.stable, note="the route's own pool",
        )
        venues = [own]
        for other in ("v2", "v3"):
            if other == own.kind:
                continue
            found = await sibling_venue(rpc, chain, pool.dex_id, other, base, quote)
            if found is not None:
                venues.append(found)
            else:
                print(f"  no {other} pool for this pair on {pool.dex_id}; that family is not rehearsed")
        native = NATIVE_SYMBOL.get(chain.lower(), "native")
        slots = SlotBook(rpc, chain, wallet.address)

        print("\n  execute() under state overrides (eth_call and eth_estimateGas only):")
        for venue in venues:
            print(f"\n    {venue.kind} pool {venue.address} ({venue.note}), factory {venue.factory}")
            for sells_base in (True, False):
                found_checks, lines = await rehearse_direction(
                    rpc, wallet, slots,
                    chain=chain, dex=pool.dex_id, venue=venue, base=base, quote=quote,
                    base_decimals=base_decimals, quote_decimals=quote_decimals,
                    sells_base=sells_base, notional_usd=args.notional,
                    base_usd=reference, quote_usd=quote_usd, native=native,
                )
                checks.extend(found_checks)
                for line in lines:
                    print(line)
        print()
        for token, (balance_slot, allowance_slot) in slots.found().items():
            where = [
                f"{name} {'slot ' + str(found.slot) + ' (' + found.layout + ')' if found else 'not found'}"
                for name, found in (("balances", balance_slot), ("allowances", allowance_slot))
            ]
            print(f"    storage of {token}: {', '.join(where)}")

        try:
            await OverrideRpc(rpc, {}).send_raw(chain, "0x00")
            refused = False
        except ReadOnlyRpc:
            refused = True
        checks.append((refused, "the override view refuses to broadcast"))
        checks.append((trader.armed is False, "every trader is unarmed and will not send"))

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
        "\n    - the wallet's real balance and allowance (the override pretends them)"
        "\n    - a broadcast being accepted and mined, and the delivery measured after it"
        "\n    - the CEX leg filling at the price the book showed"
    )
    print("=" * 92)
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
