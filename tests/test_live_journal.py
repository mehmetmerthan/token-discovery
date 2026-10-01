"""The live journal (arbsim/live/journal.py): one JSON line per event, written only
when a journal is open, never raising into the caller, and redacting any field
named like a credential."""

import asyncio
import json
import logging
from decimal import Decimal

from arbsim.live import journal


def _lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_nothing_is_written_without_an_open_journal(tmp_path):
    journal.event("orphan", value=1)  # a no-op, and no error
    assert not list(tmp_path.iterdir())


def test_an_event_is_one_line_with_both_clocks_and_its_fields(tmp_path):
    path = journal.open_journal(tmp_path, "POP")
    try:
        journal.event("market", phase="decision", price=Decimal("0.001521"), sizes=[1, 2, 3])
        logging.getLogger("arbsim.live.evm_trade").warning("receipt unreadable, asking again")
    finally:
        journal.close_journal()
    lines = _lines(path)
    assert path.name.endswith("_POP.jsonl")
    event = next(line for line in lines if line.get("event") == "market")
    assert event["phase"] == "decision" and event["price"] == "0.001521" and event["sizes"] == [1, 2, 3]
    assert isinstance(event["t"], float) and isinstance(event["mono"], float)
    message = next(line for line in lines if "msg" in line)
    assert message["level"] == "WARNING" and "receipt unreadable" in message["msg"]


def test_fields_named_like_credentials_are_redacted_at_any_depth():
    cleaned = journal.scrub({
        "endpoint": "/api/v1/hf/orders/sync",
        "headers": {"KC-API-SIGN": "x", "KC-API-PASSPHRASE": "y"},
        "nested": [{"secret": "z", "apiKey": "k", "size": "100"}],
        "private_key": "p",
    })
    assert cleaned["endpoint"] == "/api/v1/hf/orders/sync"
    assert cleaned["headers"] == {"KC-API-SIGN": journal.REDACTED, "KC-API-PASSPHRASE": journal.REDACTED}
    assert cleaned["nested"][0] == {"secret": journal.REDACTED, "apiKey": journal.REDACTED, "size": "100"}
    assert cleaned["private_key"] == journal.REDACTED


def test_a_field_that_cannot_be_serialised_does_not_raise(tmp_path):
    class Odd:
        def __repr__(self):
            raise RuntimeError("no repr")

        def __str__(self):
            return "odd"

    path = journal.open_journal(tmp_path, "X")
    try:
        journal.event("odd", thing=Odd(), inf=float("inf"))
    finally:
        journal.close_journal()
    line = next(line for line in _lines(path) if line.get("event") == "odd")
    assert line["thing"] == "odd" and line["inf"] == "inf"


class _Level:
    def __init__(self, price, size):
        self.price, self.size = price, size


class _Book:
    def __init__(self, bid):
        self.bids = [_Level(bid, 100.0)]
        self.asks = [_Level(bid * 1.01, 100.0)]


class _Stream:
    def __init__(self):
        self.calls = 0

    def book(self, symbol):
        self.calls += 1
        bid = 1.0 if self.calls < 3 else 1.1
        return _Book(bid), 0.05, "push"


class _Reading:
    price_native = 1.02
    reserve_base = 1000.0
    reserve_quote = 1020.0
    block = 7


class _Rpc:
    async def read_price(self, chain, pool, base, quote):
        return _Reading()


def test_the_tape_records_book_changes_and_pool_reads(tmp_path):
    path = journal.open_journal(tmp_path, "T")

    async def run():
        tape = journal.Tape(_Stream(), "POP-USDT", _Rpc(), "bsc", "0xpool", "0xa", "0xb",
                            book_every=0.01, pool_every=0.02)
        tape.start()
        await asyncio.sleep(0.2)
        await tape.stop()
        return tape

    try:
        tape = asyncio.run(run())
    finally:
        journal.close_journal()
    lines = _lines(path)
    books = [line for line in lines if line.get("event") == "tape_book"]
    pools = [line for line in lines if line.get("event") == "tape_pool"]
    assert len(books) == 2 == tape.books  # recorded on change only: 1.0, then 1.1
    assert pools and pools[0]["price_native"] == 1.02 and pools[0]["block"] == 7
