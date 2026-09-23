"""Turn the 1-second taker series into per-route answers.

Four questions, each judged per route and never pooled:

1. *Conditional drift.*  When the engine's taker condition was met at t,
   how did the edge and the pool price move by t+2, t+4, t+6, t+15 s?
   A negative mean says gaps close while a transaction is in flight, and
   the simulator's coin flip was optimistic.  The pool-price move is the
   number the drift model needs; the edge change includes the CEX side.

2. *Level persistence.*  Of the book levels a fill at t would have taken,
   how many are still there at t+6 and t+12 s -- the next cycle or two?
   This is what the book memory subtracts.  A high survival rate means the
   old model was eating the same order again; a low one means the book
   refreshes and the memory subtracts little.

3. *Sequence stillness.*  How often is the venue's sequence number
   unchanged across a 6 s window?  That is the share of cycles the memory
   refuses outright.

4. *Opportunity at two cadences.*  How often the condition was met sampled
   every second versus every sixth second, so a 6 s run's opportunity rate
   can be read against what a faster poller would have seen.

5. *What each opportunity would have paid.*  Every time the condition was
   met, the cycle is replayed with the CEX leg against the book at that
   instant and the DEX leg at the pool price read one chain latency later,
   at the route's own fees, slippage, gas and depth ceiling -- once as the
   engine would see it (every sixth sample, one trade per cycle) and once
   as a one-second poller would.  The same cycle priced with no latency is
   shown beside it: the difference is what racing costs.  The first
   recording showed AKE at +$13.59 decided and +$4.55 delivered at the
   engine's cadence, and +$39.56 decided against -$10.92 delivered at one
   second: the faster poller catches spikes at their peak, and they
   reverse within two seconds.

    python -m scripts.analyse_taker_reality out/taker_reality.jsonl
"""

from __future__ import annotations

import argparse
import bisect
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

HORIZONS = (2.0, 4.0, 6.0, 15.0)
PERSISTENCE_HORIZONS = (6.0, 12.0)


def load(path: Path) -> dict[str, list[dict]]:
    series: dict[str, list[dict]] = defaultdict(list)
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if "route" in row and "t" in row:
                series[row["route"]].append(row)
    for rows in series.values():
        rows.sort(key=lambda row: row["t"])
    return series


def _at(rows: list[dict], times: list[float], t: float, horizon: float) -> dict | None:
    """The first sample at least ``horizon`` after ``t``, if not too late."""
    index = bisect.bisect_left(times, t + horizon)
    if index >= len(rows) or rows[index]["t"] - t > horizon + 3.0:
        return None
    return rows[index]


def _pct(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * (len(ordered) - 1)))]


def _closing_sign(row: dict) -> int:
    """+1 when the pool must rise to close the gap, -1 when it must fall."""
    reference = row["reference"]
    sell_cex = (row["bid"] / reference - 1.0) * 10_000.0
    buy_cex = (1.0 - row["ask"] / reference) * 10_000.0
    return 1 if sell_cex >= buy_cex else -1


def conditional_drift(rows: list[dict]) -> dict[float, dict]:
    times = [row["t"] for row in rows]
    out: dict[float, dict] = {}
    for horizon in HORIZONS:
        edge_changes: list[float] = []
        closing_moves: list[float] = []
        for row in rows:
            if not row.get("side"):
                continue
            later = _at(rows, times, row["t"], horizon)
            if later is None:
                continue
            edge_changes.append(later["edge_bps"] - row["edge_bps"])
            closing_moves.append(
                (later["spot"] / row["spot"] - 1.0) * 10_000.0 * _closing_sign(row)
            )
        out[horizon] = {
            "n": len(edge_changes),
            "edge_mean": statistics.fmean(edge_changes) if edge_changes else 0.0,
            "edge_median": statistics.median(edge_changes) if edge_changes else 0.0,
            "edge_p10": _pct(edge_changes, 0.10),
            "closing_mean": statistics.fmean(closing_moves) if closing_moves else 0.0,
            "closing_median": statistics.median(closing_moves) if closing_moves else 0.0,
            "closing_p90": _pct(closing_moves, 0.90),
        }
    return out


def level_persistence(rows: list[dict]) -> dict[float, dict]:
    times = [row["t"] for row in rows]
    out: dict[float, dict] = {}
    for horizon in PERSISTENCE_HORIZONS:
        present = absent = unknown = 0
        notional_present = notional_total = 0.0
        for row in rows:
            if not row.get("side") or not row.get("consumed"):
                continue
            later = _at(rows, times, row["t"], horizon)
            if later is None:
                continue
            side_levels = later["asks"] if row["side"] == "bid" else later["bids"]
            prices = {round(level[0], 12): level[1] for level in side_levels}
            deepest = side_levels[-1][0] if side_levels else None
            for price, quantity in row["consumed"]:
                notional_total += price * quantity
                size_later = prices.get(round(price, 12))
                if size_later is not None:
                    present += 1
                    notional_present += price * min(quantity, size_later)
                elif deepest is None or (
                    (row["side"] == "bid" and price > deepest)
                    or (row["side"] == "ask" and price < deepest)
                ):
                    # Deeper than the levels we kept: cannot say.
                    unknown += 1
                else:
                    absent += 1
        judged = present + absent
        out[horizon] = {
            "present": present,
            "absent": absent,
            "unknown": unknown,
            "survival": present / judged if judged else 0.0,
            "notional_survival": notional_present / notional_total if notional_total else 0.0,
        }
    return out


def sequence_stillness(rows: list[dict], horizon: float = 6.0) -> tuple[int, int]:
    times = [row["t"] for row in rows]
    same = judged = 0
    for row in rows:
        if not row.get("sequence"):
            continue
        later = _at(rows, times, row["t"], horizon)
        if later is None or not later.get("sequence"):
            continue
        judged += 1
        if later["sequence"] == row["sequence"]:
            same += 1
    return same, judged


def opportunity_rates(rows: list[dict]) -> tuple[float, float]:
    every = sum(1 for row in rows if row.get("side")) / max(1, len(rows))
    sixth = rows[::6]
    slow = sum(1 for row in sixth if row.get("side")) / max(1, len(sixth))
    return every, slow


def _walk_asks(levels: list, budget: float) -> tuple[float, float, bool]:
    spent = got = 0.0
    for price, size in levels:
        capacity = price * size
        remaining = budget - spent
        if remaining <= capacity:
            return got + remaining / price, spent + remaining, False
        got += size
        spent += capacity
    return got, spent, True


def _walk_bids(levels: list, quantity: float) -> tuple[float, float, bool]:
    filled = received = 0.0
    for price, size in levels:
        remaining = quantity - filled
        if remaining <= size:
            return filled + remaining, received + remaining * price, False
        filled += size
        received += size * price
    return filled, received, True


def _consumed_asks(levels: list, budget: float) -> list:
    spent = 0.0
    out = []
    for price, size in levels:
        capacity = price * size
        remaining = budget - spent
        if remaining <= capacity:
            out.append((price, remaining / price))
            break
        out.append((price, size))
        spent += capacity
    return out


def _consumed_bids(levels: list, quantity: float) -> list:
    filled = 0.0
    out = []
    for price, size in levels:
        remaining = quantity - filled
        if remaining <= size:
            out.append((price, remaining))
            break
        out.append((price, size))
        filled += size
    return out


def _crossing(levels: list, price: float, side: str) -> float:
    total = 0.0
    for level_price, size in levels:
        if (side == "bid" and level_price > price) or (side == "ask" and level_price < price):
            break
        total += level_price * size
    return total


def replay(rows: list[dict], cadence: int, nominal: float = 300.0, margin_bps: float = 30.0) -> list[dict]:
    """Every opportunity the engine would have taken, priced at latency.

    The CEX leg fills against the book at the instant the condition is
    met; the DEX leg lands ``latency_s`` later at the pool price then.  A
    triangular ask repurchases the bridge at the CEX; a triangular bid
    sells it.  One trade per polling cycle, as the engine does.
    """
    if not rows:
        return []
    times = [row["t"] for row in rows]
    triangular = rows[0].get("strategy") == "triangular"
    out: list[dict] = []
    last_trade = -1e18
    taken: dict[tuple[str, float], float] = {}
    """Levels our replayed fills consumed, keyed by (book side, price):
    the same order is not eaten twice, exactly as the engine's book memory
    refuses it."""
    seen: dict[tuple[str, float], float] = {}
    """The level's displayed size when we took from it; a level is
    forgotten when gone or grown past this (not past the taken quantity,
    which after a partial take re-ate the same order: audit 2026-09-23)."""
    for index in range(0, len(rows), cadence):
        row = rows[index]
        if row["t"] - last_trade < 6.0:
            continue
        spread = max(20.0, row["breakeven_bps"] + margin_bps)
        reference = row["reference"]
        bid_price = reference * (1.0 - spread / 10_000.0)
        ask_price = reference * (1.0 + spread / 10_000.0)
        if not row.get("bids") or not row.get("asks"):
            continue
        best_bid, best_ask = row["bids"][0][0], row["asks"][0][0]
        if best_ask <= bid_price:
            side = "bid"
        elif best_bid >= ask_price:
            side = "ask"
        else:
            continue
        latency = float(row.get("latency_s") or 2.0)
        later = _at(rows, times, row["t"], latency)
        if later is None:
            continue
        discount = 1.0 - float(row.get("kcs_discount", 0.2))
        cex_fee = row.get("cex_taker_fee_bps", 10.0) * discount / 10_000.0
        bridge_fee = row.get("bridge_taker_fee_bps", 10.0) * discount / 10_000.0 if triangular else 0.0
        dex_cost = (row.get("dex_fee_bps", 30.0) + row.get("dex_slip_bps", 0.0)) / 10_000.0
        gas = float(row.get("gas_usd") or 0.0)
        ceiling = row.get("max_notional_usd")
        cap = nominal if ceiling is None else min(nominal, float(ceiling))
        book_side = "asks" if side == "bid" else "bids"
        # Remove what earlier replayed fills took, while those levels still
        # sit at no more than the size we saw; a level that left or grew is
        # new liquidity.
        raw_levels = row[book_side]
        present = {round(price, 12): size for price, size in raw_levels}
        for key in list(taken):
            if key[0] != book_side:
                continue
            size_now = present.get(round(key[1], 12))
            if size_now is None or size_now > seen.get(key, taken[key]) * (1.0 + 1e-9):
                del taken[key]
                seen.pop(key, None)
        levels = []
        for price, size in raw_levels:
            left = size - taken.get((book_side, price), 0.0)
            if left > 0:
                levels.append([price, left])
        notional = min(cap, _crossing(levels, bid_price if side == "bid" else ask_price, side))
        if notional < 10.0:
            continue

        def profit(ref_later: float) -> tuple[float, list] | None:
            if side == "bid":
                quantity, spent, exhausted = _walk_asks(levels, notional)
                if exhausted or quantity <= 0:
                    return None
                proceeds = quantity * ref_later * (1.0 - dex_cost) * (1.0 - bridge_fee)
                return proceeds - spent * (1.0 + cex_fee) - gas, _consumed_asks(levels, notional)
            expected = notional / reference * (1.0 - dex_cost)
            delivered = notional / ref_later * (1.0 - dex_cost)
            filled, received, exhausted = _walk_bids(levels, expected)
            if exhausted or filled <= 0:
                return None
            shortfall = (expected - delivered) * ref_later
            value = received * (1.0 - cex_fee) - notional * (1.0 + bridge_fee) - shortfall - gas
            return value, _consumed_bids(levels, expected)

        reference_later = later["spot"] * later.get("bridge", 1.0)
        outcome_later = profit(reference_later)
        outcome_now = profit(reference)
        if outcome_later is None or outcome_now is None:
            continue
        at_latency, consumed = outcome_later
        decided = outcome_now[0]
        for price, quantity in consumed:
            key = (book_side, price)
            taken[key] = taken.get(key, 0.0) + quantity
            size_seen = present.get(round(price, 12))
            if size_seen is not None:
                seen[key] = size_seen
        out.append(
            {
                "t": row["t"], "side": side, "notional": notional,
                "decided": decided, "delivered": at_latency, "edge_bps": row["edge_bps"],
                "latency_s": latency,
            }
        )
        last_trade = row["t"]
    return out


def report(series: dict[str, list[dict]]) -> None:
    print("=" * 96)
    print("TAKER REALITY -- what a taker would have faced, per route")
    print("=" * 96)
    for route in sorted(series):
        rows = series[route]
        token = rows[0].get("token", route[:10])
        span = (rows[-1]["t"] - rows[0]["t"]) / 60.0 if len(rows) > 1 else 0.0
        open_count = sum(1 for row in rows if row.get("side"))
        fee = rows[-1].get("cex_taker_fee_bps", 0.0)
        breakeven = statistics.median(row["breakeven_bps"] for row in rows)
        print(f"\n{token}  ({route[:70]})")
        print(
            f"  {len(rows):,} samples over {span:.0f} min; taker condition met in "
            f"{open_count:,} ({100 * open_count / max(1, len(rows)):.1f}%); "
            f"CEX taker fee {fee:.0f} bps, break-even {breakeven:.1f} bps"
        )
        if not open_count:
            print("  the engine would never have fired here; nothing to judge")
            continue

        drift = conditional_drift(rows)
        print("  after the condition was met, the pool moved toward closing (bps, + = adverse):")
        for horizon, stats in drift.items():
            if stats["n"] < 5:
                print(f"    +{horizon:>4.0f}s  n={stats['n']} (too few)")
                continue
            print(
                f"    +{horizon:>4.0f}s  n={stats['n']:>5}  mean {stats['closing_mean']:+6.1f}  "
                f"median {stats['closing_median']:+6.1f}  p90 {stats['closing_p90']:+6.1f}   "
                f"| edge change mean {stats['edge_mean']:+6.1f}  p10 {stats['edge_p10']:+6.1f}"
            )
        persistence = level_persistence(rows)
        print("  of the levels a fill would have taken, still there later:")
        for horizon, stats in persistence.items():
            print(
                f"    +{horizon:>4.0f}s  {100 * stats['survival']:5.1f}% of levels, "
                f"{100 * stats['notional_survival']:5.1f}% of notional   "
                f"(present {stats['present']}, gone {stats['absent']}, unknown {stats['unknown']})"
            )
        same, judged = sequence_stillness(rows)
        if judged:
            print(f"  sequence unchanged across 6 s: {100 * same / judged:.1f}% of {judged:,} windows")
        fast, slow = opportunity_rates(rows)
        print(f"  condition met: {100 * fast:.1f}% sampled every second, {100 * slow:.1f}% every sixth")
        if "dex_fee_bps" not in rows[0]:
            print("  (recorded before per-row fees were stored: no replay, since pricing the")
            print("   DEX leg at a guessed fee would put BR's 1% pool at 0.3%; re-record)")
            continue
        hours = span / 60.0
        print("  replayed as trades, CEX leg at the instant, DEX leg one latency later:")
        for cadence, label in ((6, "every 6 s, as the engine"), (1, "every 1 s")):
            trades = replay(rows, cadence)
            if not trades:
                print(f"    {label:<26} no trade")
                continue
            decided = sum(t["decided"] for t in trades)
            delivered = sum(t["delivered"] for t in trades)
            wins = sum(1 for t in trades if t["delivered"] > 0)
            print(
                f"    {label:<26} {len(trades):>4} trades, median ${statistics.median(t['notional'] for t in trades):,.0f}; "
                f"decided ${decided:+,.2f}, delivered ${delivered:+,.2f} "
                f"({100 * wins / len(trades):.0f}% won, ${delivered / hours:+,.2f}/h)"
                if hours > 0 else ""
            )

    print("\n" + "=" * 96)
    print("HOW TO READ THIS")
    print("=" * 96)
    print("  A positive closing mean at the chain's latency (2 s on BSC, 4 s on Base and")
    print("  Avalanche, 15 s on Ethereum) is drift the coin flip did not charge; the engine's")
    print("  own follow-up reads should show the same sign. A level survival near 100% means")
    print("  the old model was eating the same order on consecutive cycles; near 0% means")
    print("  the book refreshes and the memory subtracts little. Judge each route on its own.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="analyse_taker_reality",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("path", type=str)
    args = parser.parse_args(argv)
    path = Path(args.path)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 1
    series = load(path)
    if not series:
        print(f"no samples in {path}", file=sys.stderr)
        return 1
    report(series)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
