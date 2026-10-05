"""Step 6: the multi-route trader -- funded routes traded, inventory kept, unattended.

``scripts/multi_trade.py`` builds the pieces (and arms them through
``arming_gate``); this module runs them.  Every ten minutes the allocator turns
the scanner's latest list into target holdings (``arbsim.multi.allocator``);
every minute the funds are put where the targets say -- inventory bought or
sold on KuCoin, gas and KCS kept above their floors, the router approved,
one rotation transfer at a time (``arbsim.multi.transfers``); and every
second the live decision is taken on every funded route with the scanner's
own code (``Scanner.decide_routes``).  The best trade of the second is
carried out by that route's ``LiveLoop.cycle``: the single-route path
unchanged -- the journal, ``cycle_start`` on the audit log, ``CycleRunner``
(swap first, then one IOC), reconciliation of both venues, the KCS fee as
paid.  One cycle in flight at a time, since the wallet has one nonce.

Shared across routes: the rails (one daily loss limit, the caps, ``KILL``),
the wallet, the KuCoin balances, one journal with the route on every event.
A route whose token or USDT has a transfer on its way is not traded until
it is credited, so a reconciliation never meets money in transit.

It runs until stopped: Ctrl+C, the ``KILL`` file, the daily loss limit --
realised, or the whole portfolio's fall over the UTC day, price moves
included -- or a halt (a reconciliation mismatch, an exposed swap, an
uncertain transfer), which waits for the owner (``scripts/live_status.py``).
"""

from __future__ import annotations

import asyncio
import statistics
import time
from collections import deque
from dataclasses import asdict, dataclass, field, replace
from decimal import ROUND_FLOOR, Decimal
from pathlib import Path

from ..live import journal
from ..live.cycle import Direction, matched_size
from ..live.evm_trade import SwapPlan, UnsafePlan, current_fees
from ..live.journal import Tape, record_neighbours
from ..live.kucoin_trade import (
    FUNDING,
    OrderRejected,
    OrderUncertain,
    format_decimal,
    new_client_oid,
    to_decimal,
)
from ..live.once import cycle_prices, gas_budget_wei, units_from_raw
from ..live.runner import LiveLoop, PortfolioSnapshot, Settings, decompose, funding_problem
from .allocator import AllocParams, allocate, plan_lines, test_selection
from .multicall import MULTICALL3, Call, multicall
from .transfers import (
    CONFIRMED,
    DEPOSIT,
    FAILED,
    REHEARSED,
    SENDING,
    SENT,
    UNCERTAIN,
    CurrencyFacts,
    Intent,
    SideTarget,
    rotation,
    track_lows,
)
from .universe import USDT_BSC

SELECTOR_BALANCE_OF = "0x70a08231"
SELECTOR_GET_ETH_BALANCE = "0x4d2301cc"
"""``getEthBalance(address)`` on Multicall3: the chain's own coin, in the same
call as the tokens, so every wallet balance is read at one block."""
IN_TRANSIT = (SENDING, SENT, CONFIRMED, UNCERTAIN)
LATENCY_SAMPLES = 20
TRANSFER_BACKOFF_S = 1800.0
"""A currency whose transfer failed is tried again after this."""
USDT_WITHDRAW_FEE = 1.0
"""KuCoin's USDT withdrawal fee on BEP20 (read live on 2026-10-02); the
trader reads it again from KuCoin's quotas at each allocation when it can."""
UNKNOWN_FEE_USD = 1.0
DEPOSIT_GAS = 52_008
"""Gas of an ERC-20 transfer to KuCoin's deposit address (a USDT deposit,
rehearsed on 2026-10-02)."""
TEST_HOLD_S = 3 * 3600.0
"""A ``--test-top`` route is held at least this long before the list may
replace it: a switch costs a sale, a purchase and a withdrawal ($1-3)."""
MOVE_BACK_WAIT_S = 2 * 3600.0
"""How long a refund or a moved shortfall is waited for in Funding."""
FLOOR_ORDER_USD = 5.0
"""The smallest purchase of BNB for gas or KCS for fees: their floats are a
few dollars, so a trade's worth (``--min-trade``) is the wrong floor -- at
$40 it bought $40 of BNB for a $3 float (the review of 9d26bb3)."""
UNWIND_MIN_USD = 1.0
"""What a route no longer funded still holds is sold on KuCoin, or sent back
from the wallet, down to this; under it the route is dust and leaves
(``prune_held``).  A trade's worth ($10) left $1-10 remainders for good."""
TARGET_MOVE_USD = 1.0
"""A route's target that moves by less is the same target: a test route's
follows its withdrawal fee's dollar value, cents every list (on 2026-10-03
a one-cent move counted as a new plan and bought $1.24 of SUP at a 9%
spread)."""
UNPRICED_ROUNDS = 10
"""Funds rounds (minutes) a holding in play may go without a price before
the trader halts: the daily loss limit must not quietly stop counting."""


@dataclass
class TraderSettings:
    capital_usd: float
    max_trade_usd: float = 50.0
    margin_bps: float = 25.0
    min_profit_usd: float = 0.01
    slippage_bps: int = 50
    cooldown_s: float = 10.0
    observe_s: float = 5.0
    allocate_every_s: float = 600.0
    """Every list the scanner writes (10 minutes); the switching rule keeps it from churning."""
    funds_every_s: float = 60.0
    patience_s: float = 600.0
    max_transfer_usd: float = 100.0
    max_daily_loss_usd: float = 10.0
    max_cycles: int = 0
    """0: no limit (the default, unattended)."""
    until: float = float("inf")
    approval_cycles: int = 10
    list_max_age_s: float = 3 * 3600.0
    kcs_discount: float = 0.2
    min_trade_usd: float = 10.0
    test_routes: tuple[str, ...] = ()
    """Route ids funded at their smallest whatever their score (``--test-route``):
    a test of the machinery with real money."""
    test_top: int = 0
    """``--test-top N``: the N best-ranked tradable routes that made money on
    paper, funded at their smallest whatever their hurdle, re-chosen at
    every allocation as the list changes (``allocator.test_selection``)."""


def targets_moved(new: dict[str, float], old: dict[str, float]) -> set[str]:
    """The targets an allocation sets anew: those added, and those moved by
    ``TARGET_MOVE_USD`` or more since they were last set."""
    return {k for k, v in new.items() if k not in old or abs(v - old[k]) >= TARGET_MOVE_USD}


def _word(address: str) -> str:
    return address.lower().removeprefix("0x").rjust(64, "0")


class WalletReader:
    """The wallet's balances of every currency in play, at one block, never
    older than the last block a swap of ours was mined in (public nodes lag
    one another: three "latest" reads once mixed two heights, 2026-10-01)."""

    def __init__(self, rpc, wallet: str, chain: str = "bsc") -> None:
        self.rpc, self.wallet, self.chain = rpc, wallet, chain
        self.min_block = 0

    async def read(self, tokens: dict[str, tuple[str, int]], attempts: int = 4) -> dict[str, Decimal]:
        """``tokens`` is symbol -> (contract, decimals); BNB is always read."""
        symbols = sorted(tokens)
        calls = [Call(MULTICALL3, SELECTOR_GET_ETH_BALANCE + _word(self.wallet))] + [
            Call(tokens[s][0], SELECTOR_BALANCE_OF + _word(self.wallet)) for s in symbols]
        last: Exception | None = None
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(0.5)
            try:
                block, answers = await multicall(self.rpc, self.chain, calls)
            except Exception as exc:  # noqa: BLE001 - asked again
                last = exc
                continue
            if block < self.min_block:
                last = RuntimeError(f"the node is at block {block}, our last swap was in {self.min_block}")
                continue
            out = {"BNB": units_from_raw(int(answers[0][1], 16), 18)}
            for symbol, (ok, data) in zip(symbols, answers[1:]):
                if not ok:
                    raise RuntimeError(f"balanceOf failed for {symbol}")
                out[symbol] = units_from_raw(int(data, 16), tokens[symbol][1])
            return out
        raise RuntimeError(f"the wallet's balances could not be read: {last}")


class RouteVenues:
    """What ``LiveLoop.cycle`` reads, for one route, from the trader's shared
    venues: the route's own balances (both venues, its token, USDT, BNB,
    KCS), the prices of the currencies its costs are paid in, the tape."""

    def __init__(self, trader: "MultiTrader", spec: dict) -> None:
        self.trader, self.spec = trader, spec
        self.symbol = spec["symbol"]
        self.base = spec["base"]

    def keys(self) -> list[str]:
        return [f"wallet {self.base}", "wallet USDT", "wallet BNB", f"kucoin {self.base}", "kucoin USDT",
                "kucoin KCS"]

    async def balances(self) -> dict[str, Decimal]:
        everything = await self.trader.read_balances()
        return {k: everything.get(k, Decimal(0)) for k in self.keys()}

    def prices(self) -> dict[str, float]:
        return self.trader.prices()

    def tape(self) -> Tape:
        s = self.spec
        return Tape(self.trader.books, self.symbol, self.trader.rpc, s["chain"], s["pool"], s["base_address"],
                    s["quote_address"])

    async def neighbours(self, block: int, tx_hash: str) -> None:
        await record_neighbours(self.trader.rpc, self.spec["chain"], self.spec["pool"], block, tx_hash)

    def note_block(self, block: int) -> None:
        self.trader.wallet.min_block = max(self.trader.wallet.min_block, int(block or 0))

    async def hedge_preview(self, opp) -> dict:
        cex = self.trader.cex
        if cex.armed:
            return {"skipped": "armed: a preview would be a real order"}
        side = "sell" if opp.direction == Direction.BUY_DEX_SELL_CEX else "buy"
        try:
            order = await cex.place_limit_ioc(self.symbol, side, opp.priced.size, opp.limit,
                                              client_id=new_client_oid())
        except OrderRejected as exc:
            return {"refused": str(exc)}
        return {"dry": order.dry, "body": order.request.body if order.request else ""}


@dataclass
class MultiSummary:
    started_at: float = field(default_factory=time.time)
    cycles: int = 0
    sent: int = 0
    complete: int = 0
    exposed: int = 0
    refused: int = 0
    unfunded: int = 0
    pnl_usd: float = 0.0
    fee_correction_usd: float = 0.0
    allocations: int = 0
    orders: int = 0
    transfers: int = 0
    refill_skipped: int = 0
    """Signals not taken because they earn less than the transfer they use up."""
    stopped: str = ""
    by_route: dict = field(default_factory=dict)

    def line(self) -> str:
        return (f"{self.cycles} cycles ({self.sent} sent, {self.complete} complete, {self.exposed} exposed), "
                f"{self.refused} refused, {self.unfunded} signals not funded, {self.refill_skipped} not worth "
                f"their refill, {self.orders} inventory orders, "
                f"{self.transfers} transfers; P&L ${self.pnl_usd:,.2f} as booked, "
                f"${self.pnl_usd + self.fee_correction_usd:,.2f} with the fees as paid")


class MultiTrader:
    """``await MultiTrader(...).run()``; every piece handed in already built."""

    def __init__(self, *, store, decider, cycle_runner, cex, evm, rpc, books, executor, rails, config,
                 settings: TraderSettings, armed: bool, wallet_address: str, live_dir: Path,
                 clock=time.time, sleep=asyncio.sleep, out=print,
                 simulated_kucoin: dict[str, Decimal] | None = None, value_holdings: bool = True,
                 read_tickers=None) -> None:
        self.store, self.decider, self.cycle_runner = store, decider, cycle_runner
        self.cex, self.evm, self.rpc, self.books, self.executor = cex, evm, rpc, books, executor
        self.rails, self.config, self.settings, self.armed = rails, config, settings, armed
        self.wallet_address, self.live_dir = wallet_address, Path(live_dir)
        self.clock, self.sleep, self.out = clock, sleep, out
        self.simulated_kucoin = simulated_kucoin
        """A dry run without a KuCoin key: the Trading account taken to hold
        this, and no transfer attempted (each needs the key)."""
        self.value_holdings = value_holdings
        """False for a dry run on a simulated wallet (state overrides): its
        holdings are not money, and are not valued or journalled."""
        self.dry_moves: dict[str, Decimal] = {}
        """Unarmed: what the dry orders and rehearsed transfers would have
        moved, laid over the balances read, so a dry run goes through the
        whole sequence once (inventory, KCS, gas, transfers, approvals) rather
        than asking for the same order every round."""
        self.wallet = WalletReader(rpc, wallet_address)
        self.summary = MultiSummary(started_at=clock())
        self.plan = None
        self.funded: dict[str, object] = {}
        self.specs: dict[str, dict] = {}
        self.loops: dict[str, LiveLoop] = {}
        self.busy_until: dict[str, float] = {}
        self.low_since: dict[str, float] = {}
        self.approved: set[tuple[str, str]] = set()
        self.tickers: dict[str, dict] = {}
        self.read_tickers = read_tickers
        """``async () -> {symbol: ticker}``: KuCoin's tickers, read every
        minute, so every currency in play has a price without a book."""
        self.ticker_mids: dict[str, float] = {}
        self.last_marks: dict[str, float] = {}
        self.unpriced_rounds = 0
        self.usdt_withdraw_fee = USDT_WITHDRAW_FEE
        self._fee_read = 0.0
        self.refill_noted: dict[str, float] = {}
        self.funds_ran = False
        """No cycle before the first funds round: the day's loss limit must
        have been looked at once (a restart after a halt may still be down)."""
        self.backoff: dict[str, float] = {}
        """Currency -> when a transfer of it may be tried again, after one failed."""
        self.stuck: dict[str, str] = {}
        self.held_routes: set[str] = set(store.meta("held_routes") or []) if armed else set()
        """Routes once funded whose tokens are still held: read, valued and
        wound down (sold or sent back) until only dust is left."""
        self.gas_price_wei = 50_000_000
        self.stop_requested = False
        self.in_flight = False
        self.latencies: deque = deque(maxlen=LATENCY_SAMPLES)
        self.day = ""
        self.day_start_value: float | None = None
        self._last_allocation = 0.0
        self._last_funds = 0.0
        self._fresh: set[str] = set()
        """Targets set anew whose sides the rotation has not yet looked at:
        route ids, "float" (the USDT floats), "gas".  A low side of theirs
        skips the rotation's patience, once."""
        self._placing: set[str] = set(store.meta("placing") or []) if armed else set()
        """Routes set anew whose inventory is not yet within $1 of its
        target: topped up from $1, not from a trade's worth.  Kept (armed)
        across restarts with ``_last_targets``: after a restart a held route
        is not new, and a price wiggle waits for a trade's worth."""
        self.first_snapshot: PortfolioSnapshot | None = None
        self._last_targets: dict[str, float] = dict(store.meta("last_targets") or {}) if armed else {}
        self.test_since: dict[str, float] = dict(store.meta("test_since") or {}) if armed else {}
        """Test route -> when it was first funded: held at least TEST_HOLD_S."""
        self.last_snapshot: PortfolioSnapshot | None = None

    # -- prices and balances ------------------------------------------------------------

    def mid(self, symbol: str) -> float:
        got = self.books.book(symbol)
        return got[0].mid_price if got is not None and got[0].is_valid else 0.0

    def prices(self) -> dict[str, float]:
        """Dollars per unit of what a cycle's costs are paid in: BNB and KCS
        from their books (their tickers when a book is missing), USDT 1."""
        prices = cycle_prices(self.tickers, "BNB", "USDT")
        for currency in ("BNB", "KCS"):
            mid = self.mid(f"{currency}-USDT")
            if mid > 0:
                prices[currency] = mid
        return prices

    def mark(self, currency: str) -> float:
        """Dollars per unit: USDT 1; the KuCoin book's mid; the ticker's;
        the last mark seen (a book gone quiet); 0 when never priced."""
        if currency in ("USDT", "USDC"):
            return 1.0
        price = self.mid(f"{currency}-USDT") or self.ticker_mids.get(currency, 0.0)
        if price > 0:
            self.last_marks[currency] = price
            return price
        return self.last_marks.get(currency, 0.0)

    def in_play(self) -> set[str]:
        """The currencies the system manages: USDT, gas, fees, and the tokens
        of the routes funded or still held.  Anything else on either venue
        (a promotion's coin, the owner's own holdings) is not its money."""
        return {"USDT", "BNB", "KCS"} | {spec["base"] for spec in self.specs.values()}

    def funded_bases(self) -> set[str]:
        return {self.specs[rid]["base"] for rid in self.funded if rid in self.specs}

    def tokens(self) -> dict[str, tuple[str, int]]:
        """Every token the wallet may hold: the funded routes', those still
        held from earlier funding, and USDT."""
        out = {"USDT": (USDT_BSC, 18)}
        for spec in self.specs.values():
            out[spec["base"]] = (spec["base_address"], int(spec["base_decimals"]))
        return out

    async def read_balances(self) -> dict[str, Decimal]:
        """Both venues, every currency in play: ``wallet X`` at one block,
        ``kucoin X`` the Trading account's available, ``kucoin KCS`` with the
        Funding account's (KuCoin may take the fee's KCS from either), and
        ``funding X`` the Funding account's own."""
        held = {f"wallet {k}": v for k, v in (await self.wallet.read(self.tokens())).items()}
        if self.simulated_kucoin is not None:
            trading, funding = dict(self.simulated_kucoin), {}
        else:
            trading = await self.cex.balances()
            funding = await self.cex.balances(FUNDING)
        for currency, amount in trading.items():
            held[f"kucoin {currency}"] = amount
        for currency, amount in funding.items():
            held[f"funding {currency}"] = amount
        held["kucoin KCS"] = trading.get("KCS", Decimal(0)) + funding.get("KCS", Decimal(0))
        if not self.armed:
            for key, moved in self.dry_moves.items():
                held[key] = held.get(key, Decimal(0)) + moved
        return held

    def dry_move(self, key: str, amount: Decimal) -> None:
        self.dry_moves[key] = self.dry_moves.get(key, Decimal(0)) + amount

    def transit(self) -> dict[str, Decimal]:
        """Money that has left one venue and not reached the other: a
        withdrawal leaves KuCoin's balance when it is accepted, a deposit the
        wallet when it is mined."""
        out: dict[str, Decimal] = {}
        for t in self.executor.open_transfers():
            if t["status"] in (SENT, CONFIRMED):
                out[t["currency"]] = out.get(t["currency"], Decimal(0)) + to_decimal(t["amount"])
        return out

    def snapshot(self, balances: dict[str, Decimal],
                 transit: dict[str, Decimal] | None = None) -> PortfolioSnapshot:
        """Every currency in play on both venues (wallet, Trading, Funding)
        and in transit between them, summed, each at its mark (``mark``).  A
        currency never priced is marked 0 and listed as unpriced."""
        play = self.in_play()
        holdings: dict[str, Decimal] = {k: v for k, v in (transit or {}).items() if k in play}
        for key, amount in balances.items():
            if key == "funding KCS":
                continue  # the Funding account's KCS is already in "kucoin KCS"
            currency = key.split(" ", 1)[1]
            if currency in play:
                holdings[currency] = holdings.get(currency, Decimal(0)) + amount
        marks = {currency: self.mark(currency) for currency in holdings}
        return PortfolioSnapshot(t=self.clock(), holdings=holdings, marks=marks, token_mark_source="KuCoin mid")

    def portfolio_value(self, balances: dict[str, Decimal]) -> float:
        """Every holding in play, money in transit included, at its mark."""
        return self.snapshot(balances, self.transit()).value

    def value_the_portfolio(self, balances: dict[str, Decimal],
                            transit: dict[str, Decimal] | None = None) -> PortfolioSnapshot | None:
        """One snapshot a minute in the journal (the report chains them: what
        the prices did to the holdings, minute by minute), the first and the
        latest kept for the session's own split; returned for the day's
        loss limit.  None for a dry run on simulated holdings."""
        if not self.value_holdings:
            return None
        transit = self.transit() if transit is None else transit
        snap = self.snapshot(balances, transit)
        if self.first_snapshot is None and snap.value < 0.9 * self.settings.capital_usd:
            self.out(f"  the holdings on both venues are worth ${snap.value:,.2f}, less than the "
                     f"${self.settings.capital_usd:,.2f} of --capital: deposit USDT to KuCoin's Trading account, "
                     "or lower --capital (the plan's purchases and transfers wait for the money)")
            journal.event("capital_short", value_usd=round(snap.value, 2), capital=self.settings.capital_usd)
        self.first_snapshot = self.first_snapshot or snap
        self.last_snapshot = snap
        journal.event("portfolio", **snap.as_dict(), transit={k: str(v) for k, v in transit.items()},
                      armed=self.armed)
        return snap

    # -- stops ---------------------------------------------------------------------------

    def stop_reason(self) -> str:
        if self.stop_requested:
            return "stopped by the operator (Ctrl+C)"
        halted, why = self.rails.is_halted()
        if halted:
            return f"halted: {why}"
        if self.settings.max_cycles and self.summary.cycles >= self.settings.max_cycles:
            return f"{self.summary.cycles} cycles done (--max-cycles)"
        if self.clock() >= self.settings.until:
            return "the session's time is up (--hours)"
        return ""

    def watch_the_day(self, snap: PortfolioSnapshot) -> None:
        """The daily loss limit on the whole portfolio, price moves and money
        in transit included: its value at the start of the UTC day against
        now.  The day's start is kept in the state file (armed), so a
        restart after a halt does not begin a new budget.  A holding that
        cannot be priced skips a round; ten in a row halt, so the limit never
        quietly stops counting."""
        unpriced = sorted(c for c, q in snap.holdings.items() if q and not snap.marks.get(c))
        if unpriced:
            self.unpriced_rounds += 1
            journal.event("unpriced", currencies=unpriced, rounds=self.unpriced_rounds)
            if self.unpriced_rounds >= UNPRICED_ROUNDS:
                self.rails.halt(f"the portfolio cannot be valued: no price for {', '.join(unpriced)} for "
                                f"{self.unpriced_rounds} rounds, so the daily loss limit cannot be watched")
            return
        self.unpriced_rounds = 0
        value = snap.value
        today = time.strftime("%Y-%m-%d", time.gmtime(self.clock()))
        if today != self.day:
            kept = self.store.meta("day_start") if self.armed else None
            if isinstance(kept, dict) and kept.get("day") == today:
                self.day, self.day_start_value = today, float(kept["value"])
                self.out(f"  the day began at ${self.day_start_value:,.2f} (kept from an earlier session today)")
            else:
                # A transfer is never counted twice at the start: a withdrawal
                # KuCoin reports done is credited in the same look, and a
                # deposit KuCoin credits is seen before the balances are read.
                self.day, self.day_start_value = today, value
                if self.armed:
                    self.store.set_meta("day_start", {"day": today, "value": value})
                journal.event("day_start", value_usd=round(value, 4))
                return
        fall = (self.day_start_value or value) - value
        if fall >= self.settings.max_daily_loss_usd:
            self.rails.halt(f"the portfolio fell ${fall:,.2f} today (${self.day_start_value:,.2f} -> "
                            f"${value:,.2f}), price moves included: the daily loss limit is "
                            f"${self.settings.max_daily_loss_usd:,.2f}")

    # -- the allocation -----------------------------------------------------------------------

    def allocate(self, now: float) -> None:
        """Target holdings from the scanner's latest list."""
        t, rows = self.store.latest_scores()
        if not rows or now - t > self.settings.list_max_age_s:
            self.out(f"  the scanner's list is {'missing' if not rows else f'{(now - t) / 60:.0f} min old'}: "
                     "no new funding until it is fresh")
            return
        current = {k: float(v) for k, v in (self.store.meta("funded") or {}).items()}
        params = AllocParams(max_trade_usd=self.settings.max_trade_usd, min_trade_usd=self.settings.min_trade_usd,
                             max_transfer_usd=self.settings.max_transfer_usd)
        held_tests = {rid for rid, e in self.funded.items() if getattr(e, "forced", False)} | set(self.test_since)
        locked = {rid for rid, since in self.test_since.items() if now - since < TEST_HOLD_S}
        chosen = (test_selection(rows, self.settings.test_top, held_tests, params, locked=locked)
                  if self.settings.test_top else [])
        plan = allocate(rows, self.settings.capital_usd, params, current=current,
                        forced=frozenset(self.settings.test_routes) | frozenset(chosen))
        self.plan = plan
        self.funded = {e.route_id: e for e in plan.funded}
        routes = self.store.routes()
        held = set(current) | set(self.funded) | self.held_routes
        self.specs = {rid: routes[rid] for rid in held if rid in routes}
        self.held_routes = set(self.specs)
        if self.armed:
            self.store.set_meta("held_routes", sorted(self.held_routes))
        self.decider.load([routes[rid] for rid in self.funded if rid in routes])
        if self.armed:
            # What is funded is real holdings: the scanner scores those routes
            # without a setup cost and the next allocation switches from them.
            # A dry run holds nothing, so it writes neither.
            self.store.set_meta("capital", self.settings.capital_usd)
            self.store.set_meta("funded", {e.route_id: e.token_usd for e in plan.funded})
        self.summary.allocations += 1
        targets = {e.route_id: e.token_usd for e in plan.funded}
        targets.update({"float:wallet": plan.usdt_wallet_usd, "float:kucoin": plan.usdt_kucoin_usd,
                        "gas": plan.gas_usd})
        moved = targets_moved(targets, self._last_targets)
        # new targets: a side short of them is funded now, not after the
        # patience that waits for trading to refill a side for free -- theirs
        # only: a route whose target stayed keeps its patience and its $10
        # top-up whatever another route does
        self._fresh = (self._fresh | {"float" if k.startswith("float:") else k for k in moved}) & (
            set(self.funded) | {"float", "gas"})
        self._placing = (self._placing | moved) & set(self.funded)
        self._last_targets = {k: targets[k] if k in moved else self._last_targets[k] for k in targets}
        if self.armed:
            self.store.set_meta("last_targets", self._last_targets)
            self.store.set_meta("placing", sorted(self._placing))
        # each test route's first funding, kept (armed) across restarts
        tests_now = {e.route_id for e in plan.funded if e.forced}
        self.test_since = {rid: self.test_since.get(rid, now) for rid in tests_now}
        if self.armed:
            self.store.set_meta("test_since", self.test_since)
        lines = plan_lines(plan)
        journal.event("allocation", capital=self.settings.capital_usd, note=plan.note, token_usd=plan.token_usd,
                      idle_usd=plan.idle_usd, funded={e.route_id: asdict(e) for e in plan.funded},
                      switches=plan.switches, kept=plan.kept)
        self.out("\n".join(lines))

    # -- the funds ------------------------------------------------------------------------------

    async def manage_funds(self, now: float) -> None:
        """One round: transfers followed, inventory bought or sold, gas and
        KCS above their floors, approvals, then at most one new transfer."""
        self.in_flight = True  # a second Ctrl+C waits for the round: it may be sending money
        try:
            await self._manage_funds(now)
        finally:
            self.in_flight = False

    async def _manage_funds(self, now: float) -> None:
        if self.simulated_kucoin is None and self.armed:
            await self.executor.advance_all()
            self.note_transfer_blocks()
        if self.simulated_kucoin is None and now - self._fee_read >= 1800.0:
            # KuCoin's USDT withdrawal fee, which every refill decision weighs
            self._fee_read = now
            try:
                quotas = await self.executor.funds.quotas("USDT")
                self.usdt_withdraw_fee = float(quotas.get("withdrawMinFee") or self.usdt_withdraw_fee)
            except (OrderRejected, OrderUncertain, AttributeError, TypeError, ValueError):
                pass
        balances = await self.read_balances()
        transit = self.transit()
        snap = self.value_the_portfolio(balances, transit)
        if snap is not None:
            self.watch_the_day(snap)
            # trading waits until the day has really been compared: an
            # unpriced round returns before it
            if self.day == time.strftime("%Y-%m-%d", time.gmtime(self.clock())):
                self.funds_ran = True
        else:
            self.funds_ran = True  # simulated holdings: nothing to value
        if self.rails.is_halted()[0]:
            return
        self.prune_held(balances)
        if self.armed and self.simulated_kucoin is None and await self.move_backs(balances, now):
            return
        if await self.sweep_funding(balances):
            return  # the balances have changed
        if await self.inventory_orders(balances):
            return  # one order a round: the balances have changed
        if await self.floors(balances):
            return
        await self.approvals()
        if self.simulated_kucoin is None:
            await self.rotate(balances, now)
            self.note_transfer_blocks()
        if self.rails.is_halted()[0]:
            return
        # what no route funds any more is sold last: a thin book sells it a
        # little each round, and a funded route's refills and gas must not
        # wait for it (the review of 671fb50)
        await self.wind_down(balances)

    async def move_backs(self, balances: dict[str, Decimal], now: float) -> bool:
        """Money a withdrawal left in Funding goes back to Trading, where the
        hedges and the inventory are counted from: the shortfall it moved
        there (even when that move had no clear answer), or KuCoin's refund
        of a withdrawal it failed.  As much as Funding holds, up to what is
        due, once per transfer; the owner's own Funding holdings are never
        touched.  Nothing arrived within two hours: the record is closed."""
        for transfer in self.executor.returns_due():
            currency = transfer["currency"]
            if transfer.get("funding_before") is None:
                self.executor.mark_moved_back(transfer, Decimal(0), "no Funding balance was noted before it: "
                                              "left alone (it may be the owner's)")
                continue
            # a refund already holds what was moved for it: one or the other
            due = to_decimal(transfer.get("refund_expected") or transfer.get("moved_from_trading") or "0")
            # only what Funding holds above its balance before the withdrawal:
            # never the owner's own, and nothing twice (a move back done
            # brings Funding back to that balance)
            above = balances.get(f"funding {currency}", Decimal(0)) - to_decimal(transfer["funding_before"])
            amount = min(due, above)
            if amount <= 0:
                if now - float(transfer.get("updated_at") or now) > MOVE_BACK_WAIT_S:
                    self.executor.mark_moved_back(transfer, Decimal(0), "nothing arrived in Funding within two "
                                                  "hours (a later refund stays there: move it on KuCoin's site)")
                    self.out(f"  withdrawal {transfer['id'][:8]}: nothing came back to Funding in two hours; a "
                             f"later refund of {currency} stays there")
                continue
            try:
                answer = await self.executor.funds.flex_transfer(currency, amount, "MAIN", "TRADE", new_client_oid())
            except (OrderRejected, OrderUncertain) as exc:
                journal.event("move_back", currency=currency, amount=amount, error=str(exc))
                self.out(f"  {amount} {currency} left in Funding by withdrawal {transfer['id'][:8]} could not go "
                         f"back to Trading: {exc} (it counts as held; tried again next round)")
                return False
            self.executor.mark_moved_back(transfer, amount, f"moved back to Trading ({answer.get('orderId', '')})")
            self.out(f"  moved {format_decimal(amount)} {currency} back from Funding to Trading (withdrawal "
                     f"{transfer['id'][:8]} was not sent or KuCoin failed it)")
            return True
        return False

    def due_back(self, currency: str, balances: dict[str, Decimal]) -> Decimal:
        """The trader's own coins in KuCoin's Funding account, by its transfer
        records: what withdrawals moved there or KuCoin refunded, waiting to
        go back to Trading -- as much as Funding holds above its balance
        before them.  The rest of Funding may be the owner's, and is not
        counted as inventory."""
        records = [t for t in self.executor.returns_due()
                   if t["currency"] == currency and t.get("funding_before") is not None]
        if not records:
            return Decimal(0)
        due = sum((to_decimal(t.get("refund_expected") or t.get("moved_from_trading") or "0") for t in records),
                  Decimal(0))
        before = min(to_decimal(t["funding_before"]) for t in records)
        return max(Decimal(0), min(due, balances.get(f"funding {currency}", Decimal(0)) - before))

    def note_transfer_blocks(self) -> None:
        """The wallet is read no older than the latest block a transfer of
        ours was seen mined in (a lagging node would show the wallet before
        it, and the rotation would move the money again)."""
        block = int(getattr(self.executor, "min_block", 0) or 0)
        self.wallet.min_block = max(self.wallet.min_block, block)

    def prune_held(self, balances: dict[str, Decimal]) -> None:
        """A route no longer funded leaves once its token is down to dust
        (under $1 on both venues), or once another funded route holds the
        same token."""
        funded_bases = self.funded_bases()
        gone = set()
        for rid in list(self.held_routes):
            if rid in self.funded:
                continue
            spec = self.specs.get(rid)
            if spec is None or spec["base"] in funded_bases:
                gone.add(rid)
                continue
            base = spec["base"]
            held = sum((balances.get(f"{venue} {base}", Decimal(0)) for venue in ("wallet", "kucoin", "funding")),
                       Decimal(0))
            price = self.mark(base)
            if price > 0 and float(held) * price < 1.0:  # no price: not known to be dust, kept
                gone.add(rid)
        if gone:
            self.held_routes -= gone
            for rid in gone:
                if rid not in self.funded:
                    self.specs.pop(rid, None)
            if self.armed:
                self.store.set_meta("held_routes", sorted(self.held_routes))
            journal.event("routes_wound_down", routes=sorted(gone))

    async def sweep_funding(self, balances: dict[str, Decimal]) -> bool:
        """USDT the owner deposits lands in KuCoin's Funding account; the
        hedges and inventory trade from Trading.  What is there moves across
        (``FlexTransfers``) -- all of it, so an attempt repeated after an
        unclear answer finds nothing left to move, and both are the owner's
        own accounts."""
        if self.simulated_kucoin is not None:
            return False
        busy = {t["currency"] for t in self.executor.open_transfers()}
        # USDT only: what the owner deposits.  Any other coin in Funding may be
        # the owner's own; what a failed withdrawal moved there goes back at
        # once (``rotate``).
        for currency in sorted({"USDT"} - busy):
            amount = balances.get(f"funding {currency}", Decimal(0))
            if amount < 1:
                continue
            try:
                answer = await self.executor.funds.flex_transfer(currency, amount, "MAIN", "TRADE", new_client_oid())
            except (OrderRejected, OrderUncertain) as exc:
                journal.event("funding_sweep", currency=currency, amount=amount, error=f"{type(exc).__name__}: {exc}")
                self.out(f"  {amount} {currency} in KuCoin's Funding account could not be moved to Trading: {exc}")
                continue
            dry = bool(answer.get("dry"))
            journal.event("funding_sweep", currency=currency, amount=amount, dry=dry, answer=answer)
            if dry:
                self.dry_move(f"funding {currency}", -amount)
                self.dry_move(f"kucoin {currency}", amount)
            self.out(f"  moved {format_decimal(amount)} {currency} from KuCoin's Funding account to Trading"
                     + (" [dry]" if dry else ""))
            return True
        return False

    async def ioc(self, symbol: str, side: str, size: Decimal, why: str) -> bool:
        """One IOC on KuCoin at the touch plus the margin, as every order here."""
        got = self.books.book(symbol)
        if got is None or not got[0].is_valid:
            return False
        rules = await self.cex.symbol_rules(symbol)
        book = got[0]
        margin = to_decimal(self.settings.margin_bps) / Decimal(10_000)
        if side == "buy":
            limit = rules.round_price(to_decimal(book.best_ask) * (1 + margin), "buy")
        else:
            limit = rules.round_price(to_decimal(book.best_bid) * (1 - margin), "sell")
        size = rules.round_size(size)
        if rules.refusal(size=size, price=limit):
            return False
        client_oid = new_client_oid()
        journal.event("inventory_order", symbol=symbol, side=side, size=size, limit=limit, why=why,
                      client_oid=client_oid)
        try:
            order = await self.cex.place_limit_ioc(symbol, side, size, limit, client_id=client_oid)
        except OrderRejected as exc:
            journal.event("inventory_order", phase="refused", error=str(exc), client_oid=client_oid)
            return False
        except OrderUncertain as exc:
            self.rails.halt(f"the inventory order {client_oid} ({side} {size} {symbol}) has no clear answer: {exc}")
            return False
        self.summary.orders += 1
        if order.dry:
            base = symbol.split("-")[0]
            sign = 1 if side == "buy" else -1
            self.dry_move(f"kucoin {base}", sign * size)
            self.dry_move("kucoin USDT", -sign * size * limit)
            self.out(f"  inventory: would {side} {format_decimal(size)} {symbol} ({why}) [dry]")
            return True
        fill = await self.cex.confirm_fill(order.order_id, symbol, checks=5, delay=0.5,
                                           matched_size=matched_size(order))
        journal.event("inventory_order", phase="filled", symbol=symbol, side=side, size=fill.size,
                      funds=fill.funds, fee=fill.fee, fee_currency=fill.fee_currency)
        self.out(f"  inventory: {side} {format_decimal(fill.size)} {symbol} for {format_decimal(fill.funds)} USDT "
                 f"({why})")
        return True

    async def inventory_orders(self, balances: dict[str, Decimal]) -> bool:
        """Buy a funded route's shortfall on KuCoin, at most one trade's worth
        an order.  Nothing for a token with a transfer open (what is on its
        way would be bought again).  What a route no longer funded holds is
        sold by ``wind_down``, after the round's transfers."""
        busy = {t["currency"] for t in self.executor.open_transfers()}
        for rid, entry in self.funded.items():
            spec = self.specs.get(rid)
            if spec is None or spec["base"] in busy:
                continue
            base, mid = spec["base"], self.mid(spec["symbol"])
            if mid <= 0:
                continue
            # a token on its way back from Funding is held, not short; the
            # owner's own coins there are not the trader's inventory
            held = (balances.get(f"wallet {base}", Decimal(0)) + balances.get(f"kucoin {base}", Decimal(0))
                    + self.due_back(base, balances))
            short_usd = entry.token_usd - float(held) * mid
            # a route set anew is topped up from $1 until it is within $1 of
            # its target (placing it, however many rounds and partial fills
            # that takes); otherwise only a trade's worth, so a price wiggle
            # does not buy a dollar at a time
            if short_usd < 1.0 and rid in self._placing:
                self._placing.discard(rid)
                if self.armed:
                    self.store.set_meta("placing", sorted(self._placing))
            least = 1.0 if rid in self._placing else self.settings.min_trade_usd
            if short_usd >= least:
                usd = min(short_usd, self.settings.max_trade_usd)
                if float(balances.get("kucoin USDT", Decimal(0))) >= usd * 1.01:
                    if await self.ioc(spec["symbol"], "buy", Decimal(str(usd / mid)),
                                      f"{base} inventory short by ${short_usd:,.2f}"):
                        return True
                    if self.rails.is_halted()[0]:
                        return False
                    # refused (KuCoin's minimum, no book): the next route's turn
        return False

    async def wind_down(self, balances: dict[str, Decimal]) -> bool:
        """Sell what a route no longer funded holds on KuCoin, down to a
        dollar, one order at most a round and at most one trade's worth.
        Nothing sold that a funded route holds, nor a token with a transfer
        open (its sale waits for what is on its way)."""
        busy = {t["currency"] for t in self.executor.open_transfers()}
        funded_bases = self.funded_bases()
        for rid, spec in self.specs.items():
            if rid in self.funded or spec["base"] in funded_bases or spec["base"] in busy:
                continue
            base, mid = spec["base"], self.mid(spec["symbol"])
            held = balances.get(f"kucoin {base}", Decimal(0))
            # down to a dollar: what is left under it is dust (``UNWIND_MIN_USD``)
            if mid > 0 and float(held) * mid >= UNWIND_MIN_USD:
                usd = min(float(held) * mid, self.settings.max_trade_usd)
                if await self.ioc(spec["symbol"], "sell", Decimal(str(usd / mid)), f"{base} is no longer funded"):
                    return True
                if self.rails.is_halted()[0]:
                    return False
        return False

    async def floors(self, balances: dict[str, Decimal]) -> bool:
        """BNB for gas bought on KuCoin for the wallet (the rotation withdraws
        it), KCS for fees bought on KuCoin, when under half their float."""
        if self.plan is None or not self.funded:
            return False
        bnb, kcs = self.prices().get("BNB") or 0.0, self.prices().get("KCS") or 0.0
        busy = {t["currency"] for t in self.executor.open_transfers()}
        if bnb > 0 and "BNB" not in busy:
            wallet_usd = float(balances.get("wallet BNB", Decimal(0))) * bnb
            kucoin_usd = float(balances.get("kucoin BNB", Decimal(0))) * bnb
            if wallet_usd + kucoin_usd < self.plan.gas_usd / 2:
                need = max(FLOOR_ORDER_USD, self.plan.gas_usd - wallet_usd - kucoin_usd)
                return await self.ioc("BNB-USDT", "buy", Decimal(str(need / bnb)), "gas money")
        if kcs > 0:
            held_usd = float(balances.get("kucoin KCS", Decimal(0))) * kcs
            if held_usd < self.plan.kcs_usd / 2:
                need = max(FLOOR_ORDER_USD, self.plan.kcs_usd - held_usd)
                return await self.ioc("KCS-USDT", "buy", Decimal(str(need / kcs)), "KCS for the fees")
        return False

    async def approvals(self) -> None:
        """Each funded route's router may spend the wallet's USDT and token for
        ``approval_cycles`` of its largest trades; topped up below two."""
        for rid, entry in self.funded.items():
            spec = self.specs.get(rid)
            state = self.decider.states.get(rid)
            if spec is None or state is None:
                continue
            mid = self.mid(spec["symbol"])
            if mid <= 0:
                continue
            for token, decimals, usd_per_unit in ((spec["quote_address"], int(spec["quote_decimals"]), 1.0),
                                                  (spec["base_address"], int(spec["base_decimals"]), mid)):
                key = (rid, token.lower())
                if key in self.approved:
                    continue
                units = Decimal(str(entry.max_trade_usd / usd_per_unit))
                amount = int((units * self.settings.approval_cycles).scaleb(decimals).to_integral_value(ROUND_FLOOR))
                other = spec["base_address"] if token == spec["quote_address"] else spec["quote_address"]
                plan = SwapPlan(chain=spec["chain"], dex=spec["dex"], kind=spec["kind"], token_in=token,
                                token_out=other, amount_in_raw=amount, min_out_raw=1, quoted_out_raw=1,
                                recipient=self.wallet_address, fee_bps=spec.get("fee_bps"),
                                pool_factory=spec.get("pool_factory") or "", quote_token=spec["quote_address"],
                                quote_usd=1.0)
                try:
                    router = await self.evm.verified_router(plan)
                    allowance = await self.evm.allowance(spec["chain"], token, router)
                    if allowance >= 2 * amount // self.settings.approval_cycles:
                        self.approved.add(key)
                        continue
                    result = await self.evm.ensure_approval(plan, router)
                except Exception as exc:  # noqa: BLE001 - the route waits for its approval
                    journal.event("approval", route=rid, token=token, error=f"{type(exc).__name__}: {exc}")
                    continue
                journal.event("approval", route=rid, token=token, sent=getattr(result, "sent", None),
                              tx_hash=getattr(result, "tx_hash", None), reason=getattr(result, "reason", None))
                if result is None or getattr(result, "succeeded", False) or not self.armed:
                    self.approved.add(key)
                return  # one approval a round

    def side_targets(self) -> list[SideTarget]:
        """What each currency should hold on each venue: half of a funded
        route's tokens a side, the USDT floats, the wallet's gas."""
        if self.plan is None:
            return []
        targets = []
        for rid, entry in self.funded.items():
            spec = self.specs.get(rid)
            mid = self.mid(spec["symbol"]) if spec else 0.0
            if mid <= 0:
                continue
            half = Decimal(str(entry.token_usd / 2 / mid))
            floor = Decimal(str(entry.max_trade_usd / mid))
            targets.append(SideTarget(spec["base"], half, half, floor, mid, spec["base_address"],
                                      int(spec["base_decimals"]), rid))
        largest = max((e.max_trade_usd for e in self.funded.values()), default=0.0)
        if largest > 0:
            targets.append(SideTarget("USDT", Decimal(str(self.plan.usdt_wallet_usd)),
                                      Decimal(str(self.plan.usdt_kucoin_usd)), Decimal(str(largest)), 1.0,
                                      USDT_BSC, 18, "float"))
        bnb = self.prices().get("BNB") or 0.0
        if bnb > 0 and self.plan.gas_usd > 0:
            targets.append(SideTarget("BNB", Decimal(str(self.plan.gas_usd / bnb)), Decimal(0),
                                      Decimal(str(self.plan.gas_usd / 2 / bnb)), bnb, "", 18, "gas", deposit=False))
        return targets

    async def currency_facts(self, currencies: list[str]) -> dict[str, CurrencyFacts]:
        """KuCoin's word, read now: the withdrawal side from the quotas, the
        deposit side (open or not, minimum, the contract it credits) from the
        currency's own record.  A currency KuCoin will not describe is not
        moved."""
        out = {}
        for currency in currencies:
            try:
                quotas = await self.executor.funds.quotas(currency)
                chain = await self.executor.funds.currency_chain(currency)
            except (OrderRejected, OrderUncertain):
                continue
            out[currency] = CurrencyFacts(
                withdraw_enabled=bool(quotas.get("isWithdrawEnabled")),
                deposit_enabled=chain.get("isDepositEnabled") is True,
                withdraw_fee=to_decimal(str(quotas.get("withdrawMinFee") or "0")),
                withdraw_min=to_decimal(str(quotas.get("withdrawMinSize") or "0")),
                deposit_min=to_decimal(str(chain.get("depositMinSize") or "0")),
                contract=str(chain.get("contractAddress") or "").lower(),
            )
        return out

    def depositable(self, currency: str, token: str, facts: dict[str, CurrencyFacts]) -> str:
        """Why ``currency`` cannot go to KuCoin now, or ""."""
        fact = facts.get(currency)
        if fact is None:
            return f"KuCoin's record of {currency} on BSC is unread"
        if not fact.deposit_enabled:
            return f"KuCoin's deposits of {currency} on BSC are closed"
        if token and fact.contract and fact.contract != token.lower():
            return f"KuCoin credits {currency} from {fact.contract}, not {token}"
        if token and not fact.contract:
            return f"KuCoin names no BSC contract for {currency}"
        return ""

    def returning(self, balances: dict[str, Decimal], busy: set[str],
                  facts: dict[str, CurrencyFacts]) -> Intent | None:
        """A route no longer funded: its wallet tokens go back to KuCoin, to
        be sold there (``wind_down``) -- only when KuCoin will credit
        them (deposits open, its contract, above its minimum), and never a
        token another funded route holds.  When a fresh allocation funds
        nothing, the wallet's USDT goes back too (the owner's choice of
        2026-10-04: everything in one place); its BNB stays, for the gas of
        any transfer."""
        funded_bases = self.funded_bases()
        for rid, spec in self.specs.items():
            base = spec["base"]
            if rid in self.funded or base in busy or base in funded_bases:
                continue
            mid, held = self.mid(spec["symbol"]), balances.get(f"wallet {base}", Decimal(0))
            if mid <= 0 or float(held) * mid < UNWIND_MIN_USD:
                continue
            why = self.depositable(base, spec["base_address"], facts)
            amount = min(held, Decimal(str(self.settings.max_transfer_usd / mid)))
            if not why and amount < facts[base].deposit_min:
                why = f"{format_decimal(amount)} {base} is under KuCoin's deposit minimum {facts[base].deposit_min}"
            if why:
                if self.stuck.get(rid) != why:
                    self.stuck[rid] = why
                    journal.event("not_returned", route=rid, currency=base, reason=why)
                    self.out(f"  {base} in the wallet stays there: {why}")
                continue
            return Intent(DEPOSIT, base, amount, min(self.settings.max_transfer_usd, float(amount) * mid), rid,
                          f"{base} is no longer funded", spec["base_address"], int(spec["base_decimals"]))
        held = balances.get("wallet USDT", Decimal(0))
        if self.plan is None or self.plan.funded or "USDT" in busy or float(held) < UNWIND_MIN_USD:
            return None
        why = self.depositable("USDT", USDT_BSC, facts)
        amount = min(held, Decimal(str(self.settings.max_transfer_usd)))
        if not why and amount < facts["USDT"].deposit_min:
            why = f"{format_decimal(amount)} USDT is under KuCoin's deposit minimum {facts['USDT'].deposit_min}"
        if why:
            if self.stuck.get("USDT") != why:
                self.stuck["USDT"] = why
                journal.event("not_returned", route="", currency="USDT", reason=why)
                self.out(f"  USDT in the wallet stays there: {why}")
            return None
        return Intent(DEPOSIT, "USDT", amount, float(amount), "idle",
                      "nothing is funded: the wallet's USDT goes back to KuCoin", USDT_BSC, 18)

    async def rotate(self, balances: dict[str, Decimal], now: float) -> None:
        targets = self.side_targets()
        busy = {t["currency"] for t in self.executor.open_transfers()}
        returns = {spec["base"] for rid, spec in self.specs.items() if rid not in self.funded}
        if self.plan is not None and not self.plan.funded:
            returns.add("USDT")                     # idle in the wallet: back to KuCoin (``returning``)
        wanted = sorted(({t.currency for t in targets} | returns) - busy)
        facts = await self.currency_facts(wanted) if wanted else {}
        for target in targets:
            fact = facts.get(target.currency)
            if fact is None:
                continue
            # a deposit KuCoin would not credit is never planned, and a token
            # KuCoin now sends from another contract is not withdrawn
            if target.deposit and self.depositable(target.currency, target.token, facts):
                facts[target.currency] = fact = replace(fact, deposit_enabled=False)
            if target.token and fact.contract != target.token.lower():
                facts[target.currency] = replace(fact, withdraw_enabled=False, deposit_enabled=False)
        waiting = {c for c, until in self.backoff.items() if now < until}
        busy = busy | waiting
        intent = self.returning(balances, busy, facts)
        if intent is None and targets:
            wallet = {t.currency: balances.get(f"wallet {t.currency}", Decimal(0)) for t in targets}
            kucoin = {t.currency: balances.get(f"kucoin {t.currency}", Decimal(0))
                      + self.due_back(t.currency, balances) for t in targets}
            self.low_since = track_lows(targets, wallet, kucoin, self.low_since, now)
            if self._fresh:
                # Patience waits for trading to refill a side for free; just
                # after new targets nothing has traded yet, so a side of theirs
                # that is low now is funded now (``low_since`` keys are
                # "wallet:SUP", "kucoin:USDT", ...).  Only the targets this
                # round has: one without a price yet keeps its turn.
                acted = {t.purpose for t in targets if t.purpose in self._fresh}
                fresh = {t.currency.upper() for t in targets if t.purpose in acted}
                self._fresh -= acted
                self.low_since = {k: min(v, now - self.settings.patience_s) if k.split(":", 1)[1] in fresh else v
                                  for k, v in self.low_since.items()}
            candidates = [t for t in targets if t.currency not in busy]
            intents = rotation(candidates, wallet, kucoin, facts, busy, self.low_since, now,
                               self.settings.patience_s, self.settings.max_transfer_usd)
            intent = intents[0] if intents else None
        if intent is None:
            return
        journal.event("transfer_intent", **asdict(intent))
        if intent.kind == "withdraw":
            transfer = await self.executor.withdraw(intent.currency, intent.amount, intent.usd, intent.purpose,
                                                    funding_before=balances.get(f"funding {intent.currency}",
                                                                                Decimal(0)))
        else:
            transfer = await self.executor.deposit(intent.currency, intent.token, intent.decimals, intent.amount,
                                                   intent.usd, intent.purpose)
        self.summary.transfers += 1
        if transfer["status"] == FAILED:
            # not sent: tried again in half an hour, not every minute (and
            # what it moved to Funding goes back next round: ``move_backs``)
            self.backoff[intent.currency] = now + TRANSFER_BACKOFF_S
        if transfer["status"] == REHEARSED:
            to, source = ("wallet", "kucoin") if intent.kind == "withdraw" else ("kucoin", "wallet")
            self.dry_move(f"{source} {intent.currency}", -intent.amount)
            self.dry_move(f"{to} {intent.currency}", intent.amount)
        self.out(f"  transfer: {intent.kind} {format_decimal(intent.amount)} {intent.currency} "
                 f"(${intent.usd:,.2f}; {intent.reason}): {transfer['status']}"
                 + (f" -- {transfer['reason']}" if transfer.get("reason") else ""))

    # -- the trading ------------------------------------------------------------------------------

    def in_transit(self) -> set[str]:
        return {t["currency"] for t in self.executor.open_transfers() if t["status"] in IN_TRANSIT}

    def loop_for(self, state, cand) -> LiveLoop:
        """The route's own ``LiveLoop``, kept for the session, given this
        second's setup (the decision's route, at this second's price)."""
        rid = state.route_id
        loop = self.loops.get(rid)
        if loop is None:
            settings = Settings(notional=self.settings.min_trade_usd, slippage_bps=self.settings.slippage_bps,
                                margin_bps=self.settings.margin_bps, min_profit_usd=self.settings.min_profit_usd,
                                max_cycles=10**9, cooldown_s=self.settings.cooldown_s,
                                observe_s=self.settings.observe_s, kcs_discount=self.settings.kcs_discount)
            loop = LiveLoop(setup=cand.setup, settings=settings, config=self.decider.config_for(state.spec),
                            venues=RouteVenues(self, state.spec), cycle_runner=self.cycle_runner, rails=self.rails,
                            armed=self.armed, wallet_address=self.wallet_address, live_dir=self.live_dir,
                            clock=self.clock, sleep=self.sleep, out=self.out)
            self.loops[rid] = loop
        loop.setup = cand.setup
        return loop

    def refill_share(self, rid: str, direction: str, notional: float,
                     balances: dict[str, Decimal] | None = None) -> float:
        """The part of a future transfer this trade uses up.

        A trade drains one side of each currency it moves -- buying on chain
        spends the wallet's USDT and sells KuCoin's tokens; selling on chain
        spends the wallet's tokens and KuCoin's USDT -- and a drained side is
        refilled in batches of its target, each at its fee: KuCoin's
        withdrawal fee towards the wallet (1 USDT, or the token's own), gas
        for a deposit towards KuCoin.  The trade owes that fee in proportion
        to the batch it empties.  Small capital means small batches: at $10
        a side a $10 trade owes most of a withdrawal fee, so only the gaps
        that pay for it are taken, and the rest wait for the gap to turn
        and refill the side for free.

        Only the part of the trade that takes a side below its target owes
        anything (``balances``, the route's own): a trade that brings a full
        side back towards the other is the free refill itself."""
        entry, spec, plan = self.funded.get(rid), self.specs.get(rid), self.plan
        if entry is None or spec is None or plan is None:
            return 0.0
        mid = self.mid(spec["symbol"]) or self.ticker_mids.get(spec["base"], 0.0)
        side_token = max(entry.token_usd / 2.0, notional)
        fee_units = spec.get("withdraw_fee")
        # a fee KuCoin does not publish is unknown, not zero; a percentage
        # fee (withdrawFeeRate) is paid on the batch
        token_fee = (float(fee_units) * mid if fee_units is not None and mid > 0 else UNKNOWN_FEE_USD) + \
            float(spec.get("withdraw_fee_rate") or 0.0) * side_token
        bnb = self.prices().get("BNB") or 0.0
        deposit_gas = DEPOSIT_GAS * self.gas_price_wei / 1e18 * bnb if bnb > 0 else 0.01
        balances = balances or {}
        base = spec["base"]

        def share(fee: float, batch: float, held_usd: float | None) -> float:
            drained = notional if held_usd is None else max(0.0, notional - max(0.0, held_usd - batch))
            return drained * fee / max(batch, notional)

        def held(key: str, price: float) -> float | None:
            return float(balances[key]) * price if key in balances else None

        if direction == Direction.BUY_DEX_SELL_CEX:
            return (share(self.usdt_withdraw_fee, plan.usdt_wallet_usd, held("wallet USDT", 1.0))
                    + share(deposit_gas, side_token, held(f"kucoin {base}", mid)))
        return (share(token_fee, side_token, held(f"wallet {base}", mid))
                + share(deposit_gas, plan.usdt_kucoin_usd, held("kucoin USDT", 1.0)))

    async def trade_once(self, now: float) -> bool:
        """The best decided trade of this second that earns more than the
        transfer it uses up (``refill_share``), carried out; True if a cycle ran."""
        if not self.funded:
            return False
        transit = self.in_transit()
        caps = {}
        for rid, entry in self.funded.items():
            spec = self.specs.get(rid)
            if spec is None or spec.get("offlist") or now < self.busy_until.get(rid, 0.0):
                continue
            if transit & {spec["base"], "USDT", "BNB"}:
                # money a cycle reconciles (its token, USDT, the wallet's gas)
                # is on its way between the venues: its arrival mid-cycle
                # would read as a balance the cycle cannot explain
                continue
            caps[rid] = min(entry.max_trade_usd, self.settings.max_trade_usd)
        if not caps:
            return False
        decided = await self.decider.decide_routes(list(caps), now, caps)
        if not decided:
            return False
        decided.sort(key=lambda d: -(d[2].priced.pnl_usd or 0.0))
        # one read of both venues for every signal of the second (each route
        # then takes its own keys); the cycle reads again for itself
        everything = await self.read_balances()
        for state, cand, opp, notional in decided:
            loop = self.loop_for(state, cand)
            venues = loop.venues
            balances = {k: everything.get(k, Decimal(0)) for k in venues.keys()}
            refill = self.refill_share(state.route_id, opp.direction, notional, balances)
            if (opp.priced.pnl_usd or 0.0) - refill < self.settings.min_profit_usd:
                # it would earn less than the transfer it uses up
                self.summary.refill_skipped += 1
                if now - self.refill_noted.get(state.route_id, 0.0) >= 60.0:
                    self.refill_noted[state.route_id] = now
                    journal.event("not_worth_its_refill", route=state.route_id, direction=opp.direction,
                                  notional=notional, pnl_usd=round(opp.priced.pnl_usd or 0.0, 6),
                                  refill_usd=round(refill, 6))
                continue
            gas_needed = units_from_raw(gas_budget_wei(self.gas_price_wei, False), 18)
            problem = funding_problem(loop.setup, opp, balances, gas_needed, check_cex=True)
            if problem:
                self.summary.unfunded += 1
                journal.event("unfunded", route=state.route_id, direction=opp.direction, problem=problem)
                continue
            await self.cycle(state, loop, opp, notional, balances)
            return True
        return False

    async def cycle(self, state, loop: LiveLoop, opp, notional: float, balances: dict) -> None:
        rid = state.route_id
        loop.settings = replace(loop.settings, notional=notional)
        loop.balances = balances
        loop._gas_price = self.gas_price_wei
        before = (loop.summary.cycles, loop.summary.sent, loop.summary.complete, loop.summary.exposed,
                  loop.summary.refused, loop.summary.pnl_usd, loop.summary.fee_correction_usd)
        started = self.clock()
        self.in_flight = True
        try:
            with journal.context(route=rid):
                outcome = await loop.cycle(opp)
        except UnsafePlan:
            outcome = None  # refused before anything was sent: counted by the loop
        except Exception as exc:
            # Past the decision: what a cycle left behind is not known here,
            # so nothing more is sent until a person has looked (the cycle's
            # own guard has recorded any exposure it could see) -- as LiveLoop.
            self.rails.halt(f"unexpected error during a cycle on {rid}: {type(exc).__name__}: {exc}")
            journal.event("cycle_error", route=rid, error=f"{type(exc).__name__}: {exc}")
            raise
        finally:
            self.in_flight = False
        s = loop.summary
        self.summary.cycles += s.cycles - before[0]
        self.summary.sent += s.sent - before[1]
        self.summary.complete += s.complete - before[2]
        self.summary.exposed += s.exposed - before[3]
        self.summary.refused += s.refused - before[4]
        self.summary.pnl_usd += s.pnl_usd - before[5]
        self.summary.fee_correction_usd += s.fee_correction_usd - before[6]
        route = self.summary.by_route.setdefault(rid, {"cycles": 0, "pnl_usd": 0.0, "fee_correction_usd": 0.0})
        route["cycles"] += s.cycles - before[0]
        route["pnl_usd"] += s.pnl_usd - before[5]
        route["fee_correction_usd"] += s.fee_correction_usd - before[6]
        self.busy_until[rid] = self.clock() + self.settings.cooldown_s
        if outcome is not None and self.armed:
            # Real cycles only: a dry run's are in its journal, and the report
            # sums this table as money made.
            self.store.add_cycle(rid, started, opp.direction, notional, getattr(outcome, "pnl_usd", None),
                                 bool(getattr(outcome, "complete", False)), bool(getattr(outcome, "exposed", False)),
                                 {"outcome": outcome.as_dict(), "decided": opp.priced.as_dict()})
            self.measure_latency(started)

    def measure_latency(self, since: float) -> None:
        """Decision -> swap mined, -> hedge answered, from this cycle's own
        journal events (as ``live_report`` measures them); the medians of
        the last cycles are what the scanner prices paper trades with."""
        events = journal.recent(since - 1.0)
        decision = next((e for e in events if e["event"] == "decision"), None)
        mined = next((e for e in events if e["event"] == "tx_outcome" and e.get("label") == "swap"), None)
        hedged = next((e for e in events if e["event"] == "cycle_hedge_placed"), None)
        if decision is None or mined is None or hedged is None:
            return
        self.latencies.append((mined["t"] - decision["t"], hedged["t"] - decision["t"]))
        if len(self.latencies) >= 3:
            swaps = [a for a, _ in self.latencies]
            hedges = [b for _, b in self.latencies]
            latency = {"swap_s": round(statistics.median(swaps), 3), "hedge_s": round(statistics.median(hedges), 3),
                       "cycles": len(self.latencies), "t": self.clock()}
            self.store.set_meta("latency", latency)
            journal.event("latency", **latency)

    # -- the loop ---------------------------------------------------------------------------------

    async def refresh(self, now: float) -> None:
        """Gas price, tickers (BNB and KCS prices) and the routes' specs as the
        scanner last wrote them (a route gone off the list is not traded)."""
        try:
            fees = await current_fees(self.rpc, "bsc")  # what the trader's own sends will pay
            self.gas_price_wei = int(fees.get("gasPrice") or fees.get("maxFeePerGas") or self.gas_price_wei)
        except Exception:  # noqa: BLE001 - the last price serves
            pass
        if self.read_tickers is not None:
            try:
                tickers = await self.read_tickers()
            except Exception:  # noqa: BLE001 - the books and the last marks serve
                tickers = None
            if tickers:
                self.tickers = tickers
                self.ticker_mids = {}
                for symbol, row in tickers.items():
                    base, _, quote = symbol.partition("-")
                    if quote == "USDT":
                        try:
                            mid = 0.5 * (float(row.get("buy")) + float(row.get("sell")))
                        except (TypeError, ValueError):
                            continue
                        if mid > 0:
                            self.ticker_mids[base] = mid
        routes = self.store.routes()
        for rid in list(self.specs):
            if rid in routes:
                self.specs[rid] = routes[rid]

    async def run(self) -> MultiSummary:
        journal.event("multi_start", armed=self.armed, settings=asdict(self.settings))
        last_refresh = 0.0
        # the first funds round 15 s in: the books and tickers have arrived
        self._last_funds = self.clock() - self.settings.funds_every_s + 15.0
        try:
            while True:
                reason = self.stop_reason()
                if reason:
                    self.summary.stopped = reason
                    break
                now = self.clock()
                try:
                    if now - last_refresh >= 60.0:
                        last_refresh = now
                        await self.refresh(now)
                    if now - self._last_allocation >= self.settings.allocate_every_s:
                        self._last_allocation = now
                        self.allocate(now)
                        await self.books.set_symbols(sorted(set(self.decider.symbols())
                                                            | {s["symbol"] for s in self.specs.values()}))
                    if now - self._last_funds >= self.settings.funds_every_s:
                        self._last_funds = now
                        await self.manage_funds(now)
                    if self.stop_reason():
                        continue  # asked to stop (or halted) during the round: no new cycle
                    if self.funds_ran:
                        await self.trade_once(now)
                except (OrderRejected, OrderUncertain, RuntimeError) as exc:
                    journal.event("step_error", error=f"{type(exc).__name__}: {exc}")
                    self.out(f"  {time.strftime('%H:%M:%S')}  {type(exc).__name__}: {exc}")
                left = 1.0 - (self.clock() - now)
                if left > 0:
                    await self.sleep(left)
        finally:
            journal.event("multi_end", **{k: v for k, v in asdict(self.summary).items()})
            if self.first_snapshot is not None and self.last_snapshot is not self.first_snapshot:
                # as LiveLoop: the session's change split into prices and trading
                split = decompose(self.first_snapshot, self.last_snapshot, self.summary.pnl_usd)
                journal.event("session_pnl", **{k: v for k, v in split.items() if k not in ("start", "end")})
        return self.summary
