"""Load 1-second recordings (audit3 recorder format) for the audit4 replay.

A recording directory holds ``specs.json``, ``rows/<route>.jsonl[.gz]`` and,
for KuCoin, ``events/<SYMBOL>.jsonl[.gz]`` (every book change, top 10, and
every public trade print). Several directories can be joined (a recording
restarted after a crash); rows are merged in time order.
"""

from __future__ import annotations

import bisect
import gzip
import json
import math
from pathlib import Path


def _open(path: Path):
    if str(path).endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", errors="replace")
    return open(path, encoding="utf-8", errors="replace")


def safe_name(text: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in text)[:150]


def row_path(rec_dir: Path, route_id: str) -> Path | None:
    base = rec_dir / "rows" / f"{safe_name(route_id)}.jsonl"
    for p in (base, Path(str(base) + ".gz")):
        if p.exists():
            return p
    return None


def event_path(rec_dir: Path, symbol: str) -> Path | None:
    base = rec_dir / "events" / f"{safe_name(symbol)}.jsonl"
    for p in (base, Path(str(base) + ".gz")):
        if p.exists():
            return p
    return None


def load_specs(rec_dirs: list[Path]) -> dict:
    specs = {}
    for d in rec_dirs:
        f = d / "specs.json"
        if f.exists():
            for s in json.loads(f.read_text(encoding="utf-8")):
                specs.setdefault(s["route_id"], s)
    return specs


class Row:
    __slots__ = ("t", "got", "bts", "bids", "asks", "spot", "ref", "bmid", "bbids", "basks",
                 "fee", "rb", "rq", "block", "gas", "L", "inr")

    def __repr__(self) -> str:  # pragma: no cover
        return f"Row(t={self.t}, bid={self.bids[:1]}, ask={self.asks[:1]}, spot={self.spot}, block={self.block})"


def _levels(raw):
    out = []
    for lv in raw or ():
        try:
            p, s = float(lv[0]), float(lv[1])
        except (TypeError, ValueError, IndexError):
            continue
        if p > 0 and s > 0:
            out.append((p, s))
    return out


def _inrange(d: dict, spot: float, pmeta) -> float | None:
    """Base-token in-range virtual reserve of a V3/V4 pool: the row's own field
    (audit4 recorder), else from its liquidity L with the pool's token order and
    decimals (pmeta = (base_is0, d0, d1, kind))."""
    v = d.get("inrange_base")
    if v:
        return float(v)
    L = d.get("v3_liquidity")
    if not L or not pmeta or pmeta[3] not in ("v3", "v4"):
        return None
    base_is0, d0, d1, _ = pmeta
    # spot is quote per base; p1_per_0 is token1 per token0 (decimal-adjusted)
    p10 = spot if base_is0 else 1.0 / spot
    try:
        sq = math.sqrt(p10 * 10 ** (d1 - d0))
    except (ValueError, OverflowError):
        return None
    if sq <= 0:
        return None
    return (float(L) / sq) / 10 ** d0 if base_is0 else (float(L) * sq) / 10 ** d1


def parse_row(d: dict, fee_override: float | None = None, pmeta=None) -> Row | None:
    """One recorded row -> Row with the pool rebuilt as a constant-product curve.

    Base reserve: real reserves for V2 (backed out of the recorded slippage at
    the nominal size, which the recorder computed from them), else the
    recorder's synthetic half-TVL curve. Returns None for unusable rows."""
    bids, asks = _levels(d.get("bids")), _levels(d.get("asks"))
    if not bids or not asks or bids[0][0] >= asks[0][0]:
        return None
    spot = float(d.get("spot") or 0.0)
    ref = float(d.get("reference") or 0.0)
    if spot <= 0 or ref <= 0 or not math.isfinite(spot) or not math.isfinite(ref):
        return None
    fee = float(d.get("dex_fee_bps") or 0.0) / 1e4
    nominal = float(d.get("nominal") or 300.0)
    rb = 0.0
    if d.get("depth_source") == "reserves":
        slip = float(d.get("dex_slip_bps") or 0.0) / 1e4
        x = nominal / ref * (1.0 - fee)
        if slip > 0:
            rb = x * (1.0 - slip) / slip
    else:
        tvl = float(d.get("pool_tvl_usd") or 0.0)
        if tvl > 0:
            rb = tvl / 2.0 / ref
    if rb <= 0:
        return None
    r = Row()
    r.t = float(d["t"])
    r.got = float(d.get("book_got_at") or r.t)
    r.bts = float(d.get("book_ts") or 0.0) / 1000.0
    r.bids, r.asks = bids, asks
    r.spot, r.ref = spot, ref
    r.bmid = float(d.get("bridge") or 1.0)
    r.bbids = _levels(d.get("bridge_bids")) if d.get("bridge_bids") else None
    r.basks = _levels(d.get("bridge_asks")) if d.get("bridge_asks") else None
    # depth was backed out with the fee the recorder used; the swap is charged
    # the fee the pool actually takes (read from chain) where known
    r.fee = fee_override if fee_override is not None else fee
    r.rb = rb
    r.rq = rb * spot
    b = d.get("block")
    r.block = int(b) if b is not None else None
    r.gas = float(d.get("gas_usd") or 0.0)
    r.L = d.get("v3_liquidity")
    r.inr = _inrange(d, spot, pmeta) if d.get("depth_source") != "reserves" else None
    return r


def load_rows(rec_dirs: list[Path], route_id: str, fee_override: float | None = None, pmeta=None):
    """Rows of one route over one or more recording directories, time-ordered.
    Returns (rows, meta) where meta holds the first raw row's static fields."""
    rows = []
    meta = None
    for d in rec_dirs:
        p = row_path(d, route_id)
        if p is None:
            continue
        with _open(p) as fh:
            for line in fh:
                if not line.endswith("\n"):
                    break  # a partial last line (crash)
                try:
                    raw = json.loads(line)
                except ValueError:
                    continue
                if meta is None:
                    meta = {k: raw.get(k) for k in (
                        "route", "token", "venue", "symbol", "chain", "strategy", "cex_taker_fee_bps",
                        "bridge_taker_fee_bps", "kcs_discount", "max_notional_usd", "depth_source",
                        "pool_tvl_usd", "dex_fee_bps", "latency_s", "price_source")}
                r = parse_row(raw, fee_override, pmeta)
                if r is not None:
                    rows.append(r)
    rows.sort(key=lambda r: r.t)
    # drop duplicate timestamps
    out = []
    last = -1.0
    for r in rows:
        if r.t > last:
            out.append(r)
            last = r.t
    return out, meta


class Events:
    """KuCoin book changes (top 10) and trade prints for one symbol."""

    def __init__(self) -> None:
        self.bt: list[float] = []      # receive times of book events
        self.books: list[tuple] = []   # (bids, asks)
        self.trades: list[tuple] = []  # (rx, price, qty, side, maker_order_id)

    def book_at(self, t: float):
        """The last book received at or before t, or None."""
        i = bisect.bisect_right(self.bt, t) - 1
        if i < 0:
            return None
        return self.books[i]

    def trades_between(self, t0: float, t1: float):
        lo = bisect.bisect_left(self._tt, t0)
        hi = bisect.bisect_right(self._tt, t1)
        return self.trades[lo:hi]

    def finish(self) -> None:
        order = sorted(range(len(self.bt)), key=lambda i: self.bt[i])
        self.bt = [self.bt[i] for i in order]
        self.books = [self.books[i] for i in order]
        self.trades.sort(key=lambda x: x[0])
        self._tt = [x[0] for x in self.trades]


def load_events(rec_dirs: list[Path], symbol: str) -> Events | None:
    ev = Events()
    found = False
    for d in rec_dirs:
        p = event_path(d, symbol)
        if p is None:
            continue
        found = True
        with _open(p) as fh:
            for line in fh:
                if not line.endswith("\n"):
                    break
                try:
                    e = json.loads(line)
                except ValueError:
                    continue
                if e.get("k") == "t":
                    ev.trades.append((float(e["rx"]), float(e.get("p") or 0), float(e.get("q") or 0),
                                      e.get("side"), e.get("mo")))
                    continue
                b, a = _levels(e.get("b")), _levels(e.get("a"))
                if not b or not a:
                    continue
                ev.bt.append(float(e["rx"]))
                ev.books.append((b, a))
    if not found:
        return None
    ev.finish()
    return ev
