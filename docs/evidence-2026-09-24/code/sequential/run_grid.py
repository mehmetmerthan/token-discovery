"""Grid: cycle A over D_a, cycle B (per cycle, batched, no-fee reference)
over D_b, on both POP recordings, variant c with a 2,000 s half-life, real
gas, the engine's threshold recomputed with it (setting G of the verifier).

Usage: python run_grid.py [A|B|BB|AB|ALL]
Writes grid_<part>.json and prints one line per cell.
"""
import json
import math
import statistics as st
import sys

from replay import load, route_params, Config
from seq_replay import (SeqParams, run_seq, exposure, a_intervals, b_intervals, POP_WD_FEE, DEPOSIT_GAS)

REAL_GAS = 0.0057
HL = 2000.0
RUNS = {"sec": 2.0, "blk": 1.0}  # pool-leg latency: 2 s on the 1-second file, +1 block on the block file
D_A = [15.0, 30.0, 60.0, 120.0, 300.0, 600.0]
D_B = [60.0, 300.0, 600.0, 900.0, 1800.0]
FLOAT = 1000.0  # USDT per venue, as the inventory study's B = $1,000 per bucket

_cache = {}


def rows_of(tag):
    if tag not in _cache:
        rows = load(tag, "POP")
        _cache[tag] = (rows, route_params(rows))
    return _cache[tag]


def cfg_of(tag):
    return Config(kind=tag, latency=RUNS[tag], gas=REAL_GAS, floor=0.0, use_recorded_side=False,
                  memory="b", impact=True, half_life=HL)


def hours(rows, t_from, t_to):
    """Recorded time between t_from and t_to, leaving out row gaps over 60 s."""
    h = 0.0
    prev = None
    for r in rows:
        t = r["t"]
        if t < t_from:
            prev = t
            continue
        if t > t_to:
            break
        if prev is not None:
            g = t - prev
            if g <= 60.0:
                h += g
        prev = t
    return h / 3600.0


def summarize_a(out, rows, rp, sp):
    cyc = out["a"]
    n = len(cyc)
    dl = [c.delivered(rp.fc, sp.deposit_gas) for c in cyc]
    dec = sum(c.decided for c in cyc)
    xf = out["usdt"].wd_fees + out["usdt"].dep_fees
    ex = exposure(rows, a_intervals(cyc))
    hrs = hours(rows, out["t_start"], out["t_last_dec"])
    net = sum(dl) - xf
    # how the KuCoin sale compared with the bids walked at decision
    sale_vs_dec = []
    hold = []
    for c in cyc:
        q = sum(f[2] for f in c.fills)
        if q > 0 and c.base > 0:
            vwap = c.proceeds / q
            vdec = c.usd_dec / c.base
            sale_vs_dec.append((vwap / vdec - 1) * 1e4)
        if c.t_done is not None:
            hold.append(c.t_done - c.t_land)
    return {
        "n": n, "decided": dec, "delivered": sum(dl), "usdt_transfer_fees": xf, "net": net,
        "win": sum(1 for x in dl if x > 0) / n if n else float("nan"),
        "volume": sum(c.usd_dec for c in cyc), "hours": hrs, "per_day": net / hrs * 24 if hrs else 0.0,
        "exp_avg": ex["avg_usd"], "exp_max": ex["max_usd"],
        "sale_vs_dec_bps_mean": st.mean(sale_vs_dec) if sale_vs_dec else float("nan"),
        "sale_vs_dec_bps_med": st.median(sale_vs_dec) if sale_vs_dec else float("nan"),
        "hold_med_s": st.median(hold) if hold else float("nan"), "hold_max_s": max(hold) if hold else float("nan"),
        "n_usdt_wd": out["usdt"].n_wd, "usdt_low_chain": out["usdt"].low["C"],
        "stats": out["stats"], "mem": out["mem"],
    }


def summarize_b(out, rows, rp, sp):
    cyc = [c for c in out["b"] if c.done]
    n = len(cyc)
    dl = [c.delivered(rp.fc) for c in cyc]
    dec = sum(c.decided for c in cyc)
    xf = out["usdt"].wd_fees + out["usdt"].dep_fees  # USDT back to KuCoin by deposit (gas)
    ex = exposure(rows, b_intervals(cyc))
    hrs = hours(rows, out["t_start"], out["t_last_dec"])
    net = sum(dl) - xf
    fees_pop = sum(c.fee_pop for c in cyc)
    mid0 = 0.5 * (rows[0]["bid"] + rows[0]["ask"])
    batches = {}
    for c, d in zip(cyc, dl):
        batches.setdefault(c.batch if sp.b_mode == "batch" else id(c), []).append(d)
    bwin = [sum(v) for v in batches.values()]
    return {
        "n": n, "decided": dec, "delivered": sum(dl), "transfer_fees_usdt": xf, "net": net,
        "win": sum(1 for x in dl if x > 0) / n if n else float("nan"),
        "n_withdrawals": len(out["sales"]), "withdrawal_fee_pop": fees_pop,
        "withdrawal_fee_usd_approx": fees_pop * mid0,
        "batch_win": sum(1 for x in bwin if x > 0) / len(bwin) if bwin else float("nan"),
        "volume": sum(c.usd for c in cyc), "hours": hrs, "per_day": net / hrs * 24 if hrs else 0.0,
        "exp_avg": ex["avg_usd"], "exp_max": ex["max_usd"],
        "zero_drift": sum(c.zero_drift for c in cyc) - xf,
        "drift": sum(dl) - sum(c.zero_drift for c in cyc),
        "hold_avg_s": (sum((c.t_arrive - c.t0) * c.usd for c in cyc) / sum(c.usd for c in cyc)) if cyc else 0.0,
        "stats": out["stats"], "mem": out["mem"],
    }


def line(tag, label, s, kind):
    base = (f"{tag} {label:34} n={s['n']:4} dec=${s['decided']:7.2f} dlv=${s['delivered']:7.2f} "
            f"net=${s['net']:7.2f} win={s['win'] * 100 if s['n'] else float('nan'):5.1f}% "
            f"/day=${s['per_day']:7.2f} ({s['hours']:.2f} h) exp avg ${s['exp_avg']:6.0f} max ${s['exp_max']:6.0f}")
    if kind == "a":
        base += (f" sale-vs-dec {s['sale_vs_dec_bps_mean']:+6.1f}/{s['sale_vs_dec_bps_med']:+6.1f} bps"
                 f" usdt-wd {s['n_usdt_wd']} blocked {s['stats']['a_usdt_blocked']}"
                 f" waited {s['stats']['a_waited_rows']} synth {s['stats']['a_synthetic_fills']}")
    else:
        base += (f" zero-drift ${s['zero_drift']:7.2f} drift ${s['drift']:7.2f} hold {s['hold_avg_s']:5.0f}s"
                 f" wd={s['n_withdrawals']} fee=${s['withdrawal_fee_usd_approx']:.2f} batchwin={s['batch_win'] * 100:.0f}%"
                 f" belowfl {s['stats']['b_below_floor']} belowmin {s['stats']['b_below_wd_min']}"
                 f" blocked {s['stats']['b_usdt_blocked']}")
    return base


def part_a(res):
    for tag in RUNS:
        rows, rp = rows_of(tag)
        cfg = cfg_of(tag)
        for D in [0.0, 2.0, 5.0, 10.0] + D_A:
            for fl in (FLOAT, math.inf):
                sp = SeqParams(do_a=True, do_b=False, D_a=D, usdt_chain=fl, usdt_kucoin=0.0 if not math.isinf(fl) else math.inf)
                if D == 0.0:
                    sp.deposit_gas = 0.0
                out = run_seq(rows, cfg, rp, sp)
                s = summarize_a(out, rows, rp, sp)
                key = f"A|{tag}|D={D:g}|float={'inf' if math.isinf(fl) else int(fl)}"
                res[key] = s
                print(line(tag, key, s, "a"), flush=True)


def part_a_patient(res):
    for tag in RUNS:
        rows, rp = rows_of(tag)
        cfg = cfg_of(tag)
        for D in D_A:
            for pw in (600.0, 1800.0):
                sp = SeqParams(do_a=True, do_b=False, D_a=D, usdt_chain=FLOAT, usdt_kucoin=0.0,
                               a_policy="patient", patient_wait=pw)
                out = run_seq(rows, cfg, rp, sp)
                s = summarize_a(out, rows, rp, sp)
                key = f"Apatient{int(pw)}|{tag}|D={D:g}"
                res[key] = s
                print(line(tag, key, s, "a"), flush=True)


def part_b(res):
    for tag in RUNS:
        rows, rp = rows_of(tag)
        cfg = cfg_of(tag)
        for D in D_B:
            for mode, cap in (("nofee", 300.0), ("cycle", 300.0), ("cycle", 1000.0)):
                c2 = cfg_of(tag)
                c2.cap_usd = cap
                sp = SeqParams(do_a=False, do_b=True, D_b=D, b_mode=mode, usdt_chain=0.0, usdt_kucoin=FLOAT)
                out = run_seq(rows, c2, rp, sp)
                s = summarize_b(out, rows, rp, sp)
                key = f"B{mode}|{tag}|D={D:g}|cap={int(cap)}"
                res[key] = s
                print(line(tag, key, s, "b"), flush=True)
            # naive: the engine's trades each paying the fee (fee not in the decision)
            sp = SeqParams(do_a=False, do_b=True, D_b=D, b_mode="cycle", fee_aware=False,
                           usdt_chain=0.0, usdt_kucoin=FLOAT)
            out = run_seq(rows, cfg, rp, sp)
            s = summarize_b(out, rows, rp, sp)
            key = f"Bcycle-naive|{tag}|D={D:g}|cap=300"
            res[key] = s
            print(line(tag, key, s, "b"), flush=True)


def part_bb(res):
    for tag in RUNS:
        rows, rp = rows_of(tag)
        cfg = cfg_of(tag)
        for D in D_B:
            for bu in (250.0, 500.0, 1000.0):
                for mw in (1800.0, 3600.0):
                    sp = SeqParams(do_a=False, do_b=True, D_b=D, b_mode="batch", batch_usd=bu, max_wait=mw,
                                   usdt_chain=0.0, usdt_kucoin=FLOAT)
                    out = run_seq(rows, cfg, rp, sp)
                    s = summarize_b(out, rows, rp, sp)
                    key = f"Bbatch{int(bu)}w{int(mw)}|{tag}|D={D:g}"
                    res[key] = s
                    print(line(tag, key, s, "b"), flush=True)


def part_ab(res):
    """Both directions at once, USDT on both venues, no POP inventory."""
    for tag in RUNS:
        rows, rp = rows_of(tag)
        cfg = cfg_of(tag)
        for Da, Db, mode, bu in ((15.0, 600.0, "batch", 500.0), (30.0, 600.0, "batch", 500.0),
                                 (60.0, 900.0, "batch", 500.0), (60.0, 900.0, "batch", 1000.0),
                                 (30.0, 600.0, "cycle", 0.0), (120.0, 1800.0, "batch", 500.0)):
            sp = SeqParams(do_a=True, do_b=True, D_a=Da, D_b=Db, b_mode=mode, batch_usd=bu or 500.0,
                           max_wait=3600.0, usdt_chain=FLOAT, usdt_kucoin=FLOAT)
            out = run_seq(rows, cfg, rp, sp)
            sa = summarize_a(out, rows, rp, sp)
            sb = summarize_b(out, rows, rp, sp)
            ex = exposure(rows, a_intervals(out["a"]) + b_intervals([c for c in out["b"] if c.done]))
            xf = out["usdt"].wd_fees + out["usdt"].dep_fees
            net = (sum(c.delivered(rp.fc, sp.deposit_gas) for c in out["a"])
                   + sum(c.delivered(rp.fc) for c in out["b"] if c.done) - xf)
            hrs = sa["hours"]
            key = f"AB|{tag}|Da={Da:g}|Db={Db:g}|{mode}{int(bu) if bu else ''}"
            res[key] = {"a": sa, "b": sb, "net": net, "per_day": net / hrs * 24, "hours": hrs,
                        "exp_avg": ex["avg_usd"], "exp_max": ex["max_usd"],
                        "usdt_wd": out["usdt"].n_wd, "usdt_dep": out["usdt"].n_dep}
            print(f"{tag} {key:40} A n={sa['n']} dlv ${sa['delivered']:.2f} | B n={sb['n']} dlv ${sb['delivered']:.2f} "
                  f"wd={sb['n_withdrawals']} | usdt fees ${xf:.2f} net ${net:.2f} /day ${net / hrs * 24:.2f} "
                  f"exp avg ${ex['avg_usd']:.0f} max ${ex['max_usd']:.0f}", flush=True)


def main():
    part = sys.argv[1] if len(sys.argv) > 1 else "ALL"
    res = {}
    if part in ("A", "ALL"):
        part_a(res)
    if part in ("AP", "ALL"):
        part_a_patient(res)
    if part in ("B", "ALL"):
        part_b(res)
    if part in ("BB", "ALL"):
        part_bb(res)
    if part in ("AB", "ALL"):
        part_ab(res)
    with open(f"grid_{part}.json", "w") as fh:
        json.dump(res, fh, indent=1, default=str)


if __name__ == "__main__":
    main()
