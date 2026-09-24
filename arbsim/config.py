"""Configuration: defaults, YAML loading and CLI overrides.

Every knob the paper treats as a design decision -- the spread ``rho``, the
maximum trade volume, the deviation threshold that triggers a requote, the
fee schedule -- is exposed here rather than hard-coded, because the paper's
central finding is that those choices are what decide whether a given
environment is profitable at all.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, fields, is_dataclass
from pathlib import Path
from typing import Any

import yaml

# Quote assets that are treated as US dollar equivalents on a DEX.  A pool
# quoted in one of these supports a two-point route; anything else needs the
# triangular construction.
STABLE_SYMBOLS: frozenset[str] = frozenset(
    {
        "USDT",
        "USDC",
        "DAI",
        "BUSD",
        "TUSD",
        "FDUSD",
        "USDE",
        "USDD",
        "PYUSD",
        "USDP",
        "LUSD",
        "USDB",
        "SUSD",
        "USDBC",
        "AXLUSDC",
        "USDT0",
        "USD1",
    }
)

# Wrapped natives normalised to the ticker KuCoin lists them under, so that
# a WETH-quoted pool resolves its bridge leg to the ETH-USDT market.
WRAPPED_NATIVE_MAP: dict[str, str] = {
    "WETH": "ETH",
    "WBNB": "BNB",
    "WMATIC": "MATIC",
    "WPOL": "POL",
    "WSOL": "SOL",
    "WBTC": "BTC",
    "WAVAX": "AVAX",
    "WFTM": "FTM",
    "WSEI": "SEI",
    "WCRO": "CRO",
    "WCELO": "CELO",
    "WKAVA": "KAVA",
    "WTON": "TON",
    "WS": "S",
    "WHYPE": "HYPE",
    "WBERA": "BERA",
    "WAPT": "APT",
    "WSUI": "SUI",
    "CBBTC": "BTC",
    "WEETH": "ETH",
    "WSTETH": "ETH",
}

# KuCoin chain identifier -> DexScreener chain identifier.
CHAIN_ID_MAP: dict[str, str] = {
    "eth": "ethereum",
    "erc20": "ethereum",
    "bsc": "bsc",
    "bep20": "bsc",
    "matic": "polygon",
    "polygon": "polygon",
    "arbitrum": "arbitrum",
    "arbitrum_one": "arbitrum",
    "optimism": "optimism",
    "base": "base",
    "avaxc": "avalanche",
    "avax_cchain": "avalanche",
    "sol": "solana",
    "seievm": "sei",
    "sei": "sei",
    "sui": "sui",
    "aptos": "aptos",
    "ton": "ton",
    "ton2": "ton",
    "trx": "tron",
    "trc20": "tron",
    "linea": "linea",
    "scroll": "scroll",
    "zksync2": "zksync",
    "zksync": "zksync",
    "blast": "blast",
    "mantle": "mantle",
    "celo": "celo",
    "ftm": "fantom",
    "sonic": "sonic",
    "cronos": "cronos",
    "hype": "hyperliquid",
    "bera": "berachain",
    "unichain": "unichain",
    "abstract": "abstract",
    "world": "worldchain",
    "kava": "kava",
    "etherlink": "etherlink",
    "gravity": "gravity",
    "taiko": "taiko",
    "mode": "mode",
}


class _StrictLoader(yaml.SafeLoader):
    """SafeLoader that refuses duplicate keys instead of taking the last.

    YAML's own rule is last-one-wins, silently. Editing this file by hand
    left two ``taker_only`` entries in the strategy section, one true and
    one false, and the loader took the false -- quietly reverting a change
    that every test and comment said was in force. A config that lies about
    itself is worse than one that fails to load.
    """


def _no_duplicate_keys(loader, node, deep=False):
    mapping = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(
                f"duplicate config key {key!r} at line "
                f"{key_node.start_mark.line + 1}; YAML would silently keep "
                "only the last one"
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys
)


@dataclass
class CapitalConfig:
    """Capital deployed and how a trade may be sized against it."""

    total_usd: float = 1_000.0
    """Total simulated capital. Overridable at runtime with ``--capital``."""

    max_trade_usd: float = 0.0
    """Absolute cap on one trade (``max_vol``). 0 derives it from the split."""

    max_trade_fraction: float = 0.30
    """Cap on one trade as a fraction of capital when ``max_trade_usd`` is 0."""

    min_trade_usd: float = 10.0
    """``min_vol``: below this no quote is placed (Section 3.2, step 1).

    This is a *venue* floor, matching the paper: KuCoin enforces a minimum
    order size, so a smaller quote cannot be placed at all.  It says nothing
    about whether a trade is worth making.
    """

    min_profit_usd: float = 0.10
    """Economic floor: don't book a cycle expected to earn less than this.

    Distinct from ``min_trade_usd``, which is a venue constraint.  A $10
    trade at 30 bps earns three cents, which no real system would spend a
    transaction, a nonce and the risk of an unhedged leg on -- yet it clears
    the venue minimum and would otherwise be counted as a win, padding the
    trade count with noise.  The paper's own deployments averaged $5.57 to
    $10.04 per trade, so a floor here is realistic rather than conservative.
    """

    cex_share: float = 0.5
    """Fraction of capital held at the CEX; the remainder sits on-chain."""

    max_participation_rate: float = 0.10
    """Largest share of a market's contemporaneous flow a route may take.

    Without this a real but thin dislocation gets harvested without limit.
    One run booked 48 GIGGLE trades in twenty minutes -- $7,884 against a
    market whose entire 24h turnover was $102,185, so **556% of the volume
    that actually occurred in the window**, 38 of 48 clips in the same
    direction. The gap was genuine and chain-confirmed; repeating it that
    many times was not possible, because our own flow would have consumed
    the book long before the forty-eighth trade.

    Budget accrues with elapsed time against the slower of the CEX market
    and the DEX pool, since either can bind.
    """

    participation_warmup_seconds: float = 300.0
    """Flow a route is credited with at start-up, so a fresh run can trade.

    Budget otherwise begins at zero and the first cycles could never fill.
    """

    def resolved_max_trade_usd(self) -> float:
        if self.max_trade_usd > 0:
            return self.max_trade_usd
        return self.total_usd * self.max_trade_fraction


@dataclass
class FeeConfig:
    """Trading fee schedule."""

    cex_maker_fee: float = 0.001
    """KuCoin VIP0 maker fee before discounts."""

    cex_taker_fee: float = 0.001
    """KuCoin VIP0 taker fee before discounts."""

    holds_kcs: bool = True
    """Whether the 20% KCS fee discount applies (Section 3.1)."""

    kcs_discount: float = 0.20

    stable_conversion_fee: float = 0.0001
    """Cost of a USDC/USDT conversion at the CEX (SEI deployment, note 18)."""

    dex_fee_overrides: dict[str, float] = field(default_factory=dict)
    gas_overrides: dict[str, float] = field(default_factory=dict)

    wrapping_fee_rate: float = 0.0025
    """Bridge/wrapping variable fee; the paper's DeFiChain provider charged 25 bps."""

    wrapping_fixed_usd: float = 0.50
    """Fixed destination-chain fee charged by the bridge."""


@dataclass
class StrategyConfig:
    """Quoting and monitoring parameters (Section 3.2)."""

    spread_bps: float = 120.0
    """``rho``: the configured cross-exchange spread on each side."""

    auto_spread: bool = True
    """Derive ``rho`` per route from its break-even cost plus a target margin.

    The paper uses one hand-tuned ``rho`` per deployment (120 bps on
    DeFiChain, 75 bps on SEI) chosen from that environment's cost structure.
    Scanning hundreds of routes with heterogeneous fees and gas makes a
    single constant meaningless, so by default each route gets its own
    ``rho = breakeven + target_margin_bps``, floored at ``min_spread_bps``.
    Set false to force ``spread_bps`` everywhere.
    """

    target_margin_bps: float = 30.0
    """Margin above break-even when ``auto_spread`` is on."""

    min_spread_bps: float = 20.0
    max_spread_bps: float = 1_000.0

    deviation_threshold_bps: float = 5.0
    """Requote trigger for steps 3b/3c (Eq. 30, 31)."""

    max_reference_divergence: float = 0.02
    """How far the reconstructed DEX price may sit from the feed's own.

    A route's reference price is rebuilt as ``pool spot x bridge price``.
    The data feed independently publishes a USD price for the same token, so
    the two must agree.  When they do not, either the pool snapshot, the
    bridge quote, or the pair's orientation is wrong -- and the difference
    would be read as an arbitrage gap that does not exist.  Routes failing
    this check are skipped for the cycle rather than traded.
    """

    max_tradeable_edge_bps: float = 1_000.0
    """Largest cross-exchange gap treated as real rather than as bad data.

    The paper's most profitable single trade realised 1,070 bps against an
    average of 154 bps, so gaps of a few hundred basis points genuinely
    occur on mid-cap pairs.  An apparent 40% gap on a token quoted on both
    venues does not: it is a stale or mispriced pool snapshot.  Trading it
    would manufacture profit from a feed artefact, so such edges are counted
    and reported but never executed.
    """

    max_pool_age_seconds: float = 120.0
    """Refuse to trade a pool snapshot older than this.

    The reference cross-check compares two numbers from the same snapshot, so
    it cannot detect a snapshot that is merely *old* -- both halves go stale
    together and still agree.  When a refresh fails the previous snapshot is
    retained deliberately (a flipped pair would be worse), so age is the only
    signal that the price may no longer be live.  Section 2.3 is precisely
    about what outdated reserves do to a quote.
    """

    require_reference_move: bool = True
    """Refuse to re-trade a route until its DEX reference price has moved.

    A real arbitrage trade moves the pool it trades against, so the same gap
    cannot be captured twice at the same price.  A public feed lags, so
    without this guard a stale quote would be banked once per cycle for as
    long as the staleness persisted.
    """

    max_dex_slippage: float = 0.005
    """Cap on DEX price impact; bounds sandwich-attack incentive (Section 2.3)."""

    max_cex_slippage: float = 0.005
    """Cap on order book slippage for the balancing market order."""

    autorebalance: bool = True
    """Reduce the spread on one side when inventory runs low (Section 2.2)."""

    autorebalance_bps: float = 30.0
    """Spread reduction applied when autorebalancing, as on the SEI system."""

    inventory_low_fraction: float = 0.25
    """Inventory below this fraction of its target triggers autorebalancing."""

    enable_two_point: bool = True
    enable_triangular: bool = True

    require_demonstrated_edge: bool = True
    """Refuse to rest a quote on a market that has never shown a usable gap.

    The day-one run lost $286.63 across 167 maker fills at a 1.8% win rate,
    every one of them on a route whose observed edge never reached its own
    break-even.  Those losses were not bad luck.  A quote placed 52 bps
    beyond anything the market organically produces can only ever be filled
    by the price running *through* it, and a price running through a resting
    order is by definition moving against it -- so the fill is adversely
    selected with probability approaching one.  86% of maker fills drifted
    against us, and above 40 bps of drift the win rate was exactly 0.0%
    across 196 consecutive trades.

    The existing check validates the *quote* (its spread clears break-even).
    This validates the *market*: has this route, in the samples gathered so
    far, actually produced a gap that clears its cost?  Only then is resting
    an order a bet rather than a donation.

    Takers are deliberately not gated.  A taker only fires when the gap is
    open at that instant, which is self-validating -- and the taker book
    earned $220.22 at a 94.1% win rate over the same run.
    """

    max_outcome_multiple: float = 1.0
    """Largest realised spread, as a multiple of the widest gap observed.

    A trade cannot capture more than the widest gap that existed less the
    cost of capturing it, so a realised spread beyond a route's own observed
    range means the execution price disagrees with everything measured about
    that route. BR realised 503.6 bps where its observations topped out at
    250 and its break-even was 115 -- one trade, 52% of a two-hour run --
    and the global 1,000 bps ceiling let it through.

    1.0 means the implied gap may not exceed the widest one observed. A
    genuine new high is not lost by this: edge samples are taken during
    screening, every cycle, before any trade in that cycle -- so a gap the
    feed can see is already on record by the time it could be traded. What
    cannot get on record is a gap only the chain-confirmed price shows,
    which is exactly the case this refuses.
    """

    min_edge_samples: int = 60
    """Observations required before ``require_demonstrated_edge`` will judge.

    Until a route has this many samples it is treated as unproven and no
    quote is rested.  Blocking during warmup rather than allowing is the
    lesson of the run: permissive-until-proven-guilty is exactly what cost
    $286.63.  One sample per monitoring cycle means 60 is reached in about
    twenty minutes at the default interval.
    """

    taker_only: bool = True
    """Never rest a quote; only cross an already-open gap.

    On by default because five independent datasets say the same thing and
    two attempts to repair the maker book have failed:

        24h ungated       taker +$220.22 @ 94.1%   maker -$296.99 @ 31.0%
        24h replayed      taker  +$55.13 @  100%   maker  +$10.73, coin-flip
        30 min, run 2     taker   +$0.22 @  100%   maker   -$0.49 @  0.0%
        30 min, run 3     taker   +$6.55 @  100%   maker    no fills at all
        4.3h day-two      taker  +$42.84 @  100%   maker   -$9.94 @ 41.7%

    The demonstrated-edge gate removed the fills that could only arrive
    adversely.  Worst-fill pricing removed the fills too small to carry
    their own gas.  Neither touches the remaining problem, which the
    day-two fills show plainly: quotes resting at 213 and 221 bps were run
    through by moves of 261 to 323 bps.  A maker cannot reprice inside a
    20-second polling cycle, and no spread wide enough to survive that is
    narrow enough to ever fill well.

    The honest reading is that market-making is a different system -- one
    that requotes per block against a node -- rather than a setting on this
    one.  Turn it off with ``--enable-maker`` to gather more evidence, not
    because the evidence so far is unclear.
    """


@dataclass
class FilterConfig:
    """Pool and market selection criteria (Section 4)."""

    min_pool_liquidity_usd: float = 250_000.0
    """Minimum TVL. The paper's smallest deployment ran against ~$1m."""

    min_pool_volume_24h_usd: float = 25_000.0
    """Pools with no flow cannot be exited and are often abandoned."""

    max_pool_turnover: float = 25.0
    """Volume/TVL ceiling: very high turnover implies aggregator-routed flow
    and heavy arbitrage competition, which compresses spreads (Section 4)."""

    min_pool_age_days: float = 14.0
    """Excludes freshly deployed pools, where reserves are unstable."""

    min_cex_volume_24h_usd: float = 50_000.0
    max_cex_spread_bps: float = 200.0

    max_price_divergence: float = 0.35
    """Reject a pool whose USD price differs from the CEX by more than this.

    A genuine arbitrage gap is a few percent at most, so a larger gap means
    the pool holds a different asset than the CEX listing, the feed is stale,
    or liquidity is too thin for the quoted price to mean anything.  Address
    matching already removes most impostors; this catches the rest.
    """

    max_gas_fraction_of_trade: float = 0.02
    """Skip chains whose per-swap gas exceeds this share of a max-size trade.

    Gas is a fixed cost, so whether a chain is usable depends entirely on the
    trade size the capital base supports -- the paper's observation that a
    low ``x`` on Ethereum is unprofitable at any spread.  Expressing the
    limit as a fraction makes the filter scale with ``capital.total_usd``
    instead of silently excluding expensive chains at every capital level.
    At the default $1,000 capital (max trade $300) this admits gas up to $6.
    """

    max_gas_usd: float = 25.00
    """Absolute per-swap gas ceiling, applied on top of the fraction rule."""

    allowed_chains: tuple[str, ...] = ()
    """Empty means every chain that survives the gas filter."""

    blocked_chains: tuple[str, ...] = ()

    include_concentrated: bool = True
    """Include V3/V4 pools, priced conservatively (see ``Pool.concentration``)."""

    concentration_factor: float = 1.0
    """Depth uplift applied to concentrated pools. 1.0 = no uplift."""

    require_withdrawable: bool = True
    """Require that the token can be moved between CEX and chain.

    Both directions are required: a suspended deposit blocks the cycle as
    completely as a suspended withdrawal, since the legs cannot be connected
    either way. Verified open for every day-one suspect, so it was not the
    reason GIGGLE's gap survived; see ``reject_transfer_tax_tokens``.
    """

    reject_transfer_tax_tokens: bool = True
    """Drop tokens whose contract charges a fee on transfer.

    A taxed token shows a permanent gap exactly the size of its tax, because
    its quoted and executable prices differ by that much forever. Worse, the
    phantom looks ideal to a screener: always present, never closing, far
    above cost. GIGGLE (5% each way) was the day-one run's top-ranked token
    with a score of 1326, thirteen times the runner-up, on $168.26 of
    entirely unrealisable profit. See ``arbsim/discovery/tax.py``.
    """

    max_pools_per_token: int = 3
    """Keep only the deepest pools per token to bound the polling budget."""

    max_routes: int = 400
    """Hard ceiling on routes carried into simulation."""


@dataclass
class RpcConfig:
    """Chain confirmation of DEX prices before a trade is booked.

    Screening happens on the data feed, which is cheap and covers every
    chain.  Executing on it does not survive contact with reality: measured
    against chain truth the feed runs about 30 seconds behind, diverging by
    up to 90 bps during moves, and fewer than half of the gaps it reported
    were still there when re-priced from the chain.

    So the flagged handful of routes per cycle get their pool read directly
    before anything is booked.  That is roughly twenty reads per cycle
    rather than eight hundred, which is what makes it affordable.
    """

    enabled: bool = True

    endpoints: dict[str, list[str]] = field(default_factory=dict)
    """Per-chain RPC URLs, merged over the built-in public defaults."""

    max_confirmations_per_tick: int = 0
    """Cap on chain reads per cycle. 0 tracks ``max_evaluations_per_tick``.

    These two caps must move together.  Confirming fewer routes than are
    priced means the surplus is evaluated and then *discarded* unconfirmed,
    so raising the evaluation cap alone silently shrinks coverage instead of
    widening it.
    """

    require_confirmation: bool = True
    """Refuse to trade a route whose price could not be confirmed on chain.

    Non-EVM chains have no reader yet, so their routes cannot be confirmed
    at all.  Leaving this on means they are counted and reported but never
    traded, which is the honest treatment: the measurement showed feed-only
    pricing manufactures opportunities that do not exist.  Turning it off
    restores feed pricing for those routes, and the report labels every
    trade with the price source either way.
    """

    warn_divergence: float = 0.005
    """Feed-versus-chain gap, as a fraction, worth recording as significant.

    Not a rejection threshold -- once the chain price is known it simply
    replaces the feed's, and the trade is then evaluated on truth.  This
    only decides what counts as a notable disagreement in the report.
    """

    timeout_seconds: float = 10.0


@dataclass
class RuntimeConfig:
    """Polling cadence, concurrency and run length."""

    duration_seconds: float = 900.0
    """Length of the live simulation. 0 runs until interrupted."""

    poll_interval_seconds: float = 6.0
    """Seconds between monitoring cycles (Fig. 2, step 3)."""

    orderbook_depth: int = 100
    """20 or 100; 100 gives a far better slippage estimate."""

    max_evaluations_per_tick: int = 24
    """Routes given the full tier-2 treatment each cycle.

    Bounds latency and rate-limit exposure: each evaluation costs an order
    book fetch plus a chain read.  Candidates are taken in descending order
    of screened edge, so the cap drops the least promising rather than an
    arbitrary subset -- but it *does* bind.  At 127 routes it bound on every
    single cycle, so a wider universe needs this raised or it will simply
    look at a smaller fraction of it.
    """

    max_concurrent_requests: int = 8
    kucoin_rate_limit_per_second: float = 12.0
    dexscreener_rate_limit_per_second: float = 4.0
    request_timeout_seconds: float = 20.0
    max_retries: int = 3
    checkpoint_interval_seconds: float = 300.0
    """How often to rewrite the full report mid-run. 0 disables snapshots.

    Trades and cycle metrics are appended continuously regardless; this only
    governs the periodic full rebuild, which is what makes a run in progress
    readable without stopping it.
    """

    max_edge_samples: int = 5_000
    """Edge observations retained per route, as an unbiased reservoir.

    A multi-day run would otherwise accumulate millions of floats to compute
    one percentile. Reservoir sampling keeps memory flat while still
    describing the whole run rather than only its most recent window.
    """

    cache_dir: str = "data/cache"
    cache_ttl_seconds: float = 3_600.0
    output_dir: str = "out"
    seed: int = 7


@dataclass
class ExecutionConfig:
    """How the engine represents the gap between deciding and filling.

    Without this the simulator cannot lose a trade: it prices a cycle,
    decides on that price, and fills at the same price. Forty-two of
    forty-two trades won in the twelve-hour run for exactly that reason,
    which made the headline profit an upper bound rather than an estimate.
    """

    model_drift: bool = True
    """Displace a settled cycle by how far its pool moves in flight.

    On by default. Off reproduces the old can't-lose behaviour, which is
    occasionally useful for comparison and never useful for a decision.
    """

    drift_seed: int = 0
    """Seeded so two runs of the same configuration are comparable.

    Drift is the only randomness in the engine; leaving it unseeded would
    make every run differ for reasons unrelated to what changed.
    """

    latency_seconds: dict[str, float] = field(default_factory=dict)
    """Per-chain override of the time from submitting to landing."""

    require_own_followup: bool = True
    """Send no chain-priced taker cycle until the route has one open-gap
    follow-up of its own to price its drift from.

    A route's first trade used to borrow its drift from every route's
    follow-ups or from an unconditional move. Over 55 fresh engines on the
    final recording (eleven start hours, five seeds) those draws were
    $0.93-1.50 a trade kinder than the recorded pool on AKE and MUBARAK,
    which were booked as winners in 17 and 22 engines where the recording
    lost. The route still opens and closes follow-ups while it waits: the
    first open gap it sees is the sample. Feed-priced cycles (no chain
    reader) can never collect one and are not held back by this. Off only
    makes the simulator more optimistic.
    """

    model_book_memory: bool = True
    """Remove our own earlier fills from each fresh order-book snapshot.

    The engine walks a new level-2 snapshot every cycle and, until this
    existed, removed nothing from it: a resting order nobody else took was
    eaten again six seconds later, as long as the pool had moved 5 bps in
    any direction. In the 16.8-hour run 133 of AKE's 273 trades and 110 of
    COQ's 300 were same-direction follow-ups one or two cycles after the
    previous fill. Off reproduces that behaviour, for comparison only.
    """

    book_memory_seconds: float = 120.0
    """How long before a level we took from is classified as held or refilled.

    It no longer decides how long the level stays reduced: a consumed
    level stays reduced by what we took for as long as it stands, whatever
    it does, and only growth beyond the size we saw counts as new
    liquidity. Forgetting a level once the window passed handed back
    everything we had taken (the 2026-09-24 audit: $259.43 taken where
    $2.06 remained). The window only sets when the run starts counting
    what the books did -- gone, refilled, held unchanged or moved -- so the
    report can say whether they churn, sit or move.
    """

    # --- book memory: moved orders (2026-09-24 engine audit) ---
    book_memory_relocation_seconds: float = 300.0
    """How long a consumed level that left the book can reappear elsewhere
    as the same order.

    A level of exactly the size it last showed, newly appearing at another
    price on the same side inside this window, is taken to be our order
    moved by its owner, and what we took from it is subtracted there. The
    2026-09-23 re-scan found one bot's $2-9 POP ask walked down a dead book
    and eaten 86 times in half an hour by a memory keyed on price alone;
    300 s is the window the block and 1-second analysers bracket with
    (``RELOCATION_WINDOW_S``). Zero forgets a level the moment it leaves.
    """
    # --- end book memory: moved orders ---

    model_own_impact: bool = True
    """Carry our own swap's price impact into the next cycle's pool.

    The pool snapshot is replaced from the feed or the chain every cycle,
    so the move our own trade would have made was never in the price the
    next trade was decided on: 1-2 bps at $166 on AKE's synthetic side, 8
    bps at $300 on COQ's reported one. It is applied only where it makes
    the next price worse, until real flow has moved the pool past where
    our trade would have left it, or the gap has closed.
    """


@dataclass
class RotationConfig:
    """How inventory travels between the exchange and the chain.

    Rotation used to be instant and one-directional: token moved from the
    exchange to the chain the moment a bucket ran low, and nothing ever
    moved the other way, so a route that kept buying at the exchange ran
    out of settlement funds and stopped.  Real transfers take minutes --
    the exchange processes a withdrawal, the chain confirms a deposit --
    and during that time the funds can be used at neither venue.  Both
    directions now exist for both assets, and every move waits.

    The delays are assumptions about KuCoin's processing and the chains'
    confirmation counts, stated here so they can be checked; the per-chain
    tables in ``arbsim/sim/portfolio.py`` hold the defaults.
    """

    enabled: bool = True
    rotation_fraction: float = 0.25
    """Share of the route's capital moved per rotation."""
    patience_seconds: float = 600.0
    """How long a bucket must stay low before a transfer is requested.

    One $250 trade empties a $250 bucket, and the first smoke run on the
    fixed build then paid a $2.06 withdrawal fee to refill it against a
    trade that had earned $1.56. The opposite gap refills the bucket for
    nothing when it comes, so a cost-aware operator waits for it before
    paying the exchange; this is that wait. Zero restores the eager policy.
    """

    min_net_earnings_multiple: float = 2.0
    """A route pays for a transfer only out of what it has already netted.

    The 24-hour run spent $39.76 on 73 transfers against $69.68 of gross
    trading profit, including a $2.50 Ethereum deposit to enable a single
    $0.11 MOG trade. A transfer is now requested only when the route's
    realised profit, net of earlier transfers, is at least this many
    times the transfer's cost; until a route has earned, an empty bucket
    waits for the opposite gap. Zero disables the rule.
    """

    transfer_status_refresh_seconds: float = 1_800.0
    """How often the exchange is asked again whether each asset can move.

    KuCoin suspended COQ deposits and withdrawals on Avalanche during the
    24-hour run; the route had been checked once, at discovery, and kept
    trading inventory it could never rebalance. A route whose token or
    quote asset cannot move in both directions stops opening new cycles
    until the exchange re-enables it.
    """
    withdrawal_delay_seconds: dict[str, float] = field(default_factory=dict)
    """Per-chain seconds from requesting a withdrawal to the funds being
    spendable on chain; overrides the built-in table."""
    deposit_delay_seconds: dict[str, float] = field(default_factory=dict)
    """Per-chain seconds from sending a deposit to the exchange crediting
    it; overrides the built-in table."""
    default_withdrawal_delay_seconds: float = 900.0
    default_deposit_delay_seconds: float = 600.0


# -- added 2026-09-24 with the engine audit's drift/impact/gas fixes --------


@dataclass
class OwnImpactConfig:
    """How long our own swap stays in the pool the next cycle is priced on.

    Until the audit, a pending swap was forgotten on any evaluation that
    did not trade -- including the one where the repeat guard fired because
    the pool had *not* moved, which is exactly when our swap would still be
    in it.  It now leaves only when the observed price has travelled past
    it (other flow did the same job) or by decaying with time.
    """

    half_life_seconds: float = 2_000.0
    """Half-life of a pending swap's size, in seconds; 0 disables decay.

    Measured retention of other traders' pool moves on these pools is
    51-75% at 300 s on POP (a half-life of about 310-720 s) and 70-90% on
    HANA and UB (about 580-1,970 s).  A faster decay takes our swap out of
    the pool sooner, so the next cycle is priced on a pool that carries
    less of it: that is the flattering direction, and the 300 s used at
    first faded faster than any measured route.  2,000 s sits just past the
    slowest measurement.  It decides the sign where impact matters: the
    re-scan's HANA was +$6.67 at a 120 s recovery and -$28.99 at 600 s,
    UB +$9.68 against -$0.47.  A swap still leaves at once when the
    observed price moves past it.
    """


@dataclass
class GasConfig:
    """Where the per-swap gas cost comes from.

    ``CHAIN_GAS_USD`` was a static table 5-26 times above what a swap cost
    on 2026-09-23 (BSC: 0.05 gwei x ~150k gas x $766 BNB = ~$0.006 against
    $0.15 in the table).  The engine now reads ``eth_gasPrice`` per chain
    and prices it with the native token's KuCoin ticker; the table, updated
    to the measured values, is the fallback when a read fails.  A chain in
    ``fees.gas_overrides`` keeps its configured value and is not read.
    """

    read_from_chain: bool = True
    refresh_seconds: float = 600.0
    """How often the gas price is read again while the run is on."""
    swap_gas_units: int = 150_000
    """Gas one DEX swap uses; see ``arbsim.core.costs.SWAP_GAS_UNITS``."""


@dataclass
class Config:
    """Root configuration object."""

    capital: CapitalConfig = field(default_factory=CapitalConfig)
    fees: FeeConfig = field(default_factory=FeeConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    filters: FilterConfig = field(default_factory=FilterConfig)
    rpc: RpcConfig = field(default_factory=RpcConfig)
    runtime: RuntimeConfig = field(default_factory=RuntimeConfig)
    execution: ExecutionConfig = field(default_factory=ExecutionConfig)
    rotation: RotationConfig = field(default_factory=RotationConfig)
    own_impact: OwnImpactConfig = field(default_factory=OwnImpactConfig)
    gas: GasConfig = field(default_factory=GasConfig)

    @classmethod
    def load(cls, path: str | Path | None = None) -> Config:
        """Load configuration, overlaying ``path`` onto the defaults."""
        config = cls()
        if path is None:
            return config
        file_path = Path(path)
        if not file_path.exists():
            raise FileNotFoundError(f"config file not found: {file_path}")
        raw = yaml.load(  # noqa: S506 - _StrictLoader derives from SafeLoader
            file_path.read_text(encoding="utf-8"), Loader=_StrictLoader
        ) or {}
        config.apply(raw)
        return config

    def apply(self, overrides: dict[str, Any]) -> Config:
        """Overlay a nested dict of overrides in place."""
        for section_name, values in (overrides or {}).items():
            if not hasattr(self, section_name):
                raise ValueError(f"unknown config section: {section_name!r}")
            section = getattr(self, section_name)
            if not is_dataclass(section) or not isinstance(values, dict):
                setattr(self, section_name, values)
                continue
            valid = {f.name for f in fields(section)}
            for key, value in values.items():
                if key not in valid:
                    raise ValueError(
                        f"unknown config key: {section_name}.{key!r}"
                    )
                current = getattr(section, key)
                if isinstance(current, tuple) and isinstance(value, list):
                    value = tuple(value)
                setattr(section, key, value)
        return self

    def as_dict(self) -> dict:
        return asdict(self)

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.as_dict(), indent=indent, default=str)
