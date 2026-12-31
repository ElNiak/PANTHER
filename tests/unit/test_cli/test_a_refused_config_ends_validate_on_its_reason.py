"""A configuration ``panther config validate`` refuses ends it on the reason.

The command prints why it refuses a file, exits 1 and says nothing more: no
second "Validation error: " line with no text follows. Only under ``--debug``
does the refusal's traceback follow, on stderr and once, without the abort that
ends the command. An error no check of the command expects, such as a folder
given as the file, still ends on "Validation error: <error>".
"""

import importlib
import subprocess
import sys
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner

from panther.core.docker_builder.docker_builder import DockerBuilder
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.plugin_manager import PluginManager

# By module path: each module is read through the name its own code looks up
CONFIG_MODULE = importlib.import_module("panther.cli.commands.config")
BASE_MODULE = importlib.import_module("panther.cli.core.base")

REPO_ROOT = Path(__file__).resolve().parents[3]
DEAD_DOCKER_HOST = "unix:///nonexistent-panther-test.sock"
#: The variables a Docker builder's first initialization writes.
BUILDER_VARIABLES = ["DOCKER_BUILDKIT", "COMPOSE_DOCKER_CLI_BUILD", "DOCKER_PY_VERBOSE"]

ONE_SERVICE = """tests:
  - name: t1
    network_environment:
      type: docker_compose
    services:
      server:
        implementation:
          name: picoquic
          type: iut
        protocol:
          name: quic
          role: server
"""
CLIENT = """      client:
        implementation:
          name: {name}
          type: {type}
        protocol:
          name: quic
          role: client
          target: server
"""
BAD_YAML = "tests: [unclosed\n"
UNKNOWN_TESTER = ONE_SERVICE + CLIENT.format(name="no_such_tester", type="testers")
BAD_OBSERVER_VALUE = (
    "observers:\n  metrics:\n    percentiles: [50, 150]\n"
    + ONE_SERVICE
    + CLIENT.format(name="picoquic", type="iut")
)

REFUSED = "Configuration validation failed: "
TOO_FEW_SERVICES = "At least 2 services must be defined"


@pytest.fixture
def isolated_home(tmp_path, monkeypatch):
    """Keep the user-level state under tmp_path and Docker unreachable."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("DOCKER_HOST", DEAD_DOCKER_HOST)


@pytest.fixture
def fresh_singletons(monkeypatch):
    """Leave no plugin manager or Docker builder of the test, nor its variables."""
    for name in BUILDER_VARIABLES:
        # Set, then deleted: undone, both give back what was there before
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)

    def reset():
        EventManager.reset_instance()
        PluginManager.reset_singleton()
        DockerBuilder.reset_singleton()

    reset()
    yield
    reset()


@pytest.fixture
def errors(monkeypatch):
    """Collect the command's error messages, in order, in place of logging them."""
    messages = []
    monkeypatch.setattr(CONFIG_MODULE, "error_message", messages.append)
    return messages


@pytest.fixture
def validate(isolated_home, fresh_singletons, monkeypatch):
    """Return a function that runs ``config validate`` on a path, in process."""
    # The logger factory is shared by the whole process: leave its level alone
    monkeypatch.setattr(BASE_MODULE, "setup_logging", lambda debug, verbose: None)

    def run(path):
        return CliRunner().invoke(
            CONFIG_MODULE.config, ["validate", "--config", str(path)], obj={}
        )

    return run


def _write(tmp_path, text):
    path = tmp_path / "experiment.yaml"
    path.write_text(text)
    return path


@pytest.mark.parametrize(
    ("text", "label", "reason"),
    [
        (BAD_YAML, "YAML syntax error: ", "while parsing a flow sequence"),
        (ONE_SERVICE, REFUSED, TOO_FEW_SERVICES),
        (UNKNOWN_TESTER, REFUSED, "no_such_tester"),
        (BAD_OBSERVER_VALUE, REFUSED, "each percentile must be from 0 to 100"),
    ],
    ids=["bad-yaml", "one-service", "unknown-tester", "observer-value"],
)
def test_a_refusal_prints_its_reason_and_no_second_error(
    tmp_path, validate, errors, text, label, reason
):
    result = validate(_write(tmp_path, text))

    assert result.exit_code == 1, result.output
    assert result.output.count(label) == 1, result.output
    assert reason in result.output.split(label, 1)[1]
    assert "Traceback" not in result.output
    assert errors == []


def test_a_file_gone_since_the_options_were_read_is_reported_once(
    tmp_path, validate, errors, monkeypatch
):
    path = _write(tmp_path, ONE_SERVICE)

    class GonePath(type(path)):
        def exists(self, **_kwargs):
            return False

    monkeypatch.setattr(CONFIG_MODULE, "Path", GonePath)

    result = validate(path)

    assert result.exit_code == 1, result.output
    assert errors == [f"Configuration file not found: {path}"]


def test_a_click_error_is_left_to_the_commands_error_handler(
    tmp_path, validate, errors, monkeypatch
):
    def refuse(_stream):
        raise click.ClickException("refused by click")

    monkeypatch.setattr(yaml, "safe_load", refuse)

    result = validate(_write(tmp_path, ONE_SERVICE))

    assert result.exit_code == 1, result.output
    assert errors == []
    assert result.output.count("refused by click") == 1, result.output
    assert "❌ Error: refused by click" in result.stderr


def test_an_unexpected_error_still_ends_on_its_validation_error_line(
    tmp_path, validate, errors
):
    result = validate(tmp_path)

    assert result.exit_code == 1, result.output
    assert len(errors) == 1, errors
    assert errors[0].startswith("Validation error: [Errno")


def _validate_in_a_process(path, *flags):
    """Run the command in a process of its own, whose console holds every line."""
    return subprocess.run(
        [sys.executable, "-m", "panther", *flags]
        + ["config", "validate", "--config", str(path)],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )


def test_the_process_exits_1_with_the_reason_as_its_last_line(tmp_path, isolated_home):
    done = _validate_in_a_process(_write(tmp_path, ONE_SERVICE))

    assert done.returncode == 1, done.stdout + done.stderr
    last = done.stdout.splitlines()[-1]
    assert REFUSED in last, done.stdout
    assert TOO_FEW_SERVICES in last, done.stdout


@pytest.mark.parametrize(
    ("text", "error"),
    [
        (BAD_YAML, "yaml.parser.ParserError: while parsing a flow sequence"),
        (ONE_SERVICE, "ConfigurationError: Configuration validation failed"),
    ],
    ids=["bad-yaml", "one-service"],
)
def test_debug_shows_the_refusals_traceback_without_the_abort(
    tmp_path, isolated_home, text, error
):
    done = _validate_in_a_process(_write(tmp_path, text), "--debug")

    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stderr.count("Traceback (most recent call last):") == 1, done.stderr
    assert error in done.stderr
    assert "click.exceptions.Abort" not in done.stderr
