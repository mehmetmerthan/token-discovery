"""Shared helpers for the on-chain speed study (audit2/study_onchain).

Read-only: JSON-RPC over urllib, no signing, no keys, no web3 dependency.
Rate-limited per endpoint (default one request every 0.5 s = 2 req/s).
"""
import json
import time
import threading
import urllib.request
import urllib.error

from eth_utils import keccak, to_checksum_address

RPCS = [
    "https://bsc-dataseed.binance.org",
    "https://bsc-dataseed1.defibit.io",
    "https://bsc-rpc.publicnode.com",
]

POOLS = {
    # symbol: (pool address, KuCoin symbol)
    "POP":  ("0xE5ce5bc4785CD2a246151364f5A190ceE3FDb142", "POP-USDT"),
    "HANA": ("0xd21bc2291C1aeF340f5265E257B18aa5dafed759", "HANA-USDT"),
    "UB":   ("0x916F992Df86795F24de6C268CFB9031fBB1155da", "UB-USDT"),
    "AKE":  ("0x4D3bF29Ba30f8Bfe4624e7678709afA195689c5D", "AKE-USDT"),
}

USDT = "0x55d398326f99059fF775485246999027B3197955".lower()
USDC = "0x8AC76a51cc950d9822D68b83fE1Ad97B32Cd580d".lower()
WBNB = "0xbb4CdB9CBd36B01bD1cBaEBF2De08d9173bc095c".lower()

TOPIC_V3_SWAP_UNI = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24)").hex()
TOPIC_V3_SWAP_PCS = "0x" + keccak(text="Swap(address,address,int256,int256,uint160,uint128,int24,uint128,uint128)").hex()
TOPIC_V2_SWAP = "0x" + keccak(text="Swap(address,uint256,uint256,uint256,uint256,address)").hex()

SEL = {
    "token0": "0x0dfe1681",
    "token1": "0xd21220a7",
    "fee": "0xddca3f43",
    "decimals": "0x313ce567",
    "slot0": "0x3850c7bd",
    "liquidity": "0x1a686502",
    "getReserves": "0x0902f1ac",
    "symbol": "0x95d89b41",
}

# Known contracts on BSC (labels only; anything not here is "unlabelled").
KNOWN = {
    "0x13f4ea83d0bd40e75c8222255bc855a974568dd4": "PancakeSwap SmartRouter (V3)",
    "0x1b81d678ffb9c0263b24a97847620c99d213eb14": "PancakeSwap V3 SwapRouter",
    "0x1a0a18ac4becddbd6389559687d1a73d8927e416": "PancakeSwap UniversalRouter",
    "0xd9c500dff816a1da21a48a732d3498bf09dc9aeb": "PancakeSwap UniversalRouter v2",
    "0x10ed43c718714eb63d5aa57b78b54704e256024e": "PancakeSwap V2 Router",
    "0x46a15b0b27311cedf172ab29e4f4766fbe7f4364": "PancakeSwap V3 PositionManager",
    "0x111111125421ca6dc452d289314280a0f8842a65": "1inch AggregationRouter v6",
    "0x1111111254eeb25477b68fb85ed929f73a960582": "1inch AggregationRouter v5",
    "0x6131b5fae19ea4f9d964eac0408e4408b66337b5": "KyberSwap MetaAggregationRouter v2",
    "0x89b8aa89fdd0507a99d334cbe3c808fafc7d850e": "Odos Router v2",
    "0x9aed3a8896a85fe9a8cac52c9b402d092e629ef7": "OKX DEX Router",
    "0x8b4fb4b2a6f3ea3f6e0b8e1bda3f6a8e7c2b3c5f": "unknown",
    "0xb300000b72deaeb607a12d5f54773d1c19c7028d": "Binance Wallet / Binance DEX aggregator",
    "0x1de460f363af910f51726def188f9004276bf4bc": "MetaMask Swap Router",
    "0x881d40237659c251811cec9c364ef91dc08d300c": "MetaMask Swap Router (old)",
    "0x6a000f20005980200259b80c5102003040001068": "ParaSwap Augustus v6.2",
    "0x0000000000001ff3684f28c67538d4d072c22734": "0x AllowanceHolder",
    "0xdef1c0ded9bec7f1a1670819833240f027b25eff": "0x Exchange Proxy",
    "0x4dae2f939acf50408e13d58534ff8c2776d45265": "PancakeSwap V3 Quoter",
}


def rpc_body(method, params, id_=1):
    return {"jsonrpc": "2.0", "id": id_, "method": method, "params": params}


class Endpoint:
    """One JSON-RPC endpoint with a minimum spacing between requests."""

    def __init__(self, url, min_interval=0.5, timeout=20):
        self.url = url
        self.min_interval = min_interval
        self.timeout = timeout
        self._lock = threading.Lock()
        self._last = 0.0
        self.calls = 0
        self.errors = 0

    def _wait(self):
        with self._lock:
            now = time.monotonic()
            wait = self._last + self.min_interval - now
            if wait > 0:
                time.sleep(wait)
            self._last = time.monotonic()

    def _post(self, payload):
        data = json.dumps(payload).encode()
        req = urllib.request.Request(
            self.url, data=data,
            headers={"Content-Type": "application/json", "User-Agent": "audit2-study-onchain/1.0"},
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return json.load(r)

    def call(self, method, params, retries=4):
        last_exc = None
        for attempt in range(retries):
            self._wait()
            self.calls += 1
            try:
                out = self._post(rpc_body(method, params))
                if "error" in out:
                    raise RuntimeError(f"{method}: {out['error']}")
                return out["result"]
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                last_exc = e
                time.sleep(1.0 * (attempt + 1))
        raise last_exc

    def batch(self, calls, retries=4):
        """calls: list of (method, params). Returns list of results (None on per-item error)."""
        if not calls:
            return []
        payload = [rpc_body(m, p, i) for i, (m, p) in enumerate(calls)]
        last_exc = None
        for attempt in range(retries):
            self._wait()
            self.calls += 1
            try:
                out = self._post(payload)
                if isinstance(out, dict):
                    raise RuntimeError(f"batch rejected: {out}")
                res = [None] * len(calls)
                for item in out:
                    i = item.get("id")
                    if isinstance(i, int) and 0 <= i < len(calls):
                        res[i] = item.get("result") if "error" not in item else {"__error__": item["error"]}
                return res
            except Exception as e:  # noqa: BLE001
                self.errors += 1
                last_exc = e
                time.sleep(1.0 * (attempt + 1))
        raise last_exc


def hex_to_int(h):
    return int(h, 16)


def to_signed(v, bits):
    if v >= 1 << (bits - 1):
        v -= 1 << bits
    return v


def word(data_hex, i):
    """i-th 32-byte word of ABI data (data_hex with 0x prefix)."""
    s = data_hex[2:]
    return int(s[i * 64:(i + 1) * 64], 16)


def decode_v3_swap(data_hex):
    amount0 = to_signed(word(data_hex, 0), 256)
    amount1 = to_signed(word(data_hex, 1), 256)
    sqrt_price = word(data_hex, 2)
    liquidity = word(data_hex, 3)
    tick = to_signed(word(data_hex, 4), 256)  # int24 is sign-extended to the 256-bit word
    return amount0, amount1, sqrt_price, liquidity, tick


def decode_v2_swap(data_hex):
    return tuple(word(data_hex, i) for i in range(4))


def topic_addr(t):
    return "0x" + t[-40:]


def sqrt_to_price(sqrt_price_x96, dec0, dec1):
    """token1 per token0, decimal-adjusted."""
    p = (sqrt_price_x96 / (1 << 96)) ** 2
    return p * (10 ** (dec0 - dec1))


def pool_metadata(ep, pools=POOLS):
    """token0/token1/fee/decimals for every pool in one batch; returns dict."""
    calls = []
    order = []
    for sym, (addr, _) in pools.items():
        for name in ("token0", "token1", "fee"):
            calls.append(("eth_call", [{"to": addr, "data": SEL[name]}, "latest"]))
            order.append((sym, name))
    res = ep.batch(calls)
    meta = {sym: {"pool": addr, "kucoin": ks} for sym, (addr, ks) in pools.items()}
    for (sym, name), r in zip(order, res):
        if name in ("token0", "token1"):
            meta[sym][name] = topic_addr(r).lower()
        else:
            meta[sym][name] = hex_to_int(r)
    # decimals + symbols of the tokens
    toks = sorted({m["token0"] for m in meta.values()} | {m["token1"] for m in meta.values()})
    calls = []
    for t in toks:
        calls.append(("eth_call", [{"to": t, "data": SEL["decimals"]}, "latest"]))
        calls.append(("eth_call", [{"to": t, "data": SEL["symbol"]}, "latest"]))
    res = ep.batch(calls)
    tokinfo = {}
    for i, t in enumerate(toks):
        dec = hex_to_int(res[2 * i])
        symhex = res[2 * i + 1]
        try:
            raw = bytes.fromhex(symhex[2:])
            if len(raw) > 64:
                ln = int.from_bytes(raw[32:64], "big")
                s = raw[64:64 + ln].decode("utf-8", "replace")
            else:
                s = raw.rstrip(b"\x00").decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            s = "?"
        tokinfo[t] = {"decimals": dec, "symbol": s}
    for m in meta.values():
        m["dec0"] = tokinfo[m["token0"]]["decimals"]
        m["dec1"] = tokinfo[m["token1"]]["decimals"]
        m["sym0"] = tokinfo[m["token0"]]["symbol"]
        m["sym1"] = tokinfo[m["token1"]]["symbol"]
        # which side is the traded token, which is the quote
        quote_side = 1 if m["token1"] in (USDT, USDC, WBNB) else 0
        m["quote_side"] = quote_side
        m["quote_symbol"] = m["sym1"] if quote_side == 1 else m["sym0"]
    return meta


def token_price_from_sqrt(m, sqrt_price_x96):
    """Price of the traded token in units of the pool's quote token."""
    p10 = sqrt_to_price(sqrt_price_x96, m["dec0"], m["dec1"])  # token1 per token0
    return p10 if m["quote_side"] == 1 else 1.0 / p10


def decode_slot0(result_hex):
    sqrt_price = word(result_hex, 0)
    tick = to_signed(word(result_hex, 1), 256)  # int24 sign-extended to the word
    return sqrt_price, tick


def label(addr):
    a = addr.lower()
    return KNOWN.get(a, "")


def cks(addr):
    try:
        return to_checksum_address(addr)
    except Exception:  # noqa: BLE001
        return addr
