"""Is the ranking right?  The list decided on earlier days, judged on the next.

    python -m scripts.multi_validate                          # $1,000 of capital, lambda 0.1
    python -m scripts.multi_validate --capital 5000 --lambda 0.025
    python -m scripts.multi_validate --hours 6                # four judgements a day

For each day with evidence after the first: the list scored that morning from
the earlier days only, the routes the allocator would have funded from it,
and what that day's own paper trades then delivered -- for the funded routes
(at the trade size funded), for the five best-scored tradable routes, and for
every tradable route -- with Spearman's rank correlation between the
morning's scores and what the day paid per dollar of each route's capital
(1 = the ranking ordered the day exactly; 0 = no better than chance).

Paper delivered P&L is trading only (transfers, risk and setup are not in
it).  Read-only: it reads the state file and prints.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.multi.allocator import AllocParams  # noqa: E402
from arbsim.multi.score import ScoreParams  # noqa: E402
from arbsim.multi.store import Store  # noqa: E402
from arbsim.multi.validate import check_all  # noqa: E402


def usd(x: float) -> str:
    return f"-${abs(x):,.2f}" if x < -0.005 else f"${abs(x):,.2f}" if abs(x) < 0.005 else f"+${x:,.2f}"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="multi_validate", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--db", default="runs/multi/state.db")
    ap.add_argument("--capital", type=float, default=1_000.0)
    ap.add_argument("--max-trade", type=float, default=50.0)
    ap.add_argument("--max-transfer", type=float, default=500.0)
    ap.add_argument("--lambda", dest="risk_lambda", type=float, default=ScoreParams.risk_lambda)
    ap.add_argument("--top", type=int, default=5)
    ap.add_argument("--hours", type=float, default=24.0,
                    help="the length of each judged period (6: four judgements a day)")
    a = ap.parse_args(argv)
    if not Path(a.db).exists():
        print(f"no state file at {a.db}")
        return 1
    store = Store(a.db)
    try:
        checks = check_all(store, a.capital, ScoreParams(risk_lambda=a.risk_lambda),
                           AllocParams(max_trade_usd=a.max_trade, max_transfer_usd=a.max_transfer), top=a.top,
                           hours=a.hours)
    finally:
        store.close()
    print("=" * 100)
    print("THE RANKING, CHECKED OUT OF SAMPLE: decided each morning on the days before, judged on the day")
    print(f"  capital ${a.capital:,.2f}, trades at most ${a.max_trade:,.2f}, transfers at most "
          f"${a.max_transfer:,.2f}, lambda {a.risk_lambda:g}; paper P&L, trading only")
    print("=" * 100)
    if not checks:
        print("  fewer than two periods of evidence: nothing to judge yet")
        return 0
    for c in checks:
        print(f"\n  {c.day}  (decided on {', '.join(c.decided_on)})")
        if c.funded:
            for f in c.funded:
                print(f"    funded  {f['symbol']:<14} trades up to ${f['cap']:,.2f}, expected {usd(f['expected'])}/day"
                      f" -> {f['trades']} trades, {usd(f['delivered'])} on the day "
                      f"({f['hours']:.1f} h watched)")
        else:
            print("    funded  nothing (no route cleared its hurdle that morning)")
        tops = ", ".join(f"{t['symbol']} {usd(t['delivered'])} ({t['trades']})" for t in c.top) or "none scored"
        print(f"    the {len(c.top)} best-scored tradable: {usd(c.top_delivered)}  [{tops}]")
        print(f"    every tradable route: {usd(c.tradable_delivered)} on {c.tradable_traded} routes that traded")
        corr = f"{c.rank_corr:+.2f}" if c.rank_corr is not None else "n/a"
        print(f"    score vs the day's return per $ of capital: Spearman {corr} over {c.rank_n} routes")
    print("\n  SUMMARY over", len(checks), "judged period(s):")
    print(f"    funded by the rule      {usd(sum(c.funded_delivered for c in checks))}")
    print(f"    the {a.top} best-scored      {usd(sum(c.top_delivered for c in checks))}")
    print(f"    every tradable route    {usd(sum(c.tradable_delivered for c in checks))}")
    corrs = [c.rank_corr for c in checks if c.rank_corr is not None]
    if corrs:
        print(f"    Spearman, day by day    {', '.join(f'{x:+.2f}' for x in corrs)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
