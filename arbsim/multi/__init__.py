"""The multi-route system: find, rank, fund and trade many routes at once.

``docs/multi-route-plan.md`` is the design.  Two processes share one SQLite
file (``store``):

* the scanner (no keys): the route universe (``universe``), KuCoin books and
  BSC pools every second, the live decision on every route, paper trades
  re-priced at our measured latency (``paper``), and every ten minutes the
  score and the list (``score``);
* the trader (keys): the allocator, the transfers and the multi-route loop.

Everything a route is judged on comes from the venues and the chain: fees by
symbol class, the pool's own fee tier, gas, depth, transfer status, and what
our own latency leaves of a gap.
"""
