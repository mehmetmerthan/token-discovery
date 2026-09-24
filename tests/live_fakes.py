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


class OpenRails:
    """Rails that allow everything and remember what they were told.

    For tests about something other than the caps: an armed trader must be
    given rails, and these record the calls without refusing any.
    """

    def __init__(self):
        self.halted = ""
        self.events: list[tuple[str, dict]] = []
        self.orders: list[tuple[float, str]] = []
        self.settled: list[float] = []

    def is_halted(self):
        return (bool(self.halted), self.halted)

    def check(self, notional_usd, now=None, **kwargs):
        if self.halted:
            from arbsim.live.safety import TradingHalted

            raise TradingHalted(self.halted)

    def record(self, event, payload):
        self.events.append((event, payload))
        return True

    def halt(self, reason):
        self.halted = reason

    def note_order(self, notional_usd, kind="swap"):
        self.orders.append((notional_usd, kind))

    def note_settled(self, pnl_usd):
        self.settled.append(pnl_usd)

    def note_pnl(self, pnl_usd):
        self.settled.append(pnl_usd)
