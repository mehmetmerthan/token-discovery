"""wallet.load() with a 64-hex value that is not a valid secp256k1 scalar.

Dummy values only (64 zeros, 64 f's), passed as an explicit ``environ`` dict:
the process environment is not read.  Reports whether the raised message
contains the value and which frames' locals hold it as str/bytes.

Run:  venv/Scripts/python.exe -B audit3/review/live/repro_key_load.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from arbsim.live import wallet  # noqa: E402


def holds(value: object, dummy: str) -> bool:
    if isinstance(value, str):
        return dummy in value.lower()
    if isinstance(value, (bytes, bytearray)):
        return dummy in bytes(value).hex()
    return False


def main() -> int:
    for label, dummy in (("64 zeros", "0" * 64), ("64 f's", "f" * 64)):
        try:
            loaded = wallet.load({"ARBSIM_EVM_PRIVATE_KEY": dummy})
            print(f"{label}: loaded {loaded!r}")
            continue
        except Exception as exc:  # noqa: BLE001 - what escapes is the point
            frames = []
            tb = exc.__traceback__
            while tb is not None:
                names = sorted(k for k, v in tb.tb_frame.f_locals.items() if holds(v, dummy))
                if names and tb.tb_frame.f_code.co_filename != __file__:
                    where = tb.tb_frame.f_code.co_filename.replace("\\", "/").split("site-packages/")[-1]
                    frames.append(f"{where}:{tb.tb_frame.f_code.co_name} {names}")
                tb = tb.tb_next
            print(f"{label}: {type(exc).__name__}; message contains the value: {dummy in str(exc).lower()}")
            print(f"   frames (outside this script) whose locals hold it: {frames or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
