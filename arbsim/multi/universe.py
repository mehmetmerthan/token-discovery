"""Step 1: the route universe -- every KuCoin token with a BSC pool.

A route is one KuCoin market and one pool holding the same contract.  Each
is built from what the venues and the chain say, never from a table:

* **identity by contract**: KuCoin's own BEP20 contract for the currency,
  the pool's ``token0``/``token1`` read on chain; a pool that does not hold
  exactly that contract and the quote token is a contract mismatch;
* **the pool's fee** from the pool (``fee()`` on a V3 pool; a V2 pair's fee
  is its venue's, 25 bps on PancakeSwap), its family probed, its factory read
  and compared with the factory of the router the trader would send through;
* **transfer tax** probed on chain (``arbsim.discovery.tax``);
* **transfer status, withdrawal fee and minimum, confirmations** from
  KuCoin's currency record for the BEP20 chain, read again every few minutes
  (KuCoin suspended COQ's transfers in the middle of a run);
* **fee class** from KuCoin's ticker (``takerFeeRate x takerCoefficient``);
* **perp**: whether KuCoin Futures or Binance lists a perpetual on the token.

Which routes the trader can carry is decided here too and said in words:
version 1 hedges a USDT-quoted PancakeSwap pool with one IOC on KuCoin.  A
WBNB-quoted pool (triangular: a second hedge in BNB-USDT) or a USDC one is
kept on the list as *not tradable yet*, so the list shows what supporting it
would add.  A route that can never be closed -- transfers shut, a tax, a pool
that does not hold the contract -- is kept too, marked off the list with the
reason, because a reason that goes away (transfers reopen) puts it back.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field

from ..config import STABLE_SYMBOLS
from ..core.models import DexPool, Route, Strategy
from ..core.amm import AmmModel
from ..discovery.pools import orient_to_token
from ..discovery.tax import TransferTaxScreen
from ..exchanges.evm_rpc import SELECTOR_FACTORY, RpcError, decode_address
from ..exchanges.kucoin import fees_from_ticker
from ..live.dex_quote import ROUTERS
from ..live.evm_trade import V3_SWAP_ROUTERS
from ..live.kucoin_trade import SymbolRules
from .multicall import Call, multicall

logger = logging.getLogger(__name__)

CHAIN = "bsc"
KUCOIN_CHAIN_IDS = ("bsc", "bep20")
"""KuCoin's ``chainId`` for BNB Smart Chain (``BEP20`` is its ``chainName``)."""

USDT_BSC = "0x55d398326f99059ff775485246999027b3197955"
"""BSC-USD, the USDT KuCoin credits on BEP20 and the trader holds."""
WBNB_BSC = "0xbb4cdb9cbd36b01bd1cbaebf2de08d9173bc095c"
PANCAKE_V2_FACTORY = "0xca143ce32fe78f1f7019d7d551a6402fc5350c73"
PANCAKE_V3_FACTORY = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"
"""Written down to check the routers' own answers against, not used in their
place: the factory a route needs is read from the router (``factory()``)."""

PANCAKE_V2_FEE_BPS = 25.0
"""PancakeSwap V2 pairs charge 0.25%; a V2 pair has no ``fee()`` to read."""

KUCOIN_FUTURES_CONTRACTS = "https://api-futures.kucoin.com/api/v1/contracts/active"
BINANCE_FUTURES_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"
KUCOIN_SYMBOLS_V2 = "https://api.kucoin.com/api/v2/symbols"
KUCOIN_CURRENCIES = "https://api.kucoin.com/api/v3/currencies"
KUCOIN_TICKERS = "https://api.kucoin.com/api/v1/market/allTickers"

FUTURES_ALIASES = {"XBT": "BTC"}
"""KuCoin Futures names bitcoin XBT."""

TAX_RETRIES = 2
TAX_RETRY_DELAY_S = 3.0

GOPLUS_BSC = "https://api.gopluslabs.io/api/v1/token_security/56"
GOPLUS_GAP_S = 2.5
"""The free endpoint answers one address a call and rate-limits: one call
every 2.5 s, a 90 s pause when it refuses."""
GOPLUS_COOLDOWN_S = 90.0
GOPLUS_MAX_AGE_S = 7 * 86_400.0

MAX_PRICE_DIVERGENCE = 0.35
"""The engine's filter (``FilterConfig.max_price_divergence``): a genuine gap
is a few percent; a pool 35% from the market holds a different asset, or one
of the two is stale.  MEXC publishes contracts without a chain, and on
2026-10-02 its ESPORTS, BENQI and ZKJ matched BSC pools 50-95% away."""
TRADED_ELSEWHERE: frozenset[tuple[str, str]] = frozenset({("uniswap", "v3")})
"""DEX families besides PancakeSwap the trader swaps through on BSC: Uniswap
V3, by SwapRouter02 (verified on chain 2026-10-02, ``arbsim.live.evm_trade``)."""

BRIDGES = {"kucoin": "BNB-USDT", "mexc": "BNBUSDT", "gate": "BNB_USDT"}
"""Each venue's BNB market: the second hedge of a WBNB-quoted pool."""
WATCHED_BRIDGES = {venue: symbol for venue, symbol in BRIDGES.items() if venue != "kucoin"}
WATCHED_DISCOUNT = {"mexc": 0.20, "gate": 0.0}
"""The platform-token discount the audit applied: MEXC 20% with MX held, Gate none."""
WATCHED_RULES = {"baseIncrement": "0.00000001", "quoteIncrement": "0.00000001",
                 "priceIncrement": "0.000000000001", "baseMinSize": "0", "quoteMinSize": "0", "minFunds": "0",
                 "enableTrading": True}
"""A watched market's order rules are not read: nothing is ever placed on it."""
DEXSCREENER_TOKENS = "https://api.dexscreener.com/tokens/v1/bsc/"
"""Up to 30 contracts a request; answers with each token's leading pair, which
is enough to know whether a contract has a pool on BSC at all."""


@dataclass
class UniverseSettings:
    min_pool_tvl_usd: float = 10_000.0
    """Pools below this are dust: a $10 swap moves them by tens of bps."""
    max_pools_per_token: int = 3
    """The deepest pools of each token per quote kind (USDT, WBNB, other)."""
    tax_recheck_s: float = 86_400.0
    """How long a token's tax probe stands before it is probed again."""


@dataclass
class ChainFacts:
    """What the chain said about one pool, kept between refreshes."""

    token0: str
    token1: str
    decimals0: int
    decimals1: int
    kind: str
    fee_bps: float | None
    factory: str


# -- KuCoin's records ---------------------------------------------------------------


def bep20_chain(currency_row: dict) -> dict | None:
    """The BEP20 entry of a KuCoin ``/api/v3/currencies`` record, or None."""
    for chain in currency_row.get("chains") or []:
        if str(chain.get("chainId") or "").lower() in KUCOIN_CHAIN_IDS:
            return chain
    return None


def _num(value: object) -> float:
    try:
        return float(value) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0


def _fee(value: object) -> float | None:
    """A fee as KuCoin states it; None when it states none (unknown is not free)."""
    if value in (None, ""):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def transfer_facts(chain_row: dict | None) -> dict:
    """KuCoin's BEP20 facts for a currency: status, withdrawal fee and minimum,
    confirmations.  Empty when KuCoin does not move the currency on BSC."""
    if not chain_row:
        return {}
    return {
        "contract": str(chain_row.get("contractAddress") or "").strip().lower(),
        "withdraw_enabled": bool(chain_row.get("isWithdrawEnabled")),
        "deposit_enabled": bool(chain_row.get("isDepositEnabled")),
        "withdraw_fee": _fee(chain_row.get("withdrawalMinFee") if chain_row.get("withdrawalMinFee") not in (None, "")
                             else chain_row.get("withdrawMinFee")),
        "withdraw_fee_rate": _num(chain_row.get("withdrawFeeRate")),
        "withdraw_min": _num(chain_row.get("withdrawalMinSize") or chain_row.get("withdrawMinSize")),
        "deposit_min": _num(chain_row.get("depositMinSize")),
        "confirms": int(_num(chain_row.get("confirms"))),
        "withdraw_precision": int(_num(chain_row.get("withdrawPrecision"))),
    }


def market_facts(ticker: dict | None) -> dict:
    """What KuCoin's ticker says about a market: its fee class, turnover, touch."""
    ticker = ticker or {}
    fees = fees_from_ticker(ticker)
    bid, ask = _num(ticker.get("buy")), _num(ticker.get("sell"))
    mid = 0.5 * (bid + ask) if bid > 0 and ask > 0 else _num(ticker.get("last"))
    return {
        "cex_taker_fee": fees[1] if fees else None,
        "cex_maker_fee": fees[0] if fees else None,
        "cex_volume_24h_usd": _num(ticker.get("volValue")),
        "cex_mid": mid,
        "cex_spread_bps": (ask - bid) / mid * 1e4 if bid > 0 and ask > 0 and mid > 0 else None,
    }


def perp_bases(kucoin_futures: dict | None, binance_info: dict | None) -> set[str]:
    """Tokens with a perpetual future open on KuCoin Futures or Binance."""
    bases: set[str] = set()
    for row in (kucoin_futures or {}).get("data") or []:
        if str(row.get("status") or "").lower() == "open":
            base = str(row.get("baseCurrency") or "").upper()
            bases.add(FUTURES_ALIASES.get(base, base))
    for row in (binance_info or {}).get("symbols") or []:
        if row.get("contractType") == "PERPETUAL" and row.get("status") == "TRADING":
            bases.add(str(row.get("baseAsset") or "").upper())
    bases.discard("")
    return bases


# -- one route ----------------------------------------------------------------------


def route_id(venue: str, symbol: str, chain: str, pool: str) -> str:
    return f"{venue}:{symbol.upper()}:{chain.lower()}:{pool.lower()}"


def quote_kind(quote_address: str, quote_symbol: str) -> str:
    """``usdt``, ``wbnb``, ``stable`` (another dollar coin) or ``other``.

    USDT and WBNB are recognised by address: a pool quoted in a token that
    merely calls itself USDT is not a dollar pool."""
    address = (quote_address or "").lower()
    if address == USDT_BSC:
        return "usdt"
    if address == WBNB_BSC:
        return "wbnb"
    if (quote_symbol or "").upper() in STABLE_SYMBOLS:
        return "stable"
    return "other"


def chain_problem(facts: ChainFacts | None, base_address: str, quote_address: str) -> str:
    """Why the chain's own record of the pool does not match the route, or ""."""
    if facts is None:
        return "pool unreadable: it answers neither getReserves nor slot0"
    held = {facts.token0.lower(), facts.token1.lower()}
    if held != {base_address.lower(), quote_address.lower()}:
        return (f"contract mismatch: the pool holds {facts.token0} and {facts.token1}, "
                f"not {base_address} and {quote_address}")
    return ""


def router_key(dex: str, kind: str) -> str:
    """``router_factories``' key: PancakeSwap's routers by family ("v2",
    "v3"), any other DEX's as "dex:family"."""
    dex = str(dex or "").lower()
    return kind if dex == "pancakeswap" else f"{dex}:{kind}"


def tradable_reason(spec: dict, router_factories: dict[str, str]) -> str:
    """Why version 1's trader cannot carry this route, or "" when it can.

    The trader hedges one IOC on KuCoin against a USDT-quoted PancakeSwap or
    Uniswap V3 pool, swapping through a router whose own ``factory()`` names
    the pool's factory (``EvmTrader.verified_router`` refuses anything else
    at send time)."""
    if spec.get("venue") != "kucoin":
        return f"{str(spec.get('venue')).upper()} is watched, not traded, in version 1"
    if spec.get("strategy") == Strategy.TRIANGULAR.value:
        return "triangular (WBNB pool): the hedge needs a second order in BNB-USDT, not built yet"
    if spec.get("quote_kind") != "usdt":
        if str(spec.get("quote_symbol") or "").upper() == "USDT":
            return (f"the pool's quote token calls itself USDT but is {spec.get('quote_address')}, "
                    f"not BSC-USD ({USDT_BSC})")
        return f"the pool is quoted in {spec.get('quote_symbol')}; the trader holds USDT"
    kind = spec.get("kind")
    if kind not in ("v2", "v3"):
        return f"pool family {kind or 'unknown'} has no swap path in the trader"
    dex = str(spec.get("dex") or "").lower()
    if dex != "pancakeswap" and (dex, kind) not in TRADED_ELSEWHERE:
        return f"{spec.get('dex')} {kind} pools on BSC have no verified router in the trader"
    wanted = router_factories.get(router_key(dex, kind), "")
    if not wanted:
        return f"the {spec.get('dex')} {kind} router's factory could not be read"
    if str(spec.get("pool_factory") or "").lower() != wanted.lower():
        return (f"the pool was made by factory {spec.get('pool_factory') or 'unknown'}, "
                f"not the {spec.get('dex')} {kind} router's {wanted}")
    return ""


def offlist_reasons(spec: dict) -> list[str]:
    """Why a route can never be closed as things stand; empty when it can.

    Facts about the route itself.  The ones that need watching first --
    no size inside 25 bps, a gap that never closes, a withdrawal fee above
    three days of profit -- are the score's (``arbsim.multi.score``)."""
    reasons = []
    if spec.get("market_enabled") is False:
        reasons.append("the KuCoin market is closed to trading")
    if spec.get("chain_problem"):
        reasons.append(spec["chain_problem"])
    # a venue that does not publish its transfer status (MEXC) leaves it
    # None: unknown, which the list says, not closed
    shut = [name for name, key in (("deposits", "deposit_enabled"), ("withdrawals", "withdraw_enabled"))
            if spec.get(key) is False]
    if shut:
        venue = "KuCoin" if spec.get("venue", "kucoin") == "kucoin" else str(spec["venue"]).upper()
        reasons.append(f"{venue} {' and '.join(shut)} closed on BEP20")
    tax = spec.get("tax")
    if tax is None:
        reasons.append("transfer tax unverified: the token could not be probed")
    elif tax:
        reasons.append(f"transfer tax: {tax}")
    simulated = spec.get("tax_sim")
    if simulated:
        if simulated.get("blocked"):
            reasons.append(f"GoPlus: {simulated['blocked']}")
        elif (simulated.get("buy") or 0.0) > 0 or (simulated.get("sell") or 0.0) > 0:
            reasons.append(f"transfer tax {simulated.get('buy') or 0.0:.2%} buying, {simulated.get('sell') or 0.0:.2%} "
                           "selling (GoPlus simulates a buy and a sell)")
    divergence = spec.get("price_divergence")
    if divergence is not None and divergence > MAX_PRICE_DIVERGENCE:
        reasons.append(f"the pool's price is {divergence:.0%} from the market's: not one asset at two prices "
                       "(a different token under the ticker, or a stale market)")
    return reasons


def goplus_tax(payload: object, address: str) -> dict | None:
    """A GoPlus ``token_security`` answer as ``{"buy", "sell", "blocked"}``,
    or None when it is not an answer.

    GoPlus signals its rate limit as HTTP 200 with ``code`` 4029 and no
    result; read naively that is a clean token (it hid LUCIC's 4.5% tax from
    the venue scan once), so anything but ``code == 1`` with a record is no
    answer (``scripts/scan_venues.py``: ``goplus_record``)."""
    if not isinstance(payload, dict) or payload.get("code") != 1:
        return None
    result = payload.get("result") or {}
    record = result.get(address) or result.get(address.lower())
    if not isinstance(record, dict) or not record:
        return None

    def fraction(key: str) -> float | None:
        value = record.get(key)
        if value in (None, ""):
            return None
        try:
            return min(1.0, max(0.0, float(value)))
        except (TypeError, ValueError):
            return None

    blocked = [flag for flag in ("is_honeypot", "cannot_sell_all", "cannot_buy") if str(record.get(flag)) == "1"]
    return {"buy": fraction("buy_tax"), "sell": fraction("sell_tax"),
            "blocked": ",".join(b.replace("is_", "") for b in blocked)}


def price_divergence(pool_price_usd: float | None, cex_mid: float | None) -> float | None:
    """How far the pool's dollar price sits from the market's mid, as a fraction."""
    if not pool_price_usd or not cex_mid or pool_price_usd <= 0 or cex_mid <= 0:
        return None
    return abs(pool_price_usd / cex_mid - 1.0)


def build_spec(
    *,
    symbol: str,
    base: str,
    market: dict,
    transfers: dict,
    pool: DexPool,
    facts: ChainFacts | None,
    tax: dict | None,
    perp: bool,
    router_factories: dict[str, str],
    rules: SymbolRules | None,
    now: float,
    first_seen: float | None = None,
    tax_checked_at: float | None = None,
    venue: str = "kucoin",
    extra: dict | None = None,
) -> dict:
    """One route's specification, as the store keeps it.  ``extra`` sets what
    a watched venue states its own way (its rules, its fee, its transfers)."""
    kind_of_quote = quote_kind(pool.quote_address, pool.quote_symbol)
    strategy = Strategy.TRIANGULAR.value if kind_of_quote == "wbnb" else Strategy.TWO_POINT.value
    base_address = pool.base_address.lower()
    quote_address = pool.quote_address.lower()
    if facts is not None:
        ordered = facts.token0.lower() == base_address
        base_decimals = facts.decimals0 if ordered else facts.decimals1
        quote_decimals = facts.decimals1 if ordered else facts.decimals0
    else:
        base_decimals = quote_decimals = None
    fee_bps = None
    if facts is not None:
        fee_bps = facts.fee_bps if facts.kind == "v3" else (
            PANCAKE_V2_FEE_BPS if str(pool.dex_id).lower() == "pancakeswap" else None)
    spec = {
        "route_id": route_id(venue, symbol, CHAIN, pool.pair_address),
        "venue": venue,
        "symbol": symbol.upper(),
        "base": base.upper(),
        "chain": CHAIN,
        "dex": pool.dex_id,
        "labels": list(pool.labels),
        "pool": pool.pair_address.lower(),
        "kind": facts.kind if facts else "",
        "pool_factory": facts.factory.lower() if facts and facts.factory else "",
        "fee_bps": fee_bps,
        "fee_source": "chain" if facts is not None and facts.kind == "v3" else "venue",
        "base_address": base_address,
        "quote_address": quote_address,
        "quote_symbol": pool.quote_symbol,
        "quote_kind": kind_of_quote,
        "strategy": strategy,
        "bridge_symbol": "BNB-USDT" if strategy == Strategy.TRIANGULAR.value else "",
        "base_decimals": base_decimals,
        "quote_decimals": quote_decimals,
        "tvl_usd": round(pool.liquidity_usd, 2),
        "pool_volume_24h_usd": round(pool.volume_24h_usd, 2),
        "pool_age_days": round(pool.age_days, 1),
        "pool_price_usd": pool.price_usd,
        "pool_price_native": pool.price_native,
        "created_at_ms": pool.created_at_ms,
        "chain_problem": chain_problem(facts, base_address, quote_address),
        "tax": tax,
        "tax_checked_at": tax_checked_at,
        "perp": bool(perp),
        "market_enabled": bool(rules.enable_trading) if rules is not None else None,
        "rules": _rules_dict(rules),
        **market,
        **{k: v for k, v in transfers.items() if k != "contract"},
        "first_seen": first_seen if first_seen is not None else now,
        "updated_at": now,
    }
    spec.update(extra or {})
    if spec["strategy"] == Strategy.TRIANGULAR.value and venue != "kucoin":
        spec["bridge_symbol"] = WATCHED_BRIDGES.get(venue, "")
    spec["price_divergence"] = price_divergence(pool.price_usd, spec.get("cex_mid"))
    spec["tradable_reason"] = tradable_reason(spec, router_factories)
    spec["tradable"] = not spec["tradable_reason"]
    spec["offlist"] = offlist_reasons(spec)
    return spec


def _rules_dict(rules: SymbolRules | None) -> dict | None:
    if rules is None:
        return None
    return {
        "symbol": rules.symbol, "baseCurrency": rules.base_currency, "quoteCurrency": rules.quote_currency,
        "baseIncrement": str(rules.base_increment), "quoteIncrement": str(rules.quote_increment),
        "priceIncrement": str(rules.price_increment), "baseMinSize": str(rules.base_min_size),
        "quoteMinSize": str(rules.quote_min_size), "minFunds": str(rules.min_funds),
        "baseMaxSize": None if rules.base_max_size is None else str(rules.base_max_size),
        "enableTrading": rules.enable_trading,
        "priceLimitRate": None if rules.price_limit_rate is None else str(rules.price_limit_rate),
    }


def rules_from_spec(spec: dict) -> SymbolRules | None:
    """The market's order rules as the universe last read them."""
    raw = spec.get("rules")
    if not raw:
        return None
    return SymbolRules.from_api(dict(raw), fetched_at=float(spec.get("updated_at") or 0.0))


def refresh_status(spec: dict, ticker: dict | None, currency_row: dict | None, rules: SymbolRules | None,
                   router_factories: dict[str, str], now: float) -> dict:
    """The route with what changes while it runs read again: transfer status
    and withdrawal fee, fee class and turnover, the market's rules.  Off-list
    and tradable reasons are worked out again from them."""
    updated = dict(spec)
    if ticker is not None:
        updated.update(market_facts(ticker))
        updated["price_divergence"] = price_divergence(updated.get("pool_price_usd"), updated.get("cex_mid"))
    chain_row = bep20_chain(currency_row) if currency_row else None
    facts = transfer_facts(chain_row)
    if facts:
        updated.update({k: v for k, v in facts.items() if k != "contract"})
        if facts["contract"] and facts["contract"] != updated.get("base_address"):
            updated["chain_problem"] = (f"contract mismatch: KuCoin now credits {facts['contract']} "
                                        f"on BEP20, not {updated.get('base_address')}")
    elif currency_row is not None:
        updated.update({"deposit_enabled": False, "withdraw_enabled": False})
    if rules is not None:
        updated["rules"] = _rules_dict(rules)
        updated["market_enabled"] = bool(rules.enable_trading)
    updated["tradable_reason"] = tradable_reason(updated, router_factories)
    updated["tradable"] = not updated["tradable_reason"]
    updated["offlist"] = offlist_reasons(updated)
    updated["updated_at"] = now
    return updated


def assign_groups(specs: list[dict]) -> None:
    """Routes on the same KuCoin book or the same pool compete for the same
    liquidity: each gets ``group``, the same for every route it shares one
    with (connected through books and pools, as a union-find)."""
    parent: dict[str, str] = {}

    def find(x: str) -> str:
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: str, b: str) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[max(ra, rb)] = min(ra, rb)

    for spec in specs:
        # The bridge book (BNB-USDT) every triangular route shares is deep
        # enough not to tie them together, so it is left out.
        union(f"book:{spec['venue']}:{spec['symbol']}", f"pool:{spec['chain']}:{spec['pool']}")
    for spec in specs:
        spec["group"] = find(f"book:{spec['venue']}:{spec['symbol']}")


def select_pools(pools: list[DexPool], settings: UniverseSettings) -> list[DexPool]:
    """The pools worth watching for one token: above the TVL floor, the
    deepest few of each quote kind (USDT, WBNB, another stable)."""
    kept: list[DexPool] = []
    by_kind: dict[str, list[DexPool]] = {}
    for pool in pools:
        kind = quote_kind(pool.quote_address, pool.quote_symbol)
        if kind == "other" or pool.liquidity_usd < settings.min_pool_tvl_usd:
            continue
        by_kind.setdefault(kind, []).append(pool)
    for kind, group in by_kind.items():
        group.sort(key=lambda p: p.liquidity_usd, reverse=True)
        kept.extend(group[: settings.max_pools_per_token])
    return kept


# -- the decision's view of a route ---------------------------------------------------


def decision_route(spec: dict, price_native: float, bridge_usd: float, gas_usd: float,
                   bridge_fees: tuple[float, float] | None = None) -> Route:
    """The ``Route`` the live decision (``arbsim.live.once``) reads: the pool
    priced at ``price_native`` (quote per base), its depth synthesised from
    TVL for a V3 pool exactly as ``DexPool.repriced`` does, the market's fee
    class (and the bridge market's, ``(maker, taker)``), the chain's gas."""
    price_usd = price_native * (bridge_usd if spec.get("strategy") == Strategy.TRIANGULAR.value else 1.0)
    tvl = float(spec.get("tvl_usd") or 0.0)
    half = tvl / 2.0 if tvl > 0 else 0.0
    reserve_base = half / price_usd if price_usd > 0 else 0.0
    reserve_quote = reserve_base * price_native
    fee_bps = spec.get("fee_bps")
    pool = DexPool(
        pair_address=spec["pool"],
        chain_id=spec["chain"],
        dex_id=spec.get("dex") or "",
        labels=tuple(spec.get("labels") or ()),
        base_symbol=spec["base"],
        base_address=spec["base_address"],
        quote_symbol=spec.get("quote_symbol") or "",
        quote_address=spec["quote_address"],
        price_native=price_native,
        price_usd=price_usd,
        reserve_base=reserve_base,
        reserve_quote=reserve_quote,
        liquidity_usd=tvl,
        volume_24h_usd=float(spec.get("pool_volume_24h_usd") or 0.0),
        txns_24h=0,
        created_at_ms=int(spec.get("created_at_ms") or 0),
        fee=(float(fee_bps) / 10_000.0) if fee_bps is not None else 0.003,
        amm_model=AmmModel.CONCENTRATED if spec.get("kind") == "v3" else AmmModel.CPMM,
        reserve_source="chain_synthetic" if spec.get("kind") == "v3" else "chain",
        fee_source="declared" if fee_bps is not None else "table",
    )
    route = Route(
        token_symbol=spec["base"],
        strategy=Strategy(spec.get("strategy") or Strategy.TWO_POINT.value),
        pool=pool,
        cex_symbol=spec["symbol"],
        bridge_symbol=spec.get("bridge_symbol") or "",
        gas_usd=gas_usd,
        cex_volume_24h_usd=float(spec.get("cex_volume_24h_usd") or 0.0),
    )
    taker = spec.get("cex_taker_fee")
    maker = spec.get("cex_maker_fee")
    route.adopt_cex_fees((float(maker), float(taker)) if taker and maker else None,
                         bridge_fees if route.bridge_symbol else None)
    return route


# -- the builder ------------------------------------------------------------------------


@dataclass
class UniverseResult:
    specs: list[dict]
    funnel: dict
    router_factories: dict[str, str]
    perps: set[str] = field(default_factory=set)
    elapsed_s: float = 0.0


class UniverseBuilder:
    """Builds and refreshes the KuCoin + BSC universe.

    ``http`` is an ``HttpClient`` (KuCoin, futures listings), ``dexscreener``
    a ``DexScreenerClient``, ``rpc`` an ``EvmRpcClient``.  Chain facts and tax
    probes are remembered per pool and token, so a refresh reads only what
    can change.
    """

    def __init__(self, http, dexscreener, rpc, settings: UniverseSettings | None = None) -> None:
        self.http, self.dexscreener, self.rpc = http, dexscreener, rpc
        self.settings = settings or UniverseSettings()
        self.chain_facts: dict[str, ChainFacts | None] = {}
        self.taxes: dict[str, tuple[dict | None, float]] = {}
        self.router_factories: dict[str, str] = {}
        self.tax_screen = TransferTaxScreen(rpc)
        self.goplus: dict[str, dict] = {}
        """contract -> GoPlus's simulated taxes and when they were read."""

    def apply_goplus(self, specs: list[dict]) -> None:
        """Each route's simulated tax, as far as GoPlus has answered: a tax or
        a honeypot takes it off the list; no answer yet leaves the getter
        probe's word, marked ``tax_verified`` False."""
        for spec in specs:
            record = self.goplus.get(str(spec.get("base_address") or "").lower())
            spec["tax_sim"] = ({k: record.get(k) for k in ("buy", "sell", "blocked")}
                               if record is not None else None)
            spec["tax_verified"] = record is not None
            spec["offlist"] = offlist_reasons(spec)

    async def fill_goplus(self, addresses: list[str], on_answer=None, stop: asyncio.Event | None = None) -> int:
        """Ask GoPlus about every contract not answered within a week, one a
        call at its rate; ``on_answer()`` after each answer.  Returns how many
        it answered."""
        answered = 0
        now = time.time()
        for address in addresses:
            if stop is not None and stop.is_set():
                break
            known = self.goplus.get(address)
            if known is not None and now - float(known.get("t") or 0.0) < GOPLUS_MAX_AGE_S:
                continue
            await asyncio.sleep(GOPLUS_GAP_S)
            try:
                payload = await self.http.get_json(GOPLUS_BSC, params={"contract_addresses": address})
            except Exception as exc:  # noqa: BLE001 - asked again next time
                logger.debug("GoPlus failed for %s: %s", address, exc)
                continue
            record = goplus_tax(payload, address)
            if record is None:
                if isinstance(payload, dict) and payload.get("code") == 4029:
                    await asyncio.sleep(GOPLUS_COOLDOWN_S)
                continue
            self.goplus[address] = {**record, "t": time.time()}
            answered += 1
            if on_answer is not None:
                on_answer()
        return answered

    async def kucoin_reference(self) -> tuple[dict, dict, dict]:
        """(rules by symbol, tickers by symbol, currency records by currency)."""
        symbols, tickers, currencies = await asyncio.gather(
            self.http.get_json(KUCOIN_SYMBOLS_V2),
            self.http.get_json(KUCOIN_TICKERS),
            self.http.get_json(KUCOIN_CURRENCIES),
        )
        rules: dict[str, SymbolRules] = {}
        for row in symbols.get("data") or []:
            try:
                parsed = SymbolRules.from_api(row)
            except ValueError:
                continue
            rules[parsed.symbol] = parsed
        ticks = {row["symbol"]: row for row in ((tickers.get("data") or {}).get("ticker") or [])}
        records = {str(row.get("currency") or "").upper(): row for row in currencies.get("data") or []}
        return rules, ticks, records

    async def perps(self) -> set[str]:
        """Best effort: an unreachable listing leaves the column as it was."""
        kucoin = binance = None
        try:
            kucoin = await self.http.get_json(KUCOIN_FUTURES_CONTRACTS)
        except Exception as exc:  # noqa: BLE001 - a missing column, not a missing universe
            logger.warning("KuCoin Futures listing unread: %s", exc)
        try:
            binance = await self.http.get_json(BINANCE_FUTURES_INFO)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Binance futures listing unread: %s", exc)
        return perp_bases(kucoin, binance)

    async def read_router_factories(self) -> dict[str, str]:
        """``factory()`` of the routers the trader swaps through, read on chain."""
        routers = {"v2": ROUTERS.get((CHAIN, "pancakeswap")), "v3": V3_SWAP_ROUTERS.get((CHAIN, "pancakeswap"))}
        for dex, kind in TRADED_ELSEWHERE:
            routers[router_key(dex, kind)] = V3_SWAP_ROUTERS.get((CHAIN, dex))
        out: dict[str, str] = {}
        for kind, router in routers.items():
            if not router:
                continue
            try:
                out[kind] = decode_address(await self.rpc.call(CHAIN, router, SELECTOR_FACTORY)).lower()
            except (RpcError, ValueError) as exc:
                logger.warning("router %s factory unread: %s", router, exc)
        self.router_factories = out
        return out

    async def read_chain_facts(self, pools: list[str]) -> None:
        """Identity, decimals, fee and factory of every pool not yet known."""
        unknown = [p for p in pools if p not in self.chain_facts]
        if not unknown:
            return
        limiter = asyncio.Semaphore(8)

        async def one(address: str) -> None:
            async with limiter:
                try:
                    identity = await self.rpc.identity(CHAIN, address)
                except Exception as exc:  # noqa: BLE001 - one pool, not the universe
                    logger.debug("identity of %s failed: %s", address, exc)
                    identity = None
            if identity is None:
                self.chain_facts[address] = None
                return
            self.chain_facts[address] = ChainFacts(
                token0=identity.token0.lower(), token1=identity.token1.lower(),
                decimals0=identity.decimals0, decimals1=identity.decimals1,
                kind=identity.kind, fee_bps=identity.fee_bps, factory="",
            )

        await asyncio.gather(*(one(address) for address in unknown))
        known = [p for p in unknown if self.chain_facts.get(p) is not None]
        for start in range(0, len(known), 200):
            chunk = known[start:start + 200]
            try:
                _, answers = await multicall(self.rpc, CHAIN, [Call(p, SELECTOR_FACTORY) for p in chunk])
            except (RpcError, ValueError) as exc:
                logger.warning("pool factories unread: %s", exc)
                continue
            for address, (ok, data) in zip(chunk, answers):
                if ok and len(data) >= 66:
                    self.chain_facts[address].factory = decode_address(data).lower()

    async def read_taxes(self, tokens: list[str], now: float) -> None:
        """Probe each token for a transfer tax, at most once a day.

        A token that could not be reached is asked again, twice, after a
        pause: a public endpoint throttling the burst is not an answer, and
        on the first build it made a fifth of the tokens "unverifiable"
        that a calm second read found clean (the engine's own screen
        retries the same way, ``TransferTaxScreen.screen``)."""
        stale = [t for t in tokens if t not in self.taxes or self.taxes[t][0] is None
                 or now - self.taxes[t][1] > self.settings.tax_recheck_s]
        if not stale:
            return
        limiter = asyncio.Semaphore(4)

        async def one(address: str) -> None:
            async with limiter:
                self.tax_screen.cache.pop((CHAIN, address.lower()), None)
                found = await self.tax_screen.taxes_for(CHAIN, address)
            self.taxes[address] = (found, now)

        await asyncio.gather(*(one(address) for address in stale))
        for attempt in range(TAX_RETRIES):
            unreached = [t for t in stale if self.taxes[t][0] is None]
            if not unreached:
                break
            await asyncio.sleep(TAX_RETRY_DELAY_S * (attempt + 1))
            await asyncio.gather(*(one(address) for address in unreached))

    async def build(self, previous: dict[str, dict] | None = None) -> UniverseResult:
        """The whole universe: KuCoin's BEP20 tokens, their BSC pools, each
        checked on chain."""
        started = time.monotonic()
        now = time.time()
        previous = previous or {}
        rules, tickers, currencies = await self.kucoin_reference()
        if not self.router_factories:
            await self.read_router_factories()
        perps = await self.perps()
        funnel = {"usdt_markets": 0, "bep20_tokens": 0, "with_pools": 0, "pools_kept": 0}
        candidates: list[tuple[str, str, SymbolRules, dict, dict]] = []
        for symbol, rule in rules.items():
            if rule.quote_currency != "USDT":
                continue
            funnel["usdt_markets"] += 1
            record = currencies.get(rule.base_currency)
            facts = transfer_facts(bep20_chain(record) if record else None)
            if not facts or not facts.get("contract"):
                continue
            funnel["bep20_tokens"] += 1
            candidates.append((symbol, rule.base_currency, rule, facts, market_facts(tickers.get(symbol))))
        lookups = [(CHAIN, facts["contract"]) for _, _, _, facts, _ in candidates]
        pools_by_lookup = await self.dexscreener.fetch_token_pools_many(lookups)
        chosen: list[tuple[str, str, SymbolRules, dict, dict, DexPool]] = []
        for symbol, base, rule, facts, market in candidates:
            oriented = []
            for pool in pools_by_lookup.get((CHAIN, facts["contract"])) or []:
                o = orient_to_token(pool, facts["contract"])
                if o is not None and o.chain_id == CHAIN:
                    oriented.append(o)
            kept = select_pools(oriented, self.settings)
            if kept:
                funnel["with_pools"] += 1
            for pool in kept:
                chosen.append((symbol, base, rule, facts, market, pool))
        funnel["pools_kept"] = len(chosen)
        await self.read_chain_facts(sorted({pool.pair_address.lower() for *_, pool in chosen}))
        await self.read_taxes(sorted({facts["contract"] for _, _, _, facts, _, _ in chosen}), now)
        specs = []
        for symbol, base, rule, facts, market, pool in chosen:
            address = pool.pair_address.lower()
            rid = route_id("kucoin", symbol, CHAIN, address)
            tax, checked = self.taxes.get(facts["contract"], (None, None))
            before = previous.get(rid) or {}
            specs.append(build_spec(
                symbol=symbol, base=base, market=market, transfers=facts, pool=pool,
                facts=self.chain_facts.get(address), tax=tax, perp=base.upper() in perps,
                router_factories=self.router_factories, rules=rule, now=now,
                first_seen=before.get("first_seen"), tax_checked_at=checked,
            ))
        self.apply_goplus(specs)
        assign_groups(specs)
        funnel["routes"] = len(specs)
        funnel["tradable"] = sum(1 for s in specs if s["tradable"])
        funnel["on_list"] = sum(1 for s in specs if not s["offlist"])
        funnel["tradable_on_list"] = sum(1 for s in specs if s["tradable"] and not s["offlist"])
        return UniverseResult(specs=specs, funnel=funnel, router_factories=dict(self.router_factories),
                              perps=perps, elapsed_s=time.monotonic() - started)

    async def on_bsc(self, contracts: list[str]) -> set[str]:
        """Which contracts have any pool on BSC: DexScreener's token endpoint,
        30 contracts a request."""
        found: set[str] = set()
        for start in range(0, len(contracts), 30):
            chunk = contracts[start:start + 30]
            try:
                payload = await self.http.get_json(DEXSCREENER_TOKENS + ",".join(chunk))
            except Exception as exc:  # noqa: BLE001 - those contracts wait for the next build
                logger.debug("DexScreener token batch failed: %s", exc)
                continue
            for row in payload if isinstance(payload, list) else []:
                for side in ("baseToken", "quoteToken"):
                    address = str((row.get(side) or {}).get("address") or "").lower()
                    if address in chunk:
                        found.add(address)
        return found

    async def build_watched(self, markets: dict[str, list], tickers: dict[str, dict], perps: set[str],
                            previous: dict[str, dict] | None = None) -> tuple[list[dict], dict]:
        """MEXC's and Gate's USDT markets on BSC pools: the same checks as a
        KuCoin route (pool on chain, tax), each venue's own fee and, where it
        publishes them, transfer flags.

        ``markets`` is ``{venue: [scripts.scan_venues.Market, ...]}``: MEXC
        names a contract without a chain, Gate per chain.  ``tickers`` is
        ``{venue: {symbol: Ticker}}``, for the turnover."""
        now = time.time()
        previous = previous or {}
        listed: list[tuple[str, object, str, tuple]] = []
        for venue, venue_markets in markets.items():
            for market in venue_markets:
                if venue == "mexc":
                    address = (market.chainless_address or "").lower()
                    transfers = (None, None)
                else:
                    listing = market.chains.get(CHAIN)
                    address = (listing.address or "").lower() if listing else ""
                    transfers = (listing.deposit, listing.withdraw) if listing else (None, None)
                if address.startswith("0x") and len(address) == 42:
                    listed.append((venue, market, address, transfers))
        contracts = sorted({address for _, _, address, _ in listed})
        present = await self.on_bsc(contracts)
        pools_by_lookup = await self.dexscreener.fetch_token_pools_many([(CHAIN, a) for a in sorted(present)])
        chosen = []
        for venue, market, address, transfers in listed:
            if address not in present:
                continue
            oriented = [o for p in pools_by_lookup.get((CHAIN, address)) or []
                        if (o := orient_to_token(p, address)) is not None and o.chain_id == CHAIN]
            for pool in select_pools(oriented, self.settings):
                chosen.append((venue, market, address, transfers, pool))
        await self.read_chain_facts(sorted({pool.pair_address.lower() for *_, pool in chosen}))
        await self.read_taxes(sorted({address for _, _, address, _, _ in chosen}), now)
        specs = []
        for venue, market, address, (deposit, withdraw), pool in chosen:
            fee = market.taker_fee * (1.0 - WATCHED_DISCOUNT.get(venue, 0.0))
            ticker = (tickers.get(venue) or {}).get(market.symbol)
            bid, ask = (ticker.bid, ticker.ask) if ticker is not None else (0.0, 0.0)
            mid = 0.5 * (bid + ask) if bid > 0 and ask > bid else 0.0
            tax, checked = self.taxes.get(address, (None, None))
            rid = route_id(venue, market.symbol, CHAIN, pool.pair_address)
            spec = build_spec(
                symbol=market.symbol, base=market.base, market={
                    "cex_taker_fee": fee, "cex_maker_fee": fee, "cex_mid": mid or None,
                    "cex_volume_24h_usd": ticker.vol_usd if ticker is not None else None,
                    "cex_spread_bps": (ask - bid) / mid * 1e4 if mid else None},
                transfers={"deposit_enabled": deposit, "withdraw_enabled": withdraw},
                pool=pool, facts=self.chain_facts.get(pool.pair_address.lower()), tax=tax,
                perp=market.base.upper() in perps, router_factories=self.router_factories, rules=None, now=now,
                first_seen=(previous.get(rid) or {}).get("first_seen"), tax_checked_at=checked, venue=venue,
                extra={"rules": dict(WATCHED_RULES, symbol=market.symbol, baseCurrency=market.base,
                                     quoteCurrency="USDT"), "market_enabled": True,
                       "fee_discount_applied": WATCHED_DISCOUNT.get(venue, 0.0),
                       "fee_source_cex": market.fee_source},
            )
            specs.append(spec)
        self.apply_goplus(specs)
        funnel = {"markets": sum(len(v) for v in markets.values()), "contracts": len(contracts),
                  "on_bsc": len(present), "routes": len(specs)}
        return specs, funnel

    async def refresh(self, specs: list[dict]) -> list[dict]:
        """Transfer status, withdrawal fees, fee class, turnover and market
        rules read again for every route: three KuCoin requests."""
        rules, tickers, currencies = await self.kucoin_reference()
        now = time.time()
        out = []
        for spec in specs:
            if spec.get("venue") != "kucoin":
                out.append(dict(spec))
                continue
            out.append(refresh_status(spec, tickers.get(spec["symbol"]), currencies.get(spec["base"]),
                                      rules.get(spec["symbol"]), self.router_factories, now))
        self.apply_goplus(out)
        assign_groups(out)
        return out
