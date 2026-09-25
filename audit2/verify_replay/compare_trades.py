"""Diff my trade list against the audit's for one cell, matched by decision time."""
import json
import sys


def load(path):
    out = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def main(mine_path, audit_path, show=8):
    mine = load(mine_path)
    audit = load(audit_path)
    mt = {round(x["t"], 3): x for x in mine}
    at = {round(x["t"], 3): x for x in audit}
    common = sorted(set(mt) & set(at))
    only_m = sorted(set(mt) - set(at))
    only_a = sorted(set(at) - set(mt))
    print(f"mine={len(mine)} audit={len(audit)} common={len(common)} mine_only={len(only_m)} audit_only={len(only_a)}")
    dd = [(t, mt[t]["decided"] - at[t]["decided"], mt[t]["delivered"] - at[t]["delivered"]) for t in common]
    big = [x for x in dd if abs(x[1]) > 0.005 or abs(x[2]) > 0.005]
    print(f"common trades with |diff|>$0.005: {len(big)}; sum decided diff on common ${sum(x[1] for x in dd):.2f}, delivered ${sum(x[2] for x in dd):.2f}")
    for t, a, b in big[:show]:
        m, u = mt[t], at[t]
        print(f"  t={t} side m={m['side']} a={u['side']} notional m={m['notional']:.2f} a={u['notional']:.2f} "
              f"decided m={m['decided']:.4f} a={u['decided']:.4f} delivered m={m['delivered']:.4f} a={u['delivered']:.4f} "
              f"p_dec m={m['p_dec']:.6g} a={u['p_dec']:.6g} p_land m={m['p_land']:.6g} a={u['p_land']:.6g}")
    print(f"mine-only: sum delivered ${sum(mt[t]['delivered'] for t in only_m):.2f}")
    for t in only_m[:show]:
        m = mt[t]
        print(f"  t={t} side={m['side']} notional={m['notional']:.2f} decided={m['decided']:.4f} delivered={m['delivered']:.4f} consumed={m['consumed']}")
    print(f"audit-only: sum delivered ${sum(at[t]['delivered'] for t in only_a):.2f}")
    for t in only_a[:show]:
        u = at[t]
        print(f"  t={t} side={u['side']} notional={u['notional']:.2f} decided={u['decided']:.4f} delivered={u['delivered']:.4f} consumed={u['consumed']}")
    # first divergence in time order
    allt = sorted(set(mt) | set(at))
    for t in allt:
        if t not in mt or t not in at:
            print(f"first divergence at t={t}: {'mine-only' if t in mt else 'audit-only'}")
            break


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else 8)
