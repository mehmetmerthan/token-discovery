"""Keccak-256 must be right, and must not depend on anything.

Function selectors are keccak hashes, so the transfer-tax screen cannot run
without one. Reaching for an undeclared ``eth_hash`` cost three 24-hour runs:
it was present in one environment and absent in another, and the resulting
ModuleNotFoundError was caught by a handler meant for RPC failures and
recorded as "this token could not be reached". 79 tokens failed in two
seconds without a single network call.

A wrong hash is worse than a missing one -- it yields selectors that address
the wrong functions and answer plausibly -- so these check published vectors
and cross-check against constants derived independently.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from arbsim.core.keccak import keccak256, selector
from arbsim.exchanges import evm_rpc


class TestPublishedVectors:
    """Keccak-256, not NIST SHA3-256; the two differ on the same input."""

    @pytest.mark.parametrize(
        "message,digest",
        [
            (b"", "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"),
            (b"abc", "4e03657aea45a94fc7d47ba826c8d667c0d1e6e33a64a036ec44f58fa12d6c45"),
            (
                b"The quick brown fox jumps over the lazy dog",
                "4d741b6f1eb29cb2a9b9911c82f56fa8d73b04959d3d9d222895df6c0b28aa15",
            ),
        ],
    )
    def test_known_digests(self, message, digest):
        assert keccak256(message).hex() == digest

    def test_it_is_not_sha3(self):
        """sha3_256('') is a different value; confusing them is a classic bug."""
        import hashlib

        assert keccak256(b"").hex() != hashlib.sha3_256(b"").hexdigest()

    def test_input_longer_than_one_block_is_absorbed(self):
        """The rate is 136 bytes, so multi-block input exercises the loop."""
        assert len(keccak256(b"x" * 500)) == 32
        assert keccak256(b"x" * 500) != keccak256(b"x" * 499)

    def test_a_block_boundary_is_handled(self):
        for size in (135, 136, 137, 271, 272):
            assert len(keccak256(b"a" * size)) == 32


class TestSelectorsMatchIndependentConstants:
    """Cross-check against values arrived at by a different route.

    evm_rpc's selectors were written down from documentation rather than
    computed, so agreement between the two is real evidence.
    """

    @pytest.mark.parametrize(
        "signature,constant",
        [
            ("decimals()", evm_rpc.SELECTOR_DECIMALS),
            ("token0()", evm_rpc.SELECTOR_TOKEN0),
            ("token1()", evm_rpc.SELECTOR_TOKEN1),
            ("getReserves()", evm_rpc.SELECTOR_GET_RESERVES),
            ("slot0()", evm_rpc.SELECTOR_SLOT0),
        ],
    )
    def test_derived_matches_documented(self, signature, constant):
        assert selector(signature) == constant

    def test_a_selector_is_four_bytes(self):
        assert len(selector("transfer(address,uint256)")) == 10  # "0x" + 8 hex

    def test_the_erc20_transfer_selector_is_the_published_one(self):
        """The most widely quoted selector there is."""
        assert selector("transfer(address,uint256)") == "0xa9059cbb"


class TestNoUndeclaredDependency:
    def test_keccak_imports_without_eth_hash_or_pycryptodome(self):
        """The regression: a hash must never be a deployment risk.

        Run in a subprocess with both libraries blocked, which is the
        situation that actually occurred -- and which every test here would
        otherwise pass right through, since the dev environment has them.
        """
        code = (
            "import sys;"
            "sys.modules['eth_hash']=None;"
            "sys.modules['Crypto']=None;"
            "from arbsim.core.keccak import selector;"
            "assert selector('decimals()')=='0x313ce567';"
            "print('ok')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            cwd=str(Path(__file__).resolve().parents[1]),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        assert "ok" in result.stdout

    def test_the_tax_screen_still_re_exports_them(self):
        """Callers import selector from tax; that must keep working."""
        from arbsim.discovery import tax

        assert tax.selector("decimals()") == "0x313ce567"
