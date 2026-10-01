"""What is open on both venues and in the books, and what would flatten it.

Read-only.  It reads the rails' own files (``exposure.json``, ``audit.jsonl``,
``KILL``) without constructing the rails, the wallet's balances and nonces
through ``eth_call``/``eth_getBalance``/``eth_getTransactionCount``, each
unresolved transaction's receipt, and -- when a KuCoin key is in the
environment -- the account's balances and open orders through an unarmed
trader, which transmits GETs only.  A hedge whose fate is unknown is looked
up there by its clientOid, among the active and the done orders.  It prints
the orders and swaps that would flatten a residual; it has no path that
sends them.

    python -m scripts.live_status --live-dir runs/live
    python -m scripts.live_status --live-dir runs/live --address 0x... --token POP=0xa3cf...
    python -m scripts.live_status --live-dir runs/live --resolve <tx hash or clientOid> --note "..."

``--resolve`` is the one write: after a human has flattened and reconciled an
exposure, it appends a ``resolved`` record to the local audit log, so the
exposure is no longer reported open.  It sends nothing to either venue.

Exit status 0 means nothing is open: not halted, no unresolved transaction,
no exposed cycle, no pending nonce, no open order.  Anything else is 1.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from arbsim.config import Config
from arbsim.exchanges.evm_rpc import RpcError
from arbsim.exchanges.http import DiskCache, HttpClient
from arbsim.exchanges.kucoin import KuCoinClient
from arbsim.live import wallet as wallet_module
from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, load_kucoin
from arbsim.live.cycle import DEFAULT_CEX_MARGIN_BPS, NATIVE_SYMBOL
from arbsim.live.evm_trade import EvmTrader, LiveRpc, current_fees
from arbsim.live.kucoin_trade import (
    FOUND,
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
    cancelled_size,
    format_decimal,
    order_is_active,
)
from arbsim.live.status import (
    NothingToResolve,
    latest_exposure,
    nonce_gap,
    nonce_state,
    read_books,
    read_jsonl,
    resolve,
    settled_from_receipt,
    unresolved_transactions,
    unsettled_swaps,
    unwind_plan,
)

logger = logging.getLogger("live_status")

PUBLIC_ONLY = KuCoinCredentials(key="status-no-key", secret="status-no-secret", passphrase="status-no-passphrase")
"""For reading a market's public rules when no key is set: an unarmed
trader sends only GETs, and ``symbol_rules`` sends no credential at all."""


def parse_tokens(pairs: list[str]) -> dict[str, str]:
    """``SYMBOL=0xaddress`` pairs; an address is not a secret."""
    tokens: dict[str, str] = {}
    for pair in pairs:
        symbol, _, address = pair.partition("=")
        address = address.strip()
        if not symbol.strip() or not address.lower().startswith("0x") or len(address) != 42:
            raise SystemExit(f"--token {pair!r}: expected SYMBOL=0x<40 hex>")
        tokens[symbol.strip().upper()] = address
    return tokens


def latest_cycle_start(audit: list[dict]) -> dict | None:
    """The last ``cycle_start`` record: what live_once wrote before its cycle ran."""
    for record in reversed(audit):
        if record.get("event") == "cycle_start":
            return record
    return None


def context(exposure: dict | None, log: list[dict], start: dict | None = None) -> dict:
    """Chain, symbol and token addresses from the latest exposure, else the
    latest cycle's start record in the audit log, else the latest live_once
    record that planned a cycle.  The start record is on disk before the
    cycle runs, so it names the market even when live_once never finished."""
    found: dict = {}
    for source in (exposure, start):
        if source is None:
            continue
        symbol = source.get("cex_symbol") or source.get("symbol") or ""
        found = {"chain": source.get("chain"), "symbol": symbol}
        if "-" in symbol:
            base, quote = symbol.split("-", 1)
            found["tokens"] = {base: source.get("base_token"), quote: source.get("quote_token")}
        return found
    for record in reversed(log):
        plan = record.get("plan")
        symbol = record.get("symbol") or ""
        if plan and "-" in symbol:
            base, quote = symbol.split("-", 1)
            buys = plan.get("hedge_side") == "sell"
            tokens = (
                {base: plan.get("token_out"), quote: plan.get("token_in")}
                if buys else {base: plan.get("token_in"), quote: plan.get("token_out")}
            )
            return {"chain": record.get("chain"), "symbol": symbol, "tokens": tokens}
    return found


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="live_status", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--live-dir", type=str, default="runs/live")
    parser.add_argument("--chain", type=str, default="")
    parser.add_argument("--symbol", type=str, default="", help="KuCoin symbol, e.g. POP-USDT")
    parser.add_argument("--address", type=str, default="", help="the wallet to read (default: from the environment)")
    parser.add_argument("--token", action="append", default=[], metavar="SYMBOL=0xADDRESS")
    parser.add_argument("--margin-bps", type=float, default=DEFAULT_CEX_MARGIN_BPS)
    parser.add_argument("--resolve", type=str, default="", metavar="TX_OR_CLIENTOID",
                        help="write off an exposure or transaction a human has reconciled")
    parser.add_argument("--note", type=str, default="", help="what was done, for --resolve")
    parser.add_argument("--env-file", type=str, default="",
                        help="the key file, read when run from the command line (default: .env in the "
                             "arbsim-keys folder of your user folder; 'none' to skip)")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.ERROR, format="%(asctime)s %(message)s")

    live_dir = Path(args.live_dir)
    if args.resolve:
        try:
            written = resolve(live_dir / "audit.jsonl", args.resolve, args.note)
        except NothingToResolve as exc:
            print(f"  not resolved: {exc}")
            return 1
        print(f"  resolved {', '.join(written['refs'])}: {written['note']}")
    books = read_books(live_dir)
    audit = read_jsonl(live_dir / "audit.jsonl")
    log = read_jsonl(live_dir / "live_once.jsonl")
    exposure = latest_exposure(audit)
    unresolved = unresolved_transactions(audit)
    unsettled = unsettled_swaps(audit)
    start = latest_cycle_start(audit)
    found = context(exposure, log, start)
    chain = (args.chain or found.get("chain") or "bsc").lower()
    symbol = (args.symbol or found.get("symbol") or "").upper()
    tokens = {k: v for k, v in (found.get("tokens") or {}).items() if v}
    tokens.update(parse_tokens(args.token))
    native = NATIVE_SYMBOL.get(chain, "native")
    open_items: list[str] = []

    print("=" * 92)
    print(f"LIVE STATUS -- {live_dir}  (read-only: nothing here sends)")
    print("=" * 92)
    print("  books")
    if books.halted:
        open_items.append("halted")
        print(f"    HALTED: {books.halted}")
    else:
        print("    not halted")
    if books.exposure_problem:
        open_items.append("books unreadable")
        print(f"    {books.exposure_problem}")
    elif books.exposure is None:
        print("    no exposure.json yet: nothing has ever been booked here")
    else:
        e = books.exposure
        print(f"    day {e.get('day') or '-'}: {e.get('orders_placed')} orders, swap notional "
              f"${float(e.get('notional_today_usd') or 0):,.2f}, exchange notional "
              f"${float(e.get('cex_notional_today_usd') or 0):,.2f}, realised "
              f"${float(e.get('realised_pnl_usd') or 0):,.2f}, open positions {e.get('open_positions')}")
        if e.get("open_positions"):
            open_items.append("open position on the books")
    print(f"    audit log: {len(audit)} records, {len(unresolved)} unresolved transaction(s), "
          f"{len(unsettled)} settled swap(s) no cycle accounts for")
    if start is not None:
        before = start.get("balances_before") or {}
        print(f"    balances before the latest cycle ({start.get('direction')}, {start.get('symbol')}, "
              f"swap deadline {start.get('deadline')}): "
              + (", ".join(f"{k} {v}" for k, v in before.items()) or "not recorded"))

    try:
        loaded = wallet_module.load()
    except wallet_module.MalformedKey as exc:
        print(f"    {exc}")
        loaded = None
    address = args.address or (loaded.address if loaded is not None else "")

    config = Config()
    cache = DiskCache(config.runtime.cache_dir, config.runtime.cache_ttl_seconds)
    async with LiveRpc(timeout_seconds=config.rpc.timeout_seconds) as rpc, HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second, cache=cache
    ) as kucoin_http, aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15.0)) as session:
        wallet_base: Decimal | None = None
        base_decimals: int | None = None
        mined = pending = None
        print(f"\n  wallet on {chain}")
        if not address:
            print("    no address: set ARBSIM_EVM_ADDRESS or pass --address")
        else:
            watcher = EvmTrader(rpc=rpc, wallet=wallet_module.Wallet(address=address), armed=False)
            try:
                wei = await rpc.native_balance(chain, address)
                print(f"    {address}: {format_decimal(Decimal(wei).scaleb(-18))} {native}")
                for name, token in tokens.items():
                    decimals = await watcher.decimals(chain, token)
                    held = Decimal(await watcher.balance(chain, token)).scaleb(-decimals)
                    print(f"    {name:<8} {format_decimal(held)}  ({token})")
                    if symbol.startswith(name + "-"):
                        wallet_base, base_decimals = held, decimals
                mined = await rpc.nonce(chain, address, "latest")
                pending = await rpc.nonce(chain, address, "pending")
                gap = nonce_gap(mined, pending)
                print(f"    nonce: next mined {mined}, next pending {pending}"
                      + (f" -- {gap} transaction(s) waiting in the mempool" if gap else ""))
                if gap:
                    open_items.append("pending nonce")
            except RpcError as exc:
                open_items.append("wallet unreadable")
                print(f"    unreadable: {exc}")

        receipts: dict[str, dict] = {}
        if unresolved:
            print("\n  unresolved transactions (written down as sent, never as mined)")
            for tx in unresolved:
                open_items.append("unresolved transaction")
                try:
                    receipt = await rpc.receipt(tx.get("chain") or chain, tx["tx"])
                except RpcError as exc:
                    receipt, state = None, f"receipt unreadable ({exc})"
                else:
                    state = "not mined (pending or dropped)"
                if receipt is not None:
                    ok = str(receipt.get("status")).lower() in ("0x1", "1")
                    state = f"MINED in block {int(str(receipt.get('blockNumber', '0x0')), 16)}, " + (
                        "succeeded" if ok else "reverted")
                elif mined is not None and pending is not None:
                    state += "; " + nonce_state(tx.get("nonce"), mined, pending, deadline=tx.get("deadline"))
                print(f"    {tx.get('event', '?'):<8} {tx['tx']} nonce {tx.get('nonce')}: last stage "
                      f"{tx.get('stage')}; on chain: {state}")
                if receipt is not None:
                    receipts[str(tx["tx"]).lower()] = receipt

        if unsettled:
            print("\n  settled swaps no cycle record accounts for (the process stopped after the swap)")
            for swap in unsettled:
                open_items.append("settled swap not accounted for")
                print(f"    swap {swap.get('tx')} nonce {swap.get('nonce')} MINED in block {swap.get('block')}, "
                      "succeeded; nothing recorded hedging or booking it. Treat it as an open, "
                      "unhedged position: read the wallet balance and the KuCoin orders and balances "
                      "against the balances before the cycle (above), hedge what the swap moved by "
                      f"hand, then --resolve {swap.get('tx')} --note \"what was done\"")

        kucoin_open: list[dict] = []
        print("\n  kucoin")
        try:
            credentials = load_kucoin()
        except MissingCredentials as exc:
            credentials = None
            print(f"    {exc}")
        if credentials is None:
            print("    no key in the environment: balances and open orders not read")
        else:
            trader = KuCoinTrader(session, credentials, armed=False)
            try:
                # The spot balances are under trade_hf or trade, as the
                # account's type says; the other one reads empty.
                account = await trader.balance_account()
                balances = await trader.balances(account)
                shown = [c for c in sorted(balances) if balances[c] > 0 or (symbol and c in symbol.split("-"))]
                print(f"    available ({account}): "
                      + (", ".join(f"{c} {format_decimal(balances[c])}" for c in shown) or "nothing"))
                kucoin_open = await trader.open_orders(symbol or None)
                print(f"    open orders {'on ' + symbol if symbol else 'on any market'}: {len(kucoin_open)}")
                for order in kucoin_open:
                    print(f"      {order.get('id')} {order.get('side')} {order.get('size')} {order.get('symbol')} "
                          f"@ {order.get('price')} ({order.get('type')}, clientOid {order.get('clientOid')})")
                if kucoin_open:
                    open_items.append("open exchange order")
            except (OrderRejected, OrderUncertain) as exc:
                open_items.append("exchange unreadable")
                print(f"    unreadable: {exc}")

        print("\n  unwind plan (printed, NEVER sent)")
        if exposure is None:
            print("    no unresolved exposure in the audit log: nothing to flatten")
        else:
            open_items.append("exposed cycle")
            print(f"    latest exposure: {exposure.get('exposure_note') or exposure.get('reason')}")
            client_oid = exposure.get("cex_client_oid") or ""
            if exposure.get("hedge_unknown") and client_oid and symbol:
                if credentials is None:
                    print("    the hedge was not looked up: no KuCoin key in the environment")
                else:
                    lookup = await KuCoinTrader(session, credentials, armed=False).find_order(client_oid, symbol)
                    if lookup.state == FOUND:
                        order = lookup.order
                        active = order_is_active(order)
                        state = "ACTIVE" if active else ("done" if active is False else "state unreadable")
                        print(f"    the hedge {client_oid} EXISTS: order {order.get('id')}, {state}, filled "
                              f"{order.get('dealSize')} {symbol.split('-')[0]} for {order.get('dealFunds')}, "
                              f"cancelled {cancelled_size(order)}, fee {order.get('fee')} "
                              f"{order.get('feeCurrency')}. Book it, flatten any remainder, then --resolve it")
                    else:
                        print(f"    the hedge {client_oid} was not found ({lookup.detail}); that does not "
                              "prove it was never placed. KuCoin keeps an unfilled IOC for 2 days and a "
                              "filled one for 7: past that, settle it from the balances and the ledger")
            rules = None
            best_bid = best_ask = 0.0
            if symbol:
                public = KuCoinTrader(session, credentials or PUBLIC_ONLY, armed=False)
                try:
                    rules = await public.symbol_rules(symbol)
                except (OrderRejected, OrderUncertain) as exc:
                    print(f"    {symbol}'s rules unreadable: {exc}")
                book = await KuCoinClient(kucoin_http).fetch_orderbook(symbol, 20)
                if book is not None:
                    best_bid, best_ask = book.best_bid, book.best_ask
            fees = None
            try:
                fees = await current_fees(rpc, chain)
            except RpcError:
                pass
            planned = exposure
            if exposure.get("dex_unknown") and base_decimals is not None:
                # The receipt answers the one question the plan waited on:
                # mined and succeeded, nothing hedged it, so hedge what it moved.
                restated = settled_from_receipt(
                    exposure, receipts.get(str(exposure.get("dex_tx") or "").lower()), address,
                    base_decimals,
                )
                if restated is not None:
                    print(f"    the swap is MINED and succeeded: it moved {restated['hedge_size']} "
                          f"{symbol.split('-')[0] if symbol else 'of the token'} (from its receipt's "
                          "Transfer events), and nothing hedged it")
                    planned = restated
            steps = unwind_plan(
                planned, rules=rules, best_bid=best_bid, best_ask=best_ask, margin_bps=args.margin_bps,
                current_fees=fees, wallet_base=wallet_base, base_decimals=base_decimals,
            )
            for number, step in enumerate(steps, start=1):
                print(f"    {number}. [{step.venue}] {step.action}")
                for key, value in step.order.items():
                    print(f"         {key:<14} {value}")

    print("\n  " + ("NOTHING OPEN." if not open_items else "OPEN: " + ", ".join(dict.fromkeys(open_items))))
    print("=" * 92)
    return 0 if not open_items else 1


if __name__ == "__main__":
    from arbsim.live import envfile

    envfile.load_for_script(sys.argv[1:])
    if sys.platform == "win32":
        # the selector loop, as every dry run used: the proactor loop prints a
        # harmless "Event loop is closed" traceback at exit on Python 3.10
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
