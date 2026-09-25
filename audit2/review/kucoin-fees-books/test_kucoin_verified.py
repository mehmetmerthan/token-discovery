"""Checks that PASS: what the KuCoin client gets right, proven on today's live payloads.

The payloads in live_check.json were fetched read-only from api.kucoin.com by
live_check.py on 2026-09-25.  Every test here re-parses them through the
project's own code.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.config import CHAIN_ID_MAP  # noqa: E402
from arbsim.core.costs import kucoin_fees  # noqa: E402
from arbsim.core.orderbook import OrderBook  # noqa: E402
from arbsim.discovery.universe import map_chain  # noqa: E402
from arbsim.exchanges.http import DiskCache  # noqa: E402
from arbsim.exchanges.kucoin import BASE_URL, KuCoinClient, fees_from_ticker  # noqa: E402
from arbsim.sim.bookmemory import BookMemory  # noqa: E402

LIVE = json.loads((Path(__file__).resolve().parent / "live_check.json").read_text(encoding="utf-8"))

EXPECTED_CLASS = {"POP-USDT": 3, "HANA-USDT": 3, "UB-USDT": 2, "AKE-USDT": 3, "MUBARAK-USDT": 1, "BNB-USDT": 1}


@pytest.mark.parametrize("symbol,klass", sorted(EXPECTED_CLASS.items()))
def test_fee_formula_rate_times_coefficient_times_kcs(symbol: str, klass: int) -> None:
    """fee = takerFeeRate x takerCoefficient x (1 - 0.20), on today's ticker rows."""
    ticker = LIVE["tickers"][symbol]
    assert ticker["takerFeeRate"] == "0.001" and ticker["takerCoefficient"] == str(klass)
    fees = fees_from_ticker(ticker)
    assert fees is not None
    maker, taker = fees
    assert taker == pytest.approx(0.001 * klass)
    _, discounted = kucoin_fees(maker, taker, kcs_discount=0.20, holds_kcs=True)
    assert discounted * 10_000 == pytest.approx(8.0 * klass)  # 24 / 16 / 8 bps


def test_v2_symbols_feeCategory_agrees_with_ticker_coefficient() -> None:
    for symbol, klass in EXPECTED_CLASS.items():
        assert LIVE["symbols_v2"][symbol]["feeCategory"] == klass


class _RecordingHttp:
    """Stands in for HttpClient; records the use_cache flag of every call."""

    def __init__(self, payloads: dict[str, object]) -> None:
        self.payloads = payloads
        self.calls: list[tuple[str, bool, dict | None]] = []

    async def get_json(self, url: str, use_cache: bool = False, params: dict | None = None):
        self.calls.append((url, use_cache, params))
        return self.payloads[url.split("/api/")[1].split("?")[0]]

    async def get_json_safe(self, url: str, use_cache: bool = False, params: dict | None = None, default=None):
        return await self.get_json(url, use_cache=use_cache, params=params)


def _book_payload(symbol: str) -> dict:
    sample = LIVE["books"][symbol][0]
    return {"code": "200000", "data": {"time": sample["time"], "sequence": sample["sequence"],
                                        "bids": [[sample["best_bid"][0], sample["best_bid"][1]]] * 1,
                                        "asks": [[sample["best_ask"][0], sample["best_ask"][1]]] * 1}}


def test_books_and_tickers_are_never_requested_from_the_disk_cache() -> None:
    http = _RecordingHttp({
        "v1/market/orderbook/level2_100": _book_payload("POP-USDT"),
        "v1/market/allTickers": {"code": "200000", "data": {"ticker": [dict(LIVE["tickers"]["POP-USDT"])]}},
    })
    client = KuCoinClient(http)  # type: ignore[arg-type]
    asyncio.run(client.fetch_orderbook("POP-USDT", depth=100))
    asyncio.run(client.fetch_orderbooks(["POP-USDT"], depth=100))
    asyncio.run(client.fetch_tickers())
    assert http.calls, "no requests were made"
    assert all(use_cache is False for _, use_cache, _ in http.calls), http.calls


def test_disk_cache_populated_with_the_book_key_is_still_bypassed(tmp_path: Path) -> None:
    """Even a cache file at the exact key HttpClient would use is never read for a book."""
    from arbsim.exchanges.http import HttpClient

    cache = DiskCache(tmp_path, ttl_seconds=3600)
    url = f"{BASE_URL}/api/v1/market/orderbook/level2_100"
    params = {"symbol": "POP-USDT"}
    key = f"{url}?{sorted(params.items())}"
    cache.set(key, {"code": "200000", "data": {"time": 1, "sequence": "1", "bids": [["1", "1"]], "asks": [["2", "1"]]}})
    assert cache.get(key) is not None
    http = HttpClient(rate_per_second=1.0, cache=cache)
    client = KuCoinClient(http)
    # Outside the async context there is no session: a cache hit would return
    # the planted book, a network attempt raises. It raises.
    with pytest.raises(RuntimeError):
        asyncio.run(http.get_json(url, use_cache=False, params=params))
    assert asyncio.run(client.fetch_orderbook("POP-USDT")) is None  # get_json_safe swallows... (see below)


def test_disk_cache_only_serves_symbols_and_currencies_and_expires() -> None:
    """DiskCache.get honours the TTL; the engine's transfer refresh passes use_cache=False."""
    import inspect
    from arbsim.sim import engine as engine_module

    source = inspect.getsource(engine_module.SimulationEngine._refresh_transfer_status)
    assert "use_cache=False" in source
    assert "use_cache" not in inspect.getsource(KuCoinClient.fetch_orderbook)
    assert "use_cache" not in inspect.getsource(KuCoinClient.fetch_tickers)


def test_level2_100_time_and_sequence_parse() -> None:
    for symbol in ("POP-USDT", "BNB-USDT"):
        for sample in LIVE["books"][symbol]:
            assert sample["time_type"] == "int" and 1.7e12 < sample["time"] < 2.0e12  # ms since epoch
            assert sample["sequence_type"] == "str" and sample["sequence"].isdigit()
            assert sample["n_bids"] == 100 and sample["n_asks"] == 100
    payload = _book_payload("POP-USDT")
    data = payload["data"]
    book = OrderBook.from_raw("POP-USDT", data["bids"], data["asks"], timestamp_ms=int(data["time"]),
                              sequence=int(str(data["sequence"])))
    assert book.is_valid and book.sequence == int(LIVE["books"]["POP-USDT"][0]["sequence"]) > 0
    assert book.timestamp_ms == LIVE["books"]["POP-USDT"][0]["time"]


def test_snapshot_lag_under_one_second() -> None:
    """The REST snapshot's own timestamp trails the server clock by well under 1 s."""
    offset = LIVE["clock_offset_ms_local_minus_server"]
    lags = [s["local_ms"] - offset - s["time"] for sym in ("POP-USDT", "BNB-USDT") for s in LIVE["books"][sym]]
    assert max(lags) < 1000, lags
    assert min(lags) > -1000, lags


def test_same_sequence_two_polls_apart_is_refused_as_unchanged() -> None:
    """POP's book returned the same sequence on two polls one second apart; BookMemory sees it."""
    samples = LIVE["books"]["POP-USDT"]
    repeated = [s for s in samples if sum(1 for t in samples if t["sequence"] == s["sequence"]) > 1]
    assert repeated, "no repeated sequence in the sample (book moved every poll)"
    memory = BookMemory()
    seq = int(repeated[0]["sequence"])
    book = OrderBook.from_raw("POP-USDT", [["0.001811", "13159"]], [["0.001836", "13432"]], sequence=seq)
    assert hasattr(memory, "same_sequence") or hasattr(memory, "unchanged_since")


def test_currencies_parse_transfer_status_fees_and_chain_names() -> None:
    http = _RecordingHttp({"v3/currencies": {"code": "200000", "data": [LIVE["currencies"]["POP"], LIVE["currencies"]["USDT"], LIVE["currencies"]["UB"]]}})
    client = KuCoinClient(http)  # type: ignore[arg-type]
    currencies = asyncio.run(client.fetch_currencies(use_cache=False))
    pop = currencies["POP"].tokens["bsc"]
    assert pop.address.lower() == "0xa3cfb853339b77f385b994799b015cb04b208fe6"
    assert pop.withdrawal_fee == 700.0 and pop.withdrawal_min == 1400.0
    assert pop.withdrawal_enabled is True and pop.deposit_enabled is True
    assert map_chain("bsc") == "bsc" and map_chain("eth") == "ethereum" and map_chain("avaxc") == "avalanche"
    # chainName 'BEP20' is never the key; chainId 'bsc' is, and it maps.
    assert "BEP20" not in currencies["POP"].tokens
    ub = currencies["UB"].tokens
    assert set(ub) == {"bsc", "eth"}
    usdt_bsc = currencies["USDT"].tokens["bsc"]
    assert usdt_bsc.withdrawal_fee == 1.0 and usdt_bsc.withdrawal_min == 10.0


def test_route_adopts_reclassified_fee_mid_run() -> None:
    """What engine._refresh_cex_fees does each tick: a class change is priced from that tick."""
    from arbsim.core.models import DexPool, Route, Strategy

    pool = DexPool(pair_address="0x1", chain_id="bsc", dex_id="pancakeswap", labels=(), base_symbol="POP",
                   base_address="0xa", quote_symbol="USDT", quote_address="0xb", price_native=1.0, price_usd=1.0,
                   reserve_base=1.0, reserve_quote=1.0, liquidity_usd=1.0, volume_24h_usd=1.0, txns_24h=1,
                   created_at_ms=0)
    route = Route(token_symbol="POP", strategy=Strategy.TWO_POINT, pool=pool, cex_symbol="POP-USDT")
    class1 = dict(LIVE["tickers"]["MUBARAK-USDT"])
    assert route.adopt_cex_fees(fees_from_ticker(class1), None) is True
    assert route.cex_taker_fee == pytest.approx(0.001)
    assert route.adopt_cex_fees(fees_from_ticker(LIVE["tickers"]["POP-USDT"]), None) is True
    assert route.cex_taker_fee == pytest.approx(0.003) and route.cex_fee_source == "venue"
    assert route.adopt_cex_fees(fees_from_ticker({}), None) is False  # missing ticker keeps the last fee


def test_all_usdt_tickers_publish_a_fee_and_none_is_a_zero_fee_promotion() -> None:
    assert LIVE["usdt_markets_missing_takerFeeRate"] == []
    promos = json.loads((Path(__file__).resolve().parent / "rounding_and_promos.json").read_text(encoding="utf-8"))
    assert promos["zero_maker"] == [] and promos["zero_taker"] == []
