"""Keccak-256, in pure Python, with no dependency to forget to install.

Function selectors are the first four bytes of the keccak hash of a
signature, so the transfer-tax screen cannot run without one.  The original
implementation reached for ``eth_hash`` and fell back to ``pycryptodome``,
neither of which was declared in ``requirements.txt``.  They happened to be
present in one environment and absent in another, and because the call sat
inside a broad ``except Exception`` meant for RPC failures, the resulting
``ModuleNotFoundError`` was silently recorded as "this token could not be
reached".  Three twenty-four-hour runs died in their first minute with every
route refused, and the machine never made a single network call to earn it.

A hash is arithmetic.  It has no business being a deployment risk, so this
is the whole algorithm in forty lines: Keccak-f[1600] with Keccak's original
padding (0x01 .. 0x80), which is what Ethereum uses -- *not* NIST SHA3's
0x06, which produces different digests from the same input.

Verified at import against the published empty-input vector, so a wrong
build fails immediately and loudly rather than yielding selectors that
quietly address the wrong functions.
"""

from __future__ import annotations

_ROUND_CONSTANTS = (
    0x0000000000000001, 0x0000000000008082, 0x800000000000808A,
    0x8000000080008000, 0x000000000000808B, 0x0000000080000001,
    0x8000000080008081, 0x8000000000008009, 0x000000000000008A,
    0x0000000000000088, 0x0000000080008009, 0x000000008000000A,
    0x000000008000808B, 0x800000000000008B, 0x8000000000008089,
    0x8000000000008003, 0x8000000000008002, 0x8000000000000080,
    0x000000000000800A, 0x800000008000000A, 0x8000000080008081,
    0x8000000000008080, 0x0000000080000001, 0x8000000080008008,
)

# Rotation offsets for rho, indexed [x][y].
_ROTATIONS = (
    (0, 36, 3, 41, 18),
    (1, 44, 10, 45, 2),
    (62, 6, 43, 15, 61),
    (28, 55, 25, 21, 56),
    (27, 20, 39, 8, 14),
)

_MASK = (1 << 64) - 1
_RATE = 136  # 1088 bits: the rate for Keccak-256


def _rotl(value: int, shift: int) -> int:
    return ((value << shift) | (value >> (64 - shift))) & _MASK


def _keccak_f(lanes: list[list[int]]) -> None:
    """The permutation, applied in place to a 5x5 array of 64-bit lanes."""
    for round_constant in _ROUND_CONSTANTS:
        # theta
        columns = [
            lanes[x][0] ^ lanes[x][1] ^ lanes[x][2] ^ lanes[x][3] ^ lanes[x][4]
            for x in range(5)
        ]
        for x in range(5):
            delta = columns[(x - 1) % 5] ^ _rotl(columns[(x + 1) % 5], 1)
            for y in range(5):
                lanes[x][y] ^= delta

        # rho and pi
        rotated = [[0] * 5 for _ in range(5)]
        for x in range(5):
            for y in range(5):
                rotated[y][(2 * x + 3 * y) % 5] = _rotl(lanes[x][y], _ROTATIONS[x][y])

        # chi
        for x in range(5):
            for y in range(5):
                lanes[x][y] = rotated[x][y] ^ (
                    ~rotated[(x + 1) % 5][y] & rotated[(x + 2) % 5][y] & _MASK
                )

        # iota
        lanes[0][0] ^= round_constant


def keccak256(data: bytes) -> bytes:
    """Keccak-256 as Ethereum uses it, which is not NIST SHA3-256."""
    lanes = [[0] * 5 for _ in range(5)]

    # Keccak padding: 0x01, zeros, then 0x80 on the final byte of the block.
    padded = bytearray(data)
    padded.append(0x01)
    while len(padded) % _RATE != 0:
        padded.append(0x00)
    padded[-1] |= 0x80

    for offset in range(0, len(padded), _RATE):
        block = padded[offset : offset + _RATE]
        for index in range(_RATE // 8):
            lane = int.from_bytes(block[index * 8 : index * 8 + 8], "little")
            lanes[index % 5][index // 5] ^= lane
        _keccak_f(lanes)

    out = bytearray()
    for index in range(4):  # 32 bytes = 4 lanes, taken in the same order
        out += lanes[index % 5][index // 5].to_bytes(8, "little")
    return bytes(out)


def selector(signature: str) -> str:
    """The 4-byte function selector for a Solidity signature."""
    return "0x" + keccak256(signature.encode()).hex()[:8]


# A wrong build must fail here, not silently address the wrong functions.
_EMPTY = "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
if keccak256(b"").hex() != _EMPTY:  # pragma: no cover - a broken build
    raise RuntimeError("keccak256 self-check failed; selectors would be wrong")
