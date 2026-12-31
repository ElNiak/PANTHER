"""Unit tests for observer logging consistency.

This module tests that all observers use consistent logging through the
LoggerFactory and that the IObserver._setup_logging method works correctly.
It also follows ``observers.logger``'s output settings, from the config
through ``create_logger`` and the DEBUG run's logger observer, to the event log
file and the console a user reads.
"""

import json
import logging
import re
import tempfile
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import pytest
import yaml
from pydantic import ValidationError

from panther.config import ConfigurationManager
from panther.config.core.models import experiment as experiment_models
from panther.config.core.models.global_config import GlobalConfig
from panther.config.core.models.observer import LoggerObserverConfig, parse_file_size
from panther.core.events.environment.events import EnvironmentErrorEvent
from panther.core.events.event_summarizer import EventSummarizer
from panther.core.events.experiment.events import (
    ExperimentCompletedEvent,
    ExperimentFailedEvent,
)
from panther.core.events.service.events import (
    DockerBuildCompletedEvent,
    DockerBuildFailedEvent,
    DockerBuildStartedEvent,
    ServiceErrorEvent,
    ServiceStartedEvent,
)
from panther.core.events.step.events import StepProgressEvent
from panther.core.events.test import events as test_events
from panther.core.events.test.events import TestFailedEvent
from panther.core.experiment_manager import ExperimentManager
from panther.core.observer.base.observer_interface import IObserver
from panther.core.observer.factory import create_logger, get_observer_factory
from panther.core.observer.impl.experiment_observer import ExperimentObserver
from panther.core.observer.impl.logger_observer import LoggerObserver
from panther.core.observer.management.event_manager import EventManager
from panther.core.test_cases.base import test_case_base
from panther.core.test_cases.mixins.observer_management import ObserverManagementMixin
from panther.core.utils.logger_factory import TRACE, LoggerFactory

EVENT_TIME = datetime(2026, 1, 2, 3, 4, 5, 678000)


def build_event_logger(
    tmp_path,
    file_name="event_log.log",
    enable_progress_bar=True,
    show_docker_events=True,
    **settings,
):
    """Build a logger observer from observers.logger, as the experiment does.

    Args:
        tmp_path: Folder of the event log file.
        file_name: Name of the event log file.
        enable_progress_bar: The config's progress.enable_progress_bar.
        show_docker_events: The config's progress.show_docker_events.
        **settings: observers.logger fields to set.

    Returns:
        The LoggerObserver ``create_logger`` builds.
    """
    config = GlobalConfig()
    config.progress.enable_progress_bar = enable_progress_bar
    config.progress.show_docker_events = show_docker_events
    for key, value in settings.items():
        setattr(config.observers.logger, key, value)
    try:
        return create_logger(
            global_config=config,
            auto_register=False,
            log_level="INFO",
            output_file=str(tmp_path / file_name),
            enable_colors=True,
            include_event_id=True,
        )
    finally:
        # The factory keeps the last config it was given: give it the defaults back
        get_observer_factory(GlobalConfig())


def failed_event(test_name="alpha"):
    """Return a test failure event, logged at ERROR with its details."""
    event = TestFailedEvent(test_id=test_name, test_name=test_name)
    event.timestamp = EVENT_TIME
    return event


def experiment_failed_event():
    """Return an experiment failure whose reason is in error_message."""
    return ExperimentFailedEvent(experiment_id="probe_exp", error_message="EXP-REASON")


def named_test_failed_event():
    """Return a test failure that carries its reason."""
    return TestFailedEvent(
        test_id="probe_t1", test_name="probe_t1", error_message="TEST-REASON"
    )


def service_error_event():
    """Return a service error with its reason."""
    return ServiceErrorEvent(
        service_id="probe_svc", service_name="probe_svc", error_message="SVC-REASON"
    )


def environment_error_event():
    """Return an environment error with its reason."""
    return EnvironmentErrorEvent(
        environment_id="probe_env",
        environment_name="docker_compose",
        environment_type="network",
        error_message="ENV-REASON",
    )


def docker_started_event():
    """Return the start of a Docker build."""
    return DockerBuildStartedEvent(
        service_id="probe_svc",
        service_name="probe_svc",
        dockerfile_path="/probe/D",
        image_name="probe_img",
    )


def docker_completed_event():
    """Return a Docker build that succeeded in 2.5 s."""
    return DockerBuildCompletedEvent(
        service_id="probe_svc",
        service_name="probe_svc",
        image_name="probe_img",
        success=True,
        build_duration=2.5,
    )


def docker_failed_event():
    """Return a failed Docker build."""
    return DockerBuildFailedEvent(
        service_id="probe_svc",
        service_name="probe_svc",
        dockerfile_path="/probe/D",
        error_message="BUILD-REASON",
    )


#: Each emphasised event that writes a line, its handler's summary (progress bars on)
#: and level. A build start is LOW importance, below the default threshold: it
#: writes none.
EMPHASISED_LINES = [
    (
        experiment_failed_event,
        "🔴 EXPERIMENT FAILED: probe_exp - EXP-REASON",
        logging.ERROR,
    ),
    (named_test_failed_event, "❌ TEST FAILED: probe_t1 - TEST-REASON", logging.ERROR),
    (service_error_event, "⚠️  SERVICE ERROR: probe_svc - SVC-REASON", logging.ERROR),
    (
        environment_error_event,
        "🔥 ENVIRONMENT ERROR: probe_env - ENV-REASON",
        logging.ERROR,
    ),
    (
        docker_completed_event,
        "✅ Docker build completed: probe_svc (probe_img) in 2.5s",
        logging.INFO,
    ),
    (
        docker_failed_event,
        "❌ Docker build failed: probe_svc - BUILD-REASON",
        logging.ERROR,
    ),
]


class LineRecorder(logging.Handler):
    """Keep the level and message of every record a logger emits."""

    def __init__(self):
        super().__init__(logging.DEBUG)
        self.lines = []

    def emit(self, record):
        self.lines.append((record.levelno, record.getMessage()))


def record_lines(observer):
    """Attach a LineRecorder to a logger observer's own logger and return it."""
    recorder = LineRecorder()
    observer.logger.addHandler(recorder)
    return recorder


def read_lines(path):
    """Return the lines of a written log file."""
    return path.read_text().splitlines()


def without_colours(line):
    """Return a log line without its terminal colour codes."""
    return re.sub(r"\x1b\[[0-9;]*m", "", line)


def _every_logger():
    """Return the root logger and every logger made so far."""
    loggers = [logging.getLogger()]
    for logger in list(logging.Logger.manager.loggerDict.values()):
        if isinstance(logger, logging.Logger):
            loggers.append(logger)
    return loggers


def close_file_handlers_under(folder):
    """Remove and close every file handler, on any logger, whose file is under folder.

    Args:
        folder: The folder to look under.

    Returns:
        The number of handlers closed.
    """
    prefix = str(folder) + "/"
    closed = 0
    for logger in _every_logger():
        for handler in logger.handlers[:]:
            if isinstance(handler, logging.FileHandler) and (
                handler.baseFilename.startswith(prefix)
            ):
                logger.removeHandler(handler)
                handler.close()
                closed += 1
    return closed


def write_logger_config(tmp_path, max_file_size):
    """Write a minimal experiment YAML whose logger observer has this max_file_size.

    Args:
        tmp_path: Folder of the YAML file.
        max_file_size: The value written, unquoted when it is a number.

    Returns:
        The path of the YAML file, as text.
    """
    config = {
        "observers": {"logger": {"max_file_size": max_file_size}},
        "tests": [
            {
                "name": "test1",
                "network_environment": {"type": "docker_compose"},
                "services": {
                    "server": {
                        "implementation": {"name": "picoquic", "type": "iut"},
                        "protocol": {
                            "name": "quic",
                            "version": "rfc9000",
                            "role": "server",
                        },
                    }
                },
            }
        ],
    }
    path = tmp_path / "experiment.yaml"
    path.write_text(yaml.dump(config))
    return str(path)


class _TestCaseObservers(ObserverManagementMixin):
    """A test case's observer part, holding what setup and teardown read."""

    def __init__(self, global_config, event_manager, test_name, test_experiment_dir):
        super().__init__()
        self.global_config = global_config
        self.event_manager = event_manager
        self.test_name = test_name
        self.test_experiment_dir = test_experiment_dir
        self.log_level = "INFO"
        # A bare Logger: logging.getLogger goes through LoggerFactory, which would
        # open one more experiment.log handler for each case and leave it open
        self.logger = logging.Logger(f"tests.observer_teardown.{test_name}")


@contextmanager
def mock_docker(client):
    """Keep every Docker call on a mock client."""
    errors = MagicMock()
    for name in ("DockerException", "ImageNotFound", "NotFound", "APIError"):
        setattr(errors, name, type(name, (Exception,), {}))
    with patch("panther.core.docker_builder.docker_builder.docker") as docker_mod:
        docker_mod.from_env.return_value = client
        docker_mod.errors = errors
        yield


@contextmanager
def loggers_restored():
    """Put every named logger back as it was: level, handlers, propagation, mark.

    A run configures many process-wide loggers, shared ones such as "docker"
    included. A logger made during the run loses its handlers and its
    configured mark, so that the next request for it builds it again.
    """
    before = {
        name: (
            logger.level,
            [(handler, handler.level) for handler in logger.handlers],
            logger.propagate,
            hasattr(logger, "_panther_configured"),
        )
        for name, logger in list(logging.Logger.manager.loggerDict.items())
        if isinstance(logger, logging.Logger)
    }
    try:
        yield
    finally:
        for name, logger in list(logging.Logger.manager.loggerDict.items()):
            if not isinstance(logger, logging.Logger):
                continue
            if name in before:
                level, handler_levels, propagate, configured = before[name]
                kept = [handler for handler, _ in handler_levels]
                for handler in list(logger.handlers):
                    if handler not in kept:
                        logger.removeHandler(handler)
                        handler.close()
                for handler, handler_level in handler_levels:
                    handler.setLevel(handler_level)
                    if handler not in logger.handlers:
                        logger.addHandler(handler)
                logger.setLevel(level)
                logger.propagate = propagate
                if not configured and hasattr(logger, "_panther_configured"):
                    del logger._panther_configured
            elif hasattr(logger, "_panther_configured"):
                for handler in list(logger.handlers):
                    logger.removeHandler(handler)
                    handler.close()
                del logger._panther_configured
                logger.setLevel(logging.NOTSET)


class TestObserver(IObserver):
    """Test observer implementation."""

    def on_event(self, event):
        """Handle an event."""
        pass


class _NoOpCase(test_case_base.TestCaseBase):
    """A test case that does nothing, built only for its logging level."""

    def run(self):
        """Run nothing."""

    def deploy_services(self):
        """Deploy nothing."""

    def execute_steps(self):
        """Execute nothing."""

    def validate_assertions(self):
        """Validate nothing."""


def build_case(tmp_path, global_config):
    """Build a one-service test case under ``tmp_path``, as ExperimentManager does."""
    test_config = experiment_models.TestConfig(
        name="trace case",
        network_environment={"type": "docker_compose"},
        services={
            "server": {
                "name": "server",
                "implementation": {"name": "picoquic", "type": "iut"},
                "protocol": {"name": "quic", "role": "server"},
            }
        },
    )
    return _NoOpCase(test_config, global_config, None, tmp_path, test_index=0)


class TestObserverLogging:
    """Test observer logging consistency."""

    @pytest.fixture(autouse=True)
    def reset_logger_factory(self):
        """Reset LoggerFactory for each test.

        The root logger's handlers and level go back too: the factory's cache
        names the root's console, so a later test (or a level sweep) that
        reaches the root through the cache must find that console on the root.
        """
        # Store original state
        original_initialized = LoggerFactory._initialized
        original_config = LoggerFactory._config.copy()
        original_handlers = LoggerFactory._handler_cache.copy()
        root_logger = logging.getLogger()
        original_root_handlers = root_logger.handlers[:]
        original_root_level = root_logger.level

        # Reset
        LoggerFactory._initialized = False
        LoggerFactory._config = {}
        LoggerFactory._handler_cache = {}

        # Clear root logger
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)

        yield

        # Restore
        LoggerFactory._initialized = original_initialized
        LoggerFactory._config = original_config
        LoggerFactory._handler_cache = original_handlers
        for handler in root_logger.handlers[:]:
            root_logger.removeHandler(handler)
        for handler in original_root_handlers:
            root_logger.addHandler(handler)
        root_logger.setLevel(original_root_level)

    @pytest.fixture(autouse=True)
    def close_the_tests_log_files(self, tmp_path):
        """Close each log file a test leaves open under its own folder."""
        yield
        close_file_handlers_under(tmp_path)

    def test_setup_logging_uses_logger_factory(self):
        """Test that _setup_logging uses LoggerFactory."""
        observer = TestObserver()

        # LoggerFactory is imported inside _setup_logging, so patch at source
        with patch(
            "panther.core.utils.logger_factory.LoggerFactory.get_logger"
        ) as mock_get_logger:
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger

            logger = observer._setup_logging(
                logger_name="TestObserver", log_level=logging.INFO
            )

            mock_get_logger.assert_called_once_with("TestObserver")
            assert logger is mock_logger

    def test_setup_logging_respects_log_level(self):
        """Test that _setup_logging respects the provided log level."""
        LoggerFactory.initialize({"level": "INFO"})

        observer = TestObserver()
        logger = observer._setup_logging(
            logger_name="TestObserver", log_level=logging.DEBUG  # Request DEBUG level
        )

        # Logger should be set to DEBUG
        assert logger.level == logging.DEBUG

    def test_setup_logging_with_file_output(self):
        """Test _setup_logging with file output."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_file = Path(tmpdir) / "observer.log"

            LoggerFactory.initialize({"level": "INFO"})

            observer = TestObserver()

            # _setup_logging uses _add_lazy_file_handler for file output
            logger = observer._setup_logging(
                logger_name="FileObserver",
                log_level=logging.INFO,
                output_file=str(log_file),
            )

            # Should have stored the pending log file path
            assert hasattr(observer, "_pending_log_file")
            assert observer._pending_log_file == str(log_file)
            # Logger should have a lazy file handler added
            assert logger is not None

    def test_setup_logging_without_file_output(self):
        """Test _setup_logging without file output."""
        LoggerFactory.initialize({"level": "INFO"})

        observer = TestObserver()

        logger = observer._setup_logging(
            logger_name="NoFileObserver", log_level=logging.INFO, output_file=None
        )

        # Should not have a pending log file
        assert not hasattr(observer, "_pending_log_file")
        assert logger is not None
        assert logger.name == "NoFileObserver"

    def test_setup_logging_params_ignored(self):
        """Color and structured output params are ignored: LoggerFactory formats."""
        LoggerFactory.initialize({"level": "INFO", "enable_colors": False})

        observer = TestObserver()

        # These params should be ignored since LoggerFactory handles formatting
        logger = observer._setup_logging(
            logger_name="ParamsObserver",
            log_level=logging.INFO,
            enable_colors=True,  # Should be ignored
            structured_output=True,  # Should be ignored
        )

        # Logger should still work
        assert logger is not None
        assert logger.name == "ParamsObserver"

    def test_multiple_observers_consistent_format(self):
        """Test that multiple observers use consistent log format."""
        # Initialize LoggerFactory with specific format
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "format": "%(asctime)s [%(levelname)s] - %(name)s - %(message)s",
            }
        )

        observer1 = TestObserver()
        observer2 = TestObserver()

        logger1 = observer1._setup_logging("Observer1", logging.INFO)
        logger2 = observer2._setup_logging("Observer2", logging.DEBUG)

        # Both should use LoggerFactory
        assert logger1.name == "Observer1"
        assert logger2.name == "Observer2"

        # LoggerFactory creates loggers with propagate=False (own handlers)
        assert not logger1.propagate
        assert not logger2.propagate

    def test_real_observer_implementations(self):
        """Test real observer implementations use consistent logging."""
        LoggerFactory.initialize(
            {"level": "DEBUG", "format": "%(levelname)s - %(name)s - %(message)s"}
        )

        # Test with actual observer classes if available
        try:
            from panther.core.observer.impl.logger_observer import LoggerObserver

            # Create instances (with minimal required params)
            logger_obs = LoggerObserver(
                include_data=True, include_timestamp=True, log_level="DEBUG"
            )

            # They should all have loggers from LoggerFactory
            assert hasattr(logger_obs, "logger")
            # Logger name includes the module path, check it contains the class name
            assert "Observer" in logger_obs.logger.name

        except ImportError:
            pytest.skip("Observer implementations not available")

    def test_observer_logger_inheritance(self):
        """Test that observer subclasses inherit logging behavior."""

        class CustomObserver(TestObserver):
            def __init__(self):
                super().__init__()
                self.logger = self._setup_logging(
                    logger_name="CustomObserver", log_level=logging.INFO
                )

        LoggerFactory.initialize({"level": "INFO"})

        observer = CustomObserver()
        assert observer.logger is not None
        assert observer.logger.name == "CustomObserver"

    def test_concurrent_observer_creation(self):
        """Test concurrent observer creation with logging."""
        import threading

        LoggerFactory.initialize({"level": "INFO"})

        observers = []
        lock = threading.Lock()

        def create_observer(idx):
            observer = TestObserver()
            logger = observer._setup_logging(
                logger_name=f"ConcurrentObserver{idx}", log_level=logging.INFO
            )
            with lock:
                observers.append((observer, logger))

        threads = []
        for i in range(10):
            thread = threading.Thread(target=create_observer, args=(i,))
            threads.append(thread)
            thread.start()

        for thread in threads:
            thread.join()

        # All observers should be created with loggers
        assert len(observers) == 10

        # All loggers should have unique names
        logger_names = [logger.name for _, logger in observers]
        assert len(set(logger_names)) == 10

    def test_observer_logging_with_event_handling(self):
        """Test observer logging during event handling."""

        class LoggingObserver(IObserver):
            def __init__(self):
                super().__init__()
                self.logger = self._setup_logging(
                    logger_name="LoggingObserver", log_level=logging.DEBUG
                )

            def on_event(self, event):
                self.logger.debug(f"Received event: {event}")
                self.logger.info(f"Processing event type: {type(event).__name__}")

        LoggerFactory.initialize({"level": "DEBUG"})

        observer = LoggingObserver()

        # Capture log output
        import io

        captured_output = io.StringIO()
        handler = logging.StreamHandler(captured_output)
        observer.logger.addHandler(handler)

        # Simulate event
        mock_event = Mock()
        mock_event.__class__.__name__ = "TestEvent"
        observer.on_event(mock_event)

        # Check output
        handler.flush()
        output = captured_output.getvalue()

        assert "Received event" in output
        assert "Processing event type: TestEvent" in output

        # Clean up
        observer.logger.removeHandler(handler)

    def test_observer_file_logging_integration(self, tmp_path):
        """Test observer file logging with LoggerFactory."""
        log_file = tmp_path / "observer_test.log"

        LoggerFactory.initialize(
            {"level": "INFO", "format": "%(asctime)s - %(name)s - %(message)s"}
        )

        observer = TestObserver()
        logger = observer._setup_logging(
            logger_name="FileTestObserver",
            log_level=logging.INFO,
            output_file=str(log_file),
        )

        # Log some messages
        logger.info("Test message 1")
        logger.warning("Test warning")
        logger.debug("Debug message (should not appear)")

        # Closing the handler flushes the file
        observer._release_log_file_handler()

        # Check file content
        content = log_file.read_text()
        assert "Test message 1" in content
        assert "Test warning" in content
        assert "Debug message" not in content  # Level is INFO

    def test_observer_logging_level_override(self):
        """Test that observer can override global log level."""
        # Set global to INFO
        LoggerFactory.initialize({"level": "INFO"})

        observer = TestObserver()
        logger = observer._setup_logging(
            logger_name="OverrideObserver", log_level=logging.DEBUG  # Override to DEBUG
        )

        # Logger should be at DEBUG level
        assert logger.level == logging.DEBUG

        # Root logger is always set to DEBUG by LoggerFactory
        # (individual handlers control the actual output filtering)
        root_logger = logging.getLogger()
        assert root_logger.level == logging.DEBUG

    # A TRACE level is level 5 wherever a level name is read

    def test_a_trace_logger_observer_runs_at_trace(self, tmp_path):
        """A logger observer set to TRACE runs at TRACE, not at INFO."""
        observer = LoggerObserver(
            output_file=str(tmp_path / "event_log.log"), log_level="TRACE"
        )
        try:
            assert observer.log_level == TRACE
        finally:
            observer.close()

    def test_a_trace_experiment_observer_runs_at_trace(self):
        """An experiment observer set to TRACE runs at TRACE, not at INFO.

        Every experiment observer shares the "ExperimentObserver" logger, which
        gets its level back.
        """
        shared_logger = logging.getLogger("ExperimentObserver")
        level = shared_logger.level
        try:
            observer = ExperimentObserver(name="trace_probe", log_level="TRACE")

            assert observer.log_level == TRACE
        finally:
            shared_logger.setLevel(level)

    def test_a_trace_run_and_its_metrics_observer_run_at_trace(
        self, tmp_path, mock_docker_client, monkeypatch
    ):
        """A TRACE run is at TRACE; its metrics observer at TRACE keeps TRACE."""
        # The run's DockerBuilder opens the image cache under ~/.panther
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        EventManager.reset_instance()
        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        config.logging.level = "TRACE"
        config.observers.metrics.enabled = True
        config.observers.metrics.log_level = "TRACE"
        root_level = logging.getLogger().level
        try:
            with loggers_restored(), mock_docker(mock_docker_client):
                with ExperimentManager(
                    global_config=config, experiment_name="trace_run"
                ) as manager:
                    assert manager.log_level == TRACE
                    metrics, _ = manager.event_manager.get_registered_observer(
                        "experiment_metrics"
                    )
                    assert metrics.log_level == "TRACE"
        finally:
            logging.getLogger().setLevel(root_level)
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()
            close_file_handlers_under(tmp_path)

    def test_a_trace_run_keeps_its_metrics_observer_at_info(
        self, tmp_path, mock_docker_client, monkeypatch
    ):
        """A TRACE run's metrics observer at INFO, its default, stays at INFO.

        INFO is the more restrictive of the two levels, so the observer keeps
        it rather than taking the run's TRACE.
        """
        # The run's DockerBuilder opens the image cache under ~/.panther
        monkeypatch.setenv("HOME", str(tmp_path / "home"))
        EventManager.reset_instance()
        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        config.logging.level = "TRACE"
        config.observers.metrics.enabled = True
        config.observers.metrics.log_level = "INFO"
        root_level = logging.getLogger().level
        try:
            with loggers_restored(), mock_docker(mock_docker_client):
                with ExperimentManager(
                    global_config=config, experiment_name="trace_run"
                ) as manager:
                    metrics, _ = manager.event_manager.get_registered_observer(
                        "experiment_metrics"
                    )
                    assert metrics.log_level == "INFO"
        finally:
            logging.getLogger().setLevel(root_level)
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()
            close_file_handlers_under(tmp_path)

    def test_a_trace_runs_test_case_is_at_trace(self, tmp_path):
        """A TRACE run's test case, which its debug observer reads, is at TRACE."""
        config = GlobalConfig()
        config.logging.level = "TRACE"
        case = build_case(tmp_path, config)
        try:
            assert case.log_level == TRACE
            assert case.logger.level == TRACE

            case.logger.trace("trace case line")
            for handler in case.logger.handlers:
                handler.flush()

            test_log = tmp_path / case.test_name / "test.log"
            assert "trace case line" in test_log.read_text()
        finally:
            for handler in list(case.logger.handlers):
                case.logger.removeHandler(handler)
                handler.close()
            close_file_handlers_under(tmp_path)

    # observers.logger's output settings, read on the written files and console

    def test_each_event_log_holds_only_its_own_observers_lines(self, tmp_path):
        """Two logger observers write their own events to their own files."""
        first = build_event_logger(tmp_path, "first.log")
        second = build_event_logger(tmp_path, "second.log")

        first.on_event(failed_event("alpha"))
        second.on_event(failed_event("beta"))

        first_lines = read_lines(tmp_path / "first.log")
        second_lines = read_lines(tmp_path / "second.log")
        assert len(first_lines) == 1 and "alpha" in first_lines[0]
        assert len(second_lines) == 1 and "beta" in second_lines[0]

    def test_log_to_file_false_writes_no_event_log(self, tmp_path, capsys):
        """With log_to_file false the event line reaches the console only."""
        observer = build_event_logger(tmp_path, log_to_file=False)

        observer.on_event(failed_event())

        assert not (tmp_path / "event_log.log").exists()
        assert "[test.failed]" in capsys.readouterr().out

    def test_log_to_console_false_keeps_event_lines_off_the_console(
        self, tmp_path, capsys
    ):
        """With log_to_console false the event line reaches the file only."""
        quiet = build_event_logger(tmp_path, "quiet.log", log_to_console=False)
        loud = build_event_logger(tmp_path, "loud.log")

        quiet.on_event(failed_event("alpha"))
        loud.on_event(failed_event("beta"))

        console = capsys.readouterr().out
        assert "TEST FAILED: alpha" in read_lines(tmp_path / "quiet.log")[0]
        assert "TEST FAILED: alpha" not in console
        assert "TEST FAILED: beta" in console

    def test_event_log_rotates_at_max_file_size_keeping_backup_count_files(
        self, tmp_path
    ):
        """A 1KB size and two backups leave the log, .1 and .2, each under 1KB."""
        observer = build_event_logger(tmp_path, max_file_size="1KB", backup_count=2)

        for index in range(30):
            observer.on_event(failed_event(f"test{index}"))

        written = sorted(path.name for path in tmp_path.iterdir())
        assert written == ["event_log.log", "event_log.log.1", "event_log.log.2"]
        assert all(path.stat().st_size <= 1024 for path in tmp_path.iterdir())
        assert "test29" in (tmp_path / "event_log.log").read_text()

    def test_max_file_size_in_bytes_is_the_rotation_size(self, tmp_path):
        """A size with no unit is a number of bytes."""
        observer = build_event_logger(tmp_path, max_file_size="600", backup_count=1)

        for index in range(10):
            observer.on_event(failed_event(f"test{index}"))

        assert (tmp_path / "event_log.log.1").exists()
        assert all(path.stat().st_size <= 600 for path in tmp_path.iterdir())

    def test_file_rotation_false_keeps_one_growing_file(self, tmp_path):
        """With file_rotation false the size is not a limit."""
        observer = build_event_logger(
            tmp_path, file_rotation=False, max_file_size="1KB", backup_count=2
        )

        for index in range(30):
            observer.on_event(failed_event(f"test{index}"))

        assert [path.name for path in tmp_path.iterdir()] == ["event_log.log"]
        assert (tmp_path / "event_log.log").stat().st_size > 1024

    def test_a_max_file_size_that_is_not_a_size_is_refused(self, tmp_path):
        """A rotating observer built directly refuses a size with an unknown unit."""
        with pytest.raises(ValueError, match="max_file_size"):
            LoggerObserver(
                output_file=str(tmp_path / "event_log.log"),
                file_rotation=True,
                max_file_size="ten megabytes",
            )

    def test_a_max_file_size_that_is_not_a_size_fails_the_config_load(self):
        """The logger config refuses a size it cannot read, when built or when set."""
        with pytest.raises(ValidationError, match="max_file_size"):
            LoggerObserverConfig(max_file_size="ten megabytes")
        config = LoggerObserverConfig()
        with pytest.raises(ValidationError, match="max_file_size"):
            config.max_file_size = "10 megs"

    @pytest.mark.parametrize("size", ["10MB", "600", "1.5 KB", "2gb"])
    def test_a_max_file_size_in_bytes_or_units_loads(self, size):
        """A number of bytes, or one followed by B, KB, MB or GB, loads unchanged."""
        assert LoggerObserverConfig(max_file_size=size).max_file_size == size

    @pytest.mark.parametrize("size", [1048576, 0])
    def test_an_integer_max_file_size_is_a_number_of_bytes(self, size):
        """An integer loads as itself, built or set."""
        assert LoggerObserverConfig(max_file_size=size).max_file_size == size
        config = LoggerObserverConfig()
        config.max_file_size = size
        assert config.max_file_size == size

    def test_an_unquoted_yaml_integer_max_file_size_loads(self, tmp_path):
        """``max_file_size: 1048576`` in an experiment file loads as 1048576 bytes."""
        global_config, _ = ConfigurationManager().load_full_config(
            write_logger_config(tmp_path, 1048576)
        )

        assert global_config.observers.logger.max_file_size == 1048576

    @pytest.mark.parametrize("size", [True, False])
    def test_a_boolean_max_file_size_is_refused(self, size):
        """True or false is not a size, built or set."""
        with pytest.raises(ValidationError, match="max_file_size"):
            LoggerObserverConfig(max_file_size=size)
        config = LoggerObserverConfig()
        with pytest.raises(ValidationError, match="max_file_size"):
            config.max_file_size = size

    @pytest.mark.parametrize("size", ["0.5", "0.4B", "0.9 B"])
    def test_a_non_zero_size_under_one_byte_is_refused(self, size):
        """A size that is not zero but comes to 0 bytes is refused, not read as 0."""
        with pytest.raises(ValidationError, match="at least one byte"):
            LoggerObserverConfig(max_file_size=size)

    @pytest.mark.parametrize("size", [0, "0", "0KB"], ids=["int", "text", "KB"])
    def test_an_explicit_zero_max_file_size_never_rotates(self, tmp_path, size):
        """0 loads, and the event log then grows in one file past any size.

        Its handler has no rotation size at all, so 0 is not read as a large
        default that 30 lines would never reach.
        """
        observer = build_event_logger(tmp_path, max_file_size=size, backup_count=2)

        for index in range(30):
            observer.on_event(failed_event(f"test{index}"))

        assert [path.name for path in tmp_path.iterdir()] == ["event_log.log"]
        assert "test29" in (tmp_path / "event_log.log").read_text()
        event_log = str(tmp_path / "event_log.log")
        handlers = [
            handler
            for handler in observer.logger.handlers
            if getattr(handler, "baseFilename", None) == event_log
        ]
        assert len(handlers) == 1
        assert getattr(handlers[0], "maxBytes", 0) == 0

    @pytest.mark.parametrize("length", [0, -1])
    def test_a_max_data_length_below_one_is_refused(self, length):
        """max_data_length must be at least 1, built or set."""
        with pytest.raises(ValidationError, match="max_data_length"):
            LoggerObserverConfig(max_data_length=length)
        config = LoggerObserverConfig()
        with pytest.raises(ValidationError, match="max_data_length"):
            config.max_data_length = length
        assert LoggerObserverConfig(max_data_length=1).max_data_length == 1

    def test_include_data_false_drops_the_details_suffix(self, tmp_path):
        """The event line keeps its summary and loses its ' | key=value' details."""
        observer = build_event_logger(tmp_path, include_data=False)

        observer.on_event(failed_event())

        line = read_lines(tmp_path / "event_log.log")[0]
        assert "TEST FAILED: alpha" in line
        assert " | " not in line

    @pytest.mark.parametrize(
        "length, expected",
        [(20, "test_name=" + "N" * 7 + "..."), (4, "t..."), (3, "tes"), (1, "t")],
    )
    def test_max_data_length_cuts_the_details_suffix(self, tmp_path, length, expected):
        """The cut details text is max_data_length characters long, "..." included.

        At 3 characters or less there is no room for the "...": the text is only
        cut.
        """
        observer = build_event_logger(tmp_path, max_data_length=length)

        observer.on_event(failed_event("N" * 200))

        line = without_colours(read_lines(tmp_path / "event_log.log")[0])
        assert line.split(" | ", 1)[1] == expected

    def test_include_timestamp_starts_the_line_with_the_events_time(self, tmp_path):
        """True prints the event's own time; the default prints none."""
        timed = build_event_logger(tmp_path, "timed.log", include_timestamp=True)
        plain = build_event_logger(tmp_path, "plain.log")

        timed.on_event(failed_event())
        plain.on_event(failed_event())

        assert "[03:04:05.678] " in read_lines(tmp_path / "timed.log")[0]
        assert "[03:04:05.678]" not in read_lines(tmp_path / "plain.log")[0]

    def test_trace_data_dump_follows_include_data_and_max_data_length(self, tmp_path):
        """At TRACE the dump is cut to 16 characters; include_data false drops it."""
        cut = build_event_logger(tmp_path, "cut.log", max_data_length=16)
        dropped = build_event_logger(tmp_path, "dropped.log", include_data=False)
        for observer in (cut, dropped):
            observer.logger.setLevel(5)

        cut.on_event(failed_event())
        dropped.on_event(failed_event())

        trace_lines = [
            line
            for line in read_lines(tmp_path / "cut.log")
            if "Full event data for test.failed" in line
        ]
        assert len(trace_lines) == 1
        dump = without_colours(trace_lines[0]).split("test.failed: ", 1)[1]
        assert dump == "{'test_name':..."
        assert not [
            line
            for line in read_lines(tmp_path / "dropped.log")
            if "Full event data" in line
        ]

    def test_structured_lines_follow_include_data_and_include_timestamp(self, tmp_path):
        """A structured line has details and time only when they are asked for."""
        default = build_event_logger(tmp_path, "default.log", structured_output=True)
        full = build_event_logger(
            tmp_path, "full.log", structured_output=True, include_timestamp=True
        )
        bare = build_event_logger(
            tmp_path, "bare.log", structured_output=True, include_data=False
        )
        for observer in (default, full, bare):
            observer.on_event(failed_event())

        def record(name):
            line = read_lines(tmp_path / name)[0]
            return json.loads(line[line.index("{") : line.rindex("}") + 1])

        assert "timestamp" not in record("default.log")
        assert "details" in record("default.log")
        assert record("full.log")["timestamp"] == EVENT_TIME.isoformat()
        assert "details" not in record("bare.log")

    @pytest.mark.parametrize("log_to_file", [True, False])
    def test_debug_runs_event_debug_log_follows_log_to_file(
        self, tmp_path, mock_docker_client, log_to_file
    ):
        """A DEBUG run's logger observer reads observers.logger too."""
        EventManager.reset_instance()
        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        config.logging.level = "DEBUG"
        config.observers.logger.log_to_file = log_to_file
        try:
            with mock_docker(mock_docker_client):
                with ExperimentManager(
                    global_config=config, experiment_name="debug_run"
                ) as manager:
                    assert manager.event_manager.has_observer("experiment_debug_logger")
                    manager.experiment_emitter.emit_initialized(
                        config={"experiment": "debug_run"}
                    )
                    logs_dir = Path(manager.logs_dir)
        finally:
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()

        assert (logs_dir / "event_debug.log").exists() is log_to_file

    def test_teardown_closes_every_handler_of_each_tests_logger_observer(
        self, tmp_path
    ):
        """Each test's logger observer leaves teardown with its files closed.

        Its event log file and the factory's experiment.log handler are both
        closed, and the line written before the teardown stays in its event log.
        """
        root = logging.getLogger()
        root_handlers = list(root.handlers)
        LoggerFactory.initialize(
            {
                "level": "INFO",
                "output_file": str(tmp_path / "experiment.log"),
                "enable_colors": False,
            }
        )
        EventManager.reset_instance()
        config = GlobalConfig()
        config.observers.metrics.enabled = False
        config.observers.storage.enabled = False
        factory = get_observer_factory(config)
        names = ("alpha", "beta", "gamma")
        held = {}
        try:
            cases = [
                _TestCaseObservers(
                    config, EventManager.get_instance(), name, tmp_path / name
                )
                for name in names
            ]
            for case in cases:
                case.setup_observers()
                observer = factory.get_observer(f"test_logger_{case.test_name}")
                assert isinstance(observer, LoggerObserver)
                observer.on_event(failed_event(case.test_name))
                held[case.test_name] = (observer, list(observer.logger.handlers))
            for observer, handlers in held.values():
                files = [h for h in handlers if isinstance(h, logging.FileHandler)]
                # Its own event log and the factory's experiment.log, both open
                assert len(files) == 2
                assert all(handler.stream is not None for handler in files)

            for case in cases:
                case.teardown_observers()
        finally:
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()
            for handler in root.handlers[:]:
                if handler not in root_handlers:
                    root.removeHandler(handler)
                    handler.close()
            # LoggerFactory gave other loggers a handler on this test's
            # experiment.log: close every file handler under tmp_path
            close_file_handlers_under(tmp_path)

        for name in names:
            observer, handlers = held[name]
            files = [h for h in handlers if isinstance(h, logging.FileHandler)]
            assert all(handler.stream is None for handler in files)
            assert factory.get_observer(f"test_logger_{name}") is None
            assert observer.logger.disabled
            assert [type(h) for h in observer.logger.handlers] == [logging.NullHandler]
            lines = read_lines(tmp_path / name / "event_log.log")
            assert len(lines) == 1 and f"TEST FAILED: {name}" in lines[0]

    def test_a_closed_logger_observer_writes_nothing_and_closes_again(
        self, tmp_path, capsys
    ):
        """After close an event reaches no file, no console and no stderr."""
        observer = build_event_logger(tmp_path)
        observer.on_event(failed_event("alpha"))

        observer.close()
        observer.close()
        observer.on_event(failed_event("beta"))

        assert observer.logger.disabled
        assert [type(h) for h in observer.logger.handlers] == [logging.NullHandler]
        console = capsys.readouterr()
        lines = read_lines(tmp_path / "event_log.log")
        assert len(lines) == 1 and "TEST FAILED: alpha" in lines[0]
        assert "TEST FAILED: alpha" in console.out
        assert "beta" not in console.out + console.err

    def test_a_failing_close_does_not_stop_the_other_observers_teardown(self, tmp_path):
        """A close that raises leaves the other observers unregistered and closed."""

        class Closing:
            """An observer whose close raises or records that it ran."""

            def __init__(self, fails):
                self.fails = fails
                self.closed = False

            def close(self):
                if self.fails:
                    raise OSError("disk full")
                self.closed = True

        factory = get_observer_factory(GlobalConfig())
        failing, working = Closing(fails=True), Closing(fails=False)
        factory.register_observer("teardown_probe_a", failing)
        factory.register_observer("teardown_probe_b", working)
        case = _TestCaseObservers(
            GlobalConfig(), EventManager.get_instance(), "probe", tmp_path
        )
        case.registered_observers = ["teardown_probe_a", "teardown_probe_b"]

        case.teardown_observers()

        assert working.closed
        assert factory.get_observer("teardown_probe_a") is None
        assert factory.get_observer("teardown_probe_b") is None
        assert case.registered_observers == []

    # The emphasised events: each typed handler supplies its line's summary

    @pytest.mark.parametrize(
        "make_event, summary, level",
        EMPHASISED_LINES,
        ids=[case[0].__name__ for case in EMPHASISED_LINES],
    )
    def test_each_emphasised_event_writes_one_line_with_its_handlers_summary(
        self, tmp_path, make_event, summary, level
    ):
        """One line per event, in the plain format, with the handler's summary."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(make_event())

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert summary in message
        assert line_level == level
        lines = read_lines(tmp_path / "event_log.log")
        assert len(lines) == 1 and summary in lines[0]

    @pytest.mark.parametrize(
        "make_event, summary, level",
        EMPHASISED_LINES,
        ids=[case[0].__name__ for case in EMPHASISED_LINES],
    )
    def test_a_structured_line_carries_the_handlers_summary_at_its_level(
        self, tmp_path, make_event, summary, level
    ):
        """Under structured_output the one JSON line holds the handler's summary."""
        observer = build_event_logger(tmp_path, structured_output=True)
        records = record_lines(observer)

        observer.on_event(make_event())

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert json.loads(message)["summary"] == summary
        assert line_level == level

    def test_a_test_failure_with_no_reason_says_unknown_reason(self, tmp_path):
        """An empty reason reads 'Unknown reason' in the summary, as in the suffix."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(TestFailedEvent(test_id="t2", test_name="t2"))

        assert len(records.lines) == 1
        message = records.lines[0][1]
        assert "❌ TEST FAILED: t2 - Unknown reason" in message
        assert "failure_reason=Unknown" in message

    @pytest.mark.parametrize(
        "make_event, summary",
        [
            (
                lambda: ServiceErrorEvent(
                    service_id="svc", service_name="svc", error_message=""
                ),
                "⚠️  SERVICE ERROR: svc - Unknown error",
            ),
            (
                lambda: EnvironmentErrorEvent(
                    environment_id="env",
                    environment_name="env",
                    environment_type="docker_compose",
                    error_message="",
                ),
                "🔥 ENVIRONMENT ERROR: env - Unknown error",
            ),
        ],
        ids=["service", "environment"],
    )
    def test_an_error_with_an_empty_message_says_unknown_error(
        self, tmp_path, make_event, summary
    ):
        """An empty error message reads 'Unknown error' in the summary."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(make_event())

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert line_level == logging.ERROR
        assert summary in message

    @pytest.mark.parametrize("empty", ["", None], ids=["empty", "none"])
    @pytest.mark.parametrize(
        "make_event, summary",
        [
            (
                lambda empty: ExperimentFailedEvent(
                    experiment_id=empty, error_message="EXP-REASON"
                ),
                "🔴 EXPERIMENT FAILED: unknown - EXP-REASON",
            ),
            (
                lambda empty: TestFailedEvent(
                    test_id=empty, test_name="probe_t1", error_message="TEST-REASON"
                ),
                "❌ TEST FAILED: unknown - TEST-REASON",
            ),
            (
                lambda empty: ServiceErrorEvent(
                    service_id=empty,
                    service_name="probe_svc",
                    error_message="SVC-REASON",
                ),
                "⚠️  SERVICE ERROR: unknown - SVC-REASON",
            ),
            (
                lambda empty: EnvironmentErrorEvent(
                    environment_id=empty,
                    environment_name="docker_compose",
                    environment_type="network",
                    error_message="ENV-REASON",
                ),
                "🔥 ENVIRONMENT ERROR: unknown - ENV-REASON",
            ),
        ],
        ids=["experiment", "test", "service", "environment"],
    )
    def test_an_error_headline_names_an_empty_id_unknown(
        self, tmp_path, make_event, summary, empty
    ):
        """An empty or None id reads 'unknown' in the headline, not '' or 'None'."""
        observer = build_event_logger(tmp_path, structured_output=True)
        records = record_lines(observer)

        observer.on_event(make_event(empty))

        assert len(records.lines) == 1
        assert json.loads(records.lines[0][1])["summary"] == summary

    @pytest.mark.parametrize(
        "make_event, detail",
        [
            (experiment_failed_event, "experiment_id=probe_exp"),
            (environment_error_event, "environment_name=docker_compose"),
        ],
        ids=["experiment", "environment"],
    )
    def test_the_details_name_the_experiment_and_the_environment(
        self, tmp_path, make_event, detail
    ):
        """The details carry the id or name the event keeps outside its data."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(make_event())

        assert len(records.lines) == 1
        details = records.lines[0][1].split(" | ", 1)[1]
        assert detail in details

    @pytest.mark.parametrize(
        "make_event",
        [
            experiment_failed_event,
            environment_error_event,
            lambda: ExperimentCompletedEvent(experiment_id="probe_exp"),
            lambda: test_events.TestExecutionStartedEvent(test_id="probe_t1"),
        ],
        ids=[
            "experiment_failed",
            "environment_error",
            "experiment_completed",
            "test_execution_started",
        ],
    )
    def test_the_summarizer_reads_a_copy_of_the_events_data(self, tmp_path, make_event):
        """Logging an event leaves the event's own data as it was."""
        observer = build_event_logger(tmp_path)
        event = make_event()
        before = dict(event.data)

        observer.on_event(event)

        assert event.data == before

    @pytest.mark.parametrize("empty", ["", None], ids=["empty", "none"])
    def test_an_empty_experiment_id_or_environment_name_reads_unknown(
        self, tmp_path, empty
    ):
        """An empty experiment id or environment name reads 'unknown'."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(
            ExperimentFailedEvent(experiment_id=empty, error_message="EXP-REASON")
        )
        observer.on_event(
            EnvironmentErrorEvent(
                environment_id="probe_env",
                environment_name=empty,
                environment_type="network",
                error_message="ENV-REASON",
            )
        )

        assert len(records.lines) == 2
        experiment_details = records.lines[0][1].split(" | ", 1)[1]
        environment_details = records.lines[1][1].split(" | ", 1)[1]
        assert "experiment_id=unknown" in experiment_details
        assert "environment_name=unknown" in environment_details

    @pytest.mark.parametrize("structured_output", [False, True])
    @pytest.mark.parametrize("enable_progress_bar", [True, False])
    def test_a_build_start_stays_below_the_importance_threshold(
        self, tmp_path, structured_output, enable_progress_bar
    ):
        """A build start is LOW importance: its handler's summary writes no line."""
        observer = build_event_logger(
            tmp_path,
            enable_progress_bar=enable_progress_bar,
            structured_output=structured_output,
        )
        records = record_lines(observer)

        observer.on_event(docker_started_event())

        assert records.lines == []
        log_file = tmp_path / "event_log.log"
        assert not log_file.exists() or read_lines(log_file) == []

    def test_a_build_start_at_a_lowered_threshold_keeps_the_summarizers_summary(
        self, tmp_path
    ):
        """A build start logged at a low threshold, progress bars on, is no failure.

        observers.logger.importance_threshold low lets the start through.
        """
        observer = build_event_logger(tmp_path, importance_threshold="low")
        records = record_lines(observer)
        event = docker_started_event()
        expected = EventSummarizer.summarize_event(event.get_type(), event.data).summary

        observer.on_event(event)

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert line_level == logging.INFO
        assert "probe_svc" in expected
        assert f"] {expected} (" in message
        assert "Docker build failed" not in message

    def test_observers_logger_importance_threshold_high_drops_a_medium_event(
        self, tmp_path
    ):
        """At high a service start (medium) writes no line; high events do.

        An experiment's completion (high, with no handler of its own) is what
        separates high from critical; a service error and a test failure are
        logged at ERROR, which writes a line at any threshold.
        """
        default = build_event_logger(tmp_path, "default.log")
        high = build_event_logger(tmp_path, "high.log", importance_threshold="high")
        for observer in (default, high):
            observer.on_event(
                ServiceStartedEvent(service_id="probe_svc", service_name="probe_svc")
            )
            observer.on_event(ExperimentCompletedEvent(experiment_id="probe_exp"))
            observer.on_event(service_error_event())
            observer.on_event(failed_event())

        default_lines = read_lines(tmp_path / "default.log")
        assert len(default_lines) == 4
        assert "probe_svc" in default_lines[0]
        high_lines = read_lines(tmp_path / "high.log")
        assert len(high_lines) == 3
        assert "Experiment completed: probe_exp" in high_lines[0]
        assert "SERVICE ERROR: probe_svc - SVC-REASON" in high_lines[1]
        assert "TEST FAILED: alpha" in high_lines[2]

    def test_the_handlers_line_keeps_the_details_suffix_and_its_options(self, tmp_path):
        """The details follow include_data and max_data_length as on any line."""
        full = build_event_logger(tmp_path, "full.log")
        cut = build_event_logger(tmp_path, "cut.log", max_data_length=12)
        bare = build_event_logger(tmp_path, "bare.log", include_data=False)
        for observer in (full, cut, bare):
            observer.on_event(service_error_event())

        full_line = without_colours(read_lines(tmp_path / "full.log")[0])
        assert "⚠️  SERVICE ERROR: probe_svc - SVC-REASON" in full_line
        assert full_line.split(" | ", 1)[1].startswith("service_name=probe_svc")
        cut_line = without_colours(read_lines(tmp_path / "cut.log")[0])
        assert cut_line.split(" | ", 1)[1] == "service_n..."
        bare_line = read_lines(tmp_path / "bare.log")[0]
        assert "SERVICE ERROR: probe_svc" in bare_line
        assert " | " not in bare_line

    def test_an_ordinary_event_keeps_the_summarizers_line(self, tmp_path):
        """An event outside the seven classes is logged as before."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(test_events.TestExecutionStartedEvent(test_id="probe_t1"))

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert "Test test.execution_started" in message
        assert line_level == logging.INFO

    def test_emphasised_events_are_still_counted_and_tracked(self, tmp_path):
        """Statistics, correlations and the history see the routed events."""
        observer = build_event_logger(tmp_path, correlation_tracking=True)
        event = service_error_event()
        event.data["correlation_id"] = "corr-1"

        observer.on_event(event)

        statistics = observer.get_statistics()
        assert statistics["event_counts"] == {"service.error": 1}
        assert statistics["error_events"] == 1
        assert observer.event_correlations == {"corr-1": [str(event.id)]}

    def test_an_experiment_failure_without_error_message_reads_failure_reason(
        self, tmp_path
    ):
        """error_message comes first; failure_reason is the fallback."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)
        event = experiment_failed_event()
        event.data["error_message"] = ""
        event.data["failure_reason"] = "OLD-REASON"

        observer.on_event(event)

        assert "🔴 EXPERIMENT FAILED: probe_exp - OLD-REASON" in records.lines[0][1]

    def test_docker_build_lines_take_the_summarizers_summary_with_progress_off(
        self, tmp_path
    ):
        """Without progress bars a build's line has the summarizer's summary.

        The start, below the importance threshold, writes no line; a failed
        build is logged at ERROR.
        """
        observer = build_event_logger(tmp_path, enable_progress_bar=False)
        records = record_lines(observer)

        observer.on_event(docker_started_event())
        observer.on_event(docker_completed_event())
        observer.on_event(docker_failed_event())

        assert [level for level, _ in records.lines] == [
            logging.INFO,
            logging.ERROR,
        ]
        messages = [message for _, message in records.lines]
        assert "Service service.preparation_completed: probe_svc" in messages[0]
        assert "Service error: probe_svc - BUILD-REASON" in messages[1]
        assert not any("Docker" in message for message in messages)

    def test_a_build_completed_without_success_is_a_failed_build(self, tmp_path):
        """A completed event whose build did not succeed is logged at ERROR."""
        observer = build_event_logger(tmp_path)
        records = record_lines(observer)

        observer.on_event(
            DockerBuildCompletedEvent(
                service_id="probe_svc",
                service_name="probe_svc",
                image_name="probe_img",
                success=False,
                error_message="BUILD-REASON",
            )
        )

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert line_level == logging.ERROR
        assert "❌ Docker build failed: probe_svc (probe_img) - BUILD-REASON" in message

    @pytest.mark.parametrize("threshold", ["high", "critical"])
    def test_a_failed_build_completion_is_logged_at_any_threshold(
        self, tmp_path, threshold
    ):
        """A failed build's ERROR line passes a threshold above its importance."""
        observer = build_event_logger(tmp_path, importance_threshold=threshold)
        records = record_lines(observer)

        observer.on_event(
            DockerBuildCompletedEvent(
                service_id="probe_svc",
                service_name="probe_svc",
                image_name="probe_img",
                success=False,
                error_message="BUILD-REASON",
            )
        )

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert line_level == logging.ERROR
        assert "❌ Docker build failed: probe_svc (probe_img) - BUILD-REASON" in message

    @pytest.mark.parametrize(
        "make_event, summary",
        (
            (service_error_event, "⚠️  SERVICE ERROR: probe_svc - SVC-REASON"),
            (environment_error_event, "🔥 ENVIRONMENT ERROR: probe_env - ENV-REASON"),
            (docker_failed_event, "❌ Docker build failed: probe_svc - BUILD-REASON"),
        ),
        ids=("service_error", "environment_error", "docker_build_failed"),
    )
    @pytest.mark.parametrize(
        "structured_output", (False, True), ids=("plain", "structured")
    )
    def test_an_error_line_of_a_high_event_is_written_at_critical(
        self, tmp_path, make_event, summary, structured_output
    ):
        """A handler's ERROR line passes critical, above its event's importance.

        It does in plain and in structured output alike; a structured line is
        one JSON object whose summary holds the handler's text.
        """
        observer = build_event_logger(
            tmp_path,
            importance_threshold="critical",
            structured_output=structured_output,
        )
        records = record_lines(observer)

        observer.on_event(make_event())

        assert len(records.lines) == 1
        line_level, message = records.lines[0]
        assert line_level == logging.ERROR
        if structured_output:
            message = json.loads(message)["summary"]
        assert summary in message

    def test_docker_events_off_hides_a_build_start_at_a_low_threshold(self, tmp_path):
        """show_docker_events false drops a build start's line, as a success's."""
        observer = build_event_logger(
            tmp_path, show_docker_events=False, importance_threshold="low"
        )
        records = record_lines(observer)

        observer.on_event(docker_started_event())
        observer.on_event(docker_completed_event())

        assert records.lines == []

    def test_a_step_progress_event_without_a_percentage_is_logged(self, tmp_path):
        """A progress event made without a percentage still writes its line."""
        observer = build_event_logger(
            tmp_path, importance_threshold="low", structured_output=True
        )

        observer.on_event(
            StepProgressEvent(step_id="probe_step", step_name="probe_step")
        )

        lines = read_lines(tmp_path / "event_log.log")
        assert len(lines) == 1
        assert "probe_step progress" in lines[0]
        assert "%" not in lines[0]

    @pytest.mark.parametrize(
        "data, summary",
        (
            ({"step_name": "probe_step"}, "probe_step progress: 0.0%"),
            (
                {"step_name": "probe_step", "progress_percentage": None},
                "probe_step progress",
            ),
        ),
        ids=("absent", "none"),
    )
    def test_an_absent_percentage_reads_zero_and_a_none_percentage_reads_none(
        self, data, summary
    ):
        """A progress summary without the key reads 0.0%; one given None has none."""
        event_summary = EventSummarizer.summarize_event("step.progress", data)

        assert event_summary.summary == summary

    def test_a_percentage_that_is_not_a_number_shows_no_percentage(self):
        """A progress summary given a text percentage shows none and raises nothing."""
        event_summary = EventSummarizer.summarize_event(
            "step.progress", {"step_name": "probe_step", "progress_percentage": "50"}
        )

        assert event_summary.summary == "probe_step progress"

    def test_a_decimal_percentage_reads_as_a_number(self):
        """A percentage that formats as a number keeps its text, a Decimal's too."""
        event_summary = EventSummarizer.summarize_event(
            "step.progress",
            {"step_name": "probe_step", "progress_percentage": Decimal("42.5")},
        )

        assert event_summary.summary == "probe_step progress: 42.5%"

    def test_a_debug_runs_logger_shows_the_friendly_docker_line(
        self, tmp_path, mock_docker_client
    ):
        """A DEBUG run's logger observer reads the progress setting too.

        Without the setting its line would carry the summarizer's own summary.
        """
        EventManager.reset_instance()
        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        config.logging.level = "DEBUG"
        try:
            with mock_docker(mock_docker_client):
                with ExperimentManager(
                    global_config=config, experiment_name="debug_docker"
                ) as manager:
                    manager.event_manager.notify(docker_completed_event())
                    logs_dir = Path(manager.logs_dir)
        finally:
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()

        text = (logs_dir / "event_debug.log").read_text()
        assert "✅ Docker build completed: probe_svc (probe_img) in 2.5s" in text

    def test_a_debug_runs_logger_reads_the_importance_threshold(
        self, tmp_path, mock_docker_client
    ):
        """A DEBUG run's logger observer logs a build start at a low threshold."""
        EventManager.reset_instance()
        config = GlobalConfig()
        config.paths.output_dir = str(tmp_path / "outputs")
        config.logging.level = "DEBUG"
        config.observers.logger.importance_threshold = "low"
        try:
            with mock_docker(mock_docker_client):
                with ExperimentManager(
                    global_config=config, experiment_name="debug_threshold"
                ) as manager:
                    manager.event_manager.notify(docker_started_event())
                    logs_dir = Path(manager.logs_dir)
        finally:
            get_observer_factory(GlobalConfig())
            EventManager.reset_instance()

        # The event log file is opened at its first line
        log_file = logs_dir / "event_debug.log"
        text = log_file.read_text() if log_file.exists() else ""
        assert "Service service.preparation_started: probe_svc" in text

    # A closed observer, and the length and size checks

    def test_a_closed_logger_observer_ignores_every_later_event(self, tmp_path):
        """After close an event is neither counted nor tracked."""
        observer = build_event_logger(tmp_path, correlation_tracking=True)
        observer.on_event(failed_event("alpha"))
        before = observer.get_statistics()
        correlations = dict(observer.event_correlations)
        contexts = len(observer.event_context)

        observer.close()
        event = failed_event("beta")
        event.data["correlation_id"] = "corr-2"
        observer.on_event(event)

        assert observer.get_statistics() == before
        assert observer.event_correlations == correlations
        assert len(observer.event_context) == contexts

    @pytest.mark.parametrize("length", [0, -1])
    def test_the_constructor_refuses_a_max_data_length_below_one(
        self, tmp_path, length
    ):
        """A logger observer built directly refuses a length under 1."""
        with pytest.raises(ValueError, match="max_data_length"):
            LoggerObserver(
                output_file=str(tmp_path / "event_log.log"), max_data_length=length
            )

    def test_the_constructor_refuses_an_unknown_importance_threshold(self, tmp_path):
        """A logger observer built directly refuses a threshold it does not know."""
        with pytest.raises(ValueError, match="importance_threshold"):
            LoggerObserver(
                output_file=str(tmp_path / "event_log.log"),
                importance_threshold="loud",
            )

    @pytest.mark.parametrize("length", [True, False])
    def test_a_boolean_max_data_length_is_refused(self, length):
        """True or false is not a length, built or set."""
        with pytest.raises(ValidationError, match="max_data_length"):
            LoggerObserverConfig(max_data_length=length)
        config = LoggerObserverConfig()
        with pytest.raises(ValidationError, match="max_data_length"):
            config.max_data_length = length

    def test_max_data_length_limits_plain_text_lines_only(self, tmp_path):
        """Its description says so, and a structured line carries details whole."""
        description = LoggerObserverConfig.model_fields["max_data_length"].description
        assert "plain-text" in description
        assert "structured output carries the details whole" in description

        observer = build_event_logger(
            tmp_path, structured_output=True, max_data_length=5
        )
        observer.on_event(service_error_event())

        line = read_lines(tmp_path / "event_log.log")[0]
        record = json.loads(line[line.index("{") : line.rindex("}") + 1])
        assert record["details"]["service_name"] == "probe_svc"

    def test_a_float_max_file_size_is_refused_asking_for_a_whole_number(self):
        """1024.0 is refused, the message naming the forms a size takes."""
        with pytest.raises(
            ValidationError,
            match=r"a whole number of bytes \(an integer\) or a size such as 10MB",
        ):
            LoggerObserverConfig(max_file_size=1024.0)

    def test_a_size_too_large_to_count_is_a_validation_error(self):
        """A size of 309 or more digits fails the load like any other bad size."""
        size = "9" * 400
        with pytest.raises(ValueError, match="too large"):
            parse_file_size(size)
        with pytest.raises(ValidationError, match="max_file_size"):
            LoggerObserverConfig(max_file_size=size)
