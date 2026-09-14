"""Why did a gap survive twenty-four hours without closing?

The day-one run booked $168 on GIGGLE -- 76% of all taker profit -- from a
gap whose ``opportunity_rate`` was 100%: it cleared cost in every one of
4,318 cycles and never once closed.  DEUS and TUT have the same shape.  A
326 bp dislocation that survives a full day on a BSC token with $91k of CEX
volume is not an uncontested opportunity; every arbitrage bot on that chain
would have taken it within minutes.  Something is making it uncapturable,
and until we know what, the $168 cannot be counted.

Four ways a gap becomes uncapturable, checked cheapest first:

1. *Identity.*  The pool's token is not the token KuCoin settles, or the
   decimals differ.  That would make the entire comparison meaningless, so
   it is ruled out before anything else.

2. *Transfer tax.*  A fee-on-transfer token delivers less than the constant
   product predicts, so the quoted price and the executable price differ
   permanently and in our favour on paper.  This is the prime suspect on
   PancakeSwap, where taxed tokens are common.

3. *Movement.*  If KuCoin has suspended deposits or withdrawals for the
   token on that chain, the legs cannot be connected at any price.  The
   simulator checks withdrawal; a suspended *deposit* blocks the cycle just
   as completely and is not currently checked at all.

4. *Persistence.*  A gap still standing days later was never an arbitrage
   opportunity.  One that has since closed was at least real while it
   lasted.  This is the empirical tiebreak when 1-3 come back clean.

AERO and VIRTUAL are included as controls.  They behaved normally in the
run, so whatever this reports for them is the shape of a clean result.

Nothing here trades, and nothing in ``arbsim`` is modified.  Run it with:

    python -m scripts.verify_persistent_gap
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.exchanges.evm_rpc import (
    EvmRpcClient,
    decode_address,
    decode_reserves,
    decode_uint,
)
from arbsim.exchanges.http import HttpClient
from arbsim.exchanges.kucoin import KuCoinClient

# Pool addresses taken verbatim from runs/day1/report.json, so this checks
# the pools that actually traded rather than a pool of the same name.
SUSPECTS = [
    # token, chain, pair address, booked $, mean edge bp, opportunity rate
    ("GIGGLE", "bsc", "0xd6B652AECB704b0AEBEc6317315afb90ba641d57", 168.26, 326.2, 1.00),
    ("DEUS", "base", "0x3E97c5EC8c73e7d566aCA606472141a9b9a8C1Fa", 22.52, 83.3, 0.33),
    ("TUT", "bsc", "0x6dAfBf0AB4FD72e2a5C0Ad5a1ED277d3bf8a8d1f", 21.63, 40.0, 0.30),
    ("VIRTUAL", "base", "0x21594b992F68495dD28d605834b58889d0a727c7", 17.46, 58.0, 0.68),
    ("AERO", "base", "0x7f670f78B17dEC44d5Ef68a48740b6f8849cc2e6", 2.85, 37.0, 0.39),
]

SELECTOR_NAME = "0x06fdde03"
SELECTOR_SYMBOL = "0x95d89b41"
SELECTOR_DECIMALS = "0x313ce567"
SELECTOR_TOKEN0 = "0x0dfe1681"
SELECTOR_TOKEN1 = "0xd21220a7"
SELECTOR_GET_RESERVES = "0x0902f1ac"

# View functions that taxed tokens commonly expose.  A non-zero return from
# any of them is strong evidence of a transfer fee.  Absence is weaker
# evidence of its absence -- a tax can be implemented without a public
# getter -- which is why check 4 exists.
TAX_SIGNATURES = (
    "_taxFee()",
    "taxFee()",
    "_liquidityFee()",
    "liquidityFee()",
    "buyTax()",
    "sellTax()",
    "buyTotalFees()",
    "sellTotalFees()",
    "totalFees()",
    "_totalFees()",
    "marketingFee()",
    "swapFee()",
    "_feeRate()",
    "transferFee()",
)


def keccak256(data: bytes) -> bytes:
    """Keccak-256, as Ethereum uses it (not NIST SHA3-256)."""
    try:
        from eth_hash.auto import keccak

        return keccak(data)
    except ImportError:
        from Crypto.Hash import keccak as _keccak

        digest = _keccak.new(digest_bits=256)
        digest.update(data)
        return digest.digest()


def selector(signature: str) -> str:
    return "0x" + keccak256(signature.encode()).hex()[:8]


def decode_string(raw: str) -> str:
    """ABI-decode a string return, tolerating bytes32-packed implementations."""
    if not raw or raw == "0x":
        return ""
    body = raw[2:]
    try:
        if len(body) >= 128:
            length = int(body[64:128], 16)
            if 0 < length <= 256 and len(body) >= 128 + length * 2:
                return bytes.fromhex(body[128 : 128 + length * 2]).decode(
                    "utf-8", "replace"
                )
        return bytes.fromhex(body[:64]).rstrip(b"\x00").decode("utf-8", "replace")
    except (ValueError, UnicodeDecodeError):
        return ""


async def call_or_none(rpc: EvmRpcClient, chain: str, to: str, data: str):
    """An absent function reverts; for a probe that is an answer, not an error."""
    try:
        return await rpc.call(chain, to, data)
    except Exception:  # noqa: BLE001 - diagnostic probe
        return None


async def inspect_pool(rpc: EvmRpcClient, token: str, chain: str, pair: str) -> dict:
    result: dict = {"token": token, "chain": chain, "pair": pair, "sides": []}

    raw0 = await call_or_none(rpc, chain, pair, SELECTOR_TOKEN0)
    raw1 = await call_or_none(rpc, chain, pair, SELECTOR_TOKEN1)
    if raw0 is None or raw1 is None:
        result["error"] = "pair does not answer token0()/token1()"
        return result
    addresses = [decode_address(raw0), decode_address(raw1)]

    reserves_raw = await call_or_none(rpc, chain, pair, SELECTOR_GET_RESERVES)
    if reserves_raw:
        try:
            r0, r1, _ = decode_reserves(reserves_raw)
            result["reserves"] = (r0, r1)
        except ValueError:
            pass

    for address in addresses:
        side: dict = {"address": address}
        for label, sel in (("symbol", SELECTOR_SYMBOL), ("name", SELECTOR_NAME)):
            raw = await call_or_none(rpc, chain, address, sel)
            side[label] = decode_string(raw) if raw else "?"
        raw = await call_or_none(rpc, chain, address, SELECTOR_DECIMALS)
        side["decimals"] = decode_uint(raw) if raw else None

        taxes: dict[str, int] = {}
        for signature in TAX_SIGNATURES:
            raw = await call_or_none(rpc, chain, address, selector(signature))
            if not raw or raw == "0x":
                continue
            try:
                value = decode_uint(raw)
            except (ValueError, IndexError):
                continue
            # A plausible fee, not a coincidental return from an unrelated
            # 4-byte collision: taxes are small integers or basis points.
            if 0 < value <= 10_000:
                taxes[signature] = value
        side["taxes"] = taxes
        result["sides"].append(side)
    return result


async def main() -> int:
    config = Config()
    print("=" * 100)
    print("WHY DID THE GAP NOT CLOSE?   identity / transfer tax / movement / persistence")
    print("=" * 100)

    findings: dict[str, dict] = {}
    async with EvmRpcClient(timeout_seconds=20.0) as rpc:
        for token, chain, pair, profit, edge, opp in SUSPECTS:
            print(
                f"\n--- {token} ({chain})  booked ${profit:+.2f}  "
                f"mean edge {edge:.0f} bp  gap present in {opp:.0%} of cycles ---"
            )
            data = await inspect_pool(rpc, token, chain, pair)
            findings[token] = data
            if "error" in data:
                print(f"    {data['error']}")
                continue
            for side in data["sides"]:
                mark = "   <== TAX FUNCTION RETURNS NON-ZERO" if side["taxes"] else ""
                print(
                    f"    {side['symbol']:<12} {side['address']}  "
                    f"decimals={side['decimals']}{mark}"
                )
                for name, value in side["taxes"].items():
                    print(f"        {name} = {value}")
            if not any(side["taxes"] for side in data["sides"]):
                print("    no public tax getters returned a fee")

    print("\n" + "=" * 100)
    print("MOVEMENT: can the token actually cross between the two venues?")
    print("=" * 100)
    async with HttpClient(
        rate_per_second=config.runtime.kucoin_rate_limit_per_second,
        timeout_seconds=config.runtime.request_timeout_seconds,
    ) as http:
        kucoin = KuCoinClient(http)
        currencies = await kucoin.fetch_currencies(use_cache=False)
        tickers = await kucoin.fetch_tickers()

        for token, chain, _, _, _, _ in SUSPECTS:
            entry = currencies.get(token)
            if entry is None:
                print(f"  {token:<10} not present in KuCoin currency table")
                continue
            print(f"  {token}")
            for chain_id, chain_token in sorted(entry.tokens.items()):
                blocked = []
                if not chain_token.deposit_enabled:
                    blocked.append("DEPOSIT DISABLED")
                if not chain_token.withdrawal_enabled:
                    blocked.append("WITHDRAWAL DISABLED")
                verdict = "   <== " + " + ".join(blocked) if blocked else "open"
                print(
                    f"      chain={chain_id:<14} addr={(chain_token.address or '-')[:14]:<14}"
                    f" fee={chain_token.withdrawal_fee:<10.6g} {verdict}"
                )
            ticker = tickers.get(f"{token}-USDT") or {}
            if ticker:
                print(
                    f"      KuCoin now: bid={ticker.get('buy')} ask={ticker.get('sell')}"
                    f"  24h quote volume={ticker.get('volValue')}"
                )

    print("\n" + "=" * 100)
    print("PERSISTENCE: is the same gap still standing today?")
    print("=" * 100)
    print(
        "  Compare the KuCoin mid above against the pool price the simulator\n"
        "  would compute now.  A gap that is still ~the same size two days\n"
        "  later was never capturable; one that has closed was real but is\n"
        "  gone, and either way the $168 does not survive as a forecast."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
