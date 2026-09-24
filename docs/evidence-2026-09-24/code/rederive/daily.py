"""Per-route $/day from the final grids, with transfer costs.

Hours: sec file 12.00 h (19:33-07:33 UTC), block file 7.73 h of data
(10:42-18:31 UTC less the 356 s outage), together 19.73 h of one day;
07:33-10:42 and 18:31-19:33 UTC are unrecorded and filled at the mean rate.
Transfers: the net one-way flow per window must be moved back; each move of
`chunk` dollars costs the KuCoin withdrawal fee of the asset that piles up
at the exchange (token when we net-buy there, USDT $1 when we net-sell);
the return leg is a deposit (BSC gas only).
"""
import glob
import json

WD_FEE_USD = {"POP": 1.34, "HANA": 0.51, "UB": 1.33, "AKE": 1.78, "MUBARAK": 2.15, "AIOZ": 0.60, "TOKEN": 0.62}
USDT_WD = 1.0
CHUNK = 2000.0
H_SEC = 12.0
H_BLK = (28185.3 - 356.0) / 3600


def load_all():
    out = {}
    for p in glob.glob("final_*.json"):
        with open(p) as fh:
            out.update(json.load(fh))
    return out


def transfer_cost(tok, s):
    net = s["bid_vol"] - s["ask_vol"]  # >0: tokens pile up at KuCoin
    moves = abs(net) / CHUNK
    fee = WD_FEE_USD[tok] if net > 0 else USDT_WD
    return moves * fee


def main():
    R = load_all()
    rows = []
    for tok in ["POP", "HANA", "UB", "AIOZ", "TOKEN", "AKE", "MUBARAK"]:
        for setting in ("E", "G", "O"):
            for var in ("c30", "c300", "cinf"):
                parts = []
                total = 0.0
                hours = 0.0
                tcost = 0.0
                gate = []
                for key, h in ((f"sec|{tok}|2|{setting}|{var}", H_SEC), (f"blk|{tok}|2|{setting}|{var}", H_BLK)):
                    s = R.get(key)
                    if s is None:
                        continue
                    tc = transfer_cost(tok, s)
                    total += s["delivered"] - tc
                    tcost += tc
                    hours += h
                    r = s["ratio"]
                    gate.append(f"{key.split('|')[0]}:{s['n']}tr {(r * 100 if r == r else float('nan')):.0f}% ${s['delivered']:.2f}")
                    parts.append(s)
                if hours == 0:
                    continue
                per_day = total / hours * 24
                rows.append((tok, setting, var, per_day, tcost, hours, gate))
                print(f"{tok:8} {setting} {var:5} net ${per_day:7.2f}/day (transfers ${tcost:.2f} over {hours:.1f} h)  " + " | ".join(gate))
    return rows


if __name__ == "__main__":
    main()
