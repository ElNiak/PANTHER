"""The event summarizer names the reason a test or an experiment failed.

Test and experiment failure events store their reason under ``error_message``. Data
that carries only ``failure_reason`` (no producer sends it today) keeps that reason.
"""

from panther.core.events.event_summarizer import EventSummarizer
from panther.core.events.experiment.events import ExperimentFailedEvent
from panther.core.events.test.events import TestFailedEvent


def _summarize(event):
    """Summarize an event as LoggerObserver does, from its type and its data."""
    return EventSummarizer.summarize_event(event.get_type(), event.data)


def test_a_test_failure_names_its_reason():
    """A TestFailedEvent's summary and details carry its error message."""
    summary = _summarize(
        TestFailedEvent(test_id="t1", test_name="t1", error_message="TEST-REASON")
    )

    assert summary.summary == "Test failed: t1 - TEST-REASON"
    assert summary.details["failure_reason"] == "TEST-REASON"


def test_an_experiment_failure_names_its_reason():
    """An ExperimentFailedEvent's summary and details carry its error message."""
    summary = _summarize(
        ExperimentFailedEvent(experiment_id="exp1", error_message="EXP-REASON")
    )

    assert summary.summary.endswith(" - EXP-REASON")
    assert summary.details["failure_reason"] == "EXP-REASON"


def test_a_failure_reason_without_an_error_message_is_still_read():
    """Data that carries only failure_reason keeps its reason."""
    for event_type in ("test.failed", "experiment.failed"):
        summary = EventSummarizer.summarize_event(
            event_type, {"test_name": "t1", "failure_reason": "OLD-REASON"}
        )

        assert summary.details["failure_reason"] == "OLD-REASON"
