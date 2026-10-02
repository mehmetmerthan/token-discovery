"""Explain a live run from its journal: what happened, when, and where the money went.

    python -m scripts.live_report                       # the latest journal in runs/live/journal
    python -m scripts.live_report runs/live/journal/20261001T101500Z_WOD.jsonl
    python -m scripts.live_report --dir runs/multi/live/journal     # the latest multi-route session

Reads one journal written by ``scripts/live_once.py``, ``scripts/live_run.py``
or ``scripts/multi_trade.py`` (``arbsim/live/journal.py``) and prints (a
multi-route session also its allocations, inventory orders and transfers,
and each cycle's route; its totals by route are ``scripts/multi_report.py``'s):

* the timeline: every step with its time from the run's start;
* the P&L attribution of a sent cycle:
  - what the cycle was decided at (before the operator confirmed) and priced at
    when it was sent;
  - the swap: the quote at send time, the simulation before signing and what the
    chain delivered, in basis points and dollars;
  - the hedge: the decided price, the limit and the average fill, plus any size
    left unfilled;
  - the exchange fee and the gas actually paid;
  - the realised P&L the cycle booked;
* the latencies: the person's confirmation, sending to inclusion (and the
  transaction's position in its block), inclusion to the hedge, the hedge's
  round trip;
* the market after the hedge: the exchange mid and the pool price 5, 30 and
  60 s later, from the journal's tape.

Read-only: it opens one file and prints.  Nothing is sent anywhere.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

DEFAULT_DIR = Path("runs/live/journal")


def money(x) -> str:
    if x is None:
        return "n/a"
    x = float(x)
    return f"-${abs(x):,.4f}" if x < 0 else f"${x:,.4f}"


def bps(a, b) -> str:
    """How far ``a`` is from ``b``, in basis points of ``b``."""
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError):
        return "n/a"
    if b == 0:
        return "n/a"
    return f"{(a / b - 1) * 1e4:+.1f} bps"


def load(path: Path) -> list[dict]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except ValueError:
            continue
    return rows


def first(rows, name, **match):
    for row in rows:
        if row.get("event") == name and all(row.get(k) == v for k, v in match.items()):
            return row
    return None


def every(rows, name, **match):
    return [r for r in rows if r.get("event") == name and all(r.get(k) == v for k, v in match.items())]


def mid(row) -> float | None:
    try:
        return 0.5 * (float(row["bids"][0][0]) + float(row["asks"][0][0]))
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def timeline(rows) -> list[str]:
    start = rows[0].get("mono", 0.0) if rows else 0.0
    keep = ("run_start", "route", "market", "decision", "preflight", "confirm_asked", "confirm_answered",
            "approval", "cycle_begin", "swap_simulated", "tx_built", "relay_send", "tx_sent", "tx_outcome",
            "cycle_swap", "swap_delivered", "cycle_hedge", "kucoin_call", "cycle_hedge_placed", "cycle_fill",
            "cycle_outcome", "tape_done", "reconcile", "run_end")
    out = []
    for row in rows:
        name = row.get("event")
        if name not in keep:
            if row.get("level") in ("WARNING", "ERROR") and "msg" in row:
                out.append(f"  +{row.get('mono', 0) - start:8.3f} s  {row['level']:<7} {str(row['msg'])[:110]}")
            continue
        if name == "kucoin_call" and row.get("method") == "GET" and "/orders" not in str(row.get("endpoint")):
            continue  # balance and rule reads are in the file; the timeline keeps the orders
        detail = ""
        if name == "route":
            detail = f"{row.get('chain')} {row.get('dex')} pool {row.get('pool')}, sends via {row.get('send_route')}"
        elif name == "market":
            detail = (f"{row.get('phase')}: bid {row['bids'][0][0] if row.get('bids') else '?'} / ask "
                      f"{row['asks'][0][0] if row.get('asks') else '?'}, pool {row.get('pool_price_native')}, "
                      f"book {row.get('book_source')} {row.get('book_age_s')} s old")
        elif name == "decision":
            detail = f"{'TRADE ' + str(row.get('direction')) if row.get('trade') else 'NO TRADE'}: {row.get('reason')}"
        elif name == "preflight":
            detail = "; ".join(map(str, row.get("problems") or [])) or "passed"
        elif name == "confirm_answered":
            detail = f"{'confirmed' if row.get('confirmed') else 'NOT confirmed'} after {row.get('seconds')} s"
        elif name == "cycle_begin":
            detail = (f"{row.get('direction')}: hedge {row.get('cex_side')} decided at {row.get('cex_price')}, "
                      f"limit {row.get('hedge_limit')}")
        elif name == "swap_simulated":
            detail = (f"{row.get('simulated_out_raw')} raw vs quoted {row.get('quoted_out_raw')} "
                      f"({bps(row.get('simulated_out_raw'), row.get('quoted_out_raw'))})")
        elif name == "tx_built":
            detail = (f"{row.get('label')} {str(row.get('tx_hash'))[:14]} nonce {row.get('nonce')} gas {row.get('gas')} "
                      f"fees {row.get('fees')}{'' if row.get('armed') else ' (unarmed: not sent)'}")
        elif name in ("tx_sent", "tx_outcome"):
            detail = (f"{row.get('label')} {str(row.get('tx_hash'))[:14]} "
                      + (f"block {row.get('block')} index {row.get('tx_index')} gas used {row.get('gas_used')} "
                         f"{'succeeded' if row.get('succeeded') else 'FAILED'}" if name == "tx_outcome" and row.get("mined")
                         else "")
                      + (" UNKNOWN" if row.get("unknown") else "") + f" {row.get('reason') or row.get('doubt') or ''}").strip()
        elif name == "cycle_swap":
            detail = (f"refused: {row.get('refused')}" if "refused" in row else
                      f"sent={row.get('sent')} succeeded={row.get('succeeded')} {row.get('reason') or ''}")
        elif name == "relay_send":
            detail = f"{row.get('url')} ok={row.get('ok')} in {row.get('seconds')} s {row.get('error') or ''}"
        elif name == "kucoin_call":
            detail = (f"{row.get('method')} {row.get('endpoint')} "
                      + ("built, NOT sent (dry)" if row.get("dry") else
                         f"status {row.get('status', '?')} in {row.get('seconds', '?')} s {row.get('error') or ''}"))
        elif name == "cycle_hedge":
            detail = f"{row.get('side')} {row.get('size')} at limit {row.get('limit')} (decided {row.get('decided_price')})"
        elif name == "cycle_hedge_placed":
            detail = f"order {row.get('order_id')} status {row.get('status')} dealt {row.get('deal_size')}"
        elif name == "tape_done":
            detail = f"{row.get('books')} book changes, {row.get('pools')} pool reads"
        elif name == "reconcile":
            detail = "; ".join(map(str, row.get("differences") or [])) or "both venues agree with the books"
        elif name == "cycle_fill":
            detail = (f"filled {row.get('size')} of {row.get('hedge_size')} for {row.get('funds')}, fee "
                      f"{row.get('fee')} {row.get('fee_currency')}" if not row.get("unknown") else f"UNKNOWN: {row.get('error')}")
        elif name == "run_end":
            detail = f"status {row.get('status')} {row.get('stopped') or ''}"
        elif name == "cycle_outcome":
            detail = f"pnl {money(row.get('pnl_usd'))} complete={row.get('complete')} exposed={row.get('exposed')} {row.get('reason') or ''}"
        out.append(f"  +{row.get('mono', 0) - start:8.3f} s  {name:<18} {detail[:140]}")
    return out


def num(x) -> float | None:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def explain(rows) -> dict:
    """Where a booked cycle's P&L differs from what it was priced at when sent.

    ``at_send`` is the cycle priced from the book and the pool quote just
    before the swap went out (``market`` phase ``send``); ``realised`` is
    what the venues reported (``cycle_pnl``, the booking's own parts).  Their
    difference is split exactly into:

    * ``swap``: the quote the swap spent or returned against the quote it was
      priced at (a sale on chain that returned less shows here);
    * ``hedge_size``: base the hedge traded against the base it was priced
      for, at the priced average (a buy on chain that delivered fewer tokens
      shows here, and so does anything the hedge left unfilled);
    * ``hedge_price``: the hedge's average fill against the book's average at
      send time, on the size it filled;
    * ``fee`` and ``gas``: priced minus paid;
    * ``residual``: base left over, marked at the decided price.

    ``decision_to_send`` is how the priced P&L moved between the decision and
    the send (the person's confirmation, and anything else in between).
    """
    decision = first(rows, "decision") or {}
    send = first(rows, "market", phase="send") or {}
    begin = first(rows, "cycle_begin") or {}
    settled = first(rows, "cycle_pnl", booked=True)
    direction = begin.get("direction") or decision.get("direction")
    decided = (decision.get("executables") or {}).get(direction) or {}
    at_send = send.get("executable") or {}
    out = {"direction": direction, "decided": num(decided.get("pnl_usd")), "at_send": num(at_send.get("pnl_usd")),
           "realised": None, "parts": {}}
    if out["decided"] is not None and out["at_send"] is not None:
        out["decision_to_send"] = out["at_send"] - out["decided"]
    if settled is None or not at_send:
        return out
    q = num((settled.get("prices_usd") or {}).get(settled.get("cex_quote"))) or 1.0
    d0, c0, f0 = num(at_send.get("dex_quote")), num(at_send.get("cex_quote")), num(at_send.get("cex_fee"))
    s0, g0 = num(at_send.get("cex_filled")), num(at_send.get("gas_usd"))
    fill = first(rows, "cycle_fill") or {}
    s1, c1 = num(fill.get("size")), num(fill.get("funds"))
    dex_usd, fee_usd, gas_usd = num(settled.get("dex_usd")), num(settled.get("fee_usd")), num(settled.get("gas_usd"))
    residual_usd = num(settled.get("residual_usd"))
    if None in (d0, c0, f0, s0, g0, s1, c1, dex_usd, fee_usd, gas_usd, residual_usd) or not s0:
        return out
    a0 = c0 / s0
    sells_hedge = settled.get("cex_side") == "sell"
    sign = 1.0 if sells_hedge else -1.0
    parts = {
        "swap": dex_usd + d0 * q if sells_hedge else dex_usd - d0 * q,
        "hedge_size": sign * (s1 - s0) * a0 * q,
        "hedge_price": sign * (c1 - s1 * a0) * q,
        "fee": f0 * q - fee_usd,
        "gas": g0 - gas_usd,
        "residual": residual_usd,
    }
    out.update(realised=num(settled.get("pnl_usd")), parts=parts, priced_avg=a0,
               filled_avg=(c1 / s1 if s1 else None), priced_size=s0, filled_size=s1, quote_usd=q)
    if out["realised"] is not None and out["at_send"] is not None:
        out["unexplained"] = out["realised"] - out["at_send"] - sum(parts.values())
    return out


PART_NAMES = {
    "swap": "swap: quote spent/returned vs priced",
    "hedge_size": "hedge size vs priced (delivery, unfilled)",
    "hedge_price": "hedge fill price vs the book at send",
    "fee": "exchange fee: priced minus paid",
    "gas": "gas: priced minus paid",
    "residual": "base left over, at the decided price",
}


def attribution(rows) -> list[str]:
    out = []
    begin = first(rows, "cycle_begin")
    outcome = first(rows, "cycle_outcome")
    if not begin or not outcome:
        out.append("  no cycle was carried out in this run: nothing to attribute")
        return out
    why = explain(rows)
    out.append(f"  direction           {why['direction']}")
    out.append(f"  decided P&L         {money(why['decided'])} (before the confirmation)")
    out.append(f"  P&L at send time    {money(why['at_send'])} (priced again after it"
               + (f"; {money(why['decision_to_send'])} while waiting)" if "decision_to_send" in why else ")"))
    sim = first(rows, "swap_simulated")
    delivered = first(rows, "swap_delivered")
    quoted = (sim or {}).get("quoted_out_raw") or begin.get("quoted_out_raw")
    if sim:
        out.append(f"  swap: simulated     {sim.get('simulated_out_raw')} raw vs quoted {quoted} ({bps(sim.get('simulated_out_raw'), quoted)})")
    if delivered:
        out.append(f"  swap: delivered     {delivered.get('delivered_out_raw')} raw ({bps(delivered.get('delivered_out_raw'), quoted)} "
                   f"vs the quote; {delivered.get('source')})")
    fill = first(rows, "cycle_fill")
    hedge = first(rows, "cycle_hedge")
    if fill and not fill.get("unknown"):
        average = why.get("filled_avg")
        out.append(f"  hedge: decided at   {begin.get('cex_price')}, limit {begin.get('hedge_limit')}, "
                   f"book average at send {why.get('priced_avg')}")
        out.append(f"  hedge: filled       {fill.get('size')} of {fill.get('hedge_size')} at an average {average} "
                   f"({bps(average, begin.get('cex_price'))} vs the decided price)")
        out.append(f"  hedge: fee          {fill.get('fee')} {fill.get('fee_currency')}")
    elif fill:
        out.append(f"  hedge: FILL UNKNOWN {fill.get('error')}")
    elif hedge:
        out.append("  hedge: placed, no fill recorded")
    for tx in every(rows, "tx_outcome"):
        out.append(f"  gas: {str(tx.get('label')):<8}      {tx.get('gas_used')} gas at {tx.get('effective_gas_price')} wei "
                   f"(block {tx.get('block')}, index {tx.get('tx_index')})")
    out.append(f"  realised P&L        {money(outcome.get('pnl_usd'))}"
               + ("  EXPOSED: " + str(outcome.get("exposure_note")) if outcome.get("exposed") else ""))
    if why["parts"]:
        out.append("  realised minus priced at send, by cause:")
        for key, value in why["parts"].items():
            out.append(f"    {PART_NAMES[key]:<44} {money(value)}")
        out.append(f"    {'unexplained (should be ~0)':<44} {money(why.get('unexplained'))}")
    elif outcome.get("pnl_usd") is not None:
        out.append("  (no booked parts: the cycle ended before the hedge was settled)")
    reconcile = first(rows, "reconcile")
    if reconcile:
        out.append(f"  reconcile           {'; '.join(reconcile.get('differences') or []) or 'both venues agree'}")
    return out


def latencies(rows) -> list[str]:
    out = []
    def mono(row):
        return None if row is None else row.get("mono")
    asked, answered = first(rows, "confirm_asked"), first(rows, "confirm_answered")
    if asked and answered:
        out.append(f"  the person's confirmation      {answered.get('seconds')} s")
    swap_sent = first(rows, "tx_sent", label="swap")
    swap_out = first(rows, "tx_outcome", label="swap")
    if swap_sent and swap_out:
        out.append(f"  swap sent -> receipt           {swap_out.get('seconds_since_send')} s "
                   f"(block {swap_out.get('block')}, index {swap_out.get('tx_index')} in the block)")
    placed = first(rows, "cycle_hedge_placed")
    post = next((r for r in rows if r.get("event") == "kucoin_call" and r.get("method") == "POST"), None)
    if swap_out and placed and mono(placed) is not None:
        out.append(f"  receipt -> hedge answered      {mono(placed) - mono(swap_out):.3f} s"
                   + (f" (the order's own round trip {post.get('seconds')} s)" if post else ""))
    fill = first(rows, "cycle_fill")
    if placed and fill:
        out.append(f"  hedge answered -> fill read    {mono(fill) - mono(placed):.3f} s")
    return out


def after_the_hedge(rows) -> list[str]:
    """The exchange mid and the pool price from the hedge's answer to 60 s after.

    The book tape writes a line only when the book changes, so the latest
    line at or before a moment is the book at that moment -- as long as the
    tape was still running then.  Past the tape's end nothing is known.
    """
    order = first(rows, "cycle_hedge_placed")
    if order is None or not order.get("order_id"):
        return ["  no hedge was placed"]
    t0 = order.get("t")
    books = [r for r in rows if r.get("event") == "tape_book"]
    pools = [r for r in rows if r.get("event") == "tape_pool"]
    done = first(rows, "tape_done")
    tape_end = done.get("t") if done else max((r.get("t", 0) for r in books + pools), default=t0)

    def at(series, seconds, getter):
        target = t0 + seconds
        if target > tape_end:
            return None
        best = None
        for row in series:
            if row.get("t", 0) <= target:
                best = row
        return getter(best) if best else None

    base_mid = at(books, 0, mid)
    base_pool = at(pools, 0, lambda r: r.get("price_native"))
    out = [f"  at the hedge: exchange mid {base_mid}, pool {base_pool}"]
    for seconds in (5, 30, 60):
        m = at(books, seconds, mid)
        p = at(pools, seconds, lambda r: r.get("price_native"))
        if m is None and p is None:
            out.append(f"  +{seconds:>2} s: not recorded (the tape stopped {tape_end - t0:.1f} s after the hedge)")
            continue
        out.append(f"  +{seconds:>2} s: exchange mid {m} ({bps(m, base_mid)}), pool {p} ({bps(p, base_pool)})")
    return out


SWAP_TOPICS = {
    # Uniswap V2 / PancakeSwap V2 Swap(address,uint256,uint256,uint256,uint256,address)
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822": "swap v2",
    # Uniswap V3 Swap(address,address,int256,int256,uint160,uint128,int24)
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67": "swap v3",
    # PancakeSwap V3 Swap(..., uint128 protocolFeesToken0, uint128 protocolFeesToken1)
    "0x19b47279256b2a23a1665c810c8d55a1758940ee09377d4f8d26497a3577dc83": "swap v3",
    "0x1c411e9a96e071241c2f21f7726b17ae89e3cab4c78be50e062b03a9fffbbad1": "sync",
}


def words(data) -> list[int]:
    """A log's data as 32-byte words, unsigned."""
    text = str(data or "")[2:]
    return [int(text[i:i + 64], 16) for i in range(0, len(text) - 63, 64)]


def signed(word: int) -> int:
    return word - (1 << 256) if word >= 1 << 255 else word


def pool_flow(kind: str, data) -> tuple[int, int] | None:
    """What a swap put into the pool, raw, as (token0, token1): positive in, negative out."""
    w = words(data)
    if kind == "swap v3" and len(w) >= 2:
        return signed(w[0]), signed(w[1])
    if kind == "swap v2" and len(w) >= 4:
        return w[0] - w[2], w[1] - w[3]
    return None


def neighbours(rows) -> list[str]:
    """Who traded the pool in the swap's block and the blocks either side,
    in chain order, and which way: what each swap put into the pool."""
    logs = first(rows, "pool_logs")
    if logs is None:
        failed = first(rows, "pool_logs_error")
        return [f"  not read: {failed.get('error')}"] if failed else ["  no swap was mined"]
    tokens = (first(rows, "decision") or {}).get("tokens") or {}
    # a V2 or V3 pool orders its tokens by address: token0 is the lower
    ordered = sorted(tokens)
    labels = [(tokens[a].get("symbol", a[:8]), int(tokens[a].get("decimals", 0))) for a in ordered]

    def show(amount: int, index: int) -> str:
        if len(labels) != 2:
            return f"{amount:+d} (token{index}, raw)"
        symbol, decimals = labels[index]
        return f"{amount / 10 ** decimals:+,.4f} {symbol}"

    out = [f"  our swap {str(logs.get('our_tx'))[:14]} in block {logs.get('block')}; the pool's swaps from "
           f"{logs.get('around')} blocks before to {logs.get('around')} after (into the pool +, out of it -):"]
    for entry in logs.get("logs") or []:
        kind = SWAP_TOPICS.get(str(entry.get("topic0")).lower(), str(entry.get("topic0"))[:10])
        if kind == "sync":
            continue  # every V2 swap also emits a Sync; the swap line says enough
        flow = pool_flow(kind, entry.get("data"))
        moved = f"{show(flow[0], 0)}, {show(flow[1], 1)}" if flow else ""
        out.append(f"    block {entry.get('block')} tx {entry.get('tx_index'):>3} log {entry.get('log_index'):>4} "
                   f"{'OURS ' if entry.get('ours') else '     '}{kind:<8} {moved}  "
                   f"{str(entry.get('tx'))[:12]} from {entry.get('from')} gas price {entry.get('gas_price')}")
    return out


def cycles(rows) -> list[list[dict]]:
    """The journal cut into one slice per cycle: from the decision that
    started it (the last ``decision`` before its ``cycle_begin``) to the row
    before the next cycle's decision.  ``live_once`` writes one; ``live_run``
    one per cycle of the session."""
    begins = [i for i, row in enumerate(rows) if row.get("event") == "cycle_begin"]
    starts, floor = [], 0
    for begin in begins:
        start = begin
        for j in range(begin - 1, floor - 1, -1):
            if rows[j].get("event") == "decision":
                start = j
                break
        starts.append(start)
        floor = begin + 1
    return [rows[s:(starts[k + 1] if k + 1 < len(starts) else len(rows))] for k, s in enumerate(starts)]


def price_or_trading(rows) -> list[str]:
    """The session's change in value split in two: what the prices did to the
    holdings, and what the trading did at the start's prices (``session_pnl``,
    written by the loop), and the trading part against what the cycles booked."""
    split = first(rows, "session_pnl")
    if split is None:
        return ["  price or trading: not valued (no session_pnl record: the session was killed, or a "
                "balance or price could not be read at one end)"]

    def usd(x) -> str:
        x = float(x or 0.0)
        return f"-${abs(x):,.4f}" if x < 0 else f"+${x:,.4f}"

    out = [f"  value on both venues: ${float(split.get('value_start') or 0):,.4f} -> "
           f"${float(split.get('value_end') or 0):,.4f} ({usd(split.get('change'))}) over "
           f"{float(split.get('hours') or 0):.2f} h",
           f"    from prices (holdings marked again, nothing traded): {usd(split.get('price_effect'))}",
           f"    from trading (holdings changed, at the start's prices): {usd(split.get('trading_effect'))}",
           f"      booked by the cycles (the arbitrage): {usd(split.get('booked_by_cycles'))}; "
           f"outside the cycles: {usd(split.get('outside_cycles'))}",
           "    by asset (held at start -> end; mark at start -> end; price part; trading part):"]
    for asset, row in sorted((split.get("assets") or {}).items()):
        out.append(f"      {asset:<6} {float(row.get('held_start', 0)):,.4f} -> {float(row.get('held_end', 0)):,.4f}; "
                   f"{float(row.get('mark_start', 0)):.8g} -> {float(row.get('mark_end', 0)):.8g}; "
                   f"{usd(row.get('price_effect'))}; {usd(row.get('trading_effect'))}")
    values = [float(row.get("value_usd")) for row in every(rows, "balances") + every(rows, "portfolio")
              if row.get("value_usd") is not None]
    if values:
        out.append(f"    value through the session (every minute): low ${min(values):,.4f}, "
                   f"high ${max(values):,.4f}")
    return out


def multi_session(rows) -> list[str]:
    """What a multi-route session (``multi_trade``) did besides its cycles:
    the allocations, the inventory orders and the transfers, by route."""
    out = []
    end = first(rows, "multi_end")
    if end is None:
        out.append("  the session has no end record: it was killed, or is still running")
    else:
        out.append(f"  {end.get('cycles')} cycles, {end.get('sent')} sent, {end.get('complete')} complete, "
                   f"{end.get('exposed')} exposed, {end.get('refused')} refused before sending, {end.get('unfunded')} "
                   f"signals not funded; {end.get('allocations')} allocations, {end.get('orders')} inventory orders, "
                   f"{end.get('transfers')} transfers")
        booked = num(end.get("pnl_usd")) or 0.0
        paid = booked + (num(end.get("fee_correction_usd")) or 0.0)
        out.append(f"  realised P&L {money(booked)} as booked, {money(paid)} with the fees as paid; "
                   f"stopped: {end.get('stopped')}")
        for route, figures in sorted((end.get("by_route") or {}).items()):
            out.append(f"    {route}: {figures.get('cycles')} cycles, {money(figures.get('pnl_usd'))} booked, "
                       f"{money((num(figures.get('pnl_usd')) or 0.0) + (num(figures.get('fee_correction_usd')) or 0.0))}"
                       " as paid")
    plans = every(rows, "allocation")
    if plans:
        last = plans[-1]
        funded = last.get("funded") or {}
        out.append(f"  the last allocation: ${float(last.get('token_usd') or 0):,.2f} of tokens on {len(funded)} "
                   f"route(s), ${float(last.get('idle_usd') or 0):,.2f} idle in USDT; {last.get('note') or ''}"[:200])
    orders = [r for r in every(rows, "inventory_order") if r.get("phase") == "filled"]
    if orders:
        out.append(f"  {len(orders)} inventory orders filled; the last: {orders[-1].get('side')} {orders[-1].get('size')} "
                   f"{orders[-1].get('symbol')}")
    latest: dict[str, dict] = {}
    for r in every(rows, "transfer"):
        latest[r.get("id")] = r
    for t in latest.values():
        out.append(f"  transfer {str(t.get('id'))[:8]}: {t.get('kind')} {t.get('amount')} {t.get('currency')} "
                   f"(${float(t.get('usd') or 0):,.2f}, {t.get('purpose')}): {t.get('status')}"
                   + (f", fee {t.get('fee')}" if t.get("fee") else "") + (f" -- {t.get('reason')}" if t.get("reason") else ""))
    return out


def session(rows, slices) -> list[str]:
    """What a ``live_run`` or ``multi_trade`` session did as a whole: one
    line per cycle, the total, and why it traded no more than it did."""
    out = []
    loop_start, loop_end = first(rows, "loop_start"), first(rows, "loop_end")
    arming = first(rows, "arming")
    if arming is not None:
        out.append(f"  {'ARMED' if arming.get('is_armed') else 'dry run (nothing sent)'}"
                   + (f"; refused: {'; '.join(arming.get('problems') or [])}" if arming.get("problems") else ""))
    if first(rows, "multi_start") is not None:
        out.extend(multi_session(rows))
    elif loop_end is not None:
        out.append(f"  {loop_end.get('cycles')} cycles, {loop_end.get('sent')} sent, {loop_end.get('complete')} "
                   f"complete, {loop_end.get('exposed')} exposed, {loop_end.get('refused')} refused before sending, "
                   f"{loop_end.get('skipped_unfunded')} signals skipped for lack of funds")
        out.append(f"  realised P&L {money(loop_end.get('pnl_usd'))}; stopped: {loop_end.get('stopped')}")
    elif loop_start is not None:
        out.append("  the session has no end record: it was killed, or is still running")
    t0 = rows[0].get("t", 0.0)
    for k, piece in enumerate(slices, start=1):
        begin, outcome = first(piece, "cycle_begin") or {}, first(piece, "cycle_outcome") or {}
        why = explain(piece)
        out.append(f"  cycle {k:>3}  +{begin.get('t', t0) - t0:9.1f} s  {str(begin.get('direction')):<17} decided "
                   f"{money(why['decided'])}  realised {money(outcome.get('pnl_usd'))}"
                   f"{'  EXPOSED' if outcome.get('exposed') else ''}"
                   f"{'' if outcome.get('dex_succeeded') or outcome.get('pnl_usd') is not None else '  not sent: ' + str(outcome.get('reason'))[:70]}")
    watches = [row for row in rows if row.get("event") == "watch" and row.get("edge_bps") is not None]
    if watches:
        widest = max(watches, key=lambda row: float(row.get("edge_bps") or 0.0))
        out.append(f"  widest gap seen in {len(watches)} looks: {float(widest.get('edge_bps')):+.1f} bps "
                   f"(a cycle needed {float(widest.get('needs_bps') or 0.0):.1f})")
    unfunded = every(rows, "unfunded")
    if unfunded:
        out.append(f"  {len(unfunded)} trade signals not funded; the last: {unfunded[-1].get('problem')}")
    out.extend(price_or_trading(rows))
    misses = every(rows, "near_miss")
    if misses:
        out.append(f"  {len(misses)} near misses journalled (the condition met, the priced cycle refused), by reason:")
        reasons: dict[str, list] = {}
        for row in misses:
            # the reason without its figures, so equal causes group together
            key = "".join(ch if not ch.isdigit() else "#" for ch in str(row.get("reason")))[:90]
            reasons.setdefault(key, []).append(row)
        for key, group in sorted(reasons.items(), key=lambda item: -len(item[1])):
            widest = max(float(row.get("edge_bps") or 0.0) for row in group)
            out.append(f"    {len(group):>4} x  {key}  (widest gap {widest:+.1f} bps)")
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="live_report", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("journal", nargs="?", default="", help="a journal file (default: the latest one)")
    ap.add_argument("--dir", default=str(DEFAULT_DIR))
    ap.add_argument("--cycle", type=int, default=0, help="show only this cycle's detail (1 = the first)")
    a = ap.parse_args(argv)
    path = Path(a.journal) if a.journal else None
    if path is None:
        found = sorted(Path(a.dir).glob("*.jsonl"))
        if not found:
            print(f"no journal in {a.dir}")
            return 1
        path = found[-1]
    rows = load(path)
    if not rows:
        print(f"{path} is empty")
        return 1
    start = first(rows, "run_start") or {}
    end = first(rows, "run_end") or {}
    multi = first(rows, "multi_run_start")
    print("=" * 100)
    print(f"LIVE REPORT -- {path.name}")
    if multi is not None:
        stop = first(rows, "multi_end") or {}
        print(f"  multi-route  capital ${float(multi.get('capital') or 0):,.2f}  code {multi.get('code')}  "
              f"stopped: {stop.get('stopped') or 'no end record'}   (totals by route: python -m scripts.multi_report)")
    else:
        print(f"  token {start.get('token')}  notional ${start.get('notional_usd')}  code {start.get('code')}  "
              f"status {end.get('status')} {end.get('stopped') or ''}")
    print("=" * 100)
    slices = cycles(rows)
    if first(rows, "loop_start") is not None or multi is not None:
        print("\nSESSION")
        print("\n".join(session(rows, slices)))
    if not slices:
        print("\nTIMELINE")
        print("\n".join(timeline(rows)))
        print("\nWHERE THE MONEY WENT")
        print("\n".join(attribution(rows)))
        return 0
    chosen = [(k, piece) for k, piece in enumerate(slices, start=1) if not a.cycle or k == a.cycle]
    for k, piece in chosen:
        route = (first(piece, "cycle_begin") or {}).get("route")
        if len(slices) > 1 or route:
            print("\n" + "-" * 100 + f"\nCYCLE {k} of {len(slices)}" + (f"  --  {route}" if route else ""))
        print("\nTIMELINE")
        print("\n".join(timeline(piece)))
        print("\nWHERE THE MONEY WENT")
        print("\n".join(attribution(piece)))
        print("\nLATENCIES")
        print("\n".join(latencies(piece) or ["  nothing was sent"]))
        print("\nTHE MARKET AFTER THE HEDGE")
        print("\n".join(after_the_hedge(piece)))
        print("\nWHO ELSE TRADED THE POOL AROUND OUR SWAP")
        print("\n".join(neighbours(piece)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
