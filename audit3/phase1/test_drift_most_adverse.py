"""A2: below MIN_SAMPLES own follow-ups the drift draw is the single most
adverse one, charged in full on every trade (arbsim/sim/drift.py:381-388).

On the engine run of 2026-09-26, Q-USDT had one open-gap follow-up of about
658 bps; every Q trade was then charged -658 bps (booked -$23.86 on six
trades decided +$4.30) while the pool read 2 s after each decision gave back
-$3.30 in total (audit3/engine_full/audit_verify.jsonl). This reproduces the
mechanism with the engine's own class.

    python -m pytest audit3/phase1/test_drift_most_adverse.py -q -o addopts=""
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from arbsim.sim.drift import MIN_SAMPLES, ExecutionDrift  # noqa: E402


def test_one_large_followup_is_charged_on_every_trade():
    d = ExecutionDrift(latency_seconds=2.0, seed=1)
    # one open gap: pool at 1.000, the gap closes by the pool falling (direction -1)
    d.open_gap(0.0, 1.000, -1)
    d.observe(6.0, 0.9342)  # next chain read: the pool fell 658 bps toward closing
    assert d.conditional_count == 1 < MIN_SAMPLES
    draws = [d.draw_bps() for _ in range(20)]
    # adverse moves are never scaled down for a 2 s latency shorter than the 6 s follow-up
    assert all(abs(x + 658.0) < 1.0 for x in draws), draws[:3]


def test_many_small_followups_then_one_large_still_dominates_below_eight():
    d = ExecutionDrift(latency_seconds=2.0, seed=1)
    t = 0.0
    for move in (5, 3, 8, 2, 4, 6):  # six quiet follow-ups (bps toward closing)
        d.open_gap(t, 1.0, -1)
        d.observe(t + 6.0, 1.0 - move / 1e4)
        t += 60.0
    d.open_gap(t, 1.0, -1)
    d.observe(t + 6.0, 0.95)  # one 500 bps reversal
    assert d.conditional_count == 7
    assert abs(d.draw_bps() + 500.0) < 1.0  # every trade pays 500 bps until the eighth sample
