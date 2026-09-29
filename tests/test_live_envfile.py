"""The key file (arbsim/live/envfile.py) and the wallet it can hold (scripts/new_wallet.py).

What matters: only the project's own key names are read, the environment
wins over the file, no value is ever printed or returned, a key the file
already holds is never replaced, and a generated key is one the wallet
loader reads back to the same address.
"""

from __future__ import annotations

import pytest

from arbsim.live import envfile
from arbsim.live import wallet as wallet_module
from scripts import new_wallet

SECRET = "s3cr3t#with=signs"


def test_only_the_project_keys_are_read_and_values_keep_their_characters():
    text = "\n".join([
        "\ufeff# a comment",
        "",
        f"KUCOIN_API_KEY=key-123",
        f'KUCOIN_API_SECRET="{SECRET}"',
        f"export KUCOIN_API_PASSPHRASE='{SECRET}'",
        "set KUCOIN_API_KEY_VERSION=3",
        "ARBSIM_ARMED=1",
        "PATH=C:/evil",
        "this line has no equals sign",
        "ARBSIM_EVM_PRIVATE_KEY=",
    ])
    values, ignored, problems = envfile.parse(text)
    assert values == {"KUCOIN_API_KEY": "key-123", "KUCOIN_API_SECRET": SECRET,
                      "KUCOIN_API_PASSPHRASE": SECRET, "KUCOIN_API_KEY_VERSION": "3"}
    assert ignored == ["ARBSIM_ARMED", "PATH"]
    assert problems == ["line 9 is not NAME=value and was skipped"]


def test_the_environment_wins_and_the_summary_names_no_value(tmp_path):
    path = tmp_path / ".env"
    path.write_text(f"KUCOIN_API_KEY=from-file\nKUCOIN_API_SECRET={SECRET}\nOTHER=x\n", encoding="utf-8")
    environ = {"KUCOIN_API_KEY": "from-shell"}
    result = envfile.load(path, environ)
    assert environ == {"KUCOIN_API_KEY": "from-shell", "KUCOIN_API_SECRET": SECRET}
    assert result.loaded == ["KUCOIN_API_SECRET"] and result.kept == ["KUCOIN_API_KEY"]
    assert result.ignored == ["OTHER"]
    summary = result.summary()
    assert SECRET not in summary and "from-file" not in summary and "from-shell" not in summary


def test_no_file_and_none_load_nothing(tmp_path):
    environ: dict = {}
    assert not envfile.load(tmp_path / "missing.env", environ).exists and environ == {}
    assert envfile.load("none", environ).path is None and environ == {}


def test_the_command_line_option_is_found(tmp_path):
    assert envfile.option(["--token", "WOD", "--env-file", "x.env"]) == "x.env"
    assert envfile.option(["--env-file=y.env"]) == "y.env"
    assert envfile.option(["--token", "WOD"]) == ""


def test_loading_for_a_script_prints_names_only(tmp_path, monkeypatch, capsys):
    path = tmp_path / ".env"
    path.write_text(f"KUCOIN_API_SECRET={SECRET}\n", encoding="utf-8")
    monkeypatch.delenv("KUCOIN_API_SECRET", raising=False)
    envfile.load_for_script(["--env-file", str(path)])
    out = capsys.readouterr().out
    assert "KUCOIN_API_SECRET" in out and SECRET not in out


def test_the_template_is_written_once_and_never_over_a_file(tmp_path):
    path = tmp_path / "keys" / ".env"
    assert envfile.write_template(path)
    path.write_text("KUCOIN_API_KEY=mine\n", encoding="utf-8")
    assert not envfile.write_template(path)
    assert path.read_text(encoding="utf-8") == "KUCOIN_API_KEY=mine\n"


class _Account:
    key = bytes(range(1, 33))
    address = "0x1111111111111111111111111111111111111111"


def test_a_new_key_fills_the_empty_line_and_keeps_every_other(tmp_path):
    path = tmp_path / ".env"
    envfile.write_template(path)
    text = path.read_text(encoding="utf-8").replace("KUCOIN_API_KEY=\n", "KUCOIN_API_KEY=mine\n")
    path.write_text(text, encoding="utf-8")
    assert new_wallet.install_new_key(path, create_account=_Account) == _Account.address
    values, _, _ = envfile.parse(path.read_text(encoding="utf-8"))
    assert values["ARBSIM_EVM_PRIVATE_KEY"] == "0x" + _Account.key.hex()
    assert values["KUCOIN_API_KEY"] == "mine"


def test_a_key_already_there_is_never_replaced(tmp_path):
    path = tmp_path / ".env"
    new_wallet.install_new_key(path, create_account=_Account)
    before = path.read_text(encoding="utf-8")
    with pytest.raises(new_wallet.KeyAlreadyThere):
        new_wallet.install_new_key(path, create_account=_Account)
    assert path.read_text(encoding="utf-8") == before


def test_the_script_prints_the_address_and_never_the_key(tmp_path, capsys):
    pytest.importorskip("eth_account")
    path = tmp_path / ".env"
    assert new_wallet.main(["--env-file", str(path)]) == 0
    out = capsys.readouterr().out
    environ: dict = {}
    envfile.load(path, environ)
    key = environ["ARBSIM_EVM_PRIVATE_KEY"]
    loaded = wallet_module.load(environ)
    assert loaded is not None and loaded.can_sign
    assert loaded.address in out
    assert key[2:].lower() not in out.lower()
    assert new_wallet.main(["--env-file", str(path)]) == 1  # a second run refuses


def test_a_line_that_is_not_a_name_never_echoes_its_content(tmp_path, capsys):
    """A key with its '=' missing: 'KUCOIN_API_SECRET abcd1234==' used to print 'KUCOIN_API_SECRET abcd1234'."""
    values, ignored, problems = envfile.parse("KUCOIN_API_SECRET abcd1234==\nKUCOIN_API_KEY=k\n")
    assert values == {"KUCOIN_API_KEY": "k"} and ignored == []
    assert problems == ["line 1 is not NAME=value and was skipped"]
    path = tmp_path / ".env"
    path.write_text("KUCOIN_API_SECRET abcd1234==\n", encoding="utf-8")
    envfile.load_for_script(["--env-file", str(path)])
    assert "abcd1234" not in capsys.readouterr().out


def test_a_utf16_file_from_powershell_loads_and_anything_else_is_reported(tmp_path):
    path = tmp_path / ".env"
    path.write_bytes(f"KUCOIN_API_SECRET={SECRET}\r\n".encode("utf-16"))  # with its BOM, as PowerShell writes
    environ: dict = {}
    assert envfile.load(path, environ).loaded == ["KUCOIN_API_SECRET"] and environ["KUCOIN_API_SECRET"] == SECRET
    path.write_bytes(b"KUCOIN_API_SECRET=\xff\xfe\xfa\n")
    result = envfile.load(path, {})
    assert result.loaded == [] and any("not UTF-8" in problem for problem in result.problems)


def test_the_wallet_script_warns_when_the_shell_would_override_the_new_key(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("ARBSIM_EVM_PRIVATE_KEY", "0x" + "11" * 32)
    path = tmp_path / ".env"
    monkeypatch.setattr(new_wallet, "install_new_key", lambda p: _Account.address)
    assert new_wallet.main(["--env-file", str(path)]) == 0
    out = capsys.readouterr().out
    assert "WARNING" in out and "11" * 32 not in out
