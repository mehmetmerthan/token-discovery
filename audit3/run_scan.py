"""Run scripts/scan_venues.py unchanged except KuCoin's request rate.

Independent audit 2026-09-26. The engine runs at the same time and holds
9 KuCoin requests/s, so the scanner's KuCoin venue is limited to 3/s to keep
the two under the public ~12/s together. Every other venue and setting is
the script's own; arguments are passed straight to ``scan_venues.main``.
"""

from __future__ import annotations

import os
import sys
from dataclasses import replace
from pathlib import Path

for _secret in (
    "ARBSIM_EVM_PRIVATE_KEY",
    "KUCOIN_API_KEY",
    "KUCOIN_API_SECRET",
    "KUCOIN_API_PASSPHRASE",
):
    os.environ.pop(_secret, None)

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import scripts.scan_venues as sv  # noqa: E402

KUCOIN_RATE = float(os.environ.get("AUDIT3_SCAN_KUCOIN_RATE", "3.0"))

_orig_build_venues = sv.build_venues


def build_venues():
    venues = _orig_build_venues()
    if "kucoin" in venues:
        venues["kucoin"] = replace(venues["kucoin"], rate=KUCOIN_RATE)
    return venues


sv.build_venues = build_venues

if __name__ == "__main__":
    print(f"[audit3] scan_venues with kucoin rate {KUCOIN_RATE}/s", flush=True)
    sv.main(sys.argv[1:])
