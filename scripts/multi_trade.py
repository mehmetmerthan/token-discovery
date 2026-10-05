"""The multi-route trader: funds the best routes on the scanner's list and trades them, unattended.

    python -m scripts.multi_trade --capital 300                 (a dry run: decides, sends nothing)
    python -m scripts.multi_trade --capital 300 --arm           (trades, after the checks and one phrase)
    python -m scripts.multi_trade --capital 300 --test-route WOD-USDT --arm
                                  (a test of the machinery: WOD funded at its smallest, whatever its score)

The scanner (``scripts/multi_scan.py``) must be running, or have run within
the last three hours: the trader funds from its list.  Every ten minutes the
allocator turns the list into target holdings for ``--capital`` dollars;
every minute the trader buys or sells inventory on KuCoin, keeps BNB for gas
and KCS for fees, approves the routers, and moves at most one batch between
KuCoin and the wallet (withdrawals to the wallet in the key file only); every
second it takes the live decision on every funded route and carries out the
best trade, one cycle at a time.  You deposit USDT to KuCoin's Trading
account; the system does the rest.

With ``--arm`` it trades once all of this holds (``arbsim.live.runner.arming_gate``):
the wallet's key and the KuCoin key are set (``--env-file``); KuCoin's
preflight finds nothing wrong (General, Spot, Transfer and FlexTransfers at
most, a Classic account on the global site, the clock in step); the chain has
a private send route; the audit log is readable and shows nothing open; the
rails' books show no open position; today's loss is under the limit; nothing
is halted; and the operator types the phrase it shows, at the terminal.

It runs until stopped: Ctrl+C (finishing the step it is on), the ``KILL`` file
in ``--live-dir``, the daily loss limit (realised, or the portfolio's fall
over the UTC day, price moves included), or a halt -- a reconciliation that
disagrees, an exposed swap, a transfer of unknown fate -- which waits for you
(``python -m scripts.live_status --live-dir runs/multi/live``).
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
from decimal import Decimal
from pathlib import Path
from typing import Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp  # noqa: E402

from arbsim.exchanges.http import HttpClient  # noqa: E402
from arbsim.exchanges.kucoin import KuCoinClient  # noqa: E402
from arbsim.live import envfile, journal  # noqa: E402
from arbsim.live import wallet as wallet_module  # noqa: E402
from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, load_kucoin  # noqa: E402
from arbsim.live.cycle import CycleRunner  # noqa: E402
from arbsim.live.evm_trade import CHAIN_IDS, EvmTrader, PrivateSendRpc, SwapPlan, UnsafePlan  # noqa: E402
from arbsim.live.kucoin_trade import FUNDING, KuCoinTrader, OrderRejected, OrderUncertain  # noqa: E402
from arbsim.live.once import confirmed  # noqa: E402
from arbsim.live.override import (  # noqa: E402
    OverrideRpc,
    allowance_override,
    balance_override,
    find_allowance_slot,
    find_balance_slot,
    merge,
    native_override,
)
from arbsim.live.runner import arming_gate  # noqa: E402
from arbsim.live.safety import LiveDirectoryBusy, LiveLock, SafetyRails  # noqa: E402
from arbsim.live.status import audit_blockers, read_jsonl  # noqa: E402
from arbsim.multi.allocator import AllocParams, allocate, plan_lines, test_selection  # noqa: E402
from arbsim.multi.books import KuCoinBooks  # noqa: E402
from arbsim.multi.chain import PoolReader  # noqa: E402
from arbsim.multi.funds import KuCoinFunds  # noqa: E402
from arbsim.multi.paper import Latency, PaperSettings  # noqa: E402
from arbsim.multi.scanner import Scanner, make_config  # noqa: E402
from arbsim.multi.store import Store  # noqa: E402
from arbsim.multi.trader import MultiTrader, TraderSettings  # noqa: E402
from arbsim.multi.transfers import TransferExecutor  # noqa: E402
from arbsim.multi.universe import USDT_BSC  # noqa: E402

REHEARSAL_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
REHEARSAL_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
"""Hardhat's published account #0, for a dry run with no wallet key: it holds
nothing, and its balances are written in by state override."""

PLACEHOLDER_CREDENTIALS = KuCoinCredentials(key="dry-run-no-key", secret="dry-run-no-secret",
                                            passphrase="dry-run-no-passphrase")
SEND_ENDPOINTS: dict[str, tuple[str, ...]] = {"bsc": ("https://bsc.blockrazor.xyz/fullprivacy",)}
"""As ``live_run``: BSC swaps go only to a private relay."""

RAILS_TRADE_CAP_USD = 100.0
RAILS_LOSS_CAP_USD = 50.0
RAILS_TRANSFER_CAP_USD = 500.0
WALLET_LOCKS = Path(tempfile.gettempdir()) / "arbsim-wallet-locks"
"""One armed session per wallet, shared with ``live_run``: two would share the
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


def _install_stop(trader: MultiTrader) -> Callable:
    """Ctrl+C stops after the current step; a second press stops at once,
    except while a cycle is in flight (a settled swap is always hedged first)."""
    previous = signal.getsignal(signal.SIGINT)

    def handler(signum, frame):
        if trader.stop_requested and not trader.in_flight:
            signal.signal(signal.SIGINT, previous)
            raise KeyboardInterrupt
        if trader.stop_requested:
            print("\n  a cycle or a funds round is in flight: it stops as soon as that is done")
            return
        trader.stop_requested = True
        print("\n  Ctrl+C: stopping after the current step (press again to stop at once, "
              "except while a cycle is in flight)")

    signal.signal(signal.SIGINT, handler)
    return previous


async def rehearsal_view(rpc, store: Store, rows: list[dict], capital: float, max_trade: float,
                         max_transfer: float, wallet: str, forced: frozenset[str] = frozenset(),
                         min_trade: float = 10.0):
    """A dry run without a wallet key: the rehearsal address given every funded
    route's token and USDT, their router allowances and gas money, by state
    override -- so the whole swap path runs against the real pools."""
    plan = allocate(rows, capital, AllocParams(max_trade_usd=max_trade, min_trade_usd=min_trade,
                                               max_transfer_usd=max_transfer), forced=forced)
    routes = store.routes()
    overrides = [native_override(wallet, 10**18)]
    pricing = EvmTrader(rpc=rpc, wallet=wallet_module.Wallet(address=wallet, _private_key=REHEARSAL_KEY),
                        armed=False)
    for entry in plan.funded:
        spec = routes.get(entry.route_id)
        if spec is None:
            continue
        plan_v = SwapPlan(chain="bsc", dex=spec["dex"], kind=spec["kind"], token_in=spec["quote_address"],
                          token_out=spec["base_address"], amount_in_raw=10**18, min_out_raw=1, quoted_out_raw=1,
                          recipient=wallet, fee_bps=spec.get("fee_bps"), pool_factory=spec.get("pool_factory") or "",
                          quote_token=spec["quote_address"], quote_usd=1.0)
        try:
            router = await pricing.verified_router(plan_v)
        except UnsafePlan:
            continue
        for token in (spec["base_address"], USDT_BSC):
            balance_slot = await find_balance_slot(rpc, "bsc", token, wallet)
            allowance_slot = await find_allowance_slot(rpc, "bsc", token, wallet, router)
            if balance_slot is None or allowance_slot is None:
                continue
            overrides.append(balance_override(token, wallet, 10**30, balance_slot))
            overrides.append(allowance_override(token, wallet, router, 10**30, allowance_slot))
    return OverrideRpc(rpc, merge(*overrides)), plan


async def main(argv: list[str] | None = None, *, ask: Callable[[str], str | None] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multi_trade", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--capital", type=float, required=True, help="the dollars the system may use")
    parser.add_argument("--arm", action="store_true",
                        help="trade with real money, after the checks and one typed confirmation")
    parser.add_argument("--db", default="runs/multi/state.db", help="the scanner's state file")
    parser.add_argument("--live-dir", default="runs/multi/live")
    parser.add_argument("--max-trade", type=float, default=50.0, help="the largest single trade, in dollars")
    parser.add_argument("--max-daily-loss", type=float, default=10.0,
                        help="halt when the day's loss, price moves included, reaches this")
    parser.add_argument("--max-transfer", type=float, default=100.0,
                        help="the largest single transfer between KuCoin and the wallet")
    parser.add_argument("--hours", type=float, default=0.0, help="stop after this long (0: until stopped)")
    parser.add_argument("--max-cycles", type=int, default=0, help="stop after this many cycles (0: no limit)")
    parser.add_argument("--min-profit", type=float, default=0.01)
    parser.add_argument("--margin-bps", type=float, default=25.0)
    parser.add_argument("--slippage-bps", type=int, default=50)
    parser.add_argument("--patience-minutes", type=float, default=10.0,
                        help="how long a side stays under one trade before it is refilled by a transfer")
    parser.add_argument("--min-trade", type=float, default=10.0,
                        help="the smallest trade in dollars, and a test route's trade size (10 to --max-trade): "
                             "a route funded for a test trades it, and takes only the gaps that pay their share "
                             "of the transfers they force")
    parser.add_argument("--test-route", action="append", default=[], metavar="SYMBOL",
                        help="fund this KuCoin symbol's route at its smallest whatever its score: a test of the "
                             "machinery with real money (e.g. WOD-USDT)")
    parser.add_argument("--test-top", type=int, default=0, metavar="N",
                        help="fund the N best-ranked tradable routes at their smallest, whatever their hurdle, "
                             "following the list as it changes: a test of the multi-route machinery")
    parser.add_argument("--new-day-start", action="store_true",
                        help="forget the day's starting value kept from an earlier session today (after moving "
                             "money by hand): the daily loss limit counts from now")
    parser.add_argument("--kcs-discount", action="store_true",
                        help="price KuCoin's fee with the KCS discount (only with 'Pay fees with KCS' on)")
    parser.add_argument("--env-file", type=str, default="",
                        help=f"the key file, read when run from the command line (default {envfile.DEFAULT_ENV_FILE})")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s")
    if args.arm and ask is not None:
        print("  refused: an armed session is confirmed at the terminal only")
        return 1
    ask = ask or ask_at_terminal
    problems = []
    if not 0 < args.capital:
        problems.append("--capital must be above $0")
    if not 0 < args.max_trade <= RAILS_TRADE_CAP_USD:
        problems.append(f"--max-trade must be above $0 and at most ${RAILS_TRADE_CAP_USD:.0f}")
    if not 0 < args.max_daily_loss <= RAILS_LOSS_CAP_USD:
        problems.append(f"--max-daily-loss must be above $0 and at most ${RAILS_LOSS_CAP_USD:.0f}")
    if not 10.0 <= args.min_trade <= args.max_trade:
        problems.append("--min-trade must be at least $10 and at most --max-trade")
    if not 0 < args.max_transfer <= RAILS_TRANSFER_CAP_USD:
        problems.append(f"--max-transfer must be above $0 and at most ${RAILS_TRANSFER_CAP_USD:.0f}")
    if args.hours < 0 or args.max_cycles < 0 or not 0 < args.slippage_bps <= 100 or not 0 <= args.margin_bps <= 100:
        problems.append("--hours and --max-cycles cannot be negative; --slippage-bps 1-100; --margin-bps 0-100")
    if problems:
        print("\n".join(f"  {p}" for p in problems))
        return 1
    live_dir = Path(args.live_dir)
    lock = LiveLock(live_dir)
    try:
        lock.acquire()
    except LiveDirectoryBusy as exc:
        print(f"  refused: {exc}")
        return 1
    journal_path = journal.open_journal(live_dir / "journal", "MULTI_run")
    print(f"  journal   {journal_path}")
    try:
        async with AsyncExitStack() as held:
            return await _session(args, ask, live_dir, held)
    finally:
        journal.close_journal()
        lock.release()


async def _session(args: argparse.Namespace, ask: Callable[[str], str | None], live_dir: Path,
                   held: AsyncExitStack) -> int:
    probe = SafetyRails(live_dir, armed=False)
    halted, why = probe.is_halted()
    audit = read_jsonl(probe.audit_path)
    blockers = audit_blockers(audit)
    unreadable = sum(1 for line in audit if line.get("event") == "unreadable")
    probe.exposure.roll_if_new_day(time.time())
    open_positions = probe.exposure.open_positions
    loss_today = max(0.0, -probe.exposure.realised_pnl_usd)
    journal.event("multi_run_start", capital=args.capital, wants_arm=args.arm, max_trade=args.max_trade,
                  max_daily_loss=args.max_daily_loss, max_transfer=args.max_transfer, code=journal.code_version())

    try:
        loaded = wallet_module.load()
    except wallet_module.MalformedKey as exc:
        print(f"  {exc}")
        return 1
    if loaded is not None and not loaded.can_sign:
        print("  ARBSIM_EVM_ADDRESS is set without ARBSIM_EVM_PRIVATE_KEY: this wallet cannot be traded")
        return 1
    simulated = loaded is None
    wallet = loaded or wallet_module.Wallet(address=REHEARSAL_ADDRESS, _private_key=REHEARSAL_KEY)
    if args.arm and not simulated:
        wallet_lock = LiveLock(WALLET_LOCKS / wallet.address.lower())
        try:
            wallet_lock.acquire()
        except LiveDirectoryBusy as exc:
            print(f"  refused: another armed session holds this wallet ({exc})")
            return 1
        held.callback(wallet_lock.release)
    try:
        credentials = load_kucoin()
    except MissingCredentials as exc:
        print(f"  {exc}")
        return 1

    store = Store(args.db)
    held.callback(store.close)
    if args.new_day_start and not args.arm:
        print("  --new-day-start is for an armed session (a dry run keeps no day's start): ignored")
    t, rows = store.latest_scores()
    if not rows or time.time() - t > 3 * 3600:
        print(f"  the scanner's list in {args.db} is {'missing' if not rows else f'{(time.time() - t) / 3600:.1f} h old'}: "
              "run python -m scripts.multi_scan first, and keep it running")
        return 1
    test_routes = []
    for symbol in args.test_route:
        found = [r for r in rows if str(r.get("symbol") or "").upper() == symbol.upper() and r.get("tradable")]
        if not found:
            print(f"  --test-route {symbol}: no route of that symbol the trader can carry is on the list")
            return 1
        best = max(found, key=lambda r: (r.get("surviving") or 0, r.get("score") or -1e9))
        test_routes.append(best["route_id"])
    pinned = tuple(test_routes)  # --test-route: kept all session
    if args.test_top:
        # --test-top: the trader re-chooses these at every allocation; the
        # preview shows the first choice
        top_params = AllocParams(max_trade_usd=args.max_trade, min_trade_usd=args.min_trade,
                                 max_transfer_usd=args.max_transfer)
        test_routes += [rid for rid in test_selection(rows, args.test_top, frozenset(), top_params)
                        if rid not in test_routes]
    forced = frozenset(test_routes)
    http = await held.enter_async_context(HttpClient(rate_per_second=6.0))
    rpc = await held.enter_async_context(PrivateSendRpc(timeout_seconds=10.0, send_endpoints=dict(SEND_ENDPOINTS)))
    session = await held.enter_async_context(aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15.0)))
    try:
        send_route = rpc.send_route("bsc")
    except UnsafePlan as exc:
        print(f"  {exc}")
        return 1
    private_route = send_route != (PrivateSendRpc.PUBLIC_SEND,)
    view = rpc
    preview = None
    if simulated:
        view, preview = await rehearsal_view(rpc, store, rows, args.capital, args.max_trade, args.max_transfer,
                                             wallet.address, forced, min_trade=args.min_trade)
    preview = preview or allocate(rows, args.capital, AllocParams(max_trade_usd=args.max_trade,
                                                                  min_trade_usd=args.min_trade,
                                                                  max_transfer_usd=args.max_transfer), forced=forced)

    probe_cex = KuCoinTrader(session, credentials or PLACEHOLDER_CREDENTIALS, armed=False)
    report = None
    if credentials is not None:
        report = await probe_cex.preflight(["BNB-USDT", "KCS-USDT"])
    kucoin_text = "no key: balances not read"
    if credentials is not None and report is not None and report.problems and not report.balance_account:
        # the key is set but KuCoin will not read it: say why, not "no key"
        kucoin_text = "KuCoin refused it: " + "; ".join(report.problems[:2])
    if credentials is not None and report is not None and report.balance_account:
        try:
            trading = await probe_cex.balances(report.balance_account)
            funding = await probe_cex.balances(FUNDING)
            kucoin_text = (f"Trading USDT {trading.get('USDT', Decimal(0))}, Funding USDT "
                           f"{funding.get('USDT', Decimal(0))}")
        except (OrderRejected, OrderUncertain) as exc:
            kucoin_text = f"balances unreadable: {exc}"

    print("=" * 92)
    print(f"MULTI-ROUTE TRADER -- ${args.capital:,.2f} of capital, KuCoin + BSC")
    print("=" * 92)
    print(f"  wallet    {wallet.address}" + ("  [no key: simulated funds, dry run only]" if simulated else ""))
    print(f"  kucoin    {'key set' if credentials else 'no key'}; {kucoin_text}")
    print(f"  send      {'privately via ' + ', '.join(send_route) if private_route else 'public'}")
    print(f"  list      {len(rows)} routes, written {(time.time() - t) / 60:.0f} min ago")
    print("\n".join(plan_lines(preview)))
    print(f"  caps      ${args.max_trade:,.2f} a trade, ${args.max_transfer:,.2f} a transfer, halt at a "
          f"${args.max_daily_loss:,.2f} loss today (price moves included; ${loss_today:,.2f} realised so far); "
          + ("until stopped" if not args.hours and not args.max_cycles else
             f"stop after {args.hours:g} h or {args.max_cycles} cycles"))
    print(f"  stop      Ctrl+C (after the current step), or create {live_dir / 'KILL'}")
    if halted or blockers:
        print(f"  BLOCKED   {why if halted else '; '.join(blockers)}")

    preflight_problems = list(report.problems) if report is not None else []
    would_arm, precheck = arming_gate(
        wanted=args.arm, wallet_can_sign=wallet.can_sign, simulated_funds=simulated,
        kucoin_key=credentials is not None, preflight_problems=preflight_problems, force_direction="",
        private_send_route=private_route, blockers=blockers, halted=why if halted else "",
        open_positions=open_positions, unreadable_audit_lines=unreadable, loss_today_usd=loss_today,
        max_daily_loss_usd=args.max_daily_loss, confirmed=True,
    )
    if args.arm and not would_arm:
        print("\n  NOT ARMED -- these must be fixed first:")
        for problem in precheck:
            print(f"    - {problem}")
        return 1
    answered = False
    if args.arm:
        # the capital, the day's loss limit and the routes funded at the start
        routes = "+".join(sorted({e.symbol.split("-")[0] for e in preview.funded})) or "NONE"
        phrase = (f"LIVE MULTI {args.capital:.2f} LOSS {args.max_daily_loss:.2f} {routes} "
                  f"{secrets.randbelow(10_000):04d}")
        # asked in a thread, so the book streams keep reading while it is typed
        answered = confirmed(phrase, await asyncio.to_thread(ask, phrase))
    armed, problems = arming_gate(
        wanted=args.arm, wallet_can_sign=wallet.can_sign, simulated_funds=simulated,
        kucoin_key=credentials is not None, preflight_problems=preflight_problems, force_direction="",
        private_send_route=private_route, blockers=blockers, halted=why if halted else "",
        open_positions=open_positions, unreadable_audit_lines=unreadable, loss_today_usd=loss_today,
        max_daily_loss_usd=args.max_daily_loss, confirmed=answered,
    )
    journal.event("arming", wanted=args.arm, is_armed=armed, problems=problems)
    if args.arm and not armed:
        print("  not confirmed; nothing was sent")
        return 1
    print(f"\n  {'ARMED: trading with real money' if armed else 'DRY RUN: nothing will be sent'}\n")

    kept_day_start = None
    if armed and args.new_day_start:
        # after the gate and the typed phrase: the owner's word, on the record
        kept = kept_day_start = store.meta("day_start")
        store.set_meta("day_start", None)
        journal.event("day_start_reset", kept=kept)
        print(f"  the day's start {kept} is forgotten: the daily loss limit counts from this session's start")
    rails = SafetyRails(live_dir, armed=armed, max_trade_usd=args.max_trade,
                        max_daily_notional_usd=max(500.0, 20 * args.capital), max_open_positions=1,
                        max_daily_loss_usd=args.max_daily_loss, max_orders_per_day=2_000,
                        max_transfer_usd=args.max_transfer)
    if armed and args.new_day_start:
        rails.record("day_start_reset", {"stage": "reset", "kept": kept_day_start, "by": "--new-day-start"})
    cex = KuCoinTrader(session, credentials or PLACEHOLDER_CREDENTIALS, armed=armed, rails=rails)
    if credentials is not None:
        second = await cex.preflight(["BNB-USDT", "KCS-USDT"])
        if armed and second.problems:
            print("  the KuCoin preflight, read again, now fails: " + "; ".join(second.problems))
            return 1
    evm = EvmTrader(rpc=view, wallet=wallet, rails=rails, armed=armed)
    try:
        await rpc.check_send_route("bsc", CHAIN_IDS.get("bsc"))
    except UnsafePlan as exc:
        print(f"  setup refused: {exc}")
        return 1
    books = await held.enter_async_context(KuCoinBooks(session, ["BNB-USDT", "KCS-USDT"]))
    settings = PaperSettings(max_notional=args.max_trade, margin_bps=args.margin_bps,
                             min_profit_usd=args.min_profit, slippage_bps=args.slippage_bps)
    stored = store.meta("latency") or {}
    latency = Latency(swap_s=float(stored.get("swap_s", Latency.swap_s)),
                      hedge_s=float(stored.get("hedge_s", Latency.hedge_s)))
    decider = Scanner(store=store, books=books, reader=PoolReader(view), rpc=view, http=http, settings=settings,
                      latency=latency, config=make_config(args.kcs_discount))
    await decider.reader.verify_quoters()
    runner = CycleRunner(trader=evm, cex=cex, rails=rails, cex_margin_bps=args.margin_bps)
    executor = TransferExecutor(store=store, funds=KuCoinFunds(cex), evm=evm, rpc=view, rails=rails,
                                wallet_address=wallet.address)
    trader_settings = TraderSettings(
        capital_usd=args.capital, max_trade_usd=args.max_trade, min_trade_usd=args.min_trade,
        margin_bps=args.margin_bps,
        min_profit_usd=args.min_profit, slippage_bps=args.slippage_bps, max_transfer_usd=args.max_transfer,
        max_daily_loss_usd=args.max_daily_loss, max_cycles=args.max_cycles,
        until=time.time() + args.hours * 3600.0 if args.hours else float("inf"),
        patience_s=args.patience_minutes * 60.0, kcs_discount=0.2 if args.kcs_discount else 0.0,
        test_routes=pinned,
        test_top=args.test_top,
    )
    trader = MultiTrader(store=store, decider=decider, cycle_runner=runner, cex=cex, evm=evm, rpc=view, books=books,
                         executor=executor, rails=rails, config=decider.config, settings=trader_settings,
                         armed=armed, wallet_address=wallet.address, live_dir=live_dir,
                         simulated_kucoin=None if credentials is not None else {"USDT": Decimal(str(args.capital))},
                         value_holdings=not simulated, read_tickers=KuCoinClient(http).fetch_tickers)
    if credentials is None:
        print(f"  no KuCoin key: the dry run takes KuCoin's Trading account to hold ${args.capital:,.2f} of USDT "
              "and moves nothing between the venues (a transfer needs the key)")
    previous = _install_stop(trader)
    try:
        summary = await trader.run()
    finally:
        signal.signal(signal.SIGINT, previous)
    print(f"\n  stopped: {summary.stopped}")
    print(f"  {summary.line()}")
    print("  the report: python -m scripts.multi_report   |   status: python -m scripts.live_status "
          f"--live-dir {live_dir}")
    halted_now, why_now = rails.is_halted()
    journal.event("multi_run_end", stopped=summary.stopped, halted=why_now if halted_now else "")
    return 1 if summary.exposed or halted_now else 0


if __name__ == "__main__":
    envfile.load_for_script(sys.argv[1:])
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
