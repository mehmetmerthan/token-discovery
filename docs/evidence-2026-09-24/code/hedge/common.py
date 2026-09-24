"""Tiny keyless HTTP helper for the hedge survey (stdlib only)."""

import json
import os
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
RAW = os.path.join(HERE, "raw")
os.makedirs(RAW, exist_ok=True)

TOKENS = ["POP", "HANA", "UB", "AKE", "MUBARAK", "AIOZ", "TOKEN"]
PREFIXES = ["", "1000", "10000", "100000", "1000000", "1M", "1K"]


def get(url, params=None, tries=3, save=None):
    if params:
        url = url + "?" + urllib.parse.urlencode(params)
    last = None
    for i in range(tries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 hedge-survey", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=25) as r:
                body = r.read().decode("utf-8")
            data = json.loads(body)
            if save:
                with open(os.path.join(RAW, save), "w", encoding="utf-8") as f:
                    json.dump(data, f)
            return data
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    return {"_error": repr(last), "_url": url}


def f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def depth_within(bids, asks, pct, mult=1.0):
    """USD depth per side within pct of mid. Levels are [price, qty_in_base_units*mult]."""
    if not bids or not asks:
        return None, None
    mid = (bids[0][0] + asks[0][0]) / 2
    b = sum(p * q * mult for p, q in bids if p >= mid * (1 - pct / 100))
    a = sum(p * q * mult for p, q in asks if p <= mid * (1 + pct / 100))
    return b, a
