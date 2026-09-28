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
import statistics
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


def concentration(r: dict, window: float = 600.0) -> str:
    """Share of the live design's realised profit made in the best ``window`` s."""
    tl = sorted((t["t"], t.get("arrived") or 0.0) for t in (r.get("trade_log_live") or []))
    total = sum(v for _, v in tl)
    if not tl or total <= 0:
        return "n/a"
    best, j, run = 0.0, 0, 0.0
    for i in range(len(tl)):
        run += tl[i][1]
        while tl[i][0] - tl[j][0] > window:
            run -= tl[j][1]
            j += 1
        best = max(best, run)
    return f"{min(best / total, 9.99):.0%}"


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
    ap.add_argument("--triggered", default=None,
                    help="analyse_triggered.py summary: the second-day evidence for Solana routes")
    ap.add_argument("--out", default=None)
    args = ap.parse_args(argv)
    trig = json.loads(Path(args.triggered).read_text())["routes"] if args.triggered else {}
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
        from turnover import venue_turnover
        for rid, r, path, *_ in rows:
            if r["cells"].get("engine", {}).get("pass"):
                sym = rid.split("|")[-1].split("+")[0] if "|" in rid else rid.split(":")[1]
                tv = venue_turnover(r.get("venue") or "kucoin", sym, r["first"], r["last"])
                if tv and tv["turnover_usd"] > 0:
                    turnover[(rid, path)] = tv["turnover_usd"]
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
    head = ("| route (venue, chain) | window (UTC), h | tax | transfers | gap test; other venues | engine cell: trades / "
            "decided / delivered (kept), still 6 s, gate | live design: realised (halts), wins, share of it made in "
            "the best 10 min | live, net at $500 / "
            "$1,000 (transfers) / $2,000 | $1,000 no refill | $1,000: fee half / co-located / both | engine rule "
            "$1,000 net; CEX-first arrival; strict | token MTM low..high ($1,000) | turnover | perps | verdict |")
    lines = [head, "|" + "---|" * 15]
    order = sorted(rows, key=lambda x: (not x[5], -((x[1]["cells"].get("live_ioc_inv1000") or {}).get("net") or 0.0)))
    totals: dict = {}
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
        net = lambda name: usd((c.get(name) or {}).get("net"))  # noqa: E731
        rid_md = rid.replace("|", "\|")  # a | in a route id would split the Markdown row
        lines.append(
            f"| {rid_md} ({r.get('venue')}, {r.get('chain')}) | {utc(r['first'])}-{utc(r['last'])}, {r['hours']:.1f} | "
            f"{r.get('tax_buy', 0):.2%}/{r.get('tax_sell', 0):.2%} {r.get('tax_source', '')} | {trs} | "
            f"{gap_label}; {oth} | {e.get('trades', 0)} / {usd(e.get('decided'))} / {usd(e.get('delivered'))} "
            f"({(e.get('kept') or 0) * 100:.0f}%), {e.get('still_6s', 0):.0%}, {'PASS' if e.get('pass') else 'fail'} | "
            f"{usd(li.get('arrived'))} ({li.get('halts', 0)}), {li.get('wins_realised', 'n/a')} of {li.get('trades', 0)}, "
            f"best 10 min {concentration(r)} | "
            f"{net('live_ioc_inv500')} / {usd(l1.get('net'))} ({l1.get('transfers', 0)}) / {net('live_ioc_inv2000')} | "
            f"{usd(ln.get('net'))} | {net('live_ioc_inv1000_fee_half')} / {net('tokyo_live_inv1000')} / "
            f"{net('tokyo_live_inv1000_fee_half')} | {usd(i1.get('net'))}; {usd(c.get('arrive', {}).get('arrived'))}; "
            f"{usd(c.get('strict', {}).get('strict'))} | {usd(l1.get('token_mtm_lo'))}..{usd(l1.get('token_mtm_hi'))} | "
            f"{share} | {', '.join(hedge.get(t, [])) if ok and args.hedge else 'n/a'} | "
            f"{'PROFITABLE' if ok else 'no: ' + '; '.join(reasons)} |")
        if ok:
            tt = totals.setdefault(Path(path).stem, {"routes": 0, "net": 0.0, "hours": [], "capital": 0.0,
                                                    "dedup": [], "used": set()})
            net_i = l1.get("net") or 0.0
            tt["routes"] += 1
            tt["net"] += net_i
            tt["hours"].append(r["hours"])
            tt["capital"] += 1000.0 * (5 if "|triangular|" in rid else 4)
            tt["dedup"].append((net_i, rid, r))
    out = ["\n".join(lines), ""]
    for stem, tt in totals.items():
        h = statistics.median(tt["hours"]) if tt["hours"] else 0.0
        out.append(f"System total, {stem}: {tt['routes']} route(s) judged PROFITABLE, live design at $1,000 per bucket "
                   f"net {usd(tt['net'])} over a {h:.1f} h window (median), on {usd(tt['capital'])} of buckets "
                   f"(4 per two-point route, 5 per triangular), before token mark-to-market.")
        # routes sharing an exchange book or a pool cannot both take the same
        # liquidity: keep the best route of each shared book / pool / token pool
        kept, used, capital = [], set(), 0.0
        for net_i, rid, r in sorted(tt["dedup"], key=lambda x: -x[0]):
            keys = {("book", r.get("venue"), r.get("symbol") or rid)}
            if r.get("pool"):
                keys.add(("pool", r.get("chain"), r.get("pool")))
            if r.get("chain") == "solana" and r.get("base_address"):
                keys.add(("mint", r.get("base_address")))  # Solana legs all go through Jupiter's routing
            if keys & used:
                continue
            used |= keys
            kept.append((net_i, rid))
            capital += 1000.0 * (5 if "|triangular|" in rid else 4)
        out.append(f"  de-duplicated (one route per shared exchange book, pool or Solana mint): {len(kept)} route(s), "
                   f"net {usd(sum(k[0] for k in kept))} on {usd(capital)} of buckets.")
    out.append("")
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
        # Solana routes were not recorded on the second day: their second-day
        # evidence is the triggered executable-quote test (audit3/NOTES.md,
        # 2026-09-27 ~16:45 UTC): executable profit > 0 over >= 10 triggers
        r0 = per[stems[0]][2] if stems[0] in per else None
        if trig and r0 is not None and r0.get("chain") == "solana":
            t = trig.get(rid)
            if t is None:
                marks.append("triggered test: no trigger")
                full = False
            else:
                marks.append(f"triggered test: {t['triggers']} triggers, model {usd(t['model_sum'])}, executable "
                             f"{usd(t['exe_sum'])} (after the swap: {usd(t.get('after_sum'))}), "
                             f"{t['exe_positive_share']:.0%} positive: {'PASS' if t['passes_rule'] else 'fail'}")
                full = bool(per[stems[0]][0]) and bool(t["passes_rule"])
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
