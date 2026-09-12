"""Measure DexScreener against on-chain truth for the current candidates.

The simulator's entire output rests on one input: the DEX price reported by
DexScreener.  That feed has never been checked against the chain.  If it
lags, part of every "edge" the simulator found is really our own staleness,
and the guards in ``arbsim`` cannot detect it -- the reference cross-check
compares two numbers from the same snapshot, so both go stale together and
still agree.

This harness samples three sources on a timer and writes one JSONL record
per pool per tick:

* **DexScreener** -- the price the simulator currently trades on.
* **Chain RPC** -- the same pool, read directly. Ground truth.
* **KuCoin** -- top of book, identical for both, so it isolates the DEX side.

Nothing in ``arbsim/`` is modified or imported *by*; this reads from it.

Two distinct questions get answered at once, because the candidate pools
split into two kinds:

``reported`` pools
    Genuine constant product. Reserves *are* the price on both sides, so any
    difference is pure feed staleness.

``synthetic`` pools
    Concentrated liquidity, where the simulator invents balanced reserves
    from TVL and takes the feed's price on trust. Reading ``slot0`` tests
    the staleness *and* that approximation, which has never been validated.

Usage::

    python -m scripts.measure_feed_lag --duration 3600 --interval 3
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from arbsim.config import STABLE_SYMBOLS, WRAPPED_NATIVE_MAP
from arbsim.exchanges.dexscreener import DexScreenerClient
from arbsim.exchanges.http import HttpClient
from arbsim.exchanges.kucoin import KuCoinClient

from scripts.evm_rpc import EvmRpcClient, PoolIdentity, PUBLIC_ENDPOINTS

logger = logging.getLogger("measure")

EVM_CHAINS = tuple(PUBLIC_ENDPOINTS)


@dataclass
class Target:
    """One pool to measure, and everything needed to interpret it."""

    token: str
    cex_symbol: str
    chain: str
    dex: str
    pool_address: str
    pair_label: str
    reserve_source: str
    labels: tuple[str, ...]
    liquidity_usd: float
    identity: PoolIdentity | None = None
    base_address: str = ""
    quote_address: str = ""
    base_symbol: str = ""
    quote_symbol: str = ""
    inverted: bool | None = None
    """True when the pool's token0 is our *quote*, so the RPC price needs
    inverting to line up with the feed's base/quote convention."""

    @property
    def key(self) -> str:
        return f"{self.chain}:{self.pool_address.lower()}"

    @property
    def ready(self) -> bool:
        return self.identity is not None and self.inverted is not None


def load_targets(report_path: Path, chains: tuple[str, ...], tokens: set[str]) -> list[Target]:
    """Read the candidate pools straight out of a finished run's report.

    ``report.json`` is used rather than ``routes.csv`` because only the JSON
    carries pool addresses, and measuring the exact pools the simulator
    priced is the whole point -- a re-run of discovery might select others.
    """
    payload = json.loads(report_path.read_text(encoding="utf-8"))
    targets: list[Target] = []
    seen: set[str] = set()

    for token_summary in payload.get("tokens", []):
        token = token_summary.get("token", "")
        if tokens and token not in tokens:
            continue
        for route in token_summary.get("all_routes", []):
            pool = route.get("pool") or {}
            chain = (pool.get("chain") or "").lower()
            if chain not in chains:
                continue
            address = pool.get("pair_address") or ""
            if not address:
                continue
            target = Target(
                token=token,
                cex_symbol=route.get("cex_symbol", f"{token}-USDT"),
                chain=chain,
                dex=pool.get("dex", ""),
                pool_address=address,
                pair_label=pool.get("pair", ""),
                reserve_source=pool.get("reserve_source", ""),
                labels=tuple(pool.get("labels") or []),
                liquidity_usd=float(pool.get("liquidity_usd") or 0.0),
            )
            if target.key in seen:
                continue
            seen.add(target.key)
            targets.append(target)

    targets.sort(key=lambda item: -item.liquidity_usd)
    return targets


async def bootstrap(
    targets: list[Target], dex: DexScreenerClient, rpc: EvmRpcClient
) -> list[Target]:
    """Resolve each pool's token layout once, before sampling begins.

    Token addresses, decimals and the pool's family are static, so they are
    read once here rather than on every tick.  Orientation is settled at the
    same time: the chain reports a price as token1-per-token0 while the feed
    reports it as quote-per-base, and those two orderings are unrelated.
    """
    by_chain: dict[str, list[Target]] = {}
    for target in targets:
        by_chain.setdefault(target.chain, []).append(target)

    for chain, chain_targets in by_chain.items():
        pools = await dex.refresh_pairs(
            chain, [target.pool_address for target in chain_targets]
        )
        for target in chain_targets:
            record = pools.get(target.pool_address.lower())
            if record is None:
                logger.warning("no feed record for %s, dropping", target.key)
                continue
            target.base_address = record.base_address.lower()
            target.quote_address = record.quote_address.lower()
            target.base_symbol = record.base_symbol.strip().upper()
            target.quote_symbol = record.quote_symbol.strip().upper()

            try:
                identity = await rpc.identify_pool(chain, target.pool_address)
            except Exception as exc:  # noqa: BLE001 - one bad pool must not stop the sweep
                logger.warning("could not identify %s: %s", target.key, exc)
                continue

            target.identity = identity
            if identity.token0 == target.base_address:
                target.inverted = False
            elif identity.token0 == target.quote_address:
                target.inverted = True
            else:
                logger.warning(
                    "%s: chain tokens %s/%s match neither feed side %s/%s",
                    target.key,
                    identity.token0,
                    identity.token1,
                    target.base_address,
                    target.quote_address,
                )

    ready = [target for target in targets if target.ready]
    logger.info("%d of %d pools ready to measure", len(ready), len(targets))
    return ready


def quote_price_usd(target: Target, tickers: dict[str, dict]) -> float:
    """USD value of the pool's quote asset.

    Stablecoins are taken at par, matching the simulator.  Anything else is
    priced from the same KuCoin market the strategy would trade against, so
    both sources are converted identically and the comparison isolates the
    DEX side.
    """
    symbol = WRAPPED_NATIVE_MAP.get(target.quote_symbol, target.quote_symbol)
    if symbol in STABLE_SYMBOLS:
        return 1.0
    ticker = tickers.get(f"{symbol}-USDT")
    if not ticker:
        return 0.0
    bid = _to_float(ticker.get("buy"))
    ask = _to_float(ticker.get("sell"))
    if bid <= 0 or ask <= 0:
        return 0.0
    return 0.5 * (bid + ask)


def edge_bps(dex_price_usd: float, cex_bid: float, cex_ask: float) -> float:
    """Best cross-exchange gap available to a taker, before costs.

    Mirrors the screening calculation in ``RouteBot.screen`` so the numbers
    are directly comparable to what the simulator acted on.
    """
    if dex_price_usd <= 0 or cex_bid <= 0 or cex_ask <= 0:
        return float("nan")
    sell_cex = (cex_bid / dex_price_usd - 1.0) * 10_000.0
    buy_cex = (1.0 - cex_ask / dex_price_usd) * 10_000.0
    return max(sell_cex, buy_cex)


@dataclass
class Sampler:
    """Drives one sampling pass over every ready target."""

    targets: list[Target]
    dex: DexScreenerClient
    rpc: EvmRpcClient
    kucoin: KuCoinClient
    output: Path
    samples: int = 0
    failures: int = 0
    _handle: object = field(default=None, repr=False)

    async def tick(self) -> int:
        """Sample all three sources once and append the records."""
        by_chain: dict[str, list[Target]] = {}
        for target in self.targets:
            by_chain.setdefault(target.chain, []).append(target)

        started = time.time()
        tickers, *chain_results = await asyncio.gather(
            self.kucoin.fetch_tickers(),
            *(self._sample_chain(chain, items) for chain, items in by_chain.items()),
            return_exceptions=True,
        )
        if isinstance(tickers, BaseException):
            logger.warning("ticker fetch failed: %s", tickers)
            return 0

        written = 0
        for result in chain_results:
            if isinstance(result, BaseException):
                logger.debug("chain sample failed: %s", result)
                continue
            for target, feed, reading, block in result:
                record = self._build_record(
                    target, feed, reading, block, tickers, started
                )
                if record is None:
                    self.failures += 1
                    continue
                self._write(record)
                written += 1
        self.samples += written
        return written

    async def _sample_chain(self, chain: str, targets: list[Target]):
        """Read the feed, the chain and the block height for one chain."""
        feed_task = self.dex.refresh_pairs(
            chain, [target.pool_address for target in targets]
        )
        block_task = self.rpc.block_number(chain)
        read_tasks = [self.rpc.read_pool(target.identity) for target in targets]

        feed, block, *readings = await asyncio.gather(
            feed_task, block_task, *read_tasks, return_exceptions=True
        )
        feed = feed if isinstance(feed, dict) else {}
        block = block if isinstance(block, int) else 0

        output = []
        for target, reading in zip(targets, readings):
            if isinstance(reading, BaseException):
                reading = None
            output.append(
                (target, feed.get(target.pool_address.lower()), reading, block)
            )
        return output

    def _build_record(self, target, feed, reading, block, tickers, tick_started):
        """Assemble one comparable observation, or None if incomplete."""
        if feed is None or reading is None:
            return None
        feed_price_native = feed.price_native
        if feed_price_native <= 0 or reading.price_token1_per_token0 <= 0:
            return None

        rpc_price_native = (
            1.0 / reading.price_token1_per_token0
            if target.inverted
            else reading.price_token1_per_token0
        )
        divergence = (rpc_price_native / feed_price_native - 1.0) * 10_000.0

        quote_usd = quote_price_usd(target, tickers)
        ticker = tickers.get(target.cex_symbol) or {}
        cex_bid = _to_float(ticker.get("buy"))
        cex_ask = _to_float(ticker.get("sell"))

        feed_price_usd = feed_price_native * quote_usd
        rpc_price_usd = rpc_price_native * quote_usd

        return {
            "t": round(tick_started, 3),
            "token": target.token,
            "cex_symbol": target.cex_symbol,
            "chain": target.chain,
            "dex": target.dex,
            "pool": target.pool_address,
            "pair": target.pair_label,
            "kind": reading.kind,
            "reserve_source": target.reserve_source,
            "labels": list(target.labels),
            "liquidity_usd": target.liquidity_usd,
            "block": block,
            "feed_price_native": feed_price_native,
            "rpc_price_native": rpc_price_native,
            "divergence_bps": divergence,
            "quote_usd": quote_usd,
            "feed_price_usd": feed_price_usd,
            "rpc_price_usd": rpc_price_usd,
            "feed_price_usd_reported": feed.price_usd,
            "cex_bid": cex_bid,
            "cex_ask": cex_ask,
            "edge_feed_bps": edge_bps(feed_price_usd, cex_bid, cex_ask),
            "edge_rpc_bps": edge_bps(rpc_price_usd, cex_bid, cex_ask),
        }

    def _write(self, record: dict) -> None:
        if self._handle is None:
            self.output.parent.mkdir(parents=True, exist_ok=True)
            self._handle = self.output.open("a", encoding="utf-8")
        self._handle.write(json.dumps(record, default=str) + "\n")
        self._handle.flush()

    def close(self) -> None:
        if self._handle is not None:
            self._handle.close()
            self._handle = None


def _to_float(value: object) -> float:
    if value is None or value == "":
        return 0.0
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 0.0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="measure_feed_lag",
        description=(
            "Compare DexScreener prices against on-chain truth for the pools "
            "the simulator currently trades. Read-only: no orders, no keys."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--report", default="out/report/report.json")
    parser.add_argument("--out", default="out/measure/feed_lag.jsonl")
    parser.add_argument("--duration", type=float, default=600.0)
    parser.add_argument("--interval", type=float, default=3.0)
    parser.add_argument(
        "--chains", default=",".join(EVM_CHAINS), help="EVM chains to measure"
    )
    parser.add_argument("--tokens", default="", help="optional token allowlist")
    parser.add_argument("--max-pools", type=int, default=10)
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser


async def run(args: argparse.Namespace) -> int:
    chains = tuple(
        chain.strip().lower() for chain in args.chains.split(",") if chain.strip()
    )
    tokens = {t.strip().upper() for t in args.tokens.split(",") if t.strip()}

    report_path = Path(args.report)
    if not report_path.exists():
        print(
            f"No report at {report_path}. Run `python -m arbsim run` first.",
            file=sys.stderr,
        )
        return 1

    targets = load_targets(report_path, chains, tokens)[: args.max_pools]
    if not targets:
        print(f"No pools on {chains} in {report_path}.", file=sys.stderr)
        return 1

    print(f"Measuring {len(targets)} pools on {', '.join(chains)}:")
    for target in targets:
        print(
            f"  {target.token:9s} {target.chain:5s} {target.dex:12s} "
            f"{target.pair_label:16s} {target.reserve_source:10s} "
            f"${target.liquidity_usd:>12,.0f}"
        )

    async with HttpClient(rate_per_second=4.0) as dex_http, HttpClient(
        rate_per_second=8.0
    ) as kucoin_http, EvmRpcClient() as rpc:
        dex = DexScreenerClient(dex_http)
        kucoin = KuCoinClient(kucoin_http)

        print("\nResolving token layouts on chain...")
        ready = await bootstrap(targets, dex, rpc)
        if not ready:
            print("No pool could be resolved on chain.", file=sys.stderr)
            return 1
        for target in ready:
            assert target.identity is not None
            print(
                f"  {target.token:9s} {target.pair_label:16s} "
                f"chain-kind={target.identity.kind:3s} "
                f"decimals={target.identity.decimals0}/{target.identity.decimals1} "
                f"{'inverted' if target.inverted else 'aligned'}"
            )

        sampler = Sampler(
            targets=ready,
            dex=dex,
            rpc=rpc,
            kucoin=kucoin,
            output=Path(args.out),
        )
        deadline = time.time() + args.duration
        print(
            f"\nSampling every {args.interval:.0f}s for "
            f"{args.duration / 60:.1f} min -> {args.out}\n"
        )
        index = 0
        try:
            while time.time() < deadline:
                started = time.monotonic()
                written = await sampler.tick()
                index += 1
                remaining = max(0.0, deadline - time.time())
                print(
                    f"  tick {index:>4}  {written:>2} samples  "
                    f"{time.monotonic() - started:>4.1f}s  "
                    f"total {sampler.samples:>5}  "
                    f"{remaining / 60:>5.1f} min left",
                    flush=True,
                )
                if time.time() >= deadline:
                    break
                await asyncio.sleep(
                    max(0.0, args.interval - (time.monotonic() - started))
                )
        except KeyboardInterrupt:
            print("\nInterrupted; data written so far is intact.")
        finally:
            sampler.close()

        print(
            f"\n{sampler.samples} samples written to {args.out} "
            f"({sampler.failures} incomplete). "
            f"RPC requests: {rpc.request_count}, endpoint rotations: "
            f"{rpc.rotation_count}"
        )
        print(f"\nNow run:  python -m scripts.analyse_feed_lag --input {args.out}")
    return 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(levelname)-7s %(message)s",
        stream=sys.stderr,
    )
    logging.getLogger("arbsim").setLevel(logging.WARNING)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
