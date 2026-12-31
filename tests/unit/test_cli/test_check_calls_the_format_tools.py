"""``panther check`` calls black and isort, to check or to repair.

The tools are replaced: only the command lines are read.
"""

import subprocess

import pytest
from click.testing import CliRunner

from panther.cli.core.main import cli


@pytest.mark.parametrize(
    ("arguments", "commands"),
    [
        (["--format"], [["black", "--check"]]),
        (["--imports"], [["isort", "--check-only"]]),
        (["--format", "--imports", "--fix"], [["black"], ["isort"]]),
    ],
    ids=["format", "imports", "fix"],
)
def test_the_format_checks_name_only_their_switch_and_the_path(
    monkeypatch, tmp_path, arguments, commands
):
    """Without --fix the tools only check; no argument is empty."""
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    monkeypatch.setattr(subprocess, "run", run)

    result = CliRunner().invoke(cli, ["check", *arguments, "--path", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert calls == [[*command, str(tmp_path)] for command in commands]
