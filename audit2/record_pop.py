"""Run the project's 1-second recorder for POP with the CEX-volume floor lowered.

On 2026-09-25 12:27 UTC KuCoin's POP-USDT 24 h turnover was $49,624.71, under the
$50,000 discovery floor, so ``measure_taker_reality`` reported POP "not routable
today". Nothing else about the route changed (pool $595k TVL, transfers open).
This wrapper lowers only that floor, for this process, and otherwise runs the
recorder unchanged. Places nothing, signs nothing, needs no key.

    venv\\Scripts\\python.exe audit2/record_pop.py --duration 30000 --output audit2/recordings/taker_1s_pop.jsonl
"""
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import scripts.measure_taker_reality as recorder  # noqa: E402
from arbsim.config import Config  # noqa: E402

_original_load = Config.load


def _load(path):
    config = _original_load(path)
    config.filters.min_cex_volume_24h_usd = 10_000.0
    return config


recorder.Config.load = staticmethod(_load)

if __name__ == "__main__":
    argv = sys.argv[1:]
    if "--tokens" not in argv:
        argv = ["--tokens", "POP"] + argv
    raise SystemExit(asyncio.run(recorder.main(argv)))
