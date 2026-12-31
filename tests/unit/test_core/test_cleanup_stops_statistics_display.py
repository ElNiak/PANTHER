"""The experiment's statistics display is registered and stopped through one manager.

``ExperimentAnalysisMixin._setup_log_statistics`` creates the experiment's
real-time display through the process-wide ``display_manager``, under the name
``experiment``, and ``ExperimentManager.cleanup`` stops every running display
of that manager. No configuration defines ``logging.statistics`` today
(``LoggingConfig`` has no such field), so a run never reaches this path: the
tests give the manager a stand-in section holding the fields
``_setup_log_statistics`` reads, and a real ``LoggerFactory`` statistics
collector, display and cleanup do the rest.
"""

import logging
import signal
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from panther.config.core.models.global_config import GlobalConfig
from panther.core.docker_builder import DockerBuilder
from panther.core.exceptions.fast_fail import FastFailHandler
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.management.event_manager import EventManager
from panther.core.utils.log_statistics_collector import LogStatisticsCollector
from panther.core.utils.log_statistics_display import display_manager
from panther.core.utils.logger_factory import LoggerFactory

LOGGER_NAME = "test_cleanup_stops_statistics_display"


class _Recorder(logging.Handler):
    """Keep every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.rows = []

    def emit(self, record):
        self.rows.append((record.levelname, record.getMessage()))


@pytest.fixture
def recorder():
    """Return a recording handler on a dedicated logger."""
    rec = _Recorder()
    logger = logging.getLogger(LOGGER_NAME)
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    logger.addHandler(rec)
    yield rec
    logger.removeHandler(rec)


@pytest.fixture
def no_docker():
    """Keep the Docker cleanup step away from any real daemon."""
    with patch.object(
        DockerBuilder, "get_instance", side_effect=RuntimeError("no Docker here")
    ):
        yield


@pytest.fixture
def clean_displays(monkeypatch):
    """Give the test an empty display manager, and put everything back after it.

    A display installs SIGINT and SIGTERM handlers when it starts, and
    turning statistics on gives the root logger and every logger the factory
    made the statistics handler: both are undone.
    """
    monkeypatch.setattr(display_manager, "displays", {})
    monkeypatch.setattr(display_manager, "default_display", None)
    saved_signals = {
        signum: signal.getsignal(signum) for signum in (signal.SIGINT, signal.SIGTERM)
    }
    yield
    for display in list(display_manager.displays.values()):
        display.stop_display()
    for signum, handler in saved_signals.items():
        signal.signal(signum, handler)
    # Statistics stay off outside the tests that turn them on; this removes the
    # statistics handler from every logger and drops the collector the setup
    # made
    LoggerFactory.disable_statistics()


def _statistics_section():
    """Return a stand-in ``logging.statistics`` section with a real-time display."""
    return SimpleNamespace(
        enabled=True,
        buffer_size=100,
        track_performance=False,
        handler_type="standard",
        handler_buffer_size=10,
        flush_interval=1.0,
        real_time_display=True,
        collection_interval=3600,
        generate_reports=False,
        export_formats=[],
    )


def _manager(tmp_path, name):
    """Make a manager holding what ``_setup_log_statistics`` and cleanup read."""
    logger = logging.getLogger(LOGGER_NAME)
    manager = ExperimentManager.__new__(ExperimentManager)
    manager.logger = logger
    manager.fast_fail_handler = FastFailHandler(enabled=True, logger=logger)
    manager.metrics_collector = None
    manager.experiment_name = name
    manager.experiment_dir = tmp_path / name
    manager.experiment_dir.mkdir(parents=True, exist_ok=True)
    manager.global_config = SimpleNamespace(
        logging=SimpleNamespace(statistics=_statistics_section()),
        observers=GlobalConfig().observers,
    )
    manager.event_manager = EventManager.get_instance()
    manager.log_level = logging.INFO
    # As ExperimentManager.__init__ does before it sets up the statistics
    manager.log_statistics_display = None
    return manager


def test_each_experiment_registers_its_display_and_its_cleanup_stops_it(
    tmp_path, recorder, no_docker, clean_displays
):
    """Two experiments in one process, one after the other, as a run makes them."""
    EventManager.reset_instance()
    first = _manager(tmp_path, "first")

    first._setup_log_statistics()

    first_display = first.log_statistics_display
    assert first_display is not None and first_display.running
    assert display_manager.get_display("experiment") is first_display
    assert ("INFO", "Started real-time log statistics display") in recorder.rows

    first.cleanup()

    assert not first_display.running
    assert not first_display.thread.is_alive()
    assert ("INFO", "Stopped log statistics display") in recorder.rows
    assert first.fast_fail_handler.error_count == 0

    second = _manager(tmp_path, "second")
    second._setup_log_statistics()

    second_display = second.log_statistics_display
    assert second_display is not first_display and second_display.running
    # The second experiment's display replaces the first's entry
    assert list(display_manager.displays) == ["experiment"]
    assert display_manager.get_display("experiment") is second_display

    second.cleanup()

    assert not second_display.running
    assert not second_display.thread.is_alive()
    assert second.fast_fail_handler.error_count == 0


def test_cleanup_stops_a_display_the_manager_holds_but_the_experiment_does_not(
    tmp_path, recorder, no_docker, clean_displays
):
    """Cleanup asks the display manager, not the experiment's own attribute."""
    EventManager.reset_instance()
    display = display_manager.create_display(
        "experiment",
        collector=LogStatisticsCollector(track_performance=False),
        interval=3600,
    )
    assert display.start_display()
    manager = _manager(tmp_path, "held_by_the_manager")

    manager.cleanup()

    assert not display.running
    assert not display.thread.is_alive()
    assert ("INFO", "Stopped log statistics display") in recorder.rows
    assert manager.fast_fail_handler.error_count == 0


def test_cleanup_without_a_running_display_logs_no_stop_line(
    tmp_path, recorder, no_docker, clean_displays
):
    """Cleanup logs no stop line for a display that was never started.

    Of the display, the test checks only that no stop line is logged. By design
    it would pass as well if cleanup read the experiment's own attribute instead
    of asking the display manager.
    """
    EventManager.reset_instance()
    display_manager.create_display(
        "experiment",
        collector=LogStatisticsCollector(track_performance=False),
        interval=3600,
    )
    manager = _manager(tmp_path, "never_started")

    manager.cleanup()

    assert ("INFO", "Stopped log statistics display") not in recorder.rows
    assert manager.fast_fail_handler.error_count == 0
