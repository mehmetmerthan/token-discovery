"""Step 3: the score and the list.

For every route, over a lookback with exponential decay (half-life 3 days):

    score = (P - T - R - S) / C        dollars a day per dollar of capital

* **P** -- delivered profit per day: the paper trades' delivered P&L (at our
  latency; a trade that also survives twice the latency counts 10% more),
  over the time the route was watched.  The single best hour's profit is
  left out, a route must have traded in two separate 6-hour windows, and
  a positive P is shrunk by n / (n + 10), n the surviving trades.
* **T** -- transfer drag per day: one-way flow empties a side; refills a
  day (net flow / batch) times what one costs (a withdrawal fee read from
  KuCoin, or gas for a deposit).
* **R** -- risk charge per day: lambda x daily volatility x token inventory.
* **S** -- setup cost (inventory bought across the spread and fee, moved to
  the wallet, approvals) over 7 days; zero for a route already funded.
* **C** -- capital tied up: the token batches on both venues (at least
  ``trades_per_side`` trades each at the typical size: median notional,
  capped by depth within 25 bps), plus the USDT batch that T assumes.  A
  route that flows one way pays KuCoin's 1 USDT per withdrawal to bring
  its USDT back; that is cheap only in large batches, and a batch is
  capital (the plan had the USDT float at a few trades' worth: a dollar
  every few trades, more than WOD's trades make).

A route is off the list when it cannot be closed: the universe's reasons
(transfers shut, a tax, a contract mismatch), and those that need watching
first -- no size inside 25 bps, a median size above 25% of the venue's
turnover, a gap that never closes, a withdrawal fee above three days of P.
"""

from __future__ import annotations

import logging
import math
import statistics
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..live.cycle import Direction

logger = logging.getLogger(__name__)

DAY_S = 86_400.0


@dataclass
class ScoreParams:
    half_life_days: float = 3.0
    lookback_days: float = 21.0
    confidence_k: float = 10.0
    min_windows: int = 2
    window_s: float = 6 * 3600.0
    robust_weight: float = 0.10
    risk_lambda: float = 0.10
    """0.1 "cautious", 0.025 "relaxed"."""
    holding_days: float = 7.0
    trades_per_side: int = 2
    min_size_usd: float = 10.0
    """The smallest trade the ladder sends: a route without this much inside
    25 bps of its touch has no size."""
    turnover_cap: float = 0.25
    standing_share: float = 0.5
    standing_run_s: float = 3600.0
    wd_fee_days: float = 3.0
    default_volatility: float = 0.10
    usdt_withdraw_fee: float = 1.0
    """KuCoin's USDT withdrawal fee on BEP20 (1 USDT on 2026-10-02); read live
    when the list is written."""
    usdt_batch_cap: float = 1_000.0
    tbill_apr: float = 0.041
    unknown_withdraw_fee_usd: float = 1.0
    """For a venue that does not publish its withdrawal fee (MEXC); labelled."""
    max_size_usd: float = 150.0
    """The trader's largest trade: a seeded replay trade sized up to $300."""
    deposit_gas_usd: float = 0.01
    """An ERC-20 transfer to KuCoin's deposit address, about 50k gas on BSC."""
    approval_gas_usd: float = 0.01

    @property
    def tbill_daily(self) -> float:
        return self.tbill_apr / 365.0


def decay(t: float, now: float, half_life_days: float) -> float:
    return 0.5 ** (max(0.0, now - t) / (half_life_days * DAY_S))


@dataclass
class Evidence:
    """What a route's paper trades and watched time say, before costs."""

    days: float = 0.0
    """Watched time, decayed, in days."""
    trades: int = 0
    surviving: int = 0
    scanner_trades: int = 0
    seed_trades: int = 0
    windows: int = 0
    weighted_delivered: float = 0.0
    best_hour: float = 0.0
    opportunities_per_day: float = 0.0
    survival_share: float | None = None
    per_surviving: float | None = None
    exposed_share: float | None = None
    robust_share: float | None = None
    median_size: float | None = None
    net_flow_per_day: float = 0.0
    """Token flow a day, signed: positive moves tokens into the wallet
    (buys on chain), negative onto KuCoin."""
    refill_to_wallet_per_day: float = 0.0
    """Flow transfers must carry back, a day, from runs toward the wallet
    (buys on chain): what the trades, in order, push past the band the
    sides absorb.  Runs in opposite directions on different days do not
    cancel -- a side holds a trade or two, so each run is moved back (SUP on
    2026-10-02/03: one way one day, the other way the next, a net near zero
    and $34.68 a day of transfers at $10 trades)."""
    refill_to_kucoin_per_day: float = 0.0
    """The same for runs toward KuCoin (sells on chain)."""
    refill_flow_per_day: float = 0.0
    """Both together."""
    p_raw: float = 0.0
    p: float = 0.0
    sources: list = field(default_factory=list)


def evidence(trades: list[dict], observations: list[dict], now: float, params: ScoreParams) -> Evidence:
    """P and what it rests on, from one route's trades and watched windows."""
    ev = Evidence()
    for obs in observations:
        mid = 0.5 * (float(obs["start"]) + float(obs["end"]))
        ev.days += float(obs["seconds"]) * decay(mid, now, params.half_life_days) / DAY_S
    if not trades:
        return ev
    ev.trades = len(trades)
    ev.surviving = sum(1 for t in trades if t["delivered"] > 0)
    ev.scanner_trades = sum(1 for t in trades if t["source"] == "scanner")
    ev.seed_trades = ev.trades - ev.scanner_trades
    ev.sources = sorted({t["source"] for t in trades})
    ev.windows = len({int(t["t"] // params.window_s) for t in trades})
    hours: dict[int, float] = {}
    weighted_count = 0.0
    flow = 0.0
    for t in trades:
        w = decay(t["t"], now, params.half_life_days)
        value = t["delivered"]
        if value > 0 and t.get("robust") is not None and t["robust"] > 0:
            value *= 1.0 + params.robust_weight
        ev.weighted_delivered += w * value
        weighted_count += w
        hour = int(t["t"] // 3600)
        hours[hour] = hours.get(hour, 0.0) + w * value
        sign = 1.0 if t["direction"] == Direction.BUY_DEX_SELL_CEX else -1.0
        flow += w * sign * t["notional"]
    ev.best_hour = max(0.0, max(hours.values()))
    surviving = [t["delivered"] for t in trades if t["delivered"] > 0]
    ev.survival_share = ev.surviving / ev.trades
    ev.per_surviving = statistics.fmean(surviving) if surviving else None
    ev.exposed_share = sum(1 for t in trades if t.get("exposed")) / ev.trades
    priced_robust = [t for t in trades if t.get("robust") is not None]
    ev.robust_share = (sum(1 for t in priced_robust if t["robust"] > 0) / len(priced_robust)) if priced_robust else None
    ev.median_size = statistics.median(t["notional"] for t in trades)
    # The sides hold ``trades_per_side`` trades and are refilled under one:
    # the trades, in order, swing them within a band of that many trades
    # less one, and what runs past the band is moved back by transfer, each
    # way at its own costs (each dollar weighted by its trade's age).
    band = (params.trades_per_side - 1) * ev.median_size
    position, to_wallet, to_kucoin = 0.0, 0.0, 0.0
    for t in sorted(trades, key=lambda t: t["t"]):
        w = decay(t["t"], now, params.half_life_days)
        position += t["notional"] if t["direction"] == Direction.BUY_DEX_SELL_CEX else -t["notional"]
        if position > band:
            to_wallet += w * (position - band)
            position = band
        elif position < -band:
            to_kucoin += w * (-band - position)
            position = -band
    if ev.days > 0:
        ev.opportunities_per_day = weighted_count / ev.days
        ev.net_flow_per_day = flow / ev.days
        ev.refill_to_wallet_per_day = to_wallet / ev.days
        ev.refill_to_kucoin_per_day = to_kucoin / ev.days
        ev.refill_flow_per_day = ev.refill_to_wallet_per_day + ev.refill_to_kucoin_per_day
        ev.p_raw = (ev.weighted_delivered - ev.best_hour) / ev.days
    if ev.p_raw > 0:
        if ev.windows < params.min_windows:
            ev.p = 0.0
        else:
            ev.p = ev.p_raw * ev.surviving / (ev.surviving + params.confidence_k)
    else:
        ev.p = ev.p_raw
    return ev


def depth_medians(observations: list[dict]) -> tuple[float | None, float | None]:
    """The median dollars within 25 bps on each side, over watched windows."""
    bids = [o["detail"].get("depth_bid_usd") for o in observations if o["detail"].get("depth_bid_usd") is not None]
    asks = [o["detail"].get("depth_ask_usd") for o in observations if o["detail"].get("depth_ask_usd") is not None]
    return (statistics.median(bids) if bids else None, statistics.median(asks) if asks else None)


def standing(observations: list[dict], episodes: list[dict], params: ScoreParams) -> str:
    """Why the route's gap looks like one that never closes, or "".

    The scanner's own watching decides when it has any: the decision held for
    half the watched time with an unbroken run of an hour.  Without it, the
    audit's class for the latest recorded day stands."""
    scanner = [o for o in observations if o["source"] == "scanner"]
    if scanner:
        seen = sum(o["seconds"] for o in scanner)
        held = sum(sum((o["detail"].get("trade") or {}).values()) for o in scanner)
        longest = max((e["seconds"] for e in episodes), default=0.0)
        if seen > 0 and held / seen >= params.standing_share and longest >= params.standing_run_s:
            return f"a standing gap: the decision held {held / seen:.0%} of the watched time, {longest / 60:.0f} min unbroken"
        return ""
    audited = sorted((o for o in observations if o["source"].startswith("audit4")), key=lambda o: o["start"])
    if audited:
        classes = audited[-1]["detail"].get("classes") or []
        if classes:
            return f"the audit found its gap {', '.join(classes)} on {audited[-1]['source'].split(':', 1)[1]}"
    return ""


def costs(spec: dict, ev: Evidence, size: float, volatility: float, funded: bool, params: ScoreParams) -> dict:
    """T, R, S and C for a route trading at ``size``.

    One-way flow moves tokens to one venue and USDT to the other, and both
    must go back: what the runs push past the band the sides absorb
    (``Evidence.refill_to_wallet_per_day``, ``refill_to_kucoin_per_day``;
    never less than the net), each way at its own costs -- a run toward the
    wallet (buys on chain) sends its tokens back by deposit (gas) and fetches
    its USDT by KuCoin's withdrawal (its fee), a run toward KuCoin the other
    way round.  Each is moved in batches chosen to balance the fees of a
    move against the cost of holding the batch: the token batch against the
    risk charge on it (``sqrt(fees x flow / (lambda x sigma))``), the USDT
    batch -- which carries no price risk, and sits where moving it costs a
    fee -- against its idle time at the T-bill rate, at most
    ``usdt_batch_cap``; the other way's USDT goes back by deposit, a working
    stock at a time.  Never less than the working stock (``trades_per_side``
    trades) or KuCoin's withdrawal minimum."""
    price = float(spec.get("cex_mid") or spec.get("pool_price_usd") or 0.0)
    # a fee the venue does not publish (MEXC, Gate) is unknown, not zero:
    # ``unknown_withdraw_fee_usd`` stands in for it
    fee_units = spec.get("withdraw_fee")
    withdraw_fee_usd = float(fee_units) * price if fee_units is not None and price > 0 else None
    token_fee = withdraw_fee_usd if withdraw_fee_usd is not None else params.unknown_withdraw_fee_usd
    # the runs each way, never less than the net they leave
    to_wallet_flow = max(ev.refill_to_wallet_per_day, ev.net_flow_per_day, 0.0)
    to_kucoin_flow = max(ev.refill_to_kucoin_per_day, -ev.net_flow_per_day, 0.0)
    flow = to_wallet_flow + to_kucoin_flow
    to_wallet = ev.net_flow_per_day >= 0
    # tokens piling up in the wallet go back by deposit (gas) and USDT comes
    # out of KuCoin by withdrawal (its fee); the other way round otherwise.
    # (``token_cost``, ``usdt_cost``: the net direction's, as listed.)
    gas, usdt_fee = params.deposit_gas_usd, params.usdt_withdraw_fee
    token_cost = gas if to_wallet else token_fee
    usdt_cost = usdt_fee if to_wallet else gas
    working = params.trades_per_side * size
    risk_rate = params.risk_lambda * volatility
    token_floor = working if to_kucoin_flow <= 0 else max(working, float(spec.get("withdraw_min") or 0.0) * price)
    token_fees = to_wallet_flow * gas + to_kucoin_flow * token_fee
    token_batch = token_floor
    if token_fees > 0 and risk_rate > 0:
        token_batch = max(token_floor, math.sqrt(token_fees / risk_rate))
    if to_wallet_flow > 0 or to_kucoin_flow <= 0:
        batch_flow, batch_cost, other_flow, other_cost = to_wallet_flow, usdt_fee, to_kucoin_flow, gas
    else:
        batch_flow, batch_cost, other_flow, other_cost = to_kucoin_flow, gas, 0.0, 0.0
    usdt_batch = working
    if batch_flow > 0:
        usdt_batch = max(working, min(params.usdt_batch_cap, math.sqrt(batch_flow * batch_cost / params.tbill_daily)))
    t = (token_fees / token_batch if token_batch > 0 else 0.0) + (
        batch_flow / usdt_batch * batch_cost if usdt_batch > 0 else 0.0) + (
        other_flow / working * other_cost if working > 0 else 0.0)
    inventory = 2 * token_batch
    r = risk_rate * inventory
    spread_bps = spec.get("cex_spread_bps") or 0.0
    taker = float(spec.get("cex_taker_fee") or 0.001)
    setup = inventory * (spread_bps / 2e4 + taker) + token_fee + 2 * params.approval_gas_usd
    s = 0.0 if funded else setup / params.holding_days
    # The USDT batch is the route's own capital too: T is only this low if
    # the venue that drains holds a batch this large (KuCoin's 1 USDT a
    # withdrawal on a few trades' worth would cost a dollar every few trades).
    return {"T": t, "R": r, "S": s, "C": inventory + usdt_batch, "inventory": inventory, "usdt_float": usdt_batch,
            "usdt_batch": usdt_batch, "token_batch": token_batch, "setup_usd": setup,
            "refills_per_day": flow / token_batch if token_batch > 0 else 0.0, "withdraw_fee_usd": withdraw_fee_usd,
            "token_cost_usd": token_cost, "usdt_cost_usd": usdt_cost, "risk_rate": risk_rate}


def score_route(spec: dict, trades: list[dict], observations: list[dict], episodes: list[dict],
                volatility: float | None, now: float, params: ScoreParams, funded: bool = False) -> dict:
    """One row of the list."""
    ev = evidence(trades, observations, now, params)
    vol = volatility if volatility is not None else params.default_volatility
    bid_depth, ask_depth = depth_medians(observations)
    reasons = list(spec.get("offlist") or [])
    size = None
    if ev.median_size is not None:
        size = min(ev.median_size, params.max_size_usd)
        side_depth = bid_depth if ev.net_flow_per_day >= 0 else ask_depth
        if side_depth is not None:
            size = min(size, side_depth)
    if bid_depth is not None and ask_depth is not None and max(bid_depth, ask_depth) < params.min_size_usd:
        reasons.append(f"no size inside 25 bps (median ${bid_depth:,.2f} bids, ${ask_depth:,.2f} asks)")
    turnover = float(spec.get("cex_volume_24h_usd") or 0.0)
    if ev.median_size is not None and turnover > 0 and ev.median_size > params.turnover_cap * turnover:
        reasons.append(f"median size ${ev.median_size:,.2f} is above 25% of the venue's turnover (${turnover:,.0f})")
    gap = standing(observations, episodes, params)
    if gap:
        reasons.append(gap)
    watched = sum(o["seconds"] for o in observations if o["source"] == "scanner")
    capped = sum(o["detail"].get("capped") or 0 for o in observations if o["source"] == "scanner")
    if watched > 0 and capped / watched >= params.standing_share:
        reasons.append(f"the book and the pool were more than 10% apart {capped / watched:.0%} of the watched "
                       "time: not one asset at two prices")
    row = {
        "route_id": spec["route_id"], "venue": spec.get("venue"), "symbol": spec.get("symbol"),
        "base": spec.get("base"), "tax_verified": spec.get("tax_verified"),
        "cex_spread_bps": spec.get("cex_spread_bps"),
        "chain": spec.get("chain"), "pool": spec.get("pool"), "dex": spec.get("dex"), "kind": spec.get("kind"),
        "strategy": spec.get("strategy"), "group": spec.get("group") or spec["route_id"],
        "tradable": bool(spec.get("tradable")), "tradable_reason": spec.get("tradable_reason") or "",
        "perp": spec.get("perp"), "volatility": vol, "volatility_source": "KuCoin daily candles"
        if volatility is not None else "assumed",
        "transfers": "open" if spec.get("deposit_enabled") and spec.get("withdraw_enabled") else (
            "unknown" if spec.get("deposit_enabled") is None else "closed"),
        "fee_bps": spec.get("fee_bps"), "taker_bps": (spec.get("cex_taker_fee") or 0) * 1e4 or None,
        "turnover_usd": turnover or None, "depth_bid_usd": bid_depth, "depth_ask_usd": ask_depth,
        **{k: v for k, v in asdict(ev).items() if k not in ("sources",)}, "sources": ev.sources,
        "size": size, "P": ev.p, "T": None, "R": None, "S": None, "C": None, "score": None,
        "per_1000_per_day": None, "net_per_day": None, "offlist": reasons, "funded": funded,
    }
    if size is None or size <= 0:
        row["why_no_score"] = "no paper trade yet" if not trades else "no size"
        return row
    parts = costs(spec, ev, size, vol, funded, params)
    row.update({k: parts[k] for k in ("T", "R", "S", "C", "inventory", "usdt_float", "usdt_batch", "token_batch",
                                      "setup_usd", "refills_per_day", "withdraw_fee_usd", "token_cost_usd",
                                      "usdt_cost_usd", "risk_rate")})
    net = ev.p - parts["T"] - parts["R"] - parts["S"]
    row["net_per_day"] = net
    row["score"] = net / parts["C"] if parts["C"] > 0 else None
    row["per_1000_per_day"] = row["score"] * 1000.0 if row["score"] is not None else None
    if parts["withdraw_fee_usd"] is not None and ev.p > 0 and parts["withdraw_fee_usd"] > params.wd_fee_days * ev.p:
        reasons.append(f"withdrawal fee ${parts['withdraw_fee_usd']:,.2f} is above three days of P "
                       f"(${ev.p:,.2f} a day)")
    return row


def rank(rows: list[dict]) -> list[dict]:
    """Routes on the list with a score first, best first; then the rest."""
    def key(row: dict) -> tuple:
        scored = row.get("score") is not None
        return (bool(row.get("offlist")), not scored, -(row.get("score") or 0.0), row["route_id"])

    ordered = sorted(rows, key=key)
    for i, row in enumerate(ordered, 1):
        row["rank"] = i
    return ordered


def score_all(store, now: float, params: ScoreParams, volatility: dict[str, float],
              funded: set[str] | None = None) -> list[dict]:
    """Every route in the store, scored and ranked."""
    since = now - params.lookback_days * DAY_S
    routes = store.routes()
    trades: dict[str, list] = {}
    for trade in store.paper_trades(since=since):
        trades.setdefault(trade["route_id"], []).append(trade)
    observations: dict[str, list] = {}
    for obs in store.observations(since=since):
        observations.setdefault(obs["route_id"], []).append(obs)
    episodes: dict[str, list] = {}
    for episode in store.episodes(since=since):
        episodes.setdefault(episode["route_id"], []).append(episode)
    funded = funded or set()
    rows = []
    for rid, spec in routes.items():
        base = str(spec.get("base") or "").upper()
        rows.append(score_route(spec, trades.get(rid, []), observations.get(rid, []), episodes.get(rid, []),
                                volatility.get(base), now, params, funded=rid in funded))
    return rank(rows)


# -- volatility ------------------------------------------------------------------------


def daily_volatility(candles: list) -> float | None:
    """Standard deviation of daily log returns from KuCoin's ``1day`` candles
    (``[time, open, close, high, low, volume, turnover]``, newest first)."""
    closes = []
    for row in sorted(candles or [], key=lambda r: int(r[0])):
        try:
            closes.append(float(row[2]))
        except (TypeError, ValueError, IndexError):
            continue
    returns = [math.log(b / a) for a, b in zip(closes, closes[1:]) if a > 0 and b > 0]
    if len(returns) < 7:
        return None
    return statistics.pstdev(returns[-30:])


async def read_volatility(http, bases: list[str], store, max_age_s: float = 6 * 3600.0) -> dict[str, float]:
    """Each token's daily volatility from KuCoin's candles, read at most every
    six hours and kept in the store."""
    cached = store.meta("volatility") or {}
    now = time.time()
    out = {base: v["sigma"] for base, v in cached.items() if now - v["t"] < max_age_s and v.get("sigma")}
    for base in bases:
        if base in out:
            continue
        try:
            payload = await http.get_json("https://api.kucoin.com/api/v1/market/candles",
                                          params={"type": "1day", "symbol": f"{base}-USDT"})
        except Exception as exc:  # noqa: BLE001 - the default stands in, labelled
            logger.debug("candles for %s unread: %s", base, exc)
            continue
        sigma = daily_volatility((payload or {}).get("data") or [])
        if sigma is not None:
            out[base] = sigma
            cached[base] = {"sigma": sigma, "t": now}
    store.set_meta("volatility", cached)
    return out


async def read_usdt_withdraw_fee(http) -> float | None:
    """KuCoin's USDT withdrawal fee on BEP20, from its currency record."""
    try:
        payload = await http.get_json("https://api.kucoin.com/api/v3/currencies/USDT")
    except Exception:  # noqa: BLE001
        return None
    for chain in ((payload or {}).get("data") or {}).get("chains") or []:
        if str(chain.get("chainId") or "").lower() in ("bsc", "bep20"):
            try:
                return float(chain.get("withdrawalMinFee") or chain.get("withdrawMinFee"))
            except (TypeError, ValueError):
                return None
    return None


# -- the list as printed -------------------------------------------------------------------


def _usd(x: float | None, places: int = 2) -> str:
    if x is None:
        return "-"
    return f"-${abs(x):,.{places}f}" if x < 0 else f"${x:,.{places}f}"


def status_of(row: dict) -> str:
    if row.get("offlist"):
        return "OFF: " + "; ".join(row["offlist"])
    if not row.get("tradable"):
        return "watched: " + row.get("tradable_reason", "")
    decision = row.get("decision")
    if decision:
        return decision
    return "tradable"


def list_lines(rows: list[dict], top: int = 40, now: float | None = None) -> list[str]:
    """The list as the owner reads it."""
    when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(now or time.time()))
    lines = [
        f"  THE LIST, {when}: {len(rows)} routes, {sum(1 for r in rows if r.get('score') is not None)} scored, "
        f"{sum(1 for r in rows if r.get('tradable') and not r.get('offlist'))} tradable and on the list",
        "  score = (P - T - R - S) / C; dollars a day. P delivered profit (confidence-shrunk, best hour out), T transfer "
        "drag, R risk charge, S setup over 7 days, C capital",
        f"  {'#':>3} {'route':<26} {'perp':<4} {'opp/d':>6} {'surv':>5} {'size':>7} {'P/d':>7} {'T/d':>6} "
        f"{'R/d':>6} {'S/d':>6} {'C':>7} {'$/1k/d':>7} {'vol':>5} {'evidence':<18} status",
    ]
    for row in rows[:top]:
        survival = row.get("survival_share")
        evidence_text = f"{row.get('windows', 0)}w {row.get('scanner_trades', 0)}+{row.get('seed_trades', 0)}t"
        name = f"{row.get('venue', '')[:2]} {row.get('symbol', '')}"
        if row.get("strategy") == "triangular":
            name += " tri"
        lines.append(
            f"  {row['rank']:>3} {name[:26]:<26} {'yes' if row.get('perp') else 'no':<4} "
            f"{row.get('opportunities_per_day') or 0:>6.1f} {'' if survival is None else f'{survival:.0%}':>5} "
            f"{_usd(row.get('size'), 0):>7} {_usd(row.get('P')):>7} {_usd(row.get('T')):>6} {_usd(row.get('R')):>6} "
            f"{_usd(row.get('S')):>6} {_usd(row.get('C'), 0):>7} "
            f"{'' if row.get('per_1000_per_day') is None else _usd(row['per_1000_per_day']):>7} "
            f"{row.get('volatility', 0) * 100:>4.0f}% {evidence_text:<18} {status_of(row)}"
        )
    return lines


class ListWriter:
    """Scores the store every ten minutes, writes the list to it and to a
    text file beside it, and prints the top of it."""

    PREVIEW_CAPITAL = 1_000.0
    """The capital the list's decision column is worked out for until the
    trader has said how much it may use (``meta['capital']``)."""

    def __init__(self, store, http=None, params: ScoreParams | None = None, out=print, top: int = 30) -> None:
        self.store, self.http, self.out, self.top = store, http, out, top
        self.params = params or ScoreParams()
        self.volatility: dict[str, float] = {}

    def decide(self, rows: list[dict], now: float) -> list[str]:
        """The allocator's decision on every row, for the capital the trader
        set (or a preview), kept in the state beside the list."""
        from .allocator import allocate, plan_lines  # the list does not need it to be scored

        capital = float(self.store.meta("capital") or self.PREVIEW_CAPITAL)
        current = {k: float(v) for k, v in (self.store.meta("funded") or {}).items()}
        plan = allocate(rows, capital, current=current)
        decisions = plan.decisions()
        for row in rows:
            row["decision"] = decisions.get(row["route_id"], "")
        self.store.set_meta("allocation", {
            "t": now, "capital": capital, "preview": self.store.meta("capital") is None,
            "note": plan.note, "token_usd": plan.token_usd, "idle_usd": plan.idle_usd,
            "expected_daily_usd": plan.expected_daily_usd,
            "funded": {e.route_id: {"token_usd": e.token_usd, "max_trade_usd": e.max_trade_usd,
                                    "expected_daily_usd": e.expected_daily_usd} for e in plan.funded},
        })
        lines = plan_lines(plan)
        if self.store.meta("capital") is None:
            lines[0] += f" [a preview at ${capital:,.0f}: the trader has not set its capital]"
        return lines

    async def write(self, now: float | None = None) -> list[dict]:
        now = now or time.time()
        if self.http is not None:
            # KuCoin's candles exist for its own markets; a token only another
            # venue lists keeps the assumed volatility, labelled as such
            bases = sorted({str(s.get("base") or "").upper() for s in self.store.routes().values()
                            if s.get("base") and s.get("venue") == "kucoin"})
            try:
                self.volatility = await read_volatility(self.http, bases, self.store)
                fee = await read_usdt_withdraw_fee(self.http)
                if fee is not None:
                    self.params.usdt_withdraw_fee = fee
            except Exception as exc:  # noqa: BLE001 - the last figures serve
                logger.warning("volatility or fees unread: %r", exc)
        funded = set((self.store.meta("funded") or {}).keys())
        rows = score_all(self.store, now, self.params, self.volatility, funded)
        allocation = self.decide(rows, now)
        self.store.write_scores(now, rows)
        lines = list_lines(rows, self.top, now) + [""] + allocation
        path = Path(str(self.store.path)).with_name("list.txt")
        try:
            path.write_text("\n".join(list_lines(rows, len(rows), now) + [""] + allocation) + "\n",
                            encoding="utf-8")
        except OSError:
            pass
        self.out("\n" + "\n".join(lines) + "\n")
        return rows
