"""Credentials, from the environment and nowhere else.

Never read from config.yaml, never accepted as a command-line argument, and
never logged. A YAML file gets committed; an argument shows up in shell
history and in the process list where any other user on the machine can read
it. The environment is not perfect either, but it is the least bad of the
three and it is what every exchange SDK expects.

The API key must carry KuCoin's **General and Spot permissions and nothing
else**. Withdrawal is a separate permission, which KuCoin's API calls
``Transfer``; ``InnerTransfer``, ``Margin``, ``Futures``, ``Unified`` and
``Earn`` are others. Leaving them off means a compromised key, or a bug in
this code, cannot move funds off the exchange. That single setting is worth
more than everything in ``safety.py``, and ``kucoin_preflight`` refuses a
key with any permission but those two.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .secret import Secret

KUCOIN_KEY = "KUCOIN_API_KEY"
KUCOIN_SECRET = "KUCOIN_API_SECRET"
KUCOIN_PASSPHRASE = "KUCOIN_API_PASSPHRASE"
KUCOIN_KEY_VERSION = "KUCOIN_API_KEY_VERSION"
"""Optional: the key's version as KuCoin's API management page shows it.
Not a secret; it selects the ``KC-API-KEY-VERSION`` header."""

KEY_VERSIONS = ("2", "3")
"""Versions whose passphrase is sent HMAC-signed, as this module signs it.

Version 1 sent the passphrase in clear, and KuCoin no longer issues it; a
request declaring the wrong version is refused as a bad signature, so the
version is stated rather than guessed, and "2" stays the default.  Keys
created now are version 3 (the key's record states it as ``apiVersion``, and
``kucoin_preflight`` prints it): set ``KUCOIN_API_KEY_VERSION=3`` for one."""

DEFAULT_KEY_VERSION = "2"


class MissingCredentials(RuntimeError):
    """Live mode was requested without the keys to do it."""


@dataclass(frozen=True, slots=True)
class KuCoinCredentials:
    """The API key, and the secret and passphrase held as ``Secret``.

    Plain strings passed in are wrapped on construction, so the secret and
    passphrase are ``<redacted>`` in every repr, copy and ``asdict``, and a
    signature is computed without either one bound to a plain name.
    """

    key: str
    secret: Secret
    passphrase: Secret
    key_version: str = DEFAULT_KEY_VERSION

    def __post_init__(self) -> None:
        for name in ("secret", "passphrase"):
            value = getattr(self, name)
            if not isinstance(value, Secret):
                object.__setattr__(self, name, Secret(value))
        if self.key_version not in KEY_VERSIONS:
            raise MissingCredentials(
                f"KuCoin key version {self.key_version!r} is not one of "
                f"{', '.join(KEY_VERSIONS)}; set {KUCOIN_KEY_VERSION} to the version "
                "the API management page shows"
            )

    def __repr__(self) -> str:  # pragma: no cover - defensive
        """Never render the secret, however this object is printed."""
        return f"KuCoinCredentials(key={self.key[:4]}...redacted, version={self.key_version})"


def load_kucoin(environ: dict | None = None) -> KuCoinCredentials | None:
    """Read credentials, or None when they are absent.

    Absence is not an error: shadow mode runs on public data alone, and
    making the credentials optional keeps the unarmed path genuinely
    credential-free rather than merely unused.
    """
    key = _variable(KUCOIN_KEY, environ)
    secret = Secret(_variable(KUCOIN_SECRET, environ))
    passphrase = Secret(_variable(KUCOIN_PASSPHRASE, environ))
    if not (key and secret and passphrase):
        return None
    version = _variable(KUCOIN_KEY_VERSION, environ) or DEFAULT_KEY_VERSION
    return KuCoinCredentials(
        key=key, secret=secret, passphrase=passphrase, key_version=version
    )


def _variable(name: str, environ: dict | None) -> str:
    """One variable, stripped, read in a frame of its own: the environment
    is never bound to a name where a traceback could capture it."""
    return ((environ if environ is not None else os.environ).get(name) or "").strip()


def require_kucoin(environ: dict | None = None) -> KuCoinCredentials:
    """Credentials or a clear explanation of which one is missing."""
    found = load_kucoin(environ)
    if found is not None:
        return found
    missing = [
        name
        for name in (KUCOIN_KEY, KUCOIN_SECRET, KUCOIN_PASSPHRASE)
        if not _variable(name, environ)
    ]
    raise MissingCredentials(
        "live trading needs KuCoin credentials in the environment; missing: "
        + ", ".join(missing)
        + ".\nCreate a key with the General and Spot permissions only -- no Transfer "
        "(withdrawal) and nothing else."
    )
