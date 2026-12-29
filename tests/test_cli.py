"""Tests for the ``opennight`` command (opennight.cli).  Offline."""

import subprocess
import sys

import pytest

from opennight import cli


@pytest.mark.parametrize(
    ("command", "target", "args"),
    [
        ("serve", "opennight.main.start", []),
        ("calibrate", "opennight.calibration.fit.main", ["--drop", "kp"]),
        ("import", "opennight.backfill.main", ["--pending"]),
        ("photos", "opennight.photos.main", ["bar", "a@example.com"]),
        ("photos", "opennight.photos.main", ["--help"]),
    ],
)
def test_a_command_gets_the_arguments_after_it(monkeypatch, command, target, args):
    calls = []
    monkeypatch.setattr(target, calls.append)
    monkeypatch.setattr("sys.argv", ["opennight", command, *args])
    cli.main()
    assert calls == [args]


@pytest.mark.parametrize("command", cli.COMMANDS)
def test_each_command_has_its_own_help(capsys, command):
    with pytest.raises(SystemExit) as e:
        cli.main([command, "--help"])
    assert e.value.code == 0
    assert capsys.readouterr().out.startswith(f"usage: opennight {command} ")


@pytest.mark.parametrize("argv", [[], ["aurora-server"], ["--drop", "kp"]])
def test_anything_else_is_a_usage_error(capsys, argv):
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2
    assert "usage: opennight" in capsys.readouterr().err


def test_a_command_s_exit_status_is_kept(monkeypatch):
    def refuse(argv):
        sys.exit("No calibration written")

    monkeypatch.setattr("opennight.calibration.fit.main", refuse)
    with pytest.raises(SystemExit, match="No calibration written"):
        cli.main(["calibrate"])


def test_help_and_photos_never_import_the_server():
    """In a fresh interpreter, because the other tests import everything."""
    code = """
import sys
from opennight import cli
for argv, unwanted in ((["--help"], "opennight.config"), (["photos", "--help"], "fastapi")):
    try:
        cli.main(argv)
    except SystemExit:
        pass
    assert unwanted not in sys.modules, unwanted
"""
    subprocess.run([sys.executable, "-c", code], check=True)
