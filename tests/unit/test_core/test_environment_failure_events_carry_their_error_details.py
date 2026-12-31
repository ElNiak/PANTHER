"""An environment failure event carries every error detail its emitter was given.

A detail the caller did not give is left out of the event's ``error_details``,
and an environment error without a type is of type ``unknown``.
"""

import pytest

from panther.core.events.environment.emitter import EnvironmentEventEmitter

ENVIRONMENT = {
    "environment_id": "docker_compose_case",
    "environment_name": "case",
    "environment_type": "docker_compose",
    "error_message": "boom",
}


class RecordingEventManager:
    """Keeps every event the emitter sends, in order."""

    def __init__(self):
        self.events = []

    def notify(self, event):
        self.events.append(event)


def sent_by(emitter_method, **arguments):
    """Return the one event an emitter method sends for these arguments."""
    recording = RecordingEventManager()
    getattr(EnvironmentEventEmitter(recording), emitter_method)(
        **ENVIRONMENT, **arguments
    )
    [event] = recording.events
    return event


@pytest.mark.parametrize(
    "given",
    [
        {"error_type": "RuntimeError", "failed_component": "network"},
        {"error_type": "RuntimeError"},
        {"failed_component": "network"},
        {"error_type": ""},
        {},
    ],
    ids=["both", "error type only", "component only", "empty type", "neither"],
)
def test_a_setup_failure_carries_the_details_it_was_given(given):
    event = sent_by("emit_environment_setup_failed", **given)

    assert event.error_details == given
    assert event.data["error_details"] == given
    assert event.error_message == "boom"


@pytest.mark.parametrize(
    "given",
    [
        {"error_type": "TimeoutError", "partial_cleanup": True},
        {"error_type": "TimeoutError"},
        {"partial_cleanup": False},
        {"error_type": ""},
        {},
    ],
    ids=["both", "error type only", "no partial cleanup", "empty type", "neither"],
)
def test_a_teardown_failure_carries_the_details_it_was_given(given):
    event = sent_by("emit_environment_teardown_failed", **given)

    assert event.error_details == given
    assert event.data["error_details"] == given
    assert event.error_message == "boom"


@pytest.mark.parametrize(
    "given, error_type",
    [
        ({}, "unknown"),
        ({"error_type": None}, "unknown"),
        ({"error_type": ""}, ""),
        ({"error_type": "early_termination"}, "early_termination"),
    ],
    ids=["left out", "None", "empty", "given"],
)
def test_an_environment_error_without_a_type_is_of_type_unknown(given, error_type):
    event = sent_by(
        "emit_environment_error", error_details={"service": "server"}, **given
    )

    assert event.error_type == error_type
    assert event.data["error_type"] == error_type
    assert event.error_details == {"service": "server"}
