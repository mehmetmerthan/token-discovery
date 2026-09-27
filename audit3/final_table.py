"""Section 4 of the report: one row per route, judged by the pre-set rule.

    python audit3/final_table.py audit3/replay/results/b1.json [audit3/replay/results/b2.json] \
        [--turnover] [--hedge] --out audit3/final_table.md

Next to each results file ``X.json`` it reads, when present, ``X_forensics.json``
(audit3/replay/forensics.py: standing-gap test, other venues on the same
contract) and ``X_transfers.json`` (audit3/replay/transfer_status.py).

The rule (fixed before the full replays, audit3/NOTES.md "PRE-SET VERDICT
RULE"): a route is PROFITABLE in a recording only if (1) the project's gate
passes in the engine cell, (2) the live-design cell with inventory limits
(live_ioc_inv1000) nets > $0 after transfers, (3) its tax is known and not
blocked, and (4) it is not a standing gap -- or, if it is, its transfers are
shown open by a public status and every other venue on the same contract
agrees with the pool within 100 bps. It PASSES the audit only if PROFITABLE
in every recording given. Routes are judged one by one.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "phase3"))

STANDING_SHARE = 0.70
STANDING_MIN = 60.0
AGREE_BPS = 100.0


def utc(ts):
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%m-%d %H:%M")


def usd(x):
    if x is None:
        return "n/a"
    return f"-${-x:,.2f}" if x < 0 else f"${x:,.2f}"


def side_file(path: str, suffix: str) -> dict:
    p = Path(path)
    f = p.with_name(p.stem + suffix)
    if not f.exists():
        return {}
    data = json.loads(f.read_text())
    if isinstance(data, list):
        return {d["route"]: d for d in data if "route" in d}
    return data


def standing_of(fx: dict | None) -> tuple:
    """(is_standing, label) from a forensics record."""
    if not fx or "open_share_buy_dex" not in fx:
        return None, "not measured"
    sides = []
    for side in ("buy_dex", "buy_cex"):
        share = fx[f"open_share_{side}"]
        longest = fx[f"longest_open_{side}_min"]
        if share >= STANDING_SHARE and longest >= STANDING_MIN:
            sides.append(f"{side} {share:.0%}, {longest:.0f} min")
    if sides:
        return True, "STANDING " + "; ".join(sides)
    return False, (f"open {fx['open_share_buy_dex']:.0%}/{fx['open_share_buy_cex']:.0%}, "
                   f"longest {fx['longest_open_buy_dex_min']:.0f}/{fx['longest_open_buy_cex_min']:.0f} min")


def others_agree(fx: dict | None) -> tuple:
    """(all_agree_or_None, label): other venues on the same contract vs the pool."""
    others = (fx or {}).get("others") or []
    if not others:
        return None, "no other venue"
    bad = [o for o in others if abs(o["median_other_mid_vs_pool_bps"]) > AGREE_BPS]
    label = "; ".join(f"{o['route'].split(':')[0] if ':' in o['route'] else o['route'].split('|')[0]} "
                      f"{o['median_other_mid_vs_pool_bps']:+.0f} vs pool, this {o['median_this_mid_vs_other_mid_bps']:+.0f} vs it"
                      for o in others)
    return (not bad), label


def verdict(r: dict, fx: dict | None, tr: dict | None) -> tuple:
    c = r["cells"]
    e = c.get("engine", {})
    live = c.get("live_ioc_inv1000", {})
    reasons = []
    if not e.get("pass"):
        reasons.append("gate")
    if not ((live.get("net") or 0.0) > 0):
        reasons.append("live net <= 0")
    src = r.get("tax_source") or "none"
    if src == "none" or src.startswith("unpriced") or r.get("tax_blocked"):
        reasons.append(f"tax {src}{' ' + r['tax_blocked'] if r.get('tax_blocked') else ''}")
    standing, _ = standing_of(fx)
    if standing:
        open_ok = bool(tr) and tr.get("deposit") is True and tr.get("withdraw") is True
        agree, _ = others_agree(fx)
        if not (open_ok and agree is not False):
            why = []
            if not open_ok:
                why.append("transfers " + ("closed" if tr and tr.get("deposit") is False or tr and tr.get("withdraw") is False
                                           else "unknown"))
            if agree is False:
                why.append("other venues disagree")
            reasons.append("standing gap (" + ", ".join(why) + ")")
    return (not reasons), reasons


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("results", nargs="+")
    ap.add_argument("--turnover", action="store_true")
    ap.add_argument("--hedge", action="store_true")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    rows, quiet = [], []
    by_route: dict = {}
    for path in args.results:
        d = json.load(open(path))
        fxs = side_file(path, "_forensics.json")
        trs = side_file(path, "_transfers.json")
        for rid, r in d["routes"].items():
            c = r["cells"]
            if not c.get("engine", {}).get("trades"):
                quiet.append((rid, r, path))
                continue
            fx, tr = fxs.get(rid), trs.get(rid)
            ok, reasons = verdict(r, fx, tr)
            rows.append((rid, r, path, fx, tr, ok, reasons))
            by_route.setdefault(rid, {})[Path(path).stem] = (ok, reasons, r)
    turnover = {}
    if args.turnover:
        from turnover import kucoin_turnover
        for rid, r, path, *_ in rows:
            if r.get("venue") == "kucoin" and r["cells"].get("engine", {}).get("pass"):
                sym = rid.split("|")[-1].split("+")[0] if "|" in rid else rid.split(":")[1]
                try:
                    turnover[(rid, path)] = kucoin_turnover(sym, r["first"], r["last"])["turnover_usd"]
                except Exception:  # noqa: BLE001
                    pass
    hedge = {}
    if args.hedge:
        import hedge_check
        venues = hedge_check.listings()
        for rid, r, path, fx, tr, ok, _ in rows:
            if not ok:
                continue
            t = (rid.split("|")[0] if "|" in rid else rid.split(":")[1].split("-")[0].split("_")[0].replace("USDT", "")).upper()
            hedge[t] = [n for n, lst in venues.items() if "__error__" not in lst and any(
                k in lst for k in (t, f"1000{t}", f"k{t}", f"1000000{t}"))]
    head = ("| route | window (UTC), h | tax | transfers | gap test | engine: trades / decided / delivered (kept), "
            "still 6 s, gate | live IOC: realised (halts) | arrival (CEX first) | strict | live IOC, $1,000/bucket: net "
            "(transfers) | same, no refill | engine rule $1,000: net | token MTM low..high | turnover | perps | verdict |")
    lines = [head, "|" + "---|" * 16]
    order = sorted(rows, key=lambda x: (not x[5], -((x[1]["cells"].get("live_ioc_inv1000") or {}).get("net") or 0.0)))
    for rid, r, path, fx, tr, ok, reasons in order:
        c = r["cells"]
        e = c.get("engine", {})
        li = c.get("live_ioc", {})
        l1 = c.get("live_ioc_inv1000", {})
        ln = c.get("live_ioc_inv1000_norot", {})
        i1 = c.get("inv_1000", {})
        tv = turnover.get((rid, path))
        share = f"{e.get('notional', 0) / tv * 100:.1f}%" if tv else "n/a"
        _, gap_label = standing_of(fx)
        _, oth = others_agree(fx)
        t = (rid.split("|")[0] if "|" in rid else rid.split(":")[1].split("-")[0].split("_")[0].replace("USDT", "")).upper()
        trs = "n/a" if not tr else (f"dep {tr.get('deposit')}, wd {tr.get('withdraw')}" if tr.get("deposit") is not None
                                    else "unknown")
        lines.append(
            f"| {rid} ({r.get('venue')}, {r.get('chain')}) | {utc(r['first'])}-{utc(r['last'])}, {r['hours']:.1f} | "
            f"{r.get('tax_buy', 0):.2%}/{r.get('tax_sell', 0):.2%} {r.get('tax_source', '')} | {trs} | "
            f"{gap_label}; {oth} | {e.get('trades', 0)} / {usd(e.get('decided'))} / {usd(e.get('delivered'))} "
            f"({(e.get('kept') or 0) * 100:.0f}%), {e.get('still_6s', 0):.0%}, {'PASS' if e.get('pass') else 'fail'} | "
            f"{usd(li.get('arrived'))} ({li.get('halts', 0)}) | {usd(c.get('arrive', {}).get('arrived'))} | "
            f"{usd(c.get('strict', {}).get('strict'))} | {usd(l1.get('net'))} ({l1.get('transfers', 0)}) | "
            f"{usd(ln.get('net'))} | {usd(i1.get('net'))} | {usd(l1.get('token_mtm_lo'))}..{usd(l1.get('token_mtm_hi'))} | "
            f"{share} | {', '.join(hedge.get(t, [])) if ok and args.hedge else 'n/a'} | "
            f"{'PROFITABLE' if ok else 'no: ' + '; '.join(reasons)} |")
    out = ["\n".join(lines), ""]
    # the audit's answer per route: profitable in every recording given
    stems = [Path(p).stem for p in args.results]
    out.append("Per route across recordings (" + ", ".join(stems) + "):")
    passed = []
    for rid, per in sorted(by_route.items()):
        if not any(v[0] for v in per.values()):
            continue
        marks = []
        for s in stems:
            if s in per:
                ok, reasons, r = per[s]
                net = (r["cells"].get("live_ioc_inv1000") or {}).get("net") or 0.0
                marks.append(f"{s}: {'PROFITABLE' if ok else 'no (' + '; '.join(reasons) + ')'} "
                             f"live $1,000 net {usd(net)} in {r['hours']:.1f} h (x24/h = {usd(net * 24 / max(r['hours'], 1e-9))}/day)")
            else:
                marks.append(f"{s}: not recorded")
        full = all(s in per and per[s][0] for s in stems)
        if full:
            passed.append(rid)
        out.append(f"- {rid}: " + " | ".join(marks) + (" => PASS" if full else " => not confirmed"))
    out.append("")
    out.append(f"Routes passing in every recording: {len(passed)}" + (": " + ", ".join(passed) if passed else ""))
    out.append(f"{len(quiet)} recorded route(s) made no trade in the engine cell.")
    text = "\n".join(out)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    print(text)


if __name__ == "__main__":
    main()
