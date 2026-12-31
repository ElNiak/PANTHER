"""A run ends with exactly one experiment.completed or experiment.failed event.

``run_tests`` sends experiment.completed when every test passed, and
experiment.failed, naming how many tests failed, when any test failed or none
was counted.  A run that stops on an error sends experiment.failed once, after
its one experiment.finished_early: a test's fast-fail stop, or a failure while
the experiment is initialized, also in a step that sent its own.  An interrupt
sends experiment.failed alone, with no finished_early.  A dry run sends
neither.  The state observer then ends the workflow COMPLETED or FAILED; a run
that fails before its workflow starts has no workflow to end, and the observer
reports no refused move.  The event summarizer's experiment.completed line
names the run's counts and duration.
"""

import logging
from unittest.mock import patch

import pytest

from panther.config.core.models.experiment import ExperimentConfig
from panther.core.events.event_summarizer import EventImportance, EventSummarizer
from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentFailedEvent,
    ExperimentFinishedEarlyEvent,
    ExperimentPluginLoadingFailedEvent,
)
from panther.core.exceptions.experiment_exceptions import (
    ExperimentInitializationError,
    PluginValidationError,
    TestExecutionError,
)
from panther.core.exceptions.fast_fail import DockerComposeException

END_EVENTS = (
    ExperimentCompletedEvent,
    ExperimentFailedEvent,
    ExperimentFinishedEarlyEvent,
    ExperimentPluginLoadingFailedEvent,
)


class _Delivered:
    """Record, in order, the delivered events of the run-end classes.

    With ``forget`` set, the recorder calls it after each event it records:
    the event manager's ``clear_signature_cache``, so that its filter of
    exact copies cannot hide a second event that repeats the first.
    """

    def __init__(self, forget=None):
        self.events = []
        self.forget = forget

    def on_event(self, event):
        if isinstance(event, END_EVENTS):
            self.events.append(event)
            if self.forget is not None:
                self.forget()

    def types(self):
        return [type(event) for event in self.events]


class _Case:
    """A test case with a real config and directory that returns or raises."""

    def __init__(self, config, test_dir, result=None, error=None):
        self.test_config = config
        self.test_experiment_dir = test_dir
        self.result = result
        self.error = error

    def run(self):
        if self.error is not None:
            raise self.error
        return self.result

    def perform_dry_run(self):
        return True


@pytest.fixture
def fresh_manager(real_experiment_manager):
    """Return a real manager with no workflow yet, cleaned up after the test."""
    yield real_experiment_manager
    real_experiment_manager.cleanup()


@pytest.fixture
def manager(fresh_manager):
    """Return a real manager that runs its tests, its workflow in plugin loading."""
    fresh_manager.dry_run = False
    fresh_manager.metrics_collector = None
    emitter = fresh_manager.experiment_emitter
    emitter.emit_initialized(config={"experiment_name": "end-events"})
    emitter.emit_plugin_loading_started()
    return fresh_manager


@pytest.fixture
def delivered(fresh_manager):
    """Record the run-end events the manager's event manager delivers."""
    recorder = _Delivered()
    fresh_manager.event_manager.register_observer(recorder)
    yield recorder
    fresh_manager.event_manager.unregister_observer(recorder)


@pytest.fixture
def delivered_unfiltered(fresh_manager):
    """Record every run-end event the run sends, repeats included.

    The recorder clears the event manager's duplicate cache after each event,
    so an exact copy of an earlier event is delivered and counted too.
    """
    event_manager = fresh_manager.event_manager
    recorder = _Delivered(forget=event_manager.clear_signature_cache)
    event_manager.register_observer(recorder)
    yield recorder
    event_manager.unregister_observer(recorder)


@pytest.fixture
def case(minimal_test_config, tmp_path):
    """Build a named test case that returns ``result`` or raises ``error``."""

    def build(name, result=None, error=None):
        config = minimal_test_config.model_copy(update={"name": name})
        test_dir = tmp_path / name
        test_dir.mkdir()
        return _Case(config, test_dir, result=result, error=error)

    return build


@pytest.fixture
def state_log(caplog, fresh_manager):
    """Capture the manager's state observer records, whatever its propagation."""
    logger = fresh_manager.state_observer.logger
    # A propagating logger already reaches caplog's handler through the root
    attach = not logger.propagate
    if attach:
        logger.addHandler(caplog.handler)
    caplog.set_level(logging.DEBUG, logger=logger.name)
    yield caplog
    if attach:
        logger.removeHandler(caplog.handler)


def _workflow_state(manager):
    workflow_id = manager.state_observer.current_experiment_id
    return manager.workflow_tracker.get_workflow_state(workflow_id).value


def test_a_run_in_which_every_test_passed_completes(manager, delivered, case):
    """One completed event with the run's counts, and the workflow COMPLETED."""
    manager.test_cases = [case("first", result=None), case("second", result=True)]

    assert manager.run_tests() is True

    assert delivered.types() == [ExperimentCompletedEvent]
    summary = delivered.events[0].data["summary"]
    assert (summary["total"], summary["successful"], summary["failed"]) == (2, 2, 0)
    assert summary["duration_seconds"] >= 0
    assert _workflow_state(manager) == "completed"


def test_a_run_in_which_a_test_failed_fails_with_the_counts(manager, delivered, case):
    """One failed event naming the failed tests, and the workflow FAILED."""
    manager.test_cases = [case("passing", result=None), case("failing", result=False)]

    assert manager.run_tests() is True

    assert delivered.types() == [ExperimentFailedEvent]
    data = delivered.events[0].data
    assert data["error_message"] == "1 of 2 tests failed"
    assert data["error_type"] == "TestsFailed"
    summary = data["summary"]
    assert (summary["total"], summary["successful"], summary["failed"]) == (2, 1, 1)
    assert _workflow_state(manager) == "failed"


def test_a_run_in_which_every_test_failed_fails_with_the_counts(
    manager, delivered, case
):
    """A test that returns False and one that raises a handled error both count.

    The run returns False and sends one failed event naming both tests, and
    no completed event.
    """
    manager.test_cases = [
        case("returns-false", result=False),
        case("raises", error=ValueError("bad value")),
    ]

    assert manager.run_tests() is False

    assert delivered.types() == [ExperimentFailedEvent]
    data = delivered.events[0].data
    assert data["error_message"] == "2 of 2 tests failed"
    assert data["error_type"] == "TestsFailed"
    summary = data["summary"]
    assert (summary["total"], summary["successful"], summary["failed"]) == (2, 0, 2)
    assert _workflow_state(manager) == "failed"


def test_a_run_that_counted_no_test_fails(manager, delivered):
    """A run with no test case ends failed, as its False return says."""
    manager.test_cases = []

    assert manager.run_tests() is False

    assert delivered.types() == [ExperimentFailedEvent]
    data = delivered.events[0].data
    assert data["error_message"] == "No test ran"
    assert data["error_type"] == "NoTestRan"


def test_a_fast_fail_stop_sends_one_early_finish_then_one_failure(
    manager, delivered, case
):
    """The stop's finished_early comes first, then a single failed event."""
    error = DockerComposeException("boom", command="up", returncode=1)
    manager.test_cases = [case("deploy", error=error), case("never", result=True)]

    with pytest.raises(TestExecutionError):
        manager.run_tests()

    assert delivered.types() == [ExperimentFinishedEarlyEvent, ExperimentFailedEvent]
    data = delivered.events[1].data
    assert data["error_type"] == "DockerComposeException"
    assert "boom" in data["error_message"]
    assert _workflow_state(manager) == "failed"


def test_an_interrupted_run_sends_one_failure(manager, delivered, case):
    """An interrupt during a test sends one failed event alone and is re-raised."""
    manager.test_cases = [case("interrupted", error=KeyboardInterrupt())]

    with pytest.raises(KeyboardInterrupt):
        manager.run_tests()

    assert delivered.types() == [ExperimentFailedEvent]
    assert delivered.events[0].data["error_type"] == "KeyboardInterrupt"
    assert _workflow_state(manager) == "failed"


def test_a_dry_run_sends_no_end_event(manager, delivered, case):
    """A guard: a dry run returns before the tests and sends neither event."""
    manager.dry_run = True
    manager.test_cases = [case("dry", result=True)]

    manager.run_tests()

    assert delivered.types() == []


def test_a_failed_plugin_validation_ends_with_one_failure(
    fresh_manager, delivered, minimal_test_config
):
    """plugin_loading_failed, finished_early, then one experiment.failed."""
    manager = fresh_manager

    with patch.object(
        manager.plugin_manager,
        "validate_experiment_plugins",
        return_value=(False, ["service plugin 'nope' not found"]),
    ):
        with pytest.raises(PluginValidationError):
            manager.initialize_experiments(
                ExperimentConfig(tests=[minimal_test_config])
            )

    assert delivered.types() == [
        ExperimentPluginLoadingFailedEvent,
        ExperimentFinishedEarlyEvent,
        ExperimentFailedEvent,
    ]
    failure = delivered.events[2].data
    assert failure["error_type"] == "PluginValidationError"
    assert "service plugin 'nope' not found" in failure["error_message"]
    assert _workflow_state(manager) == "failed"


def test_a_missing_module_ends_with_one_failure(
    fresh_manager, delivered, minimal_test_config
):
    """A module the plugin check cannot import sends one failed event.

    The import error reaches the initialization's import handler, which sends
    finished_early with an import error's reason, then experiment.failed with
    the error's type name, and raises an initialization error that says it
    was an import error.  The broad handler would give another reason and
    message.
    """
    manager = fresh_manager

    with patch.object(
        manager.plugin_manager,
        "validate_experiment_plugins",
        side_effect=ModuleNotFoundError("No module named 'gone'"),
    ):
        with pytest.raises(
            ExperimentInitializationError, match="^Import error: .*gone"
        ):
            manager.initialize_experiments(
                ExperimentConfig(tests=[minimal_test_config])
            )

    assert delivered.types() == [ExperimentFinishedEarlyEvent, ExperimentFailedEvent]
    assert delivered.events[0].data["reason"] == "Import Error: ModuleNotFoundError"
    failure = delivered.events[1].data
    assert failure["error_type"] == "ModuleNotFoundError"
    assert failure["error_message"] == "No module named 'gone'"
    assert _workflow_state(manager) == "failed"


def test_a_test_case_that_cannot_be_built_ends_with_one_failure(
    fresh_manager, delivered_unfiltered, minimal_test_config
):
    """A test case whose construction raises sends one finished_early, one failure.

    The test-case step sends its own finished_early and raises a test-case
    initialization error, which the initialization's broad handler turns into
    one experiment.failed naming that error, with no second finished_early.
    The recorder counts repeats, so a second one would be seen however soon
    after the first it came.
    """
    manager = fresh_manager
    delivered = delivered_unfiltered

    with patch(
        "panther.core.experiment_manager.TestCase",
        side_effect=ImportError("No module named 'gone'"),
    ):
        with pytest.raises(ExperimentInitializationError, match="gone"):
            manager.initialize_experiments(
                ExperimentConfig(tests=[minimal_test_config])
            )

    assert delivered.types() == [ExperimentFinishedEarlyEvent, ExperimentFailedEvent]
    assert delivered.events[0].data["reason"] == (
        "Test Case Initialization Error: ImportError"
    )
    failure = delivered.events[1].data
    assert failure["error_type"] == "TestCaseInitializationError"
    assert "No module named 'gone'" in failure["error_message"]
    assert _workflow_state(manager) == "failed"


def test_a_failure_before_the_workflow_starts_reports_no_refused_move(
    fresh_manager, delivered, state_log, minimal_test_config
):
    """A run that fails before its workflow starts sends one failure, no warning.

    The experiment's configuration cannot be written (a folder holds its
    name), so the run fails before experiment.initialized: the state
    observer has no workflow to mark failed and logs that at DEBUG only.
    """
    manager = fresh_manager
    (manager.experiment_dir / "experiment_config.yaml").mkdir()

    with pytest.raises(ExperimentInitializationError):
        manager.initialize_experiments(ExperimentConfig(tests=[minimal_test_config]))

    assert delivered.types() == [ExperimentFinishedEarlyEvent, ExperimentFailedEvent]
    records = [
        record
        for record in state_log.records
        if record.name == manager.state_observer.logger.name
    ]
    assert [r.getMessage() for r in records if r.levelno >= logging.WARNING] == []
    assert any(
        "failed before its workflow started" in r.getMessage()
        for r in records
        if r.levelno == logging.DEBUG
    )
    run_id = delivered.events[1].entity_id
    assert manager.workflow_tracker.get_workflow_state(run_id) is None


def test_the_completed_line_names_the_runs_counts_and_duration():
    """The summarizer reads experiment.completed's summary, as the run sends it.

    The line's structured duration is rounded as its text is.
    """
    summary = EventSummarizer.summarize_event(
        "experiment.completed",
        {
            "experiment_id": "global",
            "summary": {
                "total": 2,
                "successful": 2,
                "failed": 0,
                "duration_seconds": 1.23456,
            },
        },
    )

    assert summary.summary == (
        "Experiment completed: global - 2 of 2 tests passed in 1.23s"
    )
    assert summary.importance == EventImportance.HIGH
    assert (summary.details["total"], summary.details["failed"]) == (2, 0)
    assert summary.details["duration"] == 1.23


def test_the_tests_start_line_says_the_experiment_started():
    """experiment.execution_started reads "Experiment started", at MEDIUM."""
    summary = EventSummarizer.summarize_event(
        "experiment.execution_started", {"experiment_id": "global", "test_count": 2}
    )

    assert summary.summary == "Experiment started: global"
    assert summary.importance == EventImportance.MEDIUM
