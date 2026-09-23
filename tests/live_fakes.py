"""Small shared pieces for the live-path tests.

Only what several test modules need and would otherwise each redefine:
symbol rules loose enough not to be the thing under test.
"""

from __future__ import annotations

from arbsim.live.kucoin_trade import SymbolRules


def loose_rules(symbol: str = "POP-USDT") -> SymbolRules:
    """Rules that accept any sensible test order, so a test about something
    else is not refused by an increment."""
    base, quote = symbol.upper().split("-")
    return SymbolRules.from_api(
        {
            "symbol": symbol.upper(),
            "baseCurrency": base,
            "quoteCurrency": quote,
            "baseMinSize": "0.0001",
            "quoteMinSize": "0.01",
            "baseMaxSize": "100000000000",
            "baseIncrement": "0.0001",
            "quoteIncrement": "0.000001",
            "priceIncrement": "0.00000001",
            "minFunds": "0.1",
            "enableTrading": True,
        }
    )


async def serve_loose_rules(symbol: str, max_age: float | None = None) -> SymbolRules:
    return loose_rules(symbol)
