"""What the live path puts on the wire, and where it goes when a node says no.

The review sent the trader's own ``eth_estimateGas`` payload to the first BSC
endpoint in the list and got ``cannot unmarshal non-string into Go struct
field TransactionArgs.chainId``: the payload carried JSON integers, the node
wants hex quantities, and every approval and swap was reported as "reverts on
estimate" -- a refusal, but for a reason that was not true.  The second
endpoint accepted the same payload, and the client never asked it, because
it rotates on transport errors and treats every JSON-RPC error body as the
chain's final word.

So these tests drive the real transport with a node that records every
request, and assert on the requests themselves rather than on a fake's view
of them.
"""

from __future__ import annotations

import pytest

from arbsim.exchanges.evm_rpc import EvmRpcClient, RpcReverted, RpcUnavailable
from arbsim.live.evm_trade import EvmTrader, SwapPlan
from arbsim.live.wallet import Wallet


def _live_rpc(**kwargs):
    # Imported here so the payload tests above run, and fail on their own
    # assertions, against a build that has no live transport yet.
    from arbsim.live.evm_trade import LiveRpc

    return LiveRpc(**kwargs)

TEST_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
TOKEN_IN = "0x1111111111111111111111111111111111111111"
TOKEN_OUT = "0x2222222222222222222222222222222222222222"
FACTORY = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"

QUANTITY_KEYS = {
    "chainId", "nonce", "value", "gas", "gasPrice", "maxFeePerGas",
    "maxPriorityFeePerGas", "type",
}


def _word(value: int) -> str:
    return f"{value:064x}"


class RecordingNode:
    """A node that answers by method and keeps every payload it was sent.

    Strict the way bsc-dataseed is strict: a quantity that is not a hex
    string is refused with the error that node actually returns.
    """

    def __init__(self, strict: bool = True):
        self.strict = strict
        self.payloads: list[dict] = []

    async def post(self, chain, payload):
        self.payloads.append(payload)
        method = payload["method"]
        params = payload["params"]
        if self.strict and method in ("eth_estimateGas", "eth_call"):
            for key, value in params[0].items():
                if key in QUANTITY_KEYS and not isinstance(value, str):
                    return {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "error": {
                            "code": -32602,
                            "message": "json: cannot unmarshal non-string into Go "
                            f"struct field TransactionArgs.{key} of type *hexutil.Big",
                        },
                    }
        return {"jsonrpc": "2.0", "id": 1, "result": self.answer(method, params)}

    def answer(self, method, params):
        if method == "eth_chainId":
            return "0x38"
        if method == "eth_getTransactionCount":
            return "0x7"
        if method == "eth_estimateGas":
            return "0x2bf20"
        if method == "eth_getBlockByNumber":
            return {"number": "0x10", "baseFeePerGas": "0x0"}
        if method == "eth_maxPriorityFeePerGas":
            return "0x2faf080"
        if method == "eth_gasPrice":
            return "0x2faf080"
        if method == "eth_call":
            data = params[0]["data"]
            if data.startswith("0xc45a0155"):  # factory()
                return "0x" + FACTORY.removeprefix("0x").rjust(64, "0")
            if data.startswith("0x313ce567"):  # decimals()
                return "0x" + _word(18)
            if data.startswith("0xdd62ed3e"):  # allowance
                return "0x" + _word(2**255)
            if data.startswith("0x70a08231"):  # balanceOf
                return "0x" + _word(10**24)
            # The swap simulation: the V3 swap goes out inside SwapRouter02's
            # multicall(deadline, [exactInputSingle]), which returns bytes[]
            # with one result, exactInputSingle's amountOut.
            assert data.startswith("0x5ae401dc"), data[:10]
            return "0x" + _word(0x20) + _word(1) + _word(0x20) + _word(32) + _word(10**18)
        raise AssertionError(f"unexpected method {method}")


def _plan(**overrides) -> SwapPlan:
    base = dict(
        chain="bsc",
        dex="pancakeswap",
        kind="v3",
        token_in=TOKEN_IN,
        token_out=TOKEN_OUT,
        amount_in_raw=10**18,
        min_out_raw=995 * 10**15,
        quoted_out_raw=10**18,
        recipient=TEST_ADDRESS,
        fee_bps=1.0,
        pool_factory=FACTORY,
        quote_token=TOKEN_IN,
        quote_usd=1.0,
    )
    base.update(overrides)
    return SwapPlan(**base)


def _numbers_in(value, path="params"):
    """Every JSON number anywhere inside ``value``, with where it sits."""
    if isinstance(value, bool):
        return []
    if isinstance(value, (int, float)):
        return [(path, value)]
    if isinstance(value, dict):
        found = []
        for key, inner in value.items():
            found.extend(_numbers_in(inner, f"{path}.{key}"))
        return found
    if isinstance(value, (list, tuple)):
        found = []
        for index, inner in enumerate(value):
            found.extend(_numbers_in(inner, f"{path}[{index}]"))
        return found
    return []


def _client(node: RecordingNode) -> EvmRpcClient:
    """The shared client: the payload's shape is the trader's job, whatever
    transport carries it."""
    client = EvmRpcClient()
    client._post = node.post
    return client


class TestEveryQuantityIsHex:
    @pytest.mark.asyncio
    async def test_every_numeric_field_sent_to_the_node_is_a_hex_string(self):
        """JSON-RPC quantities are hex strings; a JSON integer is refused by
        the first BSC endpoint in the list, so nothing could ever be sent."""
        node = RecordingNode(strict=False)
        trader = EvmTrader(
            rpc=_client(node),
            wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=False,
        )
        await trader.execute(_plan(), notional_usd=1.0)

        assert any(p["method"] == "eth_estimateGas" for p in node.payloads)
        offenders = [
            (payload["method"], where, value)
            for payload in node.payloads
            for where, value in _numbers_in(payload["params"])
        ]
        assert offenders == []
        for payload in node.payloads:
            for param in payload["params"]:
                if isinstance(param, dict):
                    for key in QUANTITY_KEYS & set(param):
                        assert str(param[key]).startswith("0x"), (payload["method"], key)

    @pytest.mark.asyncio
    async def test_the_estimate_carries_no_chain_id_or_nonce(self):
        """Neither is part of what is being estimated, and each is one more
        field a strict node can refuse to parse."""
        node = RecordingNode(strict=False)
        trader = EvmTrader(
            rpc=_client(node),
            wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=False,
        )
        await trader.execute(_plan(), notional_usd=1.0)
        estimates = [p["params"][0] for p in node.payloads if p["method"] == "eth_estimateGas"]
        assert estimates
        for estimate in estimates:
            assert "chainId" not in estimate
            assert "nonce" not in estimate
            assert estimate["from"].lower() == TEST_ADDRESS.lower()
            assert estimate["value"] == "0x0"

    @pytest.mark.asyncio
    async def test_a_strict_node_now_estimates_the_swap(self):
        """The failure the review hit, end to end: the strict node answers."""
        node = RecordingNode(strict=True)
        trader = EvmTrader(
            rpc=_client(node),
            wallet=Wallet(address=TEST_ADDRESS, _private_key=TEST_KEY),
            armed=False,
        )
        result = await trader.execute(_plan(), notional_usd=1.0)
        assert "estimate" not in result.reason
        assert result.reason == "not armed"


class TwoEndpointNode:
    """Two endpoints, each with its own script of answers."""

    def __init__(self, first: dict, second: dict):
        self.answers = {"https://first.test": first, "https://second.test": second}
        self.asked: list[str] = []

    def install(self, client: EvmRpcClient) -> EvmRpcClient:
        node = self

        class _Response:
            def __init__(self, body):
                self.body = body
                self.status = 200

            async def json(self, content_type=None):
                return self.body

        class _Context:
            def __init__(self, url):
                self.url = url

            async def __aenter__(self):
                node.asked.append(self.url)
                return _Response(node.answers[self.url])

            async def __aexit__(self, *exc):
                return False

        class _Session:
            def post(self, url, json=None):
                return _Context(url)

        client._session = _Session()
        return client


UNMARSHAL = {
    "jsonrpc": "2.0",
    "id": 1,
    "error": {"code": -32602, "message": "json: cannot unmarshal non-string into Go value"},
}
REVERTED = {
    "jsonrpc": "2.0",
    "id": 1,
    "error": {"code": 3, "message": "execution reverted: Transaction too old"},
}
GAS = {"jsonrpc": "2.0", "id": 1, "result": "0x5dbe"}

ENDPOINTS = {"bsc": ("https://first.test", "https://second.test")}


class TestAnErrorBodyFailsOverToTheNextEndpoint:
    @pytest.mark.asyncio
    async def test_a_node_that_refuses_the_request_is_skipped(self):
        """A parse error is the endpoint's opinion of our JSON, not the
        chain's opinion of our transaction, so the next endpoint is asked."""
        node = TwoEndpointNode(first=UNMARSHAL, second=GAS)
        client = node.install(_live_rpc(endpoints=ENDPOINTS))
        gas = await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})
        assert gas == 0x5DBE
        assert node.asked == ["https://first.test", "https://second.test"]

    @pytest.mark.asyncio
    async def test_the_endpoint_that_answered_is_tried_first_next_time(self):
        node = TwoEndpointNode(first=UNMARSHAL, second=GAS)
        client = node.install(_live_rpc(endpoints=ENDPOINTS))
        await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})
        node.asked.clear()
        await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})
        assert node.asked == ["https://second.test"]

    @pytest.mark.asyncio
    async def test_a_revert_is_an_answer_and_is_not_asked_again(self):
        """Every honest node runs the same EVM: asking another one about a
        revert only repeats it, and doubles the load on a throttled route."""
        node = TwoEndpointNode(first=REVERTED, second=GAS)
        client = node.install(_live_rpc(endpoints=ENDPOINTS))
        with pytest.raises(RpcReverted, match="Transaction too old"):
            await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})
        assert node.asked == ["https://first.test"]

    @pytest.mark.asyncio
    async def test_when_every_endpoint_refuses_nothing_was_learned(self):
        node = TwoEndpointNode(first=UNMARSHAL, second=UNMARSHAL)
        client = node.install(_live_rpc(endpoints=ENDPOINTS))
        with pytest.raises(RpcUnavailable):
            await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})

    @pytest.mark.asyncio
    async def test_the_shared_client_keeps_its_own_rule(self):
        """The simulator's probes read an error body as a definite answer
        (no such function); only the live transport fails over on one."""
        node = TwoEndpointNode(first=UNMARSHAL, second=GAS)
        client = node.install(EvmRpcClient(endpoints=ENDPOINTS))
        with pytest.raises(RpcReverted):
            await client.estimate_gas("bsc", {"from": TEST_ADDRESS, "to": TOKEN_IN})
        assert node.asked == ["https://first.test"]
