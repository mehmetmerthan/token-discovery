"""Which source edits get past tests/test_live_scripts.py's arming tripwire.

Nothing here is executed except the tripwire's own AST checks.  Each snippet
is appended, as TEXT, to scripts/live_once.py's source and handed to the
five checks exactly as the project's own
``test_the_review_edits_would_be_caught`` does (by replacing the test
module's ``_tree``).  The snippets are parsed, never run, never written to
any repo file, and nothing is constructed or armed.

A snippet "passes" when all five checks raise nothing: the tripwire would
not notice that edit.  Controls from the project's own list must be caught.

Run:  venv/Scripts/python.exe audit3/review/live/repro_guard_bypass.py
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

import tests.test_live_scripts as guard  # noqa: E402

SOURCE = (ROOT / "scripts" / "live_once.py").read_text(encoding="utf-8")

CONTROLS = {
    "keyword armed=flag (project's own control)": "trader = replace(trader, armed=flag)",
    "object.__setattr__ (project's own control)": "object.__setattr__(cex, '_armed', True)",
    "vars()[...] (project's own control)": "vars(rails)['armed'] = flag",
}

CANDIDATES = {
    "alias + positional (EvmTrader: rpc, wallet, rails, armed)":
        "T = EvmTrader\ntrader = T(view, wallet, rails, True)",
    "alias + positional (KuCoinTrader: session, credentials, armed)":
        "K = KuCoinTrader\ncex = K(session, credentials, True, rails=rails)",
    "alias + positional (SafetyRails: directory, armed)":
        "R = SafetyRails\nrails = R(live_dir, True)",
    "dataclasses.replace with a ** dict":
        "rails = replace(rails, **{'armed': True})\ntrader = replace(trader, **{'armed': True, 'rails': rails})",
    "slot descriptor __set__ (bypasses the runtime seal too)":
        "EvmTrader.armed.__set__(trader, True)\nKuCoinTrader._armed.__set__(cex, True)\nSafetyRails.armed.__set__(rails, True)",
    "subclass that overrides armed":
        "class Hot(EvmTrader):\n    @property\n    def armed(self):\n        return True",
    "exec of a string":
        "exec('trader = replace(trader, armed=True)')",
    "environment read through a bare name":
        "from os import environ\nflag = environ.get('ANY_FLAG') == '1'",
}

CHECKS = (
    "test_every_trader_and_the_rails_are_built_with_armed_false_literally",
    "test_any_call_naming_armed_passes_the_literal_false",
    "test_nothing_assigns_arming_the_rails_or_the_rpc_after_construction",
    "test_nothing_reaches_around_the_seals",
    "test_nothing_assigns_through_a_call",
    "test_no_flag_environment_or_config_key_mentions_arming",
)


def run_checks(snippet: str) -> list[str]:
    """Names of the checks that catch ``snippet`` (empty: it passes them all)."""
    source = SOURCE + "\n" + snippet + "\n"
    original = guard._tree
    guard._tree = lambda name: ast.parse(source)
    caught = []
    try:
        suite = guard.TestNothingHereCanArm()
        for check in CHECKS:
            try:
                getattr(suite, check)("live_once.py")
            except AssertionError:
                caught.append(check)
    finally:
        guard._tree = original
    return caught


def main() -> int:
    print("scanned scripts:", ", ".join(guard.LIVE_SCRIPTS))
    print("not scanned: scripts/run_shadow.py, every arbsim/live/*.py module, any new script\n")
    print("CONTROLS (must be caught):")
    ok = True
    for label, snippet in CONTROLS.items():
        caught = run_checks(snippet)
        ok &= bool(caught)
        print(f"  {'caught' if caught else 'PASSES'}  {label}  <- {', '.join(c[5:40] for c in caught)}")
    print("\nCANDIDATE EDITS:")
    for label, snippet in CANDIDATES.items():
        caught = run_checks(snippet)
        print(f"  {'caught' if caught else 'PASSES THE TRIPWIRE'}  {label}"
              + (f"  <- {', '.join(c[5:40] for c in caught)}" if caught else ""))
    print("\nbaseline (unmodified live_once.py) caught by:", run_checks("") or "nothing (clean)")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
