"""``panther run`` fails a run in which any test failed, though another passed.

The experiment manager is replaced, so nothing is built or started; it reports
its run as ``run_tests`` and its two test counters do.  When every test passed
the run ends on its success line with exit code 0.  When some tests passed and
others failed, a warning naming how many of the run's tests failed takes the
success line's place and the run exits 1, with no "Experiment execution
failed" line after it.  The warning is given twice: once for the experiment's
log before cleanup, with the console quiet, and once on the console after
cleanup, naming the experiment report when cleanup wrote one.
"""

import contextlib
import importlib
import logging
from unittest import mock

import pytest
import yaml
from click.testing import CliRunner

from panther.cli.commands.run import run
from panther.core.utils.logger_factory import LoggerFactory

# ``panther run`` imports ExperimentManager from experiment_manager during the run,
# so a test that replaces the class patches that module.
EXPERIMENT_MANAGER_MODULE = importlib.import_module("panther.core.experiment_manager")
RUN_MODULE = importlib.import_module("panther.cli.commands.run")

SUCCESS = "All experiments completed successfully"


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


def invoke_run(config_file, tmp_path, passed, failed, write_report=False):
    """Run ``panther run`` with a manager that counted ``passed`` and ``failed``.

    Args:
        config_file: The configuration to run.
        tmp_path: Directory for the run's outputs.
        passed: The manager's count of tests that passed.
        failed: The manager's count of tests that failed.
        write_report: Whether the manager's cleanup writes EXPERIMENT_REPORT.md.

    Returns:
        The click result, the experiment report's path, by kind ("success",
        "warning", "error") the text of each such message the run gave, in
        order, and the run's events in order: ("quiet console", level) and
        ("console back",) around a block that kept console lines below level
        off the console, ("warning", text) for each warning, and ("cleanup",)
        for the manager's cleanup.
    """
    experiment_dir = tmp_path / "experiment"
    experiment_dir.mkdir()
    report = experiment_dir / "EXPERIMENT_REPORT.md"
    events = []

    def cleanup(*_exc_info):
        events.append(("cleanup",))
        if write_report:
            report.write_text("# Experiment Report\n")
        return False

    @contextlib.contextmanager
    def quiet_console(level=logging.WARNING):
        events.append(("quiet console", level))
        try:
            yield
        finally:
            events.append(("console back",))

    def warn(message):
        events.append(("warning", message))

    with (
        mock.patch.object(EXPERIMENT_MANAGER_MODULE, "ExperimentManager") as manager,
        mock.patch.object(LoggerFactory, "quiet_console", quiet_console),
        mock.patch.object(RUN_MODULE, "success_message") as successes,
        # create: a run that never warns needs no warning helper to patch
        mock.patch.object(
            RUN_MODULE, "warning_message", create=True, side_effect=warn
        ) as warnings,
        mock.patch.object(RUN_MODULE, "error_message") as errors,
    ):
        experiment_manager = manager.return_value.__enter__.return_value
        experiment_manager.experiment_dir = experiment_dir
        experiment_manager.run_tests.return_value = passed > 0
        experiment_manager.passed_test_count = passed
        experiment_manager.failed_test_count = failed
        manager.return_value.__exit__.side_effect = cleanup
        result = CliRunner().invoke(
            run,
            ["--config", str(config_file), "--output-dir", str(tmp_path / "out")],
            obj={},
        )
    printed = {
        kind: [c.args[0] for c in helper.call_args_list]
        for kind, helper in (
            ("success", successes),
            ("warning", warnings),
            ("error", errors),
        )
    }
    return result, report, printed, events


def test_a_run_in_which_one_of_two_tests_failed_exits_one(config_file, tmp_path):
    """One test passed, one failed: a warning for the log, one naming the report."""
    result, report, printed, _events = invoke_run(
        config_file, tmp_path, passed=1, failed=1, write_report=True
    )

    warning = "Experiment execution finished: 1 of 2 tests failed"
    assert result.exit_code == 1, printed
    assert printed == {
        "success": [],
        "warning": [warning, f"{warning}; see {report}"],
        "error": [],
    }


def test_the_warning_counts_every_test_of_the_run(config_file, tmp_path):
    """Two of five tests failed, and no report was written: the warning says so.

    The first warning is the log's copy, given before cleanup with the console
    quiet; the second is the console line, given after cleanup.
    """
    result, _report, printed, events = invoke_run(
        config_file, tmp_path, passed=3, failed=2
    )

    warning = "Experiment execution finished: 2 of 5 tests failed"
    assert result.exit_code == 1, printed
    assert printed["warning"] == [warning, warning]
    assert SUCCESS not in printed["success"]
    assert events == [
        ("quiet console", logging.CRITICAL + 1),
        ("warning", warning),
        ("console back",),
        ("cleanup",),
        ("warning", warning),
    ]


def test_a_run_in_which_every_test_passed_ends_on_its_success_line(
    config_file, tmp_path
):
    """Every test passed: the success line, no warning, exit code 0."""
    result, _report, printed, _events = invoke_run(
        config_file, tmp_path, passed=2, failed=0
    )

    assert result.exit_code == 0, printed
    assert printed == {"success": [SUCCESS], "warning": [], "error": []}
