"""Live trading: the parts that can touch real money.

Kept in its own package so the boundary is visible. Nothing in ``arbsim.sim``
imports from here, and nothing here runs unless explicitly armed -- live mode
requires a command-line flag *and* credentials in the environment, never a
config file, because a default that trades is a default that trades by
accident.

The staging is deliberate:

``shadow``
    Runs the entire decision path against real venues, fetches genuinely
    executable prices from both sides, and records what a trade would have
    realised against what the simulator assumed. Places nothing. This is
    what tells us whether the modelled fill price is right, which decides
    whether real execution is worth building at all.

``live``
    The same path with orders actually sent. Requires arming, hard caps, a
    kill switch and a clean reconciliation before every order.
"""
