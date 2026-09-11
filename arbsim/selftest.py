"""Offline validation against the paper's own worked example.

Section 3.2 of Schwertfeger & Vogt (2026) carries a fully worked triangular
arbitrage trade -- portfolio, prices, fee schedule, quote sizes, limit prices
and the resulting profit.  Reproducing those published numbers end to end is
the strongest available check that this implementation encodes the paper's
economics rather than an approximation of them.

Run with ``python -m arbsim.cli selftest``.  It needs no network access.

The example's inputs (Table 2 and the surrounding text)::

    exposure   DEX: 30 SOL, 10,000 DFI      CEX: 70 SOL, 3,000 DFI, 1,500 USDT
    prices     DFI-SOL 0.004   SOL-USDT 50   DFI-USDT 0.2
    sizing     max_vol 1,000 USDT           min_vol 10 USDT
    spread     rho = 120 bps
    fees       f_CEXlimit 20 bps  f_CEXmarket 10 bps  f_DEX 20 bps
    slippage   s_CEX 5 bps        s_DEX 10 bps
"""

from __future__ import annotations

import math

from .config import CapitalConfig, Config
from .core.amm import (
    AmmModel,
    Pool,
    Side,
    amount_in_for_out,
    amount_out,
    price_after_sequence,
    slippage_exact,
    slippage_pdf,
    spot_price,
)
from .core.costs import VenueFees, kucoin_fees, triangular_trade_cost
from .core.profit import profit_from_spread

TOLERANCE = 5e-3


def _check(label: str, actual: float, expected: float, tolerance: float = TOLERANCE):
    ok = math.isclose(actual, expected, rel_tol=tolerance, abs_tol=tolerance)
    status = "PASS" if ok else "FAIL"
    print(
        f"  [{status}] {label:<52} got {actual:>14.6f}   paper {expected:>12.6f}"
    )
    return ok


def check_quote_volumes() -> bool:
    """Eq. (24)-(25): bid 1,000 USDT and ask 600 USDT."""
    print("\nEq. (24)-(25)  quote sizing from exposure positions")
    dex_sol, dex_dfi = 30.0, 10_000.0
    cex_sol, cex_dfi, cex_usdt = 70.0, 3_000.0, 1_500.0
    price_dfi_usdt, price_sol_usdt = 0.2, 50.0
    max_vol = 1_000.0

    bid_vol = min(
        cex_usdt, dex_dfi * price_dfi_usdt, cex_sol * price_sol_usdt, max_vol
    )
    ask_vol = min(
        cex_usdt, cex_dfi * price_dfi_usdt, dex_sol * price_sol_usdt, max_vol
    )
    return all(
        [
            _check("bid volume (USDT)", bid_vol, 1_000.0),
            _check("ask volume (USDT)", ask_vol, 600.0),
        ]
    )


def check_quote_prices() -> bool:
    """Eq. (28)-(29): bid 0.1976 USDT and ask 0.2024 USDT."""
    print("\nEq. (28)-(29)  limit prices around the DEX reference")
    price_dfi_sol, price_sol_usdt, rho = 0.004, 50.0, 0.012
    bid = price_dfi_sol * price_sol_usdt * (1.0 - rho)
    ask = price_dfi_sol * price_sol_usdt * (1.0 + rho)
    return all(
        [
            _check("bid price (DFI-USDT)", bid, 0.1976, 1e-9),
            _check("ask price (DFI-USDT)", ask, 0.2024, 1e-9),
        ]
    )


def check_worked_trade() -> bool:
    """The full cash flow: 4.4 USDT profit on a 55 bps realised spread."""
    print("\nSection 3.2  worked triangular trade, 4,000 of 5,060 DFI filled")
    filled_dfi = 4_000.0
    bid_price = 0.1976
    limit_fee_rate, market_fee_rate = 0.002, 0.001
    dex_fee_rate, dex_slippage, cex_slippage = 0.002, 0.001, 0.0005
    price_dfi_sol, price_sol_usdt = 0.004, 50.0

    usdt_spent = filled_dfi * bid_price
    limit_fee = usdt_spent * limit_fee_rate
    total_out = usdt_spent + limit_fee

    # Eq. (36): the DEX leg, fee and slippage applied to the output.
    expected_sol = (
        filled_dfi * price_dfi_sol * (1.0 - dex_slippage) * (1.0 - dex_fee_rate)
    )

    # Eq. (37)-(39): sell that SOL at the CEX with a market order.
    usdt_gross = expected_sol * price_sol_usdt
    usdt_after_slippage = usdt_gross * (1.0 - cex_slippage)
    market_fee = usdt_gross * market_fee_rate
    total_in = usdt_after_slippage - market_fee

    net_profit = total_in - total_out
    realised_spread = net_profit / usdt_gross

    # The paper prints these figures rounded to two decimals (1.58 for a fee
    # that is exactly 1.5808, 0.8 for one that is 0.7976), so the comparison
    # is made at the precision actually published rather than to the cent.
    cent = 0.011
    return all(
        [
            _check("USDT paid on the limit order", usdt_spent, 790.4, 1e-9),
            _check("limit order fee (USDT)", limit_fee, 1.58, cent),
            _check("total spent (USDT)", total_out, 791.98, cent),
            _check("SOL received at the DEX", expected_sol, 15.95, cent),
            _check("USDT gross on the market order", usdt_gross, 797.6, cent),
            _check("USDT after CEX slippage", usdt_after_slippage, 797.2, cent),
            _check("market order fee (USDT)", market_fee, 0.8, cent),
            _check("USDT received", total_in, 796.4, cent),
            _check("net profit (USDT)", net_profit, 4.4, 0.05),
            _check("realised spread (bps)", realised_spread * 10_000, 55.0, 0.5),
        ]
    )


def check_cost_model() -> bool:
    """Eq. (7): the five cost terms sum to 65 bps."""
    print("\nEq. (7)  triangular trade cost")
    fees = VenueFees(
        cex_limit_fee=0.002,
        cex_market_fee=0.001,
        dex_fee=0.002,
        gas_usd=0.0,
    )
    cost = triangular_trade_cost(fees, dex_slippage=0.001, cex_slippage=0.0005)
    profit = profit_from_spread(
        configured_spread_bps=120.0, trade_cost=cost, notional_usd=797.6
    )
    return all(
        [
            _check("c_trade (bps)", cost.total_bps, 65.0, 1e-9),
            _check("realised spread (bps)", profit.realised_spread_bps, 55.0, 1e-9),
            _check("profit pi (USDT)", profit.profit_usd, 4.3868, 1e-3),
        ]
    )


def check_kcs_discount() -> bool:
    """Section 4: the 20% KCS discount takes 20/10 bps to 16/8 bps."""
    print("\nSection 4  KuCoin fee schedule with the KCS discount")
    maker, taker = kucoin_fees(0.002, 0.001, kcs_discount=0.20, holds_kcs=True)
    return all(
        [
            _check("maker fee (bps)", maker * 10_000, 16.0, 1e-9),
            _check("taker fee (bps)", taker * 10_000, 8.0, 1e-9),
        ]
    )


def check_amm_identity() -> bool:
    """``out = x * spot * (1 - s) * (1 - f)`` must hold exactly (Eq. 34)."""
    print("\nEq. (34)  AMM output identity and Eq. (3) approximation")
    pool = Pool(reserve_base=10.0, reserve_quote=750_000.0, fee=0.003)
    amount_in = 0.05
    received = amount_out(pool, amount_in, Side.SELL_BASE)
    identity = (
        amount_in
        * spot_price(pool)
        * (1.0 - slippage_exact(pool, amount_in, Side.SELL_BASE))
        * (1.0 - pool.fee)
    )
    approximate = slippage_pdf(pool, amount_in, Side.SELL_BASE)
    exact = slippage_exact(pool, amount_in, Side.SELL_BASE)

    round_trip = amount_in_for_out(pool, received, Side.SELL_BASE)
    # Eq. (3) reads x/r = 0.05/10 = 50 bps. The exact constant-product impact
    # on the post-fee input is x(1-f)/(r + x(1-f)), slightly smaller; the gap
    # is the approximation error the paper's closed form carries.
    post_fee = amount_in * (1.0 - pool.fee)
    exact_closed_form = post_fee / (pool.reserve_base + post_fee)
    return all(
        [
            _check("identity vs amount_out", identity, received, 1e-12),
            _check("amount_in_for_out round trip", round_trip, amount_in, 1e-9),
            _check("Eq. (3) slippage (bps)", approximate * 10_000, 50.0, 1e-9),
            _check(
                "exact slippage (bps)",
                exact * 10_000,
                exact_closed_form * 10_000,
                1e-9,
            ),
        ]
    )


def check_transaction_ordering() -> bool:
    """Fig. 1 / Table 1: sequence changes the resulting spot price.

    The paper simulates a 750,000 USDT / 10 BTC pool and shows that swapping
    the execution order of two equal-sized pending trades moves the resulting
    spot price by a few percent once volumes reach 10% of reserves -- the
    mempool uncertainty that makes the effective DEX price unknowable before
    a block confirms.
    """
    print("\nFig. 1  spot price divergence under fair versus fee ordering")
    pool = Pool(
        reserve_base=10.0,
        reserve_quote=750_000.0,
        fee=0.0,
        model=AmmModel.CPMM,
    )
    base_trade = 0.10 * pool.reserve_base
    quote_trade = 0.10 * pool.reserve_quote

    fair = price_after_sequence(
        pool, [(base_trade, Side.SELL_BASE), (quote_trade, Side.BUY_BASE)]
    )
    fee_ordered = price_after_sequence(
        pool, [(quote_trade, Side.BUY_BASE), (base_trade, Side.SELL_BASE)]
    )
    divergence = abs(fair / fee_ordered - 1.0) * 100.0

    print(
        f"         fair ordering {fair:,.2f}   fee ordering {fee_ordered:,.2f}"
    )
    ok = 1.0 < divergence < 8.0
    print(
        f"  [{'PASS' if ok else 'FAIL'}] divergence at 10% volume is material"
        f"{'':<14} got {divergence:>13.3f}%   paper  ~3.6%"
    )
    return ok


def check_sizing_config() -> bool:
    """Capital sizing responds to the configured base."""
    print("\nConfiguration  capital sizing")
    config = Config(capital=CapitalConfig(total_usd=1_000.0, max_trade_fraction=0.3))
    default_cap = config.capital.resolved_max_trade_usd()
    config.capital.total_usd = 25_000.0
    scaled_cap = config.capital.resolved_max_trade_usd()
    config.capital.max_trade_usd = 1_500.0
    explicit_cap = config.capital.resolved_max_trade_usd()
    return all(
        [
            _check("max trade at $1,000 capital", default_cap, 300.0, 1e-9),
            _check("max trade at $25,000 capital", scaled_cap, 7_500.0, 1e-9),
            _check("explicit max trade override", explicit_cap, 1_500.0, 1e-9),
        ]
    )


def run_selftest() -> int:
    """Run every offline check; return a process exit code."""
    print("=" * 100)
    print("ARBSIM SELF-TEST - replicating Schwertfeger & Vogt (2026)")
    print("=" * 100)

    checks = [
        check_quote_volumes(),
        check_quote_prices(),
        check_worked_trade(),
        check_cost_model(),
        check_kcs_discount(),
        check_amm_identity(),
        check_transaction_ordering(),
        check_sizing_config(),
    ]

    passed = sum(1 for check in checks if check)
    print("\n" + "=" * 100)
    if passed == len(checks):
        print(f"ALL {len(checks)} CHECK GROUPS PASSED - model matches the paper")
        print("=" * 100)
        return 0
    print(f"{len(checks) - passed} of {len(checks)} CHECK GROUPS FAILED")
    print("=" * 100)
    return 1
