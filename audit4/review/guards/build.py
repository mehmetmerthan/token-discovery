"""Build README.md and guards.json for the guard inventory (audit 4).

Single source: the ITEMS list below. Run:
    venv\\Scripts\\python.exe audit4\\review\\guards\\build.py
Reads nothing from the network, writes only next to this file.
"""

from __future__ import annotations

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent

# effect vocabulary
RR = "removes routes"
RT = "removes trades"
SS = "shrinks size"
LP = "lowers booked profit"
RP = "raises booked profit / trade count"
CL = "classification / reporting only"

ITEMS: list[dict] = []


def add(id, component, where, config, default, what, effect, switch, notes=""):
    ITEMS.append({
        "id": id, "component": component, "where": where, "config_key": config,
        "default": default, "what": what, "effect": effect, "switch_off": switch, "notes": notes,
    })


# ============================================================================
# (A) ENGINE
# ============================================================================
A = "engine/discovery"
add("E1", A, "arbsim/discovery/universe.py:26,107", "-", "USDT",
    "Only KuCoin markets quoted in USDT are candidates; every other quote market is skipped before counting.",
    RR, "no (constant QUOTE_CURRENCY)")
add("E2", A, "arbsim/discovery/universe.py:111", "-", "-",
    "A KuCoin market whose symbol record is not enabled for trading is dropped.", RR, "no")
add("E3", A, "arbsim/discovery/universe.py:114", "filters.min_cex_volume_24h_usd", "50000.0",
    "Token dropped when its KuCoin USDT market traded less than this in 24 h (ticker volValue).",
    RR, "--min-cex-volume / config")
add("E4", A, "arbsim/discovery/universe.py:117", "filters.max_cex_spread_bps", "200.0",
    "Token dropped when the KuCoin ticker bid/ask spread is wider than 200 bps at discovery (one snapshot).",
    RR, "config only (no CLI flag)",
    "Single ticker snapshot at discovery; wide-spread (thin) books are excluded for the whole run.")
add("E5", A, "arbsim/discovery/universe.py:121-124", "-", "-",
    "Token dropped when KuCoin's currencies endpoint has no record for the base currency.", RR, "no")
add("E6", A, "arbsim/discovery/universe.py:181-183", "-", "-",
    "A chain listing without a contract address is skipped (native coins, non-token chains).", RR, "no")
add("E7", A, "arbsim/discovery/universe.py:184-187; arbsim/config.py CHAIN_ID_MAP", "-", "-",
    "A KuCoin chain id not in CHAIN_ID_MAP (KuCoin->DexScreener) is skipped.", RR, "no (edit table)")
add("E8", A, "arbsim/discovery/universe.py:188-191; arbsim/cli.py:201-208", "filters.allowed_chains / filters.blocked_chains", "() / ()",
    "Chain allow/block list. --evm-only sets the allow list to the chains the RPC reader supports (PUBLIC_ENDPOINTS); --chains sets it explicitly.",
    RR, "leave empty (default) / omit --evm-only")
add("E9", A, "arbsim/discovery/universe.py:192-196", "filters.require_withdrawable", "true",
    "The token's listing on that chain must have deposit AND withdrawal enabled at discovery (one read); the quote asset is not checked here (see E59).",
    RR, "config false")
add("E10", A, "arbsim/discovery/universe.py:100-103,197-199; arbsim/core/costs.py:314-342,396-401",
    "filters.max_gas_usd; filters.max_gas_fraction_of_trade; fees.gas_overrides", "25.00; 0.02; {}",
    "Chain dropped when per-swap gas exceeds min($25, max_trade x 2%) = min($25, $6) at $1,000 capital. Uses the STATIC table CHAIN_GAS_USD (eth $0.05, bsc $0.006, unknown chain $0.50), not the chain read of E30.",
    RR, "raise the limits or set gas_overrides")
add("E11", A, "arbsim/discovery/discover.py:84-89,110-113", "-", "-",
    "When two KuCoin listings share one contract, only the first listing seen owns its pools; the second gets none.",
    RR, "no")
add("E12", A, "arbsim/discovery/discover.py:117-119; arbsim/discovery/pools.py:14-61", "-", "-",
    "A pool that does not contain the token address, has price_native<=0 when inverted, or sits on another chain is discarded.",
    RR, "no")
add("E13", A, "arbsim/discovery/discover.py:120-127", "-", "-",
    "When the listed token is a stablecoin and the pool's other token is itself KuCoin-listed, the pool is skipped for the stablecoin (the other token claims it).",
    RR, "no")
add("E14", A, "arbsim/discovery/pools.py:113-117", "filters.min_pool_liquidity_usd", "250000.0",
    "Pool dropped below $250,000 feed TVL.", RR, "--min-liquidity / config")
add("E15", A, "arbsim/discovery/pools.py:119-121", "filters.min_pool_volume_24h_usd", "25000.0",
    "Pool dropped below $25,000 feed 24 h volume.", RR, "--min-pool-volume / config")
add("E16", A, "arbsim/discovery/pools.py:123-125; arbsim/core/models.py:158-168", "filters.max_pool_turnover", "25.0",
    "Pool dropped when 24 h volume / TVL > 25 at discovery.", RR, "--max-turnover / config",
    "Same criterion re-applied every cycle by E40.")
add("E17", A, "arbsim/discovery/pools.py:127-129; arbsim/core/models.py:152-156", "filters.min_pool_age_days", "14.0",
    "Pool dropped when younger than 14 days. A pool with no created_at in the feed has age 0.0 and is therefore also dropped.",
    RR, "--min-pool-age 0 / config")
add("E18", A, "arbsim/discovery/pools.py:131-133", "filters.include_concentrated", "true",
    "When false, V3/V4/CL pools are dropped. Default admits them (priced by E73).", RR, "default is off-guard; --no-concentrated turns it on")
add("E19", A, "arbsim/discovery/pools.py:135-144", "filters.max_price_divergence", "0.35",
    "Pool dropped when |pool USD price / KuCoin mid - 1| > 35%, or when it has no USD price.", RR, "config")
add("E20", A, "arbsim/discovery/pools.py:146-155", "-", "0.02 (hard-coded)",
    "Pool dropped when reserves are non-positive or the reserve ratio disagrees with price_native by more than 2% after reconciliation (synthetic reserves always pass).",
    RR, "no")
add("E21", A, "arbsim/discovery/pools.py:168-179; arbsim/discovery/discover.py:137", "filters.max_pools_per_token", "3",
    "Only the 3 deepest accepted pools per token (by feed TVL, CPMM preferred on ties) become routes.", RR, "config")
add("E22", A, "arbsim/discovery/routes.py:236-238,256-258; arbsim/cli.py:212-215", "strategy.enable_two_point / strategy.enable_triangular", "true / true",
    "Topology switches; a pool of a disabled topology yields no route.", RR, "default both on; --strategy selects one")
add("E23", A, "arbsim/discovery/routes.py:260-266,310-317", "-", "-",
    "Triangular route needs a KuCoin QUOTE-USDT market for the pool's quote token (wrapped native mapped to native) that is enabled with mid>0; otherwise rejected (bridge_not_listed / bridge_no_price).",
    RR, "no")
add("E24", A, "arbsim/discovery/routes.py:333-352", "filters.max_routes", "400",
    "Duplicate pools (same chain:pair) keep one route; the list is cut to the 400 deepest pools by feed TVL.",
    RR, "--max-routes / config")
add("E25", A, "arbsim/discovery/fees.py:77-155; arbsim/cli.py:311-313; arbsim/core/costs.py:267-301", "fees.dex_fee_overrides (table only)", "{} (table default 30 bps)",
    "At start-up every pool's fee is read from chain (V3 fee(), Solidly getFee) and replaces the venue table value; unreadable pools keep the table value (e.g. pancakeswap 25, uniswap 30, unknown dex 30 bps). Not a filter; sets the cost of every cycle.",
    LP + " (either direction)", "no (always runs when an RPC client exists)")
add("E26", A, "arbsim/discovery/tax.py:43-80,96-271; arbsim/cli.py:334-374", "filters.reject_transfer_tax_tokens", "true",
    "Route dropped when its token answers any of 14 fee getters (_taxFee, liquidityFee, marketingFee, swapFee, buyTax, ...) with 0 < value <= 10,000, or when decimals() does not answer after 2 retries (fail closed), or when the route has no base address. Non-EVM routes pass. Any non-zero value drops the token; the value is not converted to a rate.",
    RR, "--allow-taxed-tokens",
    "Fails closed on RPC failure: an outage refuses routes (cli.py prints 'unverifiable').")
add("E27", A, "arbsim/discovery/depth.py:71-84,128-321; arbsim/cli.py:382-408", "- (DEFAULT_LADDER, DEFAULT_TOLERANCE_BPS)", "$25/$50/$100/$250/$500/$1,000; 25 bps",
    "Each route is quoted by the real router/QuoterV2 at the ladder sizes, both directions, against a chain-priced model. First size where router output falls short of the model by more than 25 bps stops the climb: max_notional_usd = last passing size. Failing at $25 drops the route. A quoter that returns None, or ANY exception while measuring, gives max_notional_usd = $0 (route kept, can never trade, see E61). No quoter or unreadable identity (V4, Curve): no cap.",
    RR + "; " + SS, "no switch",
    "A transient RPC error during the audit zeroes a route for the whole run.")

A = "engine/tick"
add("E28", A, "arbsim/sim/engine.py:304-329; arbsim/exchanges/kucoin.py:199-219; arbsim/sim/quoting.py:56-90; arbsim/core/costs.py:67-80",
    "fees.cex_taker_fee; fees.holds_kcs; fees.kcs_discount", "0.001 (fallback only); true; 0.20",
    "CEX fee re-read from the ticker every cycle: takerFeeRate x takerCoefficient (class 1/2/3, i.e. 10/20/30 bps), times (1 - 0.20) KCS discount = 8/16/24 bps a leg. Config fee used only when the ticker omits it. Triangular routes pay the bridge market's own class fee on the extra leg.",
    LP, "holds_kcs false raises the fee; no switch for the class")
add("E29", A, "arbsim/sim/engine.py:250-302", "rotation.transfer_status_refresh_seconds", "1800.0",
    "Every 30 min KuCoin currencies are re-read and each route's token AND quote-asset deposit/withdraw flags are replaced; E59 then blocks cycles. A failed refresh keeps the last answer.",
    RT, "0 disables re-reading (flags frozen at discovery)")
add("E30", A, "arbsim/sim/engine.py:42-47,331-440; arbsim/core/costs.py:314-383", "gas.read_from_chain; gas.refresh_seconds; gas.swap_gas_units; fees.gas_overrides", "true; 600.0; 150000; {}",
    "Per-swap gas = eth_gasPrice x 150,000 x native token KuCoin mid, re-read every 600 s; a failed read keeps the last reading for up to 3 refreshes, then falls back to CHAIN_GAS_USD (bsc $0.006, eth $0.05, arbitrum $0.031, base $0.023, other $0.50). L1 data fee of rollups excluded.",
    LP, "gas_overrides sets a fixed value; read_from_chain false uses the table")
add("E31", A, "arbsim/sim/engine.py:549-554", "-", "-",
    "A route whose KuCoin ticker is missing this cycle, or a triangular route with no bridge mid, is not screened this cycle.",
    RT, "no")
add("E32", A, "arbsim/sim/engine.py:488-495,565-576", "rpc.require_confirmation", "true",
    "The first time a supported chain returns no reading for a pool (read returns None), or the chain has no reader, the route is put in a block set and never evaluated again for the rest of the run, even if the failure was transient.",
    RT, "--allow-unconfirmed (require_confirmation false) disables the filter")
add("E33", A, "arbsim/sim/engine.py:170-174,562,577; arbsim/config.py:546", "runtime.max_evaluations_per_tick", "24 (config.py only; not in config.yaml)",
    "Only the 24 routes with the largest screened (feed) edge per cycle get level-2 books and a chain read; the rest are not evaluated that cycle.",
    RT, "--max-evaluations / config")
add("E34", A, "arbsim/sim/engine.py:451-452,601-610", "rpc.max_confirmations_per_tick", "0 (= track max_evaluations_per_tick)",
    "Cap on chain reads per cycle for selected routes (+ follow-ups). A selected route beyond the cap is evaluated unconfirmed and then skipped by E36.",
    RT, "config")
add("E35", A, "arbsim/sim/engine.py:137,579-589", "- (max_followups_per_tick)", "16",
    "At most 16 follow-up chain reads per cycle for routes whose gap was open last cycle; beyond that no drift sample is closed (feeds E67/E68).",
    RT + " (indirect)", "no (attribute)")
add("E36", A, "arbsim/sim/engine.py:116-120,630-645; arbsim/cli.py:226-229", "rpc.enabled; rpc.require_confirmation", "true; true",
    "A selected route without a chain-confirmed pool snapshot this cycle is skipped (unconfirmed_skips). With rpc.enabled false nothing is confirmed and everything trades on the feed price.",
    RT, "--allow-unconfirmed; --no-chain-confirm")
add("E37", A, "arbsim/sim/engine.py:129,197-213", "- (max_consecutive_failures)", "20",
    "Run stops after 20 consecutive failed cycles.", RT, "no")

A = "engine/bot screen"
add("E38", A, "arbsim/sim/bot.py:797-802", "-", "-",
    "Screen returns nothing when top bid/ask is missing or crossed, or the DEX reference is <= 0.", RT, "no")
add("E39", A, "arbsim/sim/bot.py:374-383,807,943; arbsim/config.py:285", "strategy.max_pool_age_seconds", "120.0 (config.py only)",
    "Pool snapshot older than 120 s (fetched_at of the feed refresh or chain read) is not screened/evaluated.",
    RT, "config (large value)")
add("E40", A, "arbsim/sim/bot.py:411-429,809,945", "filters.max_pool_turnover", "25.0",
    "Every screen and evaluation re-checks live feed 24 h volume / TVL; above 25 the cycle is refused (rejected_turnover).",
    RT, "config 0 disables (ceiling <= 0 returns True)", "Same number as E16.")
add("E41", A, "arbsim/sim/bot.py:385-409,811,947", "strategy.max_reference_divergence", "0.02",
    "Rebuilt reference (pool spot x KuCoin bridge mid) must agree with the feed's own USD price within 2%; otherwise the cycle is skipped. After a chain confirmation the feed price is scaled with the chain price, so for triangular routes this compares KuCoin's bridge mid with the feed's bridge valuation.",
    RT, "config (large value)")
add("E42", A, "arbsim/sim/bot.py:571-581,818-823", "strategy.max_tradeable_edge_bps", "1000.0",
    "Screened top-of-book edge above 1,000 bps is treated as bad data: no evaluation (the sample is still recorded for E66).",
    RT, "config (large value)")
add("E43", A, "arbsim/sim/bot.py:825-839,866-876", "strategy.min_spread_bps (auto) / strategy.spread_bps", "20 -> threshold max(10, 10) = 10 bps",
    "A route is flagged for evaluation only if the ticker touch vs the FEED pool reference shows >= 10 bps (auto_spread) or spread_bps/2 (fixed). A gap visible on chain but not on the ~30 s-lagging feed is never evaluated.",
    RT, "no direct switch (--spread changes it)")
add("E44", A, "arbsim/sim/bot.py:761-776,836-838,1031-1034", "strategy.require_reference_move; strategy.deviation_threshold_bps", "true; 5.0",
    "After a trade, no new cycle on the route until the DEX reference has moved >= 5 bps (either direction) from the reference of the last booked trade. Applied at screen and again at evaluation.",
    RT, "config require_reference_move false")
add("E45", A, "arbsim/sim/bot.py:842-863,1062-1065; arbsim/cli.py:216-219", "strategy.taker_only", "true",
    "No resting maker quotes: only an already-marketable candidate becomes a (taker) cycle; the whole maker path (E46, maker fills, worst-case maker spread) is disabled.",
    RT + " (whole maker class)", "--enable-maker")
add("E46", A, "arbsim/sim/bot.py:583-646,858-861,1066-1069", "strategy.require_demonstrated_edge; strategy.min_edge_samples", "true; 60",
    "Maker only: no quote rested until >= 60 screen samples and the p90 screened edge >= maker break-even at max trade size.",
    RT, "config (only active with --enable-maker)")

A = "engine/bot evaluate"
add("E47", A, "arbsim/sim/bot.py:919-924; arbsim/sim/bookmemory.py:178-186", "execution.model_book_memory", "true",
    "If the level-2 snapshot's sequence number equals the one this route's last fill came from, the route does not trade this cycle.",
    RT, "model_book_memory false")
add("E48", A, "arbsim/sim/bookmemory.py:188-255; arbsim/sim/bot.py:925-929", "execution.model_book_memory; execution.book_memory_seconds", "true; 120.0",
    "Each cycle's book is the venue snapshot minus every quantity our fills (any route on that market; one memory per market, engine.py:141-150) took from levels that still stand. A standing level stays reduced indefinitely; only growth above the size seen counts as new. book_memory_seconds only decides when levels are counted as held/refilled (reporting).",
    SS + "; " + RT, "model_book_memory false")
add("E49", A, "arbsim/sim/bookmemory.py:257-310", "execution.book_memory_relocation_seconds", "300.0",
    "A consumed level that left the book is re-bound to a level that newly appears on the same side with exactly (rel 1e-9) its last or first-seen size within 300 s of vanishing; the taken quantity is subtracted there. One-to-one; the most recent disappearance first; a followed order is followed as long as it keeps reappearing.",
    SS + "; " + RT, "0 forgets a level the moment it leaves")
add("E50", A, "arbsim/sim/execution.py:71-79; arbsim/sim/bot.py:939-940", "-", "-",
    "Evaluation stops when the token book is invalid, or (triangular) the bridge book is missing/invalid or bridge price <= 0.",
    RT, "no")
add("E51", A, "arbsim/sim/quoting.py:158-169; arbsim/core/amm.py:247-266; arbsim/sim/bot.py:955-957", "strategy.max_dex_slippage", "0.005",
    "Quote size capped at the input that moves the pool 0.5% on the SELL_BASE side (applied to both directions), on the model pool (synthetic half-TVL for V3, E73).",
    SS, "config")
add("E52", A, "arbsim/sim/quoting.py:172-206; arbsim/sim/bot.py:958-960", "strategy.max_cex_slippage", "0.005",
    "Quote size per side capped at the book notional within 0.5% of that side's own touch (bid side walks asks, ask side walks bids), on the memory-reduced book.",
    SS, "config")
add("E53", A, "arbsim/sim/portfolio.py:98-205; arbsim/config.py:147-206", "capital.total_usd; capital.cex_share; capital.max_trade_usd; capital.max_trade_fraction; capital.min_trade_usd", "1000.0; 0.5; 0.0; 0.30; 10.0",
    "Each side's size = min over the buckets it spends (two-point: 4 buckets of $250; triangular: CEX settlement/token/bridge $166.67 each, DEX $250 each), max trade $300 and the depth caps E51/E52; a side below $10 is set to 0. In practice max notional is $250 (two-point) and $166.67 on a triangular bid.",
    SS + "; " + RT, "--capital, --max-trade")
add("E54", A, "arbsim/sim/quoting.py:93-155; arbsim/sim/bot.py:1140-1198; arbsim/core/costs.py:142-242", "strategy.auto_spread; strategy.target_margin_bps; strategy.min_spread_bps; strategy.max_spread_bps", "true; 30.0; 20.0; 1000.0",
    "rho = break-even at the quote size (max(bid,ask,$10)) + 30 bps, clamped to [20, 1000]. Break-even = CEX taker fee(s) + DEX fee + DEX slippage (SELL_BASE side) + CEX slippage (triangular only) + stable conversion + gas/size. A cycle exists only if the CEX touch is beyond reference x (1 -/+ rho): at least 30 bps over break-even at the quote size.",
    RT, "--spread N (fixed rho, auto_spread off); target_margin_bps config")
add("E55", A, "arbsim/sim/bot.py:1200-1217; arbsim/sim/portfolio.py:216-240", "strategy.autorebalance; strategy.autorebalance_bps; strategy.inventory_low_fraction", "true; 30.0; 0.25",
    "When a bucket is below $62.50 (capital/4 x 0.25), the spread on the side that refills it is narrowed by 30 bps (not below min_spread 20). Lets near-break-even trades through on that side.",
    RP, "config autorebalance false")
add("E56", A, "arbsim/sim/bot.py:1414-1425", "-", "-",
    "Taker notional = min(quote size, notional of the levels priced at or better than the quote price): only levels that each clear rho are taken.",
    SS, "no")
add("E57", A, "arbsim/sim/bot.py:1400-1405,1306-1311,1818-1831", "(uses E29 flags)", "-",
    "No cycle when the token's or the pool quote asset's deposit or withdrawal is disabled on that chain (unknown = allowed).",
    RT, "rotation.transfer_status_refresh_seconds 0 freezes discovery flags")
add("E58", A, "arbsim/sim/bot.py:1406-1411,1833-1848", "capital.min_trade_usd", "10.0",
    "Declined when the buckets the direction spends hold less than $10 (declined_no_inventory).",
    RT, "no (depends on E53/E76)")
add("E59", A, "arbsim/sim/bot.py:723-741,743-748", "(route.max_notional_usd from E27)", "-",
    "Notional trimmed to the depth-audit ceiling; if the ceiling is below the economic floor (E61), including the $0 ceiling of a refused/errored quote, the cycle is declined (declined_shallow_pool).",
    SS + "; " + RT, "no")
add("E60", A, "arbsim/sim/bot.py:648-692,749-759; arbsim/config.py:181-200", "capital.max_participation_rate; capital.participation_warmup_seconds", "0.10; 300.0 (config.py only)",
    "Budget accrues at 10% x min(KuCoin 24 h volume fixed at discovery, live pool 24 h volume) / 86,400 per second, with 300 s credited at start; traded notional is subtracted. Notional trimmed to the budget; declined when budget < floor.",
    SS + "; " + RT, "max_participation_rate 0 (returns infinity)")
add("E61", A, "arbsim/sim/bot.py:694-721,1427-1429,1333-1335", "capital.min_trade_usd; filters.max_gas_fraction_of_trade", "10.0; 0.02",
    "Economic floor = max($10, gas / 0.02) (BSC at $0.006 gas: $10; Ethereum at $0.05: $10; at $1.00 gas: $50). Notional below it after all caps -> declined.",
    RT, "config")
add("E62", A, "arbsim/sim/bot.py:1437-1454", "-", "0",
    "A taker cycle whose decided profit (after fees, slippage, gas, own impact) is <= $0 is not sent.",
    RT, "no")
add("E63", A, "arbsim/sim/bot.py:1455-1457,1709-1710", "capital.min_profit_usd", "0.10",
    "A taker cycle with decided profit < $0.10 is not sent. Applies to the decision only; a sent cycle that drifts below it is booked.",
    RT, "config 0")
add("E64", A, "arbsim/sim/bot.py:62-89,517-569,1458-1470", "strategy.max_tradeable_edge_bps; strategy.max_outcome_multiple; strategy.min_edge_samples", "1000.0; 1.0; 60",
    "Decided trade refused (a) when its realised spread > 1,000 bps, or (b) once the route has >= 60 screen samples, when realised + cost bps exceeds the widest SCREENED edge x 1.0 (converted to the trade's price basis) + 0.01 bps. Screen samples are ticker-vs-FEED edges, so a chain-confirmed gap wider than any feed-seen gap is refused.",
    RT, "max_outcome_multiple large (config)")
add("E65", A, "arbsim/sim/bot.py:1118-1138,1476-1490; arbsim/sim/engine.py:579-589,663-665", "execution.require_own_followup (with execution.model_drift)", "true",
    "No chain-priced taker cycle until the route has one conditional drift sample of its own: a chain read <= 30 s after an evaluation where the chain-confirmed candidate was marketable. The first opportunity of every route is never traded; the follow-up read happens next cycle only if within the 16-read cap (E35).",
    RT, "require_own_followup false or model_drift false")
add("E66", A, "arbsim/sim/drift.py:134-167,223-405; arbsim/sim/bot.py:239-251,431-487", "execution.model_drift; execution.drift_seed; execution.latency_seconds", "true; 0; {} (bsc/arbitrum 2 s, base/polygon/optimism/avalanche 4 s, ethereum 15 s, other 12 s)",
    "Booked cycle displaced by a draw of the pool move during the latency: (1) own follow-ups: fewer than 8 -> the MOST adverse one; >= 8 -> bootstrap; adverse moves never scaled down for a latency shorter than the follow-up interval, scaled up by sqrt(t) for longer; favourable moves scaled by sqrt(latency/elapsed) and never above 1; follow-ups later than 30 s dropped; (2) no own follow-ups: pooled route-then-sample draw, adverse only; (3) else an unconditional move, adverse only; (4) no history: 0 (counted undrifted). Applied to usd_in; booked whatever it yields.",
    LP, "model_drift false")
add("E67", A, "arbsim/sim/bot.py:448-466,489-515", "(strategy.max_tradeable_edge_bps, max_outcome_multiple)", "-",
    "A favourable drift is cut so the implied gap does not exceed the widest screened edge (or 1,000 bps with < 60 samples); adverse drift is kept whole.",
    LP, "model_drift false")
add("E68", A, "arbsim/sim/bot.py:73,1437-1442,1572-1684", "execution.model_own_impact; own_impact.half_life_seconds", "true; 2000.0",
    "Our earlier swaps are re-applied to the observed pool when pricing a cycle, only where they make its price worse; each decays with a 2,000 s half-life, is dropped after 10 half-lives, and all are dropped once the observed price has moved past where they would have left it. Enters decided profit, so it also feeds E62/E63.",
    LP + "; " + RT, "model_own_impact false; half_life 0 = no decay")
add("E69", A, "arbsim/sim/execution.py:147-188,358-452,454-488", "runtime.orderbook_depth", "100",
    "Cycle aborted (not booked) when the CEX walk exhausts the visible 100 levels, the bridge book cannot fill the bridge quantity, or the pool cannot deliver the repurchase quantity.",
    RT, "no")
add("E70", A, "arbsim/sim/execution.py:358-403", "-", "-",
    "Assumption: taker fills walk the visible level-2 book only, no hidden liquidity, no queue position, CEX leg filled exactly as decided (not re-priced for latency).",
    "mixed (visible-only lowers; no latency on CEX leg raises)", "no")
add("E71", A, "arbsim/exchanges/dexscreener.py:218-289; arbsim/core/models.py:170-252", "filters.concentration_factor", "1.0",
    "Concentrated/unreconciled pools (reserve ratio off by > 1.5%, or labelled v3/v4/clmm/dlmm) are priced as a CPMM holding half the TVL on each side at spot; chain-confirmed V3 pools are re-synthesised the same way. Overstates slippage for real CL pools and tightens E51.",
    LP + "; " + SS, "concentration_factor > 1 uplifts depth")
add("E72", A, "arbsim/sim/execution.py:196-356; arbsim/core/amm.py", "-", "-",
    "DEX leg priced by the AMM output (fee inside amount_out, exact CPMM slippage) on the pricing pool (observed + own impact).",
    LP, "no")
add("E73", A, "arbsim/sim/execution.py:231-243,286-298,328-334", "fees.stable_conversion_fee", "0.0001",
    "1 bp charged when the pool quote is a dollar stable other than USDT.", LP, "config 0")
add("E74", A, "arbsim/sim/execution.py:163-186,406-452", "(E28 bridge fee)", "-",
    "Triangular cycle pays an extra CEX taker leg on the bridge market (bridge class fee x 0.8) walking the bridge book; buy-DEX direction buys the bridge back (Eq. 40-43).",
    LP, "no")
add("E75", A, "arbsim/sim/execution.py:215-216,270-271,325", "-", "-",
    "One swap's gas (E30) charged per cycle; triangular bridge swap on chain is not a second swap (the bridge leg is on the CEX).",
    LP, "gas_overrides")
add("E76", A, "arbsim/sim/bot.py:1711-1723,1850-1886,1888-1959; arbsim/sim/portfolio.py:243-374", "rotation.enabled; rotation.rotation_fraction; rotation.patience_seconds; rotation.withdrawal_delay_seconds; rotation.deposit_delay_seconds; rotation.default_withdrawal_delay_seconds; rotation.default_deposit_delay_seconds", "true; 0.25; 600.0; {}; {}; 900.0; 600.0",
    "Each booked cycle moves its notional between buckets. A bucket below $62.50 for 600 s is refilled with $250 from its counterpart only if nothing is pending to it and the source holds >= $312.50 (amount + low mark; buckets start at $250/$166.67). Withdrawal: KuCoin withdrawalMinFee x price, must clear withdrawalMinSize and exceed the fee; deposit: one route gas. Funds unusable in transit: withdrawal 600 s (bsc/base/arbitrum/optimism/polygon/avalanche), 900 s (ethereum); deposit 120 s (bsc, avalanche), 300 s (base/arbitrum/optimism), 600 s (polygon), 900 s (ethereum). Transfer cost subtracted from realised profit.",
    SS + "; " + RT + "; " + LP, "--no-rotation (buckets never refill: stricter)")
add("E77", A, "arbsim/sim/bot.py:1934-1943", "rotation.min_net_earnings_multiple", "2.0",
    "A transfer is requested only when the route's realised profit (net of earlier transfers) >= 2 x the transfer's cost; before a route has earned, an empty bucket waits for the opposite gap.",
    SS + "; " + RT, "config 0")
add("E78", A, "arbsim/sim/bot.py:1711-1723", "-", "-",
    "Assumption: profit credited to the CEX settlement bucket; token inventory valued at trade prices and never marked to market (price risk excluded).",
    "neither (excludes MTM)", "no")
add("E79", A, "arbsim/config.py:229-232; arbsim/sim/portfolio.py:341-346", "fees.wrapping_fee_rate; fees.wrapping_fixed_usd", "0.0025; 0.50",
    "Configured but unused: rotate() passes wrapping 0.0/0.0, so no bridge/wrapping fee is charged.",
    "none", "n/a")
add("E80", A, "arbsim/sim/engine.py:176-247; arbsim/config.py:540", "runtime.poll_interval_seconds", "6.0",
    "Decisions only once per cycle (6 s + cycle time); gaps that open and close between cycles are not seen.",
    RT, "--interval")
add("E81", A, "arbsim/sim/engine.py:546-548,686-714", "-", "-",
    "Tier-1 pool refresh from DexScreener; a refresh that cannot be oriented keeps the previous snapshot (then E39 ages it out). A declared fee is carried across refreshes.",
    RT + " (via E39)", "no")
add("E82", A, "arbsim/sim/bot.py:1062-1065,842-863", "-", "-",
    "Assumption, no cost modelled: no sandwich/MEV loss (bounded by E51), no priority fee or builder tip, no failed/reverted transaction gas, no CEX API latency beyond E66's pool-side latency.",
    RP + " (omitted costs)", "n/a")

# ============================================================================
# (B) SCANNER scripts/scan_venues.py and ANALYSER scripts/analyse_venues.py
# ============================================================================
B = "scanner"
add("S1", B, "scripts/scan_venues.py:799-1030 (parse_*_reference)", "-", "-",
    "A venue market is a candidate only if quoted in USDT and in trading status (KuCoin enableTrading, MEXC status 1, Gate tradable, Bitget/Bybit online/Trading, HTX online, BingX status 1, OKX live).",
    RR, "no")
add("S2", B, "scripts/scan_venues.py:114-130,353-358,1365-1367,1473", "- (EXCLUDED_BASES)", "stables, gold, BTC/ETH/BNB/SOL and wrapped/staked, leveraged tokens",
    "Excluded base assets never form routes.", RR, "no (edit set)")
add("S3", B, "scripts/scan_venues.py:1372-1374,1473", "--min-volume", "20000.0",
    "Market dropped below $20,000 24 h quote volume (ticker).", RR, "--min-volume 0")
add("S4", B, "scripts/scan_venues.py:188-192,1313-1315,1478", "--refresh-minutes", "30.0",
    "Where the venue publishes chain status (KuCoin, Gate, Bitget, HTX), a listing with deposit or withdrawal disabled (Gate: or withdraw_delayed) is rejected; re-read at every universe refresh. Venues that publish nothing -> transfers 'unknown', kept.",
    RR, "no")
add("S5", B, "scripts/scan_venues.py:1428-1430", "--require-known-transfers", "false",
    "When set, routes whose transfer status is not 'on' are dropped.", RR, "default off")
add("S6", B, "scripts/scan_venues.py:1301-1330,1332-1422", "--infer-tolerance", "0.05",
    "Identity: contract venues need a pool at the published (chain, address); MEXC (chainless address) takes the chain of its most liquid pool; BingX/Bybit/OKX (no contract) are matched by symbol to another venue's contract only if that pool's price is within 5% of this venue's mid.",
    RR, "--infer-tolerance")
add("S7", B, "scripts/scan_venues.py:132-135,361-369,419-420", "-", "USDT / USD stables / wrapped natives",
    "Pool counter must be USDT, another dollar stable, or WETH/WBNB/SOL; anything else (VIRTUAL, memes) is rejected (counter_not_bridgeable).",
    RR, "no")
add("S8", B, "scripts/scan_venues.py:469-471", "--min-liquidity", "50000.0",
    "Pool dropped below $50,000 feed liquidity.", RR, "--min-liquidity")
add("S9", B, "scripts/scan_venues.py:445-476,1196-1216,1486-1498", "--deep-pool-lookups", "120",
    "One pool per (chain, token): the most liquid acceptable pool from DexScreener /tokens/v1 (top pool per token); only up to 120 tokens whose top pool was unbridgeable get a deeper /token-pairs lookup.",
    RR, "--deep-pool-lookups")
add("S10", B, "scripts/scan_venues.py:487-492,1425-1427,2001-2004", "--max-mismatch", "0.35",
    "Route dropped at build, and counted unobserved in a sample, when |pool USD / venue mid - 1| > 35%.",
    RR + "; " + RT, "--max-mismatch")
add("S11", B, "scripts/scan_venues.py:1996-2000", "-", "-",
    "A route is unobserved in a sample when its ticker is missing or its pool was not refreshed by DexScreener this sample.",
    RT, "no")
add("S12", B, "scripts/scan_venues.py:478-484,2015-2028", "--margin-bps", "10.0",
    "First screen: raw ticker gap vs FEED pool price must exceed taker fee + DEX fee used for screening + 10 bps + known tax on that leg + remembered quote shortfall (S14). Screening DEX fee: known fee, else 1 bp (EVM before resolution), 10 bps (Solana), or the assumed 30/100 bps after a failed resolution. Gas, bridge hop, depth not in the threshold.",
    RT, "--margin-bps 0")
add("S13", B, "scripts/scan_venues.py:1672-1692,2022-2026", "--max-fee-reads", "40",
    "At most 40 pool fee tiers read on chain per sample; an EVM pool whose fee could not be read is evaluated at ASSUMED 30 bps (label v2) or 100 bps (anything else).",
    LP + "; " + RT, "--max-fee-reads")
add("S14", B, "scripts/scan_venues.py:1601-1605,1874,1925,2015-2019", "- (QUOTE_MEMORY_S)", "900 s",
    "After an executable quote came back below the model (scale < 1), -10,000 x ln(scale) bps is added to that (pool, direction)'s screen threshold for 15 minutes.",
    RT, "no")
add("S15", B, "scripts/scan_venues.py:2030-2048", "--max-books-per-venue", "60",
    "At most 60 level-2 books per venue per sample, widest margins first; a screened route without a book is 'unchecked' (unknown).",
    RT, "--max-books-per-venue")
add("S16", B, "scripts/scan_venues.py:563-616,1097-1170", "- (per-venue depth)", "KuCoin 100, MEXC 100, Gate 100, Bitget 150, HTX step0, BingX 100, Bybit 200, OKX 400 levels",
    "Round trip walks the displayed book only; a walk that runs out of displayed depth shrinks the notional ('capped').",
    SS, "no")
add("S17", B, "scripts/scan_venues.py:815-830,845-853,880-887,918-923,955,975-1017,1034,1431-1433,2008-2012", "--fee-discount", "false",
    "CEX taker fee: KuCoin ticker rate x class coefficient (no KCS discount); MEXC takerCommission, Gate fee, Bitget takerFeeRate where published; else schedule MEXC 5, Gate 20, Bitget 10, HTX 20, BingX/Bybit/OKX 10 bps. Platform-token discounts only with --fee-discount.",
    LP, "--fee-discount lowers it")
add("S18", B, "scripts/scan_venues.py:138-151,262-276,372-383,1819-1824", "-", "protocol-fixed V2 (uni/sushi 30, pancake 25, raydium 25); else chain tier; else assumed 30/100",
    "DEX fee: protocol constant for known V2, the tier read from the pool, or an assumed 30 bps (v2 label) / 100 bps (other). Every row records the source.",
    LP, "no")
add("S19", B, "scripts/scan_venues.py:132-135,1640-1643", "- (BRIDGE_BPS)", "usdt 0, stable 1, native 5 bps; hop 100,000 gas",
    "Counter converted back to dollars: 0/1/5 bps on the dollar side, plus a second hop's gas for native counters (not for Jupiter).",
    LP, "no")
add("S20", B, "scripts/scan_venues.py:154-161,1536-1558,2270-2289", "-", "200,000 gas/swap; L2 data $0.02 (base, arbitrum); Solana $0.01; fallback eth $2.50, bsc $0.15, base $0.05, arbitrum $0.10",
    "Gas per swap = eth_gasPrice x 200,000 x native mid (+ $0.02 L2 fee), read at start and at each 30 min refresh; if the read fails, the fallback table (up to ~25-50x the measured values) is used.",
    LP, "no")
add("S21", B, "scripts/scan_venues.py:661-741,1695-1767,2086-2099", "--max-tax-lookups", "12",
    "Tax: getter probe (E26 code) for every open-looking EVM token plus GoPlus (<= 12 lookups per sample, 0.4 req/s, 90 s pause after a refusal). GoPlus buy/sell tax charged in the leg. Blocked (never open): getter answers but no GoPlus figure; honeypot; cannot_sell_all; cannot_buy; Solana non_transferable or unpriced transfer fee. Unknown tax is charged as 0 in the scanner.",
    RT + "; " + LP, "--max-tax-lookups (count only)")
add("S22", B, "scripts/scan_venues.py:563-616", "--sizes", "100,300,1000",
    "Net of a round trip at each size = dollars received - spent - gas; CEX fee taken from tokens (buy) or dollars (sell); no transfer, no latency, no drift.",
    LP, "--sizes")
add("S23", B, "scripts/scan_venues.py:2150-2193", "--max-chain-confirms; --max-jupiter; --confirm-concurrency", "60; 8; 8",
    "Only routes whose floor-fee best net > 0 ('looks open') get a tax lookup and a confirmation slot; one slot per (pool, direction), widest margin first; at most 60 EVM confirmations and 8 Jupiter quotes per sample.",
    RT, "raise caps")
add("S24", B, "scripts/scan_venues.py:2099-2108,2140-2142,2168", "-", "-",
    "A route that looks open but was not confirmed (no slot, failure, or structurally unconfirmable such as a V4 pool id) is 'pending' and never open.",
    RT, "no")
add("S25", B, "scripts/scan_venues.py:1805-1878,743-760", "-", "-",
    "EVM confirmation: chain spot (V2 exact reserves, else CPMM on half TVL), pool fee from chain, then one executable router/QuoterV2 quote at the feed-best size; its ratio to the model (scale) is applied to every size; sizes above the quoted size are 'extrapolated' and never chosen as best.",
    SS + "; " + LP, "no")
add("S26", B, "scripts/scan_venues.py:1881-1931", "-", "1 bp stable conversion; $0.01 gas",
    "Solana confirmation: one Jupiter quote (vs USDC) at the best size sets the leg's scale; 1 bp USDC-USDT conversion; failure -> pending; sizes above it extrapolated.",
    SS + "; " + LP, "no")
add("S27", B, "scripts/scan_venues.py:2168", "-", "-",
    "'open' = best non-extrapolated net_usd > 0 AND not blocked AND not pending. No margin, no transfer cost, no latency.",
    CL, "n/a")
add("S28", B, "scripts/scan_venues.py:108-109,2325", "--chains", "bsc,base,ethereum,arbitrum,solana",
    "Only these chains are considered (Avalanche, Optimism, etc. excluded).", RR, "--chains")
add("S29", B, "scripts/scan_venues.py:1264-1289,1981-1986", "-", "-",
    "Native-counter pools are valued with this sample's CEX mid of ETH/BNB/SOL; if none, the feed's figure remains.",
    "none (data quality)", "no")
add("S30", B, "scripts/scan_venues.py:2279-2290", "--refresh-minutes", "30.0",
    "Universe, gas and tax caches rebuilt every 30 min; taxes re-asked afterwards.", "none", "--refresh-minutes")

B = "analyser"
add("S31", B, "scripts/analyse_venues.py:176-198", "-", "-",
    "A written row is 'unknown' (not open) when pending, when its DEX price source is the feed (V4 pool ids), or when open on the half-TVL model / a V3 pool without an executable quote scale.",
    RT, "no")
add("S32", B, "scripts/analyse_venues.py:201-234", "-", "-",
    "Per (route, direction, sample): no row -> 'unknown' if feed-only route, unobserved or unchecked, else 'closed'. Unknown samples do not end an episode and are excluded from 'observed'.",
    CL, "no")
add("S33", B, "scripts/analyse_venues.py:123-124,253-341", "- (TAX_ROUNDING)", "0.0005",
    "The largest GoPlus-measured tax seen for a token anywhere in the recording is charged to open rows that paid less (by > 0.0005 if measured); rows that no longer clear close. Open rows of a token whose getter answered but was never measured are dropped (unpriceable_getter).",
    RT + "; " + LP, "no")
add("S34", B, "scripts/analyse_venues.py:369-421,483-485,514-516", "-", "-",
    "Episodes: consecutive open samples; only a closed sample ends one; a re-opening offering the same resting order (same top size and same top price or all three sizes unchanged; without levels: same top price) continues the previous episode. Episode value = first sample's best net only (max 0). Upper bracket (exact VWAP) printed beside.",
    LP, "no")
add("S35", B, "scripts/analyse_venues.py:118,487-507,549-551", "- (VENUE_OUTLIER_BPS)", "150",
    "An episode whose first row has this venue's mid > 150 bps from the median of the other venues on the same contract (by symbol if no contract peer) is not counted in the route.",
    RT, "no")
add("S36", B, "scripts/analyse_venues.py:119,494-512,555,646-649", "- (MOVED_MARKET_BPS)", "100",
    "Episode on a 'moving market' when the book mid is > 100 bps from the ticker mid read earlier; counted, but a route whose largest episode is one is not clean.",
    CL, "no")
add("S37", B, "scripts/analyse_venues.py:129,344-356,577-599", "--bucket-usd", "1000.0",
    "Transfers amortised: refills = filled notional / $1,000; buy_cex_sell_dex pays the token withdrawal fee (median of the route's rows, else median of other venues for the token: 'proxied'; else unknown) + gas per refill; buy_dex_sell_cex pays gas only (USDT withdrawal uncharged, flagged).",
    LP, "--bucket-usd")
add("S38", B, "scripts/analyse_venues.py:116,126,237-248,600-611", "- (VOLUME_SHARE, MIN_SAMPLES_FOR_DAY)", "0.10; 60",
    "Daily ceiling = min(episode $ scaled to 24 h over observed time, 10% x CEX 24 h volume x median best net bps); gross and net of transfers; no daily figure below 60 observed samples; each sample counts at most 2 intervals of time.",
    SS, "no")
add("S39", B, "scripts/analyse_venues.py:117,135,612-709", "- (NOT_CLEAN, SUSPICIOUS_GAP_BPS)", "500 bps",
    "Class: manual = route-median venue outlier > 150 bps, largest episode an outlier, or any open row with book gap vs confirmed DEX price > 500 bps (then both directions); clean = identity 'contract' AND transfers 'on' AND no flag taxed_seen_elsewhere / tax_weak / tax_unchecked / moving_market_top_episode; else flagged.",
    CL, "--include-flagged (ranks all together)")
add("S40", B, "scripts/analyse_venues.py:842", "-", "-",
    "Only routes with at least one open sample are reported.", CL, "no")
add("S41", B, "scripts/analyse_venues.py:711-754", "-", "-",
    "Totals: overlapping episodes on the same pool+direction or the same CEX book+direction are counted once at the largest; the net total charges each episode its refill share and floors it at 0 (a losing episode is skipped).",
    LP, "no")
add("S42", B, "scripts/analyse_venues.py:12,139,951-953", "- (UNPRICED_TRANSFER)", "-",
    "'clean, all legs priced' excludes routes flagged transfer_cost_unknown or usdt_withdrawal_uncharged.",
    CL, "no")

# ============================================================================
# (C) AUDIT3 REPLAY
# ============================================================================
C = "replay3"
add("R1", C, "audit3/replay/replay3.py:45-55", "- (constants)", "margin 30, min spread 20, max 1000, min trade $10, min profit $0.10, max trade $300, gas fraction 0.02, DEX/CEX slippage 0.005, repeat 5 bps, max edge 1000",
    "Engine defaults hard-coded in the replay.", "-", "Cell fields override some (margin_bps, max_trade)")
add("R2", C, "audit3/replay/replay3.py:141-195", "- (loader)", "levels<=50; missing cex fee 10 bps, bridge 10, dex 25, kcs 0.2",
    "Rows without bids, asks or reference are skipped; duplicate timestamps dropped; books cut to 50 levels; missing fee fields default as listed.",
    RT + " (data)", "no")
add("R3", C, "audit3/replay/replay3.py:85-97,433-436", "- (nominal)", "300.0",
    "Pool depth = CPMM whose exact slippage for a $300 sell equals the recorded dex_slip_bps (the engine's synthetic half-TVL depth, or chain reserves where the recorder used them).",
    SS + "; " + LP, "no")
add("R4", C, "audit3/replay/replay3.py:900-902; run_replay.py:27-29", "Cell.cadence; Cell.phase", "6; 0",
    "Decisions only on every 6th row (~6 s); phase 0..5 run separately for phase_delivered.",
    RT, "cell one_second")
add("R5", C, "audit3/replay/replay3.py:284-407,901-912", "Cell.memory; Cell.memory_every_row", "exact; false",
    "Book memory as the engine (E48/E49): standing levels reduced, vanished level re-bound by exact size within 300 s; memory fed decision rows only.",
    SS + "; " + RT, "cells mem_none / mem_price / mem_pct1")
add("R6", C, "audit3/replay/replay3.py:929-931", "-", "-",
    "Empty or crossed book: no decision; the condition flag is reset.", RT, "no")
add("R7", C, "audit3/replay/replay3.py:932-942", "Cell.bucket; Cell.max_trade; Cell.cex_depth_cap", "0 (unbounded) in engine cell; 300; true",
    "Size = min(inventory (unbounded when bucket 0), $300, DEX cap 0.5% on R3 pool, CEX depth within 0.5% of the touch); a side under $10 -> 0.",
    SS, "cells a2x_* (no CEX cap), inv_* (buckets)")
add("R8", C, "audit3/replay/replay3.py:943-958", "Cell.breakeven_nominal", "None",
    "Break-even at max(bid, ask, $10): CEX fee x (1 - kcs) x fee_scale, bridge fee (triangular), pool fee, DEX slippage, CEX slippage (triangular), gas/size. No stable-conversion term.",
    RT, "cell breakeven_nominal")
add("R9", C, "audit3/replay/replay3.py:959-965", "Cell.margin_bps; Cell.tax_buy/tax_sell", "30; per route",
    "rho = clamp(break-even + tax of the side's pool leg + 30 bps, 20, 1000); marketable when bid price >= best ask or ask price <= best bid.",
    RT, "cell margin_10")
add("R10", C, "audit3/replay/replay3.py:966-969", "Cell.repeat_guard", "true",
    "Repeat guard: no trade until the reference moved >= 5 bps from the last trade's reference.",
    RT, "cells a2_*")
add("R11", C, "audit3/replay/replay3.py:970-977", "Cell.require_followup", "true",
    "The follow-up counter increases on each decision row that follows a row where the condition held; no trade while it is 0, so the route's first marketable decision is never traded.",
    RT, "cells a2_*")
add("R12", C, "audit3/replay/replay3.py:978-982", "-", "-",
    "Bid side has priority when both are marketable; notional = min(size, notional crossing the quote price).",
    SS, "no")
add("R13", C, "audit3/replay/replay3.py:983-988,993-994", "(row max_notional_usd from the recorder's depth audit)", "-",
    "Notional capped at the recorded depth ceiling; if the ceiling is below the floor max($10, gas/0.02) the decision is skipped; notional below the floor -> skipped.",
    SS + "; " + RT, "no")
add("R14", C, "audit3/replay/replay3.py:989-992", "Cell.turnover_cap", "0 (off in every cell)",
    "Optional cap to a share of venue turnover, pro-rated over the window. Not used by any defined cell: the replay has no participation cap (engine E60).",
    SS, "is off")
add("R15", C, "audit3/replay/replay3.py:879-897,1103-1108", "Cell.half_life", "2000.0",
    "Own impact: pending swaps re-applied only when adverse, decayed with a 2,000 s half-life, dropped after 12 half-lives; unlike the engine (E68) there is no reconciliation when the observed price moves past them.",
    LP + "; " + RT, "cells imp_0 / imp_300 / imp_inf")
add("R16", C, "audit3/replay/replay3.py:475-513,995-1004", "-", "$0.10; 1000 bps",
    "Decided cycle priced leg by leg; skipped when the CEX walk is exhausted, decided profit < $0.10, or decided profit/notional > 1,000 bps. (No outcome-believability vs observed maximum, no reference-trust check, no stale-pool or live turnover check: E39-E41, E64 absent.)",
    RT, "no")
add("R17", C, "audit3/replay/replay3.py:456-472; run_replay.py:27-29", "Cell.bridge_half_spread", "0.0001",
    "Triangular bridge leg walks the recorded 5-level bridge book; beyond it, mid -/+ 1 bp but no better than the last recorded level; bridge fee charged.",
    LP, "no")
add("R18", C, "audit3/replay/replay3.py:815-834,1006-1012", "Cell.latency; Cell.fresh_pool; Cell.max_landing_wait", "2.0; true; 60.0",
    "Delivered: the DEX leg is re-priced on the first NEW pool observation at or after decision + 2 s (EVM: a later block than the decision's; Solana: an aggregate price observed at/after landing); no new observation within 60 s -> decision skipped; recording end -> replay stops.",
    LP + "; " + RT, "cells engine_stale (fresh_pool false), lat_1/lat_4, *_chainlat")
add("R19", C, "audit3/replay/replay3.py:516-544", "-", "-",
    "Delivered for buy-DEX: the same quote buys more/fewer tokens on the later pool; the token shortfall/excess vs what was sold at the exchange is valued at the later pool price. CEX leg as decided.",
    LP, "no")
add("R20", C, "audit3/replay/replay3.py:1014-1025", "-", "-",
    "Every trade needs rows at t+1 s and t+6 s for the persistence measure; if the recording ends first, the replay stops (last opportunities dropped).",
    RT, "no")
add("R21", C, "audit3/replay/replay3.py:1026-1046", "Cell.strict", "false (true in strict cells)",
    "Strict: only the part of each taken level still standing 1 s later fills; if that notional is below the floor the trade delivers $0.",
    SS + "; " + LP, "cells strict / a2_strict / inv_1000_strict")
add("R22", C, "audit3/replay/replay3.py:1067-1087", "Cell.arrival", "None (0.2 in arrive cells, 0.02 tokyo)",
    "Arrival: the exchange leg is re-priced on the book 'arrival' s after the decision (KuCoin: event log if within 60 s; others: next 1 s row), after our remembered fills, with the pool at landing; exhausted -> $0.",
    LP, "cells arrive, rest_engine, tokyo*")
add("R23", C, "audit3/replay/replay3.py:547-636,1049-1066", "Cell.swap_first; Cell.hedge_delay; Cell.ioc_margin_bps", "false (true in live cells); 0.3; 25.0",
    "Live design: swap lands first; 0.3 s later one IOC on the exchange limited at the WORST decided level -/+ 25 bps on the book then (after our fills); the unfilled part is unwound as a market walk through the rest of the book after fee (beyond the book at the last level's price) and counted as a halt; the replay continues after a halt.",
    LP, "cells live_ioc*, tokyo_live*")
add("R24", C, "audit3/replay/replay3.py:639-742,913-919,1097", "Cell.bucket; Cell.rotate; Cell.withdraw_*; Cell.withdraw_delay; Cell.deposit_delay", "per cell ($500/$1,000/$2,000); true; see R25; 900; 600",
    "Inventory cells: 4 buckets (5 triangular) of 'bucket' each; available = min of the direction's buckets; a bucket below 25% for 600 s is refilled with one bucket from its counterpart only if none pending, source >= 1.25 buckets, and realised profit - paid >= 2 x cost; withdrawal fee from R25, deposit = gas; delays 900/600 s (assumed).",
    SS + "; " + RT + "; " + LP, "bucket 0 (unbounded); rotate false = never refill")
add("R25", C, "audit3/replay/run_batch.py:44-63,124-127,145-148", "- (fee_for)", "assumed $1 token / $1 quote; 900/600 s",
    "Withdrawal fees: KuCoin routes use KuCoin currencies (cached) withdrawalMinFee of the token x first-row mid, and USDT withdrawalMinFee on the chain as the quote fee; other venues the scan's withdraw_fee_usd; else $1/$1 'assumed'. For triangular routes the quote fee is USDT's fee in units x the bridge price (quote_usd = quote_units x rows[0].bridge).",
    LP + "; " + SS, "no",
    "Observed: unit mismatch for triangular routes. Cached KuCoin USDT fee is 1 unit on bsc/avaxc/arbitrum, 5.5 on eth, none on base (defaults 1.0); multiplied by the bridge price it prices a quote withdrawal at ~1 x AVAX mid for COQ via AVAX and ~1 x ETH mid (thousands of dollars) for a base route via ETH, instead of the bridge asset's own fee (AVAX 0.06, ETH 0.0001 on base). With the 2x-earned rule (R24) such refills are effectively never paid.")
add("R26", C, "audit3/replay/replay3.py:1109-1150", "-", "-",
    "net = realised (delivered, strict, or arrived/live) - transfer cost; token and bridge inventory mark-to-market reported separately (low/high/end), not in net.",
    CL, "n/a")
add("R27", C, "audit3/replay/replay3.py:1119-1124", "- (project gate)", ">= 10 trades; delivered > 0; delivered >= 50% of decided; >= 30% of taken notional still at its price 6 s later",
    "The project's gate, computed per cell; the verdict uses it from the 'engine' cell, which has unbounded inventory (bucket 0).",
    RT + " (route verdict)", "no")
add("R28", C, "audit3/replay/run_batch.py:92-121,151-167,178-179", "--screen; --full", "engine,arrive,strict,inv_1000,margin_10; core",
    "Route files with < 60 rows skipped; the full cell grid and 6 phases are run only for routes that traded in a screen cell.",
    RT + " (coverage)", "flags")
add("R29", C, "audit3/replay/run_batch.py:66-89,183-184", "--taxes", "audit3/candidates/tax_from_scan.json,audit3/candidates/tax_lookup.json",
    "Tax per (chain, token) from the scan's GoPlus readings, overridden by tax_lookup.py where the scan had none; missing -> 0 with source 'none'; missing figures -> source 'unpriced:...'. Charged in the pool leg (tax_buy/tax_sell) and in rho (R9).",
    LP + "; " + RT, "no")
add("R30", C, "audit3/replay/run_batch.py:131-132,147-148,185-195; audit3/replay/jupiter_match.py:1-21,99-110", "--jupiter-excess; --jupiter-size", "None; 100.0",
    "Solana correction: per mint, the median excess of executable Jupiter price over the replay's pool model at $100 is added to tax_buy/tax_sell for decision and outcome; a negative excess is credited. Mints without a match get no correction.",
    LP + " (or raises when negative)", "omit --jupiter-excess")
add("R31", C, "audit3/replay/run_replay.py:27-29,130-131", "ENGINE cell; CHAIN_LATENCY", "cadence 6, latency 2, memory exact, half-life 2000, bucket 0, repeat guard, follow-up, bridge half spread 1 bp; bsc/arb 2, base/op/avax 4, eth 15, solana 2 s",
    "Definition of the 'engine' cell and of the chain latencies used by *_chainlat cells.", "-", "cells")

C = "audit3 verdict"
add("R32", C, "audit3/final_table.py:101-112; audit3/NOTES.md:166-178", "- (pre-set rule 1-3)", "-",
    "PROFITABLE in a recording requires: (1) engine-cell gate (R27) passes; (2) live_ioc_inv1000 net > $0 after transfers; (3) tax_source not 'none', not 'unpriced...', and not blocked.",
    RT + " (route verdict)", "no")
add("R33", C, "audit3/final_table.py:31-33,57-82,113-124; audit3/replay/forensics.py:55-135; audit3/recorder/record.py:88,508-510", "- (STANDING_SHARE, STANDING_MIN, AGREE_BPS)", "0.70; 60 min; 100 bps",
    "(4) Standing gap: on one side the touch-vs-pool gap exceeds the recorded break-even (recorder: fees + slippage + gas/$300, no margin) in >= 70% of rows AND for an unbroken stretch >= 60 min (rows <= 5 s apart). A standing route fails unless transfers are shown open (transfer_status deposit and withdraw True) AND no other venue on the same contract differs from the pool by > 100 bps (no other venue = no objection).",
    RT + " (route verdict)", "no")
add("R34", C, "audit3/replay/forensics.py:151-156; audit3/final_table.py:59-60", "-", "-",
    "Forensics run only for routes passing the gate in engine, inv_1000 or arrive; a route without forensics is 'not measured' and treated as not standing.",
    "none (coverage)", "--routes")
add("R35", C, "audit3/final_table.py:144-148", "-", "-",
    "Routes with no trade in the engine cell get no verdict ('quiet').", RT + " (route verdict)", "no")
add("R36", C, "audit3/final_table.py:241-276; audit3/replay/analyse_triggered.py:1-15,57; audit3/NOTES.md:206-214", "--triggered", "-",
    "PASS only if PROFITABLE in every recording given. Solana routes: day-1 replay AND the triggered test (>= 10 triggers and executable profit sum > 0) replaces day 2; no trigger -> not confirmed.",
    RT + " (route verdict)", "no")
add("R37", C, "audit3/replay/analyse_triggered.py:7-14", "-", "<= 1 trigger per route per 20 s (2 min while open)",
    "Triggered test measures executable Jupiter quotes at the replay's own triggers, exchange leg on the trigger-time book ('after' variant on the book when the quote returns).",
    CL, "no")
add("R38", C, "audit3/final_table.py:224-239", "-", "-",
    "System total de-duplicated: one route per shared exchange book, pool, or Solana mint (best net kept).",
    LP + " (total)", "no")
add("R39", C, "audit3/final_table.py:85-98,153-171,206; audit3/phase3/turnover.py", "--turnover; --hedge", "off",
    "Best-10-minute share, turnover share (replay notional / venue 1-min-candle turnover), token MTM range and perpetual availability are printed; none enters the verdict.",
    CL, "n/a")
add("R40", C, "docs/independent-audit-2026-09-26.md:58-66,204-214; audit3/NOTES.md:318-321", "- (manual)", "no coded threshold",
    "Credibility judgment after the rule: AIXBT (219%/1,307%), CLANKER (229%/243%), DEUS (55%/78% of KuCoin turnover) called 'not credible'; survivors at 0.5-9%; MEXC TATSU at 35.9%/6.0% not judged on turnover.",
    RT + " (manual)", "n/a")
add("R41", C, "docs/independent-audit-2026-09-26.md:209-214,58-64", "- (manual)", "-",
    "Routes on venues without public transfer status (MEXC, Bybit, BingX) called 'unverifiable', not 'survives', whatever their figures.",
    RT + " (manual)", "n/a")
add("R42", C, "audit3/NOTES.md:176-177", "-", "window net x 24 / hours",
    "Daily figures = the recording's live_ioc_inv1000 net scaled by 24/window hours; routes judged one by one, never pooled.",
    CL, "n/a")


INTERACTIONS = [
    ("Chain-only gaps removed twice", "E43 flags on the lagging feed price; E64(b) then refuses any decided gap wider than the widest feed-seen edge. A gap that exists only on the chain-confirmed price never reaches evaluation (E43), and if the feed later shows a smaller one, the trade on the larger chain gap is refused (E64). E36/E32 add a third condition (confirmation) on the same routes."),
    ("Four guards against re-taking the same gap", "E44 (reference must move 5 bps), E47 (same book sequence refused), E48/E49 (taken quantity stays subtracted, moved orders followed) and E68 (our swap stays in the pool) all remove or shrink follow-up trades on one gap; the replay mirrors them in R10, R5, R15."),
    ("Size is the minimum of eight caps", "E51 DEX 0.5%, E52 CEX 0.5% from touch, E53 buckets/$300, E56 crossing depth at rho, E59 depth-audit ceiling, E60 participation 10%, E76/E77 inventory after transfers; then E61 drops anything under max($10, gas/2%). Any one binding can remove a trade via E61."),
    ("Stacked decision floors", "E54 (30 bps over break-even at the quote size), E62 (> $0), E63 (>= $0.10), E61 (notional floor). E54 is computed at the quote size while the traded size is the crossing depth (E56), so gas per dollar at the traded size can exceed the break-even used for rho."),
    ("First trade removed, second charged the worst", "E65 skips a route's first chain-confirmed opportunity; E66 then charges the most adverse of fewer than 8 own follow-ups. Replay: R11 skips the first marketable decision (it does not use E66; it re-prices on the real later pool, R18)."),
    ("Transfer status checked in three places", "E9 at discovery (token only), E29+E57 at runtime (token and quote asset), S4 in the scanner at build and on refresh; R33 uses transfer_status for standing routes; R41 manual."),
    ("Fail-closed on tooling failures", "E26 (probe unreachable -> route dropped), E27 (any exception -> ceiling $0 -> E59 declines every cycle), E32 (one unreadable read -> blocked for the run), S24 (unconfirmed -> pending). CLAUDE.md's lesson says 'do not treat could not measure as evidence against a pool'; E27/E32 do exactly that for transient errors (listed, not judged)."),
    ("Rotation rarely fires with default buckets", "E76 needs the source bucket >= $312.50 while buckets start at $250 ($166.67 CEX triangular) and requires E77 (earned >= 2x cost); until a flow has grown the source, an empty bucket stays empty and E58 declines that direction."),
    ("Discovery and live turnover", "E16 at discovery and E40 every cycle apply the same 25x volume/TVL ceiling; a pool can pass one and fail the other."),
    ("Thin-book exclusions", "E4 (ticker spread <= 200 bps) and E19/S10 (price divergence) remove wide/odd books before any gap is observed; S35/S39 remove venue-outlier episodes afterwards."),
    ("Replay engine cell vs engine", "The replay 'engine' cell (R31) has unbounded inventory, no participation cap (R14 off), no outcome-believability (E64b), no reference-trust (E41), no stale-pool (E39), no live turnover (E40), no drift model (replaced by the real later pool, R18), 1 bp bridge spread, $300 max trade (engine's buckets limit to $250/$166.67). The verdict's inventory condition comes from live_ioc_inv1000 with $1,000 buckets (4x the engine's $250)."),
    ("Break-even without margin vs with", "R33's standing test and the recorder's break-even use no margin; trading needs +30 bps (E54/R9); the scanner's 'open' (S27) needs only net > $0 at some size; the scanner's first screen (S12) uses a 10 bps margin."),
    ("Volume caps in three forms", "E60 engine participation 10% of min(CEX volume at discovery, pool volume); S38 analyser 10% of CEX 24 h volume x median bps; R14 off in the replay, replaced by the manual turnover judgment R40."),
    ("Triangular quote-fee units", "R25's quote withdrawal fee for triangular routes multiplies USDT fee units by the bridge price; combined with R24's 2x-earned rule it blocks quote-asset refills on routes whose bridge is expensive (ETH, AVAX)."),
]


def md_escape(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def main() -> None:
    (HERE / "guards.json").write_text(json.dumps(ITEMS, indent=1, ensure_ascii=False), encoding="utf-8")
    counts: dict[str, int] = {}
    for item in ITEMS:
        counts[item["id"][0]] = counts.get(item["id"][0], 0) + 1
    lines = [
        "# Guard inventory: every filter, cap, threshold and assumption that removes, shrinks or lowers a trade",
        "",
        "Audit 4, 2026-09-29. Read-only inventory of the code on branch `independent-audit-4` (no judgment of necessity).",
        f"{len(ITEMS)} items: {counts.get('E', 0)} engine (E), {counts.get('S', 0)} scanner/analyser (S), "
        f"{counts.get('R', 0)} audit-3 replay/verdict (R).",
        "",
        "- (A) engine: `arbsim/discovery/*`, `arbsim/sim/*`, cost/fee/AMM helpers they call in `arbsim/core` and `arbsim/exchanges`, `arbsim/cli.py`, `config.yaml` / `arbsim/config.py`.",
        "- (B) `scripts/scan_venues.py`, `scripts/analyse_venues.py`.",
        "- (C) `audit3/replay/replay3.py`, `run_batch.py` (+ `run_replay.py` cell definitions), `forensics.py`, `audit3/final_table.py`, and the verdict rule in `audit3/NOTES.md` / judgments in `docs/independent-audit-2026-09-26.md`.",
        "",
        "Machine-readable copy: `guards.json` (same fields). Generated by `build.py` in this folder "
        "(`venv\\Scripts\\python.exe audit4\\review\\guards\\build.py`).",
        "",
        "Effect column vocabulary: *removes routes* (before simulation), *removes trades*, *shrinks size*, "
        "*lowers booked profit*, *raises booked profit / trade count*, *classification / reporting only*. "
        "'config.py only' marks a key that exists in `arbsim/config.py` with a default but is absent from `config.yaml` "
        "(it can still be set there; the loader validates keys).",
        "",
        "Items worth a second look when necessity is judged (facts only, no verdict): E4, E17 (no created_at = age 0), "
        "E26 (any non-zero getter value drops the token), E27 and E32 (transient RPC errors zero or block a route for the run), "
        "E43 + E64 (chain-only gaps), E76 (rotation source threshold above the starting bucket), E79 (configured wrapping fees unused), "
        "R25 (triangular quote-fee unit mismatch), R40/R41 (manual, uncoded thresholds).",
        "",
    ]
    for prefix, title in (("E", "(A) Engine"), ("S", "(B) Scanner and analyser"), ("R", "(C) Audit-3 replay and verdict")):
        lines += [f"## {title}", "",
                  "| id | component | where (file:line) | config key | default | what it does | effect | switch off | notes |",
                  "|---|---|---|---|---|---|---|---|---|"]
        for item in ITEMS:
            if not item["id"].startswith(prefix):
                continue
            lines.append("| " + " | ".join(md_escape(item[k]) for k in (
                "id", "component", "where", "config_key", "default", "what", "effect", "switch_off", "notes")) + " |")
        lines.append("")
    lines += ["## Interactions", "", "| # | interaction | detail |", "|---|---|---|"]
    for n, (title, detail) in enumerate(INTERACTIONS, 1):
        lines.append(f"| I{n} | {md_escape(title)} | {md_escape(detail)} |")
    lines.append("")
    (HERE / "README.md").write_text("\n".join(lines), encoding="utf-8")
    print(f"{len(ITEMS)} items written ({counts}); {len(INTERACTIONS)} interactions")


if __name__ == "__main__":
    main()
