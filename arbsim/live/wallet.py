"""The signing key, from the environment and nowhere else.

The same reasoning as ``credentials.py``, with a sharper edge: a leaked
KuCoin trade key can place bad orders on one account, but a leaked private
key empties every chain that address has ever touched, instantly and
irreversibly, and no exchange support desk can undo it.

So the key is read from the environment only -- never from config.yaml,
never from an argument, never written to a run directory -- and this object
refuses to render it however it is printed, logged, or dumped into a
traceback.

**Use a fresh address holding only what this bot needs.** Not your main
wallet, not one that holds NFTs or LP positions, and not one that has ever
signed a token approval you did not audit. The blast radius of every bug
below is exactly the contents of this address, so keep the contents small.
That single decision is worth more than every check in ``safety.py``.

``eth_account`` does the signing.  Hand-rolling secp256k1 for something
that moves real money would be the worst kind of self-reliance: the failure
mode of a subtly wrong nonce or a biased k value is a silently drained
wallet, not a stack trace.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass

from .secret import Secret

PRIVATE_KEY = "ARBSIM_EVM_PRIVATE_KEY"
ADDRESS = "ARBSIM_EVM_ADDRESS"

_HEX_KEY = re.compile(r"^(0x)?[0-9a-fA-F]{64}$")
_HEX_ADDRESS = re.compile(r"^0x[0-9a-fA-F]{40}$")


class MissingKey(RuntimeError):
    """Signing was requested without a key to do it with."""


class MalformedKey(RuntimeError):
    """A key was supplied but is not a 32-byte hex secret.

    Raised without echoing the value: a malformed key is often a
    *correct* key with a typo, and printing it to explain the error would
    put it in the terminal scrollback and the shell history.
    """


def _require_eth_account():
    """Import the signer, or explain precisely how to install it.

    Imported here rather than at module scope so the simulator -- which
    signs nothing -- keeps running on a machine that has never installed
    it.  An undeclared import killed three 24-hour runs once already; this
    one is declared in requirements.txt and still fails loudly rather than
    being swallowed.
    """
    try:
        from eth_account import Account
    except ImportError as exc:  # pragma: no cover - environment dependent
        raise MissingKey(
            "signing needs the 'eth-account' package: pip install eth-account"
        ) from exc
    return Account


@dataclass(frozen=True, slots=True)
class Wallet:
    """An address, and optionally the key that controls it.

    The key is held as a ``Secret``: a plain string passed in is wrapped on
    construction, so ``dataclasses.asdict``, ``copy`` and every repr render
    it ``<redacted>``, and slots leave no ``__dict__`` to dump.
    """

    address: str
    _private_key: Secret | None = None

    def __post_init__(self) -> None:
        if self._private_key is not None and not isinstance(self._private_key, Secret):
            object.__setattr__(self, "_private_key", Secret(self._private_key))

    def __repr__(self) -> str:
        """Never render the key, however this object is printed."""
        held = "with key" if self._private_key else "watch only"
        return f"Wallet({self.address[:6]}...{self.address[-4:]}, {held})"

    __str__ = __repr__

    @property
    def can_sign(self) -> bool:
        return self._private_key is not None

    def sign_transaction(self, transaction: dict) -> str:
        """Return the raw signed transaction as hex.

        Every field the chain needs must already be present.  ``chainId``
        in particular is checked rather than defaulted: a transaction
        signed without it is replayable on every other EVM chain, so an
        omission would hand an attacker a free copy of this trade on a
        chain where the tokens mean something different.
        """
        if self._private_key is None:
            raise MissingKey("this wallet holds no key and cannot sign")
        check_transaction(transaction)
        Account = _require_eth_account()
        failure = ""
        try:
            signed = Account.from_key(self._private_key.reveal()).sign_transaction(transaction)
        except Exception as exc:  # noqa: BLE001 - re-raised below, without its frames
            failure = self._sanitised(exc)
        if failure:
            # Raised outside the handler, so it carries no __context__: the
            # signer's own frames hold the key as a plain local, and a
            # reporter that captures locals would print it from any of them.
            raise SigningFailed(failure)
        raw = getattr(signed, "raw_transaction", None)
        if raw is None:  # older eth-account spelled it differently
            raw = signed.rawTransaction
        return raw.hex() if isinstance(raw, (bytes, bytearray)) else str(raw)

    def _sanitised(self, exc: Exception) -> str:
        """The signer's error as text, with the key cut out should it appear."""
        text = f"signing failed: {type(exc).__name__}: {exc}"[:500]
        if self._private_key is not None and self._private_key.reveal()[2:].lower() in text.lower():
            return f"signing failed: {type(exc).__name__} (message withheld: it contained the key)"
        return text


class SigningFailed(ValueError):
    """The signer refused a transaction.  Carries text only, never a frame
    of the signer's, whose locals hold the key."""


_TRANSACTION_INTS = (
    "chainId", "nonce", "gas", "value", "gasPrice", "maxFeePerGas", "maxPriorityFeePerGas",
)
_TRANSACTION_FIELDS = frozenset(_TRANSACTION_INTS + ("to", "data", "type", "accessList"))


def check_transaction(transaction: dict) -> None:
    """Refuse, before the signer sees it, a transaction it would choke on.

    Everything ``eth_account`` rejects with an exception is rejected here
    first -- an unknown field, a negative or non-integer quantity, a
    malformed or wrongly checksummed address, calldata that is not hex --
    so that the signer's own frames, which hold the key, are not where the
    error is raised.
    """
    if not isinstance(transaction, dict):
        raise ValueError("a transaction to sign must be a dict")
    for name in ("chainId", "nonce", "gas", "to", "value"):
        if name not in transaction:
            raise ValueError(f"refusing to sign without {name}")
    unknown = sorted(set(transaction) - _TRANSACTION_FIELDS)
    if unknown:
        raise ValueError(f"refusing to sign unknown field(s): {', '.join(unknown)}")
    for name in _TRANSACTION_INTS:
        if name in transaction:
            value = transaction[name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    if transaction["chainId"] <= 0:
        raise ValueError("chainId must be positive: a transaction without one replays on every chain")
    kind = transaction.get("type")
    if kind is not None and kind not in (0, 1, 2, "0x0", "0x1", "0x2"):
        raise ValueError(f"unsupported transaction type {kind!r}")
    to = transaction["to"]
    if not isinstance(to, str) or not _HEX_ADDRESS.match(to):
        raise ValueError(f"'to' is not a 20-byte hex address: {to!r}")
    hex_part = to[2:]
    if hex_part != hex_part.lower() and hex_part != hex_part.upper():
        from eth_utils import to_checksum_address

        if to_checksum_address(to) != to:
            raise ValueError(f"'to' {to} fails its checksum: a mistyped address, refused")
    data = transaction.get("data", "0x")
    if not isinstance(data, str) or not re.fullmatch(r"0x(?:[0-9a-fA-F]{2})*", data):
        raise ValueError("data must be 0x-prefixed hex of whole bytes")


def _variable(name: str, environ: dict | None) -> str:
    """One variable, stripped.  A frame of its own: the environment -- which
    holds the key -- is never bound to a name where a traceback could
    capture it, and this returns before anything can raise."""
    return ((environ if environ is not None else os.environ).get(name) or "").strip()


def load(environ: dict | None = None) -> Wallet | None:
    """Read the wallet, or None when no key and no address are present.

    Absence is not an error.  Shadow mode and the simulator run on public
    data, and keeping the unarmed path genuinely key-free means a bug in
    the armed path cannot reach a key that was never loaded.

    The key is a ``Secret`` from the moment it is read, and is revealed
    only inside the calls that need it: a traceback that captures locals
    finds ``<redacted>`` here, where it used to find the key twice.
    """
    key = Secret(_variable(PRIVATE_KEY, environ))
    if key:
        if not _HEX_KEY.match(key.reveal()):
            raise MalformedKey(
                f"{PRIVATE_KEY} must be 32 bytes of hex (64 characters, "
                "optionally 0x-prefixed); the value is not being echoed"
            )
        if not key.reveal().startswith("0x"):
            key = Secret("0x" + key.reveal())
        Account = _require_eth_account()
        return Wallet(address=Account.from_key(key.reveal()).address, _private_key=key)

    watch = _variable(ADDRESS, environ)
    if watch:
        if not _HEX_ADDRESS.match(watch):
            raise MalformedKey(f"{ADDRESS} must be a 20-byte hex address")
        return Wallet(address=watch)
    return None


def require(environ: dict | None = None) -> Wallet:
    """A signing wallet, or a clear explanation of what is missing."""
    found = load(environ)
    if found is None:
        raise MissingKey(
            f"live execution needs a signing key in {PRIVATE_KEY}.\n"
            "Use a fresh address funded with only what this bot needs: every "
            "bug below is bounded by what that address holds."
        )
    if not found.can_sign:
        raise MissingKey(
            f"{ADDRESS} is set but {PRIVATE_KEY} is not, so this wallet can "
            "watch but not trade."
        )
    return found
