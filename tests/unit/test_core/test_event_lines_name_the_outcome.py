"""A completed test and a completed step are logged as what they are.

``TestCompletedEvent`` and ``StepExecutionCompletedEvent`` are emitted only on
success and carry no ``passed`` or ``success`` key. A completed test is
summarized as passed, and the completed-step line names the step's id, with its
duration when the event has one. A failed test execution's line names the test,
which the event carries as its entity id rather than as a ``test_name`` key; so
does the logger observer's line of every test event whose data has neither a
``test_name`` nor a ``test_id`` key. A run that a critical error stops early
sends one ``experiment.finished_early`` event, which names the error's own
severity and category.
"""

import json
import logging
from types import SimpleNamespace

import pytest

from panther.core.events.event_summarizer import EventSummarizer
from panther.core.events.experiment.events import ExperimentFinishedEarlyEvent
from panther.core.events.step.events import StepExecutionCompletedEvent
from panther.core.events.test import events as test_events
from panther.core.exceptions.fast_fail import (
    DockerComposeException,
    PortConflictException,
)
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.logger_observer import LoggerObserver


class _RecordingHandler(logging.Handler):
    """Keep every record the observer's logger emits."""

    def __init__(self):
        """Accept records at every level."""
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        """Store the record."""
        self.records.append(record)


@pytest.fixture
def observer_records():
    """Yield an ExperimentObserver and the records its logger emits.

    PANTHER's logger factory turns propagation off, so the handler is attached
    to the observer's own logger rather than read through caplog.
    """
    logger = logging.getLogger("ExperimentObserver")
    previous_level = logger.level
    observer = ExperimentObserver(log_level="DEBUG")
    handler = _RecordingHandler()
    observer.logger.addHandler(handler)
    try:
        yield observer, handler.records
    finally:
        observer.logger.removeHandler(handler)
        observer.logger.setLevel(previous_level)


def test_a_completed_test_is_summarized_as_passed():
    """The summary of a TestCompletedEvent says the test passed."""
    event = test_events.TestCompletedEvent(test_id="t1", test_name="t1")

    summary = EventSummarizer.summarize_event(event.get_type(), event.data)

    assert summary.summary == "Test passed: t1"
    assert summary.details["passed"] is True


def test_a_completed_step_line_names_the_step(observer_records):
    """The completed-step line names the step's id and no failure."""
    observer, records = observer_records
    event = StepExecutionCompletedEvent(
        step_id="step-7", step_name="deploy", test_case_id="t1", duration=1.5
    )

    assert observer.on_event(event) is True

    lines = [
        r.getMessage()
        for r in records
        if r.levelno == logging.INFO and r.getMessage().startswith("Step completed")
    ]
    assert len(lines) == 1
    assert "step-7" in lines[0]
    assert "None" not in lines[0]
    assert "Failed" not in lines[0]


def test_a_completed_step_without_a_duration_names_only_the_step(observer_records):
    """A completed step with no duration is logged by its id alone."""
    observer, records = observer_records
    event = StepExecutionCompletedEvent(
        step_id="step-7", step_name="deploy", test_case_id="t1", duration=None
    )

    assert observer.on_event(event) is True

    lines = [
        r.getMessage()
        for r in records
        if r.levelno == logging.INFO and r.getMessage().startswith("Step completed")
    ]
    assert lines == ["Step completed: step-7"]


def test_a_failed_test_execution_line_names_the_test(observer_records):
    """The failed-execution line names the test the event is about."""
    observer, records = observer_records
    event = test_events.TestExecutionFailedEvent(test_id="t1", error_message="boom")

    assert observer.on_event(event) is True

    lines = [
        r.getMessage()
        for r in records
        if r.levelno == logging.ERROR
        and r.getMessage().startswith("Test execution failed")
    ]
    assert lines == ["Test execution failed: t1 - boom"]


def _logged_line(event, **settings):
    """Return the one line a LoggerObserver built with settings logs for event."""
    observer = LoggerObserver(log_to_console=False, **settings)
    handler = _RecordingHandler()
    observer.logger.addHandler(handler)
    try:
        assert observer.on_event(event) is True
    finally:
        observer.close()
    assert len(handler.records) == 1
    return handler.records[0].getMessage()


@pytest.mark.parametrize(
    "event",
    [
        test_events.TestEnvironmentSetupFailedEvent(
            test_id="t1", environment_type="docker_compose", error_message="boom"
        ),
        test_events.TestExecutionFailedEvent(test_id="t1", error_message="boom"),
        test_events.TestSetupStartedEvent(test_id="t1"),
        test_events.TestTeardownStartedEvent(test_id="t1"),
    ],
    ids=lambda event: event.name,
)
def test_a_test_events_line_names_its_test(event):
    """A test event whose data has no name is logged with its test's id."""
    kind = event.get_type()

    assert f"[{kind}] Test {kind}: t1 (" in _logged_line(event)
    details = json.loads(_logged_line(event, structured_output=True))["details"]
    assert details == {"test_name": "t1"}


def test_a_test_events_own_name_comes_before_its_id():
    """A test event whose data holds a test_name is logged with that name."""
    event = test_events.TestCreatedEvent(test_id="t1", test_name="handshake")

    assert "Test test.created: handshake (" in _logged_line(event)


@pytest.mark.parametrize("empty", ["", None, "  "], ids=["empty", "none", "blank"])
def test_a_test_event_with_an_empty_id_is_logged_as_unknown(empty):
    """With no name, and an empty or blank id, the line says 'unknown'."""
    event = test_events.TestExecutionFailedEvent(test_id=empty, error_message="boom")

    assert "Test test.execution_failed: unknown (" in _logged_line(event)


class _FinishedEarlyEvents:
    """Record every experiment.finished_early event the event manager delivers."""

    def __init__(self):
        """Start with no event."""
        self.seen = []

    def on_event(self, event):
        """Keep the event when it is an ExperimentFinishedEarlyEvent."""
        if isinstance(event, ExperimentFinishedEarlyEvent):
            self.seen.append(event)


class _FailingDeploy:
    """A test case whose run fails the way a failed compose up does."""

    def __init__(self, test_dir):
        """Name the test and its directory."""
        self.test_config = SimpleNamespace(name="deploy")
        self.test_experiment_dir = test_dir

    def run(self):
        """Raise the critical error a failed compose up raises."""
        raise DockerComposeException("compose up failed", "docker compose up", 1)


def test_a_run_a_critical_error_stops_sends_one_finished_early_event(
    real_experiment_manager,
):
    """The run's own handler does not repeat the fast-fail handler's event."""
    manager = real_experiment_manager
    manager.dry_run = False
    recorder = _FinishedEarlyEvents()
    manager.event_manager.register_observer(recorder)
    manager.test_cases = [_FailingDeploy(manager.experiment_dir / "deploy")]

    with pytest.raises(Exception, match="compose up failed"):
        manager.run_tests()

    assert [event.data["reason"] for event in recorder.seen] == [
        "Critical docker_runtime Failure"
    ]


class _PortConflictDeploy(_FailingDeploy):
    """A test case whose run fails on a HIGH-severity port conflict."""

    def run(self):
        """Raise the error a port already in use raises."""
        raise PortConflictException("Port 4443 is in use", 4443, "server")


def test_a_high_severity_stop_is_not_called_critical(real_experiment_manager):
    """The finished-early reason names the error's own severity."""
    manager = real_experiment_manager
    manager.dry_run = False
    recorder = _FinishedEarlyEvents()
    manager.event_manager.register_observer(recorder)
    manager.test_cases = [_PortConflictDeploy(manager.experiment_dir / "deploy")]

    with pytest.raises(Exception, match="Port 4443 is in use"):
        manager.run_tests()

    assert [event.data["reason"] for event in recorder.seen] == [
        "High network_setup Failure"
    ]
