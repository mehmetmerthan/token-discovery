"""Inventory-bounded replay of POP, built on an unchanged copy of the
verifier's replay.py (variant c: relocation-aware book memory + own pool
impact with a half-life).

Four buckets, each started at the same dollar size B:
  K_usdt  USDT on KuCoin       spent by a bid trade (buy POP on KuCoin)
  K_pop   POP on KuCoin        spent by an ask trade (sell POP on KuCoin)
  C_usdt  USDT on BSC          spent by an ask trade (buy POP on the pool)
  C_pop   POP on BSC           spent by a bid trade (sell POP on the pool)
A trade may use only what its two buckets hold at decision time; the CEX
walk is capped by the paying bucket and the base amount is then truncated
to what the delivering bucket holds, and the trade is re-priced at that
size (so a truncated trade can drop below the floor and be skipped).

Refill: when a bucket plus what is already in flight to it is below 25% of
its target, the same asset is moved from the other venue to bring it back to
target (never more than the source holds, never below the venue's minimum).
  chain -> KuCoin (deposit):     ~$0.01 BSC gas, arrives after 600 s
  KuCoin -> chain (withdrawal):  KuCoin's BEP20 fee, arrives after 900 s
    POP 700 tokens (min 1,400), USDT $1 (min $10)   -- read 2026-09-24 from
    GET /api/v3/currencies/{POP,USDT}, chain "bsc"
POP targets are token counts fixed at the first row's KuCoin mid, so the
buckets hold a constant number of tokens and their dollar value floats.

Inventory P&L is the POP holdings (both venues plus in flight) marked at the
KuCoin mid, summed row by row: sum_i N(t_i) (m_{i+1} - m_i). Trades do not
change N (both legs move the same base amount); only POP withdrawal fees do.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from replay import (
    Config, RouteParams, Trade, REL, depth_tokens, dex_buy_in, dex_sell_out, impact_buy, impact_sell,
    _pnl_ask, _pnl_bid, _spread_bps, _stalled_blocks, _walk_engine, _walk_optimal,
    BookMemory, Impact,
)
import bisect

DEPOSIT_DELAY = 600.0
WITHDRAW_DELAY = 900.0
DEPOSIT_GAS_USD = 0.01
WD_FEE = {"pop": 700.0, "usdt": 1.0}  # in asset units, KuCoin BEP20
WD_MIN = {"pop": 1400.0, "usdt": 10.0}
TRIGGER = 0.25


@dataclass
class Transfer:
    t: float
    asset: str  # "pop" | "usdt"
    direction: str  # "deposit" (chain->KuCoin) | "withdraw" (KuCoin->chain)
    amount: float  # asset units leaving the source
    fee_usd: float
    t_arrive: float
    credited: float  # asset units arriving


class Inventory:
    def __init__(self, bucket_usd: float, p0: float):
        inf = math.isinf(bucket_usd)
        self.unbounded = inf
        tok = math.inf if inf else bucket_usd / p0
        self.target = {"K_usdt": bucket_usd, "C_usdt": bucket_usd, "K_pop": tok, "C_pop": tok}
        self.bal = dict(self.target)
        self.pending: list[Transfer] = []
        self.transfers: list[Transfer] = []
        self.low_water = {k: v for k, v in self.bal.items()}

    def settle(self, t: float) -> None:
        keep = []
        for tr in self.pending:
            if tr.t_arrive <= t:
                dest = ("K_" if tr.direction == "deposit" else "C_") + tr.asset
                self.bal[dest] += tr.credited
            else:
                keep.append(tr)
        self.pending = keep

    def inflight_to(self, bucket: str) -> float:
        return sum(tr.credited for tr in self.pending
                   if (("K_" if tr.direction == "deposit" else "C_") + tr.asset) == bucket)

    def pop_total(self) -> float:
        return (self.bal["K_pop"] + self.bal["C_pop"]
                + sum(tr.credited for tr in self.pending if tr.asset == "pop"))

    def usdt_total(self) -> float:
        return (self.bal["K_usdt"] + self.bal["C_usdt"]
                + sum(tr.credited for tr in self.pending if tr.asset == "usdt"))

    def rebalance(self, t: float, mid: float) -> None:
        if self.unbounded:
            return
        for bucket in ("K_usdt", "K_pop", "C_usdt", "C_pop"):
            venue, asset = bucket.split("_")
            src = ("C_" if venue == "K" else "K_") + asset
            have = self.bal[bucket] + self.inflight_to(bucket)
            if have >= TRIGGER * self.target[bucket]:
                continue
            # back to target, but never past an even split of what the two
            # venues hold: once withdrawal fees have shrunk the POP total
            # below two targets, topping one side up fully would empty the
            # other and start a fee-paying ping-pong
            need = min(self.target[bucket] - have, max(0.0, (self.bal[src] - have) / 2))
            if need < TRIGGER * self.target[bucket]:
                continue
            if venue == "K":  # deposit from chain
                amount = need
                tr = Transfer(t, asset, "deposit", amount, DEPOSIT_GAS_USD, t + DEPOSIT_DELAY, amount)
            else:  # withdraw from KuCoin, fee taken from the amount
                amount = min(need + WD_FEE[asset], self.bal[src])
                if amount < WD_MIN[asset]:
                    continue
                fee_units = WD_FEE[asset]
                fee_usd = fee_units * (mid if asset == "pop" else 1.0)
                tr = Transfer(t, asset, "withdraw", amount, fee_usd, t + WITHDRAW_DELAY, amount - fee_units)
            self.bal[src] -= amount
            self.pending.append(tr)
            self.transfers.append(tr)
            if tr.direction == "deposit":
                # BSC gas is paid in BNB; carried in the USDT ledger so equity reconciles
                self.bal["C_usdt"] -= DEPOSIT_GAS_USD

    def note(self) -> None:
        for k, v in self.bal.items():
            self.low_water[k] = min(self.low_water[k], v)


def _truncate(taken, base_max: float):
    """Keep the cheapest (best) levels up to base_max tokens."""
    out, usd, base = [], 0.0, 0.0
    for p, q, raw in taken:
        room = base_max - base
        if room <= 1e-12:
            break
        qq = min(q, room)
        out.append((p, qq, raw))
        usd += qq * p
        base += qq
    return out, usd, base


def _chain_buy_max(C: float, P: float, Rb: float, fd: float) -> float:
    """Largest Q whose pool cost P Rb Q / ((Rb-Q)(1-fd)) is <= C."""
    if C <= 0:
        return 0.0
    if math.isinf(C):
        return math.inf
    y = C * (1 - fd)
    return y * Rb / (P * Rb + y)


@dataclass
class Flow:
    t: float
    side: str
    notional: float
    base: float
    delivered: float


def run_inv(rows, cfg: Config, rp: RouteParams, bucket_usd: float, inv: "Inventory | None" = None):
    """`inv` carries the buckets over from an earlier window (targets unchanged)."""
    times = [r["t"] for r in rows]
    blocks = [r.get("block", 0) for r in rows] if cfg.kind == "blk" else None
    mem = BookMemory(relocation=(cfg.memory == "b"), window=cfg.window) if cfg.memory in ("a", "b") else None
    imp = Impact(cfg.half_life) if cfg.impact else None
    stalled = _stalled_blocks() if (cfg.kind == "blk" and cfg.skip_stalled) else set()

    first = next(r for r in rows if "bids" in r)
    mid0 = 0.5 * (first["bid"] + first["ask"])
    if inv is None:
        inv = Inventory(bucket_usd, mid0)
    first_transfer = len(inv.transfers)
    equity0 = inv.usdt_total() + inv.pop_total() * mid0 if not inv.unbounded else 0.0
    trades: list[Trade] = []
    stats = {"candidates": 0, "no_net_liquidity": 0, "below_floor": 0, "no_landing": 0,
             "inv_blocked": 0, "inv_truncated": 0, "inv_below_floor": 0}
    inv_pnl = 0.0
    inv_path = []  # (t, cumulative inventory P&L)
    last_mid = mid0
    for i, row in enumerate(rows):
        t0 = row["t"]
        mid = 0.5 * (row["bid"] + row["ask"])
        if not inv.unbounded:
            inv_pnl += inv.pop_total() * (mid - last_mid)
            inv_path.append((t0, inv_pnl))
        last_mid = mid
        inv.settle(t0)
        inv.rebalance(t0, mid)
        if "bids" not in row:
            continue
        if stalled and row["block"] in stalled:
            continue
        if mem is not None:
            mem.observe("asks", row["asks"], t0)
            mem.observe("bids", row["bids"], t0)
        if cfg.sizing == "engine" and cfg.use_recorded_side and not row["side"]:
            continue
        if "dex_slip_bps" not in row:
            continue
        stats["candidates"] += 1
        P0 = row["spot"]
        B0 = row["bridge"]
        Rb = depth_tokens(row, rp.fd)
        adj0 = imp.at(t0, include_pending=True) if imp is not None else 0.0
        P0a = P0 * math.exp(adj0)
        ref0 = P0a * B0
        asks = mem.net("asks", row["asks"]) if mem is not None else [(p, s, s) for p, s in row["asks"]]
        bids = mem.net("bids", row["bids"]) if mem is not None else [(p, s, s) for p, s in row["bids"]]

        # the paying bucket caps the CEX walk
        cap_bid = min(cfg.cap_usd, inv.bal["K_usdt"] / (1 + rp.fc))
        side = None
        taken, usd, base = [], 0.0, 0.0
        cands = []
        if cfg.sizing == "engine":
            spread = _spread_bps(row, rp, cfg) / 1e4
            lim_bid = ref0 * (1 - spread)
            lim_ask = ref0 * (1 + spread)
            t_b, u_b, q_b = _walk_engine(asks, "asks", lim_bid, cfg.cap_usd)
            t_a, u_a, q_a = _walk_engine(bids, "bids", lim_ask, cfg.cap_usd)
            if t_b:
                cands.append(("bid", t_b))
            elif t_a:
                cands.append(("ask", t_a))
        else:
            m = cfg.opt_margin_bps / 1e4
            t_b, u_b, q_b = _walk_optimal(asks, "asks", P0a, B0, Rb, rp, m, cfg.cap_usd)
            t_a, u_a, q_a = _walk_optimal(bids, "bids", P0a, B0, Rb, rp, m, cfg.cap_usd)
            best = None
            if t_b:
                best = ("bid", t_b, _pnl_bid(t_b, u_b, q_b, P0a, B0, Rb, rp, cfg.gas)[0])
            if t_a:
                d = _pnl_ask(t_a, u_a, q_a, P0a, B0, Rb, rp, cfg.gas)[0]
                if best is None or d > best[2]:
                    best = ("ask", t_a, d)
            if best is not None:
                cands.append((best[0], best[1]))
        if not cands:
            stats["no_net_liquidity"] += 1
            continue
        side, full = cands[0]
        full_base = sum(q for _, q, _ in full)
        if side == "bid":
            # K_usdt pays the CEX leg, C_pop delivers to the pool
            by_usd, _, bq = _truncate_usd(full, cap_bid)
            base_max = min(bq, inv.bal["C_pop"])
        else:
            qmax_chain = _chain_buy_max(inv.bal["C_usdt"] - cfg.gas, P0a * B0, Rb, rp.fd)
            base_max = min(full_base, inv.bal["K_pop"], qmax_chain)
        if base_max <= 1e-9:
            # a walk over memory-netted dust is not an inventory block
            stats["below_floor" if full_base <= 1e-9 else "inv_blocked"] += 1
            continue
        taken, usd, base = _truncate(full, base_max)
        truncated = base < full_base * (1 - 1e-9)
        if side == "bid":
            decided, fees = _pnl_bid(taken, usd, base, P0a, B0, Rb, rp, cfg.gas)
        else:
            decided, fees = _pnl_ask(taken, usd, base, P0a, B0, Rb, rp, cfg.gas)
        if decided < cfg.floor:
            stats["inv_below_floor" if truncated else "below_floor"] += 1
            continue
        if truncated:
            stats["inv_truncated"] += 1
        if cfg.kind == "sec":
            j = bisect.bisect_left(times, t0 + cfg.latency - cfg.lat_tolerance, lo=i + 1)
        else:
            j = bisect.bisect_left(blocks, row["block"] + int(cfg.latency), lo=i + 1)
        if j >= len(rows):
            stats["no_landing"] += 1
            continue
        land = rows[j]
        tl = land["t"]
        P1a = land["spot"] * math.exp(imp.at(tl, include_pending=False) if imp is not None else 0.0)
        if side == "bid":
            delivered, _ = _pnl_bid(taken, usd, base, P1a, B0, Rb, rp, cfg.gas)
            dlog = impact_sell(base, Rb, rp.fd)
            proceeds = dex_sell_out(base, P1a, Rb, rp.fd) * B0
            inv.bal["K_usdt"] -= usd * (1 + rp.fc)
            inv.bal["K_pop"] += base
            inv.bal["C_pop"] -= base
            inv.bal["C_usdt"] += proceeds - cfg.gas
        else:
            delivered, _ = _pnl_ask(taken, usd, base, P1a, B0, Rb, rp, cfg.gas)
            dlog = impact_buy(base, P1a, Rb, rp.fd)
            cost = dex_buy_in(base, P1a, Rb, rp.fd) * B0
            inv.bal["K_pop"] -= base
            inv.bal["K_usdt"] += usd * (1 - rp.fc)
            inv.bal["C_usdt"] -= cost + cfg.gas
            inv.bal["C_pop"] += base
        inv.note()
        trades.append(Trade(
            t=t0, side=side, notional=usd, base=base, levels=len(taken), decided=decided,
            delivered=delivered, drift_bps=(land["spot"] / P0 - 1) * 1e4, p0=P0a, p1=P1a, t_land=tl,
            exhausted10=False, fees_usd=fees, gas=cfg.gas, impact_bps=dlog * 1e4,
        ))
        if mem is not None:
            mem.consume("asks" if side == "bid" else "bids", taken, t0)
        if imp is not None:
            imp.add(tl, dlog)
    if mem is not None:
        stats.update({f"mem_{k}": v for k, v in mem.stats.items()})
    out = {"trades": trades, "stats": stats, "inv": inv, "inv_pnl": inv_pnl, "inv_path": inv_path,
           "mid0": mid0, "mid_end": last_mid, "equity0": equity0, "first_transfer": first_transfer}
    if not inv.unbounded:
        out["equity_end"] = inv.usdt_total() + inv.pop_total() * last_mid
    return out


def _truncate_usd(taken, usd_max: float):
    """Keep the best levels up to usd_max dollars of CEX notional."""
    out, usd, base = [], 0.0, 0.0
    for p, q, raw in taken:
        room = usd_max - usd
        if room <= 1e-12:
            break
        qq = min(q, room / p)
        out.append((p, qq, raw))
        usd += qq * p
        base += qq
    return out, usd, base

