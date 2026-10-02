"""The ranking's first evidence, imported from the audit's replays."""

from __future__ import annotations

import json

from arbsim.live.cycle import Direction
from arbsim.multi import seed as seed_module
from arbsim.multi.seed import audit_trade_rows, import_audit, seed, solana_firing
from arbsim.multi.store import Store
from arbsim.multi.universe import route_id

POOL = "0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4"


def test_replay_trades_become_paper_trades():
    rows = audit_trade_rows("r", "audit4:2026-09-29", [
        [100.0, "buy_dex", 10_000.0, 55.0, 0.30, 0.25, False, 0.0, 0.9, 1.0, 70.0],
        [200.0, "buy_cex", 10_000.0, 50.0, 0.20, -0.10, False, 3_000.0, None, 1.0, 50.0],
    ])
    assert rows[0]["direction"] == Direction.BUY_DEX_SELL_CEX and rows[0]["delivered"] == 0.25
    assert rows[1]["direction"] == Direction.BUY_CEX_SELL_DEX and rows[1]["exposed"]
    assert rows[1]["residual_usd"] == 3_000.0 * 50.0 / 10_000.0
    assert rows[0]["robust"] is None and rows[0]["source"] == "audit4:2026-09-29"


def write_day(root, relative, routes, classes=None):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"routes": routes}), encoding="utf-8")
    if classes is not None:
        (root / (relative + ".closability.json")).write_text(json.dumps(classes), encoding="utf-8")


def test_a_recorded_route_feeds_the_universe_route_with_the_same_pool(tmp_path):
    rid = route_id("kucoin", "WOD-USDT", "bsc", POOL)
    known = {rid: {"route_id": rid}}
    record = {"venue": "kucoin", "symbol": "WOD-USDT", "chain": "bsc", "pool": POOL, "first": 1000.0,
              "token": "WOD", "strategy": "two_point", "cells": {"REAL": {"hours": 6.0, "net": 6.08, "trades": 1},
                                                              "lat_3": {"net": 2.0}},
              "trades": {"REAL": [[1500.0, "buy_dex", 1.0, 50.0, 0.3, 0.2, False, 0.0]]}}
    mexc = dict(record, venue="mexc", symbol="WODUSDT")
    eth = dict(record, chain="ethereum")
    write_day(tmp_path, seed_module.AUDIT_DAYS[2][1], {"WOD|x": record, "mexc:WODUSDT:bsc": mexc, "eth": eth},
              {"WOD|x": {"classes": ["no_reference"]}, "mexc:WODUSDT:bsc": {"classes": ["standing"]}})
    specs, trades, observations = import_audit(tmp_path, known)
    assert [s["route_id"] for s in specs] == [route_id("mexc", "WODUSDT", "bsc", POOL)]
    assert specs[0]["tradable"] is False and "MEXC" in specs[0]["tradable_reason"]
    assert {t["route_id"] for t in trades} == {rid, specs[0]["route_id"]}
    windows = {o[0]: o for o in observations}
    assert windows[rid][4] == 6 * 3600.0 and windows[rid][5]["classes"] == []
    assert windows[specs[0]["route_id"]][5]["classes"] == ["standing"]
    assert windows[rid][5]["lat3_net"] == 2.0


def test_solana_firing_share_marks_a_standing_gap(tmp_path):
    path = tmp_path / "counts.json"
    path.write_text(json.dumps({"firing": {"mexc:ANTFUNUSDT:solana": [17321, 39, True, 0.0], "x": [10, 1]}}))
    shares = solana_firing(path, 21_600.0)
    assert shares["mexc:ANTFUNUSDT:solana"] > 0.8 and shares["x"] < 0.01
    assert solana_firing(tmp_path / "missing.json", 21_600.0) == {}


def test_seeding_replaces_the_previous_import(tmp_path):
    rid = route_id("kucoin", "WOD-USDT", "bsc", POOL)
    record = {"venue": "kucoin", "symbol": "WOD-USDT", "chain": "bsc", "pool": POOL, "first": 1000.0,
              "cells": {"REAL": {"hours": 1.0}}, "trades": {"REAL": [[1500.0, "buy_dex", 1.0, 50.0, 0.3, 0.2,
                                                                       False, 0.0]]}}
    write_day(tmp_path, seed_module.AUDIT_DAYS[0][1], {"a": record})
    store = Store(tmp_path / "s.db")
    store.upsert_routes([{"route_id": rid, "venue": "kucoin", "symbol": "WOD-USDT", "chain": "bsc", "pool": POOL,
                          "tradable": True, "offlist": []}])
    store.add_paper_trade({"route_id": rid, "source": "scanner", "t": 5.0, "direction": "d", "notional": 1.0,
                           "decided": 0.0, "delivered": 0.0})
    for _ in range(2):
        summary = seed(store, tmp_path)
    assert summary["trades"] == 1
    assert sorted(t["source"] for t in store.paper_trades()) == ["audit4:2026-09-27", "scanner"]
    store.close()
