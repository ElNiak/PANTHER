"""``panther run`` names each failed teardown on its last console lines.

A failed teardown changes neither a test's verdict nor the run's exit code, so
the run says it last: the test, the error, and the command that removes what is
left. It says so however the run ended, and at any logging level, since the
lines are printed, not logged. After a Ctrl-C one line follows them on the
console: the command's own, that the operation was cancelled. The experiment
manager is replaced, so nothing is built or started.
"""

import contextlib
import importlib
import logging
import os
import sys
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.core.utils.logger_factory import LoggerFactory

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")

FAILURES = [
    {
        "test": "handshake",
        "folder": "0_handshake",
        "environment": "DockerComposeEnvironment",
        "error": "permission denied",
        "command": "docker compose -p 0-handshake down",
    },
    {
        "test": "retry",
        "folder": "1_retry",
        "environment": "StraceEnvironment",
        "error": "no disk",
        "command": None,
    },
]
TOLD = [
    "⚠️  Teardown of test 'handshake' (DockerComposeEnvironment) failed: "
    "permission denied. Remove what is left with: docker compose -p 0-handshake down",
    "⚠️  Teardown of test 'retry' (StraceEnvironment) failed: no disk",
]
CANCELLED = "⚠️  Operation cancelled by user"


@pytest.fixture
def config_file(tmp_path):
    """Write a configuration holding one picoquic server test."""
    path = tmp_path / "one_test.yaml"
    test = {
        "name": "handshake",
        "network_environment": {"type": "docker_compose"},
        "services": {
            "server": {
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            },
        },
    }
    path.write_text(yaml.safe_dump({"tests": [test]}))
    return path


@contextlib.contextmanager
def replaced_manager(tmp_path, failures, passed=1, failed=0, raised=None):
    """Replace the experiment manager by one whose teardowns gave ``failures``.

    Args:
        tmp_path: Directory for the run's outputs.
        failures: What the manager's ``failed_teardowns`` does: the list it
            returns, an error it raises, or a function called in its place.
        passed: The manager's count of tests that passed.
        failed: The manager's count of tests that failed.
        raised: An error ``run_tests`` raises, or None.
    """
    with mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager:
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.experiment_dir = tmp_path
        experiment_manager.run_tests.return_value = passed > 0
        experiment_manager.run_tests.side_effect = raised
        experiment_manager.passed_test_count = passed
        experiment_manager.failed_test_count = failed
        if isinstance(failures, list):
            experiment_manager.failed_teardowns.return_value = failures
        else:
            experiment_manager.failed_teardowns.side_effect = failures
        manager.return_value.__exit__.return_value = False
        yield


def invoke_run(config_file, tmp_path, failures, **outcome):
    """Run ``panther run`` with :func:`replaced_manager`'s manager.

    Returns:
        The click result and the non-empty lines of its console, standard
        output and standard error in the order they were written.
    """
    with replaced_manager(tmp_path, failures, **outcome):
        result = CliRunner().invoke(
            run,
            ["--config", str(config_file), "--output-dir", str(tmp_path / "out")],
            obj={},
        )
    return result, [line for line in result.output.splitlines() if line.strip()]


@pytest.mark.parametrize(
    "outcome, exit_code, last_lines",
    [
        ({}, 0, TOLD),
        ({"failed": 1}, 1, TOLD),
        ({"passed": 0, "failed": 1}, 1, TOLD),
        ({"raised": RuntimeError("deploy failed")}, 1, TOLD),
        ({"raised": KeyboardInterrupt()}, 130, [*TOLD, CANCELLED]),
    ],
    ids=["passed", "one-failed", "all-failed", "raised", "interrupted"],
)
def test_the_last_lines_name_each_failed_teardown(
    config_file, tmp_path, outcome, exit_code, last_lines
):
    """Every end of a run is followed by the lines, and keeps its exit code."""
    result, lines = invoke_run(config_file, tmp_path, FAILURES, **outcome)

    assert result.exit_code == exit_code
    assert lines[-len(last_lines) :] == last_lines


@pytest.mark.parametrize(
    "outcome, exit_code",
    [({}, 0), ({"raised": KeyboardInterrupt()}, 130)],
    ids=["passed", "interrupted"],
)
def test_lines_that_cannot_be_made_change_no_ending(
    config_file, tmp_path, outcome, exit_code
):
    """An error on the way to the lines is one DEBUG line, whatever the end."""
    error = RuntimeError("odd test case")
    with mock.patch.object(logging.getLogger("cli"), "debug") as debug:
        result, lines = invoke_run(config_file, tmp_path, error, **outcome)

    assert result.exit_code == exit_code
    assert "odd test case" not in result.output
    assert (lines[-1] == CANCELLED) is (exit_code == 130)
    debug.assert_called_once_with("Could not name the failed teardowns: %s", error)


@pytest.mark.parametrize(
    "outcome, exit_code",
    [({}, 0), ({"raised": KeyboardInterrupt()}, 130)],
    ids=["passed", "interrupted"],
)
def test_a_reader_that_is_gone_changes_no_exit_code(
    config_file, tmp_path, monkeypatch, outcome, exit_code
):
    """``panther run | tee`` keeps its exit code when tee ends before the lines.

    Python flushes standard output once more at its exit, and ends with 120
    when that fails, so that flush must pass as well.
    """
    reader, writer = os.pipe()

    def reader_ends():
        os.close(reader)
        return FAILURES

    stdout = os.fdopen(writer, "w", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", stdout)
    try:
        with replaced_manager(tmp_path, reader_ends, **outcome):
            with pytest.raises(SystemExit) as ended:
                run(
                    ["--config", str(config_file)]
                    + ["--output-dir", str(tmp_path / "out")],
                    obj={},
                )
        assert ended.value.code == exit_code
        sys.stdout.flush()
    finally:
        with contextlib.suppress(BrokenPipeError):
            stdout.close()


def test_the_lines_show_when_the_console_shows_errors_only(config_file, tmp_path):
    """A configuration whose logging level is ERROR does not hide them."""
    with LoggerFactory.quiet_console(logging.ERROR):
        result, lines = invoke_run(config_file, tmp_path, FAILURES)

    assert result.exit_code == 0
    assert lines[-2:] == TOLD


def test_a_run_whose_teardowns_all_worked_says_nothing_of_them(config_file, tmp_path):
    """No line speaks of a teardown when none failed."""
    result, lines = invoke_run(config_file, tmp_path, [])

    assert result.exit_code == 0
    assert not any("eardown" in line for line in lines)


def test_a_run_that_built_no_manager_keeps_its_own_error(config_file, tmp_path):
    """Without a manager there is no teardown to tell, and the exit code stays."""
    with mock.patch.object(
        EXPERIMENT_MANAGER_MODULE,
        "ExperimentManager",
        side_effect=RuntimeError("no manager"),
    ):
        result = CliRunner().invoke(
            run,
            ["--config", str(config_file), "--output-dir", str(tmp_path / "out")],
            obj={},
        )

    assert result.exit_code == 1
    assert "eardown" not in result.output
    assert "Traceback" not in result.output
