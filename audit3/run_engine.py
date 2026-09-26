"""Run arbsim's engine unchanged, logging what it flags, prices and drops.

Independent audit 2026-09-26. Observation only: every wrapper below calls the
original function and returns its result unmodified; logging failures are
swallowed so they can never alter a tick. Arguments are passed straight to
``arbsim.cli.main``.

Writes, next to the engine's own outputs in ``--output``:

``audit_ticks.jsonl``
    one line per tick: every route the screen flagged (reason, feed edge),
    which were evaluated and with what outcome (the BotStats counters the
    evaluation moved), which were dropped and why (blocked / no book /
    not confirmed), book fetch timing and each book's venue timestamp.
``audit_cycles.jsonl``
    one line per taker cycle the engine priced (``execute_taker_cycle``):
    decided profit, notional, cost lines, and what the bot then did with it
    (declined for which reason, or booked and for how much after drift).
``routes_at_start.jsonl``
    the routes the engine simulated, as ``Route.as_dict()``.
``audit_verify.jsonl``
    for every taker cycle the engine priced (booked or declined), a shadow
    check of what a real order would have met: the exchange book re-fetched
    at +0, +1, +2 and +6 s after the decision and the pool re-read from the
    chain at +2 and +6 s; the same cycle re-priced against them with the
    engine's own ``execute_taker_cycle``, on copies of the book memory taken
    before the cycle settled. Uses the engine's own KuCoin client, so its
    requests share the engine's rate limit.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

for _secret in (
    "ARBSIM_EVM_PRIVATE_KEY",
    "KUCOIN_API_KEY",
    "KUCOIN_API_SECRET",
    "KUCOIN_API_PASSPHRASE",
):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import arbsim.sim.bot as botmod  # noqa: E402
import arbsim.sim.engine as engmod  # noqa: E402
from arbsim import cli  # noqa: E402
from arbsim.exchanges.kucoin import KuCoinClient  # noqa: E402


def _output_dir(argv: list[str]) -> Path:
    for i, arg in enumerate(argv):
        if arg == "--output" and i + 1 < len(argv):
            return Path(argv[i + 1])
        if arg.startswith("--output="):
            return Path(arg.split("=", 1)[1])
    raise SystemExit("run_engine.py needs --output")


class Collector:
    def __init__(self, out: Path) -> None:
        out.mkdir(parents=True, exist_ok=True)
        self.ticks = open(out / "audit_ticks.jsonl", "a", encoding="utf-8")
        self.cycles = open(out / "audit_cycles.jsonl", "a", encoding="utf-8")
        self.verify = open(out / "audit_verify.jsonl", "a", encoding="utf-8")
        self.out = out
        self.engine = None
        self.current_bot = None
        self.verifying = 0
        self.tasks: set = set()
        self.reset()

    def reset(self) -> None:
        self.flags: list = []
        self.reasons: Counter = Counter()
        self.evaluated: list = []
        self.books_req: list = []
        self.books_got: dict = {}
        self.books_t0 = 0.0
        self.books_t1 = 0.0
        self.confirmed: dict = {}
        self.trip: dict | None = None
        self.trip_obj = None
        self.trip_view = None
        self.trip_memories: dict = {}
        self.net_pos: list = []
        self.tick_now = 0.0


C: Collector | None = None


def _safe(fn):
    try:
        fn()
    except Exception as exc:  # noqa: BLE001 - logging must never change a tick
        print(f"[audit3 logging error] {exc!r}", file=sys.stderr, flush=True)


# -- shadow check of every priced taker cycle ----------------------------------
VERIFY_DELAYS = (0.0, 1.0, 2.0, 6.0)
POOL_DELAYS = (2.0, 6.0)
MAX_IN_FLIGHT = 12


def _standing(book, fills, symbol):
    """Notional-weighted share of the levels this cycle took from ``symbol``
    that still show at their price with at least the quantity taken, and the
    share available at the same price or better."""
    taken_notional = exact = better = 0.0
    for bf in fills:
        if bf.symbol != symbol or book is None:
            continue
        levels = book.asks if bf.book_side == "asks" else book.bids
        consumed = list(bf.fill.consumed)
        if not consumed:
            continue
        worst = consumed[-1][0]
        want = sum(q for _, q in consumed)
        if bf.book_side == "asks":
            avail = sum(l.size for l in levels if l.price <= worst * (1 + 1e-12))
        else:
            avail = sum(l.size for l in levels if l.price >= worst * (1 - 1e-12))
        for price, qty in consumed:
            size = next(
                (l.size for l in levels if abs(l.price - price) <= abs(price) * 1e-12),
                0.0,
            )
            taken_notional += price * qty
            exact += price * min(qty, size)
        better += min(avail, want) * (sum(p * q for p, q in consumed) / want if want else 0.0)
    if taken_notional <= 0:
        return None, None
    return round(exact / taken_notional, 4), round(min(1.0, better / taken_notional), 4)


def _schedule_verify(bot, observed_pool, records):
    engine = C.engine
    trip, view = C.trip_obj, C.trip_view
    if engine is None or trip is None or view is None or trip.aborted:
        return
    if C.verifying >= MAX_IN_FLIGHT:
        C.verify.write(json.dumps({"route": view.route.route_id, "ts": time.time(),
                                   "skipped": "busy"}) + "\n")
        return
    impact_cost = 0.0
    if observed_pool is not None and observed_pool is not view.pool:
        on_observed = _orig_etc(view.with_pool(observed_pool), _direction_of(trip),
                                trip.notional_usd, engine.config)
        if not on_observed.aborted:
            impact_cost = on_observed.profit_usd - trip.profit_usd
    info = {
        "route": view.route.route_id,
        "dir": _direction_of(trip).value,
        "notional": round(trip.notional_usd, 4),
        "decided": round(C.trip["decided_profit"], 6) if C.trip else None,
        "booked": [round(r.profit_usd, 6) for r in records],
        "impact_cost": round(impact_cost, 6),
        "t_dec": time.time(),
        "pool0_spot": _spot(view.pool),
        "observed_spot": _spot(observed_pool) if observed_pool is not None else None,
    }
    task = asyncio.get_running_loop().create_task(
        _verify(engine, bot, view, trip, dict(C.trip_memories), info)
    )
    C.verifying += 1
    C.tasks.add(task)
    task.add_done_callback(C.tasks.discard)


def _direction_of(trip):
    from arbsim.core.models import Direction

    return (
        Direction.BUY_CEX_SELL_DEX
        if trip.label.endswith(Direction.BUY_CEX_SELL_DEX.value)
        else Direction.BUY_DEX_SELL_CEX
    )


def _spot(pool):
    try:
        from arbsim.core.amm import spot_price

        return spot_price(pool)
    except Exception:  # noqa: BLE001
        return None


async def _verify(engine, bot, view, trip, memories, info):
    from arbsim.sim.execution import MarketView

    route = view.route
    direction = _direction_of(trip)
    checks = []
    try:
        for delay in VERIFY_DELAYS:
            wait = info["t_dec"] + delay - time.time()
            if wait > 0:
                await asyncio.sleep(wait)
            t_req = time.time()
            dp = engine.routes[route.route_id].pool
            stamps: dict = {}

            async def read_book(symbol, key):
                if not symbol:
                    return None
                b = await engine.kucoin.fetch_orderbook(symbol, 100)
                stamps[key] = time.time()
                return b

            async def read_pool():
                # Read at the scheduled moment, concurrently with the books:
                # the books wait in the engine's KuCoin rate limiter behind
                # the next tick's batch, the chain read does not.
                if delay not in POOL_DELAYS or engine.rpc is None:
                    return None
                prices = await engine.rpc.read_prices(
                    [(dp.chain_id, dp.pair_address, dp.base_address, dp.quote_address)]
                )
                stamps["pool"] = time.time()
                return prices.get(f"{dp.chain_id}:{dp.pair_address.lower()}")

            book, bridge, reading = await asyncio.gather(
                read_book(route.cex_symbol, "book"),
                read_book(route.bridge_symbol, "bridge"),
                read_pool(),
            )
            t_book = stamps.get("book", time.time())
            pool_t = None
            t_pool = stamps.get("pool")
            if reading is not None:
                pool_t = dp.repriced(
                    price_native=reading.price_native,
                    reserve_base=reading.reserve_base,
                    reserve_quote=reading.reserve_quote,
                    observed_at=reading.observed_at,
                    fee_bps=reading.fee_bps,
                ).to_pool()
            check = {
                "delay": delay,
                "t_req": round(t_req - info["t_dec"], 3),
                "t_book": round(t_book - info["t_dec"], 3),
                "book_ms": book.timestamp_ms if book is not None else None,
            }
            if book is not None:
                exact, better = _standing(book, trip.fills, route.cex_symbol)
                check["standing_exact"], check["standing_better"] = exact, better
                if bridge is not None:
                    check["bridge_standing"] = _standing(bridge, trip.fills, route.bridge_symbol)[0]
                eff = book
                mem = memories.get(route.cex_symbol)
                if mem is not None:
                    eff = copy.deepcopy(mem).effective(book, t_book)
                eff_bridge = bridge
                if bridge is not None and memories.get(route.bridge_symbol) is not None:
                    eff_bridge = copy.deepcopy(memories[route.bridge_symbol]).effective(bridge, t_book)
                bridge_price = (
                    bridge.mid_price if bridge is not None and bridge.is_valid
                    else view.bridge_price_usd
                )
                cex_view = MarketView(route, view.pool, eff, eff_bridge, bridge_price)
                cex_trip = _orig_etc(cex_view, direction, trip.notional_usd, engine.config)
                check["cex_only_profit"] = (
                    None if cex_trip.aborted else round(cex_trip.profit_usd, 6)
                )
                check["cex_abort"] = cex_trip.aborted_reason or None
                if pool_t is not None:
                    check["t_pool"] = round(t_pool - info["t_dec"], 3)
                    check["pool_spot"] = _spot(pool_t)
                    full = _orig_etc(
                        MarketView(route, pool_t, eff, eff_bridge, bridge_price),
                        direction, trip.notional_usd, engine.config,
                    )
                    check["delivered_raw"] = None if full.aborted else round(full.profit_usd, 6)
                    check["delivered_less_impact"] = (
                        None if full.aborted
                        else round(full.profit_usd - info["impact_cost"], 6)
                    )
                    dex_only = _orig_etc(
                        MarketView(route, pool_t, view.token_book, view.bridge_book,
                                   view.bridge_price_usd),
                        direction, trip.notional_usd, engine.config,
                    )
                    check["dex_only_profit"] = (
                        None if dex_only.aborted else round(dex_only.profit_usd, 6)
                    )
            checks.append(check)
    except Exception as exc:  # noqa: BLE001 - a failed check is recorded, never raised
        info["error"] = repr(exc)[:300]
    finally:
        C.verifying -= 1
        info["checks"] = checks
        try:
            C.verify.write(json.dumps(info) + "\n")
            C.verify.flush()
        except Exception:  # noqa: BLE001
            pass


# -- positive net edge at the touch, whatever the engine's margin -------------
def _net_probe(bot, kwargs) -> list:
    """Price, with the engine's own ``execute_taker_cycle``, a cycle into the
    best level on each side of the raw book against the chain-confirmed pool
    the evaluation was given: notional = the touch's depth, at least the
    route's gas floor, at most $300. Returns every direction that nets more
    than zero after all costs. The engine itself only prices a cycle once the
    gap clears break-even + 30 bps; this is the wider net Phase 2 needs."""
    from arbsim.core.models import Direction
    from arbsim.sim.execution import MarketView
    from arbsim.sim.quoting import reference_price_usd

    pool = kwargs.get("pool")
    book = kwargs.get("token_book")
    if pool is None or book is None or not book.is_valid:
        return []
    bridge_price = kwargs.get("bridge_price_usd") or 0.0
    route = bot.route
    view = MarketView(route, pool, book, kwargs.get("bridge_book"), bridge_price)
    if not view.usable():
        return []
    ref = reference_price_usd(route, pool, bridge_price)
    if ref <= 0:
        return []
    floor = bot.economic_notional_floor()
    found = []
    for direction, level, buy in (
        (Direction.BUY_CEX_SELL_DEX, book.asks[0], True),
        (Direction.BUY_DEX_SELL_CEX, book.bids[0], False),
    ):
        gap = (ref / level.price - 1.0) if buy else (level.price / ref - 1.0)
        if gap <= 0:
            continue
        notional = min(300.0, max(floor, level.price * level.size))
        trip = _orig_etc(view, direction, notional, bot.config)
        if not trip.aborted and trip.profit_usd > 0:
            found.append([route.route_id, direction.value, round(notional, 2),
                          round(trip.profit_usd, 4), round(trip.realised_spread_bps, 2),
                          round(gap * 1e4, 2)])
    return found


# -- RouteBot.screen ---------------------------------------------------------
_orig_screen = botmod.RouteBot.screen


def screen(self, *args, **kwargs):
    signal = _orig_screen(self, *args, **kwargs)

    def log():
        C.reasons[signal.reason] += 1
        if signal.needs_execution or signal.reason == "stale repeat":
            C.flags.append(
                [signal.route_id, signal.reason, round(signal.edge_bps, 2)]
            )

    if C is not None:
        _safe(log)
    return signal


botmod.RouteBot.screen = screen

# -- execute_taker_cycle (as bot.py sees it) -----------------------------------
_orig_etc = botmod.execute_taker_cycle


def execute_taker_cycle(view, direction, notional_usd, config):
    trip = _orig_etc(view, direction, notional_usd, config)

    def log():
        C.trip_obj = trip
        C.trip_view = view
        C.trip_memories = {}
        bot = C.current_bot
        if bot is not None:
            for symbol in view.route.cex_symbols:
                memory = bot.book_memories.get(symbol)
                if memory is not None:
                    C.trip_memories[symbol] = copy.deepcopy(memory)
        ledger = trip.ledger
        C.trip = {
            "route": view.route.route_id,
            "dir": direction.value,
            "notional": round(trip.notional_usd, 4),
            "decided_profit": round(trip.profit_usd, 6),
            "decided_bps": round(trip.realised_spread_bps, 3),
            "aborted": trip.aborted_reason,
            "cex_fees": round(ledger.cex_fees_usd, 6),
            "dex_fees": round(ledger.dex_fees_usd, 6),
            "cex_slip": round(ledger.cex_slippage_usd, 6),
            "dex_slip": round(ledger.dex_slippage_usd, 6),
            "gas": round(ledger.gas_usd, 6),
            "fills": [
                [f.symbol, f.book_side, round(getattr(f.fill, "quote_amount", 0.0) or 0.0, 4)]
                for f in trip.fills
            ],
        }

    if C is not None:
        _safe(log)
    return trip


botmod.execute_taker_cycle = execute_taker_cycle

# -- RouteBot.evaluate ---------------------------------------------------------
_orig_evaluate = botmod.RouteBot.evaluate


def evaluate(self, *args, **kwargs):
    before = dict(vars(self.stats)) if C is not None else None
    if C is not None:
        C.trip = None
        C.trip_obj = None
        C.trip_view = None
        C.current_bot = self
    records = _orig_evaluate(self, *args, **kwargs)
    if C is not None:
        C.current_bot = None
        if C.trip_obj is not None:
            observed = kwargs.get("pool", args[0] if args else None)
            _safe(lambda: _schedule_verify(self, observed, records))

    def log():
        after = vars(self.stats)
        moved = sorted(
            key
            for key, value in after.items()
            if isinstance(value, (int, float)) and value != before.get(key)
            and key not in ("chain_confirmed_cycles", "book_trim_usd",
                            "drift_cost_usd", "drift_gain_usd",
                            "drift_gain_capped_usd", "travel_cost_usd",
                            "best_edge_bps")
        )
        C.evaluated.append(
            [self.route.route_id, len(records), kwargs.get("price_source", ""), moved]
        )
        C.net_pos.extend(_net_probe(self, kwargs))
        if C.trip is not None:
            line = dict(C.trip)
            line["ts"] = round(C.tick_now, 3)
            line["outcome"] = moved
            line["booked"] = [round(r.profit_usd, 6) for r in records]
            line["booked_notional"] = [round(r.notional_usd, 4) for r in records]
            C.cycles.write(json.dumps(line) + "\n")
            C.trip = None

    if C is not None:
        _safe(log)
    return records


botmod.RouteBot.evaluate = evaluate

# -- KuCoinClient.fetch_orderbooks --------------------------------------------
_orig_fob = KuCoinClient.fetch_orderbooks


async def fetch_orderbooks(self, symbols, depth=100):
    t0 = time.time()
    books = await _orig_fob(self, symbols, depth)
    t1 = time.time()

    def log():
        C.books_req = list(symbols)
        C.books_got = {s: b.timestamp_ms for s, b in books.items()}
        C.books_t0, C.books_t1 = t0, t1

    if C is not None:
        _safe(log)
    return books


KuCoinClient.fetch_orderbooks = fetch_orderbooks

# -- SimulationEngine._confirm_on_chain ----------------------------------------
_orig_confirm = engmod.SimulationEngine._confirm_on_chain


async def _confirm_on_chain(self, route_ids, limit=None):
    confirmed = await _orig_confirm(self, route_ids, limit)

    def log():
        C.confirmed = {
            rid: round(getattr(snap, "fetched_at", 0.0) or 0.0, 3)
            for rid, snap in confirmed.items()
        }

    if C is not None:
        _safe(log)
    return confirmed


engmod.SimulationEngine._confirm_on_chain = _confirm_on_chain

# -- SimulationEngine.__init__: dump the routes ---------------------------------
_orig_init = engmod.SimulationEngine.__init__


def __init__(self, *args, **kwargs):
    _orig_init(self, *args, **kwargs)

    def log():
        with open(C.out / "routes_at_start.jsonl", "w", encoding="utf-8") as fh:
            for route in self.routes.values():
                fh.write(json.dumps(route.as_dict(), default=str) + "\n")

    if C is not None:
        _safe(log)


engmod.SimulationEngine.__init__ = __init__

# -- SimulationEngine._tick -----------------------------------------------------
_orig_tick = engmod.SimulationEngine._tick


async def _tick(self, index):
    if C is not None:
        C.reset()
        C.tick_now = time.time()
        C.engine = self
    blocked = set(self.unreadable_pool_routes | self.unsupported_chain_routes)
    unconfirmed_before = self.unconfirmed_skips
    report = await _orig_tick(self, index)

    def log():
        evaluated_ids = {row[0] for row in C.evaluated}
        dropped = []
        for route_id, reason, edge in C.flags:
            if reason == "stale repeat" or route_id in evaluated_ids:
                continue
            route = self.routes[route_id]
            if route_id in blocked:
                why = "blocked"
            elif route.cex_symbol not in C.books_got:
                why = "no_book"
            elif route_id not in C.confirmed:
                why = "unconfirmed"
            else:
                why = "other"
            dropped.append([route_id, why])
        line = {
            "i": index,
            "ts": round(report.timestamp, 3),
            "dur": round(report.duration_seconds, 3),
            "flagged": C.flags,
            "evaluated": C.evaluated,
            "dropped": dropped,
            "books_req": len(C.books_req),
            "books_got": len(C.books_got),
            "books_fetch_s": round(C.books_t1 - C.books_t0, 3) if C.books_t1 else None,
            "book_age_ms": {
                s: int(C.books_t1 * 1000 - ms) for s, ms in C.books_got.items() if ms
            },
            "confirmed": len(C.confirmed),
            "unconfirmed_skips": self.unconfirmed_skips - unconfirmed_before,
            "trades": report.trades,
            "trade_profit": round(report.trade_profit_usd, 6),
            "transfer_cost": round(report.transfer_cost_usd, 6),
            "net_so_far": round(report.running_net_usd, 6),
            "reasons": dict(C.reasons),
            "net_pos": C.net_pos,
        }
        C.ticks.write(json.dumps(line) + "\n")
        C.ticks.flush()
        C.cycles.flush()

    if C is not None:
        _safe(log)
    return report


engmod.SimulationEngine._tick = _tick


def main() -> int:
    global C
    argv = sys.argv[1:]
    C = Collector(_output_dir(argv))
    print(f"[audit3] observation wrappers installed; logging to {C.out}", flush=True)
    return cli.main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
