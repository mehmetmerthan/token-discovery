"""How much of a gap is still there one block after it opens?

The question a faster system has to answer before it is built.  For every
block at which the engine's taker condition was met, the cycle is replayed
with the exchange leg against the websocket book at that instant and the
swap landing one, two and five blocks later at the pool price then, at
the market's own fees, with the engine's book memory and its $0.10
pre-trade floor.  "Decided" is the same cycle with the swap landing in the
same block, which is what a searcher bundling with the block builder gets
and what no bot reaches from outside.

Judge each route on its own.  If most of the decided value survives one
block, a next-block executor -- websocket book, block-level pool reads,
a fast RPC -- captures it and is worth building.  If it is gone within
the same block, it belongs to the searchers and is not reachable from a
CEX-DEX bot.

    python -m scripts.analyse_blocks out/blocks.jsonl
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from collections import defaultdict
from pathlib import Path

HORIZONS_BLOCKS = (1, 2, 3, 5)
RELOCATION_WINDOW_S = 300.0
"""A consumed order re-posted at another price within this many seconds counts once."""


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
            if "route" in row and "block" in row:
                series[row["route"]].append(row)
    for rows in series.values():
        rows.sort(key=lambda row: row["block"])
    return series


def _closing_sign(row: dict) -> int:
    reference = row["reference"]
    sell_cex = (row["bid"] / reference - 1.0) * 10_000.0
    buy_cex = (1.0 - row["ask"] / reference) * 10_000.0
    return 1 if sell_cex >= buy_cex else -1


def _walk_asks(levels, budget):
    spent = got = 0.0
    consumed = []
    for price, size in levels:
        capacity = price * size
        remaining = budget - spent
        if remaining <= capacity:
            consumed.append((price, remaining / price))
            return got + remaining / price, spent + remaining, False, consumed
        got += size
        spent += capacity
        consumed.append((price, size))
    return got, spent, True, consumed


def _walk_bids(levels, quantity):
    filled = received = 0.0
    consumed = []
    for price, size in levels:
        remaining = quantity - filled
        if remaining <= size:
            consumed.append((price, remaining))
            return filled + remaining, received + remaining * price, False, consumed
        filled += size
        received += size * price
        consumed.append((price, size))
    return filled, received, True, consumed


def _crossing(levels, price, side):
    total = 0.0
    for level_price, size in levels:
        if (side == "bid" and level_price > price) or (side == "ask" and level_price < price):
            break
        total += level_price * size
    return total


def replay(rows: list[dict], horizon_blocks: int, nominal: float = 300.0, margin_bps: float = 30.0,
           min_profit_usd: float = 0.10, max_book_age_ms: float = 30_000.0,
           relocation_window_s: float = 0.0) -> list[dict]:
    """Every opportunity, CEX leg at the block's book, swap landing later.

    KuCoin pushes a new snapshot only when the book changes, so an old
    snapshot is an unchanged book, not a stalled feed; only an age of many
    seconds says the feed itself had stopped.

    Book memory: a level a replayed fill consumed is not eaten again while
    it sits there unchanged.  With ``relocation_window_s`` > 0 a level of
    exactly the size of a consumed one, appearing at another price within
    that window, is treated as the same order moved by its owner rather
    than as new liquidity.  The re-scan of 2026-09-23 found that without
    this rule one bot's $2-9 order, walked down KuCoin's POP book one tick
    every ten seconds, was eaten 86 times in half an hour.  Neither rule is
    the truth (a taken order may or may not be re-posted); the two bracket
    it.
    """
    by_block = {row["block"]: row for row in rows}
    triangular = rows[0].get("strategy") == "triangular" if rows else False
    out = []
    taken: dict[tuple[str, float], float] = {}
    seen: dict[tuple[str, float], float] = {}
    """(book side, price) -> the level's displayed size when we took from it.
    A level is forgotten when it is gone or has grown past that size; after
    a partial take the unchanged level is still larger than what we took,
    and comparing with the taken quantity (the bug the 2026-09-23 audit
    found) ate the same order again the next block."""
    signatures: dict[tuple[str, float], float] = {}
    """(book side, order size) -> time a level of that size was consumed."""
    last_trade_block = -10**9
    for row in rows:
        if not row.get("side") or "bids" not in row:
            continue
        if row["block"] - last_trade_block < 1:
            continue
        if row.get("book_age_ms", 0) > max_book_age_ms:
            continue  # the feed had stalled; the book is not what a taker saw
        later = by_block.get(row["block"] + horizon_blocks)
        if later is None:
            continue
        spread = max(20.0, row["breakeven_bps"] + margin_bps)
        reference = row["reference"]
        bid_price = reference * (1.0 - spread / 10_000.0)
        ask_price = reference * (1.0 + spread / 10_000.0)
        best_bid, best_ask = row["bids"][0][0], row["asks"][0][0]
        if best_ask <= bid_price:
            side = "bid"
        elif best_bid >= ask_price:
            side = "ask"
        else:
            continue
        discount = 1.0 - float(row.get("kcs_discount", 0.2))
        cex_fee = row.get("cex_taker_fee_bps", 10.0) * discount / 10_000.0
        bridge_fee = row.get("bridge_taker_fee_bps", 10.0) * discount / 10_000.0 if triangular else 0.0
        dex_cost = (row.get("dex_fee_bps", 30.0) + row.get("dex_slip_bps", 0.0)) / 10_000.0
        gas = float(row.get("gas_usd") or 0.0)
        ceiling = row.get("max_notional_usd")
        cap = nominal if ceiling is None else min(nominal, float(ceiling))
        book_side = "asks" if side == "bid" else "bids"
        raw_levels = row[book_side]
        present = {round(p, 12): s for p, s in raw_levels}
        for key in list(taken):
            if key[0] != book_side:
                continue
            size_now = present.get(round(key[1], 12))
            if size_now is None or size_now > seen.get(key, taken[key]) * (1.0 + 1e-9):
                del taken[key]
                seen.pop(key, None)
        if relocation_window_s > 0:
            for key in list(signatures):
                if row["t"] - signatures[key] > relocation_window_s:
                    del signatures[key]
        levels = []
        for price, size in raw_levels:
            left = size - taken.get((book_side, price), 0.0)
            if left <= 0:
                continue
            if (relocation_window_s > 0 and (book_side, price) not in taken
                    and (book_side, round(size, 6)) in signatures):
                continue  # the same order, moved; not new liquidity
            levels.append([price, left])
        notional = min(cap, _crossing(levels, bid_price if side == "bid" else ask_price, side))
        if notional < 10.0:
            continue

        def profit(ref_later):
            if side == "bid":
                quantity, spent, exhausted, consumed = _walk_asks(levels, notional)
                if exhausted or quantity <= 0:
                    return None
                proceeds = quantity * ref_later * (1.0 - dex_cost) * (1.0 - bridge_fee)
                return proceeds - spent * (1.0 + cex_fee) - gas, consumed
            expected = notional / reference * (1.0 - dex_cost)
            delivered = notional / ref_later * (1.0 - dex_cost)
            filled, received, exhausted, consumed = _walk_bids(levels, expected)
            if exhausted or filled <= 0:
                return None
            shortfall = (expected - delivered) * ref_later
            return received * (1.0 - cex_fee) - notional * (1.0 + bridge_fee) - shortfall - gas, consumed

        now_outcome = profit(reference)
        later_outcome = profit(later["spot"] * later.get("bridge", 1.0))
        if now_outcome is None or later_outcome is None:
            continue
        decided, consumed = now_outcome
        if decided < min_profit_usd:
            continue
        delivered = later_outcome[0]
        for price, quantity in consumed:
            taken[(book_side, price)] = taken.get((book_side, price), 0.0) + quantity
            size_seen = present.get(round(price, 12))
            if size_seen is not None:
                seen[(book_side, price)] = size_seen
                signatures[(book_side, round(size_seen, 6))] = row["t"]
        out.append({
            "block": row["block"], "t": row["t"], "side": side, "notional": notional,
            "decided": decided, "delivered": delivered, "edge_bps": row["edge_bps"],
        })
        last_trade_block = row["block"]
    return out


def episodes(rows: list[dict]) -> list[dict]:
    """Runs of consecutive condition-met blocks, each with who moved first.

    An episode is *exchange-led* when, over the block that opened it, the
    exchange quote on the crossed side moved more than the pool did, and
    *pool-led* otherwise.  Pool-led spikes are restored within a block by
    searchers; exchange-led dislocations are the ones a next-block executor
    can take, because the pool lags the exchange for several blocks.
    """
    by_block = {row["block"]: row for row in rows}
    out: list[dict] = []
    current: dict | None = None
    for row in rows:
        if row.get("side"):
            if current is not None and row["block"] == current["last_block"] + 1:
                current["last_block"] = row["block"]
                current["blocks"] += 1
                continue
            previous = by_block.get(row["block"] - 1)
            pool_move = cex_move = 0.0
            if previous is not None:
                pool_move = (row["spot"] / previous["spot"] - 1.0) * 10_000.0
                if row["side"] == "ask":
                    cex_move = (row["bid"] / previous["bid"] - 1.0) * 10_000.0
                else:
                    cex_move = (row["ask"] / previous["ask"] - 1.0) * 10_000.0
            current = {
                "start_block": row["block"], "last_block": row["block"], "blocks": 1,
                "t": row["t"], "side": row["side"], "edge_bps": row["edge_bps"],
                "pool_move_bps": pool_move, "cex_move_bps": cex_move,
                "led_by": "exchange" if abs(cex_move) > abs(pool_move) else "pool",
            }
            out.append(current)
        else:
            current = None
    return out


def replay_bounded(
    rows: list[dict],
    horizon_blocks: int,
    inventory_usd: float = 1_000.0,
    transfer_delay_s: float = 600.0,
    transfer_cost_usd: float = 1.15,
    **kwargs,
) -> dict:
    """The replay under finite inventory on each venue.

    A bid (buy at the exchange, sell on chain) spends exchange settlement
    and on-chain token; an ask spends exchange token and on-chain quote.
    Each of the four buckets starts at ``inventory_usd``.  A bucket that
    runs dry is refilled from its counterpart at the other venue after
    ``transfer_delay_s`` (a withdrawal or a deposit), at
    ``transfer_cost_usd``, taken from profit.  This is what bounds a
    one-directional burst: a $1,000 on-chain bucket takes four $250
    trades of a sell-off and the refill arrives after the event.
    """
    trades = replay(rows, horizon_blocks, **kwargs)
    buckets = {
        "cex_quote": inventory_usd, "cex_token": inventory_usd,
        "dex_token": inventory_usd, "dex_quote": inventory_usd,
    }
    in_transit: list[tuple[float, str, float]] = []
    delivered = decided = transfers_cost = 0.0
    taken = trimmed = refused = transfers = 0
    for trade in trades:
        now = trade["t"]
        arrived = [x for x in in_transit if x[0] <= now]
        for _, bucket, amount in arrived:
            buckets[bucket] += amount
        in_transit = [x for x in in_transit if x[0] > now]
        if trade["side"] == "bid":
            spend, receive = ("cex_quote", "dex_token"), ("cex_token", "dex_quote")
        else:
            spend, receive = ("cex_token", "dex_quote"), ("dex_token", "cex_quote")
        available = min(buckets[spend[0]], buckets[spend[1]])
        notional = min(trade["notional"], available)
        if notional < 10.0:
            refused += 1
        else:
            scale = notional / trade["notional"]
            if scale < 0.999:
                trimmed += 1
            for bucket in spend:
                buckets[bucket] -= notional
            for bucket in receive:
                buckets[bucket] += notional
            delivered += trade["delivered"] * scale
            decided += trade["decided"] * scale
            taken += 1
        # Refill an empty spend bucket from the other venue's matching asset.
        for bucket, source in (
            ("cex_quote", "dex_quote"), ("dex_token", "cex_token"),
            ("cex_token", "dex_token"), ("dex_quote", "cex_quote"),
        ):
            pending = sum(a for _, b, a in in_transit if b == bucket)
            if buckets[bucket] < inventory_usd * 0.25 and pending == 0 and buckets[source] >= inventory_usd * 0.75:
                amount = inventory_usd * 0.5
                buckets[source] -= amount
                in_transit.append((now + transfer_delay_s, bucket, amount))
                transfers += 1
                transfers_cost += transfer_cost_usd
    return {
        "trades": taken, "trimmed": trimmed, "refused": refused,
        "decided": decided, "delivered": delivered,
        "transfers": transfers, "transfers_cost": transfers_cost,
        "net": delivered - transfers_cost,
    }


def closing_moves(rows: list[dict]) -> dict[int, list[float]]:
    by_block = {row["block"]: row for row in rows}
    out: dict[int, list[float]] = {h: [] for h in HORIZONS_BLOCKS}
    for row in rows:
        if not row.get("side"):
            continue
        sign = _closing_sign(row)
        for horizon in HORIZONS_BLOCKS:
            later = by_block.get(row["block"] + horizon)
            if later is None:
                continue
            out[horizon].append((later["spot"] / row["spot"] - 1.0) * 10_000.0 * sign)
    return out


def _pct(values, fraction):
    if not values:
        return 0.0
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(fraction * (len(ordered) - 1)))]


def report(series: dict[str, list[dict]]) -> None:
    print("=" * 96)
    print("BLOCK REALITY -- how much of a gap is still there one block later, per route")
    print("=" * 96)
    for route in sorted(series):
        rows = series[route]
        token = rows[0].get("token", route[:10])
        span_min = (rows[-1]["t"] - rows[0]["t"]) / 60.0 if len(rows) > 1 else 0.0
        blocks = rows[-1]["block"] - rows[0]["block"] + 1 if len(rows) > 1 else 0
        opened = sum(1 for row in rows if row.get("side"))
        ages = [row.get("book_age_ms", 0) for row in rows]
        print(f"\n{token}  ({route[:70]})")
        print(
            f"  {len(rows):,} blocks over {span_min:.0f} min ({blocks - len(rows):,} blocks missed); "
            f"condition met at {opened:,} blocks; book age median {statistics.median(ages):.0f} ms"
            if rows else ""
        )
        if not opened:
            print("  the engine would never have fired here; nothing to judge")
            continue
        moves = closing_moves(rows)
        print("  pool move toward closing after the condition was met (bps, + = adverse):")
        for horizon, values in moves.items():
            if len(values) < 5:
                print(f"    +{horizon} block(s)  n={len(values)} (too few)")
                continue
            print(
                f"    +{horizon} block(s)  n={len(values):>5}  mean {statistics.fmean(values):+7.1f}  "
                f"median {statistics.median(values):+7.1f}  p90 {_pct(values, 0.9):+7.1f}"
            )
        print("  replayed as trades, one per block at most, CEX leg at the block's book:")
        base = replay(rows, 1)
        decided_total = sum(t["decided"] for t in base)
        print(f"    same block (searcher's view)   {len(base):>4} trades  decided ${decided_total:+,.2f}")
        for horizon in HORIZONS_BLOCKS:
            trades = replay(rows, horizon)
            if not trades:
                print(f"    landing +{horizon} block(s)            no trade")
                continue
            decided = sum(t["decided"] for t in trades)
            delivered = sum(t["delivered"] for t in trades)
            wins = sum(1 for t in trades if t["delivered"] > 0)
            share = delivered / decided if decided > 0 else 0.0
            print(
                f"    landing +{horizon} block(s)      {len(trades):>4} trades  decided ${decided:+,.2f}  "
                f"delivered ${delivered:+,.2f}  ({100 * wins / len(trades):.0f}% won, "
                f"{100 * share:.0f}% of decided kept)"
            )
            moved = replay(rows, horizon, relocation_window_s=RELOCATION_WINDOW_S)
            moved_delivered = sum(t["delivered"] for t in moved)
            print(
                f"      a moved order counted once     {len(moved):>4} trades  "
                f"delivered ${moved_delivered:+,.2f}"
            )
        # Who moved first, and what a finite inventory would have captured.
        runs = episodes(rows)
        led = {"exchange": [e for e in runs if e["led_by"] == "exchange"],
               "pool": [e for e in runs if e["led_by"] == "pool"]}
        print(
            f"  episodes: {len(runs)} ({len(led['exchange'])} exchange-led, {len(led['pool'])} pool-led); "
            f"length median {statistics.median(e['blocks'] for e in runs):.0f} blocks"
            if runs else "  episodes: none"
        )
        # Events: trades separated by less than ten minutes belong together.
        events: list[list[dict]] = []
        for trade in base:
            if events and trade["t"] - events[-1][-1]["t"] < 600.0:
                events[-1].append(trade)
            else:
                events.append([trade])
        if events:
            per_event = sorted((sum(t["delivered"] for t in e) for e in events), reverse=True)
            total = sum(per_event)
            print(
                f"  events (trades less than 10 min apart): {len(events)}; delivered per event "
                f"median ${statistics.median(per_event):+,.2f}, largest ${per_event[0]:+,.2f} "
                f"({100 * per_event[0] / total:.0f}% of the route's total)" if total else ""
            )
        for inventory in (1_000.0, 4_000.0):
            bounded = replay_bounded(rows, 1, inventory_usd=inventory)
            moved = replay_bounded(rows, 1, inventory_usd=inventory,
                                   relocation_window_s=RELOCATION_WINDOW_S)
            print(
                f"  with ${inventory:,.0f} in each of the four buckets, landing +1 block: "
                f"{bounded['trades']} trades ({bounded['trimmed']} trimmed, {bounded['refused']} refused), "
                f"delivered ${bounded['delivered']:+,.2f}, {bounded['transfers']} transfers "
                f"${bounded['transfers_cost']:,.2f}, net ${bounded['net']:+,.2f}; "
                f"a moved order counted once: net ${moved['net']:+,.2f}"
            )
    print("\n" + "=" * 96)
    print("HOW TO READ THIS")
    print("=" * 96)
    print("  A next-block executor gets the '+1 block' line. If it keeps most of the decided")
    print("  value, the fast system is worth building. If the value is gone at +1 block, the")
    print("  gap is taken inside the block it opens in, by searchers who bundle with the")
    print("  builder, and it is not reachable from outside. Judge each route on its own.")
    print("  'A moved order counted once' treats a consumed order that reappears at another")
    print("  price with the same size as the same order, not new liquidity; the two lines")
    print("  bracket what a real taker would have found. Quote the lower one.")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="analyse_blocks", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("path", type=str)
    args = parser.parse_args(argv)
    path = Path(args.path)
    if not path.exists():
        print(f"no such file: {path}", file=sys.stderr)
        return 1
    series = load(path)
    if not series:
        print(f"no rows in {path}", file=sys.stderr)
        return 1
    report(series)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
