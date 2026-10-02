"""The shared state: what one process writes, the other reads back whole."""

from __future__ import annotations

from arbsim.multi.store import Store


def spec(route_id: str = "kucoin:WOD-USDT:bsc:0xpool", **extra) -> dict:
    base = {"route_id": route_id, "venue": "kucoin", "symbol": "WOD-USDT", "chain": "bsc", "pool": "0xpool",
            "tradable": True, "offlist": [], "updated_at": 100.0, "fee_bps": 1.0}
    base.update(extra)
    return base


def test_routes_round_trip_and_update_in_place(tmp_path):
    store = Store(tmp_path / "state.db")
    store.upsert_routes([spec()])
    store.upsert_routes([spec(fee_bps=5.0, offlist=["KuCoin deposits closed on BEP20"], tradable=False)])
    routes = store.routes()
    assert list(routes) == ["kucoin:WOD-USDT:bsc:0xpool"]
    assert routes["kucoin:WOD-USDT:bsc:0xpool"]["fee_bps"] == 5.0
    row = store.db.execute("SELECT tradable, offlist FROM routes").fetchone()
    assert row["tradable"] == 0 and "deposits" in row["offlist"]
    store.close()


def test_a_second_connection_reads_what_the_first_wrote(tmp_path):
    writer, reader = Store(tmp_path / "s.db"), Store(tmp_path / "s.db")
    writer.add_paper_trade({"route_id": "r", "source": "scanner", "t": 10.0, "direction": "buy_dex_sell_cex",
                            "notional": 20.0, "decided": 0.05, "delivered": 0.03, "robust": None,
                            "reverted": False, "exposed": False, "residual_usd": 0.0, "detail": {"a": 1}})
    trades = reader.paper_trades("r")
    assert len(trades) == 1 and trades[0]["detail"] == {"a": 1} and trades[0]["robust"] is None
    assert trades[0]["reverted"] is False
    writer.close()
    reader.close()


def test_a_seed_can_be_removed_and_imported_again(tmp_path):
    store = Store(tmp_path / "s.db")
    row = {"route_id": "r", "t": 1.0, "direction": "d", "notional": 1.0, "decided": 0.0, "delivered": 0.0}
    store.add_paper_trades([dict(row, source="audit4:2026-09-27"), dict(row, source="scanner")])
    store.add_observation("r", "audit4:2026-09-27", 0.0, 3600.0, 3600.0)
    store.add_observation("r", "scanner", 0.0, 600.0, 590.0)
    store.delete_source("audit4:")
    assert [t["source"] for t in store.paper_trades()] == ["scanner"]
    assert [o["source"] for o in store.observations()] == ["scanner"]
    store.close()


def test_an_observation_window_is_written_once_and_updated(tmp_path):
    store = Store(tmp_path / "s.db")
    store.add_observation("r", "scanner", 600.0, 900.0, 280.0, {"seconds_trade": 1})
    store.add_observation("r", "scanner", 600.0, 1200.0, 590.0, {"seconds_trade": 3})
    rows = store.observations("r")
    assert len(rows) == 1 and rows[0]["seconds"] == 590.0 and rows[0]["detail"] == {"seconds_trade": 3}
    store.close()


def test_the_latest_list_is_the_one_read(tmp_path):
    store = Store(tmp_path / "s.db")
    store.write_scores(100.0, [{"route_id": "a", "rank": 1, "score": 0.002}])
    store.write_scores(700.0, [{"route_id": "b", "rank": 1, "score": 0.001},
                               {"route_id": "a", "rank": 2, "score": None}])
    t, rows = store.latest_scores()
    assert t == 700.0 and [r["route_id"] for r in rows] == ["b", "a"]
    store.close()


def test_meta_round_trips_json(tmp_path):
    store = Store(tmp_path / "s.db")
    assert store.meta("missing", 3) == 3
    store.set_meta("latency", {"swap_s": 2.14, "hedge_s": 2.81})
    store.set_meta("latency", {"swap_s": 2.0, "hedge_s": 2.7})
    assert store.meta("latency") == {"swap_s": 2.0, "hedge_s": 2.7}
    assert store.meta("schema_version") == 1
    store.close()
