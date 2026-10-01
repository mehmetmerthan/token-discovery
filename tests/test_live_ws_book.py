"""The live path's websocket book state (arbsim/live/ws_book.py), offline."""

from arbsim.live.ws_book import SILENT_AFTER_S, BookState

BIDS = [["0.001496", "1000"], ["0.001495", "2000"]]
ASKS = [["0.001506", "1500"], ["0.001507", "900"]]


def _connected(now=100.0):
    state = BookState()
    state.connect(now)
    state.ack()  # the venue confirmed the subscription
    return state


def test_a_pushed_book_is_served_while_the_feed_is_alive():
    state = _connected()
    assert state.push("POP-USDT", BIDS, ASKS, 1, now=101.0)
    got = state.book("POP-USDT", now=101.5)
    assert got is not None
    book, age, source = got
    assert float(book.best_bid) == 0.001496 and float(book.best_ask) == 0.001506
    assert source == "push" and abs(age - 0.5) < 1e-9


def test_a_silent_feed_serves_nothing():
    state = _connected(now=100.0)
    state.push("POP-USDT", BIDS, ASKS, 1, now=100.0)
    assert state.book("POP-USDT", now=100.0 + SILENT_AFTER_S + 0.1) is None
    state.frame(now=131.0)  # a pong keeps it alive
    assert state.book("POP-USDT", now=131.5) is not None


def test_a_drop_forgets_every_book_until_the_venue_sends_it_again():
    state = _connected()
    state.push("POP-USDT", BIDS, ASKS, 1, now=101.0)
    state.drop()
    assert state.book("POP-USDT", now=101.1) is None
    state.connect(now=105.0)
    state.ack()
    assert state.book("POP-USDT", now=105.1) is None
    state.push("POP-USDT", BIDS, ASKS, 2, now=105.2)
    assert state.book("POP-USDT", now=105.3) is not None


def test_a_seed_never_overwrites_a_push_received_after_it_was_asked_for():
    state = _connected()
    state.push("POP-USDT", BIDS, ASKS, 1, now=104.0)
    assert not state.seed("POP-USDT", [["0.0014", "1"]], [["0.0016", "1"]], 0, 0, requested_at=103.0, now=104.5)
    book, _, source = state.book("POP-USDT", now=104.6)
    assert source == "push" and float(book.best_bid) == 0.001496


def test_a_seed_fills_a_quiet_market_and_a_later_push_replaces_it():
    state = _connected()
    assert state.seed("WOD-USDT", BIDS, ASKS, 0, 7, requested_at=103.0, now=103.2)
    assert state.book("WOD-USDT", now=103.3)[2] == "seed"
    state.push("WOD-USDT", [["0.0015", "10"]], [["0.0016", "10"]], 5, now=110.0)
    assert state.book("WOD-USDT", now=110.1)[2] == "push"


def test_a_crossed_or_empty_book_is_not_kept():
    state = _connected()
    assert not state.push("POP-USDT", [["0.002", "1"]], [["0.001", "1"]], 1, now=101.0)
    assert not state.push("POP-USDT", [], ASKS, 1, now=101.0)
    assert state.book("POP-USDT", now=101.1) is None


def test_a_seed_asked_on_a_connection_that_has_since_dropped_is_refused():
    state = _connected()
    state.drop()
    assert not state.seed("POP-USDT", BIDS, ASKS, 0, 0, requested_at=100.5, now=101.0)


def test_nothing_is_served_until_the_venue_confirms_the_subscription():
    """A subscription refused in silence served a REST seed for an hour (review, 2026-09-29)."""
    state = BookState()
    state.connect(100.0)
    assert state.seed("WOD-USDT", BIDS, ASKS, 0, 7, requested_at=100.5, now=101.0)
    state.frame(3_700.0)  # pongs keep the connection alive
    assert state.book("WOD-USDT", now=3_700.1) is None
    state.ack()
    assert state.book("WOD-USDT", now=3_700.2) is not None
    state.drop()
    state.connect(3_800.0)
    state.push("WOD-USDT", BIDS, ASKS, 9, now=3_800.1)
    assert state.book("WOD-USDT", now=3_800.2) is None  # a new connection needs its own confirmation
