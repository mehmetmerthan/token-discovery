"""A value that is never rendered: the one place a key lives in memory.

The wallet and the KuCoin credentials already redacted their own reprs, and
the review found no leak path through them.  It found two ways around them:
both were dataclasses, so ``dataclasses.asdict`` or ``vars`` returned the
key in clear; and the key sat in plain local variables -- ``key`` and
``normalised`` in the wallet's loader, ``secret`` while signing a KuCoin
request -- which a traceback that captures locals (Sentry, rich,
``pytest --showlocals``) prints.  A secret held in this object is
``<redacted>`` however it is printed, formatted, copied or dumped, cannot
be pickled into a file or across a process, and is only ever read through
``reveal()``, at the call that needs it, without binding it to a name.
"""

from __future__ import annotations

import hmac


class Secret:
    """A string that renders as ``<redacted>`` and refuses to be pickled."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        if isinstance(value, Secret):
            value = value.reveal()
        if not isinstance(value, str):
            raise TypeError("a secret is a string")
        object.__setattr__(self, "_value", value)

    def reveal(self) -> str:
        """The value itself.  Pass it straight to what needs it."""
        return self._value

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError("a secret cannot be changed")

    def __repr__(self) -> str:
        return "<redacted>"

    __str__ = __repr__

    def __format__(self, spec: str) -> str:
        return "<redacted>"

    def __bool__(self) -> bool:
        return bool(self._value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, Secret):
            return NotImplemented
        return hmac.compare_digest(self._value.encode(), other._value.encode())

    def __hash__(self) -> int:
        return hash((Secret, self._value))

    def __copy__(self) -> "Secret":
        return self

    def __deepcopy__(self, memo: dict) -> "Secret":
        return self

    def __reduce__(self):
        raise TypeError("a secret is not pickled")
