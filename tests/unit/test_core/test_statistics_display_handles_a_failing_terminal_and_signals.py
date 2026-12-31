"""The statistics display survives a failing terminal and missing signal support.

``LogStatisticsDisplay._clear_screen`` catches only ``OSError``, ``ValueError``
and ``AttributeError``: a terminal that cannot be flushed is logged at WARNING
and the display goes on printing. The display installs its SIGINT and SIGTERM
handlers when it starts, not when it is built; ``_setup_signal_handlers``
catches only ``ValueError`` and ``OSError``: outside the main thread the
handlers are left out with a DEBUG line and the display starts all the same.

The broad-handler guard counts a handler that logs at DEBUG or WARNING as not
silent, so it would not notice either tuple widened to ``Exception``. These
tests pin each tuple at both ends. For the screen, an ``OSError`` from flush is
caught and a ``TypeError`` reaches the caller of ``stop_display``. For the
signals, a ``ValueError`` is caught and an ``AttributeError`` reaches the
caller of ``start_display``, which leaves the display stopped. The other
members, ``ValueError`` and ``AttributeError`` for the screen and ``OSError``
for the signals, are not tested one by one.
"""

import io
import logging
import signal
import sys

import pytest

from panther.core.utils import log_statistics_display as display_module
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import LogStatisticsDisplay

FINAL_HEADER = "FINAL LOGGING STATISTICS SUMMARY"


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


class _FlushFailingStream(io.StringIO):
    """A terminal that takes text but fails when it is flushed."""

    def flush(self):
        raise OSError("terminal gone")


class _FlushBrokenStream(io.StringIO):
    """A replaced stdout whose flush fails with an error outside the tuple."""

    def flush(self):
        raise TypeError("flush() takes no stream here")


@pytest.fixture
def keep_signal_handlers():
    """Give SIGINT and SIGTERM their handlers back: the display installs its own."""
    saved = {sig: signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)}
    yield
    for sig, handler in saved.items():
        signal.signal(sig, handler)


@pytest.fixture
def recorder():
    """Record the display module's own logger, which LoggerFactory may detach."""
    rec = _Recorder()
    logger = logging.getLogger(display_module.__name__)
    level = logger.level
    logger.setLevel(logging.DEBUG)
    logger.addHandler(rec)
    yield rec
    logger.removeHandler(rec)
    logger.setLevel(level)


def _collector():
    return LogStatisticsCollector(track_performance=False)


def test_a_terminal_that_cannot_be_cleared_is_logged_and_the_summary_printed(
    keep_signal_handlers, recorder, monkeypatch
):
    display = LogStatisticsDisplay(_collector(), interval=3600, auto_clear=True)
    assert display.start_display() is True
    stream = _FlushFailingStream()
    monkeypatch.setattr(sys, "stdout", stream)

    display.stop_display()

    monkeypatch.undo()
    assert any(
        level == "WARNING" and "Could not clear the statistics display" in message
        for level, message in recorder.rows
    ), recorder.rows
    assert FINAL_HEADER in stream.getvalue()


def test_a_type_error_from_the_terminal_reaches_the_caller_of_stop_display(
    keep_signal_handlers, recorder, monkeypatch
):
    display = LogStatisticsDisplay(_collector(), interval=3600, auto_clear=True)
    assert display.start_display() is True
    monkeypatch.setattr(sys, "stdout", _FlushBrokenStream())

    with pytest.raises(TypeError, match="flush\\(\\) takes no stream here"):
        display.stop_display()

    monkeypatch.undo()
    assert not any(
        "Could not clear the statistics display" in message
        for _, message in recorder.rows
    ), recorder.rows


def test_signal_handlers_refused_by_the_platform_are_logged_at_debug(
    keep_signal_handlers, recorder, monkeypatch
):
    def refuse(signum, handler):
        raise ValueError("signal only works in main thread")

    monkeypatch.setattr(display_module.signal, "signal", refuse)

    display = LogStatisticsDisplay(_collector(), interval=3600)
    assert recorder.rows == []

    assert display.start_display() is True
    try:
        assert any(
            level == "DEBUG" and "signal handlers not installed" in message
            for level, message in recorder.rows
        ), recorder.rows
    finally:
        display.stop_display()


def test_an_attribute_error_from_signal_setup_reaches_the_caller(
    keep_signal_handlers, monkeypatch
):
    def missing(signum, handler):
        raise AttributeError("no SIGTERM here")

    monkeypatch.setattr(display_module.signal, "signal", missing)
    display = LogStatisticsDisplay(_collector(), interval=3600)

    with pytest.raises(AttributeError, match="no SIGTERM here"):
        display.start_display()

    assert display.running is False
