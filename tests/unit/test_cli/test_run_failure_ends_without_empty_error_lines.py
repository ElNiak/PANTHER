"""A failed ``panther run`` ends on one line that says so, with no empty error.

A run in which every test failed ends with exit code 1 on "Experiment execution
finished: <n> of <n> tests failed", naming the experiment report its cleanup
wrote; a run that counted no test ends on "Experiment execution encountered
errors", naming the report too; a run in which some tests passed and others
failed ends on its warning "Experiment execution finished: <f> of <n> tests
failed", naming the report too. The verdict is also logged into the
experiment's log before cleanup releases that file, without showing a second
time on the console, where it follows cleanup's own output; a partly failed
run's console line stays out of that log even when cleanup left the file on the
loggers. A run that raises
ends on "Experiment execution failed: <error>", which names the report too. The
abort that ends a run is not reported again as an empty "Experiment execution
failed: " line, and ``handle_errors`` exits 1 on an abort without printing an
empty "Error: " line; an abort of an interrupted prompt says "Aborted!" on a
line of its own.
"""

import importlib
import io
from unittest import mock

import click
import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.cli.core.base import handle_errors
from panther.core.exceptions.experiment_exceptions import TestExecutionError
from panther.core.utils.logger_factory import LoggerFactory

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")
RUN_MODULE = importlib.import_module("panther.cli.commands.run")

VERDICT = "Experiment execution encountered errors"
ALL_FAILED = "Experiment execution finished: 2 of 2 tests failed"
PARTLY_FAILED = "Experiment execution finished: 1 of 2 tests failed"
CLEANUP_LINE = "Cleanup wrote the experiment report"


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


@pytest.fixture
def restored_factory_config(monkeypatch):
    """Put the factory's stored configuration back as it was before the test."""
    monkeypatch.setattr(LoggerFactory, "_config", dict(LoggerFactory._config))


def invoke_failing_run(config_file, tmp_path, write_report, raised=None, failed=0):
    """Run ``panther run`` with a manager in which no test passed.

    Args:
        config_file: The configuration to run.
        tmp_path: Directory for the run's outputs.
        write_report: Whether the manager's cleanup writes EXPERIMENT_REPORT.md.
        raised: An error ``run_tests`` raises, or None for it to return False.
        failed: The manager's count of tests that failed; none passed.

    Returns:
        The click result, the experiment report's path, and the text of each
        error message the run gave, in order.
    """
    experiment_dir = tmp_path / "experiment"
    experiment_dir.mkdir()
    report = experiment_dir / "EXPERIMENT_REPORT.md"

    def cleanup(*_exc_info):
        if write_report:
            report.write_text("# Experiment Report\n")
        return False

    with (
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager,
        mock.patch.object(RUN_MODULE, "error_message") as errors,
    ):
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.experiment_dir = experiment_dir
        experiment_manager.passed_test_count = 0
        experiment_manager.failed_test_count = failed
        if raised is None:
            experiment_manager.run_tests.return_value = False
        else:
            experiment_manager.run_tests.side_effect = raised
        manager.return_value.__exit__.side_effect = cleanup
        result = CliRunner().invoke(
            run,
            ["--config", str(config_file), "--output-dir", str(tmp_path / "out")],
            obj={},
        )
    printed = [call.args[0] for call in errors.call_args_list]
    return result, report, printed


def ends_on_an_empty_error(output):
    """Tell whether any printed line ends on an error label with no text.

    Args:
        output: Everything the command printed, standard error included.

    Returns:
        True when a line ends in "Error:" once trailing blanks are dropped.
    """
    return any(line.rstrip().endswith("Error:") for line in output.split("\n"))


def test_a_failed_run_ends_on_one_line_naming_the_report(config_file, tmp_path):
    """Exit 1, the counts for the log, then one line naming the report."""
    result, report, printed = invoke_failing_run(config_file, tmp_path, True, failed=2)

    assert result.exit_code == 1, printed
    assert printed == [ALL_FAILED, f"{ALL_FAILED}; see {report}"]
    assert not ends_on_an_empty_error(result.output)


def test_without_a_report_the_line_names_none(config_file, tmp_path):
    """A run whose cleanup wrote no Markdown report names no report."""
    result, _report, printed = invoke_failing_run(
        config_file, tmp_path, False, failed=2
    )

    assert result.exit_code == 1, printed
    assert printed == [ALL_FAILED, ALL_FAILED]
    assert not ends_on_an_empty_error(result.output)


@pytest.mark.parametrize("write_report", [True, False])
def test_a_run_that_counted_no_test_ends_on_its_errors_line(
    config_file, tmp_path, write_report
):
    """A run that counted no test gives no counts, and names the report if any."""
    result, report, printed = invoke_failing_run(config_file, tmp_path, write_report)

    last = f"{VERDICT}; see {report}" if write_report else VERDICT
    assert result.exit_code == 1, printed
    assert printed == [VERDICT, last]
    assert not ends_on_an_empty_error(result.output)


def test_a_run_that_raises_ends_on_its_error_naming_the_report(config_file, tmp_path):
    """A fast-failed deploy's error line names the report its cleanup wrote."""
    error = TestExecutionError(
        "Failed during test execution: Docker command failed with return code 1"
    )

    result, report, printed = invoke_failing_run(config_file, tmp_path, True, error)

    assert result.exit_code == 1, printed
    assert printed == [f"Experiment execution failed: {error}; see {report}"]
    assert not ends_on_an_empty_error(result.output)


def test_an_end_of_input_the_run_catches_still_ends_on_the_report_line(
    config_file, tmp_path
):
    """An EOFError the run's own handler reports is not followed by Aborted!.

    The run's console log lines go to a stream of the test's own, so a console
    handler an earlier test left on a closed stream cannot write a logging
    error into this run's stderr.
    """
    error = EOFError("Ran out of input")

    with LoggerFactory.console_to(io.StringIO()):
        result, report, printed = invoke_failing_run(config_file, tmp_path, True, error)

    assert result.exit_code == 1, printed
    assert printed == [f"Experiment execution failed: {error}; see {report}"]
    assert result.stderr == ""


@pytest.mark.parametrize("interruption", [KeyboardInterrupt, EOFError])
def test_an_abort_a_command_raises_in_its_own_handler_says_nothing_more(
    interruption,
):
    """A command that tells its own cancellation is not followed by Aborted!."""

    @click.command()
    @handle_errors
    def cancelling():
        try:
            raise interruption()
        except interruption:
            click.echo("Design session cancelled by user")
            raise click.Abort()

    result = CliRunner().invoke(cancelling, [])

    assert result.exit_code == 1
    assert result.stdout == "Design session cancelled by user\n"
    assert result.stderr == ""


def test_a_run_that_raises_without_a_report_names_none(config_file, tmp_path):
    """Without a Markdown report the error line names none."""
    error = TestExecutionError("Failed during test execution: boom")

    result, _report, printed = invoke_failing_run(config_file, tmp_path, False, error)

    assert result.exit_code == 1, printed
    assert printed == [f"Experiment execution failed: {error}"]


def invoke_logging_run(config_file, tmp_path, passed, failed, release_log=True):
    """Run ``panther run`` with the real LoggerFactory writing its experiment.log.

    The stand-in manager's entry points the factory at the experiment's
    experiment.log, as a real manager does. Its cleanup writes the experiment
    report, logs ``CLEANUP_LINE`` and then releases the log, as a real
    manager's cleanup does last. The console lines go to a stream of the
    test's own. The log is released once more when the run is over, so no
    logger writes to it after the test. A test that calls this needs the
    ``restored_factory_config`` fixture.

    Args:
        config_file: The configuration to run.
        tmp_path: Directory for the run's outputs.
        passed: The manager's count of tests that passed; ``run_tests``
            returns whether any did.
        failed: The manager's count of tests that failed.
        release_log: Whether the manager's cleanup releases experiment.log.
            False stands for a cleanup that left the file on the loggers.

    Returns:
        The click result, the experiment report's path, the lines of
        experiment.log, and the lines the console showed.
    """
    experiment_dir = tmp_path / "experiment"
    experiment_dir.mkdir()
    log_file = experiment_dir / "experiment.log"
    report = experiment_dir / "EXPERIMENT_REPORT.md"
    console = io.StringIO()

    with mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager:
        experiment_manager = mock.MagicMock()
        experiment_manager.experiment_dir = experiment_dir
        experiment_manager.run_tests.return_value = passed > 0
        experiment_manager.passed_test_count = passed
        experiment_manager.failed_test_count = failed

        def enter():
            # A later initialize takes a configuration only when it carries
            # enable_colors
            LoggerFactory.initialize(
                {"enable_colors": False, "output_file": str(log_file)}
            )
            return experiment_manager

        def cleanup(*_exc_info):
            report.write_text("# Experiment Report\n")
            LoggerFactory.get_logger("experiment_manager").warning(CLEANUP_LINE)
            if release_log:
                LoggerFactory.release_output_file(log_file)
            return False

        manager.return_value.__enter__.side_effect = enter
        manager.return_value.__exit__.side_effect = cleanup
        try:
            with LoggerFactory.console_to(console):
                result = CliRunner().invoke(
                    run,
                    [
                        "--config",
                        str(config_file),
                        "--output-dir",
                        str(tmp_path / "out"),
                    ],
                    obj={},
                )
        finally:
            LoggerFactory.release_output_file(log_file)

    logged = log_file.read_text().split("\n")
    return result, report, logged, console.getvalue().split("\n")


def test_the_experiment_log_keeps_the_verdict_and_the_console_shows_it_once(
    config_file, tmp_path, restored_factory_config
):
    """The verdict reaches experiment.log before cleanup releases the file."""
    result, report, logged, shown = invoke_logging_run(
        config_file, tmp_path, passed=0, failed=2
    )

    assert result.exit_code == 1, result.output
    logged = [line for line in logged if ALL_FAILED in line]
    assert len(logged) == 1, logged
    assert "; see" not in logged[0]
    shown = [line for line in shown if ALL_FAILED in line]
    assert len(shown) == 1, shown
    assert f"{ALL_FAILED}; see {report}" in shown[0]


def test_a_partly_failed_runs_warning_follows_cleanup_and_stays_in_the_log(
    config_file, tmp_path, restored_factory_config
):
    """The log keeps the warning; the console shows it once, after cleanup's output."""
    result, report, logged, lines = invoke_logging_run(
        config_file, tmp_path, passed=1, failed=1
    )

    assert result.exit_code == 1, result.output
    logged = [line for line in logged if PARTLY_FAILED in line]
    assert len(logged) == 1, logged
    assert "; see" not in logged[0]
    shown = [index for index, line in enumerate(lines) if PARTLY_FAILED in line]
    assert len(shown) == 1, lines
    assert f"{PARTLY_FAILED}; see {report}" in lines[shown[0]]
    cleaned = [index for index, line in enumerate(lines) if CLEANUP_LINE in line]
    assert cleaned and cleaned[-1] < shown[0], lines


def test_a_partly_failed_runs_console_line_stays_out_of_a_log_left_open(
    config_file, tmp_path, restored_factory_config
):
    """A log cleanup could not release gets the warning once, not its console line.

    A release that fails part-way, such as a close that raises on a full disk,
    leaves experiment.log on some loggers. The warning shown after cleanup is
    for the console: the log keeps only the copy written before cleanup.
    """
    result, report, logged, lines = invoke_logging_run(
        config_file, tmp_path, passed=1, failed=1, release_log=False
    )

    assert result.exit_code == 1, result.output
    logged = [line for line in logged if PARTLY_FAILED in line]
    assert len(logged) == 1, logged
    assert "; see" not in logged[0]
    shown = [line for line in lines if PARTLY_FAILED in line]
    assert len(shown) == 1, lines
    assert f"{PARTLY_FAILED}; see {report}" in shown[0]


def test_handle_errors_exits_one_on_an_abort_without_an_empty_line():
    """An aborting command exits 1 and prints nothing more."""

    @click.command()
    @handle_errors
    def aborting():
        raise click.Abort()

    result = CliRunner().invoke(aborting, [])

    assert result.exit_code == 1
    assert result.stderr == ""
    assert result.output == ""


def test_an_interrupted_prompt_ends_its_line_and_says_aborted():
    """End of input at a prompt ends the prompt's line, then says Aborted!."""

    @click.command()
    @handle_errors
    def asking():
        click.prompt("Name")

    result = CliRunner().invoke(asking, [], input="")

    assert result.exit_code == 1
    assert result.stdout == "Name: "
    assert result.stderr == "\nAborted!\n"


def test_a_prompt_interrupted_by_ctrl_c_ends_its_line_and_says_aborted():
    """Ctrl-C at a prompt ends the prompt's line, then says Aborted!."""

    def interrupted(prompt):
        # input() shows the prompt's last character before Ctrl-C arrives
        click.echo(prompt, nl=False)
        raise KeyboardInterrupt

    @click.command()
    @handle_errors
    def asking():
        # Patched inside the command: CliRunner puts its own prompt reader in
        # place for the run, which would turn a patch made outside into end
        # of input
        with mock.patch.object(click.termui, "visible_prompt_func", interrupted):
            click.prompt("Name")

    result = CliRunner().invoke(asking, [])

    assert result.exit_code == 1
    assert result.stdout == "Name: "
    assert result.stderr == "\nAborted!\n"
