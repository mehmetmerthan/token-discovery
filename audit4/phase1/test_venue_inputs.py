"""Offline assertions on outputs/venue_inputs.json (written by venue_check.py,
one public KuCoin request and five eth_calls on 2026-09-29)."""

from __future__ import annotations

import json
import os

import pytest

PATH = os.path.join(os.path.dirname(__file__), "outputs", "venue_inputs.json")


@pytest.fixture(scope="module")
def data():
    if not os.path.exists(PATH):
        pytest.skip("run: venv/Scripts/python.exe -m audit4.phase1.venue_check")
    return json.load(open(PATH, encoding="utf-8"))


def test_kucoin_class_fees_match_what_the_engine_charged(data):
    rows = [r for r in data["kucoin"] if r.get("listed", True)]
    assert len(rows) >= 10
    assert all(r["match"] for r in rows), [r for r in rows if not r["match"]]
    assert all(r["takerFeeRate"] == "0.001" for r in rows)


def test_pool_fees_match_chain(data):
    assert len(data["pools"]) >= 3
    assert all(p["match"] for p in data["pools"]), data["pools"]


def test_observation_usdc_usdt_is_class_1(data):
    """The engine's stable_conversion_fee is 1 bps; converting USDC<->USDT on
    KuCoin costs 8 bps (class 1 x 0.8). 1 bps is only right for an on-chain
    stable pool at the 0.01% tier."""
    usdc = next(r for r in data["kucoin"] if r["symbol"] == "USDC-USDT")
    assert usdc["venue_taker_bps_after_kcs"] == pytest.approx(8.0)
