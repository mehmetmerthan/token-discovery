"""The ranking's first evidence: the audit's replays of three recorded days.

``audit4/results`` (on disk, not in git) holds the REAL replay -- a websocket
bot deciding every second, swap first, one IOC at +/- 25 bps, the rest walked
through the book -- for every route recorded on 2026-09-27 (9 h), 09-28
(12 h) and 09-29 (6 h).  Each route's REAL trades become paper trades with
the source ``audit4:<day>``, and the recording's span becomes its watched
time, so a route the scanner has not yet seen trade still has evidence, and
the scanner's own trades take over as they accumulate (half-life 3 days).

Two differences from the scanner's paper trades, stated where they are used:
the replay landed swaps about 1 s after the decision (the live cycle took
2.14 s), and it sized trades up to $300 against $1,000 buckets.  Both make
a seeded figure kinder than a live one.

Solana routes come from the trigger test of 2026-09-29 (``audit4/solana``):
each trigger at a model edge of 30 bps or more, priced by the audit's own
analyser as the live design would execute it (swap first, landing quote
2 s later, then one IOC).  They are watched, not traded, in version 1.

The closability classes of each day (standing, venue_off, pool_off;
``audit4/analysis/closability.py``) are kept on the watched window, so a
route the audit found unclosable is off the list until the scanner's own
watching says otherwise.
"""

from __future__ import annotations

import importlib.util
import json
import logging
from pathlib import Path

from ..live.cycle import Direction
from .universe import route_id

logger = logging.getLogger(__name__)

AUDIT_DAYS: tuple[tuple[str, str], ...] = (
    ("audit4:2026-09-27", "audit4/results/b1_full_v4.json"),
    ("audit4:2026-09-28", "audit4/results/b2_full_v4.json"),
    ("audit4:2026-09-29", "audit4/results/test6h_full.json"),
)
SOLANA_SOURCE = "audit4:2026-09-29:solana"
SOLANA_TRIGGERS = "audit4/solana/test6h.jsonl"
SOLANA_ANALYSER = "audit4/solana/analyse.py"
SOLANA_COUNTS = "audit4/solana/test6h.counts.json"
STANDING_SHARE = 0.5
"""A Solana route whose rule fired half the window is a standing gap: the
counts give the firing time, not the longest run, so the share alone
decides (ANTFUN fired 80% of the window, in runs of 7 minutes on average)."""
SOLANA_GAS_USD = 0.02
"""The analyser's gas for a Solana swap, as its reported figures used."""
SOLANA_MIN_EDGE_BPS = 30.0
"""The audit counted triggers at a model edge of 30 bps or more."""
WATCHED_VENUES = ("kucoin", "mexc", "gate")
WATCHED_CHAINS = ("bsc", "solana")
UNCLOSABLE = ("standing", "venue_off", "pool_off")

DIRECTIONS = {"buy_cex": Direction.BUY_CEX_SELL_DEX, "buy_dex": Direction.BUY_DEX_SELL_CEX}


def audit_trade_rows(rid: str, source: str, trades: list) -> list[dict]:
    """The replay's REAL trades as paper-trade rows.

    A trade is ``[t, direction, qty, notional, decided, realised, reverted,
    unfilled tokens, still6, land_dt, edge_bps]`` (``replay4/run.py``)."""
    rows = []
    for item in trades or []:
        t, direction, qty, notional, decided, realised, reverted, unfilled = item[:8]
        price = notional / qty if qty else 0.0
        residual_usd = float(unfilled or 0.0) * price
        rows.append({
            "route_id": rid, "source": source, "t": float(t), "direction": DIRECTIONS.get(direction, direction),
            "notional": float(notional), "decided": float(decided), "delivered": float(realised), "robust": None,
            "reverted": bool(reverted), "exposed": residual_usd > 0.50, "residual_usd": residual_usd,
            "detail": {"still6": item[8] if len(item) > 8 else None, "land_dt": item[9] if len(item) > 9 else None,
                       "edge_bps": item[10] if len(item) > 10 else None, "seed": "audit4 REAL replay"},
        })
    return rows


def seed_spec(record: dict, rid: str, source: str) -> dict:
    """A watched route known only from the audit: what the replay knew of it."""
    venue = str(record.get("venue") or "")
    chain = str(record.get("chain") or "")
    if venue != "kucoin":
        reason = f"{venue.upper()} is watched, not traded, in version 1"
    elif chain != "bsc":
        reason = f"version 1 trades BSC; this pool is on {chain}"
    else:
        reason = "the pool is not in today's universe (below the TVL floor, or no longer listed)"
    strategy = record.get("strategy") or "two_point"
    return {
        "route_id": rid, "venue": venue, "symbol": record.get("symbol") or "", "base": record.get("token") or "",
        "chain": chain, "dex": record.get("dex") or "", "pool": str(record.get("pool") or "").lower(),
        "strategy": strategy, "bridge_symbol": "BNB-USDT" if strategy == "triangular" and chain == "bsc" else "",
        "base_address": str(record.get("base_address") or "").lower(), "fee_bps": record.get("dex_fee_chain_bps"),
        "cex_taker_fee": (record.get("cex_fee_bps") or 0.0) / 1e4 or None, "tradable": False,
        "tradable_reason": reason, "offlist": [], "seeded_from": source, "perp": None,
    }


def load_closability(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def import_audit(root: Path, known: dict[str, dict]) -> tuple[list[dict], list[dict], list[tuple]]:
    """(new watched specs, paper-trade rows, observation rows) from the replays.

    ``known`` is the store's routes; a recorded route whose id is already
    there (the scanner's universe) gets the trades, any other becomes a
    watched route of its own."""
    specs: dict[str, dict] = {}
    trades: list[dict] = []
    observations: list[tuple] = []
    for source, relative in AUDIT_DAYS:
        path = root / relative
        if not path.exists():
            logger.warning("seed %s missing: %s", source, path)
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        classes = load_closability(Path(str(path) + ".closability.json"))
        for audit_id, record in (data.get("routes") or {}).items():
            venue, chain = record.get("venue"), record.get("chain")
            if venue not in WATCHED_VENUES or chain not in WATCHED_CHAINS or not record.get("pool"):
                continue
            rid = route_id(venue, record.get("symbol") or "", chain, record["pool"])
            if rid not in known and rid not in specs:
                specs[rid] = seed_spec(record, rid, source)
            cell = (record.get("cells") or {}).get("REAL") or {}
            hours = float(cell.get("hours") or 0.0)
            first = float(record.get("first") or 0.0)
            if hours <= 0 or first <= 0:
                continue
            closability = classes.get(audit_id) or {}
            observations.append((rid, source, first, first + hours * 3600.0, hours * 3600.0, {
                "audit_id": audit_id, "classes": [c for c in closability.get("classes") or [] if c in UNCLOSABLE],
                "open_frac": closability.get("open_frac"), "longest_min": closability.get("longest_min"),
                "real_net": cell.get("net"), "real_trades": cell.get("trades"),
                "lat3_net": ((record.get("cells") or {}).get("lat_3") or {}).get("net"),
                "transfer_cost": cell.get("transfer_cost"),
            }))
            trades.extend(audit_trade_rows(rid, source, (record.get("trades") or {}).get("REAL") or []))
    return list(specs.values()), trades, observations


def _solana_pricer(root: Path):
    """The audit's own valuation of a trigger (``analyse.price``), or None."""
    path = root / SOLANA_ANALYSER
    if not path.exists():
        return None
    spec = importlib.util.spec_from_file_location("audit4_solana_analyse", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.price


def import_solana(root: Path, known: dict[str, dict]) -> tuple[list[dict], list[dict], list[tuple]]:
    """Solana routes from the trigger test, each trigger priced as the live
    design would execute it.  Pools are Jupiter's routing, so the route's
    pool is ``jupiter``."""
    path = root / SOLANA_TRIGGERS
    price = _solana_pricer(root)
    if not path.exists() or price is None:
        return [], [], []
    records = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    if not records:
        return [], [], []
    first = min(r["t"] for r in records if "t" in r)
    last = max(r["t"] for r in records if "t" in r)
    firing = solana_firing(root / SOLANA_COUNTS, last - first)
    specs: dict[str, dict] = {}
    trades: list[dict] = []
    routes: set[str] = set()
    share: dict[str, float] = {}
    for rec in records:
        venue, symbol = rec.get("venue"), rec.get("symbol")
        if venue not in WATCHED_VENUES or not symbol or "direction" not in rec:
            continue
        rid = route_id(venue, symbol, "solana", "jupiter")
        routes.add(rid)
        share[rid] = max(share.get(rid, 0.0), firing.get(rec.get("route"), 0.0))
        if rid not in known and rid not in specs:
            specs[rid] = {
                "route_id": rid, "venue": venue, "symbol": symbol, "base": symbol.replace("USDT", "").strip("-_"),
                "chain": "solana", "dex": "jupiter", "pool": "jupiter", "strategy": "two_point", "bridge_symbol": "",
                "base_address": rec.get("mint") or "", "cex_taker_fee": rec.get("taker"), "tradable": False,
                "tradable_reason": "Solana is watched, not traded, in version 1", "offlist": [],
                "seeded_from": SOLANA_SOURCE, "perp": None,
            }
        if (rec.get("edge_bps") or 0.0) < SOLANA_MIN_EDGE_BPS:
            continue
        try:
            valued = price(rec, SOLANA_GAS_USD)
        except (KeyError, TypeError, ValueError, IndexError):
            continue
        live = valued.get("live")
        if live is None:
            continue
        trades.append({
            "route_id": rid, "source": SOLANA_SOURCE, "t": float(rec["t"]),
            "direction": DIRECTIONS.get(rec["direction"], rec["direction"]), "notional": float(rec.get("notional") or 0),
            "decided": float(rec.get("model_profit") or 0.0), "delivered": float(live), "robust": None,
            "reverted": False, "exposed": False, "residual_usd": 0.0,
            "detail": {"edge_bps": rec.get("edge_bps"), "seed": "audit4 Solana trigger, live design"},
        })
    observations = [(rid, SOLANA_SOURCE, first, last, last - first,
                     {"classes": ["standing"] if share.get(rid, 0.0) >= STANDING_SHARE else [],
                      "firing_share": round(share.get(rid, 0.0), 3)}) for rid in sorted(routes)]
    return list(specs.values()), trades, observations


def solana_firing(path: Path, window_s: float) -> dict[str, float]:
    """Each trigger route's share of the window in which its rule fired
    (``trigger.py``'s per-route count of firing seconds)."""
    if not path.exists() or window_s <= 0:
        return {}
    try:
        counts = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return {key: float(value[0]) / window_s for key, value in (counts.get("firing") or {}).items()
            if isinstance(value, list) and value}


def seed(store, root: Path) -> dict:
    """Replace every audit seed in the store with a fresh import."""
    known = store.routes()
    specs, trades, observations = import_audit(root, known)
    sol_specs, sol_trades, sol_obs = import_solana(root, {**known, **{s["route_id"]: s for s in specs}})
    store.delete_source("audit4:")
    new_specs = specs + sol_specs
    if new_specs:
        store.upsert_routes([{**s, "updated_at": 0.0} for s in new_specs])
    store.add_paper_trades(trades + sol_trades)
    store.add_observations(observations + sol_obs)
    summary = {"routes_added": len(new_specs), "trades": len(trades) + len(sol_trades),
               "windows": len(observations) + len(sol_obs), "solana_trades": len(sol_trades)}
    store.set_meta("seed", summary)
    return summary
