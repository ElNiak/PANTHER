"""A failed service deployment logs the event's own error message at ERROR."""

import logging

import pytest

from panther.core.events.service.events import ServiceDeploymentFailedEvent
from panther.core.observer.impl.experiment_observer import ExperimentObserver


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
    """Yield a DEBUG-level ExperimentObserver and the records its logger emits.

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


def _failed_deployment():
    return ServiceDeploymentFailedEvent(
        service_id="server-1",
        service_name="server",
        environment="docker_compose",
        error_message="boom",
        error_type="RuntimeError",
    )


def test_the_error_line_carries_the_error_message(observer_records):
    """The ERROR line names the event's error_message, not 'Unknown error'."""
    observer, records = observer_records

    assert observer.on_event(_failed_deployment()) is True

    errors = [r.getMessage() for r in records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "boom" in errors[0]
    assert "Unknown error" not in errors[0]


def test_the_error_message_is_not_repeated_as_a_detail_line(observer_records):
    """The detail lines skip error_message, which the ERROR line already shows."""
    observer, records = observer_records

    assert observer.logger.isEnabledFor(logging.DEBUG)

    observer.on_event(_failed_deployment())

    assert any(r.levelno == logging.ERROR for r in records)
    details = [r.getMessage() for r in records if r.levelno == logging.DEBUG]
    assert not any("boom" in line for line in details)
