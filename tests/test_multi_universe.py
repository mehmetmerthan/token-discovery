"""Step 1, the route universe: each route built from what the venues and the chain say."""

from __future__ import annotations

import asyncio
from dataclasses import replace

from arbsim.exchanges.evm_rpc import PoolIdentity, SELECTOR_FACTORY
from arbsim.live.dex_quote import ROUTERS
from arbsim.live.evm_trade import V3_SWAP_ROUTERS
from arbsim.multi import universe as uni
from arbsim.multi.multicall import MULTICALL3
from tests.factories import make_pool
from tests.test_multi_multicall import encode_results

WOD = "0xb994882a1b9bd98a71dd6ea5f61577c42848b0e8"
TAXED = "0x00000000000000000000000000000000000000aa"
V2_FACTORY, V3_FACTORY = uni.PANCAKE_V2_FACTORY, uni.PANCAKE_V3_FACTORY
UNI_FACTORY = "0xdb1d10011ad0ff90774d0c6bb92e5c5c8b4461f7"
FACTORIES = {"v2": V2_FACTORY, "v3": V3_FACTORY, "uniswap:v3": UNI_FACTORY}


def bsc_pool(pair: str, base: str = WOD, quote: str = uni.USDT_BSC, quote_symbol: str = "USDT",
             tvl: float = 400_000.0, dex: str = "pancakeswap"):
    return replace(make_pool(base_symbol="WOD", quote_symbol=quote_symbol, base_address=base,
                             quote_address=quote, price_native=0.0056, price_usd=0.0056, chain_id="bsc",
                             dex_id=dex, labels=("v3",), liquidity_usd=tvl), pair_address=pair)


def chain_row(**over) -> dict:
    row = {"chainName": "BEP20", "chainId": "bsc", "withdrawalMinSize": "180", "withdrawalMinFee": "90",
           "withdrawFeeRate": "0", "isWithdrawEnabled": True, "isDepositEnabled": True, "confirms": 60,
           "contractAddress": WOD, "withdrawPrecision": 8}
    row.update(over)
    return row


def facts(kind: str = "v3", fee: float | None = 1.0, factory: str = V3_FACTORY, token0: str = WOD,
          token1: str = uni.USDT_BSC) -> uni.ChainFacts:
    return uni.ChainFacts(token0=token0, token1=token1, decimals0=18, decimals1=18, kind=kind, fee_bps=fee,
                          factory=factory)


def spec_for(pool=None, chain_facts=None, transfers=None, tax=None, market=None, perp=False):
    return uni.build_spec(
        symbol="WOD-USDT", base="WOD",
        market=market if market is not None else uni.market_facts(
            {"buy": "0.0056", "sell": "0.0057", "volValue": "90000", "takerFeeRate": "0.001",
             "takerCoefficient": "3", "makerFeeRate": "0.001", "makerCoefficient": "3"}),
        transfers=transfers if transfers is not None else uni.transfer_facts(chain_row()),
        pool=pool or bsc_pool("0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4"),
        facts=chain_facts if chain_facts is not None else facts(),
        tax={} if tax is None else tax, perp=perp, router_factories=FACTORIES, rules=None, now=1_000.0,
    )


# -- KuCoin's records ---------------------------------------------------------------


def test_transfer_facts_read_the_bep20_entry():
    record = {"currency": "WOD", "chains": [{"chainId": "eth", "contractAddress": "0xeth"}, chain_row()]}
    got = uni.transfer_facts(uni.bep20_chain(record))
    assert got["contract"] == WOD and got["withdraw_fee"] == 90.0 and got["withdraw_min"] == 180.0
    assert got["confirms"] == 60 and got["deposit_enabled"] and got["withdraw_enabled"]
    assert uni.transfer_facts(uni.bep20_chain({"chains": [{"chainId": "eth"}]})) == {}


def test_market_facts_take_the_fee_class_from_the_ticker():
    got = uni.market_facts({"buy": "1", "sell": "1.01", "volValue": "5000", "takerFeeRate": "0.001",
                            "takerCoefficient": "2", "makerFeeRate": "0.001", "makerCoefficient": "2"})
    assert got["cex_taker_fee"] == 0.002 and got["cex_volume_24h_usd"] == 5000.0
    assert abs(got["cex_spread_bps"] - 99.5) < 0.1
    assert uni.market_facts({"buy": "1", "sell": "1.01"})["cex_taker_fee"] is None


def test_perps_from_both_listings_with_kucoins_bitcoin_name():
    kucoin = {"data": [{"baseCurrency": "XBT", "status": "Open"}, {"baseCurrency": "AKE", "status": "Open"},
                       {"baseCurrency": "OLD", "status": "Paused"}]}
    binance = {"symbols": [{"baseAsset": "HANA", "contractType": "PERPETUAL", "status": "TRADING"},
                           {"baseAsset": "Q", "contractType": "CURRENT_QUARTER", "status": "TRADING"}]}
    assert uni.perp_bases(kucoin, binance) == {"BTC", "AKE", "HANA"}
    assert uni.perp_bases(None, None) == set()


# -- one route ----------------------------------------------------------------------


def test_a_usdt_pancakeswap_pool_from_the_routers_factory_is_tradable():
    spec = spec_for()
    assert spec["tradable"] and spec["tradable_reason"] == "" and spec["offlist"] == []
    assert spec["route_id"] == "kucoin:WOD-USDT:bsc:0xcf39e58ed4decc9ef7bdb2f9335602dc22be99b4"
    assert spec["fee_bps"] == 1.0 and spec["fee_source"] == "chain"
    assert spec["cex_taker_fee"] == 0.003 and spec["withdraw_fee"] == 90.0
    assert spec["strategy"] == "two_point" and spec["base_decimals"] == 18


def test_a_v2_pair_charges_pancakeswaps_fixed_fee():
    spec = spec_for(chain_facts=facts(kind="v2", fee=None, factory=V2_FACTORY))
    assert spec["fee_bps"] == uni.PANCAKE_V2_FEE_BPS and spec["fee_source"] == "venue" and spec["tradable"]


def test_a_wbnb_pool_is_triangular_and_not_tradable_yet():
    spec = spec_for(pool=bsc_pool("0xpairwbnb", quote=uni.WBNB_BSC, quote_symbol="WBNB"),
                    chain_facts=facts(token1=uni.WBNB_BSC))
    assert spec["strategy"] == "triangular" and spec["bridge_symbol"] == "BNB-USDT"
    assert not spec["tradable"] and "triangular" in spec["tradable_reason"]
    assert spec["offlist"] == []


def test_a_token_named_usdt_is_not_bsc_usd():
    fake = "0x00000000000000000000000000000000000000ff"
    spec = spec_for(pool=bsc_pool("0xpairfake", quote=fake), chain_facts=facts(token1=fake))
    assert spec["quote_kind"] == "stable" and not spec["tradable"]
    assert "calls itself USDT" in spec["tradable_reason"]


def test_a_pool_from_another_factory_has_no_verified_router():
    spec = spec_for(chain_facts=facts(factory="0x00000000000000000000000000000000000000f1"))
    assert not spec["tradable"] and "factory" in spec["tradable_reason"]
    other_dex = spec_for(pool=bsc_pool("0xuni", dex="uniswap"))
    assert not other_dex["tradable"] and "uniswap" in other_dex["tradable_reason"]


def test_what_makes_a_route_unclosable_is_named():
    closed = spec_for(transfers=uni.transfer_facts(chain_row(isDepositEnabled=False)))
    assert closed["offlist"] == ["KuCoin deposits closed on BEP20"]
    taxed = spec_for(tax={"buyTotalFees()": 5})
    assert taxed["offlist"] and "transfer tax" in taxed["offlist"][0]
    unverified = uni.build_spec(symbol="WOD-USDT", base="WOD", market={}, transfers=uni.transfer_facts(chain_row()),
                                pool=bsc_pool("0xp"), facts=facts(), tax=None, perp=False,
                                router_factories=FACTORIES, rules=None, now=0.0)
    assert "unverified" in unverified["offlist"][0]
    mismatch = spec_for(chain_facts=facts(token0="0x00000000000000000000000000000000000000ee"))
    assert "contract mismatch" in mismatch["offlist"][0]
    unreadable = uni.build_spec(symbol="WOD-USDT", base="WOD", market={}, transfers=uni.transfer_facts(chain_row()),
                                pool=bsc_pool("0xp"), facts=None, tax={}, perp=False,
                                router_factories=FACTORIES, rules=None, now=0.0)
    assert "unreadable" in unreadable["offlist"][0] and not unreadable["tradable"]


def test_a_refresh_reads_transfer_status_and_contract_again():
    spec = spec_for()
    record = {"currency": "WOD", "chains": [chain_row(isWithdrawEnabled=False, withdrawalMinFee="120")]}
    after = uni.refresh_status(spec, {"buy": "0.006", "sell": "0.0061", "volValue": "1", "takerFeeRate": "0.001",
                                      "takerCoefficient": "2", "makerFeeRate": "0.001", "makerCoefficient": "2"},
                               record, None, FACTORIES, 2_000.0)
    assert after["withdraw_fee"] == 120.0 and after["cex_taker_fee"] == 0.002
    assert after["offlist"] == ["KuCoin withdrawals closed on BEP20"] and after["updated_at"] == 2_000.0
    moved = uni.refresh_status(spec, None, {"currency": "WOD", "chains": [chain_row(contractAddress="0xnew")]},
                               None, FACTORIES, 2_000.0)
    assert "contract mismatch" in moved["offlist"][0]
    gone = uni.refresh_status(spec, None, {"currency": "WOD", "chains": []}, None, FACTORIES, 2_000.0)
    assert "deposits and withdrawals closed" in gone["offlist"][0]


def test_routes_sharing_a_book_or_a_pool_form_one_group():
    a = {"venue": "kucoin", "symbol": "A-USDT", "chain": "bsc", "pool": "0x1"}
    b = {"venue": "kucoin", "symbol": "A-USDT", "chain": "bsc", "pool": "0x2"}
    c = {"venue": "mexc", "symbol": "AUSDT", "chain": "bsc", "pool": "0x2"}
    d = {"venue": "kucoin", "symbol": "D-USDT", "chain": "bsc", "pool": "0x9"}
    uni.assign_groups([a, b, c, d])
    assert a["group"] == b["group"] == c["group"] != d["group"]


def test_pool_selection_keeps_the_deepest_of_each_quote_kind():
    pools = [bsc_pool(f"0xu{i}", tvl=tvl) for i, tvl in enumerate((5_000, 50_000, 900_000, 20_000, 30_000))]
    pools.append(bsc_pool("0xw", quote=uni.WBNB_BSC, quote_symbol="WBNB", tvl=60_000))
    pools.append(bsc_pool("0xcake", quote="0x0e09", quote_symbol="CAKE", tvl=9_000_000))
    kept = uni.select_pools(pools, uni.UniverseSettings(min_pool_tvl_usd=10_000, max_pools_per_token=3))
    assert [p.pair_address for p in kept if p.quote_symbol == "USDT"] == ["0xu2", "0xu1", "0xu4"]
    assert [p.pair_address for p in kept if p.quote_symbol == "WBNB"] == ["0xw"]
    assert all(p.quote_symbol != "CAKE" for p in kept)


def test_the_decision_route_carries_the_fee_class_and_the_pools_tier():
    spec = spec_for()
    route = uni.decision_route(spec, 0.0056, 1.0, 0.006)
    assert route.cex_taker_fee == 0.003 and route.cex_fee_source == "venue"
    assert route.pool.fee == 0.0001 and route.pool.price_usd == 0.0056 and route.gas_usd == 0.006
    assert abs(route.pool.reserve_base * 0.0056 - 200_000.0) < 1e-6  # half the TVL each side


# -- the builder, against fake venues -----------------------------------------------------


def _targets(calldata: str) -> list[str]:
    body = bytes.fromhex(calldata[10:])
    word = lambda at: int.from_bytes(body[at:at + 32], "big")  # noqa: E731
    count = word(32)
    out = []
    for i in range(count):
        element = 64 + word(64 + 32 * i)
        out.append("0x" + body[element + 12:element + 32].hex())
    return out


class FakeHttp:
    def __init__(self) -> None:
        self.payloads = {
            uni.KUCOIN_SYMBOLS_V2: {"data": [
                {"symbol": "WOD-USDT", "baseCurrency": "WOD", "quoteCurrency": "USDT", "baseIncrement": "0.1",
                 "quoteIncrement": "0.000001", "priceIncrement": "0.00001", "baseMinSize": "1",
                 "quoteMinSize": "0.1", "minFunds": "0.1", "enableTrading": True},
                {"symbol": "TAX-USDT", "baseCurrency": "TAX", "quoteCurrency": "USDT", "baseIncrement": "1",
                 "quoteIncrement": "0.0001", "priceIncrement": "0.0001", "baseMinSize": "1",
                 "quoteMinSize": "0.1", "minFunds": "0.1", "enableTrading": True},
                {"symbol": "WOD-BTC", "baseCurrency": "WOD", "quoteCurrency": "BTC", "baseIncrement": "1",
                 "quoteIncrement": "0.00000001", "priceIncrement": "0.00000001", "baseMinSize": "1",
                 "quoteMinSize": "0.00001", "enableTrading": True},
                {"symbol": "ETHONLY-USDT", "baseCurrency": "ETHONLY", "quoteCurrency": "USDT", "baseIncrement": "1",
                 "quoteIncrement": "0.0001", "priceIncrement": "0.0001", "baseMinSize": "1",
                 "quoteMinSize": "0.1", "enableTrading": True},
            ]},
            uni.KUCOIN_TICKERS: {"data": {"ticker": [
                {"symbol": "WOD-USDT", "buy": "0.0056", "sell": "0.0057", "volValue": "90000",
                 "takerFeeRate": "0.001", "takerCoefficient": "3", "makerFeeRate": "0.001", "makerCoefficient": "3"},
                {"symbol": "TAX-USDT", "buy": "1", "sell": "1.01", "volValue": "1000",
                 "takerFeeRate": "0.001", "takerCoefficient": "1", "makerFeeRate": "0.001", "makerCoefficient": "1"},
            ]}},
            uni.KUCOIN_CURRENCIES: {"data": [
                {"currency": "WOD", "chains": [chain_row()]},
                {"currency": "TAX", "chains": [chain_row(contractAddress=TAXED)]},
                {"currency": "ETHONLY", "chains": [{"chainId": "eth", "contractAddress": "0xe"}]},
            ]},
            uni.KUCOIN_FUTURES_CONTRACTS: {"data": [{"baseCurrency": "TAX", "status": "Open"}]},
        }

    async def get_json(self, url, **_):
        if url not in self.payloads:
            raise RuntimeError(f"unreachable: {url}")
        return self.payloads[url]


class FakeDex:
    def __init__(self) -> None:
        self.asked = []

    async def fetch_token_pools_many(self, lookups):
        self.asked = list(lookups)
        return {
            ("bsc", WOD): [bsc_pool("0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4"),
                           bsc_pool("0xd00d000000000000000000000000000000000001", tvl=1_000.0)],
            ("bsc", TAXED): [bsc_pool("0x7a00000000000000000000000000000000000001", base=TAXED)],
        }


class FakeRpc:
    def __init__(self) -> None:
        self.identities = {
            "0xcf39e58ed4decc9ef7bdb2f9335602dc22be99b4": PoolIdentity(
                "bsc", "0xcf39", WOD, uni.USDT_BSC, 18, 18, "v3", fee_bps=1.0),
            "0x7a00000000000000000000000000000000000001": PoolIdentity(
                "bsc", "0xtax", TAXED, uni.USDT_BSC, 18, 18, "v3", fee_bps=25.0),
        }

    def supports(self, chain):
        return chain == "bsc"

    async def identity(self, chain, address):
        return self.identities.get(address.lower())

    async def call(self, chain, to, data, block_tag="latest"):
        word = lambda a: bytes(12) + bytes.fromhex(a[2:])  # noqa: E731
        if to == MULTICALL3:
            targets = _targets(data)
            return encode_results([(True, (1).to_bytes(32, "big"))] + [(True, word(V3_FACTORY)) for _ in targets[1:]])
        if data == SELECTOR_FACTORY and to == ROUTERS[("bsc", "pancakeswap")]:
            return "0x" + word(V2_FACTORY).hex()
        if data == SELECTOR_FACTORY and to == V3_SWAP_ROUTERS[("bsc", "pancakeswap")]:
            return "0x" + word(V3_FACTORY).hex()
        if data == SELECTOR_FACTORY and to == V3_SWAP_ROUTERS[("bsc", "uniswap")]:
            return "0x" + word(UNI_FACTORY).hex()
        raise RuntimeError(f"unexpected call to {to}")

    async def call_batch(self, chain, to, selectors):
        answers = ["0x" + "00" * 31 + "12"] + [None] * (len(selectors) - 1)
        if to.lower() == TAXED:
            answers[1] = "0x" + "00" * 31 + "05"
        return answers


def test_the_builder_joins_kucoin_dexscreener_and_the_chain():
    builder = uni.UniverseBuilder(FakeHttp(), FakeDex(), FakeRpc())
    result = asyncio.run(builder.build())
    by_symbol = {spec["symbol"]: spec for spec in result.specs}
    assert set(by_symbol) == {"WOD-USDT", "TAX-USDT"}  # the $1,000 pool and the ETH-only token are left out
    wod = by_symbol["WOD-USDT"]
    assert wod["tradable"] and wod["offlist"] == [] and wod["fee_bps"] == 1.0 and not wod["perp"]
    assert wod["rules"]["baseIncrement"] == "0.1" and wod["market_enabled"] is True
    taxed = by_symbol["TAX-USDT"]
    assert taxed["perp"] and "transfer tax" in taxed["offlist"][0]
    assert result.funnel["usdt_markets"] == 3 and result.funnel["bep20_tokens"] == 2
    assert result.funnel["tradable_on_list"] == 1
    assert result.router_factories == FACTORIES
    assert uni.rules_from_spec(wod).base_increment == uni.rules_from_spec(wod).round_size("0.1")



def test_a_uniswap_v3_pool_is_tradable_through_its_verified_router():
    uni_pool = bsc_pool("0x3c3e46d42930ba7334e978102ad459351a5978bf", dex="uniswap")
    traded = spec_for(pool=uni_pool, chain_facts=facts(fee=100.0, factory=UNI_FACTORY))
    assert traded["tradable"] and traded["tradable_reason"] == ""
    stranger = spec_for(pool=uni_pool, chain_facts=facts(fee=100.0, factory="0x" + "77" * 20))
    assert not stranger["tradable"] and "not the uniswap v3 router's" in stranger["tradable_reason"]
    v2 = spec_for(pool=uni_pool, chain_facts=facts(kind="v2", fee=30.0, factory=UNI_FACTORY))
    assert not v2["tradable"] and "uniswap v2 pools on BSC have no verified router" in v2["tradable_reason"]


def test_a_withdrawal_fee_kucoin_does_not_state_is_unknown_not_free():
    assert uni.transfer_facts(chain_row(withdrawalMinFee=None))["withdraw_fee"] is None
    assert uni.transfer_facts(chain_row(withdrawalMinFee="0"))["withdraw_fee"] == 0.0
    assert uni.transfer_facts(chain_row())["withdraw_fee"] == 90.0
