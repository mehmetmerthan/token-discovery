"""Console tables and file output for a run."""

from __future__ import annotations

import csv
import json
import logging
from pathlib import Path

from ..sim.drift import MIN_SAMPLES
from ..sim.engine import SimulationResult
from .aggregate import RunSummary, TokenSummary

logger = logging.getLogger(__name__)


def usd(value: float, places: int = 2) -> str:
    """A dollar amount the way this project's reader reads one: ``-$0.85``.

    Two decimals and the sign before the dollar: ``$-0.8516`` and a table
    cell of ``4.628`` both read ambiguously to someone who takes ``.`` as
    the thousands separator.
    """
    magnitude = round(abs(value), places)
    sign = "-" if value < 0 and magnitude > 0 else ""
    return f"{sign}${magnitude:,.{places}f}"


def render_table(rows: list[list[str]], headers: list[str]) -> str:
    """Render a fixed-width table without external dependencies."""
    if not rows:
        return "(no rows)"
    widths = [len(header) for header in headers]
    for row in rows:
        for index, cell in enumerate(row):
            widths[index] = max(widths[index], len(cell))

    def line(cells: list[str], filler: str = " ") -> str:
        return "  ".join(cell.ljust(widths[index], filler) for index, cell in enumerate(cells))

    separator = "  ".join("-" * width for width in widths)
    body = "\n".join(line(row) for row in rows)
    return f"{line(headers)}\n{separator}\n{body}"


def render_summary(summary: RunSummary, top: int = 25) -> str:
    """Human-readable report for the terminal."""
    config = summary.config
    ranked = summary.ranked()
    viable = summary.viable_tokens
    traded = [token for token in ranked if token.trades > 0]

    sections: list[str] = []
    sections.append(_header(summary))

    sections.append("\nDISCOVERY FUNNEL")
    funnel = summary.discovery or {}
    if funnel:
        sections.append(
            "\n".join(
                f"  {key.replace('_', ' '):<24} {value:>12,}"
                if isinstance(value, (int, float))
                else f"  {key.replace('_', ' '):<24} {value:>12}"
                for key, value in funnel.items()
            )
        )

    sections.append(f"\nTOP TOKENS BY SUITABILITY (showing {min(top, len(ranked))})")
    sections.append(_token_table(ranked[:top]))

    if traded:
        sections.append(f"\nTOKENS THAT ACTUALLY TRADED ({len(traded)})")
        sections.append(
            _trade_table(traded, summary.duration_seconds / 3600.0)
        )
        sections.append("\nREALISM ADJUSTMENTS (what each audit finding was worth, per token)")
        sections.append(_realism_table(traded))
    else:
        sections.append(
            "\nNo simulated fills in this window. Rankings above rest on the\n"
            "structural measures (headroom over break-even, how often the gap\n"
            "appeared, and the size the venues could absorb). Run for longer\n"
            "to convert those into realised trades."
        )

    sections.append("\nCOST STRUCTURE OF THE LEADERS")
    sections.append(_cost_table(ranked[:10], config))

    confirmation = _chain_confirmation(summary)
    if confirmation:
        sections.append(confirmation)

    quality = _data_quality(summary)
    if quality:
        sections.append(quality)

    sections.append(_verdict(summary, viable, traded))
    return "\n".join(sections)


def _chain_confirmation(summary: RunSummary) -> str:
    """Report how much of the run was priced from the chain rather than a feed.

    This is the difference between a result and a guess. The feed is roughly
    30 seconds behind and disagrees by up to 90 bps during moves, so a trade
    booked on feed pricing may be capturing a gap that closed before it was
    ever seen. The counts here say which kind of number the report contains.
    """
    stats = summary.confirmation or {}
    if not stats:
        return ""
    # The exchange can suspend a deposit or withdrawal mid-run (COQ did
    # during runs/real1); the engine re-reads the status, and says how
    # often it changed, whether or not the chain is read.
    transfer_line = (
        f"\n  exchange transfer status changes     "
        f"{stats.get('transfer_status_changes', 0):>8,}"
        "   (assets enabled or suspended while running)"
    )
    if not stats.get("enabled", False):
        return (
            "\nCHAIN CONFIRMATION: DISABLED"
            "\n  Every price below came from the data feed, which runs about"
            "\n  30s behind the chain. Treat the edges as upper bounds."
            + transfer_line
        )

    unsupported = stats.get("routes_on_unsupported_chains", 0)
    unreadable = stats.get("routes_with_unreadable_pools", 0)
    lines = [
        "\nCHAIN CONFIRMATION (tier 2: pools re-read on chain before booking)",
        f"  prices confirmed on chain            {stats.get('confirmed', 0):>8,}",
        f"  skipped, could not confirm           {stats.get('skipped_unconfirmed', 0):>8,}",
        f"  feed-vs-chain median / p90 (bps)     "
        f"{stats.get('median_divergence_bps', 0.0):>8.2f} /"
        f" {stats.get('p90_divergence_bps', 0.0):>6.2f}",
        f"  disagreements past the warn level    "
        f"{stats.get('significant_divergences', 0):>8,}",
        f"  rpc requests / failures              "
        f"{stats.get('rpc_requests', 0):>8,} / {stats.get('rpc_failures', 0):,}",
        f"  whole cycles failed and skipped      {stats.get('failed_cycles', 0):>8,}",
        f"  follow-up reads of an open gap       "
        f"{stats.get('followup_confirmations', 0):>8,}"
        f"   (drift samples, all routes: {_drift_samples(summary):,};"
        " the rest were closed by the next cycle's own read)",
        transfer_line.lstrip("\n"),
    ]
    lines.extend(_gas_lines(stats, summary))
    if unsupported:
        lines.append(
            f"  routes on chains with no reader      {unsupported:>8,}"
        )
        lines.append(
            "    (non-EVM venues; "
            + (
                "not traded, so they are absent from the ranking above"
                if stats.get("require_confirmation", True)
                else "traded on feed pricing -- see price_source in trades.csv"
            )
            + ")"
        )
    if unreadable:
        lines.append(f"  routes whose pool could not be read   {unreadable:>8,}")
        lines.append(
            "    (Uniswap V4 keeps every pool in one singleton contract and"
        )
        lines.append(
            "     Curve exposes coins()/balances(), so neither answers the probe)"
        )
    return "\n".join(lines)


def _drift_samples(summary: RunSummary) -> int:
    return sum(token.conditional_drift_samples for token in summary.tokens)


def _gas_lines(stats: dict, summary: RunSummary) -> list[str]:
    """Where each chain's gas figure came from, and what it was.

    Gas sets the break-even and the smallest economic trade, and the static
    table was 5-26 times a swap's measured cost on 2026-09-23, so a report
    has to say whether it priced gas from the chain or from the table.
    """
    readings = stats.get("gas_readings") or {}
    failures = stats.get("gas_read_failures", 0)
    sources: dict[str, int] = {}
    for token in summary.tokens:
        for route in token.routes:
            sources[route.gas_source] = sources.get(route.gas_source, 0) + 1
    lines = [
        f"  gas reads failed                     {failures:>8,}"
        "   (last reading kept up to three refreshes, then the table)",
        "  routes by gas source                 "
        + ", ".join(
            f"{source} {sources.get(source, 0):,}"
            for source in ("chain", "chain-stale", "table", "config")
        ),
    ]
    if readings:
        lines.append("  gas per swap, by chain (last reading):")
    for chain, reading in readings.items():
        detail = ""
        if reading.get("gas_price_gwei") is not None and reading.get("native_usd"):
            detail = (
                f"   ({reading['gas_price_gwei']:.4f} gwei,"
                f" native ${reading['native_usd']:,.2f})"
            )
        if reading.get("age_seconds"):
            detail += f"   read {reading['age_seconds']:,.0f} s before"
        lines.append(
            f"    {chain:<12} ${reading.get('gas_usd', 0.0):>8.4f}"
            f"  from {reading.get('source', '?')}{detail}"
        )
    return lines


def _data_quality(summary: RunSummary) -> str:
    """Report cycles discarded as bad data rather than dropping them silently.

    Believing a bad price is the main way a simulation like this manufactures
    profit, so the filtering has to be auditable. These counts are what stand
    between the ranking and a feed artefact.
    """
    totals = {
        "mismatch": 0, "implausible": 0, "stale": 0, "old": 0,
        "no_flow": 0, "trimmed": 0, "unproven": 0, "no_gap": 0,
        "no_own_followup": 0, "thin_draws": 0,
        "too_small": 0, "unprofitable": 0,
        "contested": 0, "implausible_out": 0,
        "shallow": 0, "trimmed_depth": 0,
        "drifted": 0, "undrifted": 0, "no_inventory": 0,
        "drift_capped": 0, "book_unchanged": 0, "book_consumed": 0,
        "impacted": 0, "impacted_cycles": 0, "impact_reconciled": 0, "impact_expired": 0,
        "conditional_draws": 0, "pooled_draws": 0, "adverse_draws": 0,
        "followups": 0,
        "rotations": 0, "rotations_refused": 0, "rotations_unearned": 0,
        "transfers_suspended": 0,
        "below_floor": 0, "sent_below_floor": 0, "aborted": 0,
    }
    travel_cost_usd = 0.0
    drift_cost = drift_gain = drift_capped_usd = book_trim_usd = 0.0
    for token in summary.tokens:
        for route in token.routes:
            totals["mismatch"] += route.rejected_reference_mismatch
            totals["implausible"] += route.rejected_implausible_edge
            totals["stale"] += route.rejected_stale_repeat
            totals["old"] += route.rejected_stale_pool
            totals["no_flow"] += route.declined_participation
            totals["trimmed"] += route.trimmed_to_participation
            totals["unproven"] += route.declined_unproven_edge
            totals["no_gap"] += route.no_gap_cycles
            totals["no_own_followup"] += route.declined_no_own_followup
            totals["thin_draws"] += route.thin_drift_draws
            totals["too_small"] += route.declined_uneconomic_size
            totals["unprofitable"] += route.declined_unprofitable_taker
            totals["contested"] += route.rejected_turnover
            totals["implausible_out"] += route.rejected_implausible_outcome
            totals["shallow"] += route.declined_shallow_pool
            totals["trimmed_depth"] += route.trimmed_to_depth
            totals["no_inventory"] += route.declined_no_inventory
            totals["drifted"] += route.drifted_trades
            totals["undrifted"] += route.undrifted_trades
            totals["drift_capped"] += route.drift_gain_capped
            totals["book_unchanged"] += route.declined_book_unchanged
            totals["book_consumed"] += route.declined_book_consumed
            totals["impacted"] += route.impacted_trades
            totals["impacted_cycles"] += route.impacted_cycles
            totals["impact_reconciled"] += route.own_impact_reconciled
            totals["impact_expired"] += route.own_impact_expired
            totals["conditional_draws"] += route.conditional_drift_draws
            totals["pooled_draws"] += route.pooled_drift_draws
            totals["adverse_draws"] += route.adverse_drift_draws
            totals["followups"] += route.followup_observations
            totals["rotations"] += route.rotations
            totals["rotations_refused"] += route.rotations_refused
            totals["rotations_unearned"] += route.rotations_unearned
            totals["transfers_suspended"] += route.declined_transfers_suspended
            travel_cost_usd += route.travel_cost_usd
            totals["below_floor"] += route.declined_below_floor
            totals["sent_below_floor"] += route.sent_below_floor
            totals["aborted"] += route.aborted_cycles
            drift_cost += route.drift_cost_usd
            drift_gain += route.drift_gain_usd
            drift_capped_usd += route.drift_gain_capped_usd
            book_trim_usd += route.book_trim_usd
    # The engine shares one book memory per market, so the per-route
    # figures repeat the market's: read each market once.
    levels = summary.book_level_totals()
    if not any(totals.values()) and not any(levels.values()):
        return ""

    return (
        "\nDATA QUALITY AND EXECUTION (cycles refused, trades adjusted, transfers)"
        f"\n  taker-only cycles with no gap to take   {totals['no_gap']:>8,}"
        f"\n  maker quote refused: edge never shown   {totals['unproven']:>8,}"
        f"\n  rebuilt price disagreed with the feed   {totals['mismatch']:>8,}"
        f"\n  gap too large to be a real opportunity  {totals['implausible']:>8,}"
        f"\n  win too large to be real                {totals['implausible_out']:>8,}"
        f"\n  price unmoved since this route traded   {totals['stale']:>8,}"
        f"\n  pool snapshot too old to trust          {totals['old']:>8,}"
        f"\n  priced out unprofitable, never sent     {totals['unprofitable']:>8,}"
        f"\n  held back: no drift follow-up of its own {totals['no_own_followup']:>7,}"
        f"\n  under the profit floor, not booked      {totals['below_floor']:>8,}"
        f"\n  sent, landed under the profit floor     {totals['sent_below_floor']:>8,}"
        f"\n  cycles aborted during execution         {totals['aborted']:>8,}"
        f"\n  too small to carry its own gas          {totals['too_small']:>8,}"
        f"\n  pool became too contested               {totals['contested']:>8,}"
        f"\n  pool too shallow at any tradeable size  {totals['shallow']:>8,}"
        f"\n  trades sized down to measured depth     {totals['trimmed_depth']:>8,}"
        f"\n  no inventory left on the side to trade  {totals['no_inventory']:>8,}"
        f"\n  no market flow left to trade against    {totals['no_flow']:>8,}"
        f"\n  trades sized down to available flow     {totals['trimmed']:>8,}"
        f"\n  trades displaced by in-flight drift     {totals['drifted']:>8,}"
        f"   (cost ${drift_cost:,.2f}, gain ${drift_gain:,.2f})"
        f"\n  trades too new to chain to be drifted   {totals['undrifted']:>8,}"
        f"\n  favourable drift capped at widest gap   {totals['drift_capped']:>8,}"
        f"   (removed ${drift_capped_usd:,.2f})"
        f"\n  book unchanged since our last fill      {totals['book_unchanged']:>8,}"
        f"\n  only crossing depth was one we had taken {totals['book_consumed']:>7,}"
        f"\n  crossing depth our own fills had taken  ${book_trim_usd:>11,.2f}"
        f"\n  levels we took: gone / refilled / held  {levels['gone']:>8,}"
        f" / {levels['refilled']:,} / {levels['held']:,}"
        f"   (moved: {levels['relocated']:,} of them found again at the same"
        f" size, still taken, over {levels.get('moves', 0):,} moves; each market once)"
        f"\n  trades priced with our own swap in pool {totals['impacted']:>8,}"
        f"   (cycles priced so, sent or not: {totals['impacted_cycles']:,})"
        f"\n  our swap dropped: price moved past it   {totals['impact_reconciled']:>8,}"
        f"   (aged out after decaying: {totals['impact_expired']:,})"
        f"\n  drift drawn from the gap's own follow-up {totals['conditional_draws']:>7,}"
        f"   (the worst of fewer than {MIN_SAMPLES}: {totals['thin_draws']:,};"
        f" follow-up reads: {totals['followups']:,})"
        f"\n  drift drawn from other routes' follow-ups {totals['pooled_draws']:>6,}"
        "   (route had none of its own; adverse only)"
        f"\n  drift charged adverse, no follow-ups yet {totals['adverse_draws']:>7,}"
        f"\n  inventory transfers made / refused      {totals['rotations']:>8,}"
        f" / {totals['rotations_refused']:,}   (travel cost ${travel_cost_usd:,.2f},"
        " taken from profit)"
        f"\n  transfers waiting for the route to earn {totals['rotations_unearned']:>8,}"
        f"\n  cycles refused: exchange suspended asset {totals['transfers_suspended']:>7,}"
    )


def _header(summary: RunSummary) -> str:
    config = summary.config
    return (
        "=" * 100
        + "\nCEX-DEX ARBITRAGE SIMULATION - TOKEN SUITABILITY REPORT"
        + "\n"
        + "=" * 100
        + f"\n  capital per route     ${config.capital.total_usd:,.2f}"
        + f"\n  max trade size        ${config.capital.resolved_max_trade_usd():,.2f}"
        + f"\n  run duration          {summary.duration_seconds / 60:.1f} min"
        + f" over {summary.tick_count} monitoring cycles"
        + f"\n  tokens analysed       {len(summary.tokens)}"
        + f"  ({len(summary.viable_tokens)} structurally viable)"
        + f"\n  simulated trades      {summary.total_trades}"
        + f"\n  trade profit (gross)  {usd(summary.total_gross_profit_usd)}"
        + f"\n  inventory transfers   {usd(-summary.total_travel_cost_usd)}"
        + "   (withdrawal fees and deposit gas)"
        + f"\n  simulated net profit  {usd(summary.total_profit_usd)}"
        + "   (gross less transfers, as is every NET$ below)"
    )


def _token_table(tokens: list[TokenSummary]) -> str:
    headers = [
        "#",
        "TOKEN",
        "STRAT",
        "SCORE",
        "TRADES",
        "NET$",
        "$/HR",
        "SUST$/HR",
        "EDGE p90",
        "B/EVEN",
        "HEAD",
        "NETHEAD",
        "OPP%",
        "CAP$",
    ]
    rows = []
    for index, token in enumerate(tokens, start=1):
        rows.append(
            [
                str(index),
                token.token,
                {"two_point": "2pt", "triangular": "tri", "both": "2pt+tri"}[
                    token.strategies
                ],
                f"{token.score():.3f}",
                str(token.trades),
                f"{token.profit_usd:,.2f}",
                f"{token.realised_usd_per_hour:,.2f}",
                f"{token.sustainable_usd_per_hour:,.2f}",
                f"{token.edge_p90_bps:,.1f}",
                f"{token.breakeven_bps:,.1f}",
                f"{token.headroom_bps:,.1f}",
                f"{token.net_headroom_bps:,.1f}",
                f"{token.opportunity_rate * 100:.1f}",
                f"{token.capacity_usd:,.0f}",
            ]
        )
    return render_table(rows, headers)


MIN_HOURS_FOR_MONTHLY_PROJECTION = 6.0
"""Shortest run from which a monthly return is worth printing at all.

Scaling a seven-minute window to thirty days multiplies it by roughly six
thousand, which turns a handful of trades into a headline percentage that
means nothing. Below this threshold the column is suppressed rather than
filled with a number no one should act on.
"""


def _trade_table(tokens: list[TokenSummary], duration_hours: float) -> str:
    show_monthly = duration_hours >= MIN_HOURS_FOR_MONTHLY_PROJECTION
    headers = [
        "TOKEN",
        "TRADES",
        "WIN%",
        "GROSS$",
        "TRAVEL$",
        "NET$",
        "VOLUME$",
        "ROI%",
        "MONTHLY%" if show_monthly else "$/HR",
        "CHAIN",
        "DEX",
    ]
    rows = []
    for token in tokens:
        best = token.best_route
        rows.append(
            [
                token.token,
                str(token.trades),
                f"{token.win_rate * 100:.0f}",
                f"{token.gross_profit_usd:,.2f}",
                f"{token.travel_cost_usd:,.2f}",
                f"{token.profit_usd:,.2f}",
                f"{token.volume_usd:,.0f}",
                f"{token.roi * 100:.3f}",
                (
                    f"{token.monthly_roi * 100:.2f}"
                    if show_monthly
                    else f"{token.realised_usd_per_hour:,.2f}"
                ),
                best.route.pool.chain_id if best else "-",
                best.route.pool.dex_id if best else "-",
            ]
        )
    table = render_table(rows, headers)
    if not show_monthly:
        table += (
            f"\n\n  ROI% is the return over this {duration_hours * 60:.0f}-minute"
            " window, net of transfers, on the capital of all the token's routes."
            f"\n  A monthly projection is withheld below"
            f" {MIN_HOURS_FOR_MONTHLY_PROJECTION:.0f}h of observation:"
            " extrapolating this window to 30 days"
            "\n  would multiply it roughly"
            f" {30 * 24 / max(duration_hours, 1e-9):,.0f}x and say more about the"
            " window than about the strategy."
        )
    return table


def _realism_table(tokens: list[TokenSummary]) -> str:
    """Per token: the profit booked, and what the pre-audit model would have.

    Every column is a mechanism the audit added, so a reader can see which
    one moved the number. GROSS$ is the trades' own profit and FLAT-FEE$
    the same with every exchange leg at the flat class-A schedule; IMPACT$
    the cost of our own earlier swap on the price we then traded at;
    DRIFT$ the in-flight move applied, and CAPPED$ how much favourable
    drift the observed-gap cap took back; TRAVEL$ withdrawal fees and
    transfer gas paid out of profit, and NET$ what is left after them;
    CONSUMED the cycles the old model would have traded on liquidity we
    had already taken; COND/POOL/ADV where each drift draw came from: the
    route's own open-gap follow-ups, every route's (for want of its own),
    or an unconditional move charged whole against the trade (for want of
    any). The coin flip the last one replaced is gone. OWN-N is how many
    follow-ups the token's routes collected of their own: a route draws
    from them from the first one, so a small figure means a thin bootstrap.
    """
    headers = [
        "TOKEN", "TRADES", "GROSS$", "FLAT-FEE$", "IMPACT$", "DRIFT$",
        "CAPPED$", "TRAVEL$", "NET$", "CONSUMED", "COND/POOL/ADV", "OWN-N",
    ]
    rows = []
    for token in tokens:
        rows.append(
            [
                token.token,
                str(token.trades),
                f"{token.gross_profit_usd:,.2f}",
                f"{token.flat_fee_profit_usd:,.2f}",
                f"{token.own_impact_cost_usd:,.2f}",
                f"{token.drift_usd:+,.2f}",
                f"{token.drift_capped_usd:,.2f}",
                f"{token.travel_cost_usd:,.2f}",
                f"{token.profit_usd:,.2f}",
                str(token.declined_book_consumed),
                f"{token.conditional_drift_draws}/{token.pooled_drift_draws}"
                f"/{token.adverse_drift_draws}",
                str(token.conditional_drift_samples),
            ]
        )
    return render_table(rows, headers)


def _cost_table(tokens: list[TokenSummary], config) -> str:
    from ..core.costs import to_bps
    from ..sim.quoting import venue_fees

    def cex_fee_label(route) -> str:
        # The token market's own fee after the KCS discount, then the
        # bridge market's where the route has one. A star marks a fee the
        # venue published rather than one assumed from the flat schedule,
        # the same convention as the DEX column: the flat 8 bps was the
        # class-A figure and AKE is class C.
        fees = venue_fees(route, config)
        label = f"{to_bps(fees.cex_market_fee):.0f}bp"
        if route.bridge_symbol:
            label += f"+{to_bps(fees.effective_bridge_market_fee):.0f}"
        return label + ("*" if route.cex_fee_source == "venue" else "")

    headers = [
        "TOKEN",
        "CHAIN",
        "DEX",
        "POOL TVL$",
        "DEXFEE",
        "CEXFEE",
        "GAS$",
        "GASFROM",
        "DEXSLIP",
        "B/EVEN",
        "DEPTH",
    ]
    rows = []
    for token in tokens:
        best = token.best_route
        if best is None:
            continue
        route = best.route
        rows.append(
            [
                token.token,
                route.pool.chain_id,
                route.pool.dex_id,
                f"{route.pool.liquidity_usd:,.0f}",
                # A star marks a fee the pool itself declared rather than one
                # assumed from the venue. The unmarked ones are guesses, and
                # a guess was wrong by 75 bps on two routes that traded.
                f"{route.pool.fee * 10_000:.0f}bp"
                + ("*" if route.pool.fee_source == "declared" else ""),
                cex_fee_label(route),
                f"{route.gas_usd:.3f}",
                best.gas_source,
                f"{_dex_slippage_bps(best):.1f}bp",
                f"{best.breakeven_bps:.1f}bp",
                route.pool.reserve_source,
            ]
        )
    return render_table(rows, headers)


def _dex_slippage_bps(route_summary) -> float:
    from ..core.amm import Side, slippage_exact

    pool = route_summary.route.pool.to_pool()
    price = route_summary.route.pool.price_usd or 1.0
    notional = route_summary.capacity_usd or 0.0
    if price <= 0 or notional <= 0:
        return 0.0
    return slippage_exact(pool, notional / price, Side.SELL_BASE) * 10_000


def _verdict(
    summary: RunSummary, viable: list[TokenSummary], traded: list[TokenSummary]
) -> str:
    lines = ["\n" + "=" * 100, "VERDICT", "=" * 100]
    profitable = [token for token in summary.ranked() if token.profit_usd > 0]
    eaten = [
        token
        for token in summary.ranked()
        if token.gross_profit_usd > 0 and token.profit_usd <= 0
    ]

    if profitable:
        names = ", ".join(token.token for token in profitable[:12])
        lines.append(
            f"  {len(profitable)} token(s) turned a simulated profit net of"
            f" transfers: {names}"
        )
    if eaten:
        names = ", ".join(token.token for token in eaten[:12])
        lines.append(
            f"  {len(eaten)} token(s) profitable per trade but not after the"
            f" transfers that enabled them: {names}"
        )
    # A token whose own trades lost is not listed as having an edge,
    # whatever its screen said: the trades are the measurement.
    losing = [token for token in viable if token.trades > 0 and token.gross_profit_usd < 0]
    structural = [token for token in viable if token not in losing]
    if structural:
        names = ", ".join(token.token for token in structural[:12])
        lines.append(
            f"  {len(structural)} token(s) show a structural edge over costs"
            f" and in-flight reversal: {names}"
        )
    if losing:
        names = ", ".join(token.token for token in losing[:12])
        lines.append(
            f"  {len(losing)} token(s) showed a gap over costs on screen but"
            f" lost money on the trades they made: {names}"
        )
    unconfirmable = [
        token
        for token in summary.tokens
        if not token.is_tradeable and token.edge_p90_bps > 0
    ]
    if unconfirmable:
        names = ", ".join(token.token for token in unconfirmable[:12])
        lines.append("")
        lines.append(
            f"  {len(unconfirmable)} token(s) EXCLUDED: pool cannot be read on"
        )
        lines.append(f"  chain, so it can never be traded -- {names}")
        lines.append(
            "  These are screened every cycle and confirmed never, so they"
        )
        lines.append(
            "  accumulate an edge they have no way to act on. Uniswap V4 keeps"
        )
        lines.append(
            "  pools in one singleton contract and Curve exposes"
        )
        lines.append(
            "  coins()/balances(), so neither answers the probe."
        )

    standing = [token for token in summary.tokens if token.gap_never_closes]
    if standing:
        names = ", ".join(token.token for token in standing[:12])
        lines.append("")
        lines.append(
            f"  {len(standing)} token(s) EXCLUDED: gap present in essentially"
        )
        lines.append(f"  every cycle and never closing -- {names}")
        lines.append(
            "  A real dislocation gets competed away. One that never does is a"
        )
        lines.append(
            "  standing price difference nobody can capture: usually a transfer"
        )
        lines.append(
            "  tax, a blocked transfer path, or a token that is not the same"
        )
        lines.append(
            "  asset on both venues. Check it before believing any profit here."
        )
    if not profitable and not viable:
        lines.append(
            "  No token cleared its round-trip cost in this window. That is a"
        )
        lines.append(
            "  result, not a failure: it is what the paper predicts for liquid,"
        )
        lines.append(
            "  heavily contested pairs, where competition compresses spreads"
        )
        lines.append(
            "  below the cost of capturing them. Widen the universe to thinner"
        )
        lines.append("  mid-cap pairs, or run for longer.")

    lines.append("")
    lines.append("  Reading the columns:")
    lines.append(
        "    EDGE p90  90th-percentile observed CEX-vs-DEX gap, in bps"
    )
    lines.append(
        "    B/EVEN    round-trip cost: fees + slippage + gas, in bps"
    )
    lines.append("    HEAD      EDGE p90 - B/EVEN; must be positive to trade")
    lines.append(
        "    NETHEAD   HEAD less the route's typical move toward closing while"
    )
    lines.append(
        "              a transaction flies; SUST$/HR and the verdict use this"
    )
    lines.append("    OPP%      share of cycles where the gap cleared cost")
    lines.append(
        "    SUST$/HR  hourly profit the venues could actually support --"
    )
    lines.append(
        "              capped at a share of real flow, so a wide gap on a"
    )
    lines.append("              thin market cannot be extrapolated"),
    lines.append("    CAP$      trade size the venues absorb within slippage budget")
    lines.append(
        "              (exchange: the side the route walks, from its touch)"
    )
    lines.append("    NET$      trade profit less inventory transfers")
    return "\n".join(lines)


def write_outputs(
    summary: RunSummary,
    result: SimulationResult,
    output_dir: str | Path,
) -> dict[str, Path]:
    """Write JSON, CSV and the text report; return the paths written."""
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}

    report_path = directory / "report.json"
    report_path.write_text(
        json.dumps(summary.as_dict(), indent=2, default=str), encoding="utf-8"
    )
    written["report"] = report_path

    tokens_path = directory / "tokens.csv"
    _write_tokens_csv(summary, tokens_path)
    written["tokens"] = tokens_path

    routes_path = directory / "routes.csv"
    _write_routes_csv(summary, routes_path)
    written["routes"] = routes_path

    trades_path = directory / "trades.csv"
    _write_trades_csv(result, trades_path)
    written["trades"] = trades_path

    text_path = directory / "report.txt"
    text_path.write_text(render_summary(summary, top=50), encoding="utf-8")
    written["text"] = text_path

    return written


def _write_tokens_csv(summary: RunSummary, path: Path) -> None:
    fields = [
        "rank",
        "token",
        "score",
        "viable",
        "strategies",
        "routes",
        "trades",
        "win_rate",
        "gross_profit_usd",
        "travel_cost_usd",
        "profit_usd",
        "volume_usd",
        "capital_usd",
        "roi",
        "monthly_roi",
        "realised_usd_per_hour",
        "projected_usd_per_hour",
        "breakeven_bps",
        "edge_p90_bps",
        "edge_max_bps",
        "headroom_bps",
        "net_headroom_bps",
        "sustainable_usd_per_hour",
        "opportunity_rate",
        "capacity_usd",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for rank, token in enumerate(summary.ranked(), start=1):
            row = token.as_dict()
            row["rank"] = rank
            writer.writerow(row)


def _write_routes_csv(summary: RunSummary, path: Path) -> None:
    fields = [
        "token",
        "strategy",
        "chain",
        "dex",
        "pair",
        "cex_symbol",
        "bridge_symbol",
        "pool_liquidity_usd",
        "pool_volume_24h_usd",
        "turnover",
        "reserve_source",
        "fee_bps",
        "cex_taker_fee_bps",
        "cex_fee_source",
        "gas_usd",
        "gas_source",
        "max_notional_usd",
        "trades",
        "gross_profit_usd",
        "travel_cost_usd",
        "profit_usd",
        "breakeven_bps",
        "edge_p90_bps",
        "headroom_bps",
        "typical_closing_bps",
        "net_headroom_bps",
        "opportunity_rate",
        "capacity_usd",
        "drift_own_samples",
        "withdrawable",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for token in summary.ranked():
            for route_summary in token.routes:
                route = route_summary.route
                pool = route.pool
                writer.writerow(
                    {
                        "token": token.token,
                        "strategy": route.strategy.value,
                        "chain": pool.chain_id,
                        "dex": pool.dex_id,
                        "pair": f"{pool.base_symbol}/{pool.quote_symbol}",
                        "cex_symbol": route.cex_symbol,
                        "bridge_symbol": route.bridge_symbol,
                        "pool_liquidity_usd": round(pool.liquidity_usd, 2),
                        "pool_volume_24h_usd": round(pool.volume_24h_usd, 2),
                        "turnover": round(pool.turnover, 4),
                        "reserve_source": pool.reserve_source,
                        "fee_bps": round(pool.fee * 10_000, 2),
                        "cex_taker_fee_bps": round(route.cex_taker_fee * 10_000, 2),
                        "cex_fee_source": route.cex_fee_source,
                        "gas_usd": route.gas_usd,
                        "gas_source": route_summary.gas_source,
                        "max_notional_usd": (
                            "" if route.max_notional_usd is None
                            else round(route.max_notional_usd, 2)
                        ),
                        "trades": route_summary.trades,
                        "gross_profit_usd": round(route_summary.gross_profit_usd, 4),
                        "travel_cost_usd": round(route_summary.travel_cost_usd, 4),
                        "profit_usd": round(route_summary.profit_usd, 4),
                        "breakeven_bps": round(route_summary.breakeven_bps, 2),
                        "edge_p90_bps": round(route_summary.edge_p90_bps, 2),
                        "headroom_bps": round(route_summary.headroom_bps, 2),
                        "typical_closing_bps": round(route_summary.typical_closing_bps, 2),
                        "net_headroom_bps": round(route_summary.net_headroom_bps, 2),
                        "opportunity_rate": round(route_summary.opportunity_rate, 4),
                        "capacity_usd": round(route_summary.capacity_usd, 2),
                        "drift_own_samples": route_summary.conditional_drift_samples,
                        "withdrawable": route_summary.route.is_withdrawable,
                    }
                )


def _write_trades_csv(result: SimulationResult, path: Path) -> None:
    fields = [
        "timestamp",
        "token",
        "route_id",
        "strategy",
        "style",
        "side",
        "notional_usd",
        "profit_usd",
        "realised_spread_bps",
        "configured_spread_bps",
        "dex_drift_bps",
        "cex_drift_bps",
        "price_source",
        "flat_fee_profit_usd",
        "own_impact_bps",
        "drift_usd",
        "drift_capped_usd",
    ]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        for trade in result.trades:
            writer.writerow(trade.as_dict())
