"""An owner with a service event emitter reports a handled error as a service error.

``ErrorHandlerMixin.handle_error`` sends one ``ServiceErrorEvent`` through the
owner's ``ServiceEventEmitter``, with the operation, the error, its severity and
its category in its error details, and then returns or raises.  What it raises is
the error it was given, except that a critical error leaves as fast-fail raises
it: wrapped in a ``PantherException`` unless it is one.  Its event is sent all
the same, and when that fails the failure is logged and the critical error still
reaches the caller.  A service manager's event carries the lifecycle id its other
events carry; an owner without both of the service manager's naming helpers keeps
its service name as the id, or its class name when it has no service name.
"""

import logging

import pytest

from panther.core.events.service.emitter import ServiceEventEmitter
from panther.core.events.service.events import ServiceErrorEvent
from panther.core.exceptions.error_handler_mixin import ErrorHandlerMixin
from panther.core.exceptions.fast_fail import (
    ErrorCategory,
    ErrorSeverity,
    PantherException,
)
from panther.core.observer.management.event_manager import EventManager
from panther.plugins.services.service_event_mixin import ServiceManagerEventMixin

OPERATION = "generate compile commands"


@pytest.fixture
def event_manager():
    """Give each case a fresh event manager and leave none behind."""
    EventManager.reset_instance()
    manager = EventManager()
    yield manager
    EventManager.reset_instance()


class UnnamedOwner(ErrorHandlerMixin):
    """An owner with a real service event emitter and no service name."""

    def __init__(self, event_manager):
        super().__init__()
        self.event_emitter = ServiceEventEmitter(event_manager)


class NamedOwner(UnnamedOwner):
    """An owner with a service name and a real service event emitter."""

    def __init__(self, event_manager):
        super().__init__(event_manager)
        self.service_name = "ivy_server"


class IdOnlyOwner(NamedOwner):
    """An owner with one of the service manager's two naming helpers."""

    def _get_service_id(self):
        return "testers_panther_ivy_ivy_server"


class ServiceManagerOwner(ServiceManagerEventMixin, NamedOwner):
    """An owner that also names itself as a service manager does."""

    def __init__(self, event_manager):
        super().__init__(event_manager)
        self.service_type = "testers"
        self.implementation_name = "panther_ivy"


class RaisingEmitter:
    """An emitter that cannot send a service error."""

    def emit_service_error(self, **fields):
        raise ValueError("send broke")


class Unprintable:
    """A context value that raises when it is printed."""

    def __repr__(self):
        """Raise instead of returning a text."""
        raise ZeroDivisionError("cannot be printed")


def service_errors(event_manager):
    """Return the service-error events the event manager kept."""
    return [
        event
        for _, event in event_manager.get_event_history()
        if isinstance(event, ServiceErrorEvent)
    ]


def critical_error():
    """Return a PantherException that fast-fail raises itself."""
    return PantherException(
        "original error", ErrorSeverity.CRITICAL, ErrorCategory.SERVICE_START
    )


def test_a_logged_error_sends_one_service_error_event_and_returns(event_manager):
    owner = NamedOwner(event_manager)

    owner.handle_error(RuntimeError("original error"), OPERATION, reraise=False)

    events = service_errors(event_manager)
    assert len(events) == 1
    event = events[0]
    assert event.entity_id == "ivy_server"
    assert event.data["service_name"] == "ivy_server"
    assert event.data["error_type"] == "RuntimeError"
    assert event.data["error_details"]["operation"] == OPERATION
    assert event.data["error_details"]["error"] == "original error"
    assert event.data["error_details"]["severity"] == "HIGH"
    assert event.data["error_details"]["category"] == "command_execution"


def test_a_reraised_error_is_the_original_error(event_manager):
    owner = NamedOwner(event_manager)
    error = RuntimeError("original error")

    with pytest.raises(RuntimeError) as raised:
        owner.handle_error(error, OPERATION, reraise=True)

    assert raised.value is error
    assert len(service_errors(event_manager)) == 1


def test_a_critical_error_is_raised_as_fast_fail_raises_it(event_manager):
    owner = NamedOwner(event_manager)
    error = critical_error()

    with pytest.raises(PantherException) as raised:
        owner.handle_error(error, OPERATION, reraise=True)
    with pytest.raises(PantherException) as raised_wrapper:
        owner.handle_error(
            RuntimeError("another error"),
            OPERATION,
            reraise=True,
            severity=ErrorSeverity.CRITICAL,
        )

    assert raised.value is error
    assert str(raised_wrapper.value) == "another error"
    assert raised_wrapper.value.severity is ErrorSeverity.CRITICAL


@pytest.mark.parametrize(
    ("error", "severity", "error_type", "category"),
    [
        pytest.param(
            RuntimeError("original error"),
            ErrorSeverity.CRITICAL,
            "RuntimeError",
            "command_execution",
            id="given as critical",
        ),
        pytest.param(
            critical_error(),
            None,
            "PantherException",
            "service_start",
            id="critical itself",
        ),
    ],
)
def test_a_raised_critical_error_sends_its_service_error_event(
    event_manager, error, severity, error_type, category
):
    owner = NamedOwner(event_manager)

    with pytest.raises(PantherException):
        owner.handle_error(error, OPERATION, reraise=True, severity=severity)

    events = service_errors(event_manager)
    assert len(events) == 1
    assert events[0].data["error_type"] == error_type
    details = events[0].data["error_details"]
    assert details["error"] == "original error"
    assert details["severity"] == "CRITICAL"
    assert details["category"] == category


def test_a_critical_error_reaches_the_caller_when_its_event_cannot_be_sent(
    event_manager, monkeypatch, caplog
):
    owner = NamedOwner(event_manager)
    owner.event_emitter = RaisingEmitter()
    # caplog listens at the root logger, which the owner's does not reach
    monkeypatch.setattr(owner.logger, "propagate", True)
    error = critical_error()

    with pytest.raises(PantherException) as raised:
        owner.handle_error(error, OPERATION, reraise=True)

    assert raised.value is error
    failed_sends = [
        record for record in caplog.records if record.levelno == logging.ERROR
    ]
    assert [record.getMessage() for record in failed_sends] == [
        "Could not send the event of a critical error"
    ]
    assert str(failed_sends[0].exc_info[1]) == "send broke"


def test_an_error_fast_fail_cannot_print_sends_no_event(event_manager):
    owner = NamedOwner(event_manager)
    error = PantherException(
        "original error",
        ErrorSeverity.HIGH,
        ErrorCategory.SERVICE_START,
        {"value": Unprintable()},
    )

    with pytest.raises(ZeroDivisionError, match="cannot be printed"):
        owner.handle_error(error, OPERATION, reraise=True)

    assert service_errors(event_manager) == []


def test_a_critical_error_that_is_not_reraised_sends_one_event(event_manager):
    owner = NamedOwner(event_manager)

    owner.handle_error(critical_error(), OPERATION, reraise=False)

    assert len(service_errors(event_manager)) == 1


def test_a_critical_error_sends_no_event_when_told_not_to(event_manager):
    owner = NamedOwner(event_manager)

    with pytest.raises(PantherException):
        owner.handle_error(critical_error(), OPERATION, emit_event=False)

    assert service_errors(event_manager) == []


def test_a_service_managers_error_event_carries_its_lifecycle_id(event_manager):
    owner = ServiceManagerOwner(event_manager)

    owner.handle_error(RuntimeError("original error"), OPERATION, reraise=False)

    events = service_errors(event_manager)
    assert len(events) == 1
    assert events[0].entity_id == "testers_panther_ivy_ivy_server"
    assert events[0].data["service_name"] == "ivy_server"


@pytest.mark.parametrize(
    ("owner_class", "name"),
    [
        pytest.param(UnnamedOwner, "UnnamedOwner", id="no service name"),
        pytest.param(IdOnlyOwner, "ivy_server", id="one naming helper"),
    ],
)
def test_an_owner_without_both_helpers_names_its_event_itself(
    event_manager, owner_class, name
):
    owner = owner_class(event_manager)

    owner.handle_error(RuntimeError("original error"), OPERATION, reraise=False)

    events = service_errors(event_manager)
    assert len(events) == 1
    assert events[0].entity_id == name
    assert events[0].data["service_name"] == name
