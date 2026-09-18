"""Tests for the limits that stand between a bug and real money.

Everything the simulator got wrong cost time. The same class of mistake in
this package costs money, so these test the refusals rather than the happy
path: that an unarmed system refuses, that caps are checked against what was
recorded rather than what the caller believes, that a kill file stops
trading even when our own accounting says all is well, and that an
unwritable audit log is itself a reason to stop.
"""

from __future__ import annotations

import json
import time

import pytest

from arbsim.live.credentials import (
    KUCOIN_KEY,
    KUCOIN_PASSPHRASE,
    KUCOIN_SECRET,
    MissingCredentials,
    load_kucoin,
    require_kucoin,
)
from arbsim.live.safety import (
    KILL_FILE,
    LimitBreached,
    SafetyRails,
    TradingHalted,
    reconcile,
)


def _rails(tmp_path, **kwargs) -> SafetyRails:
    defaults = dict(directory=tmp_path, armed=True, max_trade_usd=50.0)
    defaults.update(kwargs)
    return SafetyRails(**defaults)


class TestArming:
    """A default that trades is a default that trades by accident."""

    def test_the_default_is_not_armed(self, tmp_path):
        assert SafetyRails(directory=tmp_path).armed is False

    def test_an_unarmed_system_refuses_every_order(self, tmp_path):
        rails = SafetyRails(directory=tmp_path)
        with pytest.raises(LimitBreached, match="not armed"):
            rails.check(1.0)

    def test_arming_is_checked_before_the_caps(self, tmp_path):
        """A dry run should say 'not armed', not name a cap it also fails."""
        rails = SafetyRails(directory=tmp_path, armed=False, max_trade_usd=10.0)
        with pytest.raises(LimitBreached, match="not armed"):
            rails.check(1_000_000.0)


class TestCaps:
    def test_a_trade_inside_every_cap_passes(self, tmp_path):
        _rails(tmp_path).check(25.0)

    def test_the_per_trade_cap_binds(self, tmp_path):
        with pytest.raises(LimitBreached, match="per-trade cap"):
            _rails(tmp_path).check(50.01)

    def test_a_non_positive_notional_is_refused(self, tmp_path):
        for bad in (0.0, -1.0):
            with pytest.raises(LimitBreached, match="non-positive"):
                _rails(tmp_path).check(bad)

    def test_the_daily_notional_cap_counts_what_was_recorded(self, tmp_path):
        rails = _rails(tmp_path, max_daily_notional_usd=100.0)
        for _ in range(4):
            rails.check(25.0)
            rails.note_order(25.0)
            rails.note_settled(0.0)
        with pytest.raises(LimitBreached, match="daily notional"):
            rails.check(1.0)

    def test_open_positions_are_capped(self, tmp_path):
        rails = _rails(tmp_path, max_open_positions=1)
        rails.check(10.0)
        rails.note_order(10.0)
        with pytest.raises(LimitBreached, match="already open"):
            rails.check(10.0)

    def test_settling_frees_a_position_slot(self, tmp_path):
        rails = _rails(tmp_path, max_open_positions=1)
        rails.check(10.0)
        rails.note_order(10.0)
        rails.note_settled(0.5)
        rails.check(10.0)

    def test_the_order_count_is_capped(self, tmp_path):
        rails = _rails(tmp_path, max_orders_per_day=2, max_open_positions=99)
        for _ in range(2):
            rails.check(1.0)
            rails.note_order(1.0)
        with pytest.raises(LimitBreached, match="orders today"):
            rails.check(1.0)

    def test_a_new_day_rolls_the_daily_counters(self, tmp_path):
        rails = _rails(tmp_path, max_daily_notional_usd=30.0)
        rails.check(25.0)
        rails.note_order(25.0)
        rails.note_settled(0.0)
        tomorrow = time.time() + 86_400
        rails.check(25.0, now=tomorrow)


class TestLossLimitHalts:
    """A loss cap that only declines the next order is not a loss cap."""

    def test_reaching_the_loss_limit_halts_rather_than_declines(self, tmp_path):
        rails = _rails(tmp_path, max_daily_loss_usd=5.0)
        rails.note_settled(-5.0)
        with pytest.raises(TradingHalted):
            rails.check(1.0)

    def test_a_halt_outlives_a_recovery_in_the_book(self, tmp_path):
        rails = _rails(tmp_path, max_daily_loss_usd=5.0)
        rails.note_settled(-5.0)
        with pytest.raises(TradingHalted):
            rails.check(1.0)
        rails.note_settled(100.0)
        with pytest.raises(TradingHalted):
            rails.check(1.0)


class TestKillSwitch:
    def test_a_kill_file_stops_trading(self, tmp_path):
        rails = _rails(tmp_path)
        rails.check(1.0)
        (tmp_path / KILL_FILE).write_text("stop", encoding="utf-8")
        with pytest.raises(TradingHalted):
            rails.check(1.0)

    def test_the_kill_file_is_read_before_our_own_accounting(self, tmp_path):
        """A halt must take effect even when we believe all is well."""
        rails = _rails(tmp_path, max_trade_usd=1e9, max_daily_notional_usd=1e9)
        (tmp_path / KILL_FILE).write_text("stop", encoding="utf-8")
        with pytest.raises(TradingHalted):
            rails.check(1.0)

    def test_halting_writes_a_file_that_survives_a_restart(self, tmp_path):
        """Otherwise a supervisor restarts straight into the cause."""
        rails = _rails(tmp_path)
        rails.halt("something looked wrong")
        assert (tmp_path / KILL_FILE).exists()
        revived = _rails(tmp_path)
        halted, reason = revived.is_halted()
        assert halted and "something looked wrong" in reason


class TestAuditLog:
    def test_events_are_appended_as_json_lines(self, tmp_path):
        rails = _rails(tmp_path)
        rails.record("intent", {"symbol": "TUT-USDT", "usd": 50.0})
        rails.record("result", {"filled": True})
        lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        assert [json.loads(line)["event"] for line in lines] == ["intent", "result"]

    def test_every_line_carries_a_timestamp(self, tmp_path):
        rails = _rails(tmp_path)
        rails.record("intent", {})
        row = json.loads((tmp_path / "audit.jsonl").read_text(encoding="utf-8"))
        assert row["t"] > 0

    def test_an_unwritable_audit_log_halts_trading(self, tmp_path, monkeypatch):
        """If we cannot account for what we do, we must not do it."""
        rails = _rails(tmp_path)

        def explode(*args, **kwargs):
            raise OSError("disk full")

        monkeypatch.setattr(type(rails.audit_path), "open", explode)
        rails.record("intent", {})
        with pytest.raises(TradingHalted):
            rails.check(1.0)


class TestReconciliation:
    def test_matching_balances_report_nothing(self):
        assert reconcile({"USDT": 100.0}, {"USDT": 100.0}) == []

    def test_dust_is_within_tolerance(self):
        assert reconcile({"USDT": 100.0}, {"USDT": 100.5}) == []

    def test_a_real_divergence_is_reported(self):
        problems = reconcile({"USDT": 100.0}, {"USDT": 50.0})
        assert len(problems) == 1 and "USDT" in problems[0]

    def test_an_asset_missing_from_the_venue_is_a_divergence(self):
        assert reconcile({"TUT": 1_000.0}, {}) != []

    def test_an_unexpected_asset_is_also_a_divergence(self):
        assert reconcile({}, {"TUT": 1_000.0}) != []


class TestCredentials:
    def test_absent_credentials_are_none_not_an_error(self):
        """Shadow mode runs on public data; absence is normal there."""
        assert load_kucoin({}) is None

    def test_partial_credentials_are_treated_as_absent(self):
        assert load_kucoin({KUCOIN_KEY: "k", KUCOIN_SECRET: "s"}) is None

    def test_complete_credentials_load(self):
        found = load_kucoin(
            {KUCOIN_KEY: "k", KUCOIN_SECRET: "s", KUCOIN_PASSPHRASE: "p"}
        )
        assert found is not None and found.key == "k"

    def test_whitespace_only_counts_as_absent(self):
        blank = {KUCOIN_KEY: "  ", KUCOIN_SECRET: "s", KUCOIN_PASSPHRASE: "p"}
        assert load_kucoin(blank) is None

    def test_require_names_what_is_missing(self):
        with pytest.raises(MissingCredentials, match=KUCOIN_PASSPHRASE):
            require_kucoin({KUCOIN_KEY: "k", KUCOIN_SECRET: "s"})

    def test_the_secret_never_appears_in_a_repr(self):
        """Objects reach logs and tracebacks whatever we intend."""
        found = load_kucoin(
            {
                KUCOIN_KEY: "keykeykey",
                KUCOIN_SECRET: "SUPERSECRET",
                KUCOIN_PASSPHRASE: "PASSPHRASE",
            }
        )
        assert "SUPERSECRET" not in repr(found)
        assert "PASSPHRASE" not in repr(found)
