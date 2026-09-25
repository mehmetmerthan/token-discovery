"""Print raw rows of a cached route inside a time window."""
import pickle, sys
d = pickle.load(open(sys.argv[1], "rb"))
t0, t1 = float(sys.argv[2]), float(sys.argv[3])
for i, t in enumerate(d["t"]):
    if t0 <= t <= t1:
        print(f"i={i} i%6={i%6} t={t:.3f} seq={d['sequence'][i]} spot={d['spot'][i]:.9g} ref={d['reference'][i]:.9g} bridge={d['bridge'][i]:.6g} bid={d['bid'][i]} ask={d['ask'][i]} be={d['breakeven_bps'][i]} slip={d['dex_slip_bps'][i]} gas={d['gas_usd'][i]}")
        print(f"    asks={d['asks'][i][:5]}")
        print(f"    bids={d['bids'][i][:5]}")
