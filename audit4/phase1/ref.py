"""Independent reference implementation of arbsim's taker/maker cycle arithmetic.

Written for audit4 phase 1 from the paper's conventions (Schwertfeger & Vogt
2026, Eq. 1-5, 32-43) and the engine's documented conventions (docstrings
only). It does NOT import arbsim and shares no code with audit3.

Conventions (all amounts in whole tokens / USD):

* KuCoin taker fee = takerFeeRate x takerCoefficient x (1 - KCS discount).
  The fee is charged on the quote amount actually filled: a buy pays
  quote x (1 + f), a sell receives quote x (1 - f).
* Pool: constant product, fee taken from the input (Uniswap V2):
      out = R_out * x(1-f) / (R_in + x(1-f))
  with R = reserve x concentration for concentrated pools priced through a
  synthetic balanced pool (half the TVL each side at the true price).
* Stablecoins at par; a two-point pool quoted in a stable other than USDT pays
  a conversion fee on the DEX leg's USD amount.
* Gas: one swap per cycle.
* Triangular (pool quoted in a bridge B, traded on KuCoin as B-USDT):
    buy CEX / sell DEX: USDT -> token (CEX asks), token -> B (pool),
                        B -> USDT (CEX bridge bids).          Eq. 32, 36-39
    buy DEX / sell CEX: B -> token (pool, B amount = notional / P_B),
                        token -> USDT (CEX bids),
                        USDT -> the same B back (CEX bridge asks). Eq. 40-43
  A cycle whose book cannot absorb a leg in full is not executable.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# --------------------------------------------------------------------------
# Fees
# --------------------------------------------------------------------------


def kucoin_taker_fee(taker_rate: float, coefficient: float, kcs_discount: float = 0.2,
                     holds_kcs: bool = True) -> float:
    fee = taker_rate * coefficient
    return fee * (1.0 - kcs_discount) if holds_kcs else fee


# --------------------------------------------------------------------------
# Book walking. Books are lists of (price, size) pairs, bids descending and
# asks ascending. Walks are done with an explicit running sum.
# --------------------------------------------------------------------------


@dataclass
class Walk:
    base: float
    quote: float
    complete: bool
    levels: list = field(default_factory=list)


def spend_quote_on_asks(asks, budget: float) -> Walk:
    """Buy base with a fixed quote budget."""
    base = quote = 0.0
    taken = []
    left = budget
    for price, size in asks:
        if left <= 0:
            break
        cap = price * size
        if cap >= left:
            q = left / price
            base += q
            quote += left
            taken.append((price, q))
            left = 0.0
            break
        base += size
        quote += cap
        taken.append((price, size))
        left -= cap
    complete = budget > 0 and quote >= budget * (1 - 1e-12)
    return Walk(base, quote, complete, taken)


def sell_base_into_bids(bids, quantity: float) -> Walk:
    base = quote = 0.0
    taken = []
    left = quantity
    for price, size in bids:
        if left <= 0:
            break
        q = min(size, left)
        base += q
        quote += q * price
        taken.append((price, q))
        left -= q
    complete = quantity > 0 and base >= quantity * (1 - 1e-12)
    return Walk(base, quote, complete, taken)


def buy_exact_base_from_asks(asks, quantity: float) -> Walk:
    """Buy exactly ``quantity`` of base (closed form, level by level)."""
    base = quote = 0.0
    taken = []
    left = quantity
    for price, size in asks:
        if left <= 0:
            break
        q = min(size, left)
        base += q
        quote += q * price
        taken.append((price, q))
        left -= q
    complete = quantity > 0 and base >= quantity * (1 - 1e-12)
    return Walk(base, quote, complete, taken)


# --------------------------------------------------------------------------
# Pools
# --------------------------------------------------------------------------


@dataclass
class RefPool:
    base: float      # token reserve (whole tokens)
    quote: float     # quote reserve (stable or bridge)
    fee: float
    concentration: float = 1.0

    @property
    def price(self) -> float:
        return self.quote / self.base

    def out_for_quote_in(self, x: float) -> float:
        """Spend x quote, receive base."""
        rin, rout = self.quote * self.concentration, self.base * self.concentration
        xe = x * (1.0 - self.fee)
        return rout * xe / (rin + xe)

    def out_for_base_in(self, x: float) -> float:
        """Spend x base, receive quote."""
        rin, rout = self.base * self.concentration, self.quote * self.concentration
        xe = x * (1.0 - self.fee)
        return rout * xe / (rin + xe)

    def quote_in_for_base_out(self, y: float) -> float:
        """Quote needed to receive exactly y base (raises if impossible)."""
        rin, rout = self.quote * self.concentration, self.base * self.concentration
        if y >= rout:
            raise ValueError("pool too shallow")
        # (rin + xe)(rout - y) = rin*rout
        xe = rin * rout / (rout - y) - rin
        return xe / (1.0 - self.fee)


def synthetic_balanced_reserves(liquidity_usd: float, price_native: float, price_usd: float):
    """Half the TVL on each side at the true price (engine convention for
    concentrated pools). Returns (base, quote)."""
    quote_price_usd = price_usd / price_native  # USD per quote unit
    base = (liquidity_usd / 2.0) / price_usd
    quote = (liquidity_usd / 2.0) / quote_price_usd
    return base, quote


# --------------------------------------------------------------------------
# Cycles
# --------------------------------------------------------------------------


@dataclass
class Case:
    """One pricing instant for one route (plain data, no arbsim types)."""

    triangular: bool
    token_bids: list
    token_asks: list
    pool: RefPool
    token_fee: float          # effective taker fee on the token market
    bridge_fee: float = 0.0   # effective taker fee on the bridge market
    bridge_bids: list = field(default_factory=list)
    bridge_asks: list = field(default_factory=list)
    bridge_price_usd: float = 1.0
    gas_usd: float = 0.0
    needs_conversion: bool = False
    conversion_fee: float = 0.0


@dataclass
class Result:
    ok: bool
    reason: str = ""
    usd_out: float = 0.0
    usd_in: float = 0.0
    tokens: float = 0.0
    dex_amount_in: float = 0.0
    cex_fees: float = 0.0   # token + bridge taker fees + stable conversion (USD)

    @property
    def profit(self) -> float:
        return self.usd_in - self.usd_out


def taker_buy_cex_sell_dex(c: Case, notional: float) -> Result:
    if notional <= 0:
        return Result(False, "zero notional")
    w = spend_quote_on_asks(c.token_asks, notional)
    if not w.complete or w.base <= 0:
        return Result(False, "cex ask depth")
    out = w.quote * (1.0 + c.token_fee) + c.gas_usd
    fees = w.quote * c.token_fee
    tokens = w.base
    received = c.pool.out_for_base_in(tokens)
    if c.triangular:
        wb = sell_base_into_bids(c.bridge_bids, received)
        if not wb.complete or wb.base <= 0:
            return Result(False, "bridge bid depth", out, 0.0, tokens, tokens)
        usd_in = wb.quote * (1.0 - c.bridge_fee)
        fees += wb.quote * c.bridge_fee
    else:
        usd_in = received
        if c.needs_conversion:
            usd_in -= received * c.conversion_fee
            fees += received * c.conversion_fee
    return Result(True, "", out, usd_in, tokens, tokens, fees)


def taker_buy_dex_sell_cex(c: Case, notional: float) -> Result:
    if notional <= 0:
        return Result(False, "zero notional")
    quote_price = c.bridge_price_usd if c.triangular else 1.0
    if quote_price <= 0:
        return Result(False, "no quote price")
    quote_in = notional / quote_price
    tokens = c.pool.out_for_quote_in(quote_in)
    if tokens <= 0:
        return Result(False, "dex produced nothing")
    conversion = notional * c.conversion_fee if (c.needs_conversion and not c.triangular) else 0.0
    out = c.gas_usd + conversion + (0.0 if c.triangular else notional)
    ws = sell_base_into_bids(c.token_bids, tokens)
    if not ws.complete:
        return Result(False, "cex bid depth", out, 0.0, tokens, quote_in)
    usd_in = ws.quote * (1.0 - c.token_fee)
    fees = conversion + ws.quote * c.token_fee
    if c.triangular:
        wb = buy_exact_base_from_asks(c.bridge_asks, quote_in)
        if not wb.complete:
            return Result(False, "bridge ask depth", out, usd_in, tokens, quote_in)
        out += wb.quote * (1.0 + c.bridge_fee)
        fees += wb.quote * c.bridge_fee
    return Result(True, "", out, usd_in, tokens, quote_in, fees)


def maker_cycle(c: Case, side: str, fill_notional: float, fill_price: float,
                maker_fee: float) -> Result:
    """The paper's maker cycle (Eq. 32-43), for completeness."""
    qty = fill_notional / fill_price
    fee = fill_notional * maker_fee
    if side == "bid":
        out = fill_notional + fee + c.gas_usd
        received = c.pool.out_for_base_in(qty)
        if c.triangular:
            wb = sell_base_into_bids(c.bridge_bids, received)
            if not wb.complete:
                return Result(False, "bridge bid depth")
            usd_in = wb.quote * (1.0 - c.bridge_fee)
        else:
            usd_in = received - (received * c.conversion_fee if c.needs_conversion else 0.0)
        return Result(True, "", out, usd_in, qty, qty)
    usd_in = fill_notional - fee
    try:
        need = c.pool.quote_in_for_base_out(qty)
    except ValueError:
        return Result(False, "pool too shallow")
    out = c.gas_usd
    if c.triangular:
        wb = buy_exact_base_from_asks(c.bridge_asks, need)
        if not wb.complete:
            return Result(False, "bridge ask depth")
        out += wb.quote * (1.0 + c.bridge_fee)
    else:
        out += need + (need * c.conversion_fee if c.needs_conversion else 0.0)
    return Result(True, "", out, usd_in, qty, need)
