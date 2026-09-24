"""Read, with your own KuCoin key, what a first order depends on; change nothing.

Run it in your own shell, with the key in your environment and nowhere else:

    set KUCOIN_API_KEY=...          (CMD; on a Unix shell, export)
    set KUCOIN_API_SECRET=...
    set KUCOIN_API_PASSPHRASE=...
    set KUCOIN_API_KEY_VERSION=2    (optional: the version API Management shows)
    python -m scripts.kucoin_preflight --symbols POP-USDT --need USDT=100 --need POP=2000

It sends GET requests only -- the key's own record, the account type, the
balances, each symbol's rules and KuCoin's clock -- through a trader built
unarmed, and a GET is all an unarmed trader transmits.  It prints no secret:
not the key, the secret, the passphrase or a signature.

It refuses (exit status 1, each problem listed) a key that can withdraw, a
key without spot trading, a key whose version differs from the one declared,
a high-frequency account (the trader speaks only the classic endpoints),
balances short of ``--need``, a symbol closed to trading, and a clock more
than three seconds off KuCoin's.  Exit status 0 means every check passed.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from decimal import Decimal, InvalidOperation
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

from arbsim.live.credentials import KuCoinCredentials, MissingCredentials, require_kucoin
from arbsim.live.kucoin_trade import KuCoinTrader, Preflight, format_decimal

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


def report_lines(report: Preflight, symbols: list[str], needs: dict[str, Decimal]) -> list[str]:
    """What the operator reads.  Nothing here is a credential."""

    def yes_no(value: bool | None) -> str:
        return "unknown" if value is None else ("yes" if value else "no")

    lines = [
        "KUCOIN PREFLIGHT (read-only)",
        f"  account type      {report.account_type or 'unknown'}",
        f"  key version       {report.key_version or 'unknown'} (requests declare {report.key_version_sent})",
        f"  key label         {report.key_remark or '-'}",
        f"  permissions       {', '.join(report.permissions) or 'unknown'}",
        f"  can withdraw      {yes_no(report.can_withdraw)}",
        f"  IP restricted     {yes_no(report.ip_restricted)}",
        "  clock skew        "
        + ("unknown" if report.clock_skew_ms is None else f"{report.clock_skew_ms:,} ms"),
    ]
    currencies = set(needs)
    for rules in report.rules.values():
        currencies.update((rules.base_currency, rules.quote_currency))
    lines.append("  balances (available)")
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
            f"{format_decimal(max(rules.min_funds, rules.quote_min_size))} {rules.quote_currency}"
        )
    if report.ok:
        lines.append("RESULT: PASS -- every check passed. Nothing was placed or changed.")
    else:
        lines.append("RESULT: FAIL -- do not arm anything:")
        lines.extend(f"  - {problem}" for problem in report.problems)
    return lines


async def run(
    session, credentials: KuCoinCredentials, symbols: list[str], needs: dict[str, Decimal]
) -> tuple[int, list[str]]:
    """The whole check against ``session``; returns (exit status, report lines)."""
    trader = KuCoinTrader(session, credentials, armed=False)
    report = await trader.preflight(symbols, needs)
    return (0 if report.ok else 1), report_lines(report, symbols, needs)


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
        status, lines = await run(session, credentials, symbols, needs)
    print("\n".join(lines))
    return status


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
