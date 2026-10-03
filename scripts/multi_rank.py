"""Score every route in the shared state and print the list.

    python -m scripts.multi_rank [--db runs/multi/state.db] [--seed] [--top 40] [--route WOD]

``--seed`` imports the audit's replayed days first (``arbsim.multi.seed``:
``audit4/results`` and ``audit4/solana`` on disk), replacing any earlier
import.  The scanner seeds by itself when it starts; this prints the list
between its ten-minute writes, or after it has stopped.  Volatility comes
from KuCoin's daily candles and the USDT withdrawal fee from its currency
record (public, read here).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.exchanges.http import HttpClient  # noqa: E402
from arbsim.multi.score import ListWriter, ScoreParams  # noqa: E402
from arbsim.multi.seed import seed  # noqa: E402
from arbsim.multi.store import Store  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]


def route_detail(row: dict) -> list[str]:
    """Everything the list knows about one route, for a closer look."""
    keys = ("route_id", "tradable_reason", "offlist", "perp", "transfers", "fee_bps", "taker_bps", "turnover_usd",
            "days", "trades", "scanner_trades", "seed_trades", "surviving", "windows", "opportunities_per_day",
            "survival_share", "per_surviving", "exposed_share", "robust_share", "median_size", "size",
            "depth_bid_usd", "depth_ask_usd", "net_flow_per_day", "refill_to_wallet_per_day", "refill_to_kucoin_per_day",
            "weighted_delivered", "best_hour", "p_raw", "P",
            "T", "R", "S", "C", "inventory", "setup_usd", "refills_per_day", "withdraw_fee_usd", "volatility",
            "volatility_source", "net_per_day", "score", "per_1000_per_day", "sources", "decision")
    return [f"    {k:<22} {json.dumps(row.get(k), default=str)}" for k in keys if k in row]


async def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="multi_rank", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--db", default="runs/multi/state.db")
    parser.add_argument("--seed", action="store_true", help="import the audit's replayed days first")
    parser.add_argument("--top", type=int, default=40)
    parser.add_argument("--route", default="", help="print every figure of the routes whose symbol contains this")
    parser.add_argument("--lambda", dest="risk_lambda", type=float, default=ScoreParams.risk_lambda)
    args = parser.parse_args(argv)
    store = Store(args.db)
    if args.seed:
        summary = seed(store, ROOT)
        print(f"  seeded: {summary}")
    async with HttpClient(rate_per_second=6.0) as http:
        writer = ListWriter(store, http, ScoreParams(risk_lambda=args.risk_lambda), top=args.top)
        rows = await writer.write(time.time())
    if args.route:
        for row in rows:
            if args.route.upper() in str(row.get("symbol") or "").upper():
                print(f"\n  {row['rank']}. {row['symbol']} ({row['route_id']})")
                print("\n".join(route_detail(row)))
    store.close()
    return 0


if __name__ == "__main__":
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    raise SystemExit(asyncio.run(main()))
