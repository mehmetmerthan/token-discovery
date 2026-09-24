"""What the live books say is open, and what would close it -- printed, never sent.

``scripts/live_status.py`` reads both venues and the rails' files; this
module holds the parts that are reading and arithmetic, so they can be
tested without either venue.

The audit log is the source.  Every transaction is written down before it
is sent (``stage: intent``) and again when its fate is known (``mined``,
``unknown``, or ``not sent``); a cycle that ends holding something writes an
``exposed`` event with its whole outcome.  So "what is unresolved" is a
question the log answers: an intent with no later ``mined`` or ``not sent``
for the same hash, and the latest ``exposed`` outcome -- less whatever a
human has since written off with a ``resolved`` record.

The log is append-only, so nothing in it can be marked handled after the
fact.  Without that record an exposure flattened by hand was reprinted,
with its unwind order, for ever: an operator who checked again was told
to sell the same tokens a second time, and ``live_status`` could never
exit 0 again.  ``resolve`` appends one ``resolved`` record naming the swap's
hash or the hedge's clientOid, after the human has reconciled both venues;
it is the one write this module makes, and it sends nothing.

The unwind planner turns that outcome into the orders that would flatten
it.  It prints and returns them; nothing here can send.  The order of its
steps is the order a human should act in, because the wrong order is how
one open position becomes two:

1. A swap whose outcome is unknown is resolved first -- by its receipt, or,
   if it is still pending past its deadline, by a cancel at its nonce.
   Hedging a swap that never ran opens the very position the hedge closes.
2. A hedge that may or may not exist is looked up by its clientOid.
   Re-placing it on a guess is how one hedge becomes two.
3. Only then is the remainder flattened: on the exchange by the order the
   hedge would have been, or on chain by swapping it back.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path

from .cycle import DEFAULT_CEX_MARGIN_BPS
from .evm_trade import replacement_fees
from .kucoin_trade import SymbolRules, format_decimal, to_decimal
from .safety import EXPOSURE_FILE, KILL_FILE

RESOLVED_STAGES = ("mined", "not sent")


def read_jsonl(path: Path) -> list[dict]:
    """Every readable line; an unreadable one is reported as such, not dropped."""
    if not path.exists():
        return []
    records: list[dict] = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not line.strip():
            continue
        try:
            value = json.loads(line)
        except ValueError:
            records.append({"event": "unreadable", "line": number})
            continue
        if isinstance(value, dict):
            records.append(value)
    return records


@dataclass
class Books:
    """The rails' own files, read without the rails (which would create them)."""

    exposure: dict | None = None
    exposure_problem: str = ""
    halted: str = ""


def read_books(directory: Path) -> Books:
    books = Books()
    path = directory / EXPOSURE_FILE
    if path.exists():
        try:
            books.exposure = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            books.exposure_problem = f"{EXPOSURE_FILE} unreadable: {exc}"
    kill = directory / KILL_FILE
    if kill.exists():
        try:
            books.halted = kill.read_text(encoding="utf-8").strip() or "KILL file present"
        except OSError:
            books.halted = "KILL file present"
    return books


RESOLVED_EVENT = "resolved"


def _refs(record: dict) -> set[str]:
    """What names a record: a transaction's hash, a hedge's clientOid."""
    return {
        str(value).lower()
        for value in (record.get("tx"), record.get("dex_tx"), record.get("cex_client_oid"))
        if value
    }


def resolved_refs(audit: list[dict]) -> set[str]:
    """Every hash and clientOid a human has written off as handled."""
    refs: set[str] = set()
    for record in audit:
        if record.get("event") == RESOLVED_EVENT:
            refs.update(str(ref).lower() for ref in record.get("refs") or [] if ref)
    return refs


def unresolved_transactions(audit: list[dict]) -> list[dict]:
    """Every transaction written down as sent and never as mined or not sent.

    Returned in the order they were intended, each with its last known
    stage: ``intent`` (the process stopped between writing and learning)
    or ``unknown`` (the trader waited and no receipt came).  One a human
    has resolved is left out.
    """
    handled = resolved_refs(audit)
    latest: dict[str, dict] = {}
    order: list[str] = []
    for record in audit:
        tx = record.get("tx")
        stage = record.get("stage")
        if not tx or not stage:
            continue
        if tx not in latest:
            order.append(tx)
            latest[tx] = dict(record)
        else:
            merged = latest[tx]
            for key, value in record.items():
                if key not in merged or key == "stage":
                    merged[key] = value
    return [
        latest[tx]
        for tx in order
        if latest[tx].get("stage") not in RESOLVED_STAGES and str(tx).lower() not in handled
    ]


def open_exposures(audit: list[dict]) -> list[dict]:
    """Every cycle that ended holding something and was never resolved, oldest first."""
    handled = resolved_refs(audit)
    return [
        record
        for record in audit
        if record.get("event") == "exposed" and not (_refs(record) & handled)
    ]


def latest_exposure(audit: list[dict]) -> dict | None:
    """The most recent unresolved cycle that ended holding something, or ``None``."""
    exposures = open_exposures(audit)
    return exposures[-1] if exposures else None


class NothingToResolve(ValueError):
    """The reference names nothing open in the audit log, or says nothing."""


def resolve(audit_path: Path, ref: str, note: str, now: float | None = None) -> dict:
    """Write off one open exposure or unresolved transaction; return the record.

    ``ref`` is a swap's hash or a hedge's clientOid, as ``live_status``
    prints them.  It must name something still open -- a typo would
    otherwise write off nothing and leave the operator believing the books
    were clean -- and ``note`` must say what was done, since the log is the
    only account of it.  Every hash and clientOid of the exposure it names
    is resolved with it.  Appended and flushed like every audit record.
    """
    ref = (ref or "").strip()
    note = (note or "").strip()
    if not ref:
        raise NothingToResolve("name the swap's hash or the hedge's clientOid to resolve")
    if not note:
        raise NothingToResolve("say what was done: the note is the only record of it")
    audit = read_jsonl(audit_path)
    wanted = ref.lower()
    matched = [record for record in open_exposures(audit) if wanted in _refs(record)]
    matched += [record for record in unresolved_transactions(audit) if wanted in _refs(record)]
    if not matched:
        raise NothingToResolve(f"{ref} names no open exposure or unresolved transaction")
    refs = sorted({wanted}.union(*(_refs(record) for record in matched)))
    line = {
        "t": round(time.time() if now is None else now, 3),
        "event": RESOLVED_EVENT,
        "ref": ref,
        "refs": refs,
        "note": note,
    }
    with audit_path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(line) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return line


def nonce_gap(latest: int, pending: int) -> int:
    """Transactions from this address a node holds but has not mined."""
    return max(0, pending - latest)


def nonce_state(nonce: int | None, latest: int, pending: int) -> str:
    """What the wallet's nonces say about an unmined transaction at ``nonce``.

    Below the next mined nonce, something else was mined there, so this one
    never can be.  Between mined and pending, a node holds a transaction at
    that nonce -- this one or its replacement -- and a cancel can take the
    nonce.  At or above pending, no node the endpoint knows holds it: it was
    dropped or never arrived, and the nonce is free.
    """
    if nonce is None:
        return "nonce not recorded"
    if nonce < latest:
        return f"nonce {nonce} is already used on chain: this transaction can never be mined"
    if nonce < pending:
        return f"nonce {nonce} is held in the mempool: still pending, or replaceable by a cancel"
    return f"nonce {nonce} is not in the mempool: dropped or never arrived; the nonce is free"


@dataclass
class UnwindStep:
    """One thing a human would do, in order, and exactly what it would send."""

    venue: str
    action: str
    order: dict = field(default_factory=dict)


def _hedge_filled(record: dict) -> Decimal:
    fill = record.get("fill") or {}
    return to_decimal(str(fill.get("dealSize") or "0"))


def unwind_plan(
    record: dict,
    *,
    rules: SymbolRules | None = None,
    best_bid: float = 0.0,
    best_ask: float = 0.0,
    margin_bps: float = DEFAULT_CEX_MARGIN_BPS,
    current_fees: dict | None = None,
    wallet_base: Decimal | None = None,
    base_decimals: int | None = None,
) -> list[UnwindStep]:
    """The orders that would flatten an exposed cycle, in the order to act.

    ``record`` is the ``exposed`` (or ``unknown``) event's outcome as the
    cycle wrote it.  Prices and rules are the exchange's now; the limit is
    the book's top less the margin for a sale and plus it for a buy, rounded
    toward the stricter side, exactly as the hedge's own limit is.
    """
    steps: list[UnwindStep] = []
    chain = record.get("chain") or "the chain"
    symbol = record.get("cex_symbol") or ""
    direction = record.get("direction") or ""

    if record.get("dex_unknown"):
        nonce = record.get("dex_nonce")
        order: dict = {"read": "eth_getTransactionReceipt", "tx": record.get("dex_tx")}
        steps.append(
            UnwindStep(
                chain,
                f"resolve swap {record.get('dex_tx')} first: read its receipt. Mined: hedge or "
                "reverse what it moved by hand, book it in exposure.json, then run this tool "
                f"with --resolve {record.get('dex_tx')} --note \"what was done\". Still pending "
                f"past its deadline: cancel it at nonce {nonce} (below). Do not hedge until it "
                "is known.",
                order,
            )
        )
        stuck = record.get("dex_fees") or {}
        if nonce is not None and stuck and current_fees is not None:
            steps.append(
                UnwindStep(
                    chain,
                    f"cancel at nonce {nonce}: a zero-value transfer to the wallet itself, "
                    "priced to outbid the stuck transaction",
                    {"nonce": nonce, "value": 0, "to": "the wallet itself", "gas": 21_000,
                     **replacement_fees(stuck, current_fees)},
                )
            )
        return steps

    if record.get("hedge_unknown"):
        client_oid = record.get("cex_client_oid") or ""
        steps.append(
            UnwindStep(
                "kucoin",
                f"find the hedge by its clientOid {client_oid} among {symbol or 'the market'}'s "
                "done orders before anything else: it may have filled. The clientOid lookup sees "
                "only active orders, and 'order not exist' there is also what a settled IOC "
                "order answers, so it proves nothing. Never place the hedge again on that "
                "answer. With a key set, this tool reads both.",
                {
                    "method": "GET",
                    "endpoint": f"/api/v1/orders?status=done&symbol={symbol}&currentPage=1&pageSize=50",
                    "match": f"clientOid == {client_oid}",
                    "active only": f"/api/v1/order/client-order/{client_oid}",
                },
            )
        )
        return steps

    hedge_size = to_decimal(str(record.get("hedge_size") or "0"))
    filled = _hedge_filled(record)
    if record.get("dex_delivered_out") is None and direction == "buy_dex_sell_cex":
        steps.append(
            UnwindStep(
                chain,
                "what the swap delivered was not measured: read the wallet's balance of the "
                "token and compare with the books before flattening anything",
                {"read": "balanceOf", "token": record.get("base_token")},
            )
        )
        return steps
    if hedge_size <= 0:
        steps.append(
            UnwindStep(
                chain,
                "nothing to flatten on the exchange: the swap delivered nothing measurable. "
                "The quote it spent is a loss; find out why the token delivered nothing "
                "before any further cycle",
                {},
            )
        )
        return steps
    residual = hedge_size - filled
    if residual <= 0:
        steps.append(UnwindStep("kucoin", "nothing to flatten: the hedge filled in full", {}))
        return steps

    # A sale on the exchange was the hedge of a buy on chain: the tokens it
    # did not sell are still held. A buy on the exchange was the hedge of a
    # sale on chain: the tokens it did not buy back are owed.
    sell_on_cex = direction == "buy_dex_sell_cex"
    side = "sell" if sell_on_cex else "buy"
    margin = to_decimal(margin_bps) / Decimal(10_000)
    if rules is not None:
        size = rules.round_size(residual)
        top = to_decimal(best_bid if sell_on_cex else best_ask)
        if top > 0:
            limit = rules.round_price(top * (1 - margin) if sell_on_cex else top * (1 + margin), side)
            problem = rules.refusal(size=size, price=limit)
            order = {
                "symbol": rules.symbol,
                "side": side,
                "type": "limit",
                "timeInForce": "IOC",
                "price": format_decimal(limit),
                "size": format_decimal(size),
            }
            if problem:
                action = (
                    f"the exchange would refuse a {side} of {format_decimal(size)}: {problem}. "
                    "Flatten on chain instead (below), or hold it and write it down"
                )
            else:
                action = (
                    f"{side} {format_decimal(size)} {rules.base_currency} on {rules.symbol}, "
                    f"immediate-or-cancel at {format_decimal(limit)}"
                    + (f"; {format_decimal(residual - size)} stays below the size step" if residual > size else "")
                )
            steps.append(UnwindStep("kucoin", action, order))
        else:
            steps.append(UnwindStep("kucoin", f"no {'bid' if sell_on_cex else 'ask'} on {symbol} to price a {side} against", {}))
    else:
        steps.append(UnwindStep("kucoin", f"{symbol}'s rules could not be read; no order is priced", {}))

    swap = {
        "chain": chain,
        "token_in": record.get("base_token") if sell_on_cex else record.get("quote_token"),
        "token_out": record.get("quote_token") if sell_on_cex else record.get("base_token"),
    }
    if sell_on_cex:
        swap["amount_in"] = format_decimal(residual)
        if base_decimals is not None:
            swap["amount_in_raw"] = int(residual.scaleb(base_decimals))
        action = f"or swap the {format_decimal(residual)} held back to the quote token on chain"
        if wallet_base is not None and wallet_base < residual:
            action += (
                f" -- but the wallet shows only {format_decimal(wallet_base)}: reconcile "
                "before doing either"
            )
    else:
        swap["amount_out"] = format_decimal(residual)
        action = f"or buy the {format_decimal(residual)} owed back on chain, with the quote the sale returned"
    steps.append(UnwindStep(chain, action, swap))
    return steps
