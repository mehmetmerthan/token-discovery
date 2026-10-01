"""One cycle, one route, both directions considered -- and, as built, sends nothing.

Every trader here is constructed with ``armed=False`` as a literal: the
swap's, the hedge's and the rails'.  There is no flag, environment variable
or config key that arms anything, and adding one is a decision for a session
the operator has authorised in writing (``docs/live-runbook.md`` describes
what it would take).  Unarmed, the script runs the whole live path end to
end as a dry run and prints exactly what it would have sent.

What one run does, in order:

1. **Market, fresh.**  KuCoin's level-2 book and ticker (the market's own fee
   class), the pool's price from the chain, and the pool's quoter asked for
   the exact amount in *both* directions: spending the notional in the quote
   token, and selling the notional's worth of the token on the exchange's
   size step.
2. **Decision.**  The simulator's own taker condition on that snapshot
   (``arbsim.live.once.taker_condition``), then the executable check: the
   quoted swap against the book walked only as far as the hedge's limit, at
   the class fee and the route's gas.  Both must agree to trade.  With
   ``--rehearse-direction`` a refused cycle is still carried through, dry,
   so the path can be inspected when the market offers nothing; that path
   refuses outright if any trader were ever armed.
3. **Sizing** in each venue's integers: raw units at the token's on-chain
   decimals, the hedge on KuCoin's increments.
4. **Preflight**, read-only: the wallet's token and gas balances (a swap and
   an approval at twice today's gas price), the allowance, and KuCoin's key,
   account type, balances and clock through the trader's ``preflight``.
5. **Confirmation**, typed at a terminal: nothing reaches the step that
   would send unless the operator types the phrase shown.
6. **The cycle**, through ``CycleRunner``: swap first, hedge second, booked
   at what the venues report (``note_settled``).  Unarmed it stops at the
   swap's broadcast; the dry run then also builds the swap behind an unsent
   approval (with the allowance granted by state override) and the hedge
   (``place_limit_ioc`` in its dry mode), and prints both.
7. **Reconciliation** of both venues' balances against what the cycle says
   happened, and one JSON line appended to ``<live-dir>/live_once.jsonl``.

Without ``ARBSIM_EVM_PRIVATE_KEY`` the swap is built for the public Hardhat
account #0 with its balances written in by state override ("simulated
funds").  Without KuCoin credentials the exchange preflight is skipped and
the hedge is built with a placeholder key that nothing ever transmits.

    python -m scripts.live_once --token POP --pool 0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142 --notional 50
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import time
from contextlib import AsyncExitStack
from dataclasses import asdict, replace
from decimal import Decimal
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from arbsim.config import Config
from arbsim.core.models import Strategy
from arbsim.discovery.discover import DiscoveryPipeline
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, RpcError, decode_address
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient, fees_from_ticker
from arbsim.live import wallet as wallet_module
from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, load_kucoin
from arbsim.live.cycle import NATIVE_SYMBOL, CycleRunner, Direction
from arbsim.live.dex_quote import quote_exact_in
from arbsim.live.evm_trade import EvmTrader, PrivateSendRpc, SwapPlan, UnsafePlan, current_fees
from arbsim.live.kucoin_trade import (
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
    format_decimal,
    new_client_oid,
)
from arbsim.live.once import (
    append_record,
    cex_needs,
    confirmation_phrase,
    confirmed,
    cycle_prices,
    cycle_tolerances,
    decide,
    evm_problems,
    executable,
    expected_after,
    gas_budget_wei,
    kcs_fee_reading,
    kucoin_currencies,
    min_out_raw,
    quote_raw_for_usd,
    raw_from_units,
    reconcile_cycle,
    repriced_problem,
    sale_size,
    short_of,
    staleness,
    taker_condition,
    units_from_raw,
)
from arbsim.live import journal
from arbsim.live.journal import Tape, book_fields
from arbsim.live.ws_book import KuCoinBookStream
from arbsim.live.override import (
    OverrideRpc,
    allowance_override,
    balance_override,
    find_allowance_slot,
    find_balance_slot,
    merge,
    native_override,
)
from arbsim.live.safety import LiveDirectoryBusy, LiveLock, SafetyRails
from arbsim.live.status import audit_blockers, read_jsonl

logger = logging.getLogger("live_once")

LOG_NAME = "live_once.jsonl"

REHEARSAL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
REHEARSAL_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
"""Hardhat's published account #0, for a dry run with no key in the
environment: it holds nothing and signs nothing anyone would broadcast."""

PLACEHOLDER_CREDENTIALS = KuCoinCredentials(
    key="dry-run-no-key", secret="dry-run-no-secret", passphrase="dry-run-no-passphrase"
)
"""Signs the hedge a dry run prints when no KuCoin key is set.  An unarmed
trader transmits only GETs, and the dry run makes none with these."""

SIMULATED_GAS_MONEY = 10

SEND_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "bsc": ("https://bsc.blockrazor.xyz/fullprivacy",),
    "ethereum": ("https://rpc.flashbots.net/fast",),
    "base": (PrivateSendRpc.PUBLIC_SEND,),
    "arbitrum": (PrivateSendRpc.PUBLIC_SEND,),
    "optimism": (PrivateSendRpc.PUBLIC_SEND,),
}
"""Where a signed transaction is sent, by chain (docs/research/private-rpc-2026.md).
BSC and Ethereum have public mempools in which a swap can be sandwiched, so their
swaps go only to a private relay: BlockRazor's full-privacy endpoint (free, no
account, revert protection, drops an unincluded transaction after 100 blocks) and
Flashbots Protect.  Base, Arbitrum and Optimism have private sequencer mempools, so
their official endpoints are used as they are.  Every read stays on the public nodes.
``--send-rpc chain=url`` replaces a chain's entry."""

STREAM_WAIT_S = 10.0
"""How long the first decision waits for the websocket's book before it falls
back to one REST snapshot."""


def ask_at_terminal(phrase: str) -> str | None:
    """The operator's typed answer, or ``None`` when nobody is at a terminal.

    Piped input is not a person: a confirmation that a script can feed is a
    flag with extra steps.
    """
    if not sys.stdin.isatty():
        print("  refused: the confirmation must be typed at a terminal, not piped")
        return None
    try:
        return input(f'\n  Type "{phrase}" to let this cycle reach the step that would send: ')
    except EOFError:
        return None


def _units(value: Decimal) -> str:
    return format_decimal(value)


def _dollars(value: float | None) -> str:
    return "n/a" if value is None else f"${value:,.2f}"


async def _wallet_balances(trader: EvmTrader, rpc, chain: str, tokens: dict[str, str], native: str,
                           decimals: dict[str, int]) -> dict[str, Decimal]:
    held: dict[str, Decimal] = {}
    for symbol, address in tokens.items():
        held[f"wallet {symbol}"] = units_from_raw(await trader.balance(chain, address), decimals[symbol])
    held[f"wallet {native}"] = units_from_raw(await rpc.native_balance(chain, trader.wallet.address), 18)
    return held


async def main(argv: list[str] | None = None, *, ask: Callable[[str], str | None] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="live_once",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--token", type=str, required=True)
    parser.add_argument("--pool", type=str, default="", help="trade this pool rather than the deepest")
    parser.add_argument("--notional", type=float, default=50.0)
    parser.add_argument("--slippage-bps", type=int, default=50)
    parser.add_argument("--margin-bps", type=float, default=25.0,
                        help="how far past the decided price the hedge may fill")
    parser.add_argument("--live-dir", type=str, default="runs/live",
                        help="the rails' books, audit log and KILL file, and the live log")
    parser.add_argument("--kcs-discount", action="store_true",
                        help="price KuCoin's fee with the 20%% KCS discount (only if 'Pay fees with KCS' is on "
                             "and KCS is held); by default the full class fee is charged")
    parser.add_argument("--send-rpc", action="append", default=[], metavar="CHAIN=URL",
                        help="send this chain's transactions to URL (a private relay, or 'public'); repeatable")
    parser.add_argument("--rehearse-direction", choices=(Direction.BUY_DEX_SELL_CEX, Direction.BUY_CEX_SELL_DEX),
                        default="", help="dry run only: carry a refused cycle through in this direction")
    parser.add_argument("--observe-seconds", type=float, default=60.0,
                        help="keep recording the book and the pool this long after a sent cycle (the journal)")
    parser.add_argument("--journal-dir", type=str, default="",
                        help="where the run's journal goes (default <live-dir>/journal)")
    parser.add_argument("--env-file", type=str, default="",
                        help="the key file, read when run from the command line (default: .env in the "
                             "arbsim-keys folder of your user folder; 'none' to skip)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s")
    # The journal takes every message down to DEBUG; the console shows errors only.
    for handler in logging.getLogger().handlers:
        handler.setLevel(logging.ERROR)
    ask = ask or ask_at_terminal

    live_dir = Path(args.live_dir)
    # One process per live directory, held before the books are read and
    # until this one is done: two runs on one directory each passed the
    # one-open-position cap and wrote their books over each other's.
    lock = LiveLock(live_dir)
    try:
        lock.acquire()
    except LiveDirectoryBusy as exc:
        print(f"  refused: {exc}")
        return 1
    journal_path = journal.open_journal(Path(args.journal_dir) if args.journal_dir else live_dir / "journal",
                                        args.token.upper())
    print(f"  journal   {journal_path}")
    try:
        return await _one_cycle(args, ask, live_dir, journal_path)
    finally:
        journal.close_journal()
        lock.release()


async def _one_cycle(args: argparse.Namespace, ask: Callable[[str], str | None], live_dir: Path,
                     journal_path: Path | None = None) -> int:
    """Everything after the lock: the whole cycle described at the top."""
    rails = SafetyRails(live_dir, armed=False)
    record: dict = {"t": round(time.time(), 3), "token": args.token.upper(), "notional_usd": args.notional,
                    "armed": False, "journal": str(journal_path) if journal_path else None}
    log_path = live_dir / LOG_NAME
    journal.event("run_start", token=args.token.upper(), pool=args.pool, notional_usd=args.notional,
                  slippage_bps=args.slippage_bps, margin_bps=args.margin_bps, live_dir=str(live_dir),
                  rehearse_direction=args.rehearse_direction, send_rpc=args.send_rpc,
                  kcs_discount=args.kcs_discount, observe_seconds=args.observe_seconds,
                  rails_armed=rails.armed, code=journal.code_version())

    def finish(status: int, **fields) -> int:
        record.update(fields)
        record["status"] = status
        append_record(log_path, record)
        journal.event("run_end", status=status, **fields)
        print(f"\n  one line appended to {log_path}")
        return status

    halted, why = rails.is_halted()
    if halted:
        print(f"  the rails are halted: {why}\n  resolve it first: python -m scripts.live_status --live-dir {live_dir}")
        return finish(1, stopped="halted", halted=why)
    # The KILL file and open_positions are both edited by hand when a halt
    # is cleared; the audit log is not, so it is asked too.
    blockers = audit_blockers(read_jsonl(rails.audit_path))
    if blockers:
        print("  the audit log shows something still open; resolve it first:")
        for blocker in blockers:
            print(f"    - {blocker}")
        print(f"  python -m scripts.live_status --live-dir {live_dir}")
        return finish(1, stopped="audit log open", blockers=blockers)
    if not 0 < args.notional <= rails.max_trade_usd:
        print(f"  ${args.notional:,.2f} is outside the rails' per-trade cap of ${rails.max_trade_usd:,.2f}")
        return finish(1, stopped="notional above the cap")

    try:
        loaded = wallet_module.load()
    except wallet_module.MalformedKey as exc:
        print(f"  {exc}")
        return 1
    if loaded is not None and not loaded.can_sign:
        print("  ARBSIM_EVM_ADDRESS is set without ARBSIM_EVM_PRIVATE_KEY: this wallet can be "
              "watched (live_status) but not traded. Unset it for a simulated-funds dry run.")
        return 1
    simulated = loaded is None
    wallet = loaded or wallet_module.Wallet(address=REHEARSAL_ADDRESS, _private_key=REHEARSAL_KEY)
    try:
        credentials = load_kucoin()
    except MissingCredentials as exc:
        print(f"  {exc}")
        return 1
    record["funds"] = "simulated by state override" if simulated else "the wallet's own"
    record["kucoin_key"] = credentials is not None

    routes = dict(SEND_ENDPOINTS)
    for item in args.send_rpc:
        chain_name, _, url = item.partition("=")
        if not chain_name or not url:
            print(f"  --send-rpc wants CHAIN=URL, not {item!r}")
            return 1
        routes[chain_name.strip().lower()] = tuple(u.strip() for u in url.split(",") if u.strip())

    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    # Config() is the code's defaults, not config.yaml, and those assume the
    # KCS discount. For a first live cycle the runbook has 'Pay fees with KCS'
    # switched off, so the fee is the class fee in full unless told otherwise.
    config.fees.holds_kcs = bool(args.kcs_discount)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)

    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, HttpClient(
        rate_per_second=config.runtime.dexscreener_rate_limit_per_second
    ) as dex_http, PrivateSendRpc(timeout_seconds=config.rpc.timeout_seconds, send_endpoints=routes) as rpc, aiohttp.ClientSession(
        timeout=aiohttp.ClientTimeout(total=15.0)
    ) as session, AsyncExitStack() as stack:
        kucoin = KuCoinClient(kucoin_http)
        discovery = await DiscoveryPipeline(
            kucoin,
            DexScreenerClient(dex_http, config.fees.dex_fee_overrides, config.filters.concentration_factor),
            config,
        ).run()
        candidates = [r for r in discovery.routes if r.token_symbol == args.token.upper()
                      and r.strategy is Strategy.TWO_POINT]
        if args.pool:
            candidates = [r for r in candidates if r.pool.pair_address.lower() == args.pool.lower()]
        if not candidates:
            print(f"  no two-point route for {args.token.upper()}{' on that pool' if args.pool else ''} today")
            return finish(1, stopped="no route")
        route = max(candidates, key=lambda r: r.pool.liquidity_usd)
        pool = route.pool
        chain, dex, symbol = pool.chain_id, pool.dex_id, route.cex_symbol
        base, quote = pool.base_address, pool.quote_address
        base_symbol, quote_symbol = symbol.split("-")
        native = NATIVE_SYMBOL.get(chain.lower(), "")
        record.update(route=route.route_id, chain=chain, pool=pool.pair_address, symbol=symbol)

        print("=" * 92)
        print(f"LIVE ONCE -- {route.token_symbol} on {chain}/{dex} against KuCoin {symbol}")
        print("=" * 92)
        print(f"  pool      {pool.pair_address}")
        print(f"  wallet    {wallet.address} ({record['funds']})")
        print(f"  kucoin    {'key from the environment' if credentials else 'no key: preflight skipped, hedge built with a placeholder'}")
        try:
            send_route = rpc.send_route(chain)
        except UnsafePlan as exc:
            print(f"  {exc}")
            return finish(1, stopped="no send route", problem=str(exc))
        record["send_route"] = list(send_route)
        journal.event("route", route_id=route.route_id, chain=chain, dex=dex, pool=pool.pair_address,
                      symbol=symbol, base=base, quote=quote, wallet=wallet.address, funds=record["funds"],
                      kucoin_key=credentials is not None, send_route=list(send_route))
        print(f"  send      {'public, as the chain has no public mempool' if send_route == (PrivateSendRpc.PUBLIC_SEND,) else 'privately via ' + ', '.join(send_route)}")
        print("  armed     NO -- every trader is built unarmed; nothing below can be sent\n")

        # -- 1. the market, fresh ---------------------------------------------
        # The book comes from KuCoin's public websocket, kept current for the
        # whole run, so the cycle can be priced again in the second before it
        # is sent (step 5b); one REST snapshot only if the stream gives none.
        stream = await stack.enter_async_context(KuCoinBookStream(session, [symbol]))
        identity = await rpc.identity(chain, pool.pair_address)
        tickers = await kucoin.fetch_tickers()
        streamed = await stream.wait_for(symbol, STREAM_WAIT_S)
        if streamed is not None:
            book, book_age, book_source = streamed[0], streamed[1], f"websocket ({streamed[2]})"
        else:
            book, book_age, book_source = await kucoin.fetch_orderbook(symbol, 100), 0.0, "REST snapshot"
        reading = await rpc.read_price(chain, pool.pair_address, base, quote)
        if identity is None or book is None or reading is None or not native:
            print("  the pool, the book or the chain could not be read")
            return finish(1, stopped="market unreadable")
        route.adopt_cex_fees(fees_from_ticker(tickers.get(symbol) or {}), None)
        snapshot = route.pool.repriced(
            price_native=reading.price_native, reserve_base=reading.reserve_base,
            reserve_quote=reading.reserve_quote, observed_at=reading.observed_at,
            fee_bps=identity.fee_bps,
        )
        priced = replace(route, pool=snapshot)
        condition = taker_condition(priced, snapshot.to_pool(), book, config, args.notional, now=time.time())
        native_row = tickers.get(f"{native}-USDT") or {}
        try:
            native_usd = 0.5 * (float(native_row.get("buy")) + float(native_row.get("sell")))
        except (TypeError, ValueError):
            native_usd = 0.0
        coefficient = (tickers.get(symbol) or {}).get("takerCoefficient")
        print(f"  book      bid {book.best_bid:.8g} / ask {book.best_ask:.8g} ({book_source}, "
              f"{book_age:.2f} s since it changed)")
        print(f"  pool      {condition.reference:.8g} USDT per {base_symbol}, fee {snapshot.fee * 1e4:.2f} bps")
        print(f"  fee       taker {condition.taker_fee * 1e4:.1f} bps (class coefficient {coefficient}, KCS "
              f"discount {'on' if config.fees.holds_kcs else 'off'})")
        print(f"  gas       ${route.gas_usd:.4f} a swap (the simulator's table); {native} ${native_usd:,.2f}")
        journal.event("market", phase="decision", book_source=book_source, book_age_s=round(book_age, 3),
                      **book_fields(book), pool_price_native=reading.price_native,
                      pool_reserve_base=reading.reserve_base, pool_reserve_quote=reading.reserve_quote,
                      pool_observed_at=reading.observed_at, pool_kind=identity.kind, pool_fee_bps=identity.fee_bps,
                      taker_coefficient=coefficient, taker_fee=condition.taker_fee, native_usd=native_usd,
                      gas_usd=route.gas_usd, condition=asdict(condition))

        cex = KuCoinTrader(session, credentials or PLACEHOLDER_CREDENTIALS, armed=False, rails=rails)
        try:
            rules = await cex.symbol_rules(symbol)
        except (OrderRejected, OrderUncertain) as exc:
            print(f"  {symbol}'s rules could not be read: {exc}")
            return finish(1, stopped="rules unreadable")
        view = rpc
        pricing = EvmTrader(rpc=rpc, wallet=wallet, armed=False)
        base_decimals = await pricing.decimals(chain, base)
        quote_decimals = await pricing.decimals(chain, quote)
        runner_limits = CycleRunner(trader=pricing, cex=cex, cex_margin_bps=args.margin_bps)
        sell_limit = rules.round_price(runner_limits.hedge_limit(book.best_bid, "sell"), "sell")
        buy_limit = rules.round_price(runner_limits.hedge_limit(book.best_ask, "buy"), "buy")

        # Both directions, from the pool's own quoter, at the exact amounts.
        buy_in_raw = quote_raw_for_usd(args.notional, 1.0, quote_decimals)
        reference = condition.reference or snapshot.price_usd
        size = sale_size(args.notional, reference, rules)
        sell_in_raw = raw_from_units(size, base_decimals)
        quotes = {}
        for direction, token_in, token_out, amount, d_in, d_out in (
            (Direction.BUY_DEX_SELL_CEX, quote, base, buy_in_raw, quote_decimals, base_decimals),
            (Direction.BUY_CEX_SELL_DEX, base, quote, sell_in_raw, base_decimals, quote_decimals),
        ):
            quotes[direction] = await quote_exact_in(
                rpc, chain, dex, token_in, token_out, amount, d_in, d_out, 0.0,
                kind=identity.kind, fee_bps=identity.fee_bps, stable=identity.stable, factory=identity.factory,
            ) if amount > 0 else None
        executables = {}
        if quotes[Direction.BUY_DEX_SELL_CEX] is not None:
            executables[Direction.BUY_DEX_SELL_CEX] = executable(
                Direction.BUY_DEX_SELL_CEX,
                dex_quote=units_from_raw(buy_in_raw, quote_decimals),
                dex_base=units_from_raw(quotes[Direction.BUY_DEX_SELL_CEX].amount_out_raw, base_decimals),
                rules=rules, book=book, limit=sell_limit, taker_fee=condition.taker_fee, gas_usd=route.gas_usd,
            )
        if quotes[Direction.BUY_CEX_SELL_DEX] is not None:
            executables[Direction.BUY_CEX_SELL_DEX] = executable(
                Direction.BUY_CEX_SELL_DEX,
                dex_quote=units_from_raw(quotes[Direction.BUY_CEX_SELL_DEX].amount_out_raw, quote_decimals),
                dex_base=size,
                rules=rules, book=book, limit=buy_limit, taker_fee=condition.taker_fee, gas_usd=route.gas_usd,
            )
        decision = decide(condition, executables, config.capital.min_profit_usd)
        decided_at = time.time()
        journal.event("decision", trade=decision.trade, direction=decision.direction, reason=decision.reason,
                      quotes={d: (None if q is None else {"amount_out_raw": q.amount_out_raw}) for d, q in quotes.items()},
                      amounts_in={Direction.BUY_DEX_SELL_CEX: buy_in_raw, Direction.BUY_CEX_SELL_DEX: sell_in_raw},
                      executables={d: e.as_dict() for d, e in executables.items()},
                      sell_limit=sell_limit, buy_limit=buy_limit, tokens={
                          base.lower(): {"symbol": base_symbol, "decimals": base_decimals},
                          quote.lower(): {"symbol": quote_symbol, "decimals": quote_decimals}})
        print("\n  both directions at the pool's quote and the book inside the hedge limit:")
        for direction, priced_leg in executables.items():
            print(f"    {direction:<17} swap {_units(priced_leg.dex_quote)} {quote_symbol} <-> "
                  f"{_units(priced_leg.dex_base)} {base_symbol}; hedge {_units(priced_leg.size)} at limit "
                  f"{_units(priced_leg.limit)}; P&L {_dollars(priced_leg.pnl_usd)}"
                  + (f"  [{priced_leg.problem}]" if priced_leg.problem else ""))
        print(f"\n  taker condition: {condition.direction or 'not met'}; spread needed {condition.spread_bps:.1f} bps "
              f"(break-even {condition.breakeven_bps:.1f}), our bid {condition.our_bid:.8g} / ask {condition.our_ask:.8g}")
        print(f"  DECISION: {'TRADE' if decision.trade else 'NO TRADE'} -- {decision.reason}")
        record.update(
            market={"best_bid": book.best_bid, "best_ask": book.best_ask, "sequence": book.sequence,
                    "reference": condition.reference, "taker_coefficient": coefficient,
                    "native_usd": native_usd},
            condition=asdict(condition),
            executables={d: e.as_dict() for d, e in executables.items()},
            decision=asdict(decision),
        )

        direction = decision.direction if decision.trade else args.rehearse_direction
        if not direction:
            return finish(0, stopped="no trade")
        forced = not decision.trade
        if forced:
            if pricing.armed or cex.armed or rails.armed:
                # A cycle the decision refused is carried through only as a
                # dry run, whoever later adds arming to this file.
                print("  refused: a direction the decision rejected is rehearsed only unarmed")
                return finish(1, stopped="forced direction while armed")
            print(f"\n  REHEARSAL ONLY: carrying the refused cycle through as {direction}, unarmed")
        record["forced_direction"] = forced
        priced_leg = executables.get(direction)
        swap_quote = quotes.get(direction)
        if priced_leg is None or swap_quote is None:
            print("  no executable quote in that direction")
            return finish(1, stopped="no quote")

        # -- 3. sizing: the plan, in each venue's integers ----------------------
        buys = direction == Direction.BUY_DEX_SELL_CEX
        token_in, token_out = (quote, base) if buys else (base, quote)
        amount_in_raw = buy_in_raw if buys else sell_in_raw
        # The router is verified against the factory that made the pool; a
        # pool whose factory cannot be read gives it nothing to be checked on.
        try:
            pool_factory = decode_address(await rpc.call(chain, pool.pair_address, "0xc45a0155"))
        except (RpcError, ValueError) as exc:
            problem = f"the pool's factory() could not be read, so its router cannot be verified: {exc}"
            print(f"  plan refused: {problem}")
            return finish(1, stopped="plan refused", problem=problem)
        try:
            plan = SwapPlan(
                chain=chain, dex=dex, kind=identity.kind, token_in=token_in, token_out=token_out,
                amount_in_raw=amount_in_raw, min_out_raw=min_out_raw(swap_quote.amount_out_raw, args.slippage_bps),
                quoted_out_raw=swap_quote.amount_out_raw, recipient=wallet.address,
                fee_bps=identity.fee_bps, stable=identity.stable, pool_factory=pool_factory or identity.factory,
                quote_token=quote, quote_usd=1.0,
            )
            router = await pricing.verified_router(plan)
        except UnsafePlan as exc:
            print(f"  plan refused: {exc}")
            return finish(1, stopped="plan refused", problem=str(exc))
        hedge_side = "sell" if buys else "buy"
        cex_price = book.best_bid if buys else book.best_ask

        # -- 4. preflight, read-only ------------------------------------------
        fees_now = await current_fees(rpc, chain)
        price_wei = int(fees_now.get("maxFeePerGas", fees_now.get("gasPrice", 0)))
        allowance_slot = None
        if simulated:
            balance_slot = await find_balance_slot(rpc, chain, token_in, wallet.address)
            allowance_slot = await find_allowance_slot(rpc, chain, token_in, wallet.address, router)
            if balance_slot is None or allowance_slot is None:
                print("  the token's storage could not be found by probing; simulated funds are impossible")
                return finish(1, stopped="no storage slots")
            funds = merge(
                balance_override(token_in, wallet.address, amount_in_raw, balance_slot),
                native_override(wallet.address, gas_budget_wei(price_wei, True) * SIMULATED_GAS_MONEY),
                allowance_override(token_in, wallet.address, router, 0, allowance_slot),
            )
            view = OverrideRpc(rpc, funds)
        trader = EvmTrader(rpc=view, wallet=wallet, rails=rails, armed=False)
        allowance = await trader.allowance(chain, token_in, router)
        held_in = await trader.balance(chain, token_in)
        held_native = await view.native_balance(chain, wallet.address)
        decimals_in = quote_decimals if buys else base_decimals
        needed_native = gas_budget_wei(price_wei, allowance < amount_in_raw)
        problems = evm_problems(
            token_symbol=quote_symbol if buys else base_symbol, held_raw=held_in, needed_raw=amount_in_raw,
            token_decimals=decimals_in, native_symbol=native, held_native_wei=held_native,
            needed_native_wei=needed_native,
        )
        needs = cex_needs(direction, rules, priced_leg.size, priced_leg.limit, condition.taker_fee)
        kucoin_before: dict[str, Decimal] = {}
        if credentials is not None:
            report = await cex.preflight([symbol], needs)
            problems.extend(report.problems)
            kucoin_before = {f"kucoin {c}": report.balances.get(c, Decimal(0))
                             for c in kucoin_currencies(base_symbol, quote_symbol)}
        print("\n  preflight:")
        print(f"    wallet    {_units(units_from_raw(held_in, decimals_in))} {quote_symbol if buys else base_symbol} "
              f"(spends {_units(units_from_raw(amount_in_raw, decimals_in))}); "
              f"{_units(units_from_raw(held_native, 18))} {native} (budget {_units(units_from_raw(needed_native, 18))})"
              + ("  [simulated]" if simulated else ""))
        print(f"    allowance {allowance} raw to {router} ({'enough' if allowance >= amount_in_raw else 'an approval is needed'})")
        if credentials is not None:
            print(f"    kucoin    {', '.join(f'{k.split()[1]} {_units(v)}' for k, v in kucoin_before.items())}; "
                  f"the hedge needs {', '.join(f'{c} {_units(v)}' for c, v in needs.items())}")
        else:
            print(f"    kucoin    not checked (no key); the hedge would need {', '.join(f'{c} {_units(v)}' for c, v in needs.items())}")
        record["preflight"] = {"problems": problems, "needs": {c: str(v) for c, v in needs.items()},
                               "allowance_raw": str(allowance), "held_in_raw": str(held_in),
                               "held_native_wei": str(held_native)}
        journal.event("preflight", problems=problems, allowance_raw=allowance, held_in_raw=held_in,
                      held_native_wei=held_native, needed_native_wei=needed_native, needs=needs,
                      kucoin_before=kucoin_before, simulated=simulated)
        if problems:
            print("  PREFLIGHT FAILED:")
            for problem in problems:
                print(f"    - {problem}")
            return finish(1, stopped="preflight")
        tokens = {base_symbol: base, quote_symbol: quote}
        decimals = {base_symbol: base_decimals, quote_symbol: quote_decimals}
        before = await _wallet_balances(trader, view, chain, tokens, native, decimals)
        before.update(kucoin_before)

        # -- 5. what would be sent, and the operator's word -------------------
        print("\n  the cycle:")
        print(f"    swap   {_units(units_from_raw(amount_in_raw, decimals_in))} "
              f"{quote_symbol if buys else base_symbol} -> at least "
              f"{_units(units_from_raw(plan.min_out_raw, base_decimals if buys else quote_decimals))} "
              f"{base_symbol if buys else quote_symbol} via {router}, deadline {plan.deadline}")
        print(f"    hedge  {hedge_side} {_units(priced_leg.size)} {base_symbol} on {symbol}, IOC limit "
              f"{_units(priced_leg.limit)} (decided at {cex_price:.8g}, margin {args.margin_bps:.0f} bps)")
        print(f"    caps   ${rails.max_trade_usd:,.2f} a trade, ${rails.max_daily_notional_usd:,.2f} a day, "
              f"{rails.max_open_positions} open, ${rails.max_daily_loss_usd:,.2f} daily loss")
        print(f"    decided P&L {_dollars(priced_leg.pnl_usd)}")
        phrase = confirmation_phrase(route.token_symbol, args.notional)
        asked_at = time.time()
        journal.event("confirm_asked", phrase=phrase, seconds_after_decision=round(asked_at - decided_at, 3))
        confirmed_now = confirmed(phrase, ask(phrase))
        journal.event("confirm_answered", confirmed=confirmed_now, seconds=round(time.time() - asked_at, 3))
        if not confirmed_now:
            print("  not confirmed; nothing was run")
            return finish(1, stopped="not confirmed")
        record["confirmed"] = True
        too_old = staleness(decided_at, time.time())
        if too_old:
            print(f"  {too_old}")
            return finish(1, stopped="decision too old", problem=too_old)

        # -- 5a. an approval the swap needs is mined before the cycle is priced
        # again: the swap's deadline is short (20 s on BSC), and an approval
        # waited for inside it could run it out. Unarmed, the approval is built
        # inside the cycle below and shown, as before.
        if trader.armed and allowance < amount_in_raw:
            approval = await trader.ensure_approval(plan, router)
            journal.event("approval", sent=getattr(approval, "sent", None),
                          succeeded=getattr(approval, "succeeded", None),
                          tx_hash=getattr(approval, "tx_hash", None), reason=getattr(approval, "reason", None))
            if approval is not None and not approval.succeeded:
                print(f"  the approval did not succeed: {approval.reason}; nothing else was run")
                return finish(1, stopped="approval failed", problem=approval.reason)

        # -- 5b. priced again, on the market as it is now ------------------------
        # The plan above was priced before a person read it. Gaps this project
        # measured close in about two seconds, so the book (from the stream) and
        # the pool (a new quote for the same amount) are read again now, the
        # same decision is taken on them, and the swap's minimum and the hedge's
        # limit are set from these prices, not from the ones the person saw.
        streamed = stream.book(symbol)
        if streamed is not None:
            book_now, age_now, source_now = streamed[0], streamed[1], "websocket"
        else:
            book_now, age_now, source_now = await kucoin.fetch_orderbook(symbol, 100), 0.0, "REST snapshot"
        reading_now = await rpc.read_price(chain, pool.pair_address, base, quote)
        swap_quote_now = await quote_exact_in(
            rpc, chain, dex, token_in, token_out, amount_in_raw, decimals_in,
            base_decimals if buys else quote_decimals, 0.0,
            kind=identity.kind, fee_bps=identity.fee_bps, stable=identity.stable, factory=identity.factory,
        )
        if book_now is None or reading_now is None or swap_quote_now is None:
            print("  the market could not be read again at send time; nothing was run")
            return finish(1, stopped="market unreadable at send time")
        snapshot_now = route.pool.repriced(
            price_native=reading_now.price_native, reserve_base=reading_now.reserve_base,
            reserve_quote=reading_now.reserve_quote, observed_at=reading_now.observed_at,
            fee_bps=identity.fee_bps,
        )
        condition_now = taker_condition(replace(route, pool=snapshot_now), snapshot_now.to_pool(), book_now,
                                        config, args.notional, now=time.time())
        limit_now = rules.round_price(
            runner_limits.hedge_limit(book_now.best_bid if buys else book_now.best_ask, hedge_side), hedge_side)
        if buys:
            priced_now = executable(
                direction, dex_quote=units_from_raw(amount_in_raw, quote_decimals),
                dex_base=units_from_raw(swap_quote_now.amount_out_raw, base_decimals),
                rules=rules, book=book_now, limit=limit_now, taker_fee=condition_now.taker_fee,
                gas_usd=route.gas_usd,
            )
        else:
            priced_now = executable(
                direction, dex_quote=units_from_raw(swap_quote_now.amount_out_raw, quote_decimals),
                dex_base=size, rules=rules, book=book_now, limit=limit_now,
                taker_fee=condition_now.taker_fee, gas_usd=route.gas_usd,
            )
        decision_now = decide(condition_now, {direction: priced_now}, config.capital.min_profit_usd)
        print(f"\n  priced again at send time ({source_now} book, {age_now:.2f} s since it changed): "
              f"{'TRADE' if decision_now.trade else 'NO TRADE'} -- {decision_now.reason}")
        record["repriced"] = {
            "book_source": source_now, "book_age_s": round(age_now, 3), "best_bid": book_now.best_bid,
            "best_ask": book_now.best_ask, "reference": condition_now.reference,
            "quoted_out_raw": str(swap_quote_now.amount_out_raw), "executable": priced_now.as_dict(),
            "decision": asdict(decision_now), "seconds_after_decision": round(time.time() - decided_at, 3),
        }
        journal.event("market", phase="send", book_source=source_now, book_age_s=round(age_now, 3),
                      **book_fields(book_now), pool_price_native=reading_now.price_native,
                      pool_reserve_base=reading_now.reserve_base, pool_reserve_quote=reading_now.reserve_quote,
                      pool_observed_at=reading_now.observed_at, quoted_out_raw=swap_quote_now.amount_out_raw,
                      amount_in_raw=amount_in_raw, executable=priced_now.as_dict(), decision=asdict(decision_now),
                      hedge_limit=limit_now, seconds_after_decision=round(time.time() - decided_at, 3))
        refusal = repriced_problem(direction, decision_now, forced)
        if refusal:
            print(f"  {refusal}; nothing was run")
            return finish(1, stopped="refused when priced again", problem=refusal)
        needs_now = cex_needs(direction, rules, priced_now.size, priced_now.limit, condition_now.taker_fee)
        if credentials is not None:
            short = short_of(needs_now, {c: kucoin_before.get(f"kucoin {c}", Decimal(0)) for c in needs_now})
            if short:
                print(f"  the hedge priced again needs more than the account held: {short}; nothing was run")
                return finish(1, stopped="refused when priced again", problem=short)
        # the swap's minimum from the new quote, its deadline from now; the
        # hedge's limit from the book now
        plan = replace(plan, min_out_raw=min_out_raw(swap_quote_now.amount_out_raw, args.slippage_bps),
                       quoted_out_raw=swap_quote_now.amount_out_raw, deadline=0)
        priced_leg = priced_now
        cex_price = book_now.best_bid if buys else book_now.best_ask

        # -- 6. the cycle -------------------------------------------------------
        # What a human needs if this process dies mid-cycle, on disk first:
        # the balances to compare against, the market, and the swap's
        # deadline. live_once.jsonl is written only at the end.
        prices = cycle_prices(tickers, native, quote_symbol)
        started = rails.record("cycle_start", {
            "chain": chain, "symbol": symbol, "direction": direction, "base_token": base,
            "quote_token": quote, "router": router, "amount_in_raw": str(amount_in_raw),
            "quoted_out_raw": str(plan.quoted_out_raw), "deadline": plan.deadline,
            "hedge_side": hedge_side, "hedge_size": str(priced_leg.size),
            "hedge_limit": str(priced_leg.limit), "funds": record["funds"],
            "balances_before": {k: str(v) for k, v in before.items()},
        })
        if started is False:
            print("  the audit log could not record the cycle's start; nothing was run")
            return finish(1, stopped="audit log unwritable")
        runner = CycleRunner(trader=trader, cex=cex, rails=rails, cex_margin_bps=args.margin_bps)
        # the book on every change and the pool twice a second, from now until
        # --observe-seconds after the cycle: what the market did around each step
        tape = Tape(stream, symbol, rpc, chain, pool.pair_address, base, quote)
        tape.start()
        try:
            outcome = await runner.run(
                plan, symbol, direction, cex_price=cex_price,
                prices_usd=prices, notional_usd=args.notional,
            )
            journal.event("cycle_outcome", **outcome.as_dict())
            observe = args.observe_seconds if (outcome.dex is not None and outcome.dex.sent) else min(
                5.0, args.observe_seconds)
            if observe > 0:
                print(f"\n  recording the market for {observe:.0f} s after the cycle (the journal)")
                await asyncio.sleep(observe)
            if outcome.dex is not None and outcome.dex.mined and outcome.dex.block_number:
                # who else traded the pool in the swap's block and the two either side, in order
                await journal.record_neighbours(rpc, chain, pool.pair_address, outcome.dex.block_number,
                                                outcome.dex.tx_hash)
        finally:
            await tape.stop()
            journal.event("tape_done", books=tape.books, pools=tape.pools)
        rehearsed = list(outcome.dex.rehearsed) if outcome.dex is not None else []
        if not trader.armed and rehearsed and rehearsed[-1]["label"] == "approve":
            # The swap waits behind an approval that was not sent. Build it
            # too, with the allowance granted by state override, so the dry
            # run shows both transactions.
            slot = allowance_slot or await find_allowance_slot(rpc, chain, token_in, wallet.address, router)
            if slot is not None:
                granted = OverrideRpc(rpc, merge(getattr(view, "overrides", {}),
                                                 allowance_override(token_in, wallet.address, router,
                                                                    amount_in_raw, slot)))
                behind = EvmTrader(rpc=granted, wallet=wallet, rails=rails, armed=False)
                swap_result = await behind.execute(plan, args.notional)
                rehearsed.extend(swap_result.rehearsed)
                if not swap_result.rehearsed:
                    print(f"  the swap behind the approval was not built: {swap_result.reason}")
        hedge_preview: dict = {}
        if not cex.armed and outcome.dex is not None and not outcome.dex.sent:
            try:
                order = await cex.place_limit_ioc(symbol, hedge_side, priced_leg.size, priced_leg.limit,
                                                  client_id=new_client_oid())
                hedge_preview = {"dry": order.dry, "method": order.request.method,
                                 "endpoint": order.request.endpoint, "body": order.request.body}
            except OrderRejected as exc:
                hedge_preview = {"refused": str(exc)}
        print(f"\n  outcome: {outcome.reason or ('complete' if outcome.complete else 'see the record')}")
        print("  built, estimated and signed, NOT sent:")
        if len({built["nonce"] for built in rehearsed}) < len(rehearsed):
            print("    (both are built at the next free nonce; sent, the swap would take the one after "
                  "the approval's)")
        for built in rehearsed:
            fee = int(built.get("maxFeePerGas", built.get("gasPrice", 0)))
            print(f"    {built['label']:<8} from {built['from']} to {built['to']} nonce {built['nonce']} "
                  f"chain {built['chainId']}")
            print(f"             gas estimate {built['gas_estimate']:,} (limit {built['gas']:,}), max fee "
                  f"{fee / 1e9:.4f} gwei, hash {built['tx_hash']}")
            print(f"             data {built['data'][:74]}... ({len(built['data']) // 2 - 1:,} bytes)")
        if hedge_preview:
            print("  the hedge, built and NOT sent:")
            for key, value in hedge_preview.items():
                print(f"    {key:<8} {value}")

        # -- 7. P&L, reconciliation, the record ---------------------------------
        after = await _wallet_balances(trader, view, chain, tokens, native, decimals)
        if credentials is not None:
            try:
                # The same account the preflight read (trade or trade_hf),
                # so both sides of the reconciliation are one account.
                balances = await cex.balances(report.balance_account)
                after.update({f"kucoin {c}": balances.get(c, Decimal(0))
                              for c in kucoin_currencies(base_symbol, quote_symbol)})
            except (OrderRejected, OrderUncertain) as exc:
                print(f"  KuCoin balances unreadable after the cycle: {exc}")
        expected, unknown = expected_after(
            before, outcome, amount_in_raw=amount_in_raw, buys_base=buys, base_symbol=base_symbol,
            quote_symbol=quote_symbol, native_symbol=native, base_decimals=base_decimals,
            quote_decimals=quote_decimals,
        )
        # Absolute tolerances sized to this cycle -- a raw unit on chain, a
        # size step, a cent -- not 2% of each balance, which passed a whole
        # missing hedge on a large account.
        tolerances = cycle_tolerances(
            base_symbol=base_symbol, quote_symbol=quote_symbol, native_symbol=native,
            base_decimals=base_decimals, quote_decimals=quote_decimals,
            base_increment=rules.base_increment,
            gas_allowance_wei=gas_budget_wei(price_wei, allowance < amount_in_raw),
        )
        alternatives = []
        if not unknown:
            reading = kcs_fee_reading(
                expected, outcome, base_symbol=base_symbol, quote_symbol=quote_symbol,
                cex_price=cex_price, prices_usd=prices, kcs_discount=config.fees.kcs_discount,
            )
            if reading is not None:
                alternatives.append(("the fee paid in KCS at the discount", *reading))
        differences, matched = ([unknown], "") if unknown else reconcile_cycle(
            expected, after, tolerances, alternatives
        )
        journal.event("reconcile", before=before, after=after, expected=expected, differences=differences,
                      matched=matched, pnl_usd=outcome.pnl_usd, complete=outcome.complete,
                      exposed=outcome.exposed, exposure_note=outcome.exposure_note)
        sent = bool(outcome.dex and outcome.dex.sent)
        if differences and sent:
            rails.halt("reconciliation after the cycle: " + "; ".join(differences))
        print(f"\n  realised P&L: {'$%.2f' % outcome.pnl_usd if outcome.pnl_usd is not None else 'none -- nothing was sent'}"
              + (" (booked with note_settled)" if outcome.complete else ""))
        print(f"  reconcile:    {'; '.join(differences) if differences else 'both venues agree with the books'}"
              + (f" ({matched})" if matched and not differences else ""))
        if matched == "the fee paid in KCS at the discount":
            print("                KuCoin took the fee in KCS: the P&L booked the undiscounted fee, "
                  "which overstates the cost by the discount")
        if outcome.exposed:
            print(f"  EXPOSED: {outcome.exposure_note}\n  next: python -m scripts.live_status --live-dir {live_dir}")
        return finish(
            1 if outcome.exposed else 0,
            plan={"router": router, "token_in": token_in, "token_out": token_out,
                  "amount_in_raw": str(amount_in_raw), "min_out_raw": str(plan.min_out_raw),
                  "quoted_out_raw": str(plan.quoted_out_raw), "deadline": plan.deadline,
                  "hedge_side": hedge_side, "hedge_size": str(priced_leg.size),
                  "hedge_limit": str(priced_leg.limit), "cex_price": cex_price},
            outcome=outcome.as_dict(), rehearsed=rehearsed, hedge_preview=hedge_preview,
            balances_before={k: str(v) for k, v in before.items()},
            balances_after={k: str(v) for k, v in after.items()},
            reconcile=differences, reconciled_as=matched, pnl_usd=outcome.pnl_usd,
        )


if __name__ == "__main__":
    from arbsim.live import envfile

    envfile.load_for_script(sys.argv[1:])
    if sys.platform == "win32":
        # the selector loop, as every dry run used: the proactor loop prints a
        # harmless "Event loop is closed" traceback at exit on Python 3.10
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
