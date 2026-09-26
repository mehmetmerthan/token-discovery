"""Unarmed, does anything reach a write endpoint?  Where can a credential surface?

Offline.  The EVM side drives the real ``LiveRpc`` dispatch (``send_raw`` ->
``_result`` -> ``_post``) with ``_post`` replaced by a recorder, and the only
endpoint configured is ``https://nowhere.invalid``; the aiohttp session is
never opened, so the real ``_post`` would raise even if it were reached.
The KuCoin side uses a fake session that records every request.  The EVM
key is Hardhat's public account #0; the KuCoin credentials are dummy
strings.  Nothing is armed; no environment variable is read.

Run:  venv/Scripts/python.exe -B audit3/review/live/repro_unarmed_and_secrets.py
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import sys
import tempfile
import time
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.live.credentials import KuCoinCredentials  # noqa: E402
from arbsim.live.evm_trade import (  # noqa: E402
    SELECTOR_MULTICALL_DEADLINE,
    EvmTrader,
    LiveRpc,
    SwapPlan,
)
from arbsim.live.kucoin_trade import KuCoinTrader, SymbolRules, sign_request  # noqa: E402
from arbsim.live.safety import SafetyRails  # noqa: E402
from arbsim.live.wallet import Wallet  # noqa: E402

HARDHAT_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
HARDHAT_ADDRESS = "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
TOKEN_IN = "0x55d398326f99059ff775485246999027b3197955"  # BSC USDT (address only)
TOKEN_OUT = "0xa3cfb853339b77f385b994799b015cb04b208fe6"  # POP on BSC (address only)
FACTORY = "0x0bfbcf9fa4f9c56b0f40a671ad40e0805a091865"  # PancakeSwap V3 factory

DUMMY_KEY = "DUMMYAPIKEY7f3a"
DUMMY_SECRET = "DUMMYSECRET9b1c"
DUMMY_PASS = "DUMMYPASS44e2"

LOG: list[str] = []


class Collect(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        LOG.append(record.getMessage())


def word(value: int) -> str:
    return f"{value:064x}"


class RecordingNode:
    """Answers the read methods the trader uses; records every method."""

    def __init__(self, allowance: int) -> None:
        self.allowance = allowance
        self.methods: list[str] = []

    async def post(self, chain: str, payload: dict) -> dict:
        method = payload["method"]
        self.methods.append(method)
        params = payload["params"]
        if method == "eth_sendRawTransaction":
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -1, "message": "recorder refuses"}}
        if method == "eth_chainId":
            result = "0x38"
        elif method == "eth_getTransactionCount":
            result = "0x7"
        elif method == "eth_estimateGas":
            result = hex(180_000)
        elif method == "eth_getBlockByNumber":
            result = {"baseFeePerGas": "0x0", "number": "0x1"}
        elif method == "eth_maxPriorityFeePerGas":
            result = hex(10**8)  # 0.1 gwei
        elif method == "eth_gasPrice":
            result = hex(10**8)
        elif method == "eth_getTransactionReceipt":
            result = None
        elif method == "eth_call":
            data = params[0]["data"]
            if data.startswith(SELECTOR_MULTICALL_DEADLINE):
                # bytes[] with one element: amountOut = 1.0e21
                inner = word(10**21)
                result = "0x" + word(0x20) + word(1) + word(0x20) + word(32) + inner
            elif data.startswith("0xc45a0155"):
                result = "0x" + FACTORY[2:].rjust(64, "0")
            elif data.startswith("0xdd62ed3e"):
                result = "0x" + word(self.allowance)
            elif data.startswith("0x70a08231"):
                result = "0x" + word(10**24)
            elif data.startswith("0x313ce567"):
                result = "0x" + word(18)
            else:
                return {"jsonrpc": "2.0", "id": 1, "error": {"code": 3, "message": "execution reverted"}}
        else:
            return {"jsonrpc": "2.0", "id": 1, "error": {"code": -32601, "message": "no such method"}}
        return {"jsonrpc": "2.0", "id": 1, "result": result}


class RecordingWallet:
    """A real Wallet, with every signed payload kept so it can be searched for."""

    def __init__(self, inner: Wallet) -> None:
        self.inner = inner
        self.address = inner.address
        self.signed: list[str] = []

    def sign_transaction(self, transaction: dict) -> str:
        raw = self.inner.sign_transaction(transaction)
        self.signed.append(raw)
        return raw


def plan(token_in: str | None = None) -> SwapPlan:
    from eth_utils import to_checksum_address

    return SwapPlan(
        chain="bsc", dex="pancakeswap", kind="v3",
        token_in=token_in or to_checksum_address(TOKEN_IN), token_out=to_checksum_address(TOKEN_OUT),
        amount_in_raw=50 * 10**18, min_out_raw=995 * 10**18, quoted_out_raw=1000 * 10**18,
        recipient=HARDHAT_ADDRESS, fee_bps=1.0, pool_factory=FACTORY,
        quote_token=TOKEN_IN, quote_usd=1.0,
    )


def rpc_with(node: RecordingNode) -> LiveRpc:
    rpc = LiveRpc(endpoints={"bsc": ("https://nowhere.invalid",)})
    rpc._post = node.post  # instance attribute: the class's _post is never reached
    return rpc


def leaks(texts: dict[str, str], needles: dict[str, str]) -> list[str]:
    found = []
    for where, text in texts.items():
        for name, needle in needles.items():
            if needle and needle.lower() in text.lower():
                found.append(f"{name} in {where}")
    return found


async def evm_side() -> None:
    print("EVM: unarmed EvmTrader.execute() and cancel() through the real LiveRpc dispatch")
    key_hex = HARDHAT_KEY[2:]
    for allowance, label in ((2**255, "allowance in place"), (0, "no allowance")):
        node = RecordingNode(allowance)
        wallet = RecordingWallet(Wallet(address=HARDHAT_ADDRESS, _private_key=HARDHAT_KEY))
        with tempfile.TemporaryDirectory() as scratch:
            rails = SafetyRails(Path(scratch), armed=False)
            trader = EvmTrader(rpc=rpc_with(node), wallet=wallet, rails=rails, armed=False)
            result = await trader.execute(plan(), notional_usd=50.0)
            audit = (Path(scratch) / "audit.jsonl")
            audit_text = audit.read_text(encoding="utf-8") if audit.exists() else ""
            booked = rails.exposure.orders_placed
        sends = node.methods.count("eth_sendRawTransaction")
        print(f"  [{label}] reason={result.reason!r} sent={result.sent} unknown={result.unknown}")
        print(f"      RPC methods: {sorted(set(node.methods))}")
        print(f"      eth_sendRawTransaction payloads: {sends}; transactions signed: {len(wallet.signed)}; "
              f"rails orders booked: {booked}; audit lines: {len(audit_text.splitlines())}")
        texts = {
            "SwapResult repr": repr(result),
            "rehearsed json": json.dumps(result.rehearsed, default=str),
            "logs": "\n".join(LOG),
            "audit log": audit_text,
        }
        needles = {"private key": key_hex}
        needles.update({f"signed tx #{i}": raw.removeprefix("0x") for i, raw in enumerate(wallet.signed)})
        print(f"      key / signed bytes found in result, rehearsal, logs, audit: {leaks(texts, needles) or 'none'}")

    node = RecordingNode(2**255)
    trader = EvmTrader(rpc=rpc_with(node), wallet=Wallet(address=HARDHAT_ADDRESS, _private_key=HARDHAT_KEY),
                       armed=False)
    cancelled = await trader.cancel("bsc", 7, {"gasPrice": 10**8})
    print(f"  [cancel] reason={cancelled.reason!r}; eth_sendRawTransaction payloads: "
          f"{node.methods.count('eth_sendRawTransaction')}")

    # An all-lowercase token address: wallet.check_transaction accepts it, the
    # signer refuses it, and the approval raises before anything is sent.
    node = RecordingNode(0)
    trader = EvmTrader(rpc=rpc_with(node), wallet=Wallet(address=HARDHAT_ADDRESS, _private_key=HARDHAT_KEY),
                       armed=False)
    try:
        outcome = await trader.execute(plan(token_in=TOKEN_IN), notional_usd=50.0)
        print(f"  [lowercase token_in, approval needed] returned {outcome.reason!r}")
    except Exception as exc:  # noqa: BLE001 - the point is what escapes
        print(f"  [lowercase token_in, approval needed] execute() RAISED {type(exc).__name__}: {exc}; "
              f"eth_sendRawTransaction payloads: {node.methods.count('eth_sendRawTransaction')}")


class FakeResponse:
    def __init__(self, payload: dict) -> None:
        self.status = 200
        self._payload = payload

    async def json(self, content_type=None):
        return self._payload

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class RecordingSession:
    def __init__(self) -> None:
        self.requests: list[tuple[str, str, bool]] = []

    def request(self, method, url, data=None, headers=None):
        self.requests.append((method, url.replace("https://api.kucoin.com", ""), bool(headers)))
        return FakeResponse({"code": "200000", "data": {"id": "x", "isActive": False, "dealSize": "0",
                                                        "dealFunds": "0", "fee": "0"}})


async def kucoin_side() -> None:
    print("\nKuCoin: unarmed KuCoinTrader with a recording session (dummy credentials)")
    creds = KuCoinCredentials(key=DUMMY_KEY, secret=DUMMY_SECRET, passphrase=DUMMY_PASS)
    session = RecordingSession()
    with tempfile.TemporaryDirectory() as scratch:
        rails = SafetyRails(Path(scratch), armed=False)
        cex = KuCoinTrader(session, creds, armed=False, rails=rails)
        cex._rules["POP-USDT"] = SymbolRules(
            symbol="POP-USDT", base_currency="POP", quote_currency="USDT",
            base_increment=Decimal("1"), quote_increment=Decimal("0.000001"),
            price_increment=Decimal("0.0000001"), base_min_size=Decimal("1"),
            quote_min_size=Decimal("0.1"), min_funds=Decimal("0.1"), enable_trading=True,
            fetched_at=time.time(),
        )
        order = await cex.place_limit_ioc("POP-USDT", "sell", "25000", "0.0019", client_id="a" * 32)
        print(f"  place_limit_ioc: dry={order.dry} order_id={order.order_id!r}; "
              f"session requests after it: {session.requests}; dry_requests={cex.dry_requests}, "
              f"requests_sent={cex.requests_sent}; rails orders booked={rails.exposure.orders_placed}")
        await cex.order_status("abc123")
        print(f"  order_status (a signed GET) is transmitted unarmed: {session.requests[-1]}")

    signed = sign_request(creds, "POST", "/api/v1/orders", order.request.body, 1)
    headers = order.request.headers
    needles = {
        "API key": DUMMY_KEY,
        "API secret": DUMMY_SECRET,
        "passphrase": DUMMY_PASS,
        "KC-API-SIGN value": headers["KC-API-SIGN"],
        "signed passphrase (KC-API-PASSPHRASE)": headers["KC-API-PASSPHRASE"],
    }
    preview = {"dry": order.dry, "method": order.request.method, "endpoint": order.request.endpoint,
               "body": order.request.body}  # what live_once.py:549 prints and logs
    texts = {
        "repr(order)": repr(order),
        "str(order.request)": str(order.request),
        "repr(credentials)": repr(creds),
        "live_once hedge_preview": json.dumps(preview),
        "logs": "\n".join(LOG),
        "json(asdict(order))": json.dumps(dataclasses.asdict(order), default=str),
        "json(asdict(credentials))": json.dumps(dataclasses.asdict(creds), default=str),
    }
    print("  where each credential or credential-derived value appears:")
    for where, text in texts.items():
        hits = [name for name, needle in needles.items() if needle.lower() in text.lower()]
        print(f"    {where:<28} {', '.join(hits) or 'nothing'}")
    print(f"  repr(credentials) = {creds!r}")
    print(f"  signed passphrase is the same on every request: "
          f"{signed.headers['KC-API-PASSPHRASE'] == headers['KC-API-PASSPHRASE']}")


async def main() -> int:
    handler = Collect()
    logging.getLogger().addHandler(handler)
    logging.getLogger().setLevel(logging.DEBUG)
    await evm_side()
    await kucoin_side()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
