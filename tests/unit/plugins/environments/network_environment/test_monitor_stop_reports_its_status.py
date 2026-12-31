"""A stopped monitor logs its status, and stopping never waits on a held lock."""

import logging
import threading
import uuid
from types import SimpleNamespace
from typing import List, Tuple
from unittest.mock import Mock

from panther.plugins.environments.network_environment.localhost_single_container.single_container_monitor import (  # noqa: E501
    SingleContainerMonitor,
)
from panther.plugins.environments.network_environment.mixins.subprocess_executor import (  # noqa: E501
    CommandResult,
)

STATUS_PREFIX = "Monitor status at stop for Container-client: "


class RecordingHandler(logging.Handler):
    """Handler that keeps every record it is given."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: List[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)

    def status_lines(self) -> List[str]:
        return [
            r.getMessage()
            for r in self.records
            if r.levelno == logging.INFO and r.getMessage().startswith(STATUS_PREFIX)
        ]


def _logger() -> Tuple[logging.Logger, RecordingHandler]:
    logger = logging.getLogger(f"monitor-stop-test-{uuid.uuid4().hex}")
    logger.setLevel(logging.DEBUG)
    logger.propagate = False
    handler = RecordingHandler()
    logger.addHandler(handler)
    return logger, handler


class QuickStopMonitor(SingleContainerMonitor):
    """Localhost container monitor whose stop waits 0.2 s for its thread."""

    def _get_stop_timeout(self) -> float:
        return 0.2

    def _post_stop_cleanup(self) -> None:
        self.cleanup_calls = getattr(self, "cleanup_calls", 0) + 1


class SelfStoppingMonitor(QuickStopMonitor):
    """A monitor whose first check ends its own loop, as an early termination does."""

    def _check_health(self) -> None:
        self._trigger_early_termination("the tester exited")


def _monitor(
    logger: logging.Logger,
    enough_calls: threading.Event,
    calls_needed: int,
    monitor_class: type = SingleContainerMonitor,
) -> SingleContainerMonitor:
    """Build a monitor whose container is never found, so every check fails.

    Each check runs two docker commands; ``enough_calls`` is set once
    ``calls_needed`` of them have run.
    """
    seen = []

    def execute_docker_command(docker_args, check=False):
        seen.append(docker_args)
        if len(seen) >= calls_needed:
            enough_calls.set()
        return CommandResult(
            returncode=0, stdout="", stderr="", duration=0.0, command=docker_args
        )

    environment = SimpleNamespace(
        logger=logger,
        execute_docker_command=execute_docker_command,
        request_early_termination=Mock(),
    )
    config = SimpleNamespace(
        monitoring_interval_seconds=0.01, failure_threshold_count=1000
    )
    return monitor_class(environment, "client", config)


def _fields(line: str) -> dict:
    return dict(part.split("=", 1) for part in line[len(STATUS_PREFIX) :].split(", "))


def test_a_stopped_monitor_logs_its_failure_count():
    logger, handler = _logger()
    two_checks_ran = threading.Event()
    monitor = _monitor(logger, two_checks_ran, calls_needed=4)

    monitor.start_monitoring()
    assert two_checks_ran.wait(timeout=10)
    monitor.stop_monitoring()

    # Reading the status for the stop line gives the lock back.
    assert not monitor.lock.locked()
    lines = handler.status_lines()
    assert len(lines) == 1
    fields = _fields(lines[0])
    assert monitor.failure_count >= 2
    assert fields["failures"] == str(monitor.failure_count)
    assert float(fields["elapsed"].rstrip("s")) >= 0.0
    assert fields["thread_alive"] == "False"


def test_stop_returns_while_another_thread_holds_the_lock():
    logger, handler = _logger()
    first_check_ran = threading.Event()
    monitor = _monitor(logger, first_check_ran, calls_needed=2)
    monitor.config.monitoring_interval_seconds = 60

    # One check runs, then the monitor's thread waits out its interval.
    monitor.start_monitoring()
    monitor_thread = monitor.monitor_thread
    assert first_check_ran.wait(timeout=10)

    holder_has_lock = threading.Event()
    release_holder = threading.Event()
    holder_errors: List[BaseException] = []

    def hold_the_lock() -> None:
        monitor.lock.acquire()
        holder_has_lock.set()
        release_holder.wait(timeout=30)
        try:
            monitor.lock.release()
        except RuntimeError as error:
            holder_errors.append(error)

    holder = threading.Thread(target=hold_the_lock, daemon=True)
    holder.start()
    assert holder_has_lock.wait(timeout=10)

    stop_errors: List[BaseException] = []

    def stop() -> None:
        try:
            monitor.stop_monitoring()
        except Exception as error:
            stop_errors.append(error)

    stopper = threading.Thread(target=stop, daemon=True)
    stopper.start()
    stopper.join(timeout=10)

    try:
        assert not stopper.is_alive()
        assert stop_errors == []
        assert monitor.lock.locked()
        lines = handler.status_lines()
        assert len(lines) == 1
        fields = _fields(lines[0])
        assert fields["failures"] == str(monitor.failure_count)
        assert fields["thread_alive"] == "False"
    finally:
        release_holder.set()
        holder.join(timeout=10)
        monitor_thread.join(timeout=10)

    assert holder_errors == []
    assert not monitor_thread.is_alive()


def test_a_check_hung_on_the_lock_shows_in_the_stop_status():
    logger, handler = _logger()
    monitor = _monitor(
        logger, threading.Event(), calls_needed=1, monitor_class=QuickStopMonitor
    )

    # The monitor's first check waits on the held lock, as a hung check would.
    monitor.lock.acquire()
    try:
        monitor.start_monitoring()
        monitor_thread = monitor.monitor_thread
        stopper, stop_errors = _stopper(monitor)
        stopper.start()
        stopper.join(timeout=10)

        assert not stopper.is_alive()
        assert stop_errors == []
        lines = handler.status_lines()
        assert len(lines) == 1
        fields = _fields(lines[0])
        assert fields["failures"] == "0"
        assert fields["thread_alive"] == "True"
    finally:
        monitor.lock.release()
    monitor_thread.join(timeout=10)
    assert not monitor_thread.is_alive()


def test_a_hung_thread_still_lets_stop_finish_its_cleanup():
    logger, handler = _logger()
    monitor = _monitor(
        logger, threading.Event(), calls_needed=1, monitor_class=QuickStopMonitor
    )

    # The monitor's first check waits on the held lock, so its thread outlives
    # the stop's 0.2 s join: the hung-thread branch runs.
    monitor.lock.acquire()
    try:
        monitor.start_monitoring()
        monitor_thread = monitor.monitor_thread
        stopper, stop_errors = _stopper(monitor)
        stopper.start()
        stopper.join(timeout=10)

        assert not stopper.is_alive()
        assert monitor_thread.is_alive()
        assert stop_errors == []
        assert monitor.monitor_thread is None
        assert monitor.cleanup_calls == 1
        assert any(
            r.levelno == logging.ERROR and "did not stop after" in r.getMessage()
            for r in handler.records
        )
    finally:
        monitor.lock.release()
    monitor_thread.join(timeout=10)
    assert not monitor_thread.is_alive()


def _stopper(
    monitor: SingleContainerMonitor,
) -> Tuple[threading.Thread, List[BaseException]]:
    """Return a thread that stops the monitor, and the list its errors go to."""
    errors: List[BaseException] = []

    def stop() -> None:
        try:
            monitor.stop_monitoring()
        except Exception as error:
            errors.append(error)

    return threading.Thread(target=stop, daemon=True), errors


def test_a_monitor_that_stopped_itself_is_stopped_fully_by_teardown():
    logger, handler = _logger()
    monitor = _monitor(
        logger, threading.Event(), calls_needed=1, monitor_class=SelfStoppingMonitor
    )

    # The monitor's own loop ends: its first check requests early termination.
    monitor.start_monitoring()
    monitor_thread = monitor.monitor_thread
    monitor_thread.join(timeout=10)
    assert not monitor_thread.is_alive()
    assert monitor.monitoring_active is False
    monitor.environment.request_early_termination.assert_called_once()

    # Teardown then stops it.
    monitor.stop_monitoring()

    lines = handler.status_lines()
    assert len(lines) == 1
    assert _fields(lines[0])["thread_alive"] == "False"
    assert monitor.monitor_thread is None
    assert monitor.cleanup_calls == 1

    # A second stop finds nothing left to stop.
    monitor.stop_monitoring()

    assert len(handler.status_lines()) == 1
    assert monitor.cleanup_calls == 1
