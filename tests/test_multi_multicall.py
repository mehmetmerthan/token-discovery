"""Multicall3: the encoding the node reads and the answer it returns."""

from __future__ import annotations

import asyncio

import pytest

from arbsim.multi.multicall import (
    MULTICALL3,
    SELECTOR_AGGREGATE3,
    SELECTOR_GET_BLOCK_NUMBER,
    Call,
    decode_aggregate3,
    encode_aggregate3,
    multicall,
)

POOL = "0xCF39e58ed4deCc9ef7Bdb2F9335602DC22BE99b4"


def encode_results(results: list[tuple[bool, bytes]]) -> str:
    """An ``aggregate3`` answer, built word by word as the ABI lays it out."""
    def word(n: int) -> bytes:
        return n.to_bytes(32, "big")

    elements = []
    for ok, data in results:
        elements.append(word(1 if ok else 0) + word(64) + word(len(data)) + data + bytes(-len(data) % 32))
    offsets, position = [], 32 * len(results)
    for element in elements:
        offsets.append(word(position))
        position += len(element)
    return "0x" + (word(32) + word(len(results)) + b"".join(offsets) + b"".join(elements)).hex()


def words(hex_data: str) -> list[str]:
    body = hex_data[10:]
    return [body[i:i + 64] for i in range(0, len(body), 64)]


def test_one_call_is_laid_out_as_the_abi_says():
    encoded = encode_aggregate3([Call(POOL, "0x3850c7bd")])
    assert encoded.startswith(SELECTOR_AGGREGATE3)
    w = words(encoded)
    assert int(w[0], 16) == 32          # offset of the array
    assert int(w[1], 16) == 1           # one call
    assert int(w[2], 16) == 32          # the element starts after the offset table
    assert w[3] == POOL.lower()[2:].rjust(64, "0")
    assert int(w[4], 16) == 1           # allowFailure
    assert int(w[5], 16) == 96          # bytes start three words into the element
    assert int(w[6], 16) == 4           # four bytes of calldata
    assert w[7] == "3850c7bd".ljust(64, "0")
    assert len(w) == 8


def test_offsets_skip_each_earlier_element():
    long_call = Call(POOL, "0x" + "ab" * 40)  # 40 bytes: two padded words
    encoded = encode_aggregate3([long_call, Call(POOL, "0x3850c7bd")])
    w = words(encoded)
    first, second = int(w[2], 16), int(w[3], 16)
    assert first == 64
    assert second == first + 32 * 4 + 64


def test_answers_are_decoded_in_order_failures_kept():
    raw = encode_results([(True, bytes.fromhex("00" * 31 + "07")), (False, b""), (True, b"\x01\x02")])
    assert decode_aggregate3(raw, 3) == [(True, "0x" + "00" * 31 + "07"), (False, "0x"), (True, "0x0102")]


def test_an_answer_for_another_request_is_refused():
    raw = encode_results([(True, b"")])
    with pytest.raises(ValueError):
        decode_aggregate3(raw, 2)


def test_a_truncated_answer_is_refused():
    raw = encode_results([(True, b"\x01" * 40)])
    with pytest.raises(ValueError):
        decode_aggregate3(raw[:-64], 1)


def test_bad_addresses_and_calldata_are_refused():
    with pytest.raises(ValueError):
        encode_aggregate3([Call("0x1234", "0x00")])
    with pytest.raises(ValueError):
        encode_aggregate3([Call(POOL, "0xabc")])


class OneCallRpc:
    def __init__(self, answer: str) -> None:
        self.answer, self.sent = answer, []

    async def call(self, chain, to, data, block_tag="latest"):
        self.sent.append((chain, to, data, block_tag))
        return self.answer


def test_multicall_reads_the_block_first_and_returns_the_rest():
    block = (125_252_903).to_bytes(32, "big")
    rpc = OneCallRpc(encode_results([(True, block), (True, b"\x00" * 31 + b"\x05")]))
    got_block, results = asyncio.run(multicall(rpc, "bsc", [Call(POOL, "0x3850c7bd")]))
    assert got_block == 125_252_903
    assert results == [(True, "0x" + "00" * 31 + "05")]
    chain, to, data, _ = rpc.sent[0]
    assert (chain, to) == ("bsc", MULTICALL3)
    assert words(data)[4] == MULTICALL3.lower()[2:].rjust(64, "0")  # after the count and two offsets
    assert SELECTOR_GET_BLOCK_NUMBER[2:] in data


def test_multicall_without_a_block_is_an_error():
    rpc = OneCallRpc(encode_results([(False, b""), (True, b"")]))
    with pytest.raises(ValueError):
        asyncio.run(multicall(rpc, "bsc", [Call(POOL, "0x3850c7bd")]))
