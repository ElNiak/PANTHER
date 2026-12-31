"""The event manager drops an event only when it is an exact copy of another.

Two events of one type and one entity are both delivered when any value of
their data differs, however soon the second follows the first.  This holds for
every event type: a service error that differs from an earlier one in its type,
its message or its details alone reaches the observers, and so do a second
phase of one service's command generation and a second progress report at the
same percentage.  An event that repeats an earlier one in every value is dropped,
until the event manager's duplicate cache is cleared.  Top-level values are
compared by their text, and a top-level ``timestamp`` key is not compared.
"""

import pytest

from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.events.step.events import StepProgressEvent
from panther.core.events.test.events import TestFailedEvent
from panther.core.observer.management.event_manager import EventManager

SERVICE_ID = "testers_panther_ivy_ivy_server"
SERVICE_NAME = "ivy_server"


class RecordingObserver:
    """An observer that keeps every event it is given."""

    def __init__(self):
        self.events = []

    def on_event(self, event):
        self.events.append(event)


@pytest.fixture
def delivered():
    """Give each case a fresh event manager and the events its observers got."""
    EventManager.reset_instance()
    manager = EventManager()
    observer = RecordingObserver()
    manager.register_observer(observer)
    yield manager, observer.events
    EventManager.reset_instance()


def analysis_failure(details=None):
    """Return the error event of a handled analysis failure."""
    return ServiceErrorEvent(
        SERVICE_ID,
        SERVICE_NAME,
        "Failed to analyze outputs: ValueError: bad trace",
        "ValueError",
        details if details is not None else {"operation": "analyze outputs"},
    )


def wait_progress(message):
    """Return the wait step's progress event at 50 percent with this message."""
    return StepProgressEvent(
        "wait", "wait", progress_percentage=50.0, progress_message=message
    )


def failed_test(error_message):
    """Return the failed event of one test with this error message."""
    return TestFailedEvent(
        "handshake", error_message=error_message, error_type="RuntimeError"
    )


@pytest.mark.parametrize(
    "second",
    [
        pytest.param(
            ServiceErrorEvent(
                SERVICE_ID,
                SERVICE_NAME,
                "Failed to stop the service",
                "stop_failed",
                {"exit_code": 1},
            ),
            id="another type and message",
        ),
        pytest.param(
            ServiceErrorEvent(
                SERVICE_ID,
                SERVICE_NAME,
                "Failed to analyze outputs: ValueError: bad trace",
                "RuntimeError",
                {"operation": "analyze outputs"},
            ),
            id="another type",
        ),
        pytest.param(
            ServiceErrorEvent(
                SERVICE_ID,
                SERVICE_NAME,
                "Failed to set collected outputs: ValueError: bad trace",
                "ValueError",
                {"operation": "analyze outputs"},
            ),
            id="another message",
        ),
    ],
)
def test_a_different_service_error_within_a_second_is_delivered(delivered, second):
    manager, events = delivered
    first = analysis_failure()

    manager.notify(first)
    manager.notify(second)

    assert events == [first, second]


def test_a_repeat_with_other_details_within_a_second_is_delivered(delivered):
    manager, events = delivered
    first = analysis_failure()
    second = analysis_failure({"operation": "analyze outputs", "attempt": 2})

    manager.notify(first)
    manager.notify(second)

    assert events == [first, second]


@pytest.mark.parametrize(
    ("first", "second"),
    [
        pytest.param(
            wait_progress("Waiting"),
            wait_progress("Still waiting"),
            id="a progress report at the same percentage",
        ),
        pytest.param(
            failed_test("Failed to deploy"),
            failed_test("Failed to tear down"),
            id="a failed test with another message",
        ),
    ],
)
def test_another_types_event_with_one_other_value_is_delivered(
    delivered, first, second
):
    manager, events = delivered
    # The two events differ in a value only, never in a field's name
    assert first.get_type() == second.get_type()
    assert first.data.keys() == second.data.keys()

    manager.notify(first)
    manager.notify(second)

    assert events == [first, second]


def test_each_phase_of_a_services_command_generation_is_delivered(delivered):
    manager, events = delivered
    emitter = ServiceEventEmitter(manager)

    for phase in ("pre_compile", "compile"):
        emitter.emit_command_generation_started(
            SERVICE_ID,
            SERVICE_NAME,
            phase,
            implementation="panther_ivy",
            protocol="quic",
        )

    assert [event.data["phase"] for event in events] == ["pre_compile", "compile"]


@pytest.mark.parametrize(
    "build",
    [
        pytest.param(analysis_failure, id="a service error"),
        pytest.param(lambda: wait_progress("Waiting"), id="a progress report"),
        pytest.param(lambda: failed_test("Failed to deploy"), id="a failed test"),
    ],
)
def test_an_identical_repeat_within_a_second_is_folded(delivered, build):
    manager, events = delivered
    first = build()

    manager.notify(first)
    manager.notify(build())

    assert events == [first]


def test_a_repeat_of_the_second_of_two_events_leaves_each_delivered_once(delivered):
    manager, events = delivered
    first = analysis_failure()
    second = analysis_failure({"operation": "analyze outputs", "attempt": 2})

    manager.notify(first)
    manager.notify(second)
    manager.notify(analysis_failure({"operation": "analyze outputs", "attempt": 2}))

    assert events == [first, second]
