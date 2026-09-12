"""Measure the Solana feed against Jupiter's executable quotes.

Chain confirmation closed the gap on EVM, and the A/B run that followed was
blunt: of 18 simulated trades, 16 were Solana routes priced from the feed
alone because no reader exists for them, and only 2 came from a
chain-confirmed EVM pool.  So every remaining apparent opportunity sits on
the one price source still unverified.

Rather than write four Solana AMM account decoders to check it, this samples
Jupiter, which is where Solana taker flow actually executes.  Its quote is
not another cached feed -- it is the venue, and it answers the question the
simulator asks: what would this size actually receive?

Records are written in the same JSONL schema as
:mod:`scripts.measure_feed_lag`, so ``scripts.analyse_feed_lag`` reads them
unchanged.  Two compatibility fields are chosen deliberately:

``rpc_price_native``
    Jupiter's *spot* price -- executable price with this trade's own impact
    divided out.  Comparing that against the feed's pool price isolates
    **staleness**, which is what the divergence and lag columns then measure.

``edge_rpc_bps``
    computed on Jupiter's *executable* price at realistic size.  That is the
    decision-relevant number, so the edge-survival table answers "would this
    trade have worked", impact included.

The interpretive caveat, stated once and worth remembering: a Jupiter quote
is **routed**, so it may price a different pool than the feed named.  For
deciding executability that is correct.  For attributing a disagreement to
staleness alone it conflates lag with routing, which is why the impact and
route fields are recorded on every sample.

Usage::

    python -m scripts.measure_solana --duration 1800 --interval 12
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

from scripts.jupiter import JupiterClient, Quote
from scripts.measure_feed_lag import Target, edge_bps, load_targets, _to_float

logger = logging.getLogger("measure-solana")

SOLANA_SLOT_SECONDS = 0.4
"""Nominal Solana slot time, for turning a slot lag into seconds."""


@dataclass
class Sampler:
    """Samples the feed, Jupiter and KuCoin on one timer."""

    targets: list[Target]
    dex: DexScreenerClient
    jupiter: JupiterClient
    kucoin: KuCoinClient
    output: Path
    notional_usd: float
    samples: int = 0
    failures: int = 0
    no_quote: int = 0
    _handle: object = field(default=None, repr=False)

    async def tick(self) -> int:
        started = time.time()
        addresses = [target.pool_address for target in self.targets]

        feed, tickers = await asyncio.gather(
            self.dex.refresh_pairs("solana", addresses),
            self.kucoin.fetch_tickers(),
            return_exceptions=True,
        )
        if isinstance(feed, BaseException) or isinstance(tickers, BaseException):
            logger.debug("feed or ticker fetch failed")
            return 0

        # One quote per *token*, not per pool. A Jupiter quote is routed, so
        # every pool of the same token receives the identical answer -- three
        # TRUMP pools cost three requests for one number. The free tier's
        # allowance is the binding constraint here, so the duplication was
        # both wasteful and, since those samples are not independent,
        # misleading.
        by_mint: dict[str, list[Target]] = {}
        for target in self.targets:
            record = feed.get(target.pool_address.lower())
            if record is None or record.price_usd <= 0 or not record.base_address:
                continue
            by_mint.setdefault(record.base_address, []).append(target)

        mints = list(by_mint)
        # Quotes are gathered first and the slot read afterwards, so the slot
        # is an upper bound on how far behind each quote could be.
        quotes = await asyncio.gather(
            *(self._quote_for_mint(mint, by_mint[mint], feed) for mint in mints),
            return_exceptions=True,
        )
        current_slot = await self.jupiter.current_slot()

        written = 0
        for mint, quote in zip(mints, quotes):
            if isinstance(quote, BaseException):
                self.failures += len(by_mint[mint])
                continue
            if quote is None:
                self.no_quote += len(by_mint[mint])
                continue
            for target in by_mint[mint]:
                record = self._build_record(
                    target, feed.get(target.pool_address.lower()), quote,
                    tickers, current_slot, started,
                )
                if record is None:
                    self.failures += 1
                    continue
                record["pools_sharing_quote"] = len(by_mint[mint])
                self._write(record)
                written += 1
        self.samples += written
        return written

    async def _quote_for_mint(
        self, mint: str, targets: list[Target], feed: dict
    ) -> Quote | None:
        """Quote ``notional_usd`` of one token into USDC.

        The price hint only sizes the request, so the deepest pool's feed
        price is used -- it is the most likely to be current.
        """
        deepest = max(targets, key=lambda item: item.liquidity_usd)
        record = feed.get(deepest.pool_address.lower())
        if record is None:
            return None
        hint, _ = self.feed_price_usd(record)
        if hint <= 0:
            return None
        return await self.jupiter.price_in_usdc(mint, self.notional_usd, hint)

    @staticmethod
    def feed_price_usd(feed) -> tuple[float, str]:
        """Most precise USD price the feed offers for this pool.

        The feed publishes ``priceUsd`` to about three or four significant
        figures but ``priceNative`` to five.  For a pool quoted in a dollar
        stablecoin those mean the same thing, so the native field is strictly
        better: RAY arrives as ``priceUsd='1.61'`` against
        ``priceNative='1.6115'``, and taking the former imposes a 31 bp
        rounding floor on a token whose real disagreement is being measured
        in tens of basis points.  Using the coarser field would bury the
        signal under the feed's own formatting.

        Pools quoted in a volatile asset fall back to ``priceUsd``, since
        converting the native price would require a second price and
        reintroduce its error.
        """
        symbol = WRAPPED_NATIVE_MAP.get(
            (feed.quote_symbol or "").strip().upper(),
            (feed.quote_symbol or "").strip().upper(),
        )
        if symbol in STABLE_SYMBOLS and feed.price_native > 0:
            return feed.price_native, "price_native"
        return feed.price_usd, "price_usd"

    def _build_record(
        self, target, feed, quote, tickers, current_slot, tick_started
    ) -> dict | None:
        if feed is None:
            return None
        feed_usd, feed_field = self.feed_price_usd(feed)
        if feed_usd <= 0:
            return None
        spot = quote.spot_price
        executable = quote.executable_price
        if spot <= 0 or executable <= 0:
            return None

        ticker = tickers.get(target.cex_symbol) or {}
        cex_bid = _to_float(ticker.get("buy"))
        cex_ask = _to_float(ticker.get("sell"))
        slot_lag = max(0, current_slot - quote.context_slot)

        return {
            "t": round(tick_started, 3),
            "token": target.token,
            "cex_symbol": target.cex_symbol,
            "chain": "solana",
            "dex": target.dex,
            "pool": target.pool_address,
            "pair": target.pair_label,
            "kind": "jupiter",
            "reserve_source": target.reserve_source,
            "labels": list(target.labels),
            "liquidity_usd": target.liquidity_usd,
            "block": quote.context_slot,
            # Compatibility fields: divergence measures staleness, edge
            # survival measures executability. See the module docstring.
            "feed_price_native": feed_usd,
            "rpc_price_native": spot,
            "divergence_bps": (spot / feed_usd - 1.0) * 10_000.0,
            "quote_usd": 1.0,
            "feed_price_usd": feed_usd,
            "feed_price_field": feed_field,
            "feed_price_usd_coarse": feed.price_usd,
            "rpc_price_usd": spot,
            "cex_bid": cex_bid,
            "cex_ask": cex_ask,
            "edge_feed_bps": edge_bps(feed_usd, cex_bid, cex_ask),
            "edge_rpc_bps": edge_bps(executable, cex_bid, cex_ask),
            # Solana-specific detail.
            "jup_spot_price_usd": spot,
            "jup_executable_price_usd": executable,
            "jup_notional_usd": self.notional_usd,
            "price_impact_bps": quote.price_impact * 10_000.0,
            "context_slot": quote.context_slot,
            "slot_lag": slot_lag,
            "quote_age_seconds": round(slot_lag * SOLANA_SLOT_SECONDS, 2),
            "route": list(quote.route_labels),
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


async def bootstrap(targets: list[Target], dex: DexScreenerClient) -> list[Target]:
    """Resolve each pool's base/quote mints from the feed, once."""
    pools = await dex.refresh_pairs(
        "solana", [target.pool_address for target in targets]
    )
    ready: list[Target] = []
    for target in targets:
        record = pools.get(target.pool_address.lower())
        if record is None:
            logger.warning("no feed record for %s, dropping", target.key)
            continue
        target.base_address = record.base_address
        target.quote_address = record.quote_address
        target.base_symbol = record.base_symbol.strip().upper()
        target.quote_symbol = record.quote_symbol.strip().upper()
        if not target.base_address:
            continue
        ready.append(target)
    return ready


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="measure_solana",
        description=(
            "Compare the Solana data feed against Jupiter's executable "
            "quotes. Read-only: no swaps, no keys, no money."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument("--report", default="out/report/report.json")
    parser.add_argument("--out", default="out/measure/solana.jsonl")
    parser.add_argument("--duration", type=float, default=1800.0)
    parser.add_argument(
        "--interval",
        type=float,
        default=12.0,
        help="seconds between cycles; Jupiter's free tier limits throughput",
    )
    parser.add_argument("--tokens", default="", help="optional token allowlist")
    parser.add_argument("--max-pools", type=int, default=10)
    parser.add_argument(
        "--notional",
        type=float,
        default=250.0,
        help="trade size to quote, matching the simulator's max trade",
    )
    parser.add_argument("--verbose", "-v", action="store_true")
    return parser


async def run(args: argparse.Namespace) -> int:
    report_path = Path(args.report)
    if not report_path.exists():
        print(
            f"No report at {report_path}. Run `python -m arbsim run` first.",
            file=sys.stderr,
        )
        return 1

    tokens = {t.strip().upper() for t in args.tokens.split(",") if t.strip()}
    targets = load_targets(report_path, ("solana",), tokens)[: args.max_pools]
    if not targets:
        print(f"No Solana pools in {report_path}.", file=sys.stderr)
        return 1

    async with HttpClient(rate_per_second=4.0) as dex_http, HttpClient(
        rate_per_second=8.0
    ) as kucoin_http, JupiterClient() as jupiter:
        dex = DexScreenerClient(dex_http)
        kucoin = KuCoinClient(kucoin_http)

        print("Resolving mints from the feed...")
        ready = await bootstrap(targets, dex)
        if not ready:
            print("No Solana pool could be resolved.", file=sys.stderr)
            return 1
        for target in ready:
            print(
                f"  {target.token:9s} {target.dex:10s} {target.pair_label:16s} "
                f"{target.reserve_source:10s} ${target.liquidity_usd:>12,.0f} "
                f"mint={target.base_address[:10]}"
            )

        sampler = Sampler(
            targets=ready,
            dex=dex,
            jupiter=jupiter,
            kucoin=kucoin,
            output=Path(args.out),
            notional_usd=args.notional,
        )
        deadline = time.time() + args.duration
        print(
            f"\nQuoting ${args.notional:,.0f} per route every "
            f"{args.interval:.0f}s for {args.duration / 60:.1f} min "
            f"-> {args.out}\n"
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
            f"({sampler.failures} incomplete, {sampler.no_quote} unquotable). "
            f"Jupiter requests: {jupiter.request_count}, "
            f"failures: {jupiter.failure_count}"
        )
        print(
            f"\nNow run:  python -m scripts.analyse_feed_lag "
            f"--input {args.out} --interval {args.interval:.0f}"
        )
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
