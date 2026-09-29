"""F4 check: on Solana rows, when is the pool price the replay lands on
actually observed (fetch time = t - price_age_s), and when does the hedge go
out (later.t + 0.3)? Relative to the decision, every 6th row."""
import statistics
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "audit3" / "replay"))
import replay3 as R  # noqa: E402

FILES = ["b1/rows/CARDS_two_point_solana_raydium_HnhpJPJgBG_CARDS-USDT.jsonl",
         "b1/rows/gate_CLOUD_USDT_solana.jsonl"]
for rel in FILES:
    for rid, rows in R.load(ROOT / "audit3" / "recordings" / rel).items():
        times = [r.t for r in rows]
        land, obs, age_at_dec, same_px = [], [], [], 0
        for idx in range(0, len(rows) - 100, 6):
            now = rows[idx].t
            j = R._landing(rows, times, idx, now + 2.0, True, 60.0)
            if j is None or j < 0:
                continue
            later = rows[j]
            land.append(later.t - now)
            obs.append(later.t - later.obs_age - now)
            age_at_dec.append(rows[idx].obs_age)
            same_px += later.spot == rows[idx].spot
        q = lambda xs, p: sorted(xs)[int(p * (len(xs) - 1))]  # noqa: E731
        print(f"{rid[:45]:45} n={len(land)} landing row - decision: median {statistics.median(land):.2f} s p10 {q(land, .1):.2f} "
              f"p90 {q(land, .9):.2f} | price fetch - decision: median {statistics.median(obs):.2f} s p10 {q(obs, .1):.2f} "
              f"p90 {q(obs, .9):.2f} | obs age at decision median {statistics.median(age_at_dec):.2f} s | "
              f"landing price == decision price {same_px / len(land):.0%}")
