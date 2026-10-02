"""Many contract reads in one ``eth_call``: Multicall3's ``aggregate3``.

The scanner reads every BSC pool every second.  One JSON-RPC request per
pool would be a hundred requests a second against public endpoints that
start refusing after a handful; a JSON-RPC batch is not answered the same
way by every node (Base's answers a batch with a single object).  Multicall3
is one contract call that makes the others inside the node and returns every
answer, so a second of the whole universe is one request, all of it read at
one block -- the block number rides along as the first call.

Multicall3 sits at the same address on every EVM chain
(https://www.multicall3.com).  ``aggregate3`` takes ``(target, allowFailure,
callData)[]`` and returns ``(success, returnData)[]``; with ``allowFailure``
set, one pool that reverts is a failed entry, not a failed second.
"""

from __future__ import annotations

from dataclasses import dataclass

MULTICALL3 = "0xcA11bde05977b3631167028862bE2a173976CA11"
SELECTOR_AGGREGATE3 = "0x82ad56cb"
"""``aggregate3((address,bool,bytes)[])``."""
SELECTOR_GET_BLOCK_NUMBER = "0x42cbb15c"
"""``getBlockNumber()`` on Multicall3: the block the whole read was made at."""

_WORD = 32


@dataclass(frozen=True)
class Call:
    """One read inside a multicall."""

    target: str
    data: str
    """Calldata, ``0x``-prefixed hex."""
    allow_failure: bool = True


def _address_word(address: str) -> bytes:
    clean = address.lower().removeprefix("0x")
    if len(clean) != 40:
        raise ValueError(f"not an address: {address!r}")
    return bytes(12) + bytes.fromhex(clean)


def _uint_word(value: int) -> bytes:
    if value < 0:
        raise ValueError("negative word")
    return value.to_bytes(_WORD, "big")


def _hex_bytes(data: str) -> bytes:
    clean = data.removeprefix("0x")
    if len(clean) % 2:
        raise ValueError(f"odd-length calldata {data!r}")
    return bytes.fromhex(clean)


def _padded(data: bytes) -> bytes:
    return data + bytes(-len(data) % _WORD)


def encode_aggregate3(calls: list[Call]) -> str:
    """ABI-encode ``aggregate3(calls)``.

    The array is dynamic and so is each element (it holds ``bytes``), so the
    array's body is a table of offsets -- each relative to the first offset
    word -- followed by the elements: target, flag, the offset of the bytes
    inside the element (always three words), their length, their padded data.
    """
    elements = []
    for call in calls:
        data = _hex_bytes(call.data)
        elements.append(
            _address_word(call.target)
            + _uint_word(1 if call.allow_failure else 0)
            + _uint_word(3 * _WORD)
            + _uint_word(len(data))
            + _padded(data)
        )
    offsets = []
    position = len(calls) * _WORD
    for element in elements:
        offsets.append(_uint_word(position))
        position += len(element)
    body = _uint_word(_WORD) + _uint_word(len(calls)) + b"".join(offsets) + b"".join(elements)
    return SELECTOR_AGGREGATE3 + body.hex()


def _word(blob: bytes, at: int) -> int:
    if at < 0 or at + _WORD > len(blob):
        raise ValueError(f"multicall answer ends before byte {at + _WORD}")
    return int.from_bytes(blob[at:at + _WORD], "big")


def decode_aggregate3(raw: str, count: int) -> list[tuple[bool, str]]:
    """``(success, returnData as 0x-hex)`` per call, in the order sent.

    Refuses an answer whose length is not the number of calls sent: an
    answer for a different request is worse than none.
    """
    blob = _hex_bytes(raw)
    array_at = _word(blob, 0)
    length = _word(blob, array_at)
    if length != count:
        raise ValueError(f"multicall answered {length} results for {count} calls")
    table = array_at + _WORD
    out: list[tuple[bool, str]] = []
    for index in range(length):
        element = table + _word(blob, table + index * _WORD)
        success = _word(blob, element) != 0
        data_at = element + _word(blob, element + _WORD)
        size = _word(blob, data_at)
        start = data_at + _WORD
        if start + size > len(blob):
            raise ValueError("multicall return data runs past the answer")
        out.append((success, "0x" + blob[start:start + size].hex()))
    return out


async def multicall(rpc, chain: str, calls: list[Call], block_tag: str = "latest",
                    ) -> tuple[int, list[tuple[bool, str]]]:
    """Every call at one block; ``(block, [(success, data), ...])``.

    ``rpc`` is an ``EvmRpcClient`` (or anything with its ``call``).  A
    transport failure raises (``RpcError``): nothing was learned about any
    of the calls, which is a different answer from one call failing.
    """
    sent = [Call(MULTICALL3, SELECTOR_GET_BLOCK_NUMBER)] + list(calls)
    raw = await rpc.call(chain, MULTICALL3, encode_aggregate3(sent), block_tag=block_tag)
    results = decode_aggregate3(raw, len(sent))
    ok, block_data = results[0]
    if not ok:
        raise ValueError("Multicall3.getBlockNumber failed inside the multicall")
    return int(block_data, 16), results[1:]
