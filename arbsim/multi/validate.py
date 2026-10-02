"""Is the ranking right?  Decide on earlier days, judge on the next one.

For each UTC day with evidence (after the first), the list is scored as of
that day's first second from the evidence before it only -- the paper
trades, watched windows and gaps recorded earlier -- and the allocator funds
from it as it would have that morning.  Then the day's own paper trades
judge it: what the funded routes delivered (at the trade size the allocation
gave them), what the best-scored tradable routes delivered, what every
tradable route delivered, and how well the scores ordered the routes by what
the day paid per dollar of capital (Spearman's rank correlation).

The audits paid for this rule: winners churn day to day, so a ranking is
worth what it predicts for the days after it, never what it explains of the
days it was computed on.  Paper delivered P&L is trading only: transfers,
risk and setup (T, R, S) are not in it, so it flatters every column alike.
"""

from __future__ import annotations

import calendar
import time
from dataclasses import dataclass, field

from .allocator import AllocParams, allocate
from .score import DAY_S, ScoreParams, rank, score_route


def utc_day(t: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(t))


def day_start(day: str) -> float:
    return float(calendar.timegm(time.strptime(day, "%Y-%m-%d")))


def periods_with_evidence(store, hours: float = 24.0, chain: str = "bsc") -> list[float]:
    """Starts of the UTC periods of ``hours`` (aligned to midnight) in which
    routes of ``chain`` were watched, in order -- every period a watched
    window overlaps, not only the one it began in."""
    routes = store.routes()
    span = hours * 3600.0
    starts: set[float] = set()
    for o in store.observations():
        if routes.get(o["route_id"], {}).get("chain") != chain:
            continue
        t = float(o["start"]) // span * span
        while t < float(o["end"]):
            starts.add(t)
            t += span
    return sorted(starts)


def clipped(obs: dict, start: float, end: float) -> dict | None:
    """The part of a watched window inside [start, end), its seconds in
    proportion; None when they do not meet."""
    a, b = max(float(obs["start"]), start), min(float(obs["end"]), end)
    if b <= a:
        return None
    length = float(obs["end"]) - float(obs["start"])
    share = (b - a) / length if length > 0 else 1.0
    return {**obs, "start": a, "end": b, "seconds": float(obs["seconds"]) * share}


def period_label(start: float, hours: float) -> str:
    if hours >= 24.0:
        return utc_day(start)
    end = start + hours * 3600.0
    return f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(start))}-{time.strftime('%H:%M', time.gmtime(end))} UTC"


def days_with_evidence(store, chain: str = "bsc") -> list[str]:
    """UTC days on which routes of ``chain`` were watched, in order."""
    return [utc_day(start) for start in periods_with_evidence(store, 24.0, chain)]


def as_of(store, t: float, params: ScoreParams, volatility: dict[str, float],
          chain: str = "bsc") -> list[dict]:
    """The list as it would have been scored at ``t``: every route of
    ``chain``, from the evidence recorded before ``t`` only."""
    since = t - params.lookback_days * DAY_S
    trades: dict[str, list] = {}
    for trade in store.paper_trades(since=since):
        if float(trade["t"]) < t:
            trades.setdefault(trade["route_id"], []).append(trade)
    observations: dict[str, list] = {}
    for obs in store.observations(since=since):
        before = clipped(obs, since, t)  # a window running past t counts only up to it
        if before is not None:
            observations.setdefault(obs["route_id"], []).append(before)
    episodes: dict[str, list] = {}
    for episode in store.episodes(since=since):
        if float(episode["start"]) < t:
            episodes.setdefault(episode["route_id"], []).append(episode)
    rows = []
    for rid, spec in store.routes().items():
        if spec.get("chain") != chain:
            continue
        base = str(spec.get("base") or "").upper()
        rows.append(score_route(spec, trades.get(rid, []), observations.get(rid, []), episodes.get(rid, []),
                                volatility.get(base), t, params))
    return rank(rows)


def judged(store, start: float, end: float) -> dict[str, dict]:
    """What each route's paper trades delivered in [start, end), and how
    long it was watched then."""
    out: dict[str, dict] = {}
    for trade in store.paper_trades(since=start):
        if float(trade["t"]) >= end:
            continue
        row = out.setdefault(trade["route_id"], {"trades": 0, "delivered": 0.0, "exposed": 0, "hours": 0.0,
                                                 "list": []})
        row["trades"] += 1
        row["delivered"] += float(trade["delivered"] or 0.0)
        row["exposed"] += int(bool(trade["exposed"]))
        row["list"].append(trade)
    for obs in store.observations(since=start):
        inside = clipped(obs, start, end)
        if inside is None:
            continue
        row = out.setdefault(obs["route_id"], {"trades": 0, "delivered": 0.0, "exposed": 0, "hours": 0.0,
                                               "list": []})
        row["hours"] += float(inside["seconds"]) / 3600.0
    return out


def spearman(xs: list[float], ys: list[float]) -> float | None:
    """Spearman's rank correlation (ties share their mean rank); None under three pairs."""
    if len(xs) < 3 or len(xs) != len(ys):
        return None

    def ranks(values: list[float]) -> list[float]:
        order = sorted(range(len(values)), key=lambda i: values[i])
        out = [0.0] * len(values)
        i = 0
        while i < len(order):
            j = i
            while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
                j += 1
            for k in range(i, j + 1):
                out[order[k]] = (i + j) / 2.0 + 1.0
            i = j + 1
        return out

    rx, ry = ranks(xs), ranks(ys)
    mx, my = sum(rx) / len(rx), sum(ry) / len(ry)
    cov = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    vx = sum((a - mx) ** 2 for a in rx)
    vy = sum((b - my) ** 2 for b in ry)
    if vx == 0 or vy == 0:
        return None
    return cov / (vx * vy) ** 0.5


@dataclass
class DayCheck:
    day: str
    decided_on: list[str]
    funded: list[dict] = field(default_factory=list)
    """route, symbol, trade cap, expected a day, and the day's trades and delivered (at the cap)."""
    top: list[dict] = field(default_factory=list)
    """The best-scored tradable routes: symbol, score, the day's trades and delivered."""
    tradable_delivered: float = 0.0
    tradable_traded: int = 0
    """Tradable routes with a paper trade that day."""
    rank_corr: float | None = None
    rank_n: int = 0

    @property
    def funded_delivered(self) -> float:
        return sum(f["delivered"] for f in self.funded)

    @property
    def top_delivered(self) -> float:
        return sum(t["delivered"] for t in self.top)


def at_cap(trades: list[dict], cap: float) -> float:
    """Paper trades' delivered P&L at a trade size of at most ``cap``: a
    larger paper trade counts in proportion (the ladder would have sent the
    largest rung under the cap)."""
    out = 0.0
    for trade in trades:
        notional = float(trade["notional"] or 0.0)
        share = min(1.0, cap / notional) if notional > 0 else 1.0
        out += float(trade["delivered"] or 0.0) * share
    return out


def check_day(store, day: str, earlier: list[str], capital: float, params: ScoreParams, alloc: AllocParams,
              volatility: dict[str, float], top: int = 5) -> DayCheck:
    return check_period(store, day_start(day), 24.0, earlier, capital, params, alloc, volatility, top)


def check_period(store, start: float, hours: float, earlier: list[str], capital: float, params: ScoreParams,
                 alloc: AllocParams, volatility: dict[str, float], top: int = 5) -> DayCheck:
    """The list decided at ``start`` from the evidence before it, judged by
    the paper trades of the ``hours`` after it."""
    rows = as_of(store, start, params, volatility)
    plan = allocate(rows, capital, alloc)
    seen = judged(store, start, start + hours * 3600.0)
    check = DayCheck(day=period_label(start, hours), decided_on=list(earlier))
    for entry in plan.funded:
        got = seen.get(entry.route_id, {})
        check.funded.append({"route_id": entry.route_id, "symbol": entry.symbol, "cap": entry.max_trade_usd,
                             "expected": entry.expected_daily_usd, "trades": got.get("trades", 0),
                             "delivered": at_cap(got.get("list", []), entry.max_trade_usd),
                             "hours": got.get("hours", 0.0)})
    tradable = [r for r in rows if r.get("tradable") and not r.get("offlist") and r.get("score") is not None]
    for row in tradable[:top]:
        got = seen.get(row["route_id"], {})
        check.top.append({"route_id": row["route_id"], "symbol": row["symbol"], "score": row["score"],
                          "trades": got.get("trades", 0), "delivered": got.get("delivered", 0.0)})
    routes = store.routes()
    for rid, got in seen.items():
        spec = routes.get(rid, {})
        if spec.get("tradable") and not spec.get("offlist") and got["trades"]:
            check.tradable_delivered += got["delivered"]
            check.tradable_traded += 1
    # the ordering: the score against what the day paid per dollar of the
    # route's capital, over tradable routes scored that morning and watched that day
    xs, ys = [], []
    for row in tradable:
        got = seen.get(row["route_id"])
        if not got or got["hours"] <= 0 or not row.get("C"):
            continue
        xs.append(float(row["score"]))
        ys.append(got["delivered"] / (got["hours"] / 24.0) / float(row["C"]))
    check.rank_corr, check.rank_n = spearman(xs, ys), len(xs)
    return check


def check_all(store, capital: float, params: ScoreParams | None = None, alloc: AllocParams | None = None,
              volatility: dict[str, float] | None = None, top: int = 5, hours: float = 24.0) -> list[DayCheck]:
    """Every period of ``hours`` with evidence after the first, decided on
    the periods before it (6 hours: four judgements a day, not one)."""
    params = params or ScoreParams()
    alloc = alloc or AllocParams()
    if volatility is None:
        volatility = {b: v["sigma"] for b, v in (store.meta("volatility") or {}).items() if v.get("sigma")}
    starts = periods_with_evidence(store, hours)
    labels = [period_label(s, hours) for s in starts]
    return [check_period(store, start, hours, labels[:i], capital, params, alloc, volatility, top)
            for i, start in enumerate(starts) if i > 0]
