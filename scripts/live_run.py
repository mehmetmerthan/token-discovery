"""Run one route live: set up, confirm once, then trade within the rails until a stop.

    python -m scripts.live_run --token WOD --pool 0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4 --notional 10
    python -m scripts.live_run --token WOD --pool 0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4 --notional 10 --arm

Without ``--arm`` it is a dry run: the same loop decides on the live market,
builds and signs every transaction and order it would send, and sends none.
With ``--arm`` it trades, once all of this holds (``arbsim.live.runner.arming_gate``):

* the wallet's key and the KuCoin key are set (``--env-file``, default
  ``C:\\Users\\<you>\\arbsim-keys\\.env``, or the environment);
* KuCoin's preflight finds nothing wrong: no permission beyond General, Spot,
  Transfer and FlexTransfers, a Classic account on the global site, the clock
  in step -- read twice,
  by the probe and by the trader that will place the orders;
* the chain has a private send route; the audit log is readable and shows
  nothing open; the rails' books show no open position; today's loss is
  under the limit; nothing is halted;
* the operator types the phrase it shows, once, at the terminal (with a
  one-time code, so a script cannot type it blind).

Setup, before the phrase: the route (about a minute of discovery), the book
stream, the pool, the balances on both venues, the token KuCoin must hold to
hedge a buy on chain -- bought there from the account's USDT when the two
venues together hold less than one cycle's worth (``--no-inventory-buy`` to
skip) -- and the router approvals, ten cycles' worth.  All of it is printed
before the phrase is asked for, and the loop is built before anything is
bought, so a bad option stops the session before it spends anything.

Then every second: the book (websocket) and the pool (one chain read), the
engine's condition, and when it points a way, that direction priced from the
pool's quoter and the book inside the hedge's limit; a book that has not
changed for 3 s is read again over REST first.  A decision to trade that both
venues can fund runs one cycle (``CycleRunner``: swap, then the hedge),
reconciles both venues, and waits ``--cooldown`` seconds.

Stops: ``--max-cycles``, ``--hours``, the daily loss limit
(``--max-daily-loss``), any halt of the rails (an exposure, a failed
reconciliation, the ``KILL`` file in ``--live-dir``), the market closing to
trading, or Ctrl+C, which finishes the step it is on.  A second Ctrl+C stops
at once, except while a cycle is in flight: a swap that has settled is always
hedged first (the ``KILL`` file does not stop that hedge either).  Everything
is written to a journal (``python -m scripts.live_report``) and one line per
cycle to ``<live-dir>/live_run.jsonl``.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import secrets
import signal
import sys
import tempfile
import time
from contextlib import AsyncExitStack
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp  # noqa: E402

from arbsim.config import Config  # noqa: E402
from arbsim.core.models import Strategy  # noqa: E402
from arbsim.discovery.discover import DiscoveryPipeline  # noqa: E402
from arbsim.exchanges.dexscreener import DexScreenerClient  # noqa: E402
from arbsim.exchanges.evm_rpc import PUBLIC_ENDPOINTS, RpcError, decode_address  # noqa: E402
from arbsim.exchanges.http import DiskCache, HttpClient  # noqa: E402
from arbsim.exchanges.kucoin import KuCoinClient, fees_from_ticker  # noqa: E402
from arbsim.live import envfile, journal  # noqa: E402
from arbsim.live import wallet as wallet_module  # noqa: E402
from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, load_kucoin  # noqa: E402
from arbsim.live.cycle import MAX_CEX_MARGIN_BPS, NATIVE_SYMBOL, CycleRunner, Direction, matched_size  # noqa: E402
from arbsim.live.dex_quote import quote_exact_in  # noqa: E402
from arbsim.live.evm_trade import CHAIN_IDS, EvmTrader, PrivateSendRpc, SwapPlan, UnsafePlan, current_fees  # noqa: E402
from arbsim.live.journal import Tape  # noqa: E402
from arbsim.live.kucoin_trade import (  # noqa: E402
    FUNDING,
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
    format_decimal,
    new_client_oid,
)
from arbsim.live.once import (  # noqa: E402
    append_record,
    confirmation_phrase,
    confirmed,
    cycle_prices,
    kucoin_currencies,
    min_out_raw,
    quote_raw_for_usd,
    raw_from_units,
    sale_size,
    taker_condition,
    units_from_raw,
)
from arbsim.live.override import (  # noqa: E402
    OverrideRpc,
    allowance_override,
    balance_override,
    find_allowance_slot,
    find_balance_slot,
    merge,
    native_override,
)
from arbsim.live.runner import (  # noqa: E402
    LOG_NAME,
    LiveLoop,
    RouteSetup,
    Settings,
    arming_gate,
    inventory_plan,
    portfolio_lines,
)
from arbsim.live.safety import LimitBreached, LiveDirectoryBusy, LiveLock, SafetyRails, TradingHalted  # noqa: E402
from arbsim.live.status import audit_blockers, read_jsonl  # noqa: E402
from arbsim.live.ws_book import KuCoinBookStream  # noqa: E402

logger = logging.getLogger("live_run")

REHEARSAL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
REHEARSAL_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
"""Hardhat's published account #0, for a dry run with no wallet key: it holds
nothing, and its balances are written in by state override."""

PLACEHOLDER_CREDENTIALS = KuCoinCredentials(
    key="dry-run-no-key", secret="dry-run-no-secret", passphrase="dry-run-no-passphrase"
)

SEND_ENDPOINTS: dict[str, tuple[str, ...]] = {
    "bsc": ("https://bsc.blockrazor.xyz/fullprivacy",),
    "ethereum": ("https://rpc.flashbots.net/fast",),
    "base": (PrivateSendRpc.PUBLIC_SEND,),
    "arbitrum": (PrivateSendRpc.PUBLIC_SEND,),
    "optimism": (PrivateSendRpc.PUBLIC_SEND,),
}
"""As ``live_once``: BSC and Ethereum swaps go only to a private relay.  There is
no option to change them here: a public node named by mistake would expose every
swap to sandwiching (review, 2026-09-29)."""

RAILS_TRADE_CAP_USD = 50.0
"""The rails' own per-trade ceiling; ``--notional`` may not exceed it."""

RAILS_LOSS_CAP_USD = 25.0
"""The rails' own daily-loss ceiling; ``--max-daily-loss`` may only lower it."""

APPROVAL_CYCLES = 10
"""Each router approval covers this many cycles' input, so the loop does not
approve before every swap; it is topped up when fewer than two cycles remain."""

TICKERS_EVERY_S = 300.0
RULES_EVERY_S = 300.0
BALANCE_READ_ATTEMPTS = 4
STREAM_WAIT_S = 10.0
WALLET_LOCKS = Path(tempfile.gettempdir()) / "arbsim-wallet-locks"
"""One armed session per wallet, whatever its --live-dir: two would share the
wallet's nonces and KuCoin's balances, each with its own loss limit."""


def ask_at_terminal(phrase: str) -> str | None:
    """The operator's typed answer, or ``None`` when nobody is at a terminal."""
    if not sys.stdin.isatty():
        print("  refused: the confirmation must be typed at a terminal, not piped")
        return None
    try:
        return input(f'\n  Type "{phrase}" to start trading with real money, anything else to stop: ')
    except EOFError:
        return None


def _units(value: Decimal) -> str:
    return format_decimal(value)


class Venues:
    """Every read ``LiveLoop`` makes, against the real chain and exchange."""

    def __init__(self, *, setup: RouteSetup, stream, rpc, reader: EvmTrader, cex: KuCoinTrader,
                 kucoin: KuCoinClient, wallet_address: str, kucoin_reads: bool, balance_account: str,
                 tickers: dict) -> None:
        self.setup, self.stream, self.rpc, self.reader, self.cex = setup, stream, rpc, reader, cex
        self.kucoin, self.wallet_address = kucoin, wallet_address
        self.kucoin_reads, self.balance_account = kucoin_reads, balance_account
        self.tickers, self._tickers_at = tickers, time.time()
        self.min_block = 0

    def book(self):
        return self.stream.book(self.setup.symbol)

    async def rest_book(self):
        book = await self.kucoin.fetch_orderbook(self.setup.symbol, 100)
        return (book, 0.0, "REST") if book is not None and book.is_valid else None

    async def pool(self):
        s = self.setup
        return await self.rpc.read_price(s.chain, s.pool, s.base, s.quote)

    async def quote(self, direction: str, amount_in_raw: int) -> int | None:
        s = self.setup
        token_in, token_out, d_in, d_out, _, _ = s.sides(direction)
        quoted = await quote_exact_in(self.rpc, s.chain, s.dex, token_in, token_out, amount_in_raw, d_in, d_out,
                                      0.0, kind=s.kind, fee_bps=s.fee_bps, stable=s.stable, factory=s.factory)
        return quoted.amount_out_raw if quoted is not None else None

    def note_block(self, block: int) -> None:
        """A swap of ours was mined in ``block``: no balance is read older than it."""
        self.min_block = max(self.min_block, int(block or 0))

    async def balances(self) -> dict[str, Decimal]:
        """Both venues' balances.  The wallet's three are read at one block,
        never older than the last block a swap of ours was mined in: public
        endpoints sit behind load balancers whose nodes lag one another, and
        three "latest" reads once mixed two heights -- the token after the
        swap, the dollars and the gas coin before it (2026-10-01).  A node
        that does not have the block yet is asked again."""
        s = self.setup
        last: Exception | None = None
        for attempt in range(BALANCE_READ_ATTEMPTS):
            if attempt:
                await asyncio.sleep(0.5)
            try:
                tag = hex(max(await self.rpc.block_number(s.chain), self.min_block))
                held = {
                    f"wallet {s.base_symbol}": units_from_raw(
                        await self.reader.balance(s.chain, s.base, tag), s.base_decimals),
                    f"wallet {s.quote_symbol}": units_from_raw(
                        await self.reader.balance(s.chain, s.quote, tag), s.quote_decimals),
                    f"wallet {s.native}": units_from_raw(
                        await self.reader.rpc.native_balance(s.chain, self.wallet_address, tag), 18),
                }
                break
            except RpcError as exc:
                last = exc
        else:
            raise last or RpcError("the wallet's balances could not be read")
        if self.kucoin_reads:
            got = await self.cex.balances(self.balance_account)
            for currency in kucoin_currencies(s.base_symbol, s.quote_symbol):
                held[f"kucoin {currency}"] = got.get(currency, Decimal(0))
            # KCS pays the discounted fee from the Trading or the Funding
            # account (KuCoin's help page says both): the two together
            funding = await self.cex.balances(FUNDING)
            held["kucoin KCS"] = held.get("kucoin KCS", Decimal(0)) + funding.get("KCS", Decimal(0))
        return held

    def prices(self) -> dict[str, float]:
        return cycle_prices(self.tickers, self.setup.native, self.setup.quote_symbol)

    async def gas_price(self) -> int:
        if time.time() - self._tickers_at >= TICKERS_EVERY_S:
            try:
                self.tickers, self._tickers_at = await self.kucoin.fetch_tickers(), time.time()
                # the market's fee class, read again with them: checked once, it can change mid-run
                self.setup.route.adopt_cex_fees(fees_from_ticker(self.tickers.get(self.setup.symbol) or {}), None)
            except Exception as exc:  # noqa: BLE001 - the old prices serve until the next read
                logger.warning("tickers not refreshed: %s", exc)
        fees = await current_fees(self.rpc, self.setup.chain)
        return int(fees.get("maxFeePerGas", fees.get("gasPrice", 0)))

    async def market_problem(self) -> str:
        """The market's rules, read again (at most five minutes old): a
        market closed to trading is found here, not by a refused hedge after
        its swap has settled."""
        try:
            rules = await self.cex.symbol_rules(self.setup.symbol, max_age=RULES_EVERY_S)
        except (OrderRejected, OrderUncertain) as exc:
            logger.warning("rules not read again: %s", exc)
            return ""
        self.setup.rules = rules
        return "" if rules.enable_trading else f"{self.setup.symbol} is not open for trading"

    def tape(self) -> Tape:
        s = self.setup
        return Tape(self.stream, s.symbol, self.rpc, s.chain, s.pool, s.base, s.quote)

    async def neighbours(self, block: int, tx_hash: str) -> None:
        await journal.record_neighbours(self.rpc, self.setup.chain, self.setup.pool, block, tx_hash)

    async def hedge_preview(self, opp) -> dict:
        if self.cex.armed:
            return {"skipped": "armed: a preview would be a real order"}
        side = "sell" if opp.direction == Direction.BUY_DEX_SELL_CEX else "buy"
        try:
            order = await self.cex.place_limit_ioc(self.setup.symbol, side, opp.priced.size, opp.limit,
                                                   client_id=new_client_oid())
        except OrderRejected as exc:
            return {"refused": str(exc)}
        return {"dry": order.dry, "method": order.request.method, "endpoint": order.request.endpoint,
                "body": order.request.body}


def _plan(setup: RouteSetup, direction: str, amount_in_raw: int, quoted_out_raw: int, recipient: str,
          slippage_bps: int) -> SwapPlan:
    token_in, token_out, _, _, _, _ = setup.sides(direction)
    return SwapPlan(
        chain=setup.chain, dex=setup.dex, kind=setup.kind, token_in=token_in, token_out=token_out,
        amount_in_raw=amount_in_raw, min_out_raw=min_out_raw(quoted_out_raw, slippage_bps),
        quoted_out_raw=quoted_out_raw, recipient=recipient, fee_bps=setup.fee_bps, stable=setup.stable,
        pool_factory=setup.pool_factory or setup.factory, quote_token=setup.quote, quote_usd=1.0,
    )


def _install_stop(loop: LiveLoop) -> Callable:
    """Ctrl+C asks the loop to stop after its current step.  A second press
    stops at once, except while a cycle is in flight: stopping then could leave
    a settled swap unhedged, so the cycle finishes first."""
    previous = signal.getsignal(signal.SIGINT)

    def handler(signum, frame):
        if loop.stop_requested and not loop.in_flight:
            signal.signal(signal.SIGINT, previous)
            raise KeyboardInterrupt
        if loop.stop_requested:
            print("\n  a cycle is in flight: it stops as soon as its hedge is done, so the swap is not left unhedged")
            return
        loop.stop_requested = True
        print("\n  Ctrl+C: stopping after the current step (press again to stop at once, "
              "except while a cycle is in flight)")

    signal.signal(signal.SIGINT, handler)
    return previous


async def main(argv: list[str] | None = None, *, ask: Callable[[str], str | None] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="live_run", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--token", type=str, required=True)
    parser.add_argument("--pool", type=str, required=True, help="the pool to trade")
    parser.add_argument("--notional", type=float, required=True, help="dollars per cycle")
    parser.add_argument("--arm", action="store_true",
                        help="trade with real money, after the checks and one typed confirmation")
    parser.add_argument("--max-cycles", type=int, default=5)
    parser.add_argument("--hours", type=float, default=4.0)
    parser.add_argument("--max-daily-loss", type=float, default=5.0,
                        help=f"halt when the day's realised loss reaches this (at most ${RAILS_LOSS_CAP_USD:.0f})")
    parser.add_argument("--min-profit", type=float, default=0.01,
                        help="the least a cycle must make after fees and gas, in dollars (default $0.01; the "
                             "engine's $0.10 is sized for large trades and made a $10 cycle need about 137 bps)")
    parser.add_argument("--slippage-bps", type=int, default=50, help="the swap's minimum output, 1-100 bps")
    parser.add_argument("--margin-bps", type=float, default=25.0,
                        help=f"how far past the decided price the hedge may fill, 0-{MAX_CEX_MARGIN_BPS:.0f} bps")
    parser.add_argument("--cooldown", type=float, default=10.0, help="seconds to wait after a cycle")
    parser.add_argument("--observe-seconds", type=float, default=20.0,
                        help="how long the journal keeps recording the market after a sent cycle")
    parser.add_argument("--no-inventory-buy", action="store_true",
                        help="do not buy the token KuCoin must hold to hedge a buy on chain")
    parser.add_argument("--kcs-discount", action="store_true",
                        help="price KuCoin's fee with the KCS discount (only with 'Pay fees with KCS' on)")
    parser.add_argument("--live-dir", type=str, default="runs/live")
    parser.add_argument("--rehearse-direction", choices=(Direction.BUY_DEX_SELL_CEX, Direction.BUY_CEX_SELL_DEX),
                        default="", help="dry runs only: carry a cycle through in this direction whatever the decision")
    parser.add_argument("--env-file", type=str, default="",
                        help=f"the key file, read when run from the command line (default {envfile.DEFAULT_ENV_FILE})")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s")
    for handler in logging.getLogger().handlers:
        handler.setLevel(logging.ERROR)
    if args.arm and ask is not None:
        # An armed session is confirmed by a person at the terminal; a caller
        # handing in its own answer would be a script confirming itself.
        print("  refused: an armed session is confirmed at the terminal only")
        return 1
    ask = ask or ask_at_terminal

    # Every option is checked before anything is read, bought or approved.
    problems = []
    if not 0 < args.notional <= RAILS_TRADE_CAP_USD:
        problems.append(f"--notional must be above $0 and at most ${RAILS_TRADE_CAP_USD:.0f} (the rails' cap)")
    if not 0 < args.max_daily_loss <= RAILS_LOSS_CAP_USD:
        problems.append(f"--max-daily-loss must be above $0 and at most ${RAILS_LOSS_CAP_USD:.0f}")
    if args.max_cycles < 1 or args.hours <= 0:
        problems.append("--max-cycles must be at least 1 and --hours above 0")
    if not 0 < args.slippage_bps <= 100:
        problems.append("--slippage-bps must be 1-100")
    if not 0 <= args.margin_bps <= MAX_CEX_MARGIN_BPS:
        problems.append(f"--margin-bps must be 0-{MAX_CEX_MARGIN_BPS:.0f}")
    if args.cooldown < 0 or args.observe_seconds < 0:
        problems.append("--cooldown and --observe-seconds cannot be negative")
    if not 0 <= args.min_profit <= args.notional:
        problems.append("--min-profit must be between $0 and the notional")
    if problems:
        for problem in problems:
            print(f"  {problem}")
        return 1

    live_dir = Path(args.live_dir)
    lock = LiveLock(live_dir)
    try:
        lock.acquire()
    except LiveDirectoryBusy as exc:
        print(f"  refused: {exc}")
        return 1
    journal_path = journal.open_journal(live_dir / "journal", f"{args.token.upper()}_run")
    print(f"  journal   {journal_path}")
    try:
        async with AsyncExitStack() as held:
            return await _session(args, ask, live_dir, held)
    finally:
        journal.close_journal()
        lock.release()


async def _session(args: argparse.Namespace, ask: Callable[[str], str | None], live_dir: Path,
                   held: AsyncExitStack) -> int:
    token = args.token.upper()
    log_path = live_dir / LOG_NAME
    record: dict = {"t": round(time.time(), 3), "event": "session", "token": token, "pool": args.pool,
                    "notional_usd": args.notional}

    def finish(status: int, **fields) -> int:
        record.update(fields)
        record["status"] = status
        append_record(log_path, record)
        journal.event("run_end", status=status, **fields)
        return status

    probe_rails = SafetyRails(live_dir, armed=False)
    journal.event("run_start", token=token, pool=args.pool, notional_usd=args.notional, wants_arm=args.arm,
                  max_cycles=args.max_cycles, hours=args.hours, max_daily_loss=args.max_daily_loss,
                  slippage_bps=args.slippage_bps, margin_bps=args.margin_bps, kcs_discount=args.kcs_discount,
                  min_profit=args.min_profit,
                  rehearse_direction=args.rehearse_direction, code=journal.code_version())
    halted, why = probe_rails.is_halted()
    audit = read_jsonl(probe_rails.audit_path)
    blockers = audit_blockers(audit)
    unreadable = sum(1 for line in audit if line.get("event") == "unreadable")
    probe_rails.exposure.roll_if_new_day(time.time())
    open_positions = probe_rails.exposure.open_positions
    loss_today = max(0.0, -probe_rails.exposure.realised_pnl_usd)

    try:
        loaded = wallet_module.load()
    except wallet_module.MalformedKey as exc:
        print(f"  {exc}")
        return finish(1, stopped="malformed wallet key")
    if loaded is not None and not loaded.can_sign:
        print("  ARBSIM_EVM_ADDRESS is set without ARBSIM_EVM_PRIVATE_KEY: this wallet cannot be traded")
        return finish(1, stopped="watch-only wallet")
    simulated = loaded is None
    wallet = loaded or wallet_module.Wallet(address=REHEARSAL_ADDRESS, _private_key=REHEARSAL_KEY)
    if args.arm and not simulated:
        wallet_lock = LiveLock(WALLET_LOCKS / wallet.address.lower())
        try:
            wallet_lock.acquire()
        except LiveDirectoryBusy as exc:
            print(f"  refused: another armed session holds this wallet ({exc})")
            return finish(1, stopped="wallet busy")
        held.callback(wallet_lock.release)
    try:
        credentials = load_kucoin()
    except MissingCredentials as exc:
        print(f"  {exc}")
        return finish(1, stopped="KuCoin credentials incomplete")

    config = Config()
    config.filters.allowed_chains = tuple(PUBLIC_ENDPOINTS)
    config.fees.holds_kcs = bool(args.kcs_discount)
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)

    kucoin_http = await held.enter_async_context(
        HttpClient(rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache))
    dex_http = await held.enter_async_context(
        HttpClient(rate_per_second=config.runtime.dexscreener_rate_limit_per_second))
    rpc = await held.enter_async_context(
        PrivateSendRpc(timeout_seconds=config.rpc.timeout_seconds, send_endpoints=dict(SEND_ENDPOINTS)))
    session = await held.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15.0)))
    kucoin = KuCoinClient(kucoin_http)
    print(f"  finding the route for {token} (about a minute)...")
    discovery = await DiscoveryPipeline(
        kucoin, DexScreenerClient(dex_http, config.fees.dex_fee_overrides, config.filters.concentration_factor),
        config,
    ).run()
    candidates = [r for r in discovery.routes if r.token_symbol == token and r.strategy is Strategy.TWO_POINT
                  and r.pool.pair_address.lower() == args.pool.lower()]
    if not candidates:
        print(f"  no two-point route for {token} on pool {args.pool} today")
        return finish(1, stopped="no route")
    route = candidates[0]
    pool = route.pool
    chain, dex, symbol = pool.chain_id, pool.dex_id, route.cex_symbol
    base, quote = pool.base_address, pool.quote_address
    base_symbol, quote_symbol = symbol.split("-")
    native = NATIVE_SYMBOL.get(chain.lower(), "")
    try:
        send_route = rpc.send_route(chain)
    except UnsafePlan as exc:
        print(f"  {exc}")
        return finish(1, stopped="no send route")
    private_route = send_route != (PrivateSendRpc.PUBLIC_SEND,)

    stream = await held.enter_async_context(KuCoinBookStream(session, [symbol]))
    identity = await rpc.identity(chain, pool.pair_address)
    tickers = await kucoin.fetch_tickers()
    streamed = await stream.wait_for(symbol, STREAM_WAIT_S)
    reading = await rpc.read_price(chain, pool.pair_address, base, quote)
    if identity is None or streamed is None or reading is None or not native:
        print("  the pool, the book stream or the chain could not be read")
        return finish(1, stopped="market unreadable")
    book = streamed[0]
    route.adopt_cex_fees(fees_from_ticker(tickers.get(symbol) or {}), None)
    probe_cex = KuCoinTrader(session, credentials or PLACEHOLDER_CREDENTIALS, armed=False)
    try:
        rules = await probe_cex.symbol_rules(symbol)
        pool_factory = decode_address(await rpc.call(chain, pool.pair_address, "0xc45a0155"))
    except (OrderRejected, OrderUncertain, RpcError, ValueError) as exc:
        print(f"  the market's rules or the pool's factory could not be read: {exc}")
        return finish(1, stopped="rules or factory unreadable")
    pricing = EvmTrader(rpc=rpc, wallet=wallet, armed=False)
    setup = RouteSetup(
        route=route, symbol=symbol, chain=chain, dex=dex, pool=pool.pair_address, base=base, quote=quote,
        base_symbol=base_symbol, quote_symbol=quote_symbol, native=native, kind=identity.kind,
        fee_bps=identity.fee_bps, stable=identity.stable, factory=identity.factory, pool_factory=pool_factory,
        base_decimals=await pricing.decimals(chain, base), quote_decimals=await pricing.decimals(chain, quote),
        rules=rules,
    )
    snapshot = route.pool.repriced(price_native=reading.price_native, reserve_base=reading.reserve_base,
                                   reserve_quote=reading.reserve_quote, observed_at=reading.observed_at,
                                   fee_bps=identity.fee_bps)
    condition = taker_condition(replace(route, pool=snapshot), snapshot.to_pool(), book, config, args.notional,
                                now=time.time())
    reference = condition.reference or snapshot.price_usd

    # One quote each way: the router is verified on it, and the approvals are sized from it.
    buy_in = quote_raw_for_usd(args.notional, 1.0, setup.quote_decimals)
    sell_in = raw_from_units(sale_size(args.notional, reference, rules), setup.base_decimals)
    nominal = {}
    for direction, amount in ((Direction.BUY_DEX_SELL_CEX, buy_in), (Direction.BUY_CEX_SELL_DEX, sell_in)):
        token_in, token_out, d_in, d_out, _, _ = setup.sides(direction)
        quoted = await quote_exact_in(rpc, chain, dex, token_in, token_out, amount, d_in, d_out, 0.0,
                                      kind=identity.kind, fee_bps=identity.fee_bps, stable=identity.stable,
                                      factory=identity.factory)
        if quoted is None or not quoted.amount_out_raw:
            print(f"  the pool's quoter gave nothing for {direction}")
            return finish(1, stopped="no quote")
        nominal[direction] = _plan(setup, direction, amount, quoted.amount_out_raw, wallet.address,
                                   args.slippage_bps)
    try:
        router = await pricing.verified_router(nominal[Direction.BUY_DEX_SELL_CEX])
    except UnsafePlan as exc:
        print(f"  plan refused: {exc}")
        return finish(1, stopped="router not verified")

    # Simulated funds for a dry run without a wallet key: both tokens, the
    # allowances and gas money written in by state override.
    view = rpc
    if simulated:
        overrides = []
        for token_address, amount in ((quote, buy_in * 10), (base, sell_in * 10)):
            balance_slot = await find_balance_slot(rpc, chain, token_address, wallet.address)
            allowance_slot = await find_allowance_slot(rpc, chain, token_address, wallet.address, router)
            if balance_slot is None or allowance_slot is None:
                print("  the tokens' storage could not be found; a dry run without a wallet key is impossible")
                return finish(1, stopped="no storage slots")
            overrides.append(balance_override(token_address, wallet.address, amount, balance_slot))
            overrides.append(allowance_override(token_address, wallet.address, router, amount, allowance_slot))
        overrides.append(native_override(wallet.address, 10**18))
        view = OverrideRpc(rpc, merge(*overrides))
    reader = EvmTrader(rpc=view, wallet=wallet, armed=False)

    # KuCoin: the key's preflight and the balances, read-only.
    report = None
    balance_account = ""
    if credentials is not None:
        report = await probe_cex.preflight([symbol])
        balance_account = report.balance_account
    balances = await Venues(
        setup=setup, stream=stream, rpc=rpc, reader=reader, cex=probe_cex, kucoin=kucoin,
        wallet_address=wallet.address, kucoin_reads=credentials is not None and bool(balance_account),
        balance_account=balance_account, tickers=tickers,
    ).balances()
    stock = None
    if credentials is not None and not args.no_inventory_buy:
        stock = inventory_plan(setup, Settings(notional=args.notional, margin_bps=args.margin_bps), balances,
                               reference, book.best_ask, condition.taker_fee)
    approvals = {}
    for direction, plan in nominal.items():
        allowance = await reader.allowance(chain, plan.token_in, router)
        if allowance < plan.amount_in_raw * 2:
            # topped up to ten cycles' input exactly (ensure_approval approves
            # when the allowance is short of the plan it is given)
            approvals[direction] = replace(plan, amount_in_raw=plan.amount_in_raw * APPROVAL_CYCLES,
                                           quoted_out_raw=plan.quoted_out_raw * APPROVAL_CYCLES,
                                           min_out_raw=plan.min_out_raw * APPROVAL_CYCLES)

    # -- what the session will do, before anyone confirms it --------------------
    cap = min(RAILS_TRADE_CAP_USD, round(args.notional * 1.10, 2))
    print("=" * 92)
    print(f"LIVE RUN -- {token} on {chain}/{dex} against KuCoin {symbol}")
    print("=" * 92)
    print(f"  pool      {pool.pair_address} ({identity.kind}, fee {identity.fee_bps} bps)")
    print(f"  wallet    {wallet.address}" + ("  [no key: simulated funds, dry run only]" if simulated else ""))
    print(f"  kucoin    {'key set' if credentials else 'no key: balances not read, hedge built with a placeholder'}"
          + (f", balances in '{balance_account}'" if balance_account else ""))
    print(f"  send      {'privately via ' + ', '.join(send_route) if private_route else 'public'}")
    needs = max(condition.spread_bps, condition.breakeven_bps + 1e4 * args.min_profit / args.notional)
    print(f"  market    bid {book.best_bid:.8g} / ask {book.best_ask:.8g}, pool {reference:.8g}; a cycle needs "
          f"a {needs:.1f} bps gap (break-even {condition.breakeven_bps:.1f}, margin "
          f"{condition.spread_bps - condition.breakeven_bps:.0f} bps, at least ${args.min_profit:.2f} a cycle), "
          f"fee {condition.taker_fee * 1e4:.1f} bps")
    print("  balances  " + ", ".join(f"{k} {_units(v)}" for k, v in balances.items()))
    if stock is not None:
        print(f"  position  {_units(stock.position)} {base_symbol} on both venues (about "
              f"${float(stock.position) * reference:,.2f}); its price moves are yours, and the loss limit "
              "counts only realised P&L")
        if stock.buy_size > 0:
            print(f"  inventory a cycle that buys on chain sells {_units(stock.needed)} {base_symbol} on KuCoin. " + (
                f"NOT BOUGHT: {stock.problem}" if stock.problem else
                f"Will buy {_units(stock.buy_size)} {base_symbol} there, IOC limit {_units(stock.limit)}, "
                f"at most {_units(stock.cost)} {quote_symbol}"))
        elif stock.note:
            print(f"  inventory {stock.note}")
        else:
            print(f"  inventory KuCoin holds {_units(stock.held)} {base_symbol}, enough to hedge a buy on chain")
    for direction, plan in approvals.items():
        symbol_in, decimals_in = setup.sides(direction)[4], setup.sides(direction)[2]
        print(f"  approval  the router {router} for {_units(units_from_raw(plan.amount_in_raw, decimals_in))} "
              f"{symbol_in} ({APPROVAL_CYCLES} cycles' worth)")
    print(f"  caps      ${args.notional:,.2f} a cycle (rails ${cap:,.2f}), stop after {args.max_cycles} cycles or "
          f"{args.hours:g} h, halt at a ${args.max_daily_loss:,.2f} realised loss today "
          f"(${loss_today:,.2f} so far)")
    print(f"  stop      Ctrl+C (after the current step), or create {live_dir / 'KILL'}")
    if halted or blockers:
        print(f"  BLOCKED   {why if halted else '; '.join(blockers)}")

    # -- arming: asked for, checked, confirmed once ------------------------------
    preflight_problems = list(report.problems) if report is not None else []
    would_arm, precheck = arming_gate(
        wanted=args.arm, wallet_can_sign=wallet.can_sign, simulated_funds=simulated,
        kucoin_key=credentials is not None, preflight_problems=preflight_problems,
        force_direction=args.rehearse_direction, private_send_route=private_route, blockers=blockers,
        halted=why if halted else "", open_positions=open_positions, unreadable_audit_lines=unreadable,
        loss_today_usd=loss_today, max_daily_loss_usd=args.max_daily_loss, confirmed=True,
    )
    if args.arm and not would_arm:
        print("\n  NOT ARMED -- these must be fixed first:")
        for problem in precheck:
            print(f"    - {problem}")
        return finish(1, stopped="arming refused", problems=precheck)
    answered = False
    if args.arm:
        phrase = f"LIVE {confirmation_phrase(token, args.notional)} {secrets.randbelow(10_000):04d}"
        # Asked in a thread: input() on the event loop froze the book stream
        # for as long as the phrase took to type, and it dropped after 30 s
        # (live session, 2026-09-30).
        answered = confirmed(phrase, await asyncio.to_thread(ask, phrase))
    armed, problems = arming_gate(
        wanted=args.arm, wallet_can_sign=wallet.can_sign, simulated_funds=simulated,
        kucoin_key=credentials is not None, preflight_problems=preflight_problems,
        force_direction=args.rehearse_direction, private_send_route=private_route, blockers=blockers,
        halted=why if halted else "", open_positions=open_positions, unreadable_audit_lines=unreadable,
        loss_today_usd=loss_today, max_daily_loss_usd=args.max_daily_loss, confirmed=answered,
    )
    journal.event("arming", wanted=args.arm, is_armed=armed, problems=problems)
    if args.arm and not armed:
        print("  not confirmed; nothing was sent")
        return finish(1, stopped="not confirmed")
    print(f"\n  {'ARMED: trading with real money' if armed else 'DRY RUN: nothing will be sent'}\n")

    rails = SafetyRails(live_dir, armed=armed, max_trade_usd=cap, max_daily_loss_usd=args.max_daily_loss)
    cex = KuCoinTrader(session, credentials or PLACEHOLDER_CREDENTIALS, armed=armed, rails=rails)
    if credentials is not None:
        second = await cex.preflight([symbol])
        if armed and second.problems:
            # the trader that will place the orders read the key and the
            # account again, and found something the probe did not
            print("  the KuCoin preflight, read again, now fails: " + "; ".join(second.problems))
            return finish(1, stopped="preflight failed on the second read", problems=list(second.problems))
    trader = EvmTrader(rpc=view, wallet=wallet, rails=rails, armed=armed)
    # What each trader remembers, read now, so the first cycle is not the
    # slow one: the market's rules, the tokens' decimals, the router's
    # proof, and the private relay's chain.
    try:
        await cex.symbol_rules(symbol)
        await trader.decimals(chain, base)
        await trader.decimals(chain, quote)
        await trader.verified_router(nominal[Direction.BUY_DEX_SELL_CEX])
        await rpc.check_send_route(chain, CHAIN_IDS.get(chain.lower()))
    except (UnsafePlan, OrderRejected, OrderUncertain, RpcError) as exc:
        print(f"  setup refused: {exc}")
        return finish(1, stopped="setup refused", problem=str(exc))
    venues = Venues(setup=setup, stream=stream, rpc=rpc, reader=trader, cex=cex, kucoin=kucoin,
                    wallet_address=wallet.address, kucoin_reads=credentials is not None and bool(balance_account),
                    balance_account=balance_account, tickers=tickers)
    # The loop is built before anything is bought or approved: an option it
    # refuses stops the session before it has spent anything.
    settings = Settings(
        notional=args.notional, slippage_bps=args.slippage_bps, margin_bps=args.margin_bps,
        min_profit_usd=args.min_profit, max_cycles=args.max_cycles,
        until=time.time() + args.hours * 3600.0, cooldown_s=args.cooldown, observe_s=args.observe_seconds,
        kcs_discount=config.fees.kcs_discount, check_cex_funds=credentials is not None,
        force_direction=args.rehearse_direction,
    )
    try:
        runner = CycleRunner(trader=trader, cex=cex, rails=rails, cex_margin_bps=args.margin_bps)
        loop = LiveLoop(setup=setup, settings=settings, config=config, venues=venues, cycle_runner=runner,
                        rails=rails, armed=armed, wallet_address=wallet.address, live_dir=live_dir)
    except UnsafePlan as exc:
        print(f"  refused: {exc}")
        return finish(1, stopped="loop refused", problem=str(exc))

    # -- the sale inventory on KuCoin, then the approvals -----------------------
    setup_costs: dict = {"inventory_fee": "0", "inventory_fee_currency": quote_symbol, "approval_gas_wei": 0}
    if stock is not None and stock.buy_size > 0 and not stock.problem:
        # Priced again now, from the book and the balances as they are after
        # the confirmation: the summary's prices can be minutes old, and a
        # limit set from them bought nothing (live session, 2026-09-30).
        live = venues.book() or await venues.rest_book()
        reading_now = await rpc.read_price(chain, pool.pair_address, base, quote)
        if live is not None and reading_now is not None:
            snapshot_now = route.pool.repriced(
                price_native=reading_now.price_native, reserve_base=reading_now.reserve_base,
                reserve_quote=reading_now.reserve_quote, observed_at=reading_now.observed_at,
                fee_bps=identity.fee_bps)
            stock = inventory_plan(setup, Settings(notional=args.notional, margin_bps=args.margin_bps),
                                   await venues.balances(), snapshot_now.price_usd, live[0].best_ask,
                                   condition.taker_fee)
        if stock.buy_size <= 0 or stock.problem:
            print(f"  inventory: priced again, nothing to buy ({stock.problem or stock.note or 'enough held'})")
    if stock is not None and stock.buy_size > 0 and not stock.problem:
        client_oid = new_client_oid()
        journal.event("inventory_buy", phase="placing", size=stock.buy_size, limit=stock.limit,
                      client_oid=client_oid, needed=stock.needed, held=stock.held, wallet_held=stock.wallet_held)
        try:
            order = await cex.place_limit_ioc(symbol, "buy", stock.buy_size, stock.limit, client_id=client_oid)
            if order.dry:
                print(f"  inventory: would buy {_units(stock.buy_size)} {base_symbol} (dry: {order.request.body})")
            else:
                fill = await cex.confirm_fill(order.order_id, symbol, checks=5, delay=0.5,
                                              matched_size=matched_size(order))
                setup_costs.update(inventory_fee=str(fill.fee), inventory_fee_currency=fill.fee_currency)
                journal.event("inventory_buy", phase="filled", order_id=order.order_id, size=fill.size,
                              funds=fill.funds, fee=fill.fee, fee_currency=fill.fee_currency)
                if fill.size <= 0:
                    print(f"  inventory: the buy filled NOTHING (no ask at or under {_units(stock.limit)}); "
                          f"cycles that buy on chain stay unfunded until KuCoin holds {_units(stock.needed)} "
                          f"{base_symbol}")
                elif fill.size < stock.buy_size:
                    print(f"  inventory: bought only {_units(fill.size)} of {_units(stock.buy_size)} {base_symbol} "
                          f"for {_units(fill.funds)} {quote_symbol}; cycles that buy on chain may stay unfunded")
                else:
                    print(f"  inventory: bought {_units(fill.size)} {base_symbol} for {_units(fill.funds)} "
                          f"{quote_symbol} (fee {_units(fill.fee)} {fill.fee_currency})")
        except OrderRejected as exc:
            print(f"  inventory: the buy was refused ({exc}); cycles that buy on chain stay unfunded")
            journal.event("inventory_buy", phase="refused", error=str(exc))
        except OrderUncertain as exc:
            rails.halt(f"the inventory buy {client_oid} has no clear answer: {exc}")
            print(f"  inventory: NO CLEAR ANSWER for order {client_oid}; halted. Look it up first:\n"
                  f"  python -m scripts.live_status --live-dir {live_dir} --symbol {symbol}")
            return finish(1, stopped="inventory buy uncertain", client_oid=client_oid)
    if armed:
        for direction, plan in approvals.items():
            try:
                result = await trader.ensure_approval(plan, router)
            except (UnsafePlan, LimitBreached, TradingHalted, RpcError) as exc:
                print(f"  the approval for {direction} was refused: {exc}; stopping")
                return finish(1, stopped="approval refused", problem=str(exc))
            journal.event("approval", direction=direction, sent=getattr(result, "sent", None),
                          succeeded=getattr(result, "succeeded", None), tx_hash=getattr(result, "tx_hash", None),
                          reason=getattr(result, "reason", None))
            if result is None:
                continue
            setup_costs["approval_gas_wei"] += int(getattr(result, "gas_cost_wei", 0) or 0)
            if not result.succeeded:
                print(f"  the approval for {direction} did not succeed: {result.reason}; stopping")
                return finish(1, stopped="approval failed", problem=result.reason, setup_costs=setup_costs)
            print(f"  approved: {setup.sides(direction)[4]} to the router ({result.tx_hash})")

    previous = _install_stop(loop)
    print(f"  watching {symbol} against the pool every second; Ctrl+C to stop\n")
    try:
        summary = await loop.run()
    finally:
        signal.signal(signal.SIGINT, previous)
    gas_usd = units_from_raw(setup_costs["approval_gas_wei"], 18) * Decimal(str(venues.prices().get(native, 0.0)))
    print(f"\n  stopped: {summary.stopped}")
    print(f"  {summary.line()}")
    print("\n".join(portfolio_lines(summary.portfolio, base_symbol)))
    print(f"  setup costs, before the session's start value: inventory buy fee {setup_costs['inventory_fee']} "
          f"{setup_costs['inventory_fee_currency']}, approvals gas about ${float(gas_usd):,.4f}")
    print(f"  the journal: python -m scripts.live_report   |   status: python -m scripts.live_status "
          f"--live-dir {live_dir} --symbol {symbol}")
    halted_now, why_now = rails.is_halted()
    return finish(1 if summary.exposed or halted_now else 0, stopped=summary.stopped, cycles=summary.cycles,
                  sent=summary.sent, complete=summary.complete, exposed=summary.exposed,
                  pnl_usd=summary.pnl_usd, halted=why_now if halted_now else "", armed_session=armed,
                  setup_costs=setup_costs, portfolio={k: v for k, v in summary.portfolio.items() if k not in ("start", "end")})


if __name__ == "__main__":
    envfile.load_for_script(sys.argv[1:])
    if sys.platform == "win32":
        # the selector loop, as every dry run used: the proactor loop prints a
        # harmless "Event loop is closed" traceback at exit on Python 3.10
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
