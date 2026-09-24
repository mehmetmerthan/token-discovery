"""Credentials, from the environment and nowhere else.

Never read from config.yaml, never accepted as a command-line argument, and
never logged. A YAML file gets committed; an argument shows up in shell
history and in the process list where any other user on the machine can read
it. The environment is not perfect either, but it is the least bad of the
three and it is what every exchange SDK expects.

The API key must be created with **trade permission only**. KuCoin issues
keys with withdrawal rights as a separate checkbox; leaving it off means a
compromised key, or a bug in this code, cannot move funds off the exchange.
That single setting is worth more than everything in ``safety.py``.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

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
version is stated rather than guessed, and "2" stays the default."""

DEFAULT_KEY_VERSION = "2"


class MissingCredentials(RuntimeError):
    """Live mode was requested without the keys to do it."""


@dataclass(frozen=True)
class KuCoinCredentials:
    key: str
    secret: str
    passphrase: str
    key_version: str = DEFAULT_KEY_VERSION

    def __post_init__(self) -> None:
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
    env = environ if environ is not None else os.environ
    key = (env.get(KUCOIN_KEY) or "").strip()
    secret = (env.get(KUCOIN_SECRET) or "").strip()
    passphrase = (env.get(KUCOIN_PASSPHRASE) or "").strip()
    if not (key and secret and passphrase):
        return None
    version = (env.get(KUCOIN_KEY_VERSION) or "").strip() or DEFAULT_KEY_VERSION
    return KuCoinCredentials(
        key=key, secret=secret, passphrase=passphrase, key_version=version
    )


def require_kucoin(environ: dict | None = None) -> KuCoinCredentials:
    """Credentials or a clear explanation of which one is missing."""
    found = load_kucoin(environ)
    if found is not None:
        return found
    env = environ if environ is not None else os.environ
    missing = [
        name
        for name in (KUCOIN_KEY, KUCOIN_SECRET, KUCOIN_PASSPHRASE)
        if not (env.get(name) or "").strip()
    ]
    raise MissingCredentials(
        "live trading needs KuCoin credentials in the environment; missing: "
        + ", ".join(missing)
        + ".\nCreate a key with TRADE permission only -- no withdrawal rights."
    )
