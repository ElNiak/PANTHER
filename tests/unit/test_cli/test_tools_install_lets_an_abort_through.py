"""A failed ``panther tools`` install reports its reason once and exits 1.

``install-slim`` and ``install-precommit`` say why an install failed and then
abort. The abort is not reported again as an "Unexpected error during
installation: " or "Pre-commit installation failed: " line with no text; an
error no step expects still ends on that line, with its own text.

No test starts a program: the commands' ``subprocess`` is a stand-in.
"""

import importlib
import io
import subprocess

import click
import pytest
from click.testing import CliRunner

# By module path: each module is read through the name its own code looks up
TOOLS_MODULE = importlib.import_module("panther.cli.commands.tools")
BASE_MODULE = importlib.import_module("panther.cli.core.base")


class Ended:
    """A program that has ended, as ``run`` and ``Popen`` give it back."""

    def __init__(self, returncode, stderr=b""):
        self.returncode = returncode
        self.stdout = io.BytesIO()
        self.stderr = stderr

    def communicate(self):
        return b"", self.stderr


class StandInSubprocess:
    """The ``subprocess`` module, with a ``run`` and a ``Popen`` that start nothing.

    Each start takes the next of the given endings: an ``Ended`` is returned
    and an exception is raised. A start beyond the last one raises IndexError.
    """

    PIPE = subprocess.PIPE
    CalledProcessError = subprocess.CalledProcessError

    def __init__(self, *endings):
        self.endings = list(endings)
        self.programs = []

    def run(self, command, **_options):
        self.programs.append(command[0])
        ending = self.endings.pop(0)
        if isinstance(ending, Exception):
            raise ending
        return ending

    Popen = run


@pytest.fixture
def errors(monkeypatch):
    """Collect the command's error messages, in order, in place of logging them."""
    messages = []
    monkeypatch.setattr(TOOLS_MODULE, "error_message", messages.append)
    return messages


@pytest.fixture
def install(monkeypatch):
    """Return a function that runs a tools command on the endings it is given."""
    # The logger factory is shared by the whole process: leave its level alone
    monkeypatch.setattr(BASE_MODULE, "setup_logging", lambda debug, verbose: None)

    def run(command, *endings):
        stand_in = StandInSubprocess(*endings)
        monkeypatch.setattr(TOOLS_MODULE, "subprocess", stand_in)
        result = CliRunner().invoke(TOOLS_MODULE.tools, [command])
        return result, stand_in.programs

    return run


def test_a_failed_slim_script_is_reported_once(install, errors):
    result, programs = install(
        "install-slim", Ended(1), Ended(0), Ended(3, b"no space left")
    )

    assert result.exit_code == 1, result.output
    assert programs == ["which", "curl", "bash"]
    assert errors == ["Installation script failed: no space left"]


def test_a_slim_missing_after_its_install_is_reported_once(install, errors):
    result, programs = install("install-slim", Ended(1), Ended(0), Ended(0), Ended(1))

    assert result.exit_code == 1, result.output
    assert programs == ["which", "curl", "bash", "which"]
    assert errors == ["slim installation completed but tool not found in PATH"]


def test_a_failed_precommit_install_is_reported_once(install, errors):
    result, programs = install("install-precommit", Ended(1, "no network"))

    assert result.exit_code == 1, result.output
    assert len(programs) == 1, programs
    assert errors == ["Failed to install pre-commit: no network"]


@pytest.mark.parametrize(
    ("command", "before"),
    [("install-slim", [Ended(1)]), ("install-precommit", [])],
    ids=["install-slim", "install-precommit"],
)
def test_a_click_error_is_left_to_the_commands_error_handler(
    install, errors, command, before
):
    refusal = click.ClickException("refused by click")

    result, _programs = install(command, *before, refusal)

    assert result.exit_code == 1, result.output
    assert errors == []
    assert result.output.count("refused by click") == 1, result.output
    assert "❌ Error: refused by click" in result.stderr


@pytest.mark.parametrize(
    ("command", "before", "line"),
    [
        ("install-slim", [Ended(1)], "Unexpected error during installation: "),
        ("install-precommit", [], "Pre-commit installation failed: "),
    ],
    ids=["install-slim", "install-precommit"],
)
def test_an_unexpected_error_still_ends_on_its_own_line(
    install, errors, command, before, line
):
    result, _programs = install(command, *before, OSError("cannot start"))

    assert result.exit_code == 1, result.output
    assert errors == [f"{line}cannot start"]
