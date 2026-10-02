"""Read, with your own KuCoin key, what a first order depends on; change nothing.

Run it in your own shell, with the key in your environment and nowhere else:

    set KUCOIN_API_KEY=...          (CMD; on a Unix shell, export)
    set KUCOIN_API_SECRET=...
    set KUCOIN_API_PASSPHRASE=...
    set KUCOIN_API_KEY_VERSION=3    (the version API Management shows; "2" if unset,
                                     and keys created now are version 3)
    python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=100 --need POP=2000

It sends GET requests only -- the key's own record, the account's mode and
type, the balances, each symbol's rules, the account's fee and the ticker's,
and KuCoin's clock -- through a trader built unarmed, and a GET is all an
unarmed trader transmits.  It prints no secret: not the key, the secret, the
passphrase or a signature.

It refuses (exit status 1, each problem listed) a key with any permission but
General, Spot, Transfer (KuCoin's withdrawal permission) and FlexTransfers
(moving between the account's own Funding and Trading), a key without
spot trading, a key whose version differs from the one declared, a key of any
KuCoin site but the global one (KuCoin Turkiye's API is api.kucoin.tr, which
this trader does not speak), an account in Unified Trading Account mode (the
trader speaks only the Classic API), anything of these it cannot read,
balances short of ``--need``, a symbol closed to trading, and a clock more
than three seconds off KuCoin's.  Exit status 0 means every check passed.

A fee that differs from the one ``live_once`` decides with is a WARNING, not
a refusal: it is a cost, and the operator judges it.  KuCoin 5.0 moves
accounts to the Unified mode "from October 2026": run this again on the day
of any test.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from arbsim.config import Config, FeeConfig
from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, require_kucoin
from arbsim.live.kucoin_trade import (
    FUNDING,
    KuCoinTrader,
    OrderRejected,
    OrderUncertain,
    Preflight,
    format_decimal,
    to_decimal,
)

TIMEOUT_SECONDS = 15.0


def parse_needs(pairs: list[str]) -> dict[str, Decimal]:
    """``CURRENCY=AMOUNT`` pairs, amounts read as exact decimals."""
    needs: dict[str, Decimal] = {}
    for pair in pairs:
        currency, _, amount = pair.partition("=")
        try:
            value = Decimal(amount.strip())
        except InvalidOperation as exc:
            raise SystemExit(f"--need {pair!r}: {amount!r} is not a number") from exc
        if not currency.strip() or value < 0:
            raise SystemExit(f"--need {pair!r}: expected CURRENCY=AMOUNT")
        needs[currency.strip().upper()] = value
    return needs


def _percent(rate: Decimal | None) -> str:
    return "unknown" if rate is None else f"{format_decimal(rate * 100)}%"


def fee_lines(report: Preflight, fees: FeeConfig) -> tuple[list[str], list[str]]:
    """Each symbol's taker fee three ways, and a warning wherever they differ.

    The account's own rate (``/api/v1/trade-fees``), the class fee the engine
    reads from the ticker, and what ``live_run``'s decision charges: the class
    fee less the KCS discount with ``--kcs-discount`` (``fees.holds_kcs``).
    The account's rate never shows the KCS discount: KuCoin applies it after
    the fill, as a KCS deduction or rebate.
    """
    lines = ["  taker fee (the account's own; the class fee the engine reads; what live_run decides with)"]
    warnings: list[str] = []
    discount = to_decimal(fees.kcs_discount) if fees.holds_kcs else Decimal(0)
    for symbol, check in report.fees.items():
        decided = check.class_taker * (1 - discount) if check.class_taker is not None else None
        lines.append(
            f"    {symbol:<14} account {_percent(check.taker)}; class fee {_percent(check.class_taker)}; "
            f"decision {_percent(decided)}"
            + (f" (KCS discount of {format_decimal(discount * 100)}% applied)" if discount else "")
        )
        warnings.extend(f"{symbol}: {problem}" for problem in check.problems)
        if check.taker is not None and check.class_taker is not None and check.taker != check.class_taker:
            warnings.append(
                f"{symbol}: the account pays {_percent(check.taker)} a taker order, the ticker's class fee "
                f"is {_percent(check.class_taker)}: check the account's VIP level and the market's fee "
                "class before trading"
            )
        if check.taker is not None and decided is not None and check.taker != decided:
            if discount and check.class_taker is not None and check.taker == check.class_taker:
                lines.append(
                    f"    {'':<14} the account's rate is before the KCS discount, which KuCoin applies after "
                    "each fill (with 'Pay Fees with KCS' on and KCS held); the first real fill shows how"
                )
            else:
                warnings.append(
                    f"{symbol}: live_run decides at {_percent(decided)} and the account is charged "
                    f"{_percent(check.taker)} per order"
                )
    return lines, warnings


def report_lines(
    report: Preflight, symbols: list[str], needs: dict[str, Decimal], fees: FeeConfig | None = None,
    funding: dict[str, Decimal] | None = None,
) -> list[str]:
    """What the operator reads.  Nothing here is a credential."""

    def yes_no(value: bool | None) -> str:
        return "unknown" if value is None else ("yes" if value else "no")

    def or_unknown(value: str) -> str:
        return value or "unknown"

    hf_flag = {"hf": "true", "classic": "false"}.get(report.account_type, "unknown")
    lines = [
        "KUCOIN PREFLIGHT (read-only)",
        f"  site              {or_unknown(report.site_type)} (KYC region {report.region or 'unknown'})",
        f"  account mode      {or_unknown(report.account_mode)}",
        f"  account type      {or_unknown(report.account_type)}: hf/accounts/opened {hf_flag}, spot balances "
        f"under {report.balance_account or 'unknown'}; orders go to /api/v1/hf/orders either way",
        f"  key version       {report.key_version or 'unknown'} (requests declare {report.key_version_sent})",
        f"  key label         {report.key_remark or '-'}",
        f"  permissions       {', '.join(report.permissions) or 'unknown'}"
        + (f"  [refused: {', '.join(report.refused_permissions)}]" if report.refused_permissions else ""),
        f"  can withdraw      {yes_no(report.can_withdraw)}",
        f"  IP restricted     {yes_no(report.ip_restricted)}",
        "  clock skew        "
        + ("unknown" if report.clock_skew_ms is None else f"{report.clock_skew_ms:,} ms"),
    ]
    currencies = set(needs)
    for rules in report.rules.values():
        currencies.update((rules.base_currency, rules.quote_currency))
    lines.append(f"  balances (available, {report.balance_account or 'account type unknown'})")
    for currency in sorted(currencies):
        held = format_decimal(report.balances.get(currency, Decimal(0)))
        need = f"   need {format_decimal(needs[currency])}" if currency in needs else ""
        lines.append(f"    {currency:<10} {held}{need}")
    lines.append("  symbols")
    for symbol in symbols:
        rules = report.rules.get(symbol.upper())
        if rules is None:
            lines.append(f"    {symbol.upper():<14} rules unreadable")
            continue
        lines.append(
            f"    {rules.symbol:<14} trading {'on' if rules.enable_trading else 'OFF'}; "
            f"min size {format_decimal(rules.base_min_size)}, size step "
            f"{format_decimal(rules.base_increment)}, price step "
            f"{format_decimal(rules.price_increment)}, min value "
            f"{format_decimal(max(rules.min_funds, rules.quote_min_size))} {rules.quote_currency}, "
            "price protection "
            + ("not stated" if rules.price_limit_rate is None else _percent(rules.price_limit_rate))
        )
    trade_kcs = report.balances.get("KCS", Decimal(0))
    funding_kcs = (funding or {}).get("KCS", Decimal(0))
    lines.append(f"  KCS (fee)         trading {format_decimal(trade_kcs)}, funding "
                 + (format_decimal(funding_kcs) if funding is not None else "not read"))
    warnings: list[str] = []
    fees = fees or Config().fees
    if report.fees:
        more, warnings = fee_lines(report, fees)
        lines.extend(more)
    if fees.holds_kcs and trade_kcs + funding_kcs <= 0:
        warnings.append("--kcs-discount is asked for, and the account holds no KCS: KuCoin charges the full fee")
    if warnings:
        lines.append("WARNINGS (not refusals; read each):")
        lines.extend(f"  - {warning}" for warning in warnings)
    if report.ok:
        lines.append("RESULT: PASS -- every check passed. Nothing was placed or changed.")
    else:
        lines.append("RESULT: FAIL -- do not arm anything:")
        lines.extend(f"  - {problem}" for problem in report.problems)
    lines.append(
        "Send back: site, account mode, account type, permissions, key version, and the taker fee "
        "lines. Run this again on the day of the test: KuCoin moves accounts to the Unified mode "
        "from October 2026."
    )
    return lines


async def run(
    session,
    credentials: KuCoinCredentials,
    symbols: list[str],
    needs: dict[str, Decimal],
    fees: FeeConfig | None = None,
) -> tuple[int, list[str]]:
    """The whole check against ``session``; returns (exit status, report lines).

    ``fees`` is the fee configuration the decision uses: ``live_once``
    builds ``Config()`` and charges the full class fee unless given
    ``--kcs-discount``; ``main`` passes the same.
    """
    trader = KuCoinTrader(session, credentials, armed=False)
    report = await trader.preflight(symbols, needs)
    try:
        funding = await trader.balances(FUNDING)
    except (OrderRejected, OrderUncertain):
        funding = None
    return (0 if report.ok else 1), report_lines(report, symbols, needs, fees, funding)


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="kucoin_preflight",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--symbols", type=str, default="POP-USDT",
                        help="comma-separated KuCoin symbols, e.g. POP-USDT,AKE-USDT")
    parser.add_argument("--need", action="append", default=[], metavar="CURRENCY=AMOUNT",
                        help="a balance the first trades need; repeatable")
    parser.add_argument("--kcs-discount", action="store_true",
                        help="as live_once --kcs-discount: the decision prices the fee with the 20%% KCS "
                             "discount; by default (as live_once) the full class fee")
    parser.add_argument("--env-file", type=str, default="",
                        help="the key file, read when run from the command line (default: .env in the "
                             "arbsim-keys folder of your user folder; 'none' to skip)")
    args = parser.parse_args(argv)
    symbols = [part.strip().upper() for part in args.symbols.split(",") if part.strip()]
    needs = parse_needs(args.need)
    try:
        credentials = require_kucoin()
    except MissingCredentials as exc:
        print(exc, file=sys.stderr)
        return 1
    timeout = aiohttp.ClientTimeout(total=TIMEOUT_SECONDS)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        fees = Config().fees
        # live_once charges the full class fee unless run with --kcs-discount
        fees.holds_kcs = bool(args.kcs_discount)
        status, lines = await run(session, credentials, symbols, needs, fees)
    print("\n".join(lines))
    return status


if __name__ == "__main__":
    from arbsim.live import envfile

    envfile.load_for_script(sys.argv[1:])
    if sys.platform == "win32":
        # the selector loop, as every dry run used: the proactor loop prints a
        # harmless "Event loop is closed" traceback at exit on Python 3.10
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
