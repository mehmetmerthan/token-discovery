"""The live scripts cannot arm, and their small pure parts do what they say.

``live_once``, ``live_status`` and ``rehearse_live`` are the scripts an
operator runs by hand.  The property that matters most is one no fixture
can show by running them: that no path through them constructs a trader
that can send.  So their source is read here, and every construction of a
trader or the rails must say ``armed=False`` in so many words, with no flag,
no environment read and no config key that could change it.
"""

from __future__ import annotations

import ast
import io
from pathlib import Path

import pytest

from arbsim.live.evm_trade import encode_swap_v2

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LIVE_SCRIPTS = ("live_once.py", "live_status.py", "rehearse_live.py")
ARMABLE = ("EvmTrader", "KuCoinTrader", "SafetyRails")


def _tree(name: str) -> ast.Module:
    return ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))


def _called(node: ast.Call) -> str:
    return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")


class TestNothingHereCanArm:
    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_every_trader_and_the_rails_are_built_with_armed_false_literally(self, name):
        calls = [n for n in ast.walk(_tree(name)) if isinstance(n, ast.Call) and _called(n) in ARMABLE]
        assert calls, f"{name} builds no trader at all?"
        for call in calls:
            armed = [k for k in call.keywords if k.arg == "armed"]
            assert len(armed) == 1, f"{name}:{call.lineno} {_called(call)} does not say armed=False"
            value = armed[0].value
            assert isinstance(value, ast.Constant) and value.value is False, (
                f"{name}:{call.lineno} arms from something other than the literal False"
            )
            assert not any(k.arg is None for k in call.keywords), f"{name}:{call.lineno} passes **kwargs"

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_no_flag_environment_or_config_key_mentions_arming(self, name):
        tree = _tree(name)
        options = [
            arg.value
            for node in ast.walk(tree)
            if isinstance(node, ast.Call) and _called(node) == "add_argument"
            for arg in node.args
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str)
        ]
        assert options and not any("arm" in option.lower() for option in options)
        attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert "environ" not in attributes and "getenv" not in attributes

    def test_the_confirmation_refuses_piped_input(self, monkeypatch, capsys):
        from scripts import live_once

        monkeypatch.setattr(live_once.sys, "stdin", io.StringIO("POP 50.00\n"))
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("input() must not be reached"))
        assert live_once.ask_at_terminal("POP 50.00") is None
        assert "typed at a terminal" in capsys.readouterr().out


class TestRehearsalDecoding:
    def test_a_v2_swap_decodes_back_to_its_arguments(self):
        from scripts.rehearse_live import decode_swap_v2

        path = ["0xa3cfb853339b77f385b994799b015cb04b208fe6", "0x55d398326f99059ff775485246999027b3197955"]
        data = encode_swap_v2(26_219 * 10**18, 12345, path, "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266", 1_790_000_000)
        assert decode_swap_v2(data) == {
            "amount_in": 26_219 * 10**18,
            "min_out": 12345,
            "path": path,
            "recipient": "0xf39fd6e51aad88f6f4ce6ab8827279cfffb92266",
            "deadline": 1_790_000_000,
        }

    def test_a_wrong_path_offset_is_caught(self):
        from scripts.rehearse_live import decode_swap_v2

        path = ["0x" + "1" * 40, "0x" + "2" * 40]
        data = encode_swap_v2(1, 1, path, "0x" + "3" * 40, 1)
        broken = data[:10] + data[10:138] + f"{0xC0:064x}" + data[202:]
        with pytest.raises(ValueError):
            decode_swap_v2(broken)
        with pytest.raises(ValueError):
            decode_swap_v2("0xdeadbeef")


class TestStatusContext:
    def test_token_addresses_come_as_symbol_equals_address(self):
        from scripts.live_status import parse_tokens

        assert parse_tokens(["pop=0x" + "a" * 40]) == {"POP": "0x" + "a" * 40}
        with pytest.raises(SystemExit):
            parse_tokens(["POP=a3cf"])

    def test_the_exposure_names_the_chain_symbol_and_tokens(self):
        from scripts.live_status import context

        exposure = {"chain": "bsc", "cex_symbol": "POP-USDT", "base_token": "0xpop", "quote_token": "0xusdt"}
        assert context(exposure, []) == {
            "chain": "bsc", "symbol": "POP-USDT", "tokens": {"POP": "0xpop", "USDT": "0xusdt"},
        }

    def test_without_an_exposure_the_last_planned_cycle_does(self):
        from scripts.live_status import context

        log = [
            {"chain": "bsc", "symbol": "POP-USDT",
             "plan": {"hedge_side": "buy", "token_in": "0xpop", "token_out": "0xusdt"}},
            {"stopped": "no trade"},
        ]
        assert context(None, log)["tokens"] == {"POP": "0xpop", "USDT": "0xusdt"}
        assert context(None, []) == {}
