"""Re-run the reviewer's variants plus this verification's corrected variants
on a few routes, using the reviewer's rerun.py set-up (fees, taxes, Jupiter
excess, event log) with replay3_verify.py (the reviewer's patched copy plus
halt_mark="next": the remainder valued at the best level LEFT after our own
IOC, not at the pre-IOC touch).

    venv/Scripts/python.exe audit4/review/replay3/verify/rerun_verify.py \
        --rec audit3/recordings/b1 --routes id1,id2 --out audit4/review/replay3/verify/x.json
"""
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "scripts"))

import replay3_verify as V  # noqa: E402
import rerun  # noqa: E402

rerun.P = V
rerun.VARIANTS.update({
    "next": ("P", "live_ioc_inv1000", {"halt_mark": "next"}, False),
    "fair_next": ("P", "live_ioc_inv1000", {"swap_revert_bps": 50.0, "halt_mark": "next",
                                            "hedge_nominal": True}, True),
})

_work = rerun.work


def work(job):
    V.HALT_STATS.update(n=0, top_consumed=0)
    rid, out = _work(job)
    out["halt_stats_next"] = dict(V.HALT_STATS)
    return rid, out


rerun.work = work

if __name__ == "__main__":
    rerun.main()
