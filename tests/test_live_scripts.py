"""The live scripts arm only through one gate, and their small pure parts do what they say.

``live_once``, ``live_status``, ``rehearse_live``, ``kucoin_preflight`` and
``live_run`` are the scripts an operator runs by hand.  The property that
matters most is one no fixture can show by running them: which paths through
them construct a trader that can send.  So their source is read here, and
every construction of a trader or the rails must say ``armed=False`` in so
many words, with no flag, no environment read and no config key that could
change it -- with one exception.

**The exception, authorised by the operator on 2026-09-29** ("Do everything
necessary to get it running live"): ``live_run`` may build its traders and
rails with ``armed=armed``, where ``armed`` is bound exactly once in the
file, as the first result of ``arming_gate(...)`` (``arbsim.live.runner``),
and its one option that mentions arming is ``--arm``.  Every other rule below
binds it as it binds the rest.

The second review showed the literal check alone was not enough: an
edit could arm a trader after construction -- ``replace(trader, armed=...)``,
``cex._armed = ...``, ``rails.armed = ...`` -- and pass it.  So any call that
names ``armed`` must pass the literal ``False``, whatever it calls; no
script assigns or deletes an arming attribute, the rails or the RPC of an
object it holds; and none reaches for ``setattr``, ``__setattr__`` or
``__dict__``, the ways around the traders' own seals.
"""

from __future__ import annotations

import ast
import io
from pathlib import Path

import pytest

from arbsim.live.evm_trade import encode_swap_v2

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
LIVE_SCRIPTS = ("live_once.py", "live_status.py", "rehearse_live.py", "kucoin_preflight.py", "live_run.py",
                "multi_trade.py")
ARMING_SCRIPTS = ("live_run.py", "multi_trade.py")
"""The scripts that may arm, and only with the name the gate binds.
``multi_trade`` joined on 2026-10-02 with the multi-route trader, as the plan
agreed with the owner (``docs/multi-route-plan.md``: "the tripwire gets the
new entry point in the same commit")."""
ARMED_NAME = "armed"
GATE = "arming_gate"
ARMABLE = ("EvmTrader", "KuCoinTrader", "SafetyRails")
SEALED_ATTRIBUTES = ("armed", "_armed", "rails", "rpc", "_sealed")
BYPASSES = ("setattr", "delattr", "__setattr__", "__delattr__", "__dict__", "vars", "__setitem__")


def _tree(name: str) -> ast.Module:
    return ast.parse((SCRIPTS / name).read_text(encoding="utf-8"))


def _called(node: ast.Call) -> str:
    return node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")


def _allowed(name: str, value: ast.AST) -> bool:
    """The literal ``False``, or -- in a script allowed to arm -- the gate's name."""
    if isinstance(value, ast.Constant) and value.value is False:
        return True
    return name in ARMING_SCRIPTS and isinstance(value, ast.Name) and value.id == ARMED_NAME


def _bindings(tree: ast.Module, wanted: str) -> list[ast.AST]:
    """Every node that binds ``wanted`` as a name: assignments of any kind,
    loop and with targets, walrus, arguments, imports, global and nonlocal."""
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        targets: list[ast.AST] = []
        if isinstance(node, ast.Assign):
            targets = list(node.targets)
        elif isinstance(node, (ast.AugAssign, ast.AnnAssign, ast.NamedExpr)):
            targets = [node.target]
        elif isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension)):
            targets = [node.target]
        elif isinstance(node, (ast.With, ast.AsyncWith)):
            targets = [item.optional_vars for item in node.items if item.optional_vars is not None]
        elif isinstance(node, ast.ExceptHandler) and node.name == wanted:
            found.append(node)
        elif isinstance(node, ast.arg) and node.arg == wanted:
            found.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            if any((alias.asname or alias.name).split(".")[0] == wanted for alias in node.names):
                found.append(node)
        elif isinstance(node, (ast.Global, ast.Nonlocal)) and wanted in node.names:
            found.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node.name == wanted:
            found.append(node)
        for target in targets:
            if any(isinstance(part, ast.Name) and part.id == wanted for part in ast.walk(target)):
                found.append(node)
    return found


class TestNothingHereCanArm:
    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_every_trader_and_the_rails_are_built_with_armed_false_literally(self, name):
        calls = [n for n in ast.walk(_tree(name)) if isinstance(n, ast.Call) and _called(n) in ARMABLE]
        assert calls, f"{name} builds no trader at all?"
        for call in calls:
            armed = [k for k in call.keywords if k.arg == "armed"]
            assert len(armed) == 1, f"{name}:{call.lineno} {_called(call)} does not say armed=False"
            value = armed[0].value
            assert _allowed(name, value), (
                f"{name}:{call.lineno} arms from something other than the literal False"
                + (" or the gate's name" if name in ARMING_SCRIPTS else "")
            )
            assert not any(k.arg is None for k in call.keywords), f"{name}:{call.lineno} passes **kwargs"

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_any_call_naming_armed_passes_the_literal_false(self, name):
        """``dataclasses.replace(trader, armed=flag)`` builds an armed copy."""
        for call in (n for n in ast.walk(_tree(name)) if isinstance(n, ast.Call)):
            for keyword in call.keywords:
                if keyword.arg == "armed":
                    assert _allowed(name, keyword.value), (
                        f"{name}:{call.lineno} {_called(call)}(armed=...) is not the literal False"
                    )

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_only_the_arming_scripts_name_the_gate_or_bind_its_name(self, name):
        tree = _tree(name)
        gate_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and _called(n) == GATE]
        bindings = _bindings(tree, ARMED_NAME)
        if name not in ARMING_SCRIPTS:
            assert not gate_calls and not bindings, f"{name} names the arming gate or binds '{ARMED_NAME}'"
            return
        assert len(bindings) == 1, f"{name} binds '{ARMED_NAME}' {len(bindings)} times, not once"
        (binding,) = bindings
        assert isinstance(binding, ast.Assign) and len(binding.targets) == 1, f"{name}:{binding.lineno}"
        target = binding.targets[0]
        assert isinstance(target, ast.Tuple) and isinstance(target.elts[0], ast.Name), (
            f"{name}:{binding.lineno} '{ARMED_NAME}' is not the first of a tuple unpacked from the gate"
        )
        assert target.elts[0].id == ARMED_NAME
        assert all(not (isinstance(e, ast.Name) and e.id == ARMED_NAME) for e in target.elts[1:])
        value = binding.value
        assert isinstance(value, ast.Call) and _called(value) == GATE, (
            f"{name}:{binding.lineno} '{ARMED_NAME}' comes from {ast.unparse(value)[:60]}, not {GATE}(...)"
        )
        assert not any(k.arg is None for k in value.keywords) and not value.args, (
            f"{name}:{binding.lineno} the gate is called with positional or ** arguments"
        )

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_nothing_assigns_arming_the_rails_or_the_rpc_after_construction(self, name):
        for node in ast.walk(_tree(name)):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            for target in targets:
                for part in ast.walk(target):
                    # A script's own class setting up ``self.rpc`` holds no trader.
                    own = isinstance(part, ast.Attribute) and isinstance(part.value, ast.Name) and part.value.id == "self"
                    assert own or not (isinstance(part, ast.Attribute) and part.attr in SEALED_ATTRIBUTES), (
                        f"{name}:{node.lineno} assigns .{part.attr}"
                    )

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_nothing_reaches_around_the_seals(self, name):
        tree = _tree(name)
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert not (names | attributes) & set(BYPASSES), f"{name} uses {(names | attributes) & set(BYPASSES)}"
        strings = {n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)}
        assert "__dict__" not in strings, f"{name} names '__dict__' in a string"

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_nothing_assigns_through_a_call(self, name):
        """``f(x)[k] = v`` writes into whatever ``f`` returned: ``vars()``,
        ``getattr(x, '__dict__')``, or anything else that hands back an
        object's namespace."""
        for node in ast.walk(_tree(name)):
            targets: list[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, (ast.AugAssign, ast.AnnAssign)):
                targets = [node.target]
            elif isinstance(node, ast.Delete):
                targets = list(node.targets)
            for target in targets:
                for part in ast.walk(target):
                    assert not (isinstance(part, ast.Subscript) and isinstance(part.value, ast.Call)), (
                        f"{name}:{node.lineno} assigns into the result of a call"
                    )

    @pytest.mark.parametrize("snippet", [
        "trader = replace(trader, armed=flag)",
        "cex._armed = True",
        "rails.armed = flag",
        "trader.rpc = view",
        "object.__setattr__(cex, '_armed', True)",
        "setattr(rails, 'armed', True)",
        "cex.__dict__['_armed'] = True",
        "del trader.rails",
        # the second review: vars() wrote straight past both runtime seals
        "vars(trader)['armed'] = flag",
        "vars(rails)['armed'] = flag",
        "vars(trader)['rpc'] = view",
        "vars(trader).__setitem__('armed', flag)",
        "getattr(trader, '__dict__')['armed'] = flag",
        "namespace(trader)['armed'] = flag",
    ])
    def test_the_review_edits_would_be_caught(self, snippet, monkeypatch):
        """Each edit the review showed passing the old tripwire, appended to
        live_once's source, fails one of the checks above."""
        source = (SCRIPTS / "live_once.py").read_text(encoding="utf-8") + "\n" + snippet + "\n"
        monkeypatch.setattr(
            __import__(__name__, fromlist=["_tree"]), "_tree", lambda name: ast.parse(source)
        )
        checks = (
            self.test_every_trader_and_the_rails_are_built_with_armed_false_literally,
            self.test_any_call_naming_armed_passes_the_literal_false,
            self.test_nothing_assigns_arming_the_rails_or_the_rpc_after_construction,
            self.test_nothing_reaches_around_the_seals,
            self.test_nothing_assigns_through_a_call,
        )
        failed = 0
        for check in checks:
            try:
                check("live_once.py")
            except AssertionError:
                failed += 1
        assert failed, f"{snippet!r} passed every check"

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
        arming = [option for option in options if "arm" in option.lower()]
        assert options
        if name in ARMING_SCRIPTS:
            assert arming == ["--arm"], f"{name}: options mentioning arming are {arming}, not just --arm"
        else:
            assert not arming, f"{name}: {arming}"
        attributes = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
        assert "environ" not in attributes and "getenv" not in attributes

    def test_the_confirmation_refuses_piped_input(self, monkeypatch, capsys):
        from scripts import live_once

        monkeypatch.setattr(live_once.sys, "stdin", io.StringIO("POP 50.00\n"))
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("input() must not be reached"))
        assert live_once.ask_at_terminal("POP 50.00") is None
        assert "typed at a terminal" in capsys.readouterr().out

    def test_the_session_confirmation_refuses_piped_input(self, monkeypatch, capsys):
        from scripts import live_run

        monkeypatch.setattr(live_run.sys, "stdin", io.StringIO("LIVE WOD 20.00\n"))
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("input() must not be reached"))
        assert live_run.ask_at_terminal("LIVE WOD 20.00") is None
        assert "typed at a terminal" in capsys.readouterr().out

    def test_the_multi_route_confirmation_refuses_piped_input(self, monkeypatch, capsys):
        from scripts import multi_trade

        monkeypatch.setattr(multi_trade.sys, "stdin", io.StringIO("LIVE MULTI 300.00 1234\n"))
        monkeypatch.setattr("builtins.input", lambda *_: pytest.fail("input() must not be reached"))
        assert multi_trade.ask_at_terminal("LIVE MULTI 300.00 1234") is None
        assert "typed at a terminal" in capsys.readouterr().out

    @pytest.mark.parametrize("snippet", [
        "armed = True",
        "armed, why = True, []",
        "armed |= True",
        "for armed in (True,): pass",
        "armed, problems = arming_gate(**options)",
        "armed, problems = some_other_gate(wanted=True)",
        "def f(armed=True): return armed",
        "(armed := True)",
    ])
    def test_a_second_way_to_bind_the_gates_name_would_be_caught(self, snippet, monkeypatch):
        """Appended to live_run's source, each edit fails the binding check."""
        source = (SCRIPTS / "live_run.py").read_text(encoding="utf-8") + "\n" + snippet + "\n"
        monkeypatch.setattr(
            __import__(__name__, fromlist=["_tree"]), "_tree", lambda name: ast.parse(source)
        )
        with pytest.raises(AssertionError):
            self.test_only_the_arming_scripts_name_the_gate_or_bind_its_name("live_run.py")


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


class TestTheSealsHoldAtRuntime:
    """What the source checks guard against, refused by the objects too."""

    def _kucoin(self, **kwargs):
        from arbsim.live.credentials import KuCoinCredentials
        from arbsim.live.kucoin_trade import KuCoinTrader

        creds = KuCoinCredentials(key="k", secret="s", passphrase="p")
        return KuCoinTrader(session=None, credentials=creds, armed=False, **kwargs)

    @pytest.mark.parametrize("name", ["_armed", "rails", "_sealed"])
    def test_the_kucoin_traders_arming_and_rails_are_fixed(self, name):
        trader = self._kucoin()
        with pytest.raises(AttributeError, match="decided at construction"):
            setattr(trader, name, True)
        with pytest.raises(AttributeError):
            delattr(trader, name)
        assert trader.armed is False and trader.rails is None

    def test_the_kucoin_trader_has_no_dict_to_write_around_the_guard(self):
        trader = self._kucoin()
        assert not hasattr(trader, "__dict__")
        with pytest.raises(TypeError):
            vars(trader)

    def test_the_kucoin_traders_working_state_still_moves(self):
        trader = self._kucoin()
        trader.requests_sent += 1
        assert trader.requests_sent == 1

    @pytest.mark.parametrize("name", ["armed", "rails", "rpc"])
    def test_the_evm_traders_arming_rails_and_rpc_are_fixed(self, name):
        from .test_evm_trade import _trader

        trader = _trader(armed=False)
        before = getattr(trader, name)
        with pytest.raises(AttributeError, match="decided at construction"):
            setattr(trader, name, object())
        with pytest.raises(AttributeError):
            delattr(trader, name)
        assert getattr(trader, name) is before

    def test_the_rails_arming_is_fixed(self, tmp_path):
        from arbsim.live.safety import SafetyRails

        rails = SafetyRails(tmp_path, armed=False)
        with pytest.raises(AttributeError, match="decided at construction"):
            rails.armed = True
        assert rails.armed is False
        rails.max_trade_usd = 40.0  # the caps are not arming, and tests move them
        assert rails.max_trade_usd == 40.0

    def test_the_evm_trader_has_no_dict_to_write_around_the_seal(self):
        """``vars(trader)['rpc'] = view`` replaced the RPC past the seal."""
        from .test_evm_trade import _trader

        trader = _trader(armed=False)
        assert not hasattr(trader, "__dict__")
        with pytest.raises(TypeError):
            vars(trader)
        with pytest.raises(AttributeError):
            object.__getattribute__(trader, "__dict__")

    def test_the_rails_have_no_dict_to_write_around_the_seal(self, tmp_path):
        from arbsim.live.safety import SafetyRails

        rails = SafetyRails(tmp_path, armed=False)
        assert not hasattr(rails, "__dict__")
        with pytest.raises(TypeError):
            vars(rails)
        assert rails.armed is False


# -- the review of 2026-09-29: arming by another name or position ------------------------------

POSITIONAL_LIMIT = {"EvmTrader": 2, "KuCoinTrader": 2, "SafetyRails": 1}
"""Positional arguments each class may take: EvmTrader(rpc, wallet), KuCoinTrader(session,
credentials), SafetyRails(directory). Arming comes after them, so only a keyword can pass it."""


def _parents(tree: ast.AST) -> dict:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def _in_annotation(node: ast.AST, parents: dict) -> bool:
    child, parent = node, parents.get(node)
    while parent is not None:
        if isinstance(parent, (ast.arg, ast.AnnAssign)) and parent.annotation is child:
            return True
        if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef)) and parent.returns is child:
            return True
        child, parent = parent, parents.get(parent)
    return False


class TestTheArmableClassesAreOnlyEverCalledByName:
    def test_every_script_that_names_a_trader_is_held_to_the_rules(self):
        for path in sorted(SCRIPTS.glob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))
            names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
            names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
            names |= {(alias.asname or alias.name).split(".")[-1] for n in ast.walk(tree)
                      if isinstance(n, (ast.Import, ast.ImportFrom)) for alias in n.names}
            strings = [n.value for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]
            mentioned = (set(ARMABLE) & names) | {cls for cls in ARMABLE if any(cls in text for text in strings)}
            if mentioned:
                assert path.name in LIVE_SCRIPTS, f"{path.name} mentions {sorted(mentioned)} but the tripwire skips it"

    @pytest.mark.parametrize("name", LIVE_SCRIPTS)
    def test_a_trader_class_is_only_called_by_name_and_armed_by_keyword(self, name):
        tree = _tree(name)
        parents = _parents(tree)
        for node in ast.walk(tree):
            cls = node.id if isinstance(node, ast.Name) else node.attr if isinstance(node, ast.Attribute) else ""
            if cls in ARMABLE:
                parent = parents.get(node)
                if isinstance(parent, ast.Call) and parent.func is node:
                    assert len(parent.args) <= POSITIONAL_LIMIT[cls], (
                        f"{name}:{node.lineno} {cls} takes {len(parent.args)} positional arguments; "
                        "arming must be passed by keyword"
                    )
                    assert not any(isinstance(arg, ast.Starred) for arg in parent.args), f"{name}:{node.lineno}"
                    continue
                assert _in_annotation(node, parents), f"{name}:{node.lineno} uses {cls} other than by calling it"
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                for alias in node.names:
                    assert not (alias.name.split(".")[-1] in ARMABLE and alias.asname), (
                        f"{name}:{node.lineno} imports {alias.name} under another name"
                    )
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                assert node.value not in ARMABLE, f"{name}:{node.lineno} names {node.value} in a string"

    @pytest.mark.parametrize("snippet", [
        "Trader = EvmTrader\nTrader(view, wallet, rails, True)",
        "getattr(kt, 'KuCoinTrader')(session, credentials, True, rails=rails)",
        "Rails = SafetyRails\nRails(live_dir, True)",
        "EvmTrader(view, wallet, rails, True)",
        "SafetyRails(live_dir, True)",
        "KuCoinTrader(*parts)",
        "from arbsim.live.evm_trade import EvmTrader as Swapper",
        "build(EvmTrader)",
    ])
    def test_the_reviews_ways_around_would_be_caught(self, snippet, monkeypatch):
        source = (SCRIPTS / "live_run.py").read_text(encoding="utf-8") + "\n" + snippet + "\n"
        monkeypatch.setattr(
            __import__(__name__, fromlist=["_tree"]), "_tree", lambda name: ast.parse(source)
        )
        with pytest.raises(AssertionError):
            self.test_a_trader_class_is_only_called_by_name_and_armed_by_keyword("live_run.py")
