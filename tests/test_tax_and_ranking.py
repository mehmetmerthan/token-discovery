"""Tests for the two defects the day-one run exposed in screening.

Both concern the same token. GIGGLE booked $168.26 -- 76% of all taker
profit -- from a gap that cleared cost in 100% of 4,318 cycles and never
closed, and was ranked first with a score of 1326, thirteen times the
runner-up. Its contract charges 5% on transfer each way, so 500 bps of tax
sat against a gap that never exceeded 488 bps: every one of those 190
trades would have lost money.

The tax screen removes the cause. The ranking change removes the reward for
it, which matters independently: a tax is only one of several ways a price
difference becomes permanent, and the others have no contract to probe.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from arbsim.config import Config
from arbsim.discovery.tax import (
    SELECTOR_DECIMALS,
    TransferTaxScreen,
    keccak256,
    selector,
)
from arbsim.exchanges.evm_rpc import RpcReverted, RpcUnavailable
from arbsim.report.aggregate import (
    PERSISTENT_GAP_MULTIPLE,
    PERSISTENT_GAP_RATE,
    RouteSummary,
    TokenSummary,
)

from .factories import make_pool, make_route


class TestSelectorDerivation:
    def test_keccak_matches_the_known_empty_vector(self):
        """Ethereum's keccak-256, which is not NIST SHA3-256."""
        assert (
            keccak256(b"").hex()
            == "c5d2460186f7233c927e7db2dcc703c0e500b653ca82273b7bfad8045d85a470"
        )

    def test_derived_selectors_match_the_hardcoded_ones(self):
        """Cross-check against constants arrived at independently."""
        from arbsim.exchanges import evm_rpc

        assert selector("decimals()") == evm_rpc.SELECTOR_DECIMALS
        assert selector("token0()") == evm_rpc.SELECTOR_TOKEN0
        assert selector("token1()") == evm_rpc.SELECTOR_TOKEN1
        assert selector("getReserves()") == evm_rpc.SELECTOR_GET_RESERVES



class _BatchFromCall:
    """Gives a stub the batch semantics the real client has.

    A batch succeeds or fails as one request; within a successful batch an
    individual call that reverts comes back as ``None``. Modelling that is
    the point -- it is exactly the distinction the screen relies on.
    """

    async def call_batch(self, chain: str, to: str, selectors: list[str]):
        results = []
        for data in selectors:
            try:
                results.append(await self.call(chain, to, data))
            except RpcReverted:
                results.append(None)
        return results


class _StubRpc(_BatchFromCall):
    """Answers the tax getters a scripted set of tokens implements.

    Every real ERC-20 answers ``decimals()``, and the screen asks it first to
    tell "no fee getters" apart from "could not reach this token at all".
    ``unreachable`` models a token that answers nothing, and ``dead`` an
    endpoint that is down.
    """

    def __init__(
        self,
        answers: dict[str, dict[str, int]],
        supported=("bsc", "base"),
        unreachable: tuple[str, ...] = (),
        dead: bool = False,
    ):
        self.answers = {k.lower(): v for k, v in answers.items()}
        self.supported = supported
        self.unreachable = {a.lower() for a in unreachable}
        self.dead = dead
        self.calls = 0

    def supports(self, chain: str) -> bool:
        return chain in self.supported

    async def call(self, chain: str, to: str, data: str) -> str:
        self.calls += 1
        if self.dead:
            raise RpcUnavailable("all endpoints failed")
        if to.lower() in self.unreachable:
            raise RpcReverted("no code at address")
        if data == SELECTOR_DECIMALS:
            return "0x" + f"{18:064x}"
        for signature, value in self.answers.get(to.lower(), {}).items():
            if selector(signature) == data:
                return "0x" + f"{value:064x}"
        # A node that answers "no such function" raises RpcReverted; only
        # that may be read as a pass. A throttled or dead endpoint raises
        # RpcUnavailable and must make the whole verdict unsound.
        raise RpcReverted("execution reverted")


def _route(token: str, address: str, chain: str = "bsc"):
    return make_route(
        token_symbol=token,
        pool=make_pool(chain_id=chain, base_address=address),
    )


class TestTransferTaxScreen:
    @pytest.mark.asyncio
    async def test_a_taxed_token_is_dropped(self):
        rpc = _StubRpc({"0xgiggle": {"buyTotalFees()": 5, "sellTotalFees()": 5}})
        routes = [_route("GIGGLE", "0xgiggle"), _route("AERO", "0xaero", "base")]
        kept, taxed = await TransferTaxScreen(rpc).screen(routes)
        assert [r.token_symbol for r in kept] == ["AERO"]
        assert taxed["GIGGLE"] == {"buyTotalFees()": 5, "sellTotalFees()": 5}

    @pytest.mark.asyncio
    async def test_a_clean_token_survives(self):
        rpc = _StubRpc({})
        routes = [_route("AERO", "0xaero", "base")]
        kept, taxed = await TransferTaxScreen(rpc).screen(routes)
        assert len(kept) == 1
        assert taxed == {}

    @pytest.mark.asyncio
    async def test_an_implausible_return_is_not_read_as_a_tax(self):
        """A four-byte collision must not drop a good route."""
        rpc = _StubRpc({"0xaero": {"totalFees()": 10**24}})
        kept, taxed = await TransferTaxScreen(rpc).screen(
            [_route("AERO", "0xaero", "base")]
        )
        assert len(kept) == 1
        assert taxed == {}

    @pytest.mark.asyncio
    async def test_a_route_with_no_token_address_is_refused(self):
        """The GIGGLE leak: unprobed must not be read as clean.

        GIGGLE had two routes on the same taxed contract. The one carrying a
        base address was correctly dropped; the one without was never probed
        and traded twenty times on a 5% tax. The old filter tested
        ``if taxes:`` against a default of ``{}``, which cannot tell "checked
        and clean" from "not checked".
        """
        rpc = _StubRpc({})
        kept, rejected = await TransferTaxScreen(rpc).screen(
            [_route("GIGGLE", "", "bsc")]
        )
        assert kept == []
        assert "GIGGLE" in rejected

    @pytest.mark.asyncio
    async def test_a_token_that_answers_nothing_is_refused(self):
        """An address with no contract cannot be certified clean."""
        rpc = _StubRpc({}, unreachable=("0xghost",))
        screen = TransferTaxScreen(rpc)
        kept, rejected = await screen.screen([_route("GHOST", "0xghost", "bsc")])
        assert kept == []
        # Counted once per attempt: the probe is retried before being
        # refused, so a blinking endpoint does not cost a run.
        assert screen.unreachable >= 1
        assert screen.unverifiable == 1

    @pytest.mark.asyncio
    async def test_a_dead_endpoint_does_not_certify_everything_clean(self):
        """The worst failure mode: a screen that passes when it cannot see.

        Fee probes alone cannot detect this -- an absent function and a dead
        endpoint both just raise -- which is why a control call goes first.
        """
        rpc = _StubRpc({"0xgiggle": {"buyTotalFees()": 5}}, dead=True)
        kept, rejected = await TransferTaxScreen(rpc).screen(
            [_route("GIGGLE", "0xgiggle"), _route("AERO", "0xaero", "base")]
        )
        assert kept == []
        assert set(rejected) == {"GIGGLE", "AERO"}

    @pytest.mark.asyncio
    async def test_throttling_partway_through_does_not_certify_a_token(self):
        """How the taxed token got through the second time.

        The probe fires up to 15 eth_calls per token. Public endpoints
        throttle partway through a burst, and until the RPC errors were
        split, a throttled call was indistinguishable from "no such
        function" -- so a token whose fee getters were never reached came
        back as clean. One unanswered signature makes the verdict unsound.
        """

        class ThrottleAfter(_BatchFromCall):
            """Answers decimals(), then starts refusing like a real endpoint."""

            def __init__(self, budget: int):
                self.budget = budget

            def supports(self, chain: str) -> bool:
                return True

            async def call(self, chain: str, to: str, data: str) -> str:
                if data == SELECTOR_DECIMALS:
                    return "0x" + f"{18:064x}"
                if self.budget <= 0:
                    raise RpcUnavailable("all endpoints failed: 429")
                self.budget -= 1
                raise RpcReverted("execution reverted")

        screen = TransferTaxScreen(ThrottleAfter(budget=3))
        kept, rejected = await screen.screen([_route("GIGGLE", "0xgiggle")])
        assert kept == []
        assert "GIGGLE" in rejected
        assert screen.unreachable >= 1

    @pytest.mark.asyncio
    async def test_a_fully_answered_probe_still_passes_a_clean_token(self):
        """Fail-closed must not degrade into refuse-everything."""
        screen = TransferTaxScreen(_StubRpc({}))
        kept, rejected = await screen.screen(
            [_route("AERO", "0xaero", "base"), _route("TUT", "0xtut")]
        )
        assert {r.token_symbol for r in kept} == {"AERO", "TUT"}
        assert rejected == {}
        assert screen.unreachable == 0

    @pytest.mark.asyncio
    async def test_an_unsupported_chain_is_kept_not_refused(self):
        """Non-EVM routes are already unconfirmable and so already untradeable.

        Dropping them here would double-count that, and keeping them changes
        nothing about whether they can trade.
        """
        rpc = _StubRpc({}, supported=("bsc",))
        kept, rejected = await TransferTaxScreen(rpc).screen(
            [_route("SOLTOKEN", "SoLaNaAddr", "solana")]
        )
        assert [r.token_symbol for r in kept] == ["SOLTOKEN"]
        assert rejected == {}

    @pytest.mark.asyncio
    async def test_a_clean_token_is_still_kept(self):
        """Failing closed must not mean refusing everything."""
        rpc = _StubRpc({})
        kept, rejected = await TransferTaxScreen(rpc).screen(
            [_route("AERO", "0xaero", "base")]
        )
        assert [r.token_symbol for r in kept] == ["AERO"]
        assert rejected == {}

    @pytest.mark.asyncio
    async def test_each_token_is_probed_once_however_many_routes(self):
        rpc = _StubRpc({})
        routes = [_route("AERO", "0xaero", "base") for _ in range(5)]
        screen = TransferTaxScreen(rpc)
        await screen.screen(routes)
        assert len(screen.cache) == 1

    @pytest.mark.asyncio
    async def test_unsupported_chains_are_left_alone(self):
        """No reader for the chain means no evidence, so no rejection."""
        rpc = _StubRpc({}, supported=("bsc",))
        kept, taxed = await TransferTaxScreen(rpc).screen(
            [_route("SOLTOK", "0xsol", "solana")]
        )
        assert len(kept) == 1
        assert rpc.calls == 0

    @pytest.mark.asyncio
    async def test_no_rpc_means_no_screening(self):
        routes = [_route("AERO", "0xaero", "base")]
        kept, taxed = await TransferTaxScreen(None).screen(routes)
        assert kept == routes


def _token(opportunity_rate: float, ticks: int, headroom: float = 50.0,
           edge_multiple: float = 6.0):
    """``edge_multiple`` is the gap as a multiple of break-even.

    GIGGLE sat at 5.8x, TUT at 1.65x, so the default here reproduces the
    pathological case and tests override it for the benign one.
    """
    config = Config()
    route = RouteSummary(route=make_route())
    route.ticks = ticks
    route.chain_confirmed_cycles = ticks  # a route we can confirm
    route.opportunity_rate = opportunity_rate
    route.breakeven_bps = 50.0
    route.edge_mean_bps = 50.0 * edge_multiple
    route.edge_p90_bps = 50.0 + headroom
    route.capacity_usd = 300.0
    summary = TokenSummary(token="X", routes=[route], config=config)
    summary.capital_usd = 1_000.0
    return summary


class TestNeverClosingGapIsNotAnEdge:
    def test_a_gap_present_in_every_cycle_is_excluded(self):
        """The GIGGLE signature: 100% opportunity rate over 4,318 cycles."""
        token = _token(opportunity_rate=1.0, ticks=4_318)
        assert token.gap_never_closes
        assert not token.is_viable
        assert token.score() == 0.0

    def test_an_intermittent_gap_is_still_an_edge(self):
        """AERO showed one in 39% of cycles, VIRTUAL in 68%."""
        for rate in (0.39, 0.68):
            token = _token(opportunity_rate=rate, ticks=4_318)
            assert not token.gap_never_closes
            assert token.is_viable

    def test_a_constant_but_small_edge_is_not_excluded(self):
        """The TUT false positive: 100% of cycles at only 1.65x cost.

        Frequency alone convicted it. A gap that is always present but
        barely above a cheap chain's break-even is a small steady edge, not
        an unreachable price -- TUT carried no transfer tax and its gap had
        since flipped sign, which is what a real edge does.
        """
        token = _token(opportunity_rate=1.0, ticks=4_318, edge_multiple=1.65)
        assert not token.gap_never_closes
        assert token.is_viable

    def test_magnitude_alone_is_not_enough_either(self):
        """A large but intermittent gap is the best case, not the worst."""
        token = _token(opportunity_rate=0.40, ticks=4_318, edge_multiple=6.0)
        assert not token.gap_never_closes

    def test_a_short_window_is_not_enough_to_convict(self):
        """Ten cycles of a genuine gap must not be read as permanence."""
        token = _token(opportunity_rate=1.0, ticks=10)
        assert not token.gap_never_closes
        assert token.is_viable

    def test_the_thresholds_sit_between_the_observed_cases(self):
        """Both must separate the real pathology from the benign cases."""
        assert 0.68 < PERSISTENT_GAP_RATE <= 1.0
        # GIGGLE 326.2/56.2 = 5.8x; TUT 90.2/54.7 = 1.65x.
        assert 1.65 < PERSISTENT_GAP_MULTIPLE < 5.8


class TestRankingUsesTheSustainableFigure:
    """A ranking is a list of things to go and trade, so it must be feasible.

    Ranking on the unconstrained projection put ETHFI first in a
    thirty-minute run, score 895, on zero trades -- claiming $1,377/hr from
    an Ethereum pool turning over $143k a day, while its own participation-
    limited figure said $4.01/hr. The two tokens below are identical in
    every respect except the flow their venues carry, which is exactly the
    difference the old formula could not see.
    """

    def _token(self, pool_volume: float, profit_usd: float = 0.0):
        config = Config()
        pool = make_pool(volume_24h_usd=pool_volume)
        route = RouteSummary(route=make_route(pool=pool))
        route.route.cex_volume_24h_usd = pool_volume
        route.ticks = 360
        route.chain_confirmed_cycles = 360  # confirmable
        route.opportunity_rate = 0.5
        route.breakeven_bps = 50.0
        route.edge_mean_bps = 60.0
        route.edge_p90_bps = 100.0
        route.capacity_usd = 300.0
        route.profit_usd = profit_usd
        route.trades = 1 if profit_usd else 0

        token = TokenSummary(token="X", routes=[route], config=config)
        token.capital_usd = 1_000.0
        token.duration_hours = 0.5
        return token

    def test_a_thin_market_cannot_outrank_a_deep_one_on_the_same_edge(self):
        """Identical gaps, different flow: the ranking must tell them apart."""
        thin = self._token(pool_volume=10_000.0)
        deep = self._token(pool_volume=10_000_000.0)
        assert thin.projected_usd_per_hour == pytest.approx(
            deep.projected_usd_per_hour
        ), "the old structural term genuinely cannot distinguish these"
        assert thin.sustainable_usd_per_hour < deep.sustainable_usd_per_hour
        assert thin.score() < deep.score()

    def test_realised_profit_still_dominates_a_projection(self):
        """A measurement outranks a projection; it is evidence, not a model."""
        measured = self._token(pool_volume=10_000.0, profit_usd=5.0)
        projected = self._token(pool_volume=10_000.0)
        assert measured.score() > projected.score()

    def test_the_score_is_built_from_the_sustainable_figure(self):
        token = self._token(pool_volume=10_000.0)
        weight = 0.5 + 0.5 * min(1.0, 300.0 / 1_000.0)
        assert token.score() == pytest.approx(
            token.sustainable_usd_per_hour * weight, rel=1e-6
        )


class TestTransientFailuresAreRetried:
    """Refusing an unverifiable token is right; refusing a blink is not.

    A public-endpoint outage during the probe pass made all 119 routes
    unverifiable inside one second. The screen was correct and the run was
    lost anyway, which is the wrong trade for a failure that clears in
    seconds.
    """

    class _FlakyRpc(_BatchFromCall):
        """Fails every probe until ``heal_after`` attempts have been made."""

        def __init__(self, heal_after: int):
            self.attempts = 0
            self.heal_after = heal_after

        def supports(self, chain: str) -> bool:
            return True

        async def call(self, chain: str, to: str, data: str) -> str:
            if data == SELECTOR_DECIMALS:
                self.attempts += 1
                if self.attempts <= self.heal_after:
                    raise RpcUnavailable("all endpoints failed")
                return "0x" + f"{18:064x}"
            raise RpcReverted("execution reverted")

    @pytest.mark.asyncio
    async def test_a_blink_is_retried_and_the_route_survives(self):
        screen = TransferTaxScreen(self._FlakyRpc(heal_after=1))
        kept, rejected = await screen.screen([_route("AERO", "0xaero", "base")])
        assert [r.token_symbol for r in kept] == ["AERO"]
        assert rejected == {}

    @pytest.mark.asyncio
    async def test_a_sustained_outage_still_refuses(self):
        """Retrying must not become trusting."""
        screen = TransferTaxScreen(self._FlakyRpc(heal_after=99))
        kept, rejected = await screen.screen([_route("AERO", "0xaero", "base")])
        assert kept == []
        assert "AERO" in rejected


class TestUnconfirmableRoutesDoNotRank:
    """A pool the chain reader cannot answer books nothing, ever.

    Over 24 hours CVX ranked *first* with zero trades, on a Curve pool that
    exposes coins()/balances() rather than getReserves(). T and SKY did the
    same; SKY showed a 414.8 bps edge and 47.2% opportunity rate it had no
    way to act on, with not a single rejection recorded because it never
    reached tier-2 at all. A ranking is a list of things to go and trade.
    """

    def _token(self, *, confirmed: int, trades: int = 0, ticks: int = 4_319):
        config = Config()
        route = RouteSummary(route=make_route())
        route.ticks = ticks
        route.chain_confirmed_cycles = confirmed
        route.trades = trades
        route.opportunity_rate = 0.47
        route.breakeven_bps = 130.0
        route.edge_mean_bps = 185.0
        route.edge_p90_bps = 414.8
        route.capacity_usd = 300.0
        token = TokenSummary(token="SKY", routes=[route], config=config)
        token.capital_usd = 1_000.0
        token.duration_hours = 24.0
        return token

    def test_a_never_confirmed_route_scores_zero(self):
        token = self._token(confirmed=0)
        assert not token.is_tradeable
        assert token.score() == 0.0

    def test_a_never_confirmed_route_is_not_viable(self):
        """Even with 284 bps of apparent headroom."""
        token = self._token(confirmed=0)
        assert token.headroom_bps > 280
        assert not token.is_viable

    def test_a_confirmable_route_is_unaffected(self):
        token = self._token(confirmed=4_000)
        assert token.is_tradeable
        assert token.is_viable

    def test_a_route_that_traded_counts_as_tradeable(self):
        """Trades are proof by construction, whatever the counter says."""
        token = self._token(confirmed=0, trades=5)
        assert token.is_tradeable

    def test_a_fresh_route_is_not_condemned_before_it_runs(self):
        """Zero ticks means no evidence, not bad evidence."""
        token = self._token(confirmed=0, ticks=0)
        assert token.is_tradeable


class TestBreakevenIsQuotedAtTheTradedSize:
    """Gas is fixed, so cost in basis points depends entirely on size.

    BNKR reported a break-even of 182.7 bps and a headroom of -119.6 while
    trading 23 times at a median realised 42.7 bps. The figure was right for
    $300 and meaningless for the ~$87 it actually traded. Seven of the twelve
    tokens that traded showed negative headroom for this reason alone.
    """

    class _Trade:
        def __init__(self, notional: float):
            self.notional_usd = notional

    class _Bot:
        def __init__(self, sizes):
            self.trades = [
                TestBreakevenIsQuotedAtTheTradedSize._Trade(s) for s in sizes
            ]

    def _reference(self, sizes, nominal=300.0):
        from arbsim.report.aggregate import _reference_notional

        return _reference_notional(self._Bot(sizes), nominal)

    def test_an_untraded_route_still_uses_the_nominal_size(self):
        assert self._reference([]) == pytest.approx(300.0)

    def test_a_traded_route_uses_its_median_clip(self):
        assert self._reference([50.0, 87.0, 250.0]) == pytest.approx(87.0)

    def test_one_outsized_clip_does_not_move_the_figure(self):
        """The median is chosen over the mean for exactly this."""
        assert self._reference([80.0, 85.0, 90.0, 5_000.0]) == pytest.approx(87.5)

    def test_zero_sized_records_are_ignored(self):
        assert self._reference([0.0, 0.0, 100.0]) == pytest.approx(100.0)

    def test_smaller_trades_imply_a_higher_breakeven(self):
        """The property the column was getting wrong, stated directly."""
        from arbsim.sim.quoting import breakeven_spread_bps

        route = make_route(gas_usd=0.15)
        config = Config()
        at_nominal = breakeven_spread_bps(route, config, 300.0, 0.0, 0.0)
        at_traded = breakeven_spread_bps(route, config, 87.0, 0.0, 0.0)
        assert at_traded > at_nominal
