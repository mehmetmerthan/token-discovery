"""The operator's keys, from a ``.env`` file outside the repository.

The keys still reach the code the way they always have -- as environment
variables, read by ``credentials.load_kucoin`` and ``wallet.load`` -- but the
operator can keep them in one file instead of typing them into every shell:

    C:\\Users\\<you>\\arbsim-keys\\.env     (``DEFAULT_ENV_FILE``)

    KUCOIN_API_KEY=...
    KUCOIN_API_SECRET=...
    KUCOIN_API_PASSPHRASE=...
    KUCOIN_API_KEY_VERSION=3
    ARBSIM_EVM_PRIVATE_KEY=...

The file lives outside the project on purpose: nothing inside it can be
committed by accident, and a coding session working in the project does not
come across it.  Only the operator scripts load it, and only when run from
the command line (their ``__main__`` block): a test, or anything else that
calls a script's ``main()``, never picks up the real keys.

Rules, each tested in ``tests/test_live_envfile.py``:

* only the names in ``KEY_NAMES`` are read; any other line is ignored and
  reported by name, so the file cannot become a way to set anything else --
  an arming switch least of all;
* a variable already set in the environment wins over the file;
* an empty value is skipped, so a half-filled template loads what it has;
* values are never printed, logged or returned: callers get names only.
"""

from __future__ import annotations

import codecs
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

from .credentials import KUCOIN_KEY, KUCOIN_KEY_VERSION, KUCOIN_PASSPHRASE, KUCOIN_SECRET
from .wallet import ADDRESS, PRIVATE_KEY

KEY_NAMES = (KUCOIN_KEY, KUCOIN_SECRET, KUCOIN_PASSPHRASE, KUCOIN_KEY_VERSION, PRIVATE_KEY, ADDRESS)
"""Everything the file may set: the KuCoin key's four values and the wallet's."""

DEFAULT_ENV_FILE = Path.home() / "arbsim-keys" / ".env"

NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
"""What a variable's name looks like.  Anything else before the ``=`` is not
a name -- ``KUCOIN_API_SECRET abcd1234==`` is a key with its ``=`` missing --
and is reported by its line number alone, never echoed (review, 2026-09-29)."""

NO_FILE = "none"
"""``--env-file none`` loads nothing."""

TEMPLATE = f"""# arbsim's keys. Paste each value after the = sign; no quotes needed.
# Never put this file inside the project folder, and never paste a key into a chat.
#
# KuCoin API key: permissions General, Spot, Withdraw (Transfer) and Universal
# Transfer (FlexTransfers), nothing else; restricted to this computer's IP
# address (KuCoin requires it for a key that can withdraw). The version is
# shown on KuCoin's API Management page (new keys are 3).
{KUCOIN_KEY}=
{KUCOIN_SECRET}=
{KUCOIN_PASSPHRASE}=
{KUCOIN_KEY_VERSION}=3
#
# The trading wallet's private key: a new wallet used for nothing else.
# python -m scripts.new_wallet writes it here for you and prints its address.
{PRIVATE_KEY}=
"""


@dataclass
class EnvLoad:
    """What a load did, by name only."""

    path: Path | None
    exists: bool = False
    loaded: list[str] = field(default_factory=list)
    """Names set from the file."""
    kept: list[str] = field(default_factory=list)
    """Names the file has but the environment already set: the environment's value stands."""
    ignored: list[str] = field(default_factory=list)
    """Names in the file that are not keys this project reads."""
    problems: list[str] = field(default_factory=list)

    def summary(self) -> str:
        if self.path is None:
            return "keys: not loading a key file (--env-file none)"
        if not self.exists:
            return f"keys: no key file at {self.path}; using the environment only"
        parts = [f"keys: {', '.join(self.loaded) or 'nothing'} loaded from {self.path}"]
        if self.kept:
            parts.append(f"already set in the environment, kept: {', '.join(self.kept)}")
        if self.ignored:
            parts.append(f"ignored (not a key this project reads): {', '.join(self.ignored)}")
        parts.extend(self.problems)
        return "; ".join(parts)


def parse(text: str) -> tuple[dict[str, str], list[str], list[str]]:
    """``NAME=value`` lines to (values, ignored names, problems).

    Whole-line ``#`` comments and blank lines are skipped; a leading
    ``export`` or ``set`` is allowed; one pair of matching quotes around a
    value is removed.  A ``#`` inside a value is part of it: passphrases may
    contain one.  Problems name the line number, never its content.
    """
    values: dict[str, str] = {}
    ignored: list[str] = []
    problems: list[str] = []
    for number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().lstrip("\ufeff")
        if not line or line.startswith("#"):
            continue
        for prefix in ("export ", "set "):
            if line.lower().startswith(prefix):
                line = line[len(prefix):].strip()
        name, equals, value = line.partition("=")
        name = name.strip().strip('"')
        if not equals or not NAME.match(name):
            problems.append(f"line {number} is not NAME=value and was skipped")
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        if name not in KEY_NAMES:
            ignored.append(name)
            continue
        if value:
            values[name] = value
    return values, ignored, problems


def in_environment(name: str, environ: dict | None = None) -> bool:
    """Whether ``name`` is set, and not empty, in the environment: presence only, never the value."""
    return bool((os.environ if environ is None else environ).get(name))


def read_text(path: Path) -> str:
    """The file's text: UTF-8 (with or without a BOM), or UTF-16 with its BOM,
    which is what PowerShell 5.1's ``>`` writes.  Raises ``UnicodeDecodeError``
    for anything else."""
    raw = Path(path).read_bytes()
    if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return raw.decode("utf-16")
    return raw.decode("utf-8-sig")


def load(path: Path | str | None = None, environ: dict | None = None) -> EnvLoad:
    """Set the keys in ``path`` (default ``DEFAULT_ENV_FILE``) into ``environ``
    (default ``os.environ``) where not already set; report names only."""
    environ = os.environ if environ is None else environ
    if isinstance(path, str) and path.strip().lower() == NO_FILE:
        return EnvLoad(path=None)
    target = Path(path) if path else DEFAULT_ENV_FILE
    result = EnvLoad(path=target, exists=target.is_file())
    if not result.exists:
        return result
    try:
        text = read_text(target)
    except OSError as exc:
        result.problems.append(f"the key file could not be read ({type(exc).__name__})")
        return result
    except UnicodeDecodeError:
        result.problems.append("the key file is not UTF-8 text: open it in Notepad and save it with "
                               "Encoding UTF-8")
        return result
    values, result.ignored, result.problems = parse(text)
    for name, value in values.items():
        if environ.get(name):
            result.kept.append(name)
            continue
        environ[name] = value
        result.loaded.append(name)
    return result


def option(argv: list[str]) -> str:
    """The ``--env-file`` value in a command line, or "" for the default."""
    for index, item in enumerate(argv):
        if item == "--env-file" and index + 1 < len(argv):
            return argv[index + 1]
        if item.startswith("--env-file="):
            return item.split("=", 1)[1]
    return ""


def load_for_script(argv: list[str]) -> EnvLoad:
    """What an operator script's ``__main__`` block calls before ``main()``."""
    result = load(option(argv) or None)
    print(f"  {result.summary()}")
    return result


def write_template(path: Path | None = None) -> bool:
    """Create the key file with empty values if it does not exist; True if created.
    Never touches a file that exists: it may already hold keys."""
    target = Path(path) if path else DEFAULT_ENV_FILE
    if target.exists():
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(TEMPLATE, encoding="utf-8")
    return True
