"""Shared loader for the audit scripts in this directory (read-only on out/)."""
from __future__ import annotations

import json
import os
import sys

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
DAY2 = os.path.join(ROOT, "out", "taker_reality_pop_day2.jsonl")
FINAL = os.path.join(ROOT, "out", "taker_reality_final.jsonl")
REDERIVE = os.path.join(ROOT, "docs", "evidence-2026-09-24", "code", "rederive")


def load_jsonl(path: str, route: str | None = None, limit: int | None = None) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            if route is not None and row.get("route") != route:
                continue
            rows.append(row)
            if limit is not None and len(rows) >= limit:
                break
    rows.sort(key=lambda r: r["t"])
    return rows


def by_route(path: str) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for row in load_jsonl(path):
        out.setdefault(row["route"], []).append(row)
    return out


def usd(x: float) -> str:
    return f"${x:,.2f}"
