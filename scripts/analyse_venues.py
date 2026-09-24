"""Turn a ``scan_venues`` recording into per-route answers.

For each (route, direction) the recording is replayed sample by sample.
A sample is **open** when the book-walked net edge at some size was
positive *and the DEX side was priced by something executable*, **closed**
when the route was observed and either did not pass the screen or walked
to a loss, and **unknown** when it could not be observed or priced:

* no ticker, no fresh pool, book not fetched, or confirmation pending;
* **feed only**: a pool the scanner cannot read (a Uniswap V4 pool id) is
  priced from DexScreener with the DEX fee assumed at 100 bps.  GOMINING's
  359 bps "gap" on four venues was its own 299.86 bps lpFee, read on chain;
  DRV's 201 bps was a 150 bps fee.  Every row of such a pool is unknown;
* **concentrated liquidity without a quote**: a V3/CL pool whose quoter did
  not answer is costed on constant product over half its TVL, which
  overstates in-range depth (Aerodrome CHECK: 16 bps at $300, 54 at
  $1,000, against a 7-9 bps edge).  Open rows so priced are unknown.

From that:

* ``open/obs``: samples open over samples observed.
* median and p90 net bps at $100, $300 and $1,000, over open samples.
* **episodes**: a new episode starts only when the previous sample was
  closed, and not even then if the order on offer is the one already
  booked.  With the top three level sizes recorded, that is the same top
  size at the same price or all three sizes unchanged.  Without them the
  price is the only identity: a re-opening at the previous episode's
  taking-side top price is the same order, whatever the VWAP deeper in the
  book did (KuCoin CARDS re-opened twice on bid 0.1736 with VWAPs
  0.172999951 and 0.172999592).  The exact-VWAP rule is kept as the upper
  bracket and printed beside it; the figures quoted are the lower.  One
  resting ask flickering open and closed as the pool wiggles is one order,
  $10 once, not $10 three times.  An unknown sample does not end an episode.
* **per-episode outliers**: an episode whose first row has this venue more
  than 150 bps from the other venues on the same contract (by symbol when
  no contract peer exists) is not counted in the route; it is listed on its
  own.  HTX 龙虾's bid sat 211 bps over KuCoin, MEXC and Gate for three
  minutes, $21,529 deep against a $3.3M pool: 80% of that route, while its
  median over open rows (127 bps) passed.  A route whose largest episode is
  such an episode goes to manual check.
* **moving market**: an episode whose first row has the CEX book mid more
  than 100 bps from the ticker mid read 8-10 s earlier opened on a CEX-led
  move the pool had not yet followed (Gate AURORA at sample 97: books 400
  to 600 bps under their tickers on three venues, the pool unmoved), the
  class the block-resolution work found taken inside the block by
  searchers.  Such episodes are counted and reported; a route whose
  largest episode is one is not clean.
* **taxes**: a tax is measured only when GoPlus returned both figures.  A
  GoPlus answer with neither is unchecked, not clean.  A row of a token
  taxed elsewhere in the recording that paid less than the largest tax
  measured for it (GoPlus rate limit, lookup cap, cache clear, or a dynamic
  tax measured at 2.99% on one row and 4.34% on another) is re-costed at
  that tax, and drops out if it no longer clears (LUCIC was open at $40
  untaxed, 4.5% taxed).
* **transfers**: the round trip empties one inventory bucket per
  ``--bucket-usd`` of notional, and each episode pays its share of the
  refill (notional taken / bucket size).  buy_cex_sell_dex refills the chain side
  with a token withdrawal plus one chain transaction to send the dollars
  back; buy_dex_sell_cex needs a USDT withdrawal, which no row records, plus
  one chain transaction for the token deposit.  The withdrawal fee is the
  venue's own published fee; where it publishes none (Gate, MEXC), the
  median fee other venues publish for the same token on the same chain,
  flagged ``transfer_cost_proxied`` (Gate PRO paid gas only on a $1.47 net
  that KuCoin's $1.66 fee turns negative).  Only a token no venue publishes
  a fee for is ``transfer_cost_unknown``, ranked after the priced routes.
  The missing USDT withdrawal is flagged ``usdt_withdrawal_uncharged``.  On
  14 of 20 routes with a published fee, the fee was larger than one trade's
  edge.
* a **conservative daily ceiling** = min(sum over episodes of the first
  sample's net USD at its best size, scaled to 24 h;  10% of the CEX
  market's 24h volume x the median best net bps), gross and net of
  transfers.  Time covered comes from the samples' own timestamps (a
  sample that overran counts what it took, capped at two intervals), and
  no daily figure is given below 60 observed samples: one $4.42 episode
  in three samples is not $2,121 a day.
* totals across routes take the largest episode among overlapping
  episodes that share a pool and direction (every venue listing GIGGLE's
  one PancakeSwap pool cannot each take the whole pool) or a CEX book, in
  each class and once across all classes.  Net of transfers, an episode
  pays its own notional's share of the refill and one whose share exceeds
  its edge is skipped, as a trader would: subtracting the 38 routes that
  lose after transfers put the "all legs charged" total at half of what
  its positive episodes are worth.  The sum with the losers is printed
  beside it.

Routes whose venue price disagrees with the other venues by more than
150 bps (the COQ pattern) or whose gap against the confirmed DEX price
exceeds 500 bps (a wrong asset or closed transfers, usually) go to a
**needs manual check** table and are never clean.  On an open row the
ticker-vs-feed gap is not the executable one: Gate NEON's feed said more
than 500 bps on two rows while Jupiter's quote never did, so the feed gap
is only reported (``feed_gap>500bps``).  A wide confirmed gap in one
direction sends both directions of the route to the check.  Other flags say what the figure
still rests on: identity not by chain+contract, transfer status unknown or
off, no executable quote, an assumed DEX fee, a fill capped by displayed
depth.  A 60-second scan cannot tell how long a gap lasts; the
block-resolution gate (value kept with the swap one block later) still
applies before any route is quoted.

    python -m scripts.analyse_venues out/venues_smoke.jsonl [--top 40] [--json out.json]
"""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from pathlib import Path

DAY = 86_400.0
VOLUME_SHARE = 0.10
SUSPICIOUS_GAP_BPS = 500.0
VENUE_OUTLIER_BPS = 150.0
MOVED_MARKET_BPS = 100.0
"""Book mid against ticker mid on an episode's first row.  The book is
fetched 8-10 s after the ticker; a thin book's quote flickers by tens of
bps in that time, a CEX-wide crash moves it by hundreds."""
TAX_ROUNDING = 0.0005
"""GoPlus rounds to 0.0001: 2.99% and 3.00% on the same token are one tax,
2.99% and 4.34% are not."""
MIN_SAMPLES_FOR_DAY = 60
"""Below about an hour of observed samples a daily figure is an
extrapolation of one or two episodes by a factor of several hundred."""
BUCKET_USD = 1_000.0
"""Inventory per bucket: the project's per-route capital was $1,000."""
EVM_CHAINS = frozenset({"bsc", "base", "ethereum", "arbitrum"})
EVM_POOL = re.compile(r"^0x[0-9a-fA-F]{40}$")
HALF_TVL_MODEL = "cpmm_on_half_tvl_approx"
DIRECTIONS = ("buy_cex_sell_dex", "buy_dex_sell_cex")
NOT_CLEAN = ("taxed_seen_elsewhere", "tax_weak", "tax_unchecked", "moving_market_top_episode")
"""Flag prefixes that keep a route out of the clean class."""
UNPRICED_TRANSFER = ("transfer_cost_unknown", "usdt_withdrawal_uncharged")


def load(path: Path) -> tuple[list[dict], list[dict], list[dict]]:
    universes, samples, routes = [], [], []
    with path.open(encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            kind = row.get("type")
            if kind == "universe":
                universes.append(row)
            elif kind == "sample":
                samples.append(row)
            elif kind == "route":
                routes.append(row)
    return universes, samples, routes


def percentile(values: list[float], q: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    position = (len(ordered) - 1) * q
    low = math.floor(position)
    high = math.ceil(position)
    return ordered[low] + (ordered[high] - ordered[low]) * (position - low)


# -- what a row says -------------------------------------------------------------


def unconfirmable_pool(chain: str, pool: str) -> bool:
    """A pool the scanner cannot read on chain: a Uniswap V4 pool id (32
    bytes, not an address) on an EVM chain.  Its price is the feed's and its
    fee the 100 bps assumption, whatever the row says."""
    return chain in EVM_CHAINS and bool(pool) and not EVM_POOL.match(pool)


def row_state(row: dict) -> tuple[str, str]:
    """``(state, reason)`` for one written row."""
    if row.get("pending_confirm") and not row.get("open"):
        return "unknown", "pending_confirm"
    if row.get("open"):
        source = str(row.get("dex_price_source") or "feed").split("@")[0]
        if source == "feed":
            return "unknown", "feed_only"
        confirm = row.get("confirm") if isinstance(row.get("confirm"), dict) else {}
        if row.get("impact_model") == HALF_TVL_MODEL or (
                confirm.get("kind") == "v3" and "quote_scale" not in confirm):
            return "unknown", "cl_no_exec_quote"
        return "open", ""
    if unconfirmable_pool(row.get("chain", ""), row.get("pool", "")):
        return "unknown", "feed_only"
    return "closed", ""


def states_by_sample(
    universes: list[dict], samples: list[dict], routes: list[dict]
) -> dict[tuple[str, str], list[tuple[int, str, dict | None]]]:
    """Per (route, direction): ``[(sample, 'open'|'closed'|'unknown', row)]``."""
    members: dict[int, set[str]] = {
        u["version"]: {r["route_id"] for r in u.get("routes") or []} for u in universes
    }
    feed_only_routes = {
        r["route_id"] for u in universes for r in u.get("routes") or []
        if r.get("pool_key") and unconfirmable_pool(*(r["pool_key"].split(":", 1) + [""])[:2])
    }
    rows_by_key: dict[tuple[int, str, str], dict] = {
        (r["sample"], r["route_id"], r["direction"]): r for r in routes
    }
    out: dict[tuple[str, str], list[tuple[int, str, dict | None]]] = defaultdict(list)
    for sample in sorted(samples, key=lambda s: s["sample"]):
        seq = sample["sample"]
        universe = members.get(sample.get("universe"), set())
        unobserved = set(sample.get("unobserved") or [])
        unchecked = set(sample.get("unchecked") or [])
        for route_id in universe:
            for direction in DIRECTIONS:
                row = rows_by_key.get((seq, route_id, direction))
                if row is not None:
                    state = row_state(row)[0]
                elif (route_id in feed_only_routes or route_id in unobserved
                      or f"{route_id}|{direction}" in unchecked):
                    # Screened out at the assumed 100 bps fee says nothing
                    # about a V4 pool whose real fee may be 30.
                    state = "unknown"
                else:
                    state = "closed"
                out[(route_id, direction)].append((seq, state, row))
    return out


def sample_durations(samples: list[dict], interval: float) -> dict[int, float]:
    """Seconds each sample stands for: the gap since the previous sample's
    timestamp, capped at two intervals (a restart or a stall is not time
    observed); the first sample stands for one interval."""
    stamps = sorted((s["sample"], float(s["ts"])) for s in samples if s.get("ts") is not None)
    out: dict[int, float] = {}
    previous = None
    for seq, ts in stamps:
        out[seq] = interval if previous is None else min(max(0.0, ts - previous), 2.0 * interval)
        previous = ts
    return out


# -- taxes -----------------------------------------------------------------------


def measured_tax(row: dict) -> tuple[float, float] | None:
    """(buy, sell) when GoPlus simulated both; anything else is not a
    measurement (a None/None GoPlus answer, a getter probe, no lookup)."""
    if row.get("tax_source") == "goplus" and row.get("tax_buy") is not None and row.get("tax_sell") is not None:
        return float(row["tax_buy"]), float(row["tax_sell"])
    return None


def token_taxes(routes: list[dict]) -> dict[tuple[str, str], tuple[float, float] | None]:
    """Largest measured (buy, sell) tax per (chain, token) anywhere in the
    recording; ``None`` for a token whose tax getter answered but whose tax
    was never simulated (a tax exists and cannot be priced)."""
    out: dict[tuple[str, str], tuple[float, float] | None] = {}
    for row in routes:
        key = (row.get("chain", ""), row.get("token", ""))
        measured = measured_tax(row)
        if measured is not None:
            previous = out.get(key)
            out[key] = measured if previous is None else (max(previous[0], measured[0]),
                                                          max(previous[1], measured[1]))
        elif str(row.get("blocked") or "").startswith("tax_getter") and key not in out:
            out[key] = None
    return out


def _dex_side_tax(direction: str, tax: tuple[float | None, float | None]) -> float:
    """The DEX leg sells the token in buy_cex_sell_dex and buys it otherwise."""
    value = tax[1] if direction == "buy_cex_sell_dex" else tax[0]
    return float(value or 0.0)


def recost_rows(
    routes: list[dict], taxes: dict[tuple[str, str], tuple[float, float] | None]
) -> tuple[list[dict], Counter]:
    """Charge the token's largest measured tax to open rows that paid less.

    That is a row with no measurement, and also a row measured at a lower
    tax than elsewhere in the recording (a dynamic tax: 0xe9bc...7777 on BSC
    sold at 2.99% on one row and 4.34% on another).  Each size's net loses
    the extra tax on what the taxed leg carried before any tax (spent + net
    + gas is what it received after the row's own tax, so divide that back
    out); the best size is re-chosen and the row closes if nothing clears.
    A token whose getter answered with no simulated figure cannot be priced
    at all, so its unmeasured open rows are dropped.
    """
    counts: Counter = Counter()
    out: list[dict] = []
    for row in routes:
        key = (row.get("chain", ""), row.get("token", ""))
        if not row.get("open") or key not in taxes:
            out.append(row)
            continue
        tax = taxes[key]
        if tax is None:  # no row of this token was ever measured
            out.append(dict(row, open=False, tax_recost="unpriceable_getter"))
            counts["dropped_unpriceable"] += 1
            continue
        direction = row.get("direction", "")
        own = _dex_side_tax(direction, (row.get("tax_buy"), row.get("tax_sell")))
        extra = _dex_side_tax(direction, tax) - own
        if extra <= (TAX_ROUNDING if measured_tax(row) is not None else 0.0):
            out.append(row)
            continue
        gas = float(row.get("gas_usd") or 0.0)
        sizes: dict[str, dict | None] = {}
        for key_size, result in (row.get("sizes") or {}).items():
            if not result:
                sizes[key_size] = result
                continue
            filled = float(result.get("filled_usd") or result.get("size_usd") or float(key_size))
            received = max(0.0, filled + result["net_usd"] + gas) / max(1e-9, 1.0 - own)
            net = result["net_usd"] - extra * received
            sizes[key_size] = dict(result, net_usd=round(net, 4),
                                   net_bps=round(net / filled * 10_000.0, 2) if filled > 0 else result.get("net_bps"))
        best_key, best = None, None
        for key_size, result in sizes.items():
            if result is None or result.get("extrapolated"):
                continue
            if best is None or result["net_usd"] > best["net_usd"]:
                best_key, best = key_size, result
        still_open = best is not None and best["net_usd"] > 0
        out.append(dict(row, sizes=sizes, best_size=best_key,
                        best_net_usd=best["net_usd"] if best else None,
                        best_net_bps=best["net_bps"] if best else None,
                        open=still_open, tax_recost=round(extra, 6)))
        counts["recosted"] += 1
        counts["recosted_dynamic"] += 1 if measured_tax(row) is not None else 0
        counts["recost_closed"] += 0 if still_open else 1
    return out, counts


def published_fees(routes: list[dict]) -> dict[tuple[str, str], float]:
    """Median published withdrawal fee in dollars per (chain, token), over
    every venue that publishes one.  Gate and MEXC publish none; the same
    token's withdrawal elsewhere is the nearest measured figure, where
    charging gas alone made Gate CPOOL rank above Bitget and KuCoin CPOOL on
    the same pool only because their $0.79 and $1.34 were charged."""
    fees: dict[tuple[str, str], list[float]] = defaultdict(list)
    for row in routes:
        if row.get("withdraw_fee_usd") is not None:
            fees[(row.get("chain", ""), row.get("token", ""))].append(float(row["withdraw_fee_usd"]))
    return {key: statistics.median(values) for key, values in fees.items()}


# -- episodes --------------------------------------------------------------------


def _taking_side(direction: str) -> str:
    return "book_ask" if direction == "buy_cex_sell_dex" else "book_bid"


def _vwap(row: dict, size: str | None) -> float | None:
    result = (row.get("sizes") or {}).get(size or "")
    return result.get("cex_vwap") if isinstance(result, dict) else None


def same_resting_order(previous: dict, row: dict, direction: str, exact_vwap: bool = False) -> bool:
    """Is ``row`` offering the order that ``previous`` (an episode's first
    sample) already booked?

    With the top three level sizes recorded (scans after 2026-09-24): the
    same top size, at the same price or with all three sizes unchanged (an
    order that moved is still the same order).  Without them: the same top
    price on the taking side, which is the lower bracket; ``exact_vwap``
    also asks for the same VWAP at the previous start's best size, which any
    change deeper in the book breaks, and gives the upper bracket.
    """
    side = _taking_side(direction)
    top_a, top_b = previous.get(side), row.get(side)
    if top_a is None or top_b is None:
        return False
    levels_a, levels_b = previous.get("taking_levels"), row.get("taking_levels")
    if levels_a and levels_b:
        sizes_a, sizes_b = [lvl[1] for lvl in levels_a], [lvl[1] for lvl in levels_b]
        return sizes_a[0] == sizes_b[0] and (top_a == top_b or sizes_a == sizes_b)
    if not exact_vwap:
        return top_a == top_b
    size = previous.get("best_size")
    vwap_a, vwap_b = _vwap(previous, size), _vwap(row, size)
    return (top_a == top_b and vwap_a is not None and vwap_b is not None
            and math.isclose(vwap_a, vwap_b, rel_tol=1e-12, abs_tol=0.0))


def episodes(series: list[tuple[int, str, dict | None]], direction: str | None = None,
             exact_vwap: bool = False) -> list[list[dict]]:
    """Group open samples into episodes; only a closed sample ends one, and
    with ``direction`` given, a re-opening on the order already booked
    continues the previous episode."""
    found: list[list[dict]] = []
    current: list[dict] | None = None
    for _, state, row in series:
        if state == "open":
            if current is None:
                if direction and found and row and same_resting_order(found[-1][0], row, direction, exact_vwap):
                    current = found[-1]
                else:
                    current = []
                    found.append(current)
            current.append(row or {})
        elif state == "closed":
            current = None
    return found


# -- per route -------------------------------------------------------------------


@dataclass
class RouteResult:
    route_id: str
    direction: str
    venue: str = ""
    symbol: str = ""
    chain: str = ""
    pool: str = ""
    identity: str = ""
    transfers: str = ""
    observed: int = 0
    covered_s: float = 0.0
    open: int = 0
    episodes: int = 0
    episode_usd: float = 0.0
    episode_spans: list = field(default_factory=list)
    episodes_exact_vwap: int = 0
    episode_usd_exact_vwap: float = 0.0
    episode_spans_exact_vwap: list = field(default_factory=list)
    outlier_episodes: list = field(default_factory=list)
    outlier_episode_usd: float = 0.0
    moving_episode_usd: float = 0.0
    top_episode_share: float | None = None
    filled_usd: float = 0.0
    transfer_per_refill_usd: float = 0.0
    transfer_per_dollar: float = 0.0
    refills: float = 0.0
    transfer_usd: float = 0.0
    episode_net_usd: float = 0.0
    median_bps: dict = field(default_factory=dict)
    p90_bps: dict = field(default_factory=dict)
    median_best_bps: float | None = None
    median_depth_usd: float | None = None
    vol24h_usd: float = 0.0
    taker_fee_bps: float | None = None
    dex_fee: str = ""
    ceiling_by_episodes: float = 0.0
    ceiling_by_volume: float = 0.0
    net_by_episodes: float = 0.0
    net_by_volume: float = 0.0
    daily_ceiling: float | None = None
    daily_net: float | None = None
    flags: list = field(default_factory=list)
    klass: str = ""


def _first_filled(row: dict) -> float:
    result = (row.get("sizes") or {}).get(row.get("best_size") or "")
    if isinstance(result, dict):
        return float(result.get("filled_usd") or result.get("size_usd") or 0.0)
    try:
        return float(row.get("best_size") or 0.0)
    except ValueError:
        return 0.0


def _book_gap(row: dict) -> float:
    """The book gap against the confirmed price; a row written before it
    was recorded falls back to the ticker gap."""
    value = row.get("raw_gap_bps_book")
    return float(row.get("raw_gap_bps") or 0.0) if value is None else float(value)


def _value(row: dict) -> float:
    return max(0.0, row.get("best_net_usd") or 0.0)


def venue_outlier_bps(row: dict) -> float | None:
    """This venue's ticker mid against the other venues on the same contract,
    or on the same symbol when no contract peer exists."""
    value = row.get("cex_vs_other_venues_bps")
    return row.get("cex_vs_same_symbol_bps") if value is None else value


def market_moved_bps(row: dict) -> float | None:
    """The CEX book mid against the ticker mid read before it, in bps."""
    try:
        ticker = 0.5 * (float(row["cex_bid"]) + float(row["cex_ask"]))
        book = 0.5 * (float(row["book_bid"]) + float(row["book_ask"]))
    except (KeyError, TypeError, ValueError):
        return None
    return (book / ticker - 1.0) * 10_000.0 if ticker > 0 else None


def _is_outlier_episode(group: list[dict]) -> bool:
    value = venue_outlier_bps(group[0])
    return value is not None and abs(value) > VENUE_OUTLIER_BPS


def _is_moving_episode(group: list[dict]) -> bool:
    value = market_moved_bps(group[0])
    return value is not None and abs(value) > MOVED_MARKET_BPS


def _span(group: list[dict]) -> list:
    return [group[0].get("sample"), group[-1].get("sample"), _value(group[0]), _first_filled(group[0])]


def analyse_route(
    key: tuple[str, str], series: list[tuple[int, str, dict | None]], interval: float,
    taxes_seen: dict[tuple[str, str], tuple[float, float] | None] | None = None,
    durations: dict[int, float] | None = None, bucket_usd: float = BUCKET_USD,
    fees_seen: dict[tuple[str, str], float] | None = None,
) -> RouteResult:
    route_id, direction = key
    result = RouteResult(route_id, direction)
    observed = [s for s in series if s[1] != "unknown"]
    open_rows = [row for _, state, row in series if state == "open" and row]
    any_rows = [row for _, _, row in series if row]
    if taxes_seen is None:
        taxes_seen = token_taxes(any_rows)
    result.observed = len(observed)
    result.open = len(open_rows)
    gas = 0.0
    if any_rows:
        last = any_rows[-1]
        result.venue, result.symbol, result.chain = last["venue"], last["symbol"], last["chain"]
        result.pool = f"{last['chain']}:{last.get('pool', '')}"
        result.identity, result.transfers = last["identity"], last["transfers"]
        result.vol24h_usd = statistics.median(r.get("vol24h_usd") or 0.0 for r in any_rows)
        result.taker_fee_bps = last.get("taker_fee_bps")
        result.dex_fee = f"{last.get('dex_fee_bps')}bp/{last.get('dex_fee_source')}"
        gas = statistics.median(float(r.get("gas_usd") or 0.0) for r in any_rows)
    else:
        venue, symbol, chain = (route_id.split(":") + ["", "", ""])[:3]
        result.venue, result.symbol, result.chain = venue, symbol, chain
    # An episode opened while this venue stood apart from the others is the
    # COQ pattern whatever the route's median says; it is listed, not counted.
    groups = episodes(series, direction)
    kept = [g for g in groups if not _is_outlier_episode(g)]
    result.outlier_episodes = [[g[0].get("sample"), _value(g[0]), venue_outlier_bps(g[0])]
                               for g in groups if _is_outlier_episode(g)]
    result.outlier_episode_usd = sum(item[1] for item in result.outlier_episodes)
    result.episodes = len(kept)
    result.episode_usd = sum(_value(g[0]) for g in kept)
    result.episode_spans = [_span(g) for g in kept]
    result.filled_usd = sum(_first_filled(g[0]) for g in kept)
    result.moving_episode_usd = sum(_value(g[0]) for g in kept if _is_moving_episode(g))
    if result.episode_usd > 0:
        result.top_episode_share = max(_value(g[0]) for g in kept) / result.episode_usd
    largest = max(groups, key=lambda g: _value(g[0])) if groups else None
    exact = [g for g in episodes(series, direction, exact_vwap=True) if not _is_outlier_episode(g)]
    result.episodes_exact_vwap = len(exact)
    result.episode_usd_exact_vwap = sum(_value(g[0]) for g in exact)
    result.episode_spans_exact_vwap = [_span(g) for g in exact]

    sizes = sorted({k for r in open_rows for k in (r.get("sizes") or {})}, key=float)
    for size in sizes:
        values = [r["sizes"][size]["net_bps"] for r in open_rows
                  if (r.get("sizes") or {}).get(size) and not r["sizes"][size].get("extrapolated")]
        result.median_bps[size] = round(statistics.median(values), 1) if values else None
        p90 = percentile(values, 0.9)
        result.p90_bps[size] = round(p90, 1) if p90 is not None else None
    best = [r["best_net_bps"] for r in open_rows if r.get("best_net_bps") is not None]
    result.median_best_bps = statistics.median(best) if best else None
    depth = [r.get("cex_depth_usd_within_gap") or 0.0 for r in open_rows]
    result.median_depth_usd = statistics.median(depth) if depth else None

    flags = []
    # Transfers: one bucket refill per ``bucket_usd`` of notional.
    fees = [float(r["withdraw_fee_usd"]) for r in any_rows if r.get("withdraw_fee_usd") is not None]
    if direction == "buy_cex_sell_dex":
        fee = statistics.median(fees) if fees else None
        if fee is None and any_rows:
            fee = (fees_seen or {}).get((any_rows[-1].get("chain", ""), any_rows[-1].get("token", "")))
            if open_rows and fee is not None:
                flags.append("transfer_cost_proxied")
        result.transfer_per_refill_usd = (fee or 0.0) + gas
        if open_rows and fee is None:
            flags.append("transfer_cost_unknown")
    else:
        result.transfer_per_refill_usd = gas
        if open_rows:
            flags.append("usdt_withdrawal_uncharged")
    # Amortised, not rounded up: a route that took $100 in the recording
    # pays a tenth of the refill its $1,000 bucket will need, not all of it.
    result.refills = result.filled_usd / bucket_usd
    result.transfer_usd = result.refills * result.transfer_per_refill_usd
    result.episode_net_usd = result.episode_usd - result.transfer_usd
    per_dollar = result.transfer_per_dollar = result.transfer_per_refill_usd / bucket_usd

    covered = sum((durations or {}).get(seq, interval) for seq, _, _ in observed) or interval
    result.covered_s = covered
    result.ceiling_by_episodes = result.episode_usd * DAY / covered
    result.net_by_episodes = result.ceiling_by_episodes - result.filled_usd * DAY / covered * per_dollar
    edge = max(0.0, result.median_best_bps or 0.0) / 10_000.0
    notional = VOLUME_SHARE * result.vol24h_usd
    result.ceiling_by_volume = notional * edge
    result.net_by_volume = notional * (edge - per_dollar) if edge > 0 else 0.0
    if result.observed >= MIN_SAMPLES_FOR_DAY:
        result.daily_ceiling = min(result.ceiling_by_episodes, result.ceiling_by_volume)
        result.daily_net = min(result.net_by_episodes, result.net_by_volume)

    if result.identity and result.identity != "contract":
        flags.append(f"identity={result.identity}")
    if result.transfers and result.transfers != "on":
        flags.append(f"transfers={result.transfers}")
    if open_rows:
        sources = Counter(str(r.get("dex_price_source") or "feed").split("@")[0] for r in open_rows)
        if not any(s in ("chain_quote", "jupiter") for s in sources):
            flags.append("no_exec_quote")
        tax_key = (open_rows[-1].get("chain", ""), open_rows[-1].get("token", ""))
        measured = taxes_seen.get(tax_key)
        if measured is not None:
            side = _dex_side_tax(direction, measured)
            if max(measured) > 0:
                flags.append(f"taxed={max(measured):.2%}")
            if any(r.get("tax_recost") for r in open_rows):
                flags.append("tax_recosted")
            if side > 0 and any(measured_tax(r) is None and not r.get("tax_recost") for r in open_rows):
                # Open while its tax was not known and never re-costed: the
                # row's net did not pay the tax found for the token elsewhere.
                flags.append("taxed_seen_elsewhere")
        elif any(r.get("tax_source") == "getters_none" for r in open_rows):
            flags.append("tax_weak")
        else:
            flags.append("tax_unchecked")
        # This venue alone disagrees with the others listing the same token:
        # the COQ pattern, a gap that exists because transfers on this venue
        # are closed or slow, or (by symbol) a different asset.
        outliers = [r["cex_vs_other_venues_bps"] for r in open_rows
                    if r.get("cex_vs_other_venues_bps") is not None]
        by_symbol = [r["cex_vs_same_symbol_bps"] for r in open_rows
                     if r.get("cex_vs_same_symbol_bps") is not None]
        if outliers and abs(statistics.median(outliers)) > VENUE_OUTLIER_BPS:
            flags.append(f"venue_outlier={statistics.median(outliers):+.0f}bps")
        elif not outliers and by_symbol and abs(statistics.median(by_symbol)) > VENUE_OUTLIER_BPS:
            flags.append(f"venue_outlier_by_symbol={statistics.median(by_symbol):+.0f}bps")
        if not outliers and not by_symbol:
            flags.append("single_venue")
        if largest is not None and _is_outlier_episode(largest):
            flags.append(f"venue_outlier_top_episode={venue_outlier_bps(largest[0]):+.0f}bps")
        elif result.outlier_episodes:
            flags.append(f"outlier_episodes={len(result.outlier_episodes)}/{fmt_usd(result.outlier_episode_usd)}")
        if largest is not None and not _is_outlier_episode(largest) and _is_moving_episode(largest):
            flags.append(f"moving_market_top_episode={market_moved_bps(largest[0]):+.0f}bps")
        elif result.moving_episode_usd > 0:
            flags.append(f"moving_market_episodes={fmt_usd(result.moving_episode_usd)}")
        if any(r.get("dex_fee_source") == "assumed" for r in open_rows):
            flags.append("dex_fee_assumed")
        if any((r.get("sizes") or {}).get(r.get("best_size") or "", {}) and
               r["sizes"][r["best_size"]].get("capped") for r in open_rows):
            flags.append("depth_capped")
        # The ticker gap is taken against the feed; the book gap against the
        # confirmed DEX price, which is the executable one on an open row.
        # ALEO's feed said 77 bps while the chain said 782; Gate NEON's feed
        # passed 500 on two rows while Jupiter never did.
        if any(_book_gap(r) > SUSPICIOUS_GAP_BPS for r in open_rows):
            flags.append("gap>500bps")
        elif any((r.get("raw_gap_bps") or 0) > SUSPICIOUS_GAP_BPS for r in open_rows):
            flags.append("feed_gap>500bps")
        feed_gaps = [abs(r["confirm"].get("feed_vs_chain_bps", 0)) for r in open_rows
                     if isinstance(r.get("confirm"), dict) and "feed_vs_chain_bps" in r["confirm"]]
        if feed_gaps and max(feed_gaps) > 50:
            flags.append(f"feed_lag_max={max(feed_gaps):.0f}bps")
        if len(open_rows) <= 1:
            flags.append("single_sample")
    result.flags = flags
    result.klass = classify(result)
    return result


def needs_manual_check(result: RouteResult) -> bool:
    return any(f.startswith(("venue_outlier", "gap>500bps")) for f in result.flags)


def share_route_wide_gap(results: list[RouteResult]) -> None:
    """A gap too wide to believe says the asset or its transfers are wrong
    on this venue, which holds in both directions.  Gate ALEO on BSC read
    782 bps against the chain buying on Gate and 407 selling there, a
    single-venue token that rose 70% in the recording; the second direction
    is no cleaner for having stayed under 500."""
    wide = {r.route_id for r in results if "gap>500bps" in r.flags}
    for r in results:
        if r.route_id in wide and "gap>500bps" not in r.flags:
            r.flags.append("gap>500bps_other_direction")
            r.klass = classify(r)


def classify(result: RouteResult) -> str:
    """``manual`` (outlier venue or a gap too wide to be believed), ``clean``
    (contract identity, transfers on, tax measured, largest episode not on a
    moving market) or ``flagged``."""
    if needs_manual_check(result):
        return "manual"
    if (result.identity == "contract" and result.transfers == "on"
            and not any(f.startswith(NOT_CLEAN) for f in result.flags)):
        return "clean"
    return "flagged"


def dedup_episode_total(results: list[RouteResult], net: bool = False, exact_vwap: bool = False) -> float:
    """Sum of episode dollars, counting overlapping episodes that share a
    pool and direction, or a CEX book and direction, once at the largest.

    With ``net``, each episode pays its own notional's share of the refill
    and counts at zero when that share exceeds its edge: a trader skips the
    trade.  With ``exact_vwap``, the episodes are the upper bracket's.
    """
    nodes: list[tuple[int, int, float, tuple, tuple]] = []
    for r in results:
        spans = r.episode_spans_exact_vwap if exact_vwap else r.episode_spans
        for start, end, value, *rest in spans:
            if net:
                filled = rest[0] if rest else 0.0
                value = max(0.0, value - filled * r.transfer_per_dollar)
            nodes.append((int(start or 0), int(end or start or 0), value,
                          (r.pool, r.direction), (r.venue, r.symbol, r.direction)))
    parent = list(range(len(nodes)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for index in (3, 4):
        groups: dict[tuple, list[int]] = defaultdict(list)
        for i, node in enumerate(nodes):
            groups[node[index]].append(i)
        for members in groups.values():
            members.sort(key=lambda i: nodes[i][0])
            anchor, reach = None, -1
            for i in members:
                if anchor is not None and nodes[i][0] <= reach:
                    parent[find(i)] = find(anchor)
                    reach = max(reach, nodes[i][1])
                else:
                    anchor, reach = i, nodes[i][1]
    best: dict[int, float] = {}
    for i, node in enumerate(nodes):
        root = find(i)
        best[root] = max(best.get(root, 0.0), node[2])
    return sum(best.values())


def interval_of(universes: list[dict], samples: list[dict]) -> float:
    for universe in universes:
        value = (universe.get("args") or {}).get("interval")
        if value:
            return float(value)
    stamps = sorted(s["ts"] for s in samples if "ts" in s)
    if len(stamps) > 1:
        return statistics.median(b - a for a, b in zip(stamps, stamps[1:]))
    return 60.0


def fmt_usd(value: float | None) -> str:
    return "-" if value is None else f"${value:,.2f}"


def fmt_bps(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}"


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("path")
    parser.add_argument("--top", type=int, default=40)
    parser.add_argument("--json", help="write the per-route results here")
    parser.add_argument("--bucket-usd", type=float, default=BUCKET_USD,
                        help="inventory per bucket; one transfer refill per this much notional")
    parser.add_argument("--include-flagged", action="store_true",
                        help="rank inferred/unknown-transfer routes with the rest (default: separate)")
    args = parser.parse_args(argv)
    if hasattr(sys.stdout, "reconfigure"):
        # Venue symbols are not all ASCII (USD₮0); CMD's code page is.
        sys.stdout.reconfigure(errors="replace")

    universes, samples, raw_routes = load(Path(args.path))
    if not universes or not samples:
        print("no universe or sample rows; nothing to analyse")
        return
    interval = interval_of(universes, samples)
    durations = sample_durations(samples, interval)
    stamps = sorted(float(s["ts"]) for s in samples if s.get("ts") is not None)
    last = universes[-1]
    span_h = (stamps[-1] - stamps[0]) / 3600.0 if len(stamps) > 1 else 0.0
    print(f"recording {args.path}: {len(samples)} samples over {span_h:.1f} h at {interval:.0f} s nominal "
          f"(time base from sample timestamps: {sum(durations.values()) / 3600.0:.1f} h), "
          f"{len(raw_routes)} route rows, universe versions {[u['version'] for u in universes]}")
    print(f"markets per venue: {last.get('markets')}")
    venue_errors = {k: v for u in universes for k, v in (u.get('venue_errors') or {}).items()}
    if venue_errors:
        print(f"venue reference errors: {venue_errors}")
    sample_errors = [s for s in samples if s.get("error")]
    if sample_errors:
        print(f"samples that failed outright: {len(sample_errors)}")
    ticker_errors = Counter(v for s in samples for v, status in (s.get("venues") or {}).items()
                            if str(status).startswith("error"))
    if ticker_errors:
        print(f"ticker failures by venue (samples): {dict(ticker_errors)}")
    gas = last.get("gas") or {}
    print("gas per swap: " + ", ".join(f"{c} ${g.get('swap_usd', 0):.4f} ({g.get('source')})" for c, g in gas.items()))
    routes_by_venue = Counter(r["venue"] for r in last.get("routes") or [])
    print(f"routes per venue: {dict(routes_by_venue)}")
    rej = Counter(last.get("rejections") or {})
    print("largest rejection reasons: " + ", ".join(f"{k} {v}" for k, v in rej.most_common(12)))
    unchecked = sum(len(s.get("unchecked") or []) for s in samples)
    print(f"screen-passing routes whose book was not fetched (cap/error): {unchecked}")

    taxes = token_taxes(raw_routes)
    routes, recost = recost_rows(raw_routes, taxes)
    print(f"open rows that paid less than the token's largest measured tax, re-costed at it: "
          f"{recost['recosted']} (of them measured at a lower tax: {recost['recosted_dynamic']}; "
          f"no longer open: {recost['recost_closed']}); dropped, tax getter unpriced: "
          f"{recost['dropped_unpriceable']}")
    reasons = Counter(row_state(r)[1] for r in routes if row_state(r)[0] == "unknown")
    print(f"rows counted unknown: pending confirmation {reasons['pending_confirm']}, "
          f"feed only (unconfirmable pool) {reasons['feed_only']}, "
          f"CL pool without an executable quote {reasons['cl_no_exec_quote']}")
    sources = Counter(str(r.get("dex_price_source") or "feed").split("@")[0]
                      for r in routes if row_state(r)[0] == "open")
    print(f"open rows by DEX price source: {dict(sources)}")
    print(f"transfers: one refill per {fmt_usd(args.bucket_usd)} of notional; day$ only from "
          f"{MIN_SAMPLES_FOR_DAY} observed samples")
    print()

    series = states_by_sample(universes, samples, routes)
    fees = published_fees(raw_routes)
    results = [analyse_route(key, value, interval, taxes, durations, args.bucket_usd, fees)
               for key, value in series.items()]
    results = [r for r in results if r.open > 0]
    share_route_wide_gap(results)
    clean = [r for r in results if r.klass == "clean"]
    manual = [r for r in results if r.klass == "manual"]
    flagged = [r for r in results if r.klass == "flagged"]

    header = (f"{'#':>4} {'venue':7} {'symbol':14} {'chain':8} {'dir':8} {'open/obs':>8} {'ep':>3} "
              f"{'med@100':>7} {'med@300':>7} {'med@1k':>7} {'p90best':>7} {'depth$':>8} "
              f"{'fee':>4} {'dexfee':>18} {'ep$':>8} {'top%':>4} {'xfer$':>7} {'net$':>8} {'day$':>8} "
              f"{'daynet$':>8}  flags")

    def rank(r: RouteResult) -> tuple:
        # A route whose withdrawal no venue prices is ranked after every
        # priced one: its net is the chain leg alone.
        return ("transfer_cost_unknown" in r.flags, r.daily_net is None, -(r.daily_net or 0.0),
                -r.episode_net_usd)

    printed: dict[tuple[str, str], str] = {}

    def table(title: str, items: list[RouteResult], tag: str) -> None:
        print(title)
        if not items:
            print("  (none)")
            print()
            return
        print(header)
        for n, r in enumerate(sorted(items, key=rank)[: args.top], 1):
            label = f"{tag}{n}"
            p90s = [v for v in r.p90_bps.values() if v is not None]
            shared = printed.get((r.pool, r.direction))
            flags = r.flags + ([f"same_pool_as_{shared}"] if shared else [])
            printed.setdefault((r.pool, r.direction), label)
            top = f"{r.top_episode_share:.0%}" if r.top_episode_share is not None else "-"
            print(f"{label:>4} {r.venue:7} {r.symbol[:14]:14} {r.chain[:8]:8} {r.direction[:8]:8} "
                  f"{r.open:>3}/{r.observed:<4} {r.episodes:>3} "
                  f"{fmt_bps(r.median_bps.get('100')):>7} {fmt_bps(r.median_bps.get('300')):>7} "
                  f"{fmt_bps(r.median_bps.get('1000')):>7} {fmt_bps(max(p90s) if p90s else None):>7} "
                  f"{fmt_usd(r.median_depth_usd):>8} {fmt_bps(r.taker_fee_bps):>4} {r.dex_fee[:18]:>18} "
                  f"{fmt_usd(r.episode_usd):>8} {top:>4} {fmt_usd(r.transfer_usd):>7} "
                  f"{fmt_usd(r.episode_net_usd):>8} {fmt_usd(r.daily_ceiling):>8} {fmt_usd(r.daily_net):>8}  "
                  f"{','.join(flags)}")
        print()

    print("top% is the route's largest episode as a share of its ep$; same_pool_as_X marks a route "
          "trading the pool and direction of an earlier row X, the same lag counted again.")
    print()
    if args.include_flagged:
        table("ALL OPEN ROUTES (ranked by daily ceiling net of transfers)", results, "A")
    else:
        table("CLEAN: identity by contract, transfers on, tax simulated, no venue outlier, largest "
              "episode not on a moving CEX book (ranked by daily ceiling net of transfers; routes "
              "whose withdrawal no venue prices come last)", clean, "C")
        table("NEEDS MANUAL CHECK: this venue's price is an outlier against the others (over the "
              "route or in its largest episode), or a gap above 500 bps against the confirmed DEX "
              "price (a wrong asset or closed transfers until shown otherwise)", manual, "M")
        table("OPEN ROUTES WITH UNVERIFIED IDENTITY, TRANSFERS OR TAX, OR A LARGEST EPISODE ON A "
              "MOVING CEX BOOK (need a read-only key, a GoPlus answer or a manual check)", flagged, "F")

    outlier_rows = sorted(((r, sample, value, bps) for r in results for sample, value, bps in r.outlier_episodes),
                          key=lambda item: -item[2])
    if outlier_rows:
        print(f"EPISODES OPENED WHILE THIS VENUE WAS MORE THAN {VENUE_OUTLIER_BPS:.0f} BPS FROM THE OTHERS "
              f"(not counted in any route): {len(outlier_rows)}, "
              f"{fmt_usd(sum(item[2] for item in outlier_rows))}; in routes otherwise clean: "
              f"{fmt_usd(sum(item[2] for item in outlier_rows if item[0].klass == 'clean'))}")
        for r, sample, value, bps in outlier_rows[:15]:
            print(f"  {r.route_id:34} {r.direction[:8]:8} sample {sample:>5}  {bps:+7.0f} bps  "
                  f"{fmt_usd(value):>8}  route class {r.klass}")
        if len(outlier_rows) > 15:
            print(f"  ... and {len(outlier_rows) - 15} more")
        print()

    unpriced: dict[tuple[str, str, str], list[dict]] = defaultdict(list)
    for row in routes:
        state, reason = row_state(row)
        if state == "unknown" and reason in ("feed_only", "cl_no_exec_quote") and row.get("open"):
            unpriced[(row["route_id"], row["direction"], reason)].append(row)
    if unpriced:
        print("LOOKED OPEN BUT NOT EXECUTABLY PRICED (counted unknown, not ranked): route, rows, "
              "median best net as written")
        ordered = sorted(unpriced.items(), key=lambda kv: -len(kv[1]))
        for (route_id, direction, reason), rows in ordered[:15]:
            nets = [r.get("best_net_usd") or 0.0 for r in rows]
            print(f"  {route_id:34} {direction[:8]:8} {reason:16} {len(rows):5}  "
                  f"{fmt_usd(statistics.median(nets))} ({rows[-1].get('dex')}/{','.join(rows[-1].get('labels') or [])})")
        if len(ordered) > 15:
            print(f"  ... and {len(ordered) - 15} more")
        print()

    per_venue = defaultdict(lambda: Counter())
    for r in results:
        per_venue[r.venue]["open_routes"] += 1
        per_venue[r.venue]["open_samples"] += r.open
        per_venue[r.venue]["episodes"] += r.episodes
        if r.klass == "clean":
            per_venue[r.venue]["clean_routes"] += 1
    print("per venue: routes in universe / routes ever open / of them clean / episodes / "
          "clean episode $ net of transfers (de-duplicated)")
    for venue, count in routes_by_venue.most_common():
        c = per_venue[venue]
        net = dedup_episode_total([r for r in clean if r.venue == venue], net=True)
        print(f"  {venue:7} {count:5} {c['open_routes']:5} {c['clean_routes']:5} {c['episodes']:6}  {fmt_usd(net)}")
    print()
    print("episode $ over the recording, each overlapping episode on one pool or one CEX book counted once "
          "at its largest.  gross: a re-opening at the same top price is the same order (quoted), beside "
          "it only an identical VWAP is (upper bracket).  net: each episode pays its own share of the "
          "refill and one that loses after it is skipped; beside it every episode taken, losers included, "
          "summed per route.")
    charged = [r for r in clean if not set(UNPRICED_TRANSFER) & set(r.flags)]
    for label, items in (("clean", clean), ("clean, all legs priced", charged),
                         ("needs manual check", manual), ("flagged", flagged), ("all classes", results)):
        losers = [r for r in items if r.episode_net_usd < 0]
        print(f"  {label:22} gross {fmt_usd(dedup_episode_total(items)):>9} "
              f"[exact VWAP {fmt_usd(dedup_episode_total(items, exact_vwap=True))}]  "
              f"net {fmt_usd(dedup_episode_total(items, net=True)):>9} "
              f"[every episode taken {fmt_usd(sum(r.episode_net_usd for r in items))}]  "
              f"routes losing after transfers {len(losers)} of {len(items)} "
              f"({fmt_usd(sum(r.episode_net_usd for r in losers))})")
    print(f"  of the clean gross, episodes that opened on a CEX book more than {MOVED_MARKET_BPS:.0f} bps from "
          f"its ticker (a CEX-led move the pool had not followed): "
          f"{fmt_usd(sum(r.moving_episode_usd for r in clean))}; routes pricing the withdrawal at "
          f"another venue's fee: {sum('transfer_cost_proxied' in r.flags for r in clean)}")
    print()
    print("Read with care: a 'day$' figure is an extrapolation of the episodes seen; it is a ceiling for "
          "deciding what to measure next, not an expected profit.  A 60-second scan sees a gap at one "
          "instant and cannot tell whether it lasts until a transaction lands; the gate from the "
          "block-resolution work (a route keeps half its decided value with the swap one block later) "
          "still applies before any route here is quoted.  Transfers on routes flagged "
          "transfer_cost_unknown and the USDT withdrawal on buy_dex_sell_cex are not charged.")

    if args.json:
        Path(args.json).write_text(json.dumps([r.__dict__ for r in results], indent=1), encoding="utf-8")
        print(f"wrote {args.json}")


if __name__ == "__main__":
    main()
