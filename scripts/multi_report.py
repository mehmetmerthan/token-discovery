"""What the multi-route system made, per route and in total, and how much of it the market made.

    python -m scripts.multi_report                          # every session in runs/multi/live/journal
    python -m scripts.multi_report --since 2026-10-03       # sessions started on or after this UTC day
    python -m scripts.multi_report runs/multi/live/journal/20261003T080000Z_MULTI_run.jsonl

Reads the trader's journals (``scripts/multi_trade.py``) and prints, per route
and in total:

* arbitrage: what the cycles booked, and with KuCoin's fee as paid (in KCS);
* price: what price moves did to the holdings with nothing traded -- the
  trader's minute-by-minute portfolio snapshots, each pair split as
  ``arbsim.live.runner.decompose`` splits a session;
* transfers: KuCoin's withdrawal fees and the gas of deposits; the gas of
  approvals apart;
* everything else the holdings did at constant prices: the spread paid buying
  and selling inventory, rounding, money moved in or out by hand;
* idle capital: what the allocator left in USDT;
* the return on deployed and on total capital, beside the T-bill rate.

The parts add up to the change in value exactly.  Dry runs are reported
apart and never added to real money.  Read-only: it opens journals and prints.
"""

from __future__ import annotations

import argparse
import calendar
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.live_report import load  # noqa: E402

DEFAULT_DIR = Path("runs/multi/live/journal")
TBILL_APR = 0.041
ANNUALISE_AFTER_H = 24.0
"""A year's rate from less than a day of trading says nothing."""
MOVED = ("sent", "confirmed", "credited")
"""Transfer states in which the money has left: their fees were paid."""
SHARED = "shared"


def usd(x: float) -> str:
    return f"-${abs(x):,.2f}" if x < -0.005 else f"${abs(x):,.2f}" if abs(x) < 0.005 else f"+${x:,.2f}"


def num(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError):
        return 0.0


def base_of(route_id: str) -> str:
    """``kucoin:WOD-USDT:bsc:0x...`` -> ``WOD``."""
    parts = route_id.split(":")
    return parts[1].split("-")[0].upper() if len(parts) > 1 else route_id


@dataclass
class Session:
    path: Path
    rows: list[dict]
    armed: bool
    capital: float
    start: float
    end: float

    @property
    def hours(self) -> float:
        return max(0.0, self.end - self.start) / 3600.0


def session_of(path: Path, rows: list[dict]) -> Session | None:
    begin = next((r for r in rows if r.get("event") == "multi_run_start"), None)
    if begin is None:
        return None
    arming = next((r for r in rows if r.get("event") == "arming"), {})
    stamps = [num(r.get("t")) for r in rows if r.get("t") is not None]
    return Session(path=path, rows=rows, armed=bool(arming.get("is_armed")), capital=num(begin.get("capital")),
                   start=min(stamps), end=max(stamps))


# -- the parts ---------------------------------------------------------------------------------


@dataclass
class Money:
    """One set of sessions' money, split into its parts."""

    value_start: float = 0.0
    value_end: float = 0.0
    hours: float = 0.0
    capital_hours: float = 0.0
    deployed_hours: float = 0.0
    idle_hours: float = 0.0
    price: dict = field(default_factory=dict)          # asset -> price effect
    trading: float = 0.0
    routes: dict = field(default_factory=dict)         # route -> {cycles, sent, complete, exposed, booked, correction}
    transfer_fees: dict = field(default_factory=dict)  # currency -> dollars (positive = paid)
    transfer_count: dict = field(default_factory=dict)  # kind -> count
    gas: dict = field(default_factory=dict)            # label -> dollars (positive = paid)
    unknown_transfers: list = field(default_factory=list)

    @property
    def change(self) -> float:
        return self.value_end - self.value_start

    @property
    def booked(self) -> float:
        return sum(r["booked"] for r in self.routes.values())

    @property
    def correction(self) -> float:
        return sum(r["correction"] for r in self.routes.values())

    @property
    def transfers(self) -> float:
        return sum(self.transfer_fees.values()) + self.gas.get("deposit", 0.0)

    @property
    def operations_gas(self) -> float:
        return sum(v for k, v in self.gas.items() if k != "deposit")

    @property
    def other(self) -> float:
        """The trading effect not explained by the cycles, transfers and gas."""
        return self.trading - self.booked - self.correction + self.transfers + self.operations_gas


def chain_portfolio(rows: list[dict]) -> tuple[float, float, dict, float, dict]:
    """The session's snapshots chained: (value at the first, at the last,
    price effect by asset, trading effect, the last marks).  Each pair is
    split as ``decompose`` does -- price on the later holdings, trading at
    the earlier marks -- so the two add up to the change exactly."""
    snaps = [r for r in rows if r.get("event") == "portfolio"]
    if not snaps:
        return 0.0, 0.0, {}, 0.0, {}
    price: dict[str, float] = {}
    trading = 0.0
    for a, b in zip(snaps, snaps[1:]):
        ha, hb = a.get("holdings") or {}, b.get("holdings") or {}
        ma, mb = a.get("marks") or {}, b.get("marks") or {}
        for asset in set(ha) | set(hb):
            q0, q1 = num(ha.get(asset)), num(hb.get(asset))
            p0 = num(ma.get(asset)) or num(mb.get(asset))
            p1 = num(mb.get(asset)) or p0
            price[asset] = price.get(asset, 0.0) + q1 * (p1 - p0)
            trading += (q1 - q0) * p0
    return (num(snaps[0].get("value_usd")), num(snaps[-1].get("value_usd")), price, trading,
            snaps[-1].get("marks") or {})


def arbitrage(rows: list[dict], into: dict) -> None:
    """The cycles by route: counts, booked P&L, the fee as paid."""
    for r in rows:
        name = r.get("event")
        if name not in ("cycle_outcome", "fee_as_paid"):
            continue
        route = into.setdefault(r.get("route") or "?", {"cycles": 0, "sent": 0, "complete": 0, "exposed": 0,
                                                        "booked": 0.0, "correction": 0.0})
        if name == "fee_as_paid":
            route["correction"] += num(r.get("correction_usd"))
            continue
        route["cycles"] += 1
        route["sent"] += 1 if r.get("dex_tx") else 0
        route["complete"] += 1 if r.get("complete") else 0
        route["exposed"] += 1 if r.get("exposed") else 0
        route["booked"] += num(r.get("pnl_usd"))


def transfers(rows: list[dict]) -> dict[str, dict]:
    """Every transfer's latest state, by its id."""
    latest: dict[str, dict] = {}
    for r in rows:
        if r.get("event") == "transfer" and r.get("id"):
            latest[r["id"]] = r
    return latest


def gas_paid(rows: list[dict], into: dict, bnb_usd: float) -> None:
    """Gas of every transaction but the swaps (their gas is in the cycles' P&L)."""
    for r in rows:
        if r.get("event") != "tx_outcome" or not r.get("mined") or r.get("label") == "swap":
            continue
        bnb = num(r.get("gas_used")) * num(r.get("effective_gas_price")) / 1e18
        into[str(r.get("label"))] = into.get(str(r.get("label")), 0.0) + bnb * bnb_usd


def capital_in_use(session: Session) -> tuple[float, float, float]:
    """Capital, deployed and idle dollars, each times the hours it was so
    (the allocator's plans, each until the next)."""
    plans = [r for r in session.rows if r.get("event") == "allocation"]
    if not plans:
        return session.capital * session.hours, 0.0, session.capital * session.hours
    before = max(0.0, num(plans[0].get("t")) - session.start) / 3600.0   # all in USDT until the first plan
    capital = idle = session.capital * before
    deployed = 0.0
    for k, plan in enumerate(plans):
        until = num(plans[k + 1].get("t")) if k + 1 < len(plans) else session.end
        hours = max(0.0, until - num(plan.get("t"))) / 3600.0
        cap = num(plan.get("capital")) or session.capital
        capital += cap * hours
        idle += num(plan.get("idle_usd")) * hours
        deployed += (cap - num(plan.get("idle_usd"))) * hours
    return capital, deployed, idle


def money_of(sessions: list[Session]) -> Money:
    m = Money()
    seen: dict[str, dict] = {}
    for s in sessions:
        v0, v1, price, trading, marks = chain_portfolio(s.rows)
        m.value_start += v0
        m.value_end += v1
        m.trading += trading
        for asset, amount in price.items():
            m.price[asset] = m.price.get(asset, 0.0) + amount
        m.hours += s.hours
        capital, deployed, idle = capital_in_use(s)
        m.capital_hours += capital
        m.deployed_hours += deployed
        m.idle_hours += idle
        arbitrage(s.rows, m.routes)
        gas_paid(s.rows, m.gas, num(marks.get("BNB")))
        seen.update(transfers(s.rows))
    for t in seen.values():
        if t.get("status") == "uncertain":
            m.unknown_transfers.append(t)
        if t.get("status") not in MOVED:
            continue
        m.transfer_count[t.get("kind")] = m.transfer_count.get(t.get("kind"), 0) + 1
        amount = num(t.get("amount"))
        unit = num(t.get("usd")) / amount if amount else 0.0
        fee = num(t.get("fee")) * unit
        if fee:
            m.transfer_fees[t.get("currency")] = m.transfer_fees.get(t.get("currency"), 0.0) + fee
    return m


# -- the report ---------------------------------------------------------------------------------


def route_name(route_id: str) -> str:
    """``kucoin:WOD-USDT:bsc:0xcf39...`` -> ``WOD-USDT 0xcf39e58e``."""
    parts = route_id.split(":")
    return f"{parts[1]} {parts[3][:10]}" if len(parts) == 4 else route_id


def per_route(m: Money) -> list[list]:
    """route, cycles, complete, exposed, booked, as paid, price, transfers,
    net.  A token's price moves and transfer fees go to its first route (two
    pools of one token share one inventory); what no route owns -- USDT, BNB
    and KCS, approvals, the rest -- to the shared row.  The rows add up to
    the change in value."""
    rows = []
    owned: set[str] = set()
    for route in sorted(m.routes):
        r, base = m.routes[route], base_of(route)
        price = m.price.get(base, 0.0) if base not in owned else 0.0
        fees = -m.transfer_fees.get(base, 0.0) if base not in owned else 0.0
        owned.add(base)
        paid = r["booked"] + r["correction"]
        rows.append([route_name(route), r["cycles"], r["complete"], r["exposed"], r["booked"], paid, price, fees,
                     paid + price + fees])
    for asset in sorted(a for a in m.price if a not in ("USDT", "USDC", "BNB", "KCS") and a not in owned):
        owned.add(asset)
        price, fees = m.price[asset], -m.transfer_fees.get(asset, 0.0)
        rows.append([f"{asset} (held, no cycle)", 0, 0, 0, 0.0, 0.0, price, fees, price + fees])
    shared_price = sum(v for a, v in m.price.items() if a not in owned)
    shared_fees = -sum(v for c, v in m.transfer_fees.items() if c not in owned) - m.gas.get("deposit", 0.0)
    shared = shared_price + shared_fees - m.operations_gas + m.other
    rows.append([f"{SHARED} (USDT, BNB, KCS; approvals; the rest)", 0, 0, 0, 0.0, 0.0, shared_price,
                 shared_fees, shared])
    return rows


def lines(m: Money, sessions: list[Session], armed: bool) -> list[str]:
    out = []
    if not sessions:
        return ["  no session"]
    t0, t1 = min(s.start for s in sessions), max(s.end for s in sessions)
    when = f"{time.strftime('%Y-%m-%d %H:%M', time.gmtime(t0))} -> {time.strftime('%Y-%m-%d %H:%M', time.gmtime(t1))} UTC"
    kind = "armed" if armed else "DRY-RUN (nothing was sent; holdings partly simulated)"
    out.append(f"  {len(sessions)} {kind} session(s), {when}, {m.hours:.2f} h traded")
    if not m.value_start and not m.value_end:
        out.append("  no portfolio was valued (no session ran a funds round)")
        return out
    sent = sum(r["sent"] for r in m.routes.values())
    complete = sum(r["complete"] for r in m.routes.values())
    exposed = sum(r["exposed"] for r in m.routes.values())
    out.append("")
    out.append("THE MONEY (both venues and in transit, every holding at its KuCoin mid)")
    out.append(f"  value ${m.value_start:,.2f} -> ${m.value_end:,.2f}: {usd(m.change)} over {m.hours:.2f} h")
    cycles = sum(r["cycles"] for r in m.routes.values())
    out.append(f"    arbitrage booked by the cycles      {usd(m.booked):>10}   ({cycles} cycle{'s' if cycles != 1 else ''}: "
               f"{sent} sent, {complete} complete, {exposed} exposed)")
    out.append(f"      KuCoin's fee as paid (KCS)        {usd(m.correction):>10}   -> {usd(m.booked + m.correction)} "
               "with the fees as paid")
    price_parts = ", ".join(f"{a} {usd(v)}" for a, v in sorted(m.price.items(), key=lambda kv: kv[1]) if abs(v) >= 0.005)
    out.append(f"    price moves on the holdings         {usd(sum(m.price.values())):>10}   ({price_parts or 'none'})")
    names = {"withdraw": "withdrawal", "deposit": "deposit"}
    count = ", ".join(f"{n} {names.get(k, k)}{'s' if n != 1 else ''}"
                      for k, n in sorted(m.transfer_count.items())) or "none"
    out.append(f"    transfers                           {usd(-m.transfers):>10}   ({count}; fees "
               f"{usd(-sum(m.transfer_fees.values()))}, deposits' gas {usd(-m.gas.get('deposit', 0.0))})")
    out.append(f"    approvals' gas                      {usd(-m.operations_gas):>10}")
    out.append(f"    everything else, at constant prices {usd(m.other):>10}   (inventory bought and sold across the "
               "spread, rounding, money moved by hand)")
    for t in m.unknown_transfers:
        out.append(f"  UNCERTAIN TRANSFER {t.get('id')}: {t.get('kind')} {t.get('amount')} {t.get('currency')} -- "
                   f"{t.get('reason')}; look it up before anything else (live_status)")
    hours = m.hours or 1.0
    capital, deployed, idle = m.capital_hours / hours, m.deployed_hours / hours, m.idle_hours / hours
    out.append("")
    out.append("CAPITAL (the allocator's plans, weighted by time)")
    out.append(f"  capital ${capital:,.2f}; deployed ${deployed:,.2f} ({deployed / capital:.0%} of it: tokens, the USDT "
               f"floats, gas and KCS); idle in USDT ${idle:,.2f}" if capital else "  no capital recorded")
    days = hours / 24.0
    arbitrage_net = m.booked + m.correction - m.transfers - m.operations_gas
    out.append("")
    out.append(f"RETURN over {hours:.2f} h" + ("" if hours >= ANNUALISE_AFTER_H else
                                              f" (a year's rate only after {ANNUALISE_AFTER_H:.0f} h)"))
    for name, base in (("total", capital), ("deployed", deployed)):
        if not base:
            continue
        line = (f"  on {name + ' capital:':<18} {usd(m.change / base * 1000 / days)} per $1,000 a day all in, "
                f"{usd(arbitrage_net / base * 1000 / days)} from the arbitrage less transfers and gas "
                "(price moves left out)")
        if hours >= ANNUALISE_AFTER_H:
            line += (f"; a year: {m.change / base / days * 365:+.1%} all in, "
                     f"{arbitrage_net / base / days * 365:+.1%} from the arbitrage")
        out.append(line)
    if capital:
        out.append(f"  T-bills: {TBILL_APR:.1%} a year, {usd(capital * TBILL_APR * days / 365)} on "
                   f"${capital:,.2f} over the same {hours:.2f} h, against {usd(m.change)} made here")
    out.append("")
    out.append("PER ROUTE (net = as paid + price + its transfers; the shared row holds what no route owns)")
    out.append(f"  {'route':<44} {'cycles':>6} {'done':>5} {'exp':>4} {'booked':>9} {'as paid':>9} {'price':>9} "
               f"{'transfers':>9} {'net':>9}")
    for route, cycles, done, exp, booked, paid, price, fees, net in per_route(m):
        out.append(f"  {route[:44]:<44} {cycles:>6} {done:>5} {exp:>4} {usd(booked):>9} {usd(paid):>9} "
                   f"{usd(price):>9} {usd(fees):>9} {usd(net):>9}")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="multi_report", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("journals", nargs="*", help="journal files (default: every one in --dir)")
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--since", default="", help="only sessions started on or after this UTC day (YYYY-MM-DD)")
    a = ap.parse_args(argv)
    paths = [Path(p) for p in a.journals] or sorted(Path(a.dir).glob("*_MULTI_run.jsonl"))
    since = calendar.timegm(time.strptime(a.since, "%Y-%m-%d")) if a.since else 0.0
    sessions = []
    for path in paths:
        found = session_of(path, load(path))
        if found is not None and found.start >= since:
            sessions.append(found)
    if not sessions:
        print(f"no multi-route session in {', '.join(map(str, paths)) or a.dir}")
        return 1
    armed = [s for s in sessions if s.armed]
    dry = [s for s in sessions if not s.armed]
    print("=" * 112)
    print("MULTI-ROUTE REPORT")
    print("=" * 112)
    if armed:
        print("\n".join(lines(money_of(armed), armed, True)))
    if dry:
        if armed:
            print("\n" + "-" * 112)
        print("\n".join(lines(money_of(dry), dry, False)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
