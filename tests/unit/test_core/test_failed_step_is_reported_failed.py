"""A step that raises is reported as failed, never as completed.

These tests drive the real ``TestExecutor.execute_steps`` through a real
``StepEventEmitter`` and a real ``EventManager``, so every event they read is one
the manager delivered. The wait step's early-termination check is made to raise,
which fails the wait step and then the whole step run. Passing runs check that
each step announces its start under its own id, as it reports its end, that the
wait step's started event carries the wait's configuration, and that a real
``MetricsObserver`` counts two executed and two passed steps for each test, also
for a test that runs right after another.
"""

import logging
from types import SimpleNamespace

import pytest

from panther.config.core.models.experiment import StepsConfig
from panther.core.events.step.emitter import StepEventEmitter
from panther.core.events.step.events import (
    StepExecutionCompletedEvent,
    StepExecutionFailedEvent,
    StepExecutionStartedEvent,
)
from panther.core.events.test.events import (
    TestCompletedEvent,
    TestExecutionStartedEvent,
)
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.execution import test_executor as executor_mod


class DeliveredEvents:
    """An observer that keeps every event the EventManager delivers to it."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


class FakeClock:
    """A clock that only moves when the code under test sleeps."""

    def __init__(self) -> None:
        self.now = 1000.0

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds


class BrokenEnvironment:
    """An environment whose early-termination check raises."""

    def should_terminate_early(self) -> bool:
        raise RuntimeError("environment check broke")


class QuietEnvironment:
    """An environment that never asks the wait step to end early."""

    def should_terminate_early(self) -> bool:
        return False


class StartBreakingEmitter(StepEventEmitter):
    """A step emitter whose step-run started event raises before any step runs."""

    def emit_step_execution_started(self, *args, **kwargs) -> None:
        raise RuntimeError("started event broke")


def build_executor(step_emitter, environment, test_name):
    """Build an executor of a five-second wait step that sends with step_emitter.

    Args:
        step_emitter: The step event emitter the executor sends its events with.
        environment: The one environment the wait step asks about ending early.
        test_name: The name of the test the steps belong to.

    Returns:
        The ``TestExecutor``.
    """
    test_case = SimpleNamespace(
        logger=logging.Logger("test_failed_step", logging.DEBUG),
        test_config=SimpleNamespace(steps=StepsConfig(wait=5)),
        emitter_registry=SimpleNamespace(
            get_emitter=lambda name: step_emitter if name == "step" else None
        ),
        environment_plugin_manager=[environment],
        test_name=test_name,
    )
    return executor_mod.TestExecutor(test_case)


def build_step_run(
    monkeypatch,
    environment,
    emitter_class=StepEventEmitter,
    test_name="failing-step-test",
):
    """Build an executor of a five-second wait step and an observer of its events.

    Args:
        monkeypatch: The test's monkeypatch fixture, used to install a fake clock.
        environment: The one environment the wait step asks about ending early.
        emitter_class: The step emitter class the executor sends its events with.
        test_name: The name of the test the steps belong to.

    Returns:
        The ``TestExecutor`` and the observer the ``EventManager`` delivers to.
    """
    clock = FakeClock()
    monkeypatch.setattr(
        executor_mod, "time", SimpleNamespace(time=clock.time, sleep=clock.sleep)
    )
    EventManager.reset_instance()
    event_manager = EventManager.get_instance()
    observer = DeliveredEvents()
    event_manager.register_observer(observer)
    step_emitter = emitter_class(event_manager)
    return build_executor(step_emitter, environment, test_name), observer


def delivered_step_events(observer):
    """Return the started, completed and failed step events the observer received."""
    return [
        e
        for e in observer.events
        if isinstance(
            e,
            (
                StepExecutionStartedEvent,
                StepExecutionCompletedEvent,
                StepExecutionFailedEvent,
            ),
        )
    ]


def run_failing_steps(monkeypatch, emitter_class=StepEventEmitter):
    """Run a failing wait step and return the step events the observer received."""
    executor, observer = build_step_run(monkeypatch, BrokenEnvironment(), emitter_class)

    with pytest.raises(RuntimeError) as raised:
        executor.execute_steps()

    return raised.value, delivered_step_events(observer)


def test_a_failing_step_sends_failed_events_and_no_completed_event(monkeypatch):
    error, events = run_failing_steps(monkeypatch)

    assert str(error) == "environment check broke"
    assert not [e for e in events if isinstance(e, StepExecutionCompletedEvent)]
    failed = [e for e in events if isinstance(e, StepExecutionFailedEvent)]
    # The wait step fails first, then the step run that holds it.
    assert [(e.entity_id, e.step_name) for e in failed] == [
        ("wait", "wait"),
        ("execute_steps", "Execute test steps"),
    ]
    for event in failed:
        assert event.test_case_id == "failing-step-test"
        assert event.error_message == "environment check broke"
        assert event.error_details == {"error_type": "RuntimeError"}


def test_a_failed_event_carries_the_time_spent_before_the_failure(monkeypatch):
    _, events = run_failing_steps(monkeypatch)

    failed = {e.entity_id: e for e in events if isinstance(e, StepExecutionFailedEvent)}
    # The first 0.5 s slice of the 5 s wait ran before the check raised.
    assert failed["wait"].duration == pytest.approx(0.5)
    assert failed["execute_steps"].duration == pytest.approx(0.5)


def test_a_failure_before_any_step_runs_is_reported_with_no_duration(monkeypatch):
    error, events = run_failing_steps(monkeypatch, emitter_class=StartBreakingEmitter)

    assert str(error) == "started event broke"
    failed = [e for e in events if isinstance(e, StepExecutionFailedEvent)]
    assert [(e.entity_id, e.duration) for e in failed] == [("execute_steps", None)]
    assert failed[0].error_details == {"error_type": "RuntimeError"}


def test_each_step_announces_its_start_under_its_own_id(monkeypatch):
    executor, observer = build_step_run(monkeypatch, QuietEnvironment())

    executor.execute_steps()

    events = delivered_step_events(observer)
    started = [e for e in events if isinstance(e, StepExecutionStartedEvent)]
    completed = [e for e in events if isinstance(e, StepExecutionCompletedEvent)]
    # The step run announces itself, then the wait step under its own id.
    assert [(e.entity_id, e.step_name) for e in started] == [
        ("execute_steps", "Execute test steps"),
        ("wait", "wait"),
    ]
    # Every step that announced its start reports its end.
    assert sorted(e.entity_id for e in completed) == sorted(
        e.entity_id for e in started
    )


def test_the_wait_steps_started_event_carries_its_wait_config(monkeypatch):
    executor, observer = build_step_run(monkeypatch, QuietEnvironment())

    executor.execute_steps()

    started = {
        e.entity_id: e
        for e in delivered_step_events(observer)
        if isinstance(e, StepExecutionStartedEvent)
    }
    assert started["wait"].step_config == {"type": "wait", "duration": 5}


def count_steps_of_passing_runs(monkeypatch, metrics_observer, test_names):
    """Run a passing step run per test, one after another, and count its steps.

    Each test is framed by its execution-started and completed events, as a run
    sends them, and the event manager's duplicate cache is cleared after each
    test, as the experiment manager does.

    Args:
        monkeypatch: The test's monkeypatch fixture, used to install a fake clock.
        metrics_observer: The real ``MetricsObserver`` that counts the steps.
        test_names: The names of the tests to run, in order.

    Returns:
        One ``(test name, executed, passed, failed)`` row per completed test.
    """
    first, _ = build_step_run(monkeypatch, QuietEnvironment(), test_name=test_names[0])
    step_emitter = first.test_case.emitter_registry.get_emitter("step")
    event_manager = EventManager.get_instance()
    event_manager.register_observer(metrics_observer)
    for name in test_names:
        executor = build_executor(step_emitter, QuietEnvironment(), name)
        event_manager.notify(TestExecutionStartedEvent(test_id=name))
        executor.execute_steps()
        event_manager.notify(TestCompletedEvent(test_id=name))
        event_manager.clear_signature_cache()
    return [
        (m.test_name, m.steps_executed, m.steps_passed, m.steps_failed)
        for m in metrics_observer.completed_test_metrics
    ]


def test_a_passing_step_run_counts_two_executed_two_passed(
    monkeypatch, real_metrics_observer
):
    rows = count_steps_of_passing_runs(
        monkeypatch, real_metrics_observer, ["passing-test"]
    )

    # The step run and the wait step each count once.
    assert rows == [("passing-test", 2, 2, 0)]


def test_back_to_back_test_cases_each_count_their_own_steps(
    monkeypatch, real_metrics_observer
):
    # Both tests' steps have the same ids and start one right after the other:
    # the second test's step events are not taken for the first's.
    rows = count_steps_of_passing_runs(
        monkeypatch, real_metrics_observer, ["first-test", "second-test"]
    )

    assert rows == [("first-test", 2, 2, 0), ("second-test", 2, 2, 0)]
