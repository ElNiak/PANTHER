"""A failed test is reported once, and a test's start is announced once.

A test case announces its own start and its own outcome, under the name of its
folder (``0_test_case``); one that stops before that has no start event. The
experiment manager sends ``test.failed``, under the name the configuration
gives the test, only for a test that sent none: one that stops before the test
case reports an error, or that is interrupted. So the experiment folder's
stored results hold one result for each test here, and the experiment's event
log names each test it says has started. The reports name the folder that ended a
test's set-up.
"""

import json
import re
from unittest.mock import patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.reporting.experiment_reporter import ExperimentReporter
from panther.core.reporting.status_collector import StatusCollector, TestStatus
from panther.core.test_cases.test_case_impl import TestCase
from panther.plugins.environments.network_environment.docker_compose.docker_compose import (  # noqa: E501
    DockerComposeEnvironment,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_output_manager import (  # noqa: E501
    DockerComposeOutputManager,
)
from panther.plugins.environments.network_environment.docker_compose.docker_compose_port_manager import (  # noqa: E501
    DockerComposePortManager,
)

#: What a test case runs between its start and its outcome, short of teardown
PHASES = (
    "setup_services",
    "prepare_services",
    "setup_environment",
    "deploy_services",
    "execute_steps",
    "validate_assertions",
)
#: The two of them that prepare a test's environment
SET_UP = {
    name: getattr(TestCase, name) for name in ("setup_services", "setup_environment")
}


class _Delivered:
    """Record the test events the event manager delivers."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        if event.get_type().startswith("test."):
            self.events.append(event)

    def named(self, event_type):
        """Return the entity ids of the delivered events of one type, in order."""
        return [e.entity_id for e in self.events if e.get_type() == event_type]

    def failures(self):
        """Return each test.failed as its entity id and its message."""
        return [
            (e.entity_id, e.data["error_message"])
            for e in self.events
            if e.get_type() == "test.failed"
        ]


@pytest.fixture
def run(real_experiment_manager, minimal_test_config):
    """Build a manager whose real test cases have the given names."""
    manager = real_experiment_manager

    def build(*names):
        tests = [minimal_test_config.model_copy(update={"name": n}) for n in names]
        with patch.object(
            manager.plugin_manager,
            "validate_experiment_plugins",
            return_value=(True, []),
        ):
            manager.initialize_experiments(ExperimentConfig(tests=tests))
        manager.dry_run = False
        delivered = _Delivered()
        manager.event_manager.register_observer(delivered)
        return manager, delivered

    yield build
    manager.cleanup()


@pytest.fixture
def phases():
    """Give every test case phases that do nothing, unless a test sets one.

    The value is the patched methods by name; ``_run_tester_analysis`` returns
    True, so a test case passes as it is.
    """
    patchers = {
        name: patch.object(TestCase, name)
        for name in (*PHASES, "teardown_environment", "_run_tester_analysis")
    }
    mocks = {name: patcher.start() for name, patcher in patchers.items()}
    mocks["_run_tester_analysis"].return_value = True
    yield mocks
    for patcher in patchers.values():
        patcher.stop()


def _stored_counts(manager):
    """Return the total and failed counts of the experiment folder's results."""
    exports = sorted(manager.experiment_dir.glob("test_results_*.json"))
    assert len(exports) == 1, exports
    summary = json.loads(exports[0].read_text(encoding="utf-8"))["summary"]
    return summary["total_tests"], summary["failed"]


def _stored_failures(manager):
    """Return the message of each test.failed the experiment folder stores."""
    errors = manager.experiment_dir / "error_events.jsonl"
    rows = map(json.loads, errors.read_text(encoding="utf-8").splitlines())
    return [r["error_message"] for r in rows if r.get("event_type") == "test.failed"]


def _start_lines(manager):
    """Return the test each start line of the experiment's event log names."""
    log = manager.logs_dir / "experiment_events.log"
    # The log's lines carry colour codes
    text = re.sub(r"\x1b\[[0-9;]*m", "", log.read_text(encoding="utf-8"))
    return re.findall(r"Test execution started: (.*)", text)


def _run_log(manager):
    """Return the text of the run's own log."""
    return (manager.experiment_dir / "experiment.log").read_text(encoding="utf-8")


def _assert_reported_once(manager, delivered, message):
    """Assert the one failed test case's own report is all that is stored."""
    assert delivered.failures() == [("0_test_case", message)]
    assert delivered.named("test.execution_started") == ["0_test_case"]
    assert _stored_counts(manager) == (1, 1)
    assert _stored_failures(manager) == [message]
    assert _start_lines(manager) == ["0_test_case"]


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("boom"),
        AttributeError("no emit_service_setup_completed here"),
        LookupError("an error no arm of the manager names"),
    ],
    ids=["expected", "missing-emitter-method", "unexpected"],
)
def test_a_test_that_fails_with_an_error_is_stored_once(run, phases, error):
    """The test case's report is the only one, whichever arm catches the error."""
    manager, delivered = run("test_case")
    phases["setup_services"].side_effect = error

    assert manager.run_tests() is False

    _assert_reported_once(manager, delivered, str(error))
    # The manager still logs the error, whether or not it sends an event
    assert "Test case test_case failed" in _run_log(manager)
    assert (manager.passed_test_count, manager.failed_test_count) == (0, 1)


def test_an_interrupted_teardown_after_an_error_keeps_the_tests_own_report(run, phases):
    """An interrupt after the test reported its error sends no second failure."""
    manager, delivered = run("test_case")
    phases["setup_services"].side_effect = RuntimeError("boom")
    phases["teardown_environment"].side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    _assert_reported_once(manager, delivered, "boom")


def test_an_interrupted_teardown_after_a_failed_analysis_keeps_the_tests_own_report(
    run, phases
):
    """An interrupt after a failed analysis sends no second failure."""
    manager, delivered = run("test_case")
    phases["_run_tester_analysis"].return_value = False
    phases["teardown_environment"].side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    _assert_reported_once(manager, delivered, "Tester analysis failed")


def test_a_teardown_that_fails_after_an_error_keeps_the_tests_own_text(run, phases):
    """The stored failure names the test's error, not its teardown's."""
    manager, delivered = run("test_case")
    phases["setup_services"].side_effect = RuntimeError("boom")
    phases["teardown_environment"].side_effect = RuntimeError("teardown broke")

    assert manager.run_tests() is False

    _assert_reported_once(manager, delivered, "boom")
    assert "Test case test_case failed: teardown broke" in _run_log(manager)


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("never started"),
        AttributeError("no emit_service_setup_completed here"),
    ],
    ids=["expected", "missing-emitter-method"],
)
def test_a_test_that_reports_nothing_is_reported_by_the_manager(run, phases, error):
    """The first test's report does not stand for the second, which sent none."""
    manager, delivered = run("first one", "second")
    phases["setup_services"].side_effect = RuntimeError("boom")

    with patch.object(manager.test_cases[1], "run", side_effect=error):
        assert manager.run_tests() is False

    assert delivered.failures() == [
        ("0_first_one", "boom"),
        ("second", str(error)),
    ]
    assert delivered.named("test.execution_started") == ["0_first_one"]
    assert _stored_counts(manager) == (2, 2)


def test_the_run_goes_on_after_a_test_whose_environment_is_not_prepared(run, phases):
    """The first test's log folder cannot be made; the second test passes.

    The run is the same under every network environment: Docker Compose stands
    for them, without its checks of the host and what it renders.
    """
    manager, delivered = run("refused", "accepted")
    folder = manager.experiment_dir / "0_refused" / "logs" / "test_service"
    folder.parent.mkdir(parents=True)
    folder.symlink_to(manager.experiment_dir / "nowhere" / "at-all")

    with (
        patch.multiple(TestCase, **SET_UP),
        patch.object(DockerComposePortManager, "check_port_availability"),
        patch.object(DockerComposeOutputManager, "check_disk_space"),
        patch.object(DockerComposeOutputManager, "setup_certificates"),
        patch.object(DockerComposeEnvironment, "generate_environment_services"),
    ):
        manager.run_tests()

    ((name, message),) = delivered.failures()
    assert name == "0_refused"
    assert str(folder) in message
    phases["deploy_services"].assert_called_once_with()
    assert delivered.named("test.completed") == ["1_accepted"]
    assert (manager.passed_test_count, manager.failed_test_count) == (1, 1)

    ExperimentReporter(manager.experiment_dir).generate_reports()
    for report in ("experiment_summary.json", "EXPERIMENT_REPORT.md"):
        assert f"File exists: '{folder}'" in (
            manager.experiment_dir / report
        ).read_text(encoding="utf-8")


def test_a_passing_test_starts_once(run, phases):
    """A passed test has one start, one completion and no failure."""
    manager, delivered = run("test_case")

    assert manager.run_tests() is True

    assert delivered.named("test.execution_started") == ["0_test_case"]
    assert delivered.named("test.completed") == ["0_test_case"]
    assert delivered.failures() == []
    assert _start_lines(manager) == ["0_test_case"]


def test_an_interrupted_test_is_reported_by_the_manager(run, phases):
    """A test case reports no interrupt, so the manager's event tells the report."""
    manager, delivered = run("test_case")
    phases["setup_services"].side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    assert delivered.failures() == [("test_case", "Test interrupted")]
    summary = StatusCollector(manager.experiment_dir).collect_experiment_summary()
    (test,) = [t for t in summary.tests if t.name == "0_test_case"]
    assert (test.status, test.error_message) == (TestStatus.FAILED, "Test interrupted")


@pytest.mark.parametrize("names", [("only",), ("failed", "only")], ids=["1st", "2nd"])
def test_an_interrupt_before_a_test_runs_is_reported_by_the_manager(run, phases, names):
    """An interrupt while a test's configuration is saved gives that test's event."""
    manager, delivered = run(*names)
    phases["setup_services"].side_effect = RuntimeError("boom")
    save = manager._save_test_configuration

    def interrupted_save(test_config, test_dir):
        if test_config.name == "only":
            raise KeyboardInterrupt
        save(test_config, test_dir)

    with patch.object(manager, "_save_test_configuration", interrupted_save):
        with pytest.raises(KeyboardInterrupt):
            manager.run_tests()

    earlier = [("0_failed", "boom")] if len(names) == 2 else []
    assert delivered.failures() == [*earlier, ("only", "Test interrupted")]


def test_a_passed_test_whose_status_line_fails_is_still_reported(run, phases):
    """A guard: the test case sent no failure, so the manager's event goes out."""
    manager, delivered = run("test_case")
    manager.global_config.progress.show_test_status = True
    info = manager.logger.info

    def failing_info(message, *args, **kwargs):
        if "Completed: " in str(message):
            raise ValueError("status line broke")
        info(message, *args, **kwargs)

    with patch.object(manager.logger, "info", failing_info):
        assert manager.run_tests() is True

    assert delivered.named("test.completed") == ["0_test_case"]
    assert delivered.failures() == [("test_case", "status line broke")]
    assert (manager.passed_test_count, manager.failed_test_count) == (1, 0)
