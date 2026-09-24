"""Screen many centralised exchanges for standing CEX-DEX gaps, honestly costed.

Places nothing.  Signs nothing.  Needs no API key.

On KuCoin, whose thin altcoins pay 16-24 bps a leg, one token of 94 (POP)
had a gap between its book and its pool that survived real costs.  The
hypothesis this screen tests is that exchanges with many thin books and
lower taker fees (MEXC at 5 bps, Bitget and BingX at 10, Gate and HTX at
20) have more such routes, on the EVM chains and on Solana.

It is a screen, not a simulator, and it is built to avoid the mistakes the
project already paid for:

* **Fees are read, not assumed**, wherever the venue publishes them per
  symbol (KuCoin's ticker class, MEXC's ``takerCommission``, Gate's
  ``fee``, Bitget's ``takerFeeRate``); the rest use the published VIP0
  schedule and are recorded as ``schedule``.  No platform-token discount
  is applied unless ``--fee-discount`` is given.  A DEX fee is either known
  (a fixed-fee V2 venue, or the tier the pool itself declares on chain) or
  *assumed* at a deliberately high 30 bps (V2) / 100 bps (anything else),
  and every row says which.
* **No leg is missing.**  A pool whose other side is WBNB/WETH/SOL needs a
  second swap to get back to dollars; that hop's fee and gas are charged
  (``bridge_bps``).  A pool paired with anything else (VIRTUAL, a meme) is
  rejected rather than priced as if it were dollars.
* **Identity is by contract**, never by ticker, except on venues that
  publish no contract at all (BingX, Bybit, OKX); there the symbol is
  matched to another venue's contract only if that contract's pool agrees
  with this venue's mid within 5%, and the route is flagged ``inferred``.
  MEXC publishes an address without a chain; the chain comes from where
  the pool is, and the route says so.
* **Transfers are read and re-read.**  A gap that exists because deposits
  or withdrawals are suspended (COQ) is not a gap anyone can close; routes
  need both enabled where the venue publishes it, the status is re-read
  every ``--refresh-minutes``, and venues that do not publish it are
  flagged ``transfers=unknown`` instead of trusted.
* **The book decides, not the ticker.**  A raw gap on the bulk ticker only
  earns a look at the level-2 book; the edge is the VWAP walk at $100,
  $300 and $1,000, capped at displayed depth.
* **The feed is confirmed.**  DexScreener lags the chain, and once served
  a POPCAT price 10% off for a whole sample.  An EVM route that looks
  profitable is re-priced from the pool's own reserves or ``slot0``, its
  fee tier read from the pool, and then quoted at size by the pool's
  router or QuoterV2 (read-only eth_calls, ``arbsim.live.dex_quote``); a
  Solana route is quoted by Jupiter.  A route that looks open but was not
  confirmed (cap, failure, or a pool that cannot be read at all, such as a
  Uniswap V4 pool id) is written ``pending_confirm`` with its
  ``pending_reason`` and counted as unknown, never open.  Confirmation
  slots go to the widest margins first.
  Sizes above the quoted one are marked ``extrapolated`` and never chosen.
* **Counters are valued live.**  A WETH/WBNB/SOL-paired pool is converted
  to dollars with the same sample's CEX mid for ETH/BNB/SOL, not the
  feed's lagging figure (which made 90 WETH pools look open at once).
* **Taxes are measured.**  The on-chain getter probe
  (``arbsim.discovery.tax``) runs on every open-looking EVM token; GoPlus
  simulates buy and sell tax (EVM) and Token-2022 transfer fees (Solana).
  A tax is charged in the leg; a getter with no simulated figure, a
  honeypot or an unsellable token blocks the route.  GoPlus's rate limit
  arrives as HTTP 200 with code 4029 and is treated as a failed lookup,
  not a clean token (it hid LUCIC's 4.5% tax once).

Every sample writes one ``route`` row per (route, direction) whose raw gap
passed the screen and whose book was walked, whether or not it turned out
open, plus one ``sample`` summary row listing what could not be observed.
A ``universe`` row is written at start and at each reference refresh.
``analyse_venues.py`` turns the file into per-route answers.

    python -m scripts.scan_venues --duration 600 --interval 60 --output out/venues_smoke.jsonl
    python -m scripts.analyse_venues out/venues_smoke.jsonl
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import math
import re
import sys
import time
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Awaitable, Callable

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.core.amm import AmmModel, Pool, Side, amount_out
from arbsim.core.orderbook import OrderBook
from arbsim.discovery.tax import TransferTaxScreen
from arbsim.exchanges.evm_rpc import EvmRpcClient
from arbsim.exchanges.http import HttpClient, HttpError
from arbsim.exchanges.kucoin import fees_from_ticker
# Read-only: getAmountsOut and QuoterV2 are eth_calls, nothing is signed.
from arbsim.live.dex_quote import quote_exact_in
from scripts.jupiter import USDC_MINT, JupiterClient, JupiterError, Quote, _route_labels

logger = logging.getLogger("scan_venues")

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DIRECTIONS = ("buy_cex_sell_dex", "buy_dex_sell_cex")
DEFAULT_SIZES = (100.0, 300.0, 1000.0)

EVM_CHAINS = ("bsc", "base", "ethereum", "arbitrum")
SUPPORTED_CHAINS = EVM_CHAINS + ("solana",)

EVM_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")
SOLANA_ADDRESS = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")

EXCLUDED_BASES = frozenset(
    {
        # Dollar and euro stablecoins.
        "USDT", "USDC", "DAI", "FDUSD", "TUSD", "USDE", "USDD", "USD1", "PYUSD",
        "BUSD", "USDP", "GUSD", "FRAX", "LUSD", "USDS", "RLUSD", "USDG", "USDQ",
        "USDR", "EURC", "EURT", "EURI", "AEUR", "USTC", "SUSD", "CRVUSD", "GHO",
        "USDX", "USDO", "USDB", "USDA", "USDF", "SUSDE", "SUSDS",
        # Gold and the wrapped or staked majors: deep, and not what this is for.
        "XAUT", "PAXG", "BTC", "WBTC", "CBBTC", "BTCB", "ETH", "WETH", "STETH",
        "WSTETH", "CBETH", "RETH", "WEETH", "BNB", "WBNB", "SOL", "WSOL",
        "JITOSOL", "MSOL", "BNSOL",
    }
)

# The other side of a pool must be something we can turn back into dollars
# for (almost) nothing.  USDT is the CEX's own quote currency; another dollar
# stable costs about a basis point to convert; a wrapped native needs a second
# swap through a deep pool (5 bps and a second hop of gas).
COUNTER_USDT = frozenset({"USDT", "BSC-USD", "USDT0", "USD₮0", "USD₮"})
COUNTER_STABLE = frozenset({"USDC", "USD1", "FDUSD", "DAI", "BUSD", "USDC.E", "USDBC"})
COUNTER_NATIVE = frozenset({"WETH", "ETH", "WBNB", "BNB", "SOL", "WSOL"})
BRIDGE_BPS = {"usdt": 0.0, "stable": 1.0, "native": 5.0}

# DEX fees that are protocol constants, keyed by (dexId, label).
KNOWN_FIXED_DEX_FEE_BPS: dict[tuple[str, str], float] = {
    ("uniswap", "v2"): 30.0,
    ("pancakeswap", "v2"): 25.0,
    ("sushiswap", "v2"): 30.0,
    ("raydium", ""): 25.0,  # Raydium AMM v4 (no label) is fixed 0.25%
}
ASSUMED_V2_FEE_BPS = 30.0
ASSUMED_OTHER_FEE_BPS = 100.0
SCREEN_FLOOR_FEE_BPS = {"evm": 1.0, "solana": 10.0}
"""Fee used only for the first screen when the pool's fee is still unknown.

The real fee is then read from the pool (EVM) or the leg is re-priced by
Jupiter (Solana).  Screening at the assumed 100 bps instead would hide every
0.01%/0.05% V3 pool, which is the opposite mistake to the one the audit
found and just as wrong."""

GAS_UNITS_SWAP = 200_000
GAS_UNITS_HOP = 100_000
L2_DATA_FEE_USD = {"base": 0.02, "arbitrum": 0.02}
NATIVE_OF_CHAIN = {"ethereum": "ETH", "base": "ETH", "arbitrum": "ETH", "bsc": "BNB"}
SOLANA_TX_USD = 0.01
"""Base fee plus a priority fee, about $0.001-0.01 (research, 2026-09-23).
Excludes a Jito tip, which for contested arbitrage runs to 50-70% of profit."""
FALLBACK_GAS_USD = {"ethereum": 2.50, "bsc": 0.15, "base": 0.05, "arbitrum": 0.10}

JUPITER_QUOTE_URL = "https://api.jup.ag/swap/v1/quote"
"""Keyless, 0.5 req/s.  lite-api (which scripts/jupiter.py targets) is being
retired, so the quote goes here; decimals still use the client's lookup."""

DEXSCREENER = "https://api.dexscreener.com"
DEX_BATCH = 30


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ChainListing:
    """What a venue says about one token on one chain."""

    chain: str
    address: str
    deposit: bool | None
    withdraw: bool | None
    withdraw_fee_token: float | None = None
    """Withdrawal fee in token units, where the venue publishes it."""
    delayed: bool = False

    @property
    def transfers_ok(self) -> bool | None:
        if self.deposit is None or self.withdraw is None:
            return None
        return bool(self.deposit and self.withdraw and not self.delayed)


@dataclass(frozen=True)
class Market:
    """One USDT spot market on one venue, with its identity data."""

    venue: str
    symbol: str
    base: str
    taker_fee: float
    fee_source: str
    chains: dict[str, ChainListing] = field(default_factory=dict)
    chainless_address: str | None = None
    """MEXC: a contract address with no chain."""


@dataclass(frozen=True)
class Ticker:
    bid: float
    ask: float
    vol_usd: float
    taker_fee: float | None = None
    """Only when the ticker itself carries the market's fee (KuCoin)."""

    @property
    def mid(self) -> float:
        if self.bid <= 0 or self.ask <= 0 or self.bid >= self.ask:
            return 0.0
        return 0.5 * (self.bid + self.ask)


@dataclass
class PoolInfo:
    """The DEX side of a route: one pool, oriented to our token."""

    chain: str
    pair_address: str
    dex_id: str
    labels: tuple[str, ...]
    token_address: str
    token_is_base: bool
    counter_symbol: str
    counter_address: str
    counter_kind: str
    liquidity_usd: float
    price_usd: float
    counter_usd: float
    fee_bps: float | None = None
    fee_source: str = "unknown"
    price_in_counter: float = 0.0
    """The pool's own price, counter tokens per token; ``price_usd`` is this
    times ``counter_usd``."""
    counter_usd_source: str = "feed"
    fee_resolution_tried: bool = False
    chain_kind: str | None = None

    @property
    def key(self) -> str:
        return f"{self.chain}:{norm_pool(self.pair_address, self.chain)}"

    @property
    def bridge_bps(self) -> float:
        return BRIDGE_BPS[self.counter_kind]

    def assumed_fee_bps(self) -> float:
        labels = {label.lower() for label in self.labels}
        return ASSUMED_V2_FEE_BPS if "v2" in labels else ASSUMED_OTHER_FEE_BPS

    def fee_for_eval(self) -> tuple[float, str]:
        if self.fee_bps is not None:
            return self.fee_bps, self.fee_source
        return self.assumed_fee_bps(), "assumed"

    def fee_for_screen(self) -> float:
        if self.fee_bps is not None:
            return self.fee_bps
        if self.chain == "solana":
            return SCREEN_FLOOR_FEE_BPS["solana"]
        if self.fee_resolution_tried:
            return self.assumed_fee_bps()
        return SCREEN_FLOOR_FEE_BPS["evm"]


@dataclass
class Route:
    route_id: str
    venue: str
    symbol: str
    base: str
    chain: str
    token_address: str
    identity: str
    """``contract`` (venue publishes chain+address), ``contract_chain_by_dex``
    (address published, chain taken from where the pool is), ``inferred``
    (symbol matched to another venue's contract, price-checked)."""
    deposit: bool | None
    withdraw: bool | None
    delayed: bool
    withdraw_fee_token: float | None
    taker_fee: float
    fee_source: str
    vol_usd: float
    pool_key: str
    identity_note: str = ""

    @property
    def transfers(self) -> str:
        if self.deposit is None or self.withdraw is None:
            return "unknown"
        if self.deposit and self.withdraw and not self.delayed:
            return "on"
        return "off"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------


def fnum(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        out = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0
    return out if math.isfinite(out) else 0.0


def address_kind(address: str | None) -> str | None:
    """``evm``, ``solana`` or None for anything else."""
    text = (address or "").strip()
    if EVM_ADDRESS.match(text):
        if int(text, 16) == 0:
            return None
        return "evm"
    if SOLANA_ADDRESS.match(text):
        return "solana"
    return None


def normalise_address(address: str | None, chain: str) -> str | None:
    """Canonical form for ``chain``, or None if the address cannot be on it.

    EVM addresses are lowercased (Gate and HTX return checksummed case);
    Solana mints are base58 and case-sensitive, so they are left alone.
    """
    kind = address_kind(address)
    text = (address or "").strip()
    if chain == "solana":
        return text if kind == "solana" else None
    if chain in EVM_CHAINS:
        return text.lower() if kind == "evm" else None
    return None


def norm_pool(pair_address: str, chain: str) -> str:
    return pair_address if chain == "solana" else pair_address.lower()


def is_excluded_base(base: str) -> bool:
    upper = base.upper()
    if upper in EXCLUDED_BASES:
        return True
    # Leveraged tokens (BTC3L, ETH5S) have no contract anyway; name them out.
    return bool(re.fullmatch(r"[A-Z]{2,6}\d[LS]", upper))


def counter_kind(symbol: str) -> str | None:
    upper = (symbol or "").upper()
    if upper in COUNTER_USDT:
        return "usdt"
    if upper in COUNTER_STABLE:
        return "stable"
    if upper in COUNTER_NATIVE:
        return "native"
    return None


def known_dex_fee_bps(dex_id: str, labels: tuple[str, ...]) -> float | None:
    """Fee of a pool whose venue charges a protocol-fixed fee, else None."""
    dex = (dex_id or "").lower()
    lowered = [label.lower() for label in labels]
    if not lowered:
        return KNOWN_FIXED_DEX_FEE_BPS.get((dex, ""))
    for label in lowered:
        fee = KNOWN_FIXED_DEX_FEE_BPS.get((dex, label))
        if fee is not None:
            return fee
    return None


def parse_dex_pair(
    row: dict, chain: str, token_address: str
) -> tuple[PoolInfo | None, str]:
    """One DexScreener pair record, oriented to ``token_address``.

    Returns ``(pool, "")`` or ``(None, reason)``.  DexScreener's
    ``priceNative`` is the base token in quote units and ``priceUsd`` the
    base in dollars, so a token on the quote side is priced as
    ``priceUsd / priceNative``.
    """
    if (row.get("chainId") or "").lower() != chain:
        return None, "wrong_chain"
    base = row.get("baseToken") or {}
    quote = row.get("quoteToken") or {}
    base_addr = normalise_address(base.get("address"), chain)
    quote_addr = normalise_address(quote.get("address"), chain)
    if token_address == base_addr:
        token_is_base = True
        counter = quote
    elif token_address == quote_addr:
        token_is_base = False
        counter = base
    else:
        return None, "token_not_in_pair"
    price_native = fnum(row.get("priceNative"))
    price_usd_base = fnum(row.get("priceUsd"))
    if price_native <= 0 or price_usd_base <= 0:
        return None, "no_price"
    quote_usd = price_usd_base / price_native
    if token_is_base:
        token_usd, counter_usd = price_usd_base, quote_usd
    else:
        token_usd, counter_usd = quote_usd, price_usd_base
    kind = counter_kind(counter.get("symbol") or "")
    if kind is None:
        return None, "counter_not_bridgeable"
    liquidity = fnum((row.get("liquidity") or {}).get("usd"))
    labels = tuple(str(label) for label in (row.get("labels") or []))
    dex_id = (row.get("dexId") or "").lower()
    pool = PoolInfo(
        chain=chain,
        pair_address=row.get("pairAddress") or "",
        dex_id=dex_id,
        labels=labels,
        token_address=token_address,
        token_is_base=token_is_base,
        counter_symbol=(counter.get("symbol") or "").upper(),
        counter_address=normalise_address(counter.get("address"), chain) or "",
        counter_kind=kind,
        liquidity_usd=liquidity,
        price_usd=token_usd,
        counter_usd=counter_usd,
        price_in_counter=token_usd / counter_usd,
    )
    fee = known_dex_fee_bps(dex_id, labels)
    if fee is not None:
        pool.fee_bps, pool.fee_source = fee, "protocol_fixed"
    return pool, ""


def pick_best_pools(
    rows: list[dict],
    lookups: set[tuple[str, str]],
    min_liquidity: float,
) -> tuple[dict[tuple[str, str], PoolInfo], Counter]:
    """Most liquid acceptable pool per (chain, token) among ``rows``.

    ``lookups`` is the set of (chain, token address) we asked about; a pair
    is considered for each looked-up token it contains.
    """
    best: dict[tuple[str, str], PoolInfo] = {}
    reasons: Counter = Counter()
    for row in rows:
        chain = (row.get("chainId") or "").lower()
        if chain not in SUPPORTED_CHAINS:
            continue
        for side in ("baseToken", "quoteToken"):
            address = normalise_address((row.get(side) or {}).get("address"), chain)
            if address is None or (chain, address) not in lookups:
                continue
            pool, reason = parse_dex_pair(row, chain, address)
            if pool is None:
                reasons[reason] += 1
                continue
            if pool.liquidity_usd < min_liquidity:
                reasons["low_liquidity"] += 1
                continue
            current = best.get((chain, address))
            if current is None or pool.liquidity_usd > current.liquidity_usd:
                best[(chain, address)] = pool
    return best, reasons


def raw_gap_bps(direction: str, bid: float, ask: float, dex_price: float) -> float:
    """Gap before any cost: buy at the ask, sell at the other venue's price."""
    if bid <= 0 or ask <= 0 or dex_price <= 0:
        return float("-inf")
    if direction == "buy_cex_sell_dex":
        return (dex_price / ask - 1.0) * 10_000.0
    return (bid / dex_price - 1.0) * 10_000.0


def price_mismatch(cex_mid: float, dex_price: float) -> float:
    """Relative disagreement between the two venues' prices."""
    if cex_mid <= 0 or dex_price <= 0:
        return float("inf")
    return abs(dex_price / cex_mid - 1.0)


@dataclass(frozen=True)
class DexLeg:
    """The DEX swap, priced as a constant-product pool in (token, USD).

    ``reserve_usd`` is the dollar side (counter reserve times its price).
    ``bridge`` is charged on the dollar side for the hop back to dollars.
    ``tax_buy``/``tax_sell`` are the token's transfer taxes: a sell tax
    shrinks what reaches the pool, a buy tax what reaches us.  ``scale``
    multiplies the pool's own output: 1.0 for the model, or the ratio of an
    executable quote (router, QuoterV2, Jupiter) to the model at the quoted
    size, which carries the real fee tier, the real in-range depth and the
    real price into every size.
    """

    reserve_token: float
    reserve_usd: float
    fee: float
    bridge: float = 0.0
    scale: float = 1.0
    tax_buy: float = 0.0
    tax_sell: float = 0.0

    def _pool(self) -> Pool:
        return Pool(
            reserve_base=self.reserve_token,
            reserve_quote=self.reserve_usd,
            fee=self.fee,
            model=AmmModel.CPMM,
        )

    def pool_usd_out(self, tokens_in: float) -> float:
        """Model output of the pool alone: no tax, no bridge, no scale."""
        return amount_out(self._pool(), tokens_in, Side.SELL_BASE) if tokens_in > 0 else 0.0

    def pool_tokens_out(self, usd_in: float) -> float:
        return amount_out(self._pool(), usd_in, Side.BUY_BASE) if usd_in > 0 else 0.0

    def sell_tokens(self, tokens: float) -> float:
        if tokens <= 0:
            return 0.0
        arriving = tokens * (1.0 - self.tax_sell)
        return self.pool_usd_out(arriving) * self.scale * (1.0 - self.bridge)

    def buy_tokens(self, usd: float) -> float:
        if usd <= 0:
            return 0.0
        return self.pool_tokens_out(usd * (1.0 - self.bridge)) * self.scale * (1.0 - self.tax_buy)

    def usd_for_tokens(self, tokens: float) -> float:
        """Dollars to spend for ``tokens`` out: the inverse of buy_tokens."""
        if tokens <= 0:
            return 0.0
        if self.scale <= 0 or self.tax_buy >= 1.0:
            return float("inf")
        target = tokens / self.scale / (1.0 - self.tax_buy)
        if target >= self.reserve_token:
            return float("inf")
        x_after_fee = target * self.reserve_usd / (self.reserve_token - target)
        return x_after_fee / ((1.0 - self.fee) * (1.0 - self.bridge))

    @classmethod
    def from_liquidity(
        cls, liquidity_usd: float, price_usd: float, fee: float, bridge: float
    ) -> DexLeg:
        """Constant-product on half the TVL per side (approximate for V3)."""
        half = liquidity_usd / 2.0
        return cls(reserve_token=half / price_usd, reserve_usd=half, fee=fee, bridge=bridge)


def evaluate_size(
    direction: str,
    book: OrderBook,
    size_usd: float,
    taker_fee: float,
    leg: DexLeg,
    gas_usd: float,
) -> dict | None:
    """Net edge of one round trip at ``size_usd``.

    buy_cex_sell_dex: spend ``size_usd`` walking the asks; the fee comes
    out of the tokens; sell them on the DEX.  buy_dex_sell_cex: buy tokens
    on the DEX; sell them walking the bids; the fee comes out of the
    dollars.  A walk that runs out of displayed depth is capped there and
    the notional shrinks with it (``capped``), so depth that is not on the
    screen is never booked.
    """
    if direction == "buy_cex_sell_dex":
        fill = book.buy_with_quote(size_usd)
        if fill.is_empty:
            return None
        tokens = fill.base_amount * (1.0 - taker_fee)
        spent = fill.quote_amount
        received = leg.sell_tokens(tokens)
        capped = fill.exhausted
        cex_vwap = fill.average_price
    else:
        spent = size_usd
        tokens = leg.buy_tokens(spent)
        visible = sum(level.size for level in book.bids)
        capped = False
        if tokens > visible:
            capped = True
            tokens = visible * (1.0 - 1e-9)
            spent = leg.usd_for_tokens(tokens)
            if not math.isfinite(spent) or spent <= 0:
                return None
        fill = book.sell_base(tokens)
        if fill.is_empty:
            return None
        received = fill.quote_amount * (1.0 - taker_fee)
        cex_vwap = fill.average_price
    if spent <= 0:
        return None
    net = received - spent - gas_usd
    return {
        "size_usd": size_usd,
        "filled_usd": round(spent, 4),
        "capped": capped,
        "cex_vwap": cex_vwap,
        "cex_levels": fill.levels_consumed,
        "net_usd": round(net, 4),
        "net_bps": round(net / spent * 10_000.0, 2),
    }


def depth_within_gap(
    book: OrderBook, direction: str, dex_price: float, cost_fraction: float = 0.0
) -> float:
    """Dollar depth on the CEX priced inside the gap.

    With ``cost_fraction`` zero, every ask below the DEX price (or bid above
    it); with the percentage costs, only the levels still profitable at the
    margin.
    """
    total = 0.0
    if direction == "buy_cex_sell_dex":
        limit = dex_price * (1.0 - cost_fraction)
        for level in book.asks:
            if level.price >= limit:
                break
            total += level.price * level.size
    else:
        limit = dex_price / max(1e-9, 1.0 - cost_fraction)
        for level in book.bids:
            if level.price <= limit:
                break
            total += level.price * level.size
    return total


TAKING_LEVELS = 3


def taking_levels(book: OrderBook, direction: str) -> list[list[float]]:
    """``[[price, size], ...]`` of the best levels a fill would take (asks
    when buying on the CEX, bids when selling there).

    Sizes identify a resting order across samples: an order that sits (or
    moves) keeps its size, so an analyser can tell the same order booked
    twice from a new one at the same price.  The POP re-scan found one
    bot's $2-9 ask booked 86 times in half an hour without it.
    """
    levels = book.asks if direction == "buy_cex_sell_dex" else book.bids
    return [[level.price, level.size] for level in levels[:TAKING_LEVELS]]


@dataclass(frozen=True)
class TaxInfo:
    """A token's transfer taxes, as far as they could be established.

    ``buy``/``sell`` are fractions, ``None`` when unknown.  ``blocked`` means
    positive evidence the round trip cannot be done or priced (a honeypot, a
    token that cannot be sold in full, a fee getter that answers with no
    simulated figure to price it by): such a route is never reported open.
    """

    buy: float | None
    sell: float | None
    source: str
    blocked: str = ""

    @property
    def known(self) -> bool:
        return self.buy is not None and self.sell is not None


def parse_goplus_evm(entry: dict | None) -> TaxInfo | None:
    """GoPlus ``token_security`` record for an EVM token."""
    if not isinstance(entry, dict) or not entry:
        return None

    def tax(key: str) -> float | None:
        value = entry.get(key)
        if value in (None, ""):
            return None
        return min(1.0, max(0.0, fnum(value)))

    blocked = []
    if str(entry.get("is_honeypot")) == "1":
        blocked.append("honeypot")
    if str(entry.get("cannot_sell_all")) == "1":
        blocked.append("cannot_sell_all")
    if str(entry.get("cannot_buy")) == "1":
        blocked.append("cannot_buy")
    return TaxInfo(tax("buy_tax"), tax("sell_tax"), "goplus", ",".join(blocked))


def parse_goplus_solana(entry: dict | None) -> TaxInfo | None:
    """GoPlus Solana record: a Token-2022 transfer fee applies both ways."""
    if not isinstance(entry, dict) or not entry:
        return None
    blocked = []
    if str((entry.get("non_transferable") or "0")) == "1":
        blocked.append("non_transferable")
    fee = entry.get("transfer_fee")
    rate: float | None = 0.0
    if isinstance(fee, dict) and fee:
        rate = None
        for key in ("fee_rate", "current_fee_rate", "rate"):
            if key in fee:
                rate = min(1.0, max(0.0, fnum(fee[key])))
                break
        if rate is None:
            blocked.append("transfer_fee_unpriced")
    return TaxInfo(rate, rate, "goplus", ",".join(blocked))


def combine_tax(goplus: TaxInfo | None, getters: dict | None, chain: str) -> TaxInfo:
    """One verdict from the simulated figure and the on-chain getter probe.

    GoPlus simulates a buy and a sell, so its figure prices the tax.  The
    getter probe (``arbsim.discovery.tax``) only says a tax function exists.
    A getter with no simulated figure is positive evidence of a tax we
    cannot price: fail closed.  Neither available: unknown, flagged, and
    the route is still shown -- not being able to measure is not evidence.
    """
    if goplus is not None and goplus.known:
        return goplus
    if getters:
        return TaxInfo(None, None, "getter", "tax_getter_unpriced:" + ",".join(sorted(getters)))
    if goplus is not None:
        return goplus
    if getters == {}:
        # Probed and no getter answered: weaker than a simulation (a tax
        # can hide behind no getter), so it is labelled as such.
        return TaxInfo(0.0, 0.0, "getters_none")
    return TaxInfo(None, None, "unchecked" if chain in EVM_CHAINS or chain == "solana" else "n/a")


def mark_extrapolated(results: dict[str, dict | None], quoted_size: float) -> dict[str, dict | None]:
    """Sizes above the one an executable quote was taken at rest on the
    model's impact curve, not on the quote; mark them so they are never
    picked as the best size."""
    for result in results.values():
        if result is not None and result["size_usd"] > quoted_size + 1e-9:
            result["extrapolated"] = True
    return results


def best_of(sizes: dict[str, dict | None]) -> tuple[str | None, dict | None]:
    best_key, best = None, None
    for key, result in sizes.items():
        if result is None or result.get("extrapolated"):
            continue
        if best is None or result["net_usd"] > best["net_usd"]:
            best_key, best = key, result
    return best_key, best


def levels2(levels: object) -> list[list[float]]:
    """``[[price, size, ...], ...]`` (strings or numbers) to ``[[p, s]]``."""
    out: list[list[float]] = []
    for level in levels or []:  # type: ignore[union-attr]
        try:
            price, size = float(level[0]), float(level[1])
        except (TypeError, ValueError, IndexError):
            continue
        if price > 0 and size > 0:
            out.append([price, size])
    return out


def book_from(symbol: str, bids: object, asks: object, ts: int = 0, seq: int = 0) -> OrderBook | None:
    book = OrderBook.from_raw(symbol, levels2(bids), levels2(asks), int(ts or 0), int(seq or 0))
    return book if book.is_valid else None


# ---------------------------------------------------------------------------
# Venue parsers (pure; fixtures in tests/test_scan_venues.py)
# ---------------------------------------------------------------------------

KUCOIN_CHAINS = {"eth": "ethereum", "bsc": "bsc", "sol": "solana", "base": "base", "arbitrum": "arbitrum"}
GATE_CHAINS = {"ETH": "ethereum", "BSC": "bsc", "SOL": "solana", "BASEEVM": "base", "ARBEVM": "arbitrum"}
BITGET_CHAINS = {"ERC20": "ethereum", "BEP20": "bsc", "SOL": "solana", "BASE": "base", "ArbitrumOne": "arbitrum"}
HTX_CHAINS = {"ETH": "ethereum", "BSC": "bsc", "SOLANA": "solana", "BASE": "base", "ARB": "arbitrum"}


def _add_listing(chains: dict[str, ChainListing], listing: ChainListing) -> None:
    current = chains.get(listing.chain)
    # A currency can list one chain twice (old and new contract); prefer the
    # one whose transfers are open.
    if current is None or (not current.transfers_ok and listing.transfers_ok):
        chains[listing.chain] = listing


def parse_kucoin_reference(symbols_payload: dict, currencies_payload: dict) -> list[Market]:
    currencies = {c.get("currency"): c for c in (currencies_payload.get("data") or [])}
    markets = []
    for s in symbols_payload.get("data") or []:
        if s.get("quoteCurrency") != "USDT" or not s.get("enableTrading"):
            continue
        base = s.get("baseCurrency") or ""
        chains: dict[str, ChainListing] = {}
        for ch in (currencies.get(base) or {}).get("chains") or []:
            chain = KUCOIN_CHAINS.get(ch.get("chainId") or "")
            address = normalise_address(ch.get("contractAddress"), chain or "")
            if chain and address:
                _add_listing(chains, ChainListing(
                    chain, address, bool(ch.get("isDepositEnabled")),
                    bool(ch.get("isWithdrawEnabled")),
                    fnum(ch.get("withdrawalMinFee")) or None,
                ))
        category = int(fnum(s.get("feeCategory")) or 1)
        markets.append(Market("kucoin", s["symbol"], base.upper(), 0.001 * category,
                              "venue_feeCategory", chains))
    return markets


def parse_kucoin_tickers(payload: dict) -> dict[str, Ticker]:
    out = {}
    for t in ((payload.get("data") or {}).get("ticker")) or []:
        fees = fees_from_ticker(t)
        out[t.get("symbol")] = Ticker(fnum(t.get("buy")), fnum(t.get("sell")),
                                      fnum(t.get("volValue")), fees[1] if fees else None)
    return out


def parse_kucoin_book(symbol: str, payload: dict) -> OrderBook | None:
    data = payload.get("data") or {}
    return book_from(symbol, data.get("bids"), data.get("asks"), data.get("time") or 0,
                     int(fnum(data.get("sequence"))))


def parse_mexc_reference(payload: dict) -> list[Market]:
    markets = []
    for s in payload.get("symbols") or []:
        if s.get("quoteAsset") != "USDT" or str(s.get("status")) != "1":
            continue
        if s.get("isSpotTradingAllowed") is False:
            continue
        address = (s.get("contractAddress") or "").strip()
        kind = address_kind(address)
        chainless = (address.lower() if kind == "evm" else address) if kind else None
        taker = s.get("takerCommission")
        fee, source = (fnum(taker), "venue") if taker not in (None, "") else (0.0005, "schedule")
        markets.append(Market("mexc", s["symbol"], (s.get("baseAsset") or "").upper(), fee,
                              source, {}, chainless))
    return markets


def parse_mexc_tickers(payload: list) -> dict[str, Ticker]:
    return {t.get("symbol"): Ticker(fnum(t.get("bidPrice")), fnum(t.get("askPrice")),
                                    fnum(t.get("quoteVolume"))) for t in payload or []}


def parse_mexc_book(symbol: str, payload: dict) -> OrderBook | None:
    return book_from(symbol, payload.get("bids"), payload.get("asks"), payload.get("timestamp") or 0,
                     int(fnum(payload.get("lastUpdateId"))))


def parse_gate_reference(pairs: list, currencies: list) -> list[Market]:
    by_currency = {c.get("currency"): c for c in currencies or []}
    markets = []
    for p in pairs or []:
        if p.get("quote") != "USDT" or p.get("trade_status") != "tradable":
            continue
        base = p.get("base") or ""
        currency = by_currency.get(base) or {}
        chains: dict[str, ChainListing] = {}
        if not currency.get("delisted"):
            for ch in currency.get("chains") or []:
                chain = GATE_CHAINS.get(ch.get("name") or "")
                address = normalise_address(ch.get("addr"), chain or "")
                if chain and address:
                    _add_listing(chains, ChainListing(
                        chain, address, not ch.get("deposit_disabled", True),
                        not ch.get("withdraw_disabled", True), None,
                        bool(ch.get("withdraw_delayed")),
                    ))
        fee = p.get("fee")
        fee_frac, source = (fnum(fee) / 100.0, "venue") if fee not in (None, "") else (0.002, "schedule")
        markets.append(Market("gate", p["id"], base.upper(), fee_frac, source, chains))
    return markets


def parse_gate_tickers(payload: list) -> dict[str, Ticker]:
    return {t.get("currency_pair"): Ticker(fnum(t.get("highest_bid")), fnum(t.get("lowest_ask")),
                                           fnum(t.get("quote_volume"))) for t in payload or []}


def parse_gate_book(symbol: str, payload: dict) -> OrderBook | None:
    return book_from(symbol, payload.get("bids"), payload.get("asks"), payload.get("current") or 0,
                     int(fnum(payload.get("id"))))


def parse_bitget_reference(symbols_payload: dict, coins_payload: dict) -> list[Market]:
    coins = {(c.get("coin") or "").upper(): c for c in coins_payload.get("data") or []}
    markets = []
    for s in symbols_payload.get("data") or []:
        if s.get("quoteCoin") != "USDT" or s.get("status") != "online":
            continue
        if s.get("areaSymbol") != "no":  # tokenized stocks
            continue
        base = (s.get("baseCoin") or "").upper()
        chains: dict[str, ChainListing] = {}
        for ch in (coins.get(base) or {}).get("chains") or []:
            chain = BITGET_CHAINS.get(ch.get("chain") or "")
            address = normalise_address(ch.get("contractAddress"), chain or "")
            if chain and address:
                fee = fnum(ch.get("withdrawFee")) + fnum(ch.get("extraWithdrawFee"))
                _add_listing(chains, ChainListing(
                    chain, address, str(ch.get("rechargeable")).lower() == "true",
                    str(ch.get("withdrawable")).lower() == "true", fee or None,
                    str(ch.get("congestion") or "normal").lower() not in ("normal", ""),
                ))
        taker = s.get("takerFeeRate")
        fee_frac, source = (fnum(taker), "venue") if taker not in (None, "") else (0.001, "schedule")
        markets.append(Market("bitget", s["symbol"], base, fee_frac, source, chains))
    return markets


def parse_bitget_tickers(payload: dict) -> dict[str, Ticker]:
    return {t.get("symbol"): Ticker(fnum(t.get("bidPr")), fnum(t.get("askPr")),
                                    fnum(t.get("usdtVolume")) or fnum(t.get("quoteVolume")))
            for t in payload.get("data") or []}


def parse_bitget_book(symbol: str, payload: dict) -> OrderBook | None:
    data = payload.get("data") or {}
    return book_from(symbol, data.get("bids"), data.get("asks"), int(fnum(data.get("ts"))))


def parse_htx_reference(symbols_payload: dict, currencies_payload: dict) -> list[Market]:
    currencies = {(c.get("currency") or "").lower(): c for c in currencies_payload.get("data") or []}
    markets = []
    for s in symbols_payload.get("data") or []:
        if s.get("qc") != "usdt" or s.get("state") != "online":
            continue
        base = (s.get("bc") or "").lower()
        chains: dict[str, ChainListing] = {}
        for ch in (currencies.get(base) or {}).get("chains") or []:
            chain = HTX_CHAINS.get(ch.get("baseChain") or "")
            address = normalise_address(ch.get("contractAddress"), chain or "")
            if chain and address:
                _add_listing(chains, ChainListing(
                    chain, address, ch.get("depositStatus") == "allowed",
                    ch.get("withdrawStatus") == "allowed",
                    fnum(ch.get("transactFeeWithdraw")) or None,
                ))
        markets.append(Market("htx", s["sc"], base.upper(), 0.002, "schedule", chains))
    return markets


def parse_htx_tickers(payload: dict) -> dict[str, Ticker]:
    return {t.get("symbol"): Ticker(fnum(t.get("bid")), fnum(t.get("ask")), fnum(t.get("vol")))
            for t in payload.get("data") or []}


def parse_htx_book(symbol: str, payload: dict) -> OrderBook | None:
    tick = payload.get("tick") or {}
    return book_from(symbol, tick.get("bids"), tick.get("asks"), payload.get("ts") or 0,
                     int(fnum(tick.get("version"))))


def parse_bingx_reference(payload: dict) -> list[Market]:
    data = payload.get("data") or {}
    rows = data.get("symbols") if isinstance(data, dict) else data
    markets = []
    for s in rows or []:
        symbol = s.get("symbol") or ""
        if not symbol.endswith("-USDT") or int(fnum(s.get("status"))) != 1:
            continue
        markets.append(Market("bingx", symbol, symbol[:-5].upper(), 0.001, "schedule"))
    return markets


def parse_bingx_tickers(payload: dict) -> dict[str, Ticker]:
    return {t.get("symbol"): Ticker(fnum(t.get("bidPrice")), fnum(t.get("askPrice")),
                                    fnum(t.get("quoteVolume"))) for t in payload.get("data") or []}


def parse_bingx_book(symbol: str, payload: dict) -> OrderBook | None:
    data = payload.get("data") or {}
    return book_from(symbol, data.get("bids"), data.get("asks"), payload.get("timestamp") or 0)


def parse_bybit_reference(payload: dict) -> list[Market]:
    markets = []
    for s in (payload.get("result") or {}).get("list") or []:
        if s.get("quoteCoin") != "USDT" or s.get("status") != "Trading":
            continue
        markets.append(Market("bybit", s["symbol"], (s.get("baseCoin") or "").upper(), 0.001, "schedule"))
    return markets


def parse_bybit_tickers(payload: dict) -> dict[str, Ticker]:
    return {t.get("symbol"): Ticker(fnum(t.get("bid1Price")), fnum(t.get("ask1Price")),
                                    fnum(t.get("turnover24h")))
            for t in (payload.get("result") or {}).get("list") or []}


def parse_bybit_book(symbol: str, payload: dict) -> OrderBook | None:
    result = payload.get("result") or {}
    return book_from(symbol, result.get("b"), result.get("a"), result.get("ts") or 0,
                     int(fnum(result.get("seq"))))


def parse_okx_reference(payload: dict) -> list[Market]:
    markets = []
    for s in payload.get("data") or []:
        if s.get("quoteCcy") != "USDT" or s.get("state") != "live":
            continue
        markets.append(Market("okx", s["instId"], (s.get("baseCcy") or "").upper(), 0.001, "schedule"))
    return markets


def parse_okx_tickers(payload: dict) -> dict[str, Ticker]:
    return {t.get("instId"): Ticker(fnum(t.get("bidPx")), fnum(t.get("askPx")), fnum(t.get("volCcy24h")))
            for t in payload.get("data") or []}


def parse_okx_book(symbol: str, payload: dict) -> OrderBook | None:
    rows = payload.get("data") or []
    if not rows:
        return None
    return book_from(symbol, rows[0].get("bids"), rows[0].get("asks"), int(fnum(rows[0].get("ts"))),
                     int(fnum(rows[0].get("seqId"))))


# Platform-token discounts, applied only with --fee-discount.
FEE_DISCOUNT = {"kucoin": 0.20, "mexc": 0.20, "bitget": 0.20, "htx": 0.25}


# ---------------------------------------------------------------------------
# Venue adapters (network)
# ---------------------------------------------------------------------------


def _check_code(payload: Any, ok_codes: tuple = ("200000", "00000", "0", 0, 200, "ok")) -> Any:
    if isinstance(payload, dict):
        code = payload.get("code", payload.get("retCode", payload.get("status", 0)))
        if code not in ok_codes and code is not None:
            raise HttpError("", 0, f"venue error code {code}: {str(payload)[:160]}")
    return payload


@dataclass
class Venue:
    name: str
    rate: float
    identity: str  # contract | chainless | inferred
    reference: Callable[[HttpClient], Awaitable[list[Market]]]
    tickers: Callable[[HttpClient], Awaitable[dict[str, Ticker]]]
    book: Callable[[HttpClient, str], Awaitable[OrderBook | None]]
    pair_symbol: Callable[[str], str]


async def _kucoin_reference(h: HttpClient) -> list[Market]:
    symbols, currencies = await asyncio.gather(
        h.get_json("https://api.kucoin.com/api/v2/symbols"),
        h.get_json("https://api.kucoin.com/api/v3/currencies"),
    )
    return parse_kucoin_reference(_check_code(symbols), _check_code(currencies))


async def _mexc_reference(h: HttpClient) -> list[Market]:
    return parse_mexc_reference(await h.get_json("https://api.mexc.com/api/v3/exchangeInfo"))


async def _gate_reference(h: HttpClient) -> list[Market]:
    pairs, currencies = await asyncio.gather(
        h.get_json("https://api.gateio.ws/api/v4/spot/currency_pairs"),
        h.get_json("https://api.gateio.ws/api/v4/spot/currencies"),
    )
    return parse_gate_reference(pairs, currencies)


async def _bitget_reference(h: HttpClient) -> list[Market]:
    symbols, coins = await asyncio.gather(
        h.get_json("https://api.bitget.com/api/v2/spot/public/symbols"),
        h.get_json("https://api.bitget.com/api/v2/spot/public/coins"),
    )
    return parse_bitget_reference(_check_code(symbols), _check_code(coins))


async def _htx_reference(h: HttpClient) -> list[Market]:
    symbols, currencies = await asyncio.gather(
        h.get_json("https://api.huobi.pro/v2/settings/common/symbols"),
        h.get_json("https://api.huobi.pro/v2/reference/currencies"),
    )
    return parse_htx_reference(symbols, currencies)


def build_venues() -> dict[str, Venue]:
    async def kucoin_tickers(h):
        return parse_kucoin_tickers(_check_code(await h.get_json("https://api.kucoin.com/api/v1/market/allTickers")))

    async def kucoin_book(h, s):
        return parse_kucoin_book(s, _check_code(await h.get_json(
            "https://api.kucoin.com/api/v1/market/orderbook/level2_100", params={"symbol": s})))

    async def mexc_tickers(h):
        return parse_mexc_tickers(await h.get_json("https://api.mexc.com/api/v3/ticker/24hr"))

    async def mexc_book(h, s):
        return parse_mexc_book(s, await h.get_json("https://api.mexc.com/api/v3/depth",
                                                   params={"symbol": s, "limit": "100"}))

    async def gate_tickers(h):
        return parse_gate_tickers(await h.get_json("https://api.gateio.ws/api/v4/spot/tickers"))

    async def gate_book(h, s):
        return parse_gate_book(s, await h.get_json("https://api.gateio.ws/api/v4/spot/order_book",
                                                   params={"currency_pair": s, "limit": "100", "with_id": "true"}))

    async def bitget_tickers(h):
        return parse_bitget_tickers(_check_code(await h.get_json("https://api.bitget.com/api/v2/spot/market/tickers")))

    async def bitget_book(h, s):
        return parse_bitget_book(s, _check_code(await h.get_json(
            "https://api.bitget.com/api/v2/spot/market/orderbook",
            params={"symbol": s, "type": "step0", "limit": "150"})))

    async def htx_tickers(h):
        return parse_htx_tickers(await h.get_json("https://api.huobi.pro/market/tickers"))

    async def htx_book(h, s):
        return parse_htx_book(s, await h.get_json("https://api.huobi.pro/market/depth",
                                                  params={"symbol": s, "type": "step0"}))

    async def bingx_reference(h):
        return parse_bingx_reference(_check_code(await h.get_json(
            "https://open-api.bingx.com/openApi/spot/v1/common/symbols")))

    async def bingx_tickers(h):
        return parse_bingx_tickers(_check_code(await h.get_json(
            "https://open-api.bingx.com/openApi/spot/v1/ticker/24hr",
            params={"timestamp": str(int(time.time() * 1000))})))

    async def bingx_book(h, s):
        return parse_bingx_book(s, _check_code(await h.get_json(
            "https://open-api.bingx.com/openApi/spot/v1/market/depth", params={"symbol": s, "limit": "100"})))

    async def bybit_reference(h):
        return parse_bybit_reference(_check_code(await h.get_json(
            "https://api.bybit.com/v5/market/instruments-info", params={"category": "spot", "limit": "1000"})))

    async def bybit_tickers(h):
        return parse_bybit_tickers(_check_code(await h.get_json(
            "https://api.bybit.com/v5/market/tickers", params={"category": "spot"})))

    async def bybit_book(h, s):
        return parse_bybit_book(s, _check_code(await h.get_json(
            "https://api.bybit.com/v5/market/orderbook", params={"category": "spot", "symbol": s, "limit": "200"})))

    async def okx_reference(h):
        return parse_okx_reference(_check_code(await h.get_json(
            "https://www.okx.com/api/v5/public/instruments", params={"instType": "SPOT"})))

    async def okx_tickers(h):
        return parse_okx_tickers(_check_code(await h.get_json(
            "https://www.okx.com/api/v5/market/tickers", params={"instType": "SPOT"})))

    async def okx_book(h, s):
        return parse_okx_book(s, _check_code(await h.get_json(
            "https://www.okx.com/api/v5/market/books", params={"instId": s, "sz": "400"})))

    return {
        "kucoin": Venue("kucoin", 8.0, "contract", _kucoin_reference, kucoin_tickers, kucoin_book,
                        lambda b: f"{b}-USDT"),
        "mexc": Venue("mexc", 8.0, "chainless", _mexc_reference, mexc_tickers, mexc_book,
                      lambda b: f"{b}USDT"),
        "gate": Venue("gate", 8.0, "contract", _gate_reference, gate_tickers, gate_book,
                      lambda b: f"{b}_USDT"),
        "bitget": Venue("bitget", 8.0, "contract", _bitget_reference, bitget_tickers, bitget_book,
                        lambda b: f"{b}USDT"),
        "htx": Venue("htx", 8.0, "contract", _htx_reference, htx_tickers, htx_book,
                     lambda b: f"{b.lower()}usdt"),
        "bingx": Venue("bingx", 8.0, "inferred", bingx_reference, bingx_tickers, bingx_book,
                       lambda b: f"{b}-USDT"),
        "bybit": Venue("bybit", 8.0, "inferred", bybit_reference, bybit_tickers, bybit_book,
                       lambda b: f"{b}USDT"),
        "okx": Venue("okx", 8.0, "inferred", okx_reference, okx_tickers, okx_book,
                     lambda b: f"{b}-USDT"),
    }


# ---------------------------------------------------------------------------
# DexScreener
# ---------------------------------------------------------------------------


async def dex_lookup_tokens(
    http: HttpClient, lookups: set[tuple[str, str]]
) -> list[dict]:
    """All pair rows for (chain, token) lookups, 30 tokens per request.

    ``/tokens/v1`` returns the top pool per token and caps the response at
    30 pairs, so 30 addresses per call loses nothing.
    """
    by_chain: dict[str, list[str]] = {}
    for chain, address in sorted(lookups):
        by_chain.setdefault(chain, []).append(address)
    urls = []
    for chain, addresses in by_chain.items():
        for start in range(0, len(addresses), DEX_BATCH):
            urls.append(f"{DEXSCREENER}/tokens/v1/{chain}/{','.join(addresses[start:start + DEX_BATCH])}")
    results = await asyncio.gather(*(http.get_json_safe(url, default=[]) for url in urls))
    rows: list[dict] = []
    for payload in results:
        if isinstance(payload, list):
            rows.extend(r for r in payload if isinstance(r, dict))
    return rows


async def dex_token_pairs(http: HttpClient, chain: str, address: str) -> list[dict]:
    payload = await http.get_json_safe(f"{DEXSCREENER}/token-pairs/v1/{chain}/{address}", default=[])
    return [r for r in payload if isinstance(r, dict)] if isinstance(payload, list) else []


async def dex_refresh_pools(http: HttpClient, pools: list[PoolInfo]) -> dict[str, dict]:
    """Live pair rows for the pools we chose, by pair address, 30 per call."""
    by_chain: dict[str, list[str]] = {}
    for pool in pools:
        by_chain.setdefault(pool.chain, []).append(pool.pair_address)
    urls = []
    for chain, addresses in by_chain.items():
        unique = sorted(set(addresses))
        for start in range(0, len(unique), DEX_BATCH):
            urls.append(f"{DEXSCREENER}/latest/dex/pairs/{chain}/{','.join(unique[start:start + DEX_BATCH])}")
    results = await asyncio.gather(*(http.get_json_safe(url, default=None) for url in urls))
    rows: dict[str, dict] = {}
    for payload in results:
        if not isinstance(payload, dict):
            continue
        pairs = payload.get("pairs") or []
        if isinstance(pairs, dict):
            pairs = [pairs]
        for row in pairs:
            chain = (row.get("chainId") or "").lower()
            rows[f"{chain}:{norm_pool(row.get('pairAddress') or '', chain)}"] = row
    return rows


def refresh_pool(pool: PoolInfo, row: dict) -> bool:
    """Update price and liquidity in place from a fresh pair row."""
    fresh, _ = parse_dex_pair(row, pool.chain, pool.token_address)
    if fresh is None or fresh.price_usd <= 0:
        return False
    pool.price_usd = fresh.price_usd
    pool.counter_usd = fresh.counter_usd
    pool.price_in_counter = fresh.price_in_counter
    pool.liquidity_usd = fresh.liquidity_usd
    pool.counter_usd_source = "feed"
    return True


NATIVE_SYMBOL = {"WETH": "ETH", "ETH": "ETH", "WBNB": "BNB", "BNB": "BNB", "SOL": "SOL", "WSOL": "SOL"}


def reprice_counter(pool: PoolInfo, natives: dict[str, float]) -> None:
    """Value the pool's counter token from this sample's CEX books.

    DexScreener's dollar price of WETH lags; when ETH moves, every
    WETH-paired pool looks mispriced against the CEX at once.  The first
    clean smoke run showed exactly that: 90 of one sample's 128 "open"
    routes were WETH pools in the same direction.  A dollar stable is
    valued at $1.
    """
    if pool.price_in_counter <= 0:
        return
    if pool.counter_kind in ("usdt", "stable"):
        live = 1.0
    else:
        live = natives.get(NATIVE_SYMBOL.get(pool.counter_symbol, ""), 0.0)
        if live <= 0:
            return
    pool.counter_usd = live
    pool.price_usd = pool.price_in_counter * live
    pool.counter_usd_source = "cex" if pool.counter_kind == "native" else "peg"


# ---------------------------------------------------------------------------
# Universe
# ---------------------------------------------------------------------------


@dataclass
class Universe:
    routes: list[Route]
    pools: dict[str, PoolInfo]
    rejections: Counter
    venue_errors: dict[str, str]
    markets_seen: dict[str, int]
    version: int = 0


def _market_listing_routes(
    market: Market,
    ticker: Ticker,
    pools: dict[tuple[str, str], PoolInfo],
    args: argparse.Namespace,
    rejections: Counter,
) -> list[tuple[Route, PoolInfo]]:
    """Routes for a venue that publishes chain + contract per token."""
    out = []
    for chain, listing in market.chains.items():
        if chain not in args.chains:
            continue
        if listing.transfers_ok is False:
            rejections[f"{market.venue}:transfers_disabled"] += 1
            continue
        pool = pools.get((chain, listing.address))
        if pool is None:
            rejections[f"{market.venue}:no_pool"] += 1
            continue
        out.append((Route(
            route_id=f"{market.venue}:{market.symbol}:{chain}", venue=market.venue,
            symbol=market.symbol, base=market.base, chain=chain, token_address=listing.address,
            identity="contract", deposit=listing.deposit, withdraw=listing.withdraw,
            delayed=listing.delayed, withdraw_fee_token=listing.withdraw_fee_token,
            taker_fee=market.taker_fee, fee_source=market.fee_source, vol_usd=ticker.vol_usd,
            pool_key=pool.key), pool))
    if market.chains and not out:
        rejections[f"{market.venue}:no_route"] += 1
    return out


def build_routes(
    markets_by_venue: dict[str, list[Market]],
    tickers_by_venue: dict[str, dict[str, Ticker]],
    pools: dict[tuple[str, str], PoolInfo],
    identity_by_venue: dict[str, str],
    args: argparse.Namespace,
) -> tuple[list[Route], dict[str, PoolInfo], Counter]:
    """Join markets to pools; price-check; infer identity where needed.

    Pure given its inputs, so the matching rules are testable offline.
    """
    rejections: Counter = Counter()
    chosen: list[tuple[Route, PoolInfo]] = []

    # Contracts published by venues that publish them, by symbol, for the
    # venues that publish nothing.
    by_symbol: dict[str, set[tuple[str, str]]] = {}
    for venue, markets in markets_by_venue.items():
        if identity_by_venue.get(venue) == "inferred":
            continue
        for market in markets:
            for chain, listing in market.chains.items():
                by_symbol.setdefault(market.base, set()).add((chain, listing.address))
            if market.chainless_address:
                for chain in SUPPORTED_CHAINS:
                    address = normalise_address(market.chainless_address, chain)
                    if address:
                        by_symbol.setdefault(market.base, set()).add((chain, address))

    for venue, markets in markets_by_venue.items():
        tickers = tickers_by_venue.get(venue) or {}
        identity = identity_by_venue.get(venue, "contract")
        for market in markets:
            if is_excluded_base(market.base):
                rejections[f"{venue}:excluded_base"] += 1
                continue
            ticker = tickers.get(market.symbol)
            if ticker is None or ticker.mid <= 0:
                rejections[f"{venue}:no_ticker"] += 1
                continue
            if ticker.vol_usd < args.min_volume:
                rejections[f"{venue}:low_volume"] += 1
                continue
            if identity == "contract":
                candidates = _market_listing_routes(market, ticker, pools, args, rejections)
            elif identity == "chainless":
                candidates = []
                if not market.chainless_address:
                    rejections[f"{venue}:no_contract"] += 1
                    continue
                options = []
                for chain in args.chains:
                    address = normalise_address(market.chainless_address, chain)
                    pool = pools.get((chain, address)) if address else None
                    if pool is not None:
                        options.append((pool.liquidity_usd, chain, address, pool))
                if not options:
                    rejections[f"{venue}:no_pool"] += 1
                    continue
                options.sort(reverse=True)
                _, chain, address, pool = options[0]
                note = f"chain from pool; {len(options)} chain(s) with a pool"
                candidates = [(Route(
                    route_id=f"{venue}:{market.symbol}:{chain}", venue=venue, symbol=market.symbol,
                    base=market.base, chain=chain, token_address=address,
                    identity="contract_chain_by_dex", deposit=None, withdraw=None, delayed=False,
                    withdraw_fee_token=None, taker_fee=market.taker_fee, fee_source=market.fee_source,
                    vol_usd=ticker.vol_usd, pool_key=pool.key, identity_note=note), pool)]
            else:  # inferred
                agreeing = []
                for chain, address in sorted(by_symbol.get(market.base, ())):
                    if chain not in args.chains:
                        continue
                    pool = pools.get((chain, address))
                    if pool is None:
                        continue
                    if price_mismatch(ticker.mid, pool.price_usd) <= args.infer_tolerance:
                        agreeing.append((pool.liquidity_usd, chain, address, pool))
                if not agreeing:
                    rejections[f"{venue}:inferred_no_match"] += 1
                    continue
                agreeing.sort(reverse=True)
                _, chain, address, pool = agreeing[0]
                distinct = len({a for _, _, a, _ in agreeing})
                note = f"symbol match within {args.infer_tolerance:.0%}; {distinct} agreeing contract(s)"
                candidates = [(Route(
                    route_id=f"{venue}:{market.symbol}:{chain}", venue=venue, symbol=market.symbol,
                    base=market.base, chain=chain, token_address=address, identity="inferred",
                    deposit=None, withdraw=None, delayed=False, withdraw_fee_token=None,
                    taker_fee=market.taker_fee, fee_source=market.fee_source, vol_usd=ticker.vol_usd,
                    pool_key=pool.key, identity_note=note), pool)]

            for route, pool in candidates:
                if price_mismatch(ticker.mid, pool.price_usd) > args.max_mismatch:
                    rejections[f"{venue}:price_mismatch"] += 1
                    continue
                if args.require_known_transfers and route.transfers != "on":
                    rejections[f"{venue}:transfers_unknown"] += 1
                    continue
                if args.fee_discount and venue in FEE_DISCOUNT:
                    route.taker_fee *= 1.0 - FEE_DISCOUNT[venue]
                    route.fee_source += "+discount"
                chosen.append((route, pool))

    pool_map: dict[str, PoolInfo] = {}
    routes: list[Route] = []
    for route, pool in chosen:
        pool_map.setdefault(pool.key, pool)
        routes.append(route)
    return routes, pool_map, rejections


async def build_universe(state: "ScanState") -> Universe:
    args = state.args
    started = time.monotonic()
    venue_names = list(state.venues)
    results = await asyncio.gather(
        *(state.venues[name].reference(state.http[name]) for name in venue_names),
        *(state.venues[name].tickers(state.http[name]) for name in venue_names),
        return_exceptions=True,
    )
    markets_by_venue: dict[str, list[Market]] = {}
    tickers_by_venue: dict[str, dict[str, Ticker]] = {}
    errors: dict[str, str] = {}
    for index, name in enumerate(venue_names):
        reference, tickers = results[index], results[index + len(venue_names)]
        if isinstance(reference, BaseException) or isinstance(tickers, BaseException):
            bad = reference if isinstance(reference, BaseException) else tickers
            errors[name] = f"{type(bad).__name__}: {str(bad)[:200]}"
            logger.warning("venue %s reference failed: %s", name, errors[name])
            continue
        markets_by_venue[name] = reference
        tickers_by_venue[name] = tickers
    state.last_tickers.update(tickers_by_venue)

    # Every (chain, address) worth asking the DEX about.
    lookups: set[tuple[str, str]] = set()
    for name, markets in markets_by_venue.items():
        tickers = tickers_by_venue[name]
        for market in markets:
            ticker = tickers.get(market.symbol)
            if is_excluded_base(market.base) or ticker is None or ticker.vol_usd < args.min_volume:
                continue
            for chain, listing in market.chains.items():
                if chain in args.chains and listing.transfers_ok is not False:
                    lookups.add((chain, listing.address))
            if market.chainless_address:
                for chain in args.chains:
                    address = normalise_address(market.chainless_address, chain)
                    if address:
                        lookups.add((chain, address))
    rows = await dex_lookup_tokens(state.dex_http, lookups)
    pools, dex_reasons = pick_best_pools(rows, lookups, args.min_liquidity)

    # The top pool can be paired with something we cannot price (VIRTUAL,
    # another meme); look deeper for a bridgeable one, within a budget.
    deep = [key for key in lookups if key not in pools]
    seen_counter_reject = {
        (row.get("chainId", "").lower(), normalise_address((row.get(side) or {}).get("address"),
                                                            row.get("chainId", "").lower()))
        for row in rows for side in ("baseToken", "quoteToken")
    }
    deep = [key for key in deep if key in seen_counter_reject][: args.deep_pool_lookups]
    if deep:
        extra = await asyncio.gather(*(dex_token_pairs(state.dex_http, c, a) for c, a in deep))
        more, _ = pick_best_pools([r for batch in extra for r in batch], set(deep), args.min_liquidity)
        pools.update(more)

    # Keep fee knowledge gathered earlier in the run.
    for key, pool in pools.items():
        old = state.universe.pools.get(pool.key) if state.universe else None
        if old is not None:
            pool.fee_bps, pool.fee_source = old.fee_bps, old.fee_source
            pool.fee_resolution_tried, pool.chain_kind = old.fee_resolution_tried, old.chain_kind

    identity = {name: state.venues[name].identity for name in markets_by_venue}
    routes, pool_map, rejections = build_routes(markets_by_venue, tickers_by_venue, pools, identity, args)
    rejections.update({f"dex:{k}": v for k, v in dex_reasons.items()})
    version = (state.universe.version + 1) if state.universe else 1
    logger.info(
        "universe v%d: %d routes on %d pools from %d DEX lookups (%d deep) in %.0fs; venues %s; errors %s",
        version, len(routes), len(pool_map), len(lookups), len(deep), time.monotonic() - started,
        dict(Counter(r.venue for r in routes)), errors or "none",
    )
    return Universe(routes, pool_map, rejections, errors,
                    {k: len(v) for k, v in markets_by_venue.items()}, version)


# ---------------------------------------------------------------------------
# Gas
# ---------------------------------------------------------------------------


def native_prices(tickers_by_venue: dict[str, dict[str, Ticker]], venues: dict[str, Venue]) -> dict[str, float]:
    out: dict[str, float] = {}
    for native in ("ETH", "BNB", "SOL"):
        for name in ("kucoin", "mexc", "gate", "bitget", "okx", "bybit", "htx", "bingx"):
            ticker = (tickers_by_venue.get(name) or {}).get(venues[name].pair_symbol(native)) if name in venues else None
            if ticker is not None and ticker.mid > 0:
                out[native] = ticker.mid
                break
    return out


async def read_gas(rpc: EvmRpcClient, chains: list[str], natives: dict[str, float]) -> dict[str, dict]:
    """USD per swap and per extra hop, from the chain's current gas price."""
    out: dict[str, dict] = {}
    for chain in chains:
        if chain == "solana":
            out[chain] = {"swap_usd": SOLANA_TX_USD, "hop_usd": 0.0, "source": "assumed"}
            continue
        native = natives.get(NATIVE_OF_CHAIN[chain], 0.0)
        try:
            wei = await rpc.gas_price(chain)
        except Exception as exc:  # noqa: BLE001 - fall back to the table
            logger.warning("gas price read failed on %s: %s", chain, exc)
            wei = 0
        if wei > 0 and native > 0:
            l2 = L2_DATA_FEE_USD.get(chain, 0.0)
            swap = wei * GAS_UNITS_SWAP / 1e18 * native + l2
            hop = wei * GAS_UNITS_HOP / 1e18 * native
            out[chain] = {"swap_usd": round(swap, 5), "hop_usd": round(hop, 5), "source": "rpc",
                          "gwei": round(wei / 1e9, 4), "native_usd": native}
        else:
            out[chain] = {"swap_usd": FALLBACK_GAS_USD[chain], "hop_usd": FALLBACK_GAS_USD[chain] / 2,
                          "source": "table"}
    return out


# ---------------------------------------------------------------------------
# Jupiter
# ---------------------------------------------------------------------------


async def jupiter_quote(jup: JupiterClient, input_mint: str, output_mint: str, amount_raw: int) -> Quote | None:
    """Like ``JupiterClient.quote`` but against the keyless api.jup.ag host."""
    if amount_raw <= 0:
        return None
    in_dec, out_dec = await jup.decimals(input_mint), await jup.decimals(output_mint)
    if in_dec is None or out_dec is None:
        return None
    try:
        payload = await jup._get(JUPITER_QUOTE_URL, {
            "inputMint": input_mint, "outputMint": output_mint,
            "amount": str(amount_raw), "slippageBps": "50",
        })
    except JupiterError as exc:
        logger.debug("jupiter quote failed: %s", exc)
        return None
    if not isinstance(payload, dict):
        return None
    try:
        out_amount, in_amount = int(payload["outAmount"]), int(payload["inAmount"])
    except (KeyError, TypeError, ValueError):
        return None
    if out_amount <= 0 or in_amount <= 0:
        return None
    return Quote(input_mint, output_mint, in_amount, out_amount, in_dec, out_dec,
                 fnum(payload.get("priceImpactPct")), int(fnum(payload.get("contextSlot"))),
                 _route_labels(payload))


# ---------------------------------------------------------------------------
# Sampling
# ---------------------------------------------------------------------------

GOPLUS_EVM = "https://api.gopluslabs.io/api/v1/token_security/{chain_id}"
GOPLUS_SOLANA = "https://api.gopluslabs.io/api/v1/solana/token_security"
GOPLUS_CHAIN_IDS = {"ethereum": 1, "bsc": 56, "base": 8453, "arbitrum": 42161}
QUOTE_MEMORY_S = 900.0
"""How long an executable quote's shortfall against the feed model is added
to the screen threshold, so a pool whose TVL hides thin in-range depth is not
re-quoted every minute but is looked at again within a quarter hour."""


@dataclass
class ScanState:
    args: argparse.Namespace
    venues: dict[str, Venue]
    http: dict[str, HttpClient]
    dex_http: HttpClient
    goplus_http: HttpClient
    rpc: EvmRpcClient
    jup: JupiterClient | None
    tax_screen: TransferTaxScreen
    universe: Universe | None = None
    gas: dict[str, dict] = field(default_factory=dict)
    last_tickers: dict[str, dict[str, Ticker]] = field(default_factory=dict)
    fee_resolutions: int = 0
    taxes: dict[tuple[str, str], TaxInfo] = field(default_factory=dict)
    goplus_cooldown_until: float = 0.0
    shortfall: dict[tuple[str, str], tuple[float, float]] = field(default_factory=dict)
    """(pool key, direction) -> (bps the executable quote fell short of the
    feed model at the quoted size, when)."""
    totals: Counter = field(default_factory=Counter)


def make_leg(pool: PoolInfo, price_usd: float, fee_bps: float, reserves: tuple[float, float] | None,
             tax: TaxInfo | None = None, bridge_bps: float | None = None) -> DexLeg:
    bridge = (pool.bridge_bps if bridge_bps is None else bridge_bps) / 10_000.0
    tax_buy = (tax.buy or 0.0) if tax else 0.0
    tax_sell = (tax.sell or 0.0) if tax else 0.0
    if reserves is not None:
        return DexLeg(reserves[0], reserves[1], fee_bps / 10_000.0, bridge, 1.0, tax_buy, tax_sell)
    leg = DexLeg.from_liquidity(pool.liquidity_usd, price_usd, fee_bps / 10_000.0, bridge)
    return replace(leg, tax_buy=tax_buy, tax_sell=tax_sell)


def gas_for_route(state: ScanState, pool: PoolInfo, jupiter: bool = False) -> float:
    g = state.gas.get(pool.chain) or {"swap_usd": FALLBACK_GAS_USD.get(pool.chain, 0.5), "hop_usd": 0.0}
    hop = g["hop_usd"] if (pool.counter_kind == "native" and not jupiter) else 0.0
    return g["swap_usd"] + hop


def evaluate_all(direction: str, book: OrderBook, taker: float, leg: DexLeg,
                 gas: float, sizes: tuple[float, ...]) -> dict[str, dict | None]:
    return {str(int(s)): evaluate_size(direction, book, s, taker, leg, gas) for s in sizes}


def tax_for_screen(tax: TaxInfo | None, direction: str) -> float:
    """Known tax on the DEX leg of ``direction``, in bps (0 when unknown)."""
    if tax is None:
        return 0.0
    value = tax.sell if direction == "buy_cex_sell_dex" else tax.buy
    return (value or 0.0) * 10_000.0


def calibrate_scale(direction: str, leg: DexLeg, amount_in: float, quoted_out: float) -> float | None:
    """Ratio of an executable quote to the pool model for the same input.

    ``amount_in`` is what reaches the pool (tokens after sell tax, or
    dollars after the bridge); ``quoted_out`` is the pool's output in
    dollars (sell) or tokens (buy), before bridge and buy tax.
    """
    model = leg.pool_usd_out(amount_in) if direction == "buy_cex_sell_dex" else leg.pool_tokens_out(amount_in)
    if model <= 0 or quoted_out <= 0:
        return None
    return quoted_out / model


async def resolve_fee(state: ScanState, pool: PoolInfo) -> None:
    """Read an EVM pool's own fee tier once; unknown stays assumed."""
    if pool.fee_bps is not None or pool.fee_resolution_tried or pool.chain not in EVM_CHAINS:
        return
    pool.fee_resolution_tried = True
    if not EVM_ADDRESS.match(pool.pair_address):
        return  # a V4 pool id, not a contract
    state.fee_resolutions += 1
    try:
        identity = await state.rpc.identity(pool.chain, pool.pair_address)
    except Exception as exc:  # noqa: BLE001
        logger.debug("identity failed for %s: %s", pool.key, exc)
        return
    if identity is None:
        return
    pool.chain_kind = identity.kind
    if identity.fee_bps is not None:
        pool.fee_bps, pool.fee_source = identity.fee_bps, "chain"
    elif identity.kind == "v2" and pool.dex_id in ("uniswap", "pancakeswap", "sushiswap"):
        pool.fee_bps = {"pancakeswap": 25.0}.get(pool.dex_id, 30.0)
        pool.fee_source = "chain_v2+protocol_fixed"


GOPLUS_COOLDOWN_S = 90.0


def goplus_record(payload: object, address: str) -> tuple[dict | None, bool]:
    """``(record, ok)`` from a GoPlus response.

    GoPlus signals its rate limit as HTTP 200 with ``code`` 4029 and an
    empty result.  Read naively that is "no data", and the first smoke run
    cached it as a clean token: LUCIC, 4.5% tax each way, came out as the
    best clean route.  Anything but ``code == 1`` is a failed lookup.
    """
    if not isinstance(payload, dict) or payload.get("code") != 1:
        return None, False
    result = payload.get("result") or {}
    record = result.get(address) or result.get(address.lower())
    return (record if isinstance(record, dict) and record else None), True


async def _goplus(state: ScanState, chain: str, address: str) -> tuple[TaxInfo | None, bool]:
    """``(tax, ok)``; ``ok`` False means the lookup failed and must be retried."""
    if time.time() < state.goplus_cooldown_until:
        return None, False
    try:
        if chain == "solana":
            payload = await state.goplus_http.get_json(GOPLUS_SOLANA, params={"contract_addresses": address})
        elif chain in GOPLUS_CHAIN_IDS:
            payload = await state.goplus_http.get_json(
                GOPLUS_EVM.format(chain_id=GOPLUS_CHAIN_IDS[chain]), params={"contract_addresses": address})
        else:
            return None, True
    except Exception as exc:  # noqa: BLE001 - one lookup
        logger.debug("goplus failed for %s:%s: %s", chain, address, exc)
        state.totals["goplus_failures"] += 1
        return None, False
    record, ok = goplus_record(payload, address)
    if not ok:
        state.totals["goplus_failures"] += 1
        state.goplus_cooldown_until = time.time() + GOPLUS_COOLDOWN_S
        logger.info("goplus refused (%s); pausing lookups %.0f s",
                    str((payload or {}).get("message") if isinstance(payload, dict) else payload)[:60],
                    GOPLUS_COOLDOWN_S)
        return None, False
    state.totals["goplus_ok"] += 1
    parsed = parse_goplus_solana(record) if chain == "solana" else parse_goplus_evm(record)
    return parsed, True


async def token_tax(state: ScanState, chain: str, address: str, allow_goplus: bool) -> TaxInfo:
    """Transfer taxes for a token.

    Two sources, deliberately different in cost.  The on-chain getter probe
    (``arbsim.discovery.tax``, one batched eth_call) runs for every EVM
    token that looks open, uncapped: it is what would have stopped GIGGLE.
    It is not enough on its own -- LUCIC taxes 4.5% behind no standard
    getter.  GoPlus simulates a buy and a sell and so *prices* the tax, but
    answers one address per call and rate-limits, so it is capped per
    sample.  Only a successful GoPlus answer is cached; anything else is
    asked again next sample.
    """
    key = (chain, address)
    if key in state.taxes:
        return state.taxes[key]
    getters: dict | None = None
    if chain in EVM_CHAINS:
        try:
            getters = await state.tax_screen.taxes_for(chain, address)
        except Exception as exc:  # noqa: BLE001
            logger.debug("tax probe failed for %s: %s", key, exc)
    goplus, ok = (await _goplus(state, chain, address)) if allow_goplus else (None, False)
    info = combine_tax(goplus, getters, chain)
    if allow_goplus and ok:
        state.taxes[key] = info
    return info


def _identity_orientation(identity, token: str) -> tuple[int, int] | None:
    """(token decimals, counter decimals) from a pool identity, or None."""
    if identity.token0 == token:
        return identity.decimals0, identity.decimals1
    if identity.token1 == token:
        return identity.decimals1, identity.decimals0
    return None


@dataclass
class SampleContext:
    """Per-sample caches, so a pool listed on six venues is read once."""

    confirms: Counter = field(default_factory=Counter)
    reads: dict[str, asyncio.Task] = field(default_factory=dict)
    scales: dict[tuple[str, str], asyncio.Task] = field(default_factory=dict)
    taxes: dict[tuple[str, str], asyncio.Task] = field(default_factory=dict)

    def once(self, cache: dict, key: Any, factory: Callable[[], Awaitable[Any]]) -> asyncio.Task:
        task = cache.get(key)
        if task is None:
            task = asyncio.ensure_future(factory())
            cache[key] = task
        return task


async def _read_price(state: ScanState, pool: PoolInfo):
    try:
        return await state.rpc.read_price(pool.chain, pool.pair_address, pool.token_address,
                                          pool.counter_address)
    except Exception as exc:  # noqa: BLE001
        logger.debug("chain read failed %s: %s", pool.key, exc)
        return None


async def confirm_evm(state: ScanState, ctx: SampleContext, route: Route, pool: PoolInfo, direction: str,
                      book: OrderBook, taker: float, sizes: tuple[float, ...], gas: float,
                      tax: TaxInfo, quote_size: float) -> dict | None:
    """Re-price an EVM leg from the chain: spot from the pool, then an
    executable quote from its router or QuoterV2 at the best size.

    The quote's ratio to the model (its *scale*) is a property of the pool,
    direction and size, so it is shared by every venue listing the pool in
    the same sample rather than asked again.
    """
    reading = await ctx.once(ctx.reads, pool.key, lambda: _read_price(state, pool))
    if reading is None or reading.price_native <= 0:
        return None
    chain_price = reading.price_native * pool.counter_usd
    if reading.fee_bps is not None:
        pool.fee_bps, pool.fee_source = reading.fee_bps, "chain"
    elif reading.kind == "v2" and pool.fee_bps is None and pool.dex_id in ("uniswap", "pancakeswap", "sushiswap"):
        pool.fee_bps = {"pancakeswap": 25.0}.get(pool.dex_id, 30.0)
        pool.fee_source = "chain_v2+protocol_fixed"
    pool.chain_kind = reading.kind
    fee_bps, fee_source = pool.fee_for_eval()
    reserves = None
    impact_model = "cpmm_on_half_tvl_approx"
    if reading.has_exact_depth:
        reserves = (reading.reserve_base, reading.reserve_quote * pool.counter_usd)
        impact_model = "cpmm_chain_reserves"
    leg = make_leg(pool, chain_price, fee_bps, reserves, tax)
    results = evaluate_all(direction, book, taker, leg, gas, sizes)
    confirm: dict[str, Any] = {"chain_price_usd": chain_price, "kind": reading.kind,
                               "feed_vs_chain_bps": round((pool.price_usd / chain_price - 1.0) * 10_000.0, 2)}
    source = "chain_spot"

    size = quote_size

    async def ask() -> tuple[float, str] | None:
        identity = await state.rpc.identity(pool.chain, pool.pair_address)
        orientation = _identity_orientation(identity, pool.token_address) if identity else None
        if orientation is None:
            return None
        dec_token, dec_counter = orientation
        if direction == "buy_cex_sell_dex":
            tokens = book.buy_with_quote(size).base_amount * (1.0 - taker) * (1.0 - leg.tax_sell)
            amount_in, token_in, token_out = tokens, pool.token_address, pool.counter_address
            raw_in, dec_in, dec_out = int(tokens * 10 ** dec_token), dec_token, dec_counter
        else:
            usd_in = size * (1.0 - leg.bridge)
            amount_in, token_in, token_out = usd_in, pool.counter_address, pool.token_address
            raw_in, dec_in, dec_out = int(usd_in / pool.counter_usd * 10 ** dec_counter), dec_counter, dec_token
        try:
            quote = await quote_exact_in(state.rpc, pool.chain, pool.dex_id, token_in, token_out, raw_in,
                                         dec_in, dec_out, 0.0, kind=reading.kind, fee_bps=reading.fee_bps,
                                         stable=reading.stable, factory=reading.factory)
        except Exception as exc:  # noqa: BLE001
            logger.debug("quote failed %s: %s", pool.key, exc)
            return None
        if quote is None or quote.amount_out <= 0:
            return None
        quoted = quote.amount_out * pool.counter_usd if direction == "buy_cex_sell_dex" else quote.amount_out
        scale = calibrate_scale(direction, leg, amount_in, quoted)
        return (scale, quote.router) if scale is not None else None

    answer = await ctx.once(ctx.scales, (pool.key, direction), ask)
    if answer is not None:
        scale, router = answer
        leg = replace(leg, scale=scale)
        results = mark_extrapolated(evaluate_all(direction, book, taker, leg, gas, sizes), size)
        source = f"chain_quote@{int(size)}"
        impact_model += "_scaled_to_quote"
        confirm.update({"quote_size_usd": size, "quote_scale": round(scale, 5), "quote_router": router})
        state.shortfall[(pool.key, direction)] = (max(0.0, -10_000.0 * math.log(scale)), time.time())
    else:
        confirm["quote"] = "unavailable"
    return {"results": results, "confirm": confirm, "dex_price": chain_price, "dex_source": source,
            "fee_bps": fee_bps, "fee_source": fee_source, "impact_model": impact_model, "leg": leg}


async def confirm_solana(state: ScanState, ctx: SampleContext, route: Route, pool: PoolInfo, direction: str,
                         book: OrderBook, taker: float, sizes: tuple[float, ...], tax: TaxInfo,
                         size: float) -> dict | None:
    """Re-price a Solana leg with a Jupiter quote at ``size``.

    Jupiter trades against USDC; the CEX holds USDT, so the stable
    conversion (1 bp) is charged on top.  The quote contains the real fee,
    route and depth, so it sets the leg's scale for every size.
    """
    if state.jup is None:
        return None
    bridge = BRIDGE_BPS["stable"] / 10_000.0
    base_leg = make_leg(pool, pool.price_usd, SCREEN_FLOOR_FEE_BPS["solana"], None, tax,
                        bridge_bps=BRIDGE_BPS["stable"])

    async def ask() -> tuple[float, Quote] | None:
        try:
            if direction == "buy_cex_sell_dex":
                tokens = book.buy_with_quote(size).base_amount * (1.0 - taker) * (1.0 - base_leg.tax_sell)
                amount_in = tokens
                decimals = await state.jup.decimals(pool.token_address)
                if decimals is None:
                    return None
                quote = await jupiter_quote(state.jup, pool.token_address, USDC_MINT, int(tokens * 10 ** decimals))
            else:
                amount_in = size * (1.0 - bridge)
                quote = await jupiter_quote(state.jup, USDC_MINT, pool.token_address, int(amount_in * 1e6))
        except Exception as exc:  # noqa: BLE001
            logger.debug("jupiter failed for %s: %s", route.route_id, exc)
            return None
        if quote is None:
            return None
        scale = calibrate_scale(direction, base_leg, amount_in, quote.out_amount)
        return (scale, quote) if scale is not None else None

    answer = await ctx.once(ctx.scales, (pool.key, direction), ask)
    if answer is None:
        return None
    scale, quote = answer
    leg = replace(base_leg, scale=scale)
    gas = gas_for_route(state, pool, jupiter=True)
    results = mark_extrapolated(evaluate_all(direction, book, taker, leg, gas, sizes), size)
    exec_price = (quote.out_amount / quote.in_amount if direction == "buy_cex_sell_dex"
                  else quote.in_amount / quote.out_amount)
    state.shortfall[(pool.key, direction)] = (max(0.0, -10_000.0 * math.log(scale)), time.time())
    return {"results": results, "dex_price": exec_price, "dex_source": f"jupiter@{int(size)}",
            "fee_bps": 0.0, "fee_source": "inside_jupiter_quote", "impact_model": "cpmm_scaled_to_jupiter",
            "leg": leg, "gas": gas,
            "confirm": {"jupiter_size_usd": size, "jupiter_exec_price": exec_price, "jupiter_scale": round(scale, 5),
                        "jupiter_impact": quote.price_impact, "jupiter_route": list(quote.route_labels),
                        "slot": quote.context_slot}}


def consensus_mids(
    routes: list[Route], tickers: dict[str, dict[str, Ticker]]
) -> tuple[dict[str, list[tuple[str, float]]], dict[str, list[tuple[str, float]]]]:
    """Mids per contract address and per symbol, across every venue.

    By address first (an EVM address is usually the same token on every
    chain it is deployed to); by symbol as a weaker fallback for a venue
    whose contract no other venue lists on the same chain.
    """
    by_token: dict[str, list[tuple[str, float]]] = {}
    by_symbol: dict[str, list[tuple[str, float]]] = {}
    seen: set[tuple[str, str]] = set()
    for route in routes:
        ticker = (tickers.get(route.venue) or {}).get(route.symbol)
        if ticker is None or ticker.mid <= 0 or (route.venue, route.symbol) in seen:
            continue
        seen.add((route.venue, route.symbol))
        by_token.setdefault(route.token_address, []).append((route.venue, ticker.mid))
        by_symbol.setdefault(route.base, []).append((route.venue, ticker.mid))
    return by_token, by_symbol


def consensus_mid(mids: list[tuple[str, float]], venue: str) -> float | None:
    """Median mid of the *other* venues listing the same contract."""
    others = sorted(mid for v, mid in mids if v != venue)
    if not others:
        return None
    middle = len(others) // 2
    return others[middle] if len(others) % 2 else 0.5 * (others[middle - 1] + others[middle])


async def sample_once(state: ScanState, seq: int, handle) -> dict:
    args = state.args
    universe = state.universe
    assert universe is not None
    t0 = time.time()
    names = list(state.venues)
    ticker_results = await asyncio.gather(
        *(state.venues[n].tickers(state.http[n]) for n in names), return_exceptions=True)
    tickers: dict[str, dict[str, Ticker]] = {}
    venue_status: dict[str, str] = {}
    for name, result in zip(names, ticker_results):
        if isinstance(result, BaseException):
            venue_status[name] = f"error {type(result).__name__}: {str(result)[:120]}"
        else:
            tickers[name] = result
            venue_status[name] = f"ok {len(result)}"
    state.last_tickers.update(tickers)

    refreshed = await dex_refresh_pools(state.dex_http, list(universe.pools.values()))
    fresh_pools = {key for key, pool in universe.pools.items()
                   if key in refreshed and refresh_pool(pool, refreshed[key])}
    natives = native_prices(tickers, state.venues)
    for key in fresh_pools:
        reprice_counter(universe.pools[key], natives)
    by_token, by_symbol = consensus_mids(universe.routes, tickers)

    unobserved: list[str] = []
    candidates: list[tuple[Route, str, Ticker, PoolInfo, float]] = []
    mismatched = 0
    now = time.time()
    for route in universe.routes:
        pool = universe.pools[route.pool_key]
        ticker = (tickers.get(route.venue) or {}).get(route.symbol)
        if ticker is None or ticker.mid <= 0 or route.pool_key not in fresh_pools:
            unobserved.append(route.route_id)
            continue
        if price_mismatch(ticker.mid, pool.price_usd) > args.max_mismatch:
            mismatched += 1
            unobserved.append(route.route_id)
            continue
        if ticker.taker_fee is not None:
            taker = ticker.taker_fee
            if args.fee_discount and route.venue in FEE_DISCOUNT:
                taker *= 1.0 - FEE_DISCOUNT[route.venue]
            route.taker_fee = taker
        route.vol_usd = ticker.vol_usd
        for direction in DIRECTIONS:
            gap = raw_gap_bps(direction, ticker.bid, ticker.ask, pool.price_usd)
            candidates.append((route, direction, ticker, pool, gap))

    def threshold(route: Route, direction: str, pool: PoolInfo) -> float:
        remembered = state.shortfall.get((pool.key, direction))
        shortfall = remembered[0] if remembered and now - remembered[1] < QUOTE_MEMORY_S else 0.0
        return (route.taker_fee * 10_000.0 + pool.fee_for_screen() + args.margin_bps
                + tax_for_screen(state.taxes.get((route.chain, route.token_address)), direction) + shortfall)

    first_pass = [c for c in candidates if c[4] > threshold(c[0], c[1], c[3])]
    # Fee tiers of EVM pools that passed at the floor fee: read once, then
    # re-screen at the pool's real (or assumed) fee.
    to_resolve = {c[3].key: c[3] for c in first_pass if c[3].fee_bps is None
                  and not c[3].fee_resolution_tried and c[3].chain in EVM_CHAINS}
    await asyncio.gather(*(resolve_fee(state, p) for p in list(to_resolve.values())[: args.max_fee_reads]))
    screened = [(c[4] - threshold(c[0], c[1], c[3]),) + c for c in first_pass]
    screened = [s for s in screened if s[0] > 0]
    screened.sort(key=lambda c: -c[0])

    # Books: one per market, capped per venue per sample, best margins first.
    wanted: dict[str, list[str]] = {}
    for _, route, _, _, _, _ in screened:
        symbols = wanted.setdefault(route.venue, [])
        if route.symbol not in symbols and len(symbols) < args.max_books_per_venue:
            symbols.append(route.symbol)
    book_jobs = [(v, s) for v, symbols in wanted.items() for s in symbols]
    book_results = await asyncio.gather(
        *(state.venues[v].book(state.http[v], s) for v, s in book_jobs), return_exceptions=True)
    books: dict[tuple[str, str], OrderBook] = {}
    book_errors = 0
    for job, result in zip(book_jobs, book_results):
        if isinstance(result, OrderBook):
            books[job] = result
        else:
            book_errors += 1
            if isinstance(result, BaseException):
                logger.debug("book %s failed: %s", job, result)

    unchecked: list[str] = []
    ctx = SampleContext()
    confirms = ctx.confirms
    sizes = tuple(args.sizes)
    limiter = asyncio.Semaphore(args.confirm_concurrency)

    def floor_best(route: Route, direction: str, pool: PoolInfo, book: OrderBook) -> dict | None:
        """Best result with the fee the screen used: what decides whether a
        route is worth a tax lookup and a confirmation."""
        tax = state.taxes.get((route.chain, route.token_address))
        gas = gas_for_route(state, pool)
        if pool.chain == "solana" and pool.fee_bps is None:
            leg = make_leg(pool, pool.price_usd, SCREEN_FLOOR_FEE_BPS["solana"], None, tax,
                           bridge_bps=BRIDGE_BPS["stable"])
        else:
            leg = make_leg(pool, pool.price_usd, pool.fee_for_eval()[0], None, tax)
        return best_of(evaluate_all(direction, book, route.taker_fee, leg, gas, sizes))[1]

    def confirmable(pool: PoolInfo) -> str | None:
        if pool.chain in EVM_CHAINS and EVM_ADDRESS.match(pool.pair_address) and pool.counter_address:
            return "chain"
        if pool.chain == "solana" and state.jup is not None:
            return "jupiter"
        return None  # a V4 pool id or an unknown chain: structurally unconfirmable

    async def evaluate(route: Route, direction: str, ticker: Ticker, pool: PoolInfo, gap: float,
                       book: OrderBook, looks_open: bool, slot: tuple[str, float] | None) -> dict:
        taker = route.taker_fee
        tax = state.taxes.get((route.chain, route.token_address))
        fee_bps, fee_source = pool.fee_for_eval()
        gas = gas_for_route(state, pool)
        leg = make_leg(pool, pool.price_usd, fee_bps, None, tax)
        results = evaluate_all(direction, book, taker, leg, gas, sizes)
        dex_price, dex_source, confirm = pool.price_usd, "feed", {}
        impact_model = "cpmm_on_half_tvl_approx"

        # Only what looks open is worth a tax lookup and a confirmation.
        tax_key = (route.chain, route.token_address)
        if looks_open and tax is None:
            if tax_key not in ctx.taxes:
                allow = confirms["tax"] < args.max_tax_lookups
                confirms["tax"] += 1 if allow else 0
                ctx.taxes[tax_key] = asyncio.ensure_future(token_tax(state, *tax_key, allow))
            async with limiter:
                tax = await ctx.taxes[tax_key]
            if tax.known and (tax.buy or tax.sell):
                leg = make_leg(pool, pool.price_usd, fee_bps, None, tax)
                results = evaluate_all(direction, book, taker, leg, gas, sizes)
        use_tax = tax if (tax is not None and tax.known) else TaxInfo(0.0, 0.0, "none")
        # A route that looks open but was not confirmed (no slot this
        # sample, the confirmation failed, or a pool that cannot be read at
        # all) is *pending*: neither open nor closed.  One sample of a stale
        # DexScreener price put a $100 POPCAT phantom at the top of the
        # ranking before this rule; V4 pools, unreadable, were booked open on
        # the feed with a 100 bps fee assumed against a real 300 (GOMINING).
        pending = bool(looks_open)
        if looks_open and slot is not None and slot[0] == "chain":
            async with limiter:
                done = await confirm_evm(state, ctx, route, pool, direction, book, taker, sizes, gas, use_tax,
                                         slot[1])
            if done is None:
                confirm = {"chain_read": "failed"}
            else:
                pending = False
                results, confirm, dex_price = done["results"], done["confirm"], done["dex_price"]
                dex_source, fee_bps, fee_source = done["dex_source"], done["fee_bps"], done["fee_source"]
                impact_model = done["impact_model"]
        elif looks_open and slot is not None and slot[0] == "jupiter":
            async with limiter:
                done = await confirm_solana(state, ctx, route, pool, direction, book, taker, sizes, use_tax,
                                            slot[1])
            if done is None:
                confirm = {"jupiter": "failed"}
            else:
                pending = False
                results, confirm, dex_price = done["results"], done["confirm"], done["dex_price"]
                dex_source, fee_bps, fee_source = done["dex_source"], done["fee_bps"], done["fee_source"]
                impact_model, gas = done["impact_model"], done["gas"]

        best_key, best = best_of(results)
        blocked = tax.blocked if tax is not None else ""
        cost_fraction = taker + fee_bps / 10_000.0 + pool.bridge_bps / 10_000.0
        withdraw_fee_usd = (route.withdraw_fee_token * ticker.mid) if route.withdraw_fee_token else None
        pending_reason = ("unconfirmable" if confirmable(pool) is None
                          else "no_slot" if slot is None else "confirm_failed") if pending else ""
        other_mid = consensus_mid(by_token.get(route.token_address, []), route.venue)
        symbol_mid = consensus_mid(by_symbol.get(route.base, []), route.venue)
        return {
            "type": "route", "sample": seq, "ts": round(t0, 3), "universe": universe.version,
            "route_id": route.route_id, "direction": direction, "venue": route.venue,
            "symbol": route.symbol, "base": route.base, "chain": route.chain,
            "token": route.token_address, "identity": route.identity, "identity_note": route.identity_note,
            "transfers": route.transfers,
            "withdraw_fee_usd": round(withdraw_fee_usd, 4) if withdraw_fee_usd is not None else None,
            "vol24h_usd": round(route.vol_usd, 2), "cex_bid": ticker.bid, "cex_ask": ticker.ask,
            "book_bid": book.best_bid, "book_ask": book.best_ask, "book_ts": book.timestamp_ms,
            "taking_levels": taking_levels(book, direction),
            "other_venues_mid": other_mid,
            "cex_vs_other_venues_bps": round((ticker.mid / other_mid - 1.0) * 10_000.0, 1) if other_mid else None,
            "cex_vs_same_symbol_bps": round((ticker.mid / symbol_mid - 1.0) * 10_000.0, 1) if symbol_mid else None,
            "taker_fee_bps": round(taker * 10_000.0, 3), "fee_source": route.fee_source,
            "pool": pool.pair_address, "dex": pool.dex_id, "labels": list(pool.labels),
            "counter": pool.counter_symbol, "counter_usd": pool.counter_usd,
            "counter_usd_source": pool.counter_usd_source, "liquidity_usd": round(pool.liquidity_usd, 0),
            "dex_fee_bps": fee_bps, "dex_fee_source": fee_source, "bridge_bps": pool.bridge_bps,
            "tax_buy": tax.buy if tax else None, "tax_sell": tax.sell if tax else None,
            "tax_source": tax.source if tax else "not_looked_up", "blocked": blocked,
            "gas_usd": round(gas, 5), "gas_source": (state.gas.get(pool.chain) or {}).get("source", "table"),
            "impact_model": impact_model, "dex_price_feed": pool.price_usd, "dex_price": dex_price,
            "dex_price_source": dex_source, "confirm": confirm,
            "raw_gap_bps": round(gap, 2),
            "raw_gap_bps_book": round(raw_gap_bps(direction, book.best_bid, book.best_ask, dex_price), 2),
            "cex_depth_usd_within_gap": round(depth_within_gap(book, direction, dex_price), 2),
            "cex_depth_usd_profitable": round(depth_within_gap(book, direction, dex_price, cost_fraction), 2),
            "sizes": results, "best_size": best_key,
            "best_net_usd": best["net_usd"] if best else None,
            "best_net_bps": best["net_bps"] if best else None,
            "pending_confirm": pending, "pending_reason": pending_reason,
            "open": bool(best is not None and best["net_usd"] > 0 and not blocked and not pending),
        }

    # Confirmation slots go to pools in order of screen margin, one slot per
    # (pool, direction) shared by every venue listing it, quoted at the size
    # the widest-margin route found best.
    plans = []
    slots: dict[tuple[str, str], tuple[str, float]] = {}
    for margin, route, direction, ticker, pool, gap in screened:
        book = books.get((route.venue, route.symbol))
        if book is None:
            unchecked.append(f"{route.route_id}|{direction}")
            continue
        best = floor_best(route, direction, pool, book)
        looks_open = best is not None and best["net_usd"] > 0
        kind = confirmable(pool)
        key = (pool.key, direction)
        if looks_open and kind is not None and key not in slots:
            used = sum(1 for k, _ in slots.values() if k == kind)
            cap = args.max_chain_confirms if kind == "chain" else args.max_jupiter
            if used < cap:
                slots[key] = (kind, float(best["size_usd"]))
                confirms[kind] += 1
        plans.append((route, direction, ticker, pool, gap, book, looks_open, slots.get(key)))
    jobs = [evaluate(*plan) for plan in plans]
    evaluated = await asyncio.gather(*jobs, return_exceptions=True)
    rows: list[dict] = []
    for result in evaluated:
        if isinstance(result, dict):
            rows.append(result)
        else:
            confirms["eval_errors"] += 1
            logger.warning("evaluation failed: %r", result)

    for row in rows:
        handle.write(json.dumps(row, separators=(",", ":")) + "\n")
    open_rows = [r for r in rows if r["open"]]
    summary = {
        "type": "sample", "sample": seq, "ts": round(t0, 3), "universe": universe.version,
        "duration_s": round(time.time() - t0, 2), "routes": len(universe.routes),
        "venues": venue_status, "pools_refreshed": len(fresh_pools), "pools": len(universe.pools),
        "first_pass": len(first_pass), "screened": len(screened), "books": len(books),
        "book_errors": book_errors, "evaluated": len(rows), "open": len(open_rows),
        "tax_lookups": confirms["tax"], "chain_confirms": confirms["chain"], "jupiter_quotes": confirms["jupiter"],
        "mismatched": mismatched, "fee_reads_total": state.fee_resolutions,
        "goplus_ok_total": state.totals["goplus_ok"], "goplus_failures_total": state.totals["goplus_failures"],
        "unobserved": unobserved, "unchecked": unchecked,
    }
    handle.write(json.dumps(summary, separators=(",", ":")) + "\n")
    handle.flush()
    state.totals.update({"samples": 1, "rows": len(rows), "open": len(open_rows),
                         "book_errors": book_errors, "unchecked": len(unchecked)})
    top = sorted(open_rows, key=lambda r: -(r["best_net_usd"] or 0))[:3]
    logger.info(
        "sample %d: %.1fs, %d/%d routes observed, %d first-pass, %d screened, %d books (%d err), "
        "%d evaluated, %d open (%d unchecked); tax %d, chain %d, jupiter %d; top %s",
        seq, summary["duration_s"], len(universe.routes) - len(unobserved), len(universe.routes),
        len(first_pass), len(screened), len(books), book_errors, len(rows), len(open_rows), len(unchecked),
        confirms["tax"], confirms["chain"], confirms["jupiter"],
        ", ".join(f"{r['route_id']}|{r['direction'][:7]} ${r['best_net_usd']:.2f}" for r in top) or "none",
    )
    return summary


def universe_row(universe: Universe, state: ScanState) -> dict:
    return {
        "type": "universe", "version": universe.version, "ts": round(time.time(), 3),
        "venue_errors": universe.venue_errors, "markets": universe.markets_seen,
        "rejections": dict(universe.rejections), "gas": state.gas,
        "args": {k: (list(v) if isinstance(v, (tuple, set)) else v) for k, v in vars(state.args).items()},
        "routes": [
            {**{k: v for k, v in asdict(r).items()},
             "transfers": r.transfers,
             "pool": asdict(universe.pools[r.pool_key])}
            for r in universe.routes
        ],
    }


async def run(args: argparse.Namespace) -> None:
    all_venues = build_venues()
    unknown = [v for v in args.venues if v not in all_venues]
    if unknown:
        raise SystemExit(f"unknown venues: {unknown}; choose from {sorted(all_venues)}")
    venues = {name: all_venues[name] for name in args.venues}
    out_path = Path(args.output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    http = {name: HttpClient(rate_per_second=v.rate, timeout_seconds=25.0, max_retries=2,
                             max_concurrent=6, user_agent="arbsim-scan/1.0")
            for name, v in venues.items()}
    dex_http = HttpClient(rate_per_second=args.dex_rate, timeout_seconds=20.0, max_retries=2,
                          max_concurrent=6, user_agent="arbsim-scan/1.0")
    # GoPlus answers one address per call; its free tier is modest.
    goplus_http = HttpClient(rate_per_second=0.4, timeout_seconds=15.0, max_retries=1,
                             max_concurrent=1, user_agent="arbsim-scan/1.0")
    for client in [*http.values(), dex_http, goplus_http]:
        await client.__aenter__()
    rpc = EvmRpcClient()
    await rpc.__aenter__()
    jup = JupiterClient(rate_per_second=0.5) if "solana" in args.chains and args.max_jupiter > 0 else None
    if jup is not None:
        await jup.__aenter__()
    state = ScanState(args, venues, http, dex_http, goplus_http, rpc, jup, TransferTaxScreen(rpc))
    try:
        state.universe = await build_universe(state)
        state.gas = await read_gas(rpc, list(args.chains), native_prices(state.last_tickers, venues))
        logger.info("gas per swap: %s", {c: g["swap_usd"] for c, g in state.gas.items()})
        with out_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(universe_row(state.universe, state), separators=(",", ":")) + "\n")
            handle.flush()
            deadline = time.time() + args.duration
            next_refresh = time.time() + args.refresh_minutes * 60.0
            seq = 0
            while time.time() < deadline:
                started = time.monotonic()
                if time.time() >= next_refresh:
                    try:
                        state.universe = await build_universe(state)
                        state.gas = await read_gas(rpc, list(args.chains), native_prices(state.last_tickers, venues))
                        # Taxes can be switched on after launch: re-read them too.
                        state.taxes.clear()
                        state.tax_screen.cache.clear()
                        handle.write(json.dumps(universe_row(state.universe, state), separators=(",", ":")) + "\n")
                    except Exception as exc:  # noqa: BLE001 - keep the old universe
                        logger.warning("universe refresh failed, keeping v%d: %s", state.universe.version, exc)
                    next_refresh = time.time() + args.refresh_minutes * 60.0
                seq += 1
                try:
                    await sample_once(state, seq, handle)
                except Exception as exc:  # noqa: BLE001 - one sample, not the run
                    logger.exception("sample %d failed: %s", seq, exc)
                    handle.write(json.dumps({"type": "sample", "sample": seq, "ts": round(time.time(), 3),
                                             "universe": state.universe.version, "error": str(exc)[:300],
                                             "unobserved": [r.route_id for r in state.universe.routes],
                                             "unchecked": []}) + "\n")
                    handle.flush()
                elapsed = time.monotonic() - started
                remaining = deadline - time.time()
                if remaining <= 0:
                    break
                await asyncio.sleep(max(0.0, min(args.interval - elapsed, remaining)))
    finally:
        for client in [*http.values(), dex_http, goplus_http]:
            await client.__aexit__(None, None, None)
        await rpc.__aexit__(None, None, None)
        if jup is not None:
            await jup.__aexit__(None, None, None)
    logger.info("done: %s; wrote %s", dict(state.totals), out_path)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--duration", type=float, default=600.0, help="seconds to run")
    parser.add_argument("--interval", type=float, default=60.0, help="seconds between samples")
    parser.add_argument("--output", default="out/venues_scan.jsonl")
    parser.add_argument("--venues", default="kucoin,mexc,gate,bitget,htx,bingx,bybit,okx")
    parser.add_argument("--chains", default=",".join(SUPPORTED_CHAINS))
    parser.add_argument("--min-volume", type=float, default=20_000.0, help="24h quote volume floor, USD")
    parser.add_argument("--min-liquidity", type=float, default=50_000.0, help="pool liquidity floor, USD")
    parser.add_argument("--sizes", default="100,300,1000")
    parser.add_argument("--margin-bps", type=float, default=10.0, help="screen margin over fees")
    parser.add_argument("--max-mismatch", type=float, default=0.35, help="reject if DEX/CEX differ more")
    parser.add_argument("--infer-tolerance", type=float, default=0.05)
    parser.add_argument("--max-books-per-venue", type=int, default=60)
    parser.add_argument("--max-chain-confirms", type=int, default=60)
    parser.add_argument("--confirm-concurrency", type=int, default=8,
                        help="tax lookups and chain/Jupiter confirmations in flight")
    parser.add_argument("--max-tax-lookups", type=int, default=12, help="GoPlus lookups per sample (0.4/s)")
    parser.add_argument("--max-fee-reads", type=int, default=40, help="pool fee tiers read per sample")
    parser.add_argument("--max-jupiter", type=int, default=8, help="Jupiter quotes per sample (0.5/s keyless)")
    parser.add_argument("--deep-pool-lookups", type=int, default=120)
    parser.add_argument("--dex-rate", type=float, default=4.0, help="DexScreener requests per second")
    parser.add_argument("--refresh-minutes", type=float, default=30.0, help="re-read listings and transfer status")
    parser.add_argument("--require-known-transfers", action="store_true",
                        help="drop routes whose venue does not publish transfer status")
    parser.add_argument("--fee-discount", action="store_true", help="apply platform-token fee discounts")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)
    args.venues = [v.strip().lower() for v in args.venues.split(",") if v.strip()]
    args.chains = tuple(c.strip().lower() for c in args.chains.split(",") if c.strip())
    args.sizes = tuple(float(s) for s in args.sizes.split(",") if s.strip())
    return args


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    logging.basicConfig(level=getattr(logging, args.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("arbsim.exchanges.http",):
        logging.getLogger(noisy).setLevel(logging.ERROR)
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
