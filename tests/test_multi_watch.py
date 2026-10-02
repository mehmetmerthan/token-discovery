"""Watched venues and the universe's checks on them."""

from __future__ import annotations

import time

from arbsim.multi import universe as uni
from arbsim.multi.watch import VenueBooks, _Gate, parse_mexc


def varint(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n & 0x7F
        n >>= 7
        if n:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def field(number: int, wire: int, payload: bytes | int) -> bytes:
    key = varint((number << 3) | wire)
    if wire == 0:
        return key + varint(payload)
    return key + varint(len(payload)) + payload


def level(price: str, qty: str) -> bytes:
    return field(1, 2, price.encode()) + field(2, 2, qty.encode())


def test_mexc_protobuf_depth_is_read():
    body = (field(1, 2, level("0.0060", "100")) + field(1, 2, level("0.0059", "50"))
            + field(2, 2, level("0.0057", "70")) + field(2, 2, level("0.0058", "30")))
    frame = field(3, 2, b"WODUSDT") + field(6, 0, 1_790_000_000_000) + field(303, 2, body)
    symbol, ts, bids, asks = parse_mexc(frame)
    assert symbol == "WODUSDT" and ts == 1_790_000_000_000
    assert bids == [(0.0058, 30.0), (0.0057, 70.0)] and asks == [(0.0059, 50.0), (0.0060, 100.0)]
    assert parse_mexc(field(3, 2, b"X")) is None


def test_gate_frames_and_a_book_built_once_per_push():
    gate = _Gate()
    msg = {"channel": "spot.order_book", "event": "update",
           "result": {"s": "WOD_USDT", "t": 5, "bids": [["0.0058", "30"]], "asks": [["0.0059", "40"]]}}
    assert gate.parse(msg) == ("WOD_USDT", 5, [(0.0058, 30.0)], [(0.0059, 40.0)])
    assert gate.parse({"channel": "spot.pong"}) is None
    books = VenueBooks(session=None, venue="gate", symbols=["WOD_USDT"])
    books.latest["WOD_USDT"] = (5, [(0.0058, 30.0)], [(0.0059, 40.0)], time.time())
    first = books.book("WOD_USDT")
    assert first[0].best_bid == 0.0058 and first[2] == "push"
    assert books.book("WOD_USDT")[0] is first[0]


def test_goplus_answers_and_refusals():
    lucic = "0xe054017a2f0ecfa294b08a74af319bce0b985a39"
    taxed = {"code": 1, "result": {lucic: {"buy_tax": "0.0449", "sell_tax": "0.045", "is_honeypot": "0"}}}
    assert uni.goplus_tax(taxed, lucic) == {"buy": 0.0449, "sell": 0.045, "blocked": ""}
    assert uni.goplus_tax({"code": 4029, "message": "too many requests", "result": {}}, lucic) is None
    honeypot = {"code": 1, "result": {lucic: {"buy_tax": "0", "sell_tax": "0", "is_honeypot": "1"}}}
    assert uni.goplus_tax(honeypot, lucic)["blocked"] == "honeypot"


def test_a_simulated_tax_and_a_divergent_pool_are_off_the_list():
    spec = {"venue": "gate", "deposit_enabled": True, "withdraw_enabled": True, "tax": {},
            "tax_sim": {"buy": 0.0449, "sell": 0.045, "blocked": ""}}
    reasons = uni.offlist_reasons(spec)
    assert len(reasons) == 1 and "4.49% buying" in reasons[0]
    assert uni.offlist_reasons(dict(spec, tax_sim={"buy": 0.0, "sell": 0.0, "blocked": ""})) == []
    assert uni.price_divergence(0.0111, 0.0219) > uni.MAX_PRICE_DIVERGENCE
    far = uni.offlist_reasons(dict(spec, tax_sim=None, price_divergence=0.49))
    assert "not one asset at two prices" in far[0]
    unknown = uni.offlist_reasons({"venue": "mexc", "deposit_enabled": None, "withdraw_enabled": None, "tax": {}})
    assert unknown == []


def test_goplus_is_applied_to_every_route_of_the_token():
    builder = uni.UniverseBuilder(http=None, dexscreener=None, rpc=None)
    builder.goplus = {"0xabc": {"buy": 0.0, "sell": 0.05, "blocked": "", "t": 1.0}}
    specs = [{"base_address": "0xABC", "venue": "kucoin", "deposit_enabled": True, "withdraw_enabled": True,
              "tax": {}}, {"base_address": "0xdef", "venue": "kucoin", "deposit_enabled": True,
                           "withdraw_enabled": True, "tax": {}}]
    builder.apply_goplus(specs)
    assert specs[0]["tax_verified"] and "5.00% selling" in specs[0]["offlist"][0]
    assert not specs[1]["tax_verified"] and specs[1]["offlist"] == []
