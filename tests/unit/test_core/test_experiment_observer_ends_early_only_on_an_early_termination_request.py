"""The experiment observer ends a run early only when an environment asks it to.

Every environment error is logged at ERROR; only an error of type exactly
``early_termination``, an environment asking for the experiment to end early,
marks it finished early and logs the WARNING that says so.
"""

import logging

import pytest

from panther.core.events.environment.emitter import EnvironmentEventEmitter
from panther.core.events.environment.events import EnvironmentErrorEvent
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.plugins.environments.environment_event_methods import (
    EnvironmentPluginEventMixin,
)


class RecordingEventManager:
    """Keeps every event the emitter sends, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


class RecordingHandler(logging.Handler):
    """Keeps every record the observer's logger emits."""

    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def observer_lines():
    """Yield a fresh experiment observer and the records its logger emits.

    PANTHER's logger factory turns propagation off, so the handler is attached
    to the observer's own logger rather than read through caplog. The handler
    is removed afterwards. The shared logger is otherwise left as the logger
    factory and the observers this file builds configured it: the observer's
    level, the factory's propagation setting and its console handler.
    """
    observer = ExperimentObserver(
        name="early-end", track_timing=False, track_steps=False
    )
    handler = RecordingHandler()
    observer.logger.addHandler(handler)
    try:
        yield observer, handler.records
    finally:
        observer.logger.removeHandler(handler)


def lines_at(records, level):
    """Return the messages of the records logged at one level."""
    return [record.getMessage() for record in records if record.levelno == level]


def observe(event):
    """Hand one event to a fresh experiment observer.

    Returns the observer and what its ``on_event`` returned.
    """
    observer = ExperimentObserver(
        name="early-end", track_timing=False, track_steps=False
    )
    handled = observer.on_event(event)
    return observer, handled


class EarlyEndingEnvironment(EnvironmentPluginEventMixin):
    """A stub environment, named as a docker compose one, that asks to end early.

    Only its type, subtype and name are set, so that the request carries the
    ids a docker compose network environment's would.
    """

    def __init__(self, event_emitter):
        self.event_emitter = event_emitter
        self.env_type = "network_environment"
        self.env_sub_type = "docker_compose"
        self.env_name = "test"


def only_environment_error(events):
    """Return the single environment error the emitter sent."""
    assert len(events) == 1
    assert isinstance(events[0], EnvironmentErrorEvent)
    return events[0]


def test_a_deployment_error_does_not_end_the_experiment_early():
    recording = RecordingEventManager()
    EnvironmentEventEmitter(recording).emit_environment_error(
        environment_id="docker_compose_test",
        environment_name="test",
        environment_type="docker_compose",
        error_message="Services deployment failed",
        error_type="deployment_error",
    )
    event = only_environment_error(recording.events)

    observer, handled = observe(event)

    assert handled is True
    assert observer.get_experiment_status()["experiment_finished_early"] is False
    assert observer.should_terminate_early() is False


def test_an_output_collection_failure_does_not_end_the_experiment_early():
    recording = RecordingEventManager()
    EnvironmentEventEmitter(recording).emit_output_collection_failed(
        environment_id="docker_compose_test",
        environment_name="test",
        environment_type="docker_compose",
        error_message="No space left on device",
        error_type="OSError",
    )
    event = only_environment_error(recording.events)

    observer, handled = observe(event)

    assert handled is True
    assert observer.get_experiment_status()["experiment_finished_early"] is False
    assert observer.should_terminate_early() is False


def test_a_teardown_error_does_not_end_the_experiment_early():
    recording = RecordingEventManager()
    EnvironmentEventEmitter(recording).emit_environment_error(
        environment_id="unknown_test",
        environment_name="test",
        environment_type="unknown",
        error_message="compose down failed",
        error_type="RuntimeError",
    )
    event = only_environment_error(recording.events)

    observer, handled = observe(event)

    assert handled is True
    assert observer.get_experiment_status()["experiment_finished_early"] is False
    assert observer.should_terminate_early() is False


def test_an_early_termination_request_ends_the_experiment_early():
    event = EnvironmentErrorEvent(
        environment_id="network_environment_docker_compose_test",
        environment_name="test",
        environment_type="docker_compose",
        error_message="Experiment finished early: Service failure",
        error_type="early_termination",
    )

    observer, handled = observe(event)

    assert handled is True
    assert observer.get_experiment_status()["experiment_finished_early"] is True
    assert observer.should_terminate_early() is True


def test_a_teardown_error_is_logged_at_error_without_the_early_end_warning(
    observer_lines,
):
    observer, records = observer_lines
    recording = RecordingEventManager()
    EnvironmentEventEmitter(recording).emit_environment_error(
        environment_id="unknown_test",
        environment_name="test",
        environment_type="unknown",
        error_message="compose down failed",
        error_type="RuntimeError",
    )

    assert observer.on_event(only_environment_error(recording.events)) is True

    assert lines_at(records, logging.ERROR) == [
        "Environment error: compose down failed (type: RuntimeError)"
    ]
    assert lines_at(records, logging.WARNING) == []


def test_an_early_termination_request_is_logged_at_error_and_at_warning(
    observer_lines,
):
    observer, records = observer_lines
    recording = RecordingEventManager()
    EarlyEndingEnvironment(
        EnvironmentEventEmitter(recording)
    ).notify_experiment_early_finish("Service failure")

    assert observer.on_event(only_environment_error(recording.events)) is True

    assert lines_at(records, logging.ERROR) == [
        "Environment error: Experiment finished early: Service failure "
        "(type: early_termination)"
    ]
    assert lines_at(records, logging.WARNING) == [
        "Environment requested early termination: "
        "Experiment finished early: Service failure"
    ]


@pytest.mark.parametrize(
    "error_type",
    (
        "early_shutdown",
        "EARLY_TERMINATION",
        "early_termination_failed",
        "not_early_termination",
        " early_termination",
        "early_termination ",
        "early-termination",
        "early_termination_requested",
        None,
    ),
    ids=(
        "other-word",
        "upper-case",
        "suffixed",
        "prefixed",
        "leading-space",
        "trailing-space",
        "hyphen",
        "requested",
        "untyped",
    ),
)
def test_a_type_resembling_the_request_does_not_end_the_experiment_early(error_type):
    event = EnvironmentErrorEvent(
        environment_id="network_environment_docker_compose_test",
        environment_name="test",
        environment_type="docker_compose",
        error_message="Experiment finished early: Service failure",
        error_type=error_type,
    )

    observer, handled = observe(event)

    assert handled is True
    assert observer.get_experiment_status()["experiment_finished_early"] is False
    assert observer.should_terminate_early() is False
