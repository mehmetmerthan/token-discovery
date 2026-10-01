"""Signed transactions go to private endpoints only (arbsim/live/evm_trade.PrivateSendRpc)."""

import asyncio

import pytest

from arbsim.exchanges.evm_rpc import RpcUnavailable
from arbsim.live.evm_trade import PrivateSendRpc, UnsafePlan, transaction_hash

RAW = "0x02f86b3880843b9aca00843b9aca0082520894f39fd6e51aad88f6f4ce6ab8827279cfffb922668080c080a0" + "11" * 32 + "a0" + "22" * 32


class _Response:
    def __init__(self, body):
        self.body = body

    async def __aenter__(self):
        if isinstance(self.body, Exception):
            raise self.body
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        return self.body


class _Session:
    def __init__(self, answers):
        self.answers = answers
        self.posted = []

    def post(self, url, json=None, timeout=None):
        self.posted.append((url, json["method"]))
        return _Response(self.answers[url])


def _rpc(answers, endpoints):
    rpc = PrivateSendRpc(send_endpoints=endpoints)
    rpc._session = _Session(answers)
    return rpc


def test_a_send_goes_to_the_private_endpoint_only():
    rpc = _rpc({"https://private.example/1": {"result": "0xabc"}}, {"bsc": ("https://private.example/1",)})
    assert asyncio.run(rpc.send_raw("bsc", RAW)) == "0xabc"
    assert rpc._session.posted == [("https://private.example/1", "eth_sendRawTransaction")]
    assert rpc.sent_via == [("bsc", "https://private.example/1")]


def test_a_failing_private_endpoint_passes_it_to_the_next_private_one_not_the_public_mempool():
    rpc = _rpc({"https://p/1": ConnectionError("down"), "https://p/2": {"result": "0xdef"}},
               {"bsc": ("https://p/1", "https://p/2")})
    assert asyncio.run(rpc.send_raw("bsc", RAW)) == "0xdef"
    assert [u for u, _ in rpc._session.posted] == ["https://p/1", "https://p/2"]


def test_already_known_means_it_is_on_its_way():
    rpc = _rpc({"https://p/1": {"error": {"code": -32000, "message": "already known"}}}, {"bsc": ("https://p/1",)})
    assert asyncio.run(rpc.send_raw("bsc", RAW)) == transaction_hash(RAW)


def test_every_private_endpoint_refusing_is_an_error_not_a_silent_public_send():
    rpc = _rpc({"https://p/1": {"error": {"code": -32000, "message": "nonce too low"}}}, {"bsc": ("https://p/1",)})
    with pytest.raises(RpcUnavailable, match="no private endpoint"):
        asyncio.run(rpc.send_raw("bsc", RAW))


def test_a_chain_with_no_private_endpoint_named_is_refused():
    rpc = _rpc({}, {"bsc": ("https://p/1",)})
    with pytest.raises(UnsafePlan, match="public mempool"):
        asyncio.run(rpc.send_raw("ethereum", RAW))


def test_reads_never_go_to_the_private_endpoint(monkeypatch):
    rpc = _rpc({}, {"bsc": ("https://p/1",)})
    seen = []

    async def fake_post(chain, payload):
        seen.append((chain, payload["method"]))
        return {"result": "0x1"}

    monkeypatch.setattr(rpc, "_post", fake_post)
    assert asyncio.run(rpc.nonce("bsc", "0x" + "00" * 20)) == 1
    assert seen == [("bsc", "eth_getTransactionCount")]
    assert rpc._session.posted == []


# -- the route is checked before anything is signed or recorded -----------------------------

from arbsim.live.evm_trade import CHAIN_IDS  # noqa: E402

from .test_evm_trade import FakeRpc  # noqa: E402
from .test_live_post_broadcast import _audit, _plan, _rails, _trader  # noqa: E402


class _RoutedRpc(FakeRpc):
    """A fake chain behind a private sender with a route table."""

    def __init__(self, routes, chain_ids=None, **answers):
        super().__init__(**answers)
        self.private = PrivateSendRpc(send_endpoints=routes)
        self.private._session = _Session(chain_ids or {})

    async def check_send_route(self, chain, expected):
        await self.private.check_send_route(chain, expected)


def test_an_armed_swap_on_a_chain_with_no_private_route_is_refused_before_the_audit_log(tmp_path):
    rails = _rails(tmp_path)
    rpc = _RoutedRpc({"ethereum": ("https://p/eth",)}, simulated=1000 * 10**18)
    trader = _trader(rpc, rails)
    with pytest.raises(UnsafePlan, match="public mempool"):
        asyncio.run(trader.execute(_plan()))
    assert rpc.sent == []
    assert _audit(rails) == []  # no intent: nothing was, or will be thought to have been, sent


def test_a_private_endpoint_serving_another_chain_is_refused():
    rpc = PrivateSendRpc(send_endpoints={"bsc": ("https://p/1",)})
    rpc._session = _Session({"https://p/1": {"result": "0x1"}})
    with pytest.raises(UnsafePlan, match="serves chain 1"):
        asyncio.run(rpc.check_send_route("bsc", CHAIN_IDS["bsc"]))


def test_a_relay_that_answers_no_reads_is_noted_and_allowed():
    rpc = PrivateSendRpc(send_endpoints={"bsc": ("https://p/1",)})
    rpc._session = _Session({"https://p/1": {"error": {"code": -32601, "message": "method not found"}}})
    asyncio.run(rpc.check_send_route("bsc", CHAIN_IDS["bsc"]))
    assert rpc.send_checked["https://p/1"] == "chain id not answered"
    rpc._session = _Session({"https://p/1": {"result": "0x38"}})
    rpc.send_checked.clear()
    asyncio.run(rpc.check_send_route("bsc", CHAIN_IDS["bsc"]))
    assert rpc.send_checked["https://p/1"] == "chain id matches"


def test_public_on_purpose_needs_no_check():
    rpc = PrivateSendRpc(send_endpoints={"base": (PrivateSendRpc.PUBLIC_SEND,)})
    asyncio.run(rpc.check_send_route("base", CHAIN_IDS["base"]))
