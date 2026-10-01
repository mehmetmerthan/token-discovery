"""Create the trading wallet: a new key, written straight into the key file.

    python -m scripts.new_wallet                  # into C:\\Users\\<you>\\arbsim-keys\\.env
    python -m scripts.new_wallet --env-file PATH

Generates a new private key on this computer, writes it into the key file as
``ARBSIM_EVM_PRIVATE_KEY`` and prints the wallet's address, which is what
funds are sent to.  The key itself is never printed: it exists only in that
file, so the file is the wallet -- copy it somewhere safe, and anyone who
reads it owns what the wallet holds.

It refuses to replace a key the file already has: that key may hold funds.
To start over, remove the line by hand after moving whatever the old wallet
holds.  Nothing is sent anywhere; creating a key needs no network.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.live import envfile  # noqa: E402
from arbsim.live.wallet import PRIVATE_KEY  # noqa: E402


class KeyAlreadyThere(RuntimeError):
    """The key file already names a wallet; it is never replaced."""


def install_new_key(path: Path, create_account=None) -> str:
    """Write a new key into ``path`` and return its address (never the key).

    The file is created from the template if missing.  An existing
    ``ARBSIM_EVM_PRIVATE_KEY`` line with a value raises ``KeyAlreadyThere``;
    an empty one is filled in place, and every other line is kept as it was.
    """
    if create_account is None:
        from eth_account import Account

        create_account = Account.create
    envfile.write_template(path)
    lines = envfile.read_text(path).splitlines()
    values, _, _ = envfile.parse("\n".join(lines))
    if values.get(PRIVATE_KEY):
        raise KeyAlreadyThere(
            f"{path} already holds a wallet key ({PRIVATE_KEY}); it may hold funds, so it is not "
            "replaced. Move the old wallet's funds and remove that line by hand to start over."
        )
    account = create_account()
    key = "0x" + bytes(account.key).hex()
    address = str(account.address)
    entry = [f"# the wallet's address: {address}", f"{PRIVATE_KEY}={key}"]
    for index, line in enumerate(lines):
        name = line.strip().split("=", 1)[0].strip()
        if name == PRIVATE_KEY:
            lines[index:index + 1] = entry
            break
    else:
        lines.extend(entry)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return address


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="new_wallet", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--env-file", default="", help=f"the key file (default {envfile.DEFAULT_ENV_FILE})")
    args = parser.parse_args(argv)
    path = Path(args.env_file) if args.env_file else envfile.DEFAULT_ENV_FILE
    try:
        address = install_new_key(path)
    except KeyAlreadyThere as exc:
        print(f"  refused: {exc}")
        return 1
    print(f"  new wallet: {address}")
    print(f"  its key is in {path} (not printed). That file is the wallet: back it up, and never share it.")
    print("  Fund it on BNB Smart Chain (BEP-20): USDT for trading and about $1-2 of BNB for gas.")
    if envfile.in_environment(PRIVATE_KEY):
        # the environment wins over the file: the scripts would trade the old wallet
        print(f"  WARNING: {PRIVATE_KEY} is also set in this shell, and a variable set in the shell wins over "
              "the file. Close this window (or clear the variable) before running the scripts, or they will "
              "use the old wallet, not this one.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
