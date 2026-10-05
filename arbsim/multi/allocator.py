"""Step 4: the allocator -- how much of the capital goes where, by formula.

Pure functions over the list (``arbsim.multi.score``): no I/O, so every
decision can be tested at $100, $1,000 and $100,000.

*Who can be funded.*  A route the trader can carry (``tradable``), on the
list, scored, with evidence: at least 10 surviving paper trades in at least
two 6-hour windows, and a transfer tax GoPlus has simulated (the getter probe
alone passed LUCIC's 4.5%).  Of routes sharing a KuCoin book or a pool, only
the best: they compete for the same liquidity.

*How much.*  In score order, each route up to its capacity -- the token
inventory its batches need (``inventory``: twice the token batch) -- while
its daily profit after costs clears the hurdle (the T-bill rate on its
capital, plus a margin for risk, and at least $0.10 a day) and the caps
allow: all token inventory at most 30% of capital; one token at most the
larger of 5% of capital and the route's minimum working inventory (one
smallest trade each way), so $100 can still fund one route.

*At the size it gets.*  A route's score is for the size its evidence traded
and batches as large as they pay.  Given less, it is judged again at that
size (``economics``): trades of at most half a side, profit and one-way flow
in proportion, token batches of at most a side, and a USDT batch of what the
capital has left (and one transfer's cap) -- so more transfers per dollar
moved, each at the full fee.  KuCoin takes 1 USDT for every USDT withdrawal:
a route whose USDT drains from the wallet needs a large batch there, or the
fees eat its trades.

*What stays shared.*  Each venue's USDT float is the batches of the routes
that drain it, at least a few of the largest trades.  BNB for gas in the
wallet and KCS for fees on KuCoin are kept above a floor.  What is left
stays in USDT on KuCoin, and the plan says how much and why.

*Switching.*  A funded route is replaced by an unfunded one only when the
gain over three days beats twice the full cost of moving: selling the old
inventory and buying the new across the spread with the taker fee, the
withdrawal that places half the new tokens in the wallet, approvals, and
the profit lost while the capital is in transit.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field


@dataclass
class AllocParams:
    tbill_apr: float = 0.041
    risk_margin_apr: float = 0.0
    """Above the T-bill rate.  Zero by default: the score's risk charge
    (lambda x sigma x inventory) already prices the inventory's risk."""
    min_daily_usd: float = 0.10
    total_token_share: float = 0.30
    per_token_share: float = 0.05
    min_surviving: int = 10
    min_windows: int = 2
    require_tax_simulated: bool = True
    min_trade_usd: float = 10.0
    """The smallest trade the trader sends (the ladder's first rung)."""
    max_trade_usd: float = 150.0
    float_trades: float = 3.0
    """Each venue's USDT float holds this many of the largest funded trades."""
    gas_float_usd: float = 3.0
    """BNB in the wallet: about 400 swaps at 0.05 gwei, and approvals."""
    kcs_float_usd: float = 5.0
    """KCS on KuCoin for the discounted fees: a floor, raised to a day's fees."""
    kcs_float_share: float = 0.05
    """... but never more than this share of the capital above the floor: a
    day's fees count every gap, while a small account takes only those that
    pay their share of the transfers (the owner's $205 on 2026-10-05 would
    have put $28.26 of it in KCS for one route)."""
    switch_horizon_days: float = 3.0
    switch_cost_multiple: float = 2.0
    transit_hours: float = 0.5
    """Withdrawal and deposit time: KuCoin's BEP20 withdrawals took minutes,
    deposits credit after 60 confirmations (about 45 s on BSC)."""
    approval_gas_usd: float = 0.01
    max_transfer_usd: float = 1_000.0
    """The largest single transfer (the trader's ``--max-transfer``): no batch
    is larger."""
    usdt_batch_cap: float = 1_000.0
    """As the score's: a larger USDT batch saves little."""
    holding_days: float = 7.0
    usdt_withdraw_fee: float = 1.0
    deposit_gas_usd: float = 0.01
    risk_lambda: float = 0.10
    default_volatility: float = 0.10
    unknown_withdraw_fee_usd: float = 1.0
    """These four stand in for a row written before the score carried its own."""


@dataclass
class RoutePlan:
    route_id: str
    symbol: str
    funded: bool
    token_usd: float = 0.0
    """Token inventory to hold, both venues together, in dollars."""
    max_trade_usd: float = 0.0
    """The largest trade the inventory supports: half of it, one side."""
    expected_daily_usd: float = 0.0
    """Daily profit after T, R and S at the inventory given (``economics``)."""
    capital_usd: float = 0.0
    usdt_usd: float = 0.0
    """The USDT batch the route's one-way flow needs, on the venue it drains."""
    usdt_venue: str = ""
    """``wallet`` (it buys on chain: USDT comes back by withdrawal) or ``kucoin``."""
    forced: bool = False
    """Funded by the operator's ``--test-route``, whatever it is expected to make."""
    score: float | None = None
    why: str = ""


@dataclass
class Plan:
    capital_usd: float
    routes: list[RoutePlan] = field(default_factory=list)
    token_usd: float = 0.0
    usdt_wallet_usd: float = 0.0
    usdt_kucoin_usd: float = 0.0
    gas_usd: float = 0.0
    kcs_usd: float = 0.0
    idle_usd: float = 0.0
    expected_daily_usd: float = 0.0
    switches: list[dict] = field(default_factory=list)
    kept: list[dict] = field(default_factory=list)
    """Switches the rule refused: the funded route stays."""
    note: str = ""

    @property
    def funded(self) -> list[RoutePlan]:
        return [r for r in self.routes if r.funded]

    def decisions(self) -> dict[str, str]:
        """route_id -> the allocator's decision as the list shows it."""
        out = {}
        for r in self.routes:
            if r.funded:
                out[r.route_id] = (f"FUNDED ${r.token_usd:,.2f} of tokens, trades up to ${r.max_trade_usd:,.2f}, "
                                   f"a ${r.usdt_usd:,.2f} USDT batch in the {r.usdt_venue}, "
                                   f"expects ${r.expected_daily_usd:,.2f}/day"
                                   + (" (TEST ROUTE, funded for the test)" if r.forced else ""))
            else:
                out[r.route_id] = f"not funded: {r.why}"
        return out


def tbill_daily(params: AllocParams) -> float:
    return (params.tbill_apr + params.risk_margin_apr) / 365.0


def eligibility(row: dict, params: AllocParams) -> str:
    """Why a route cannot be funded at all, or ""."""
    if not row.get("tradable"):
        return row.get("tradable_reason") or "not tradable"
    if row.get("offlist"):
        return "off the list: " + "; ".join(row["offlist"])
    if row.get("score") is None:
        return row.get("why_no_score") or "no score"
    if (row.get("surviving") or 0) < params.min_surviving:
        return f"evidence: {row.get('surviving') or 0} surviving trades, {params.min_surviving} needed"
    if (row.get("windows") or 0) < params.min_windows:
        return f"evidence: traded in {row.get('windows') or 0} 6-hour window(s), {params.min_windows} needed"
    if params.require_tax_simulated and row.get("tax_verified") is False:
        return "the transfer tax is not yet simulated (GoPlus)"
    return ""


def hurdle(capital: float, params: AllocParams) -> float:
    """What a route must make a day on ``capital`` to be worth funding."""
    return max(params.min_daily_usd, capital * tbill_daily(params))


def economics(row: dict, inventory: float, usdt_room: float, params: AllocParams, funded: bool = False) -> dict:
    """The route's day with ``inventory`` dollars of tokens (half a side) and
    at most ``usdt_room`` dollars of USDT for its batch.

    Trades are at most half a side (and ``max_trade_usd``); profit and
    one-way flow scale with the trade against the size the evidence traded
    (never above it).  Tokens move in batches of at most a side, USDT in
    the batch that balances its fee against the T-bill rate (as the score),
    within the room, the transfer cap and ``usdt_batch_cap``, and never
    under two trades.  ``feasible`` is False when the room cannot hold that."""
    size = float(row.get("size") or 0.0)
    trade = min(params.max_trade_usd, inventory / 2)
    scale = min(1.0, trade / size) if size > 0 else 0.0
    p = float(row.get("P") or 0.0) * scale
    signed = float(row.get("net_flow_per_day") or 0.0)
    # what transfers carry back: the runs each way, not the net of runs that
    # went opposite ways on different days (``Evidence.refill_to_wallet_per_day``
    # and ``refill_to_kucoin_per_day``; a row without them has the net), each
    # way at its own costs
    to_wallet_flow = max(float(row.get("refill_to_wallet_per_day") or 0.0), signed, 0.0) * scale
    to_kucoin_flow = max(float(row.get("refill_to_kucoin_per_day") or 0.0), -signed, 0.0) * scale
    flow = to_wallet_flow + to_kucoin_flow
    fee = row.get("withdraw_fee_usd")
    fee = float(fee) if fee is not None else params.unknown_withdraw_fee_usd
    # the row's two costs are its net direction's (the score's: the USDT fee
    # as read when the list was written); the other way's are the defaults
    net_to_wallet = signed >= 0
    row_token, row_usdt = row.get("token_cost_usd"), row.get("usdt_cost_usd")
    wallet_token = float(row_token) if net_to_wallet and row_token is not None else params.deposit_gas_usd
    wallet_usdt = float(row_usdt) if net_to_wallet and row_usdt is not None else params.usdt_withdraw_fee
    kucoin_token = float(row_token) if not net_to_wallet and row_token is not None else fee
    kucoin_usdt = float(row_usdt) if not net_to_wallet and row_usdt is not None else params.deposit_gas_usd
    token_batch = min(inventory / 2, params.max_transfer_usd)
    t_token = ((to_wallet_flow * wallet_token + to_kucoin_flow * kucoin_token) / token_batch
               if token_batch > 0 and flow > 0 else 0.0)
    # the USDT batch sits where moving it costs a fee: in the wallet when runs
    # go toward it (KuCoin's withdrawal fee brings it back); the other way's
    # USDT goes back by deposit, a few trades at a time
    if to_wallet_flow > 0 or to_kucoin_flow <= 0:
        to_wallet = True
        batch_flow, batch_cost, other_flow, other_cost = to_wallet_flow, wallet_usdt, to_kucoin_flow, kucoin_usdt
    else:
        to_wallet = False
        batch_flow, batch_cost, other_flow, other_cost = to_kucoin_flow, kucoin_usdt, 0.0, 0.0
    best = math.sqrt(batch_flow * batch_cost / tbill_daily(params)) if batch_flow > 0 else 0.0
    usdt_batch = min(max(2 * trade, min(params.usdt_batch_cap, best)), params.max_transfer_usd, max(usdt_room, 0.0))
    feasible = usdt_batch >= 2 * trade - 1e-9 and trade > 0
    t_usdt = batch_flow / usdt_batch * batch_cost if usdt_batch > 0 and batch_flow > 0 else 0.0
    if other_flow > 0 and trade > 0:
        t_usdt += other_flow / (2 * trade) * other_cost
    risk_rate = row.get("risk_rate")
    if risk_rate is None:
        risk_rate = params.risk_lambda * float(row.get("volatility") or params.default_volatility)
    r = float(risk_rate) * inventory
    spread = float(row.get("cex_spread_bps") or 0.0) / 2e4
    taker = float(row.get("taker_bps") or 10.0) / 1e4
    setup = inventory * (spread + taker) + fee + 2 * params.approval_gas_usd
    s = 0.0 if funded else setup / params.holding_days
    t = t_token + t_usdt
    # The trader takes a trade only when it earns more than the transfer it
    # uses up (``MultiTrader.refill_share``): where transfers would cost more
    # than the trading makes, it mostly does not trade, and the day costs its
    # risk and setup -- not the transfers it would have paid.
    return {"trade": trade, "P": p, "T": t, "R": r, "S": s, "net": max(p - t, 0.0) - r - s, "flow": flow,
            "usdt_batch": usdt_batch, "usdt_venue": "wallet" if to_wallet else "kucoin", "feasible": feasible,
            "capital": inventory + usdt_batch}


def move_cost(old: dict | None, new: dict, params: AllocParams) -> float:
    """The full cost of taking ``old``'s inventory and giving ``new`` one."""
    def turnover(row: dict | None) -> float:
        if row is None:
            return 0.0
        inventory = float(row.get("inventory") or 0.0)
        spread = float(row.get("cex_spread_bps") or 0.0) / 2e4
        taker = float(row.get("taker_bps") or 10.0) / 1e4
        return inventory * (spread + taker)

    lost = (max(0.0, float(old.get("net_per_day") or 0.0)) * params.transit_hours / 24.0) if old else 0.0
    withdraw = float(new.get("withdraw_fee_usd") or 1.0)
    return turnover(old) + turnover(new) + withdraw + 2 * params.approval_gas_usd + lost


TEST_PRICE_ROOM = 0.05
"""A test route's side holds one smallest trade and 5% more, for the price to move."""


def test_selection(rows: list[dict], n: int, current: set[str] | frozenset[str] = frozenset(),
                   params: AllocParams | None = None, keep_band: int = 2,
                   locked: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """The ``n`` routes ``--test-top`` funds: the best-scored routes the
    trader can carry that pass every eligibility rule and made money on
    paper (P above zero), whatever their hurdle.  A route already chosen
    stays while it ranks within ``n + keep_band`` -- a small reshuffle of
    the list is not worth selling one token and buying another -- and the
    free places go to the best of the rest.  ``locked`` routes (held for less
    than their minimum time) stay whatever their rank, while eligible.  One
    route per shared book or pool."""
    params = params or AllocParams()
    if n <= 0:
        return []
    candidates = [r for r in sorted(rows, key=lambda r: -(r.get("score") or 0.0))
                  if r.get("score") is not None and not eligibility(r, params) and float(r.get("P") or 0.0) > 0]
    ranked = [r["route_id"] for r in candidates]
    group_of = {r["route_id"]: r.get("group") or r["route_id"] for r in candidates}
    chosen: list[str] = []
    groups: set[str] = set()
    for rid in ranked:
        if rid in locked and group_of[rid] not in groups and len(chosen) < n:
            chosen.append(rid)
            groups.add(group_of[rid])
    for rid in ranked[: n + keep_band]:
        if rid in current and rid not in chosen and group_of[rid] not in groups and len(chosen) < n:
            chosen.append(rid)
            groups.add(group_of[rid])
    for rid in ranked:
        if len(chosen) >= n:
            break
        if rid not in chosen and group_of[rid] not in groups:
            chosen.append(rid)
            groups.add(group_of[rid])
    return chosen


def allocate(rows: list[dict], capital: float, params: AllocParams | None = None,
             current: dict[str, float] | None = None, forced: set[str] | frozenset[str] = frozenset()) -> Plan:
    """The target holdings for ``capital`` dollars over the list ``rows``.

    ``current`` is route_id -> token dollars held now (the funded routes);
    their rows should already carry no setup cost (``score_all(funded=...)``).
    ``forced`` route ids are the operator's test of the machinery
    (``--test-route``): funded first, at the smallest working size, whatever
    they are expected to make -- still only if tradable, on the list, with a
    simulated tax, and within every cap.
    """
    params = params or AllocParams()
    current = current or {}
    plan = Plan(capital_usd=capital)
    token_cap = params.total_token_share * capital
    used = 0.0
    usdt_used = 0.0
    reserve = params.gas_float_usd + params.kcs_float_usd
    taken_groups: dict[str, str] = {}
    by_token: dict[str, float] = {}
    rows = sorted(rows, key=lambda r: (r["route_id"] not in forced, r.get("score") is None,
                                       -(r.get("score") or 0.0)))
    for row in rows:
        rid = row["route_id"]
        entry = RoutePlan(route_id=rid, symbol=row.get("symbol") or "", funded=False, score=row.get("score"))
        plan.routes.append(entry)
        if rid in forced:
            why = (row.get("tradable_reason") or "not tradable") if not row.get("tradable") else (
                "off the list: " + "; ".join(row["offlist"]) if row.get("offlist") else (
                    "the transfer tax is not yet simulated (GoPlus)"
                    if params.require_tax_simulated and row.get("tax_verified") is False else ""))
            if why:
                entry.why = f"test route refused: {why}"
                continue
            # one smallest trade each way, with room for a price move and the
            # withdrawal fee that places the wallet's half: a side of exactly
            # one trade arrives a fee short of it (the rehearsal of
            # 2026-10-03: $9.60-9.91 of $10).  A test may pass the token cap
            # by that much.
            fee = row.get("withdraw_fee_usd")
            fee = float(fee) if fee is not None else params.unknown_withdraw_fee_usd
            room = 2 * params.min_trade_usd * (1 + TEST_PRICE_ROOM) + fee
            # several test routes share what the capital leaves after their
            # tokens, so the first does not take every dollar of USDT
            share = max(0.0, capital - reserve - len(forced) * room) / max(1, len(forced))
            econ = economics(row, room, min(capital - reserve - used - usdt_used - room, share), params,
                             funded=rid in current)
            if capital - reserve - used - usdt_used < room or not econ["feasible"]:
                entry.why = "test route refused: the capital cannot hold one smallest trade each way"
                continue
            entry.funded = entry.forced = True
            entry.token_usd, entry.max_trade_usd, entry.expected_daily_usd = room, params.min_trade_usd, econ["net"]
            entry.capital_usd, entry.usdt_usd, entry.usdt_venue = econ["capital"], econ["usdt_batch"], econ["usdt_venue"]
            used += room
            usdt_used += econ["usdt_batch"]
            token = str(row.get("base") or row.get("symbol") or "").upper()
            by_token[token] = by_token.get(token, 0.0) + room
            taken_groups[row.get("group") or rid] = row.get("symbol") or rid
            continue
        why = eligibility(row, params)
        if why:
            entry.why = why
            continue
        group = row.get("group") or rid
        if group in taken_groups:
            entry.why = f"shares its book or pool with {taken_groups[group]}, funded first"
            continue
        capacity = float(row.get("inventory") or 0.0)
        min_working = 2 * max(params.min_trade_usd, 0.0)
        token = str(row.get("base") or row.get("symbol") or "").upper()
        per_token = max(params.per_token_share * capital, min_working) - by_token.get(token, 0.0)
        room = min(capacity, per_token, token_cap - used)
        if room < min_working:
            entry.why = (f"the caps leave ${max(room, 0.0):,.2f} of tokens, less than one ${params.min_trade_usd:,.0f} "
                         f"trade each way (tokens at most {params.total_token_share:.0%} of capital, "
                         f"{params.per_token_share:.0%} a token)")
            continue
        usdt_room = capital - reserve - used - usdt_used - room
        econ = economics(row, room, usdt_room, params, funded=rid in current)
        if not econ["feasible"]:
            entry.why = (f"the capital left after its tokens, gas and KCS (${max(usdt_room, 0.0):,.2f}) cannot hold "
                         f"two ${econ['trade']:,.2f} trades of USDT")
            continue
        need = hurdle(econ["capital"], params)
        if econ["net"] <= need:
            entry.why = (f"expects ${econ['net']:,.2f}/day at ${econ['trade']:,.2f} trades (P ${econ['P']:,.2f}, "
                         f"T ${econ['T']:,.2f} with a ${econ['usdt_batch']:,.2f} USDT batch, R ${econ['R']:,.2f}, "
                         f"S ${econ['S']:,.2f}) on ${econ['capital']:,.2f}, under the hurdle of ${need:,.2f}/day "
                         f"(T-bill {params.tbill_apr:.1%} APR, at least ${params.min_daily_usd:,.2f}/day)")
            continue
        entry.funded = True
        entry.token_usd = room
        entry.max_trade_usd = econ["trade"]
        entry.expected_daily_usd = econ["net"]
        entry.capital_usd = econ["capital"]
        entry.usdt_usd = econ["usdt_batch"]
        entry.usdt_venue = econ["usdt_venue"]
        used += room
        usdt_used += econ["usdt_batch"]
        by_token[token] = by_token.get(token, 0.0) + room
        taken_groups[group] = row.get("symbol") or rid
    _apply_switching(plan, rows, current, params)
    _floats(plan, rows, params)
    return plan


def _apply_switching(plan: Plan, rows: list[dict], current: dict[str, float], params: AllocParams) -> None:
    """Undo replacements of funded routes that do not pay for their move."""
    by_id = {r["route_id"]: r for r in rows}
    entries = {e.route_id: e for e in plan.routes}
    dropped = [rid for rid in current if rid in entries and not entries[rid].funded and current[rid] > 0]
    added = [e for e in plan.funded if e.route_id not in current and not e.forced]
    for old_id in dropped:
        old_row, old_entry = by_id.get(old_id), entries[old_id]
        if old_row is None or added == []:
            continue
        new_entry = max(added, key=lambda e: e.expected_daily_usd)
        new_row = by_id[new_entry.route_id]
        # the funded route as it is held, with the USDT the new one would get
        old = economics(old_row, current[old_id], new_entry.usdt_usd or plan.capital_usd, params, funded=True)
        gain = (new_entry.expected_daily_usd - max(0.0, old["net"]))
        gain *= params.switch_horizon_days
        cost = move_cost(old_row, new_row, params)
        record = {"from": old_id, "to": new_entry.route_id, "gain_3d": round(gain, 4), "cost": round(cost, 4)}
        if gain > params.switch_cost_multiple * cost:
            plan.switches.append(record)
            continue
        # not worth moving: the funded route keeps its inventory
        plan.kept.append(record)
        new_entry.funded = False
        new_entry.why = (f"would replace {old_row.get('symbol')}, but 3 days of extra profit (${gain:,.2f}) do not "
                         f"cover twice the cost of moving (${cost:,.2f})")
        old_entry.funded = True
        old_entry.token_usd = current[old_id]
        old_entry.max_trade_usd = old["trade"]
        old_entry.expected_daily_usd = max(0.0, old["net"])
        old_entry.capital_usd = old["capital"]
        old_entry.usdt_usd = old["usdt_batch"]
        old_entry.usdt_venue = old["usdt_venue"]
        old_entry.why = ""
        added.remove(new_entry)


def _floats(plan: Plan, rows: list[dict], params: AllocParams) -> None:
    """The shared floats, then what is left idle in USDT."""
    by_id = {r["route_id"]: r for r in rows}
    funded = plan.funded
    plan.token_usd = sum(e.token_usd for e in funded)
    largest = max((e.max_trade_usd for e in funded), default=0.0)
    few = params.float_trades * largest
    daily_fees = sum(float(by_id[e.route_id].get("opportunities_per_day") or 0.0) * e.max_trade_usd
                     * float(by_id[e.route_id].get("taker_bps") or 10.0) / 1e4 for e in funded)
    plan.gas_usd = params.gas_float_usd if funded else 0.0
    kcs_cap = max(params.kcs_float_usd, params.kcs_float_share * plan.capital_usd)
    plan.kcs_usd = min(max(params.kcs_float_usd, daily_fees), kcs_cap) if funded else 0.0
    spare = max(0.0, plan.capital_usd - plan.token_usd - plan.gas_usd - plan.kcs_usd)
    # each venue holds the batches of the routes that drain it, and at least
    # a few of the largest trades; the batches were sized within the capital,
    # so a short account shortens the other venue's few trades first
    batches = {venue: sum(e.usdt_usd for e in funded if e.usdt_venue == venue) for venue in ("wallet", "kucoin")}
    wallet = max(few, batches["wallet"]) if funded else 0.0
    kucoin = max(few, batches["kucoin"]) if funded else 0.0
    if wallet + kucoin > spare:
        # the venue the flows drain gets its batch first, but the other keeps
        # a few trades (up to a third of what is left): with none, every
        # trade the other way waits until sales refill it
        if batches["wallet"] >= batches["kucoin"]:
            kucoin = min(kucoin, few, spare / 3.0)
            wallet = min(wallet, spare - kucoin)
            kucoin = spare - wallet
        else:
            wallet = min(wallet, few, spare / 3.0)
            kucoin = min(kucoin, spare - wallet)
            wallet = spare - kucoin
    plan.usdt_wallet_usd = wallet
    plan.usdt_kucoin_usd = kucoin
    plan.idle_usd = max(0.0, plan.capital_usd - plan.token_usd - plan.gas_usd - plan.kcs_usd
                        - plan.usdt_wallet_usd - plan.usdt_kucoin_usd)
    plan.expected_daily_usd = sum(e.expected_daily_usd for e in funded)
    deployed = plan.capital_usd - plan.idle_usd
    if not funded:
        plan.note = (f"nothing is funded: no route clears its hurdle with its evidence; all ${plan.capital_usd:,.2f} "
                     "stays in USDT")
    elif plan.idle_usd > 0.5 * plan.capital_usd:
        plan.note = (f"${plan.idle_usd:,.2f} of ${plan.capital_usd:,.2f} stays in USDT: the {len(funded)} funded "
                     f"route(s) can use ${deployed:,.2f}, and no other route clears its hurdle")
    else:
        plan.note = f"{len(funded)} route(s) funded with ${deployed:,.2f}; ${plan.idle_usd:,.2f} stays in USDT"


def plan_lines(plan: Plan) -> list[str]:
    """The allocation as the owner reads it."""
    lines = [
        f"  ALLOCATION of ${plan.capital_usd:,.2f}: {plan.note}",
        f"    tokens ${plan.token_usd:,.2f} on {len(plan.funded)} route(s); USDT float ${plan.usdt_wallet_usd:,.2f} "
        f"in the wallet and ${plan.usdt_kucoin_usd:,.2f} on KuCoin; BNB for gas ${plan.gas_usd:,.2f}; KCS for fees "
        f"${plan.kcs_usd:,.2f}; idle USDT ${plan.idle_usd:,.2f}; expected ${plan.expected_daily_usd:,.2f}/day",
    ]
    for e in plan.funded:
        lines.append(f"    + {e.symbol:<16} ${e.token_usd:>9,.2f} of tokens, trades up to ${e.max_trade_usd:,.2f}, "
                     f"its USDT batch ${e.usdt_usd:,.2f} in the {e.usdt_venue}, ${e.expected_daily_usd:,.2f}/day"
                     + ("  [TEST ROUTE: funded for the test, not by its hurdle]" if e.forced else ""))
    for s in plan.switches:
        lines.append(f"    switch {s['from']} -> {s['to']}: 3-day gain ${s['gain_3d']:,.2f} > 2 x cost ${s['cost']:,.2f}")
    for s in plan.kept:
        lines.append(f"    kept {s['from']} (not {s['to']}): 3-day gain ${s['gain_3d']:,.2f} <= 2 x cost "
                     f"${s['cost']:,.2f}")
    return lines
