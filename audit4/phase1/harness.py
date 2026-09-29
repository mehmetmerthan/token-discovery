"""Random case generation and the engine adapter for the phase-1 comparison.

The generator produces plain data (``ref.Case`` plus the raw parameters). The
adapter turns the same parameters into the engine's own objects through the
engine's own constructors and parsers (ticker fee parsing, reserve
reconciliation for concentrated pools, ``DexPool.to_pool``, ``OrderBook.from_raw``)
and calls ``arbsim.sim.execution.execute_taker_cycle`` / ``execute_maker_cycle``.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field

from . import ref

TOPOLOGIES = ("two_point", "triangular")
DIRECTIONS = ("buy_cex_sell_dex", "buy_dex_sell_cex")

POOL_FEES = (0.0001, 0.0005, 0.001, 0.0025, 0.003, 0.01)


def _logu(rng: random.Random, lo: float, hi: float) -> float:
    return math.exp(rng.uniform(math.log(lo), math.log(hi)))


def _book(rng: random.Random, mid: float, n_bids: int, n_asks: int, spread_bps: float,
          level_usd: tuple[float, float]):
    half = spread_bps / 20_000.0
    bids, asks = [], []
    p = mid * (1 - half)
    for _ in range(n_bids):
        bids.append((p, _logu(rng, *level_usd) / p))
        p *= 1 - _logu(rng, 0.1, 150) / 10_000.0
    p = mid * (1 + half)
    for _ in range(n_asks):
        asks.append((p, _logu(rng, *level_usd) / p))
        p *= 1 + _logu(rng, 0.1, 150) / 10_000.0
    return bids, asks


@dataclass
class Params:
    """Everything that defines one case, in venue terms."""

    topology: str
    direction: str
    token_mid_usd: float
    token_bids: list
    token_asks: list
    taker_rate: float
    taker_coef: int
    maker_rate: float
    maker_coef: int
    pool_kind: str               # "v2" or "v3" (synthetic balanced)
    pool_fee: float
    concentration: float
    reserve_base: float
    reserve_quote: float
    liquidity_usd: float
    price_native: float          # token price in pool quote units
    price_usd: float             # token price in USD
    gas_usd: float
    notional: float
    needs_conversion: bool = False
    bridge_mid_usd: float = 1.0
    bridge_price_usd: float = 1.0
    bridge_bids: list = field(default_factory=list)
    bridge_asks: list = field(default_factory=list)
    bridge_coef: int = 1
    label: str = ""

    # derived by the reference side
    def ref_case(self, conversion_fee: float = 0.0001, kcs: float = 0.2) -> ref.Case:
        if self.pool_kind == "v2":
            base, quote = self.reserve_base, self.reserve_quote
            conc = 1.0
        else:
            base, quote = ref.synthetic_balanced_reserves(
                self.liquidity_usd, self.price_native, self.price_usd)
            conc = self.concentration
        return ref.Case(
            triangular=self.topology == "triangular",
            token_bids=self.token_bids,
            token_asks=self.token_asks,
            pool=ref.RefPool(base, quote, self.pool_fee, conc),
            token_fee=ref.kucoin_taker_fee(self.taker_rate, self.taker_coef, kcs),
            bridge_fee=ref.kucoin_taker_fee(self.taker_rate, self.bridge_coef, kcs),
            bridge_bids=self.bridge_bids,
            bridge_asks=self.bridge_asks,
            bridge_price_usd=self.bridge_price_usd,
            gas_usd=self.gas_usd,
            needs_conversion=self.needs_conversion,
            conversion_fee=conversion_fee,
        )


def generate(rng: random.Random, topology: str, direction: str, edge: str | None = None) -> Params:
    """One random case. ``edge`` forces a named edge case."""
    tri = topology == "triangular"
    token_mid = _logu(rng, 1e-6, 2_000.0)
    n_b, n_a = rng.randint(1, 30), rng.randint(1, 30)
    level_usd = (1.0, 5_000.0)
    if edge == "thin_book":
        n_b, n_a = rng.randint(1, 3), rng.randint(1, 3)
        level_usd = (0.5, 50.0)
    bids, asks = _book(rng, token_mid, n_b, n_a, _logu(rng, 0.5, 400), level_usd)

    # Pool priced within +-800 bps of the CEX mid.
    gap = rng.uniform(-0.08, 0.08)
    token_usd_pool = token_mid * (1 + gap)
    if tri:
        bridge_mid = _logu(rng, 0.3, 5_000.0)
        bb, ba = _book(rng, bridge_mid, rng.randint(1, 30), rng.randint(1, 30),
                       _logu(rng, 0.2, 60), (5.0, 50_000.0))
        if edge == "thin_bridge":
            bb, ba = _book(rng, bridge_mid, 1, 1, 5.0, (0.5, 20.0))
        # The engine's bridge price is a ticker mid; allow it to sit off the book mid.
        bridge_price_usd = bridge_mid * (1 + rng.uniform(-0.003, 0.003))
        price_native = token_usd_pool / bridge_price_usd
    else:
        bridge_mid, bb, ba, bridge_price_usd = 1.0, [], [], 1.0
        price_native = token_usd_pool

    tvl = _logu(rng, 2_000.0, 20_000_000.0)
    if edge == "small_pool":
        tvl = _logu(rng, 20.0, 2_000.0)
    pool_kind = "v3" if rng.random() < 0.35 else "v2"
    conc = 1.0
    if pool_kind == "v3":
        conc = rng.choice((1.0, 1.0, 2.5, _logu(rng, 1.0, 10.0)))
    fee = rng.choice(POOL_FEES) if rng.random() < 0.8 else rng.uniform(0.0, 0.03)

    # V2: reported reserves consistent with the price (as the parser guarantees).
    reserve_base = (tvl / 2.0) / token_usd_pool
    reserve_quote = reserve_base * price_native

    notional = _logu(rng, 1.0, 1_000.0)
    if edge == "tiny":
        notional = _logu(rng, 0.001, 1.0)
    elif edge == "exact_book":
        side = asks if direction == "buy_cex_sell_dex" else bids
        notional = sum(p * s for p, s in side) * rng.choice((1.0, 0.999999, 1.000001))

    coef = rng.choice((1, 2, 3))
    return Params(
        topology=topology,
        direction=direction,
        token_mid_usd=token_mid,
        token_bids=bids,
        token_asks=asks,
        taker_rate=0.001,
        taker_coef=coef,
        maker_rate=0.001,
        maker_coef=coef,
        pool_kind=pool_kind,
        pool_fee=fee,
        concentration=conc,
        reserve_base=reserve_base,
        reserve_quote=reserve_quote,
        liquidity_usd=tvl,
        price_native=price_native,
        price_usd=token_usd_pool,
        gas_usd=_logu(rng, 0.001, 5.0),
        notional=notional,
        needs_conversion=(not tri) and rng.random() < 0.3,
        bridge_mid_usd=bridge_mid,
        bridge_price_usd=bridge_price_usd,
        bridge_bids=bb,
        bridge_asks=ba,
        bridge_coef=rng.choice((1, 1, 1, 2)),
        label=edge or "random",
    )


# --------------------------------------------------------------------------
# Engine side
# --------------------------------------------------------------------------


def engine_objects(p: Params):
    """Build the engine's Route, MarketView and Config from the same parameters."""
    from arbsim.config import Config
    from arbsim.core.models import ChainToken, DexPool, Route, Strategy
    from arbsim.core.orderbook import OrderBook
    from arbsim.exchanges.dexscreener import _reconcile_reserves
    from arbsim.exchanges.kucoin import fees_from_ticker
    from arbsim.sim.execution import MarketView

    tri = p.topology == "triangular"
    if p.pool_kind == "v2":
        rb, rq, model, conc = p.reserve_base, p.reserve_quote, None, 1.0
        from arbsim.core.amm import AmmModel
        model = AmmModel.CPMM
        labels = ("v2",)
    else:
        labels = ("v3",)
        # Feed-style record whose total balances do NOT match the price, so
        # the engine's parser must synthesise balanced reserves from TVL.
        rec = _reconcile_reserves(
            reserve_base=p.reserve_base * 3.7,
            reserve_quote=p.reserve_quote * 0.4,
            price_native=p.price_native,
            price_usd=p.price_usd,
            liquidity_usd=p.liquidity_usd,
            labels=labels,
            concentration_factor=p.concentration,
        )
        rb, rq, model, conc, _source, _err = rec

    pool = DexPool(
        pair_address="0xpool", chain_id="bsc", dex_id="pancakeswap", labels=labels,
        base_symbol="TKN", base_address="0xbase",
        quote_symbol="WBNB" if tri else ("USDC" if p.needs_conversion else "USDT"),
        quote_address="0xquote", price_native=p.price_native, price_usd=p.price_usd,
        reserve_base=rb, reserve_quote=rq, liquidity_usd=p.liquidity_usd,
        volume_24h_usd=1e6, txns_24h=1000, created_at_ms=0, fee=p.pool_fee,
        amm_model=model, concentration=conc,
    )
    token_fees = fees_from_ticker({
        "takerFeeRate": str(p.taker_rate), "takerCoefficient": str(p.taker_coef),
        "makerFeeRate": str(p.maker_rate), "makerCoefficient": str(p.maker_coef),
    })
    bridge_fees = fees_from_ticker({
        "takerFeeRate": str(p.taker_rate), "takerCoefficient": str(p.bridge_coef),
        "makerFeeRate": str(p.taker_rate), "makerCoefficient": str(p.bridge_coef),
    }) if tri else None
    route = Route(
        token_symbol="TKN",
        strategy=Strategy.TRIANGULAR if tri else Strategy.TWO_POINT,
        pool=pool,
        cex_symbol="TKN-USDT",
        bridge_symbol="BNB-USDT" if tri else "",
        needs_stable_conversion=p.needs_conversion,
        chain_token=ChainToken("TKN", "bsc", "0xbase"),
        gas_usd=p.gas_usd,
    )
    route.adopt_cex_fees(token_fees, bridge_fees)

    def raw(levels):
        return [[repr(a), repr(b)] for a, b in levels]

    token_book = OrderBook.from_raw("TKN-USDT", raw(p.token_bids), raw(p.token_asks))
    bridge_book = (
        OrderBook.from_raw("BNB-USDT", raw(p.bridge_bids), raw(p.bridge_asks)) if tri else None
    )
    view = MarketView(route, pool.to_pool(), token_book, bridge_book,
                      p.bridge_price_usd if tri else 0.0)
    config = Config()
    return route, view, config


def engine_taker(p: Params):
    from arbsim.core.models import Direction
    from arbsim.sim.execution import execute_taker_cycle

    _route, view, config = engine_objects(p)
    direction = Direction(p.direction)
    return execute_taker_cycle(view, direction, p.notional, config)


def engine_maker(p: Params, side: str, fill_price: float):
    from arbsim.sim.execution import execute_maker_cycle

    _route, view, config = engine_objects(p)
    return execute_maker_cycle(view, side, p.notional, fill_price, config)


def reference_taker(p: Params) -> ref.Result:
    case = p.ref_case()
    if p.direction == "buy_cex_sell_dex":
        return ref.taker_buy_cex_sell_dex(case, p.notional)
    return ref.taker_buy_dex_sell_cex(case, p.notional)


def compare(p: Params) -> dict:
    """Run both and return a comparison row."""
    trip = engine_taker(p)
    mine = reference_taker(p)
    row = {
        "topology": p.topology,
        "direction": p.direction,
        "label": p.label,
        "notional": p.notional,
        "engine_ok": not trip.aborted,
        "ref_ok": mine.ok,
        "engine_reason": trip.aborted_reason,
        "ref_reason": mine.reason,
    }
    if not trip.aborted and mine.ok:
        row.update(
            engine_profit=trip.profit_usd,
            ref_profit=mine.profit,
            abs_diff=abs(trip.profit_usd - mine.profit),
            usd_in_diff=abs(trip.usd_in - mine.usd_in),
            usd_out_diff=abs(trip.usd_out - mine.usd_out),
            ppm_of_notional=abs(trip.profit_usd - mine.profit) / p.notional * 1e6,
            rel_diff=abs(trip.profit_usd - mine.profit) / max(abs(mine.profit), 1e-12),
            dex_in_rel=(abs(trip.dex_swap[1] - mine.dex_amount_in)
                        / max(mine.dex_amount_in, 1e-300)) if trip.dex_swap else None,
            cex_fee_diff=abs(trip.ledger.cex_fees_usd - mine.cex_fees),
            gas_diff=abs(trip.ledger.gas_usd - p.gas_usd),
            fills_consistent=all(
                math.isclose(sum(q for _, q in bf.fill.consumed), bf.fill.base_amount,
                             rel_tol=1e-9, abs_tol=0.0)
                and math.isclose(sum(pr * q for pr, q in bf.fill.consumed), bf.fill.quote_amount,
                                 rel_tol=1e-9, abs_tol=0.0)
                for bf in trip.fills
            ),
            ledger_residual_bps=_ledger_residual_bps(p, trip),
        )
    return row


def _ledger_residual_bps(p: Params, trip) -> float:
    """How far the engine's cost attribution is from explaining the profit.

    Gross edge at the touch/spot minus the ledger's costs should equal the
    profit if the attribution were exact. It is attribution for the report
    only (profit comes from the cash legs), so this is informational.
    """
    L = trip.ledger
    costs = (L.cex_fees_usd + L.dex_fees_usd + L.cex_slippage_usd + L.dex_slippage_usd
             + L.gas_usd)
    # Frictionless value of the cycle: CEX books at the touch, pool at spot,
    # the bridge valued at its touch on the side the cycle trades it.
    spot_native = view_spot(p)
    tokens = _swap_tokens(p, trip)
    if tokens is None:
        return 0.0
    best_bid, best_ask = p.token_bids[0][0], p.token_asks[0][0]
    tri = p.topology == "triangular"
    if p.direction == "buy_cex_sell_dex":
        bridge = p.bridge_bids[0][0] if tri else 1.0
        edge = tokens * spot_native * bridge - tokens * best_ask
    else:
        bridge = p.bridge_asks[0][0] if tri else 1.0
        edge = tokens * best_bid - tokens * spot_native * bridge
    return (edge - costs - trip.profit_usd) / p.notional * 1e4


def view_spot(p: Params) -> float:
    return p.price_native


def _swap_tokens(p: Params, trip):
    """Token quantity the cycle moved through the pool."""
    for leg in trip.legs:
        if leg.get("leg") in ("dex_sell_token",) and "token_in" in leg:
            return leg["token_in"]
        if leg.get("leg") == "dex_buy_token" and "token_out" in leg:
            return leg["token_out"]
    return None


def compare_maker(p: Params, side: str, rng: random.Random) -> dict:
    """Maker cycle (not used by the shipped config: taker_only is true)."""
    fill_price = p.token_mid_usd * (1 + rng.uniform(-0.02, 0.02))
    trip = engine_maker(p, side, fill_price)
    case = p.ref_case()
    maker_fee = ref.kucoin_taker_fee(p.maker_rate, p.maker_coef)
    mine = ref.maker_cycle(case, side, p.notional, fill_price, maker_fee)
    row = {"topology": p.topology, "direction": f"maker_{side}", "label": p.label,
           "notional": p.notional, "engine_ok": not trip.aborted, "ref_ok": mine.ok,
           "engine_reason": trip.aborted_reason, "ref_reason": mine.reason}
    if not trip.aborted and mine.ok:
        row.update(engine_profit=trip.profit_usd, ref_profit=mine.profit,
                   abs_diff=abs(trip.profit_usd - mine.profit),
                   ppm_of_notional=abs(trip.profit_usd - mine.profit) / p.notional * 1e6)
    return row
